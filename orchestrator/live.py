"""Live pipeline: real agents, real git branches, real test results."""

from __future__ import annotations

import concurrent.futures
import json
import os
import signal
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import gitops
from .providers import ProviderEvent, StepRequest, StepResult

if TYPE_CHECKING:
    from .runner import PipelineRunner

MAX_FIX_ROUNDS = 2
STEP_TIMEOUT = 900.0
TEST_TIMEOUT = 600.0
MAX_DIFF_CHARS = 60_000

READ_TOOLS = ["Read", "Grep", "Glob"]
CODE_TOOLS = ["Read", "Grep", "Glob", "Edit", "Write", "Bash"]

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "plan_markdown": {"type": "string"},
        "tasks": {
            "type": "array",
            "minItems": 1,
            "maxItems": 2,
            "items": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "instructions": {"type": "string"}},
                "required": ["title", "instructions"],
            },
        },
    },
    "required": ["plan_markdown", "tasks"],
}

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail"]},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "severity": {"type": "string"},
                    "file": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["severity", "description"],
            },
        },
    },
    "required": ["verdict", "findings"],
}


class RunStopped(Exception):
    """A human gate or a failed check ended the run."""

    def __init__(self, status: str, node_id: str, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.node_id = node_id


class LivePipeline:
    def __init__(
        self,
        runner: "PipelineRunner",
        run: dict[str, Any],
        *,
        test_command: str,
        budget_usd: float,
    ) -> None:
        self.runner = runner
        self.store = runner.store
        self.run_id: str = run["id"]
        self.repo = Path(run["repo_path"])
        self.intent: str = run["intent_text"]
        self.test_command = test_command
        self.budget_usd = budget_usd
        self.provider = runner.provider_factory("claude")
        self.branch = f"run/{self.run_id}"
        self.root = self.store.db_path.resolve().parent / "worktrees" / self.run_id
        self.integration = self.root / "integration"
        self._spent = 0.0
        self._spend_lock = threading.Lock()
        self._task_branches: list[str] = []

    # ---------- helpers ----------

    def _log(self, node: str, kind: str, message: str) -> None:
        self.runner._log(self.run_id, node, kind, message)

    def _node(self, node: str, **kwargs: Any) -> None:
        self.runner._set_node(self.run_id, node, **kwargs)

    def _edge(self, src: str, dst: str) -> None:
        self.runner._emit_edge(self.run_id, src, dst)

    def _artifact(self, name: str, content: str) -> None:
        art = self.store.save_artifact(self.run_id, name, content)
        self.runner.bus.publish("artifact_updated", art)

    def _read_artifact(self, name: str) -> str:
        """Re-read so that edits made in the UI before approval are honoured."""
        run = self.store.get_run(self.run_id) or {}
        return str(run.get("artifacts", {}).get(name, {}).get("content", ""))

    def _gate(self, node: str, gate_type: str, prompt: str) -> dict[str, Any]:
        return self.runner._wait_for_human_gate(self.run_id, node, gate_type, prompt)

    def _agent(
        self,
        node: str,
        tier: str,
        prompt: str,
        cwd: Path,
        *,
        write: bool = False,
        schema: dict[str, Any] | None = None,
        share: int = 1,
    ) -> StepResult:
        """Run one agent step. `share` splits the remaining budget between parallel steps."""
        self.runner._check_abort(self.run_id)
        with self._spend_lock:
            remaining = self.budget_usd - self._spent
        if remaining <= 0.01:
            raise RunStopped("failed", node, f"Budget of ${self.budget_usd:.2f} is used up.")

        model = self.provider.resolve_tier(tier)
        self._node(node, status="running", model=model, summary=f"Running {model}...")

        allowed: list[str] = []
        if write:
            allowed = [f"Bash({self.test_command})", f"Bash({self.test_command} *)"]
        request = StepRequest(
            prompt=prompt,
            cwd=str(cwd),
            model=model,
            tools=CODE_TOOLS if write else READ_TOOLS,
            permission_mode="acceptEdits" if write else "dontAsk",
            allowed_tools=allowed,
            isolated=True,
            json_schema=schema,
            timeout_seconds=STEP_TIMEOUT,
            max_budget_usd=round(remaining / share, 4),
        )

        def on_event(ev: ProviderEvent) -> None:
            if ev.type == "tool_call":
                self._log(node, "TOOL_CALL", f"{ev.tool_name} {json.dumps(ev.tool_input, ensure_ascii=False)[:200]}")
            elif ev.type == "text":
                self._log(node, "ASSISTANT", ev.text[:280])
            elif ev.type == "permission_denied":
                self._log(node, "PERMISSION_DENIED", f"{ev.tool_name}: {ev.reason}")
            elif ev.type == "usage":
                cost = ev.cost_usd or 0.0
                with self._spend_lock:
                    self._spent += cost
                self._node(
                    node,
                    add_input_tokens=ev.input_tokens + ev.cache_read_tokens + ev.cache_creation_tokens,
                    add_output_tokens=ev.output_tokens,
                    add_cost_usd=cost,
                )

        result = self.provider.run_step(request, on_event=on_event, cancel_event=self.runner._abort_flags.get(self.run_id))
        self.runner._check_abort(self.run_id)
        if any(e.type == "result" and e.is_error for e in result.events):
            raise RunStopped("failed", node, f"Agent reported an error: {result.text[:300]}")
        if schema is not None and not isinstance(result.structured_output, dict):
            raise RunStopped("failed", node, "Agent did not return the required structured output.")
        return result

    def _run_tests(self) -> tuple[bool, str]:
        """Run the declared test command ourselves; the exit code is the verdict."""
        self.runner._check_abort(self.run_id)
        abort = self.runner._abort_flags.get(self.run_id) or threading.Event()
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        with tempfile.TemporaryFile() as out:
            proc = subprocess.Popen(
                self.test_command,
                shell=True,
                cwd=self.integration,
                stdout=out,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            waited, note = 0.0, ""
            while proc.poll() is None:
                if abort.wait(0.2) or waited >= TEST_TIMEOUT:
                    note = f"\n[stopped after {waited:.0f}s]"
                    break
                waited += 0.2
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # also reaps anything the tests left behind
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait()
            out.seek(0)
            text = out.read().decode("utf-8", "replace")[-6000:] + note
        self.runner._check_abort(self.run_id)
        return proc.returncode == 0 and not note, text

    # ---------- stages ----------

    def execute(self) -> None:
        self.runner._add_canceller(self.run_id, self.provider.cancel)
        try:
            self._execute()
        except RunStopped as stop:
            self._node(stop.node_id, status=stop.status, summary=str(stop)[:200])
            self._log(stop.node_id, "RUN_STOPPED", str(stop))
            self.store.update_run_status(self.run_id, stop.status)
        except Exception:
            # Don't leave nodes looking busy; the runner records the error itself.
            run = self.store.get_run(self.run_id) or {}
            for node_id, state in run.get("nodes", {}).items():
                if state["status"] in ("running", "waiting_approval"):
                    self._node(node_id, status="failed")
            raise
        finally:
            self._cleanup()
            final = self.store.get_run(self.run_id)
            if final:
                self.runner.bus.publish("run_updated", final)

    def _execute(self) -> None:
        self._approve_intent()
        base = gitops.head(self.repo)
        if gitops.is_dirty(self.repo):
            self._log("main_session", "WARNING", "Uncommitted changes in the repo are not part of this run.")
        self.root.mkdir(parents=True, exist_ok=True)
        gitops.add_worktree(self.repo, self.integration, self.branch, base)

        tasks = self._plan()
        self._implement(tasks)
        self._verify_and_fix(base)
        self._release(base)

    def _approve_intent(self) -> None:
        self._node("human_intent", status="running", summary="Preparing intent.md & spec.md")
        decision = self._gate(
            "human_intent", "intent_approval", "Review `intent.md` & `spec.md`, then approve to start the agents."
        )
        if decision["decision"] != "approved":
            raise RunStopped("rejected", "human_intent", f"Rejected: {decision.get('note', '')}")
        self._node("human_intent", status="approved", summary="✓ intent approved")
        self.intent = self._read_artifact("intent.md") or self.intent
        self._edge("human_intent", "main_session")

    def _plan(self) -> list[dict[str, str]]:
        explore = self._agent(
            "explore",
            "explore",
            "Explore this repository read-only for the intent below. List the relevant files, "
            f"how tests are organised, and anything risky.\n\n{self.intent}",
            self.integration,
        )
        self._node("explore", status="passed", summary="Exploration done")
        self._edge("explore", "plan_md")

        feedback = ""
        version = 1
        while True:
            planned = self._agent(
                "main_session",
                "plan",
                "Write an implementation plan for the intent below. Do not edit anything.\n"
                "Split the work into 1 or 2 tasks. Use 2 only if they touch different files and neither "
                "depends on the other, because they run in parallel on separate branches.\n"
                "Each task's instructions must be complete enough to follow without this conversation.\n\n"
                f"Test command: {self.test_command}\n\n{self.intent}\n\n## Exploration notes\n{explore.text}\n{feedback}",
                self.integration,
                schema=PLAN_SCHEMA,
            ).structured_output
            tasks = planned["tasks"][:2]
            task_text = "".join(f"\n### Task {i}: {t['title']}\n{t['instructions']}\n" for i, t in enumerate(tasks, 1))
            document = f"# Implementation Plan (v{version})\n\n{planned['plan_markdown']}\n\n## Tasks\n{task_text}"
            self._artifact("plan.md", document)

            decision = self._gate(
                "plan_md", "plan_approval", f"Inspect `plan.md` (v{version}). Approve to start coding, or request changes."
            )
            if decision["decision"] == "approved":
                self._node("plan_md", status="approved", summary="✓ approved by engineer")
                self._node("main_session", status="running", badge="SONNET · code", summary="Delegating tasks")
                return tasks
            note = decision.get("note") or "Revise the plan"
            self._log("plan_md", "PLAN_CHALLENGED", note)
            feedback = f"\n## Previous plan\n{self._read_artifact('plan.md')}\n\n## Requested changes\n{note}\n"
            version += 1

    def _implement(self, tasks: list[dict[str, str]]) -> None:
        plan = self._read_artifact("plan.md")
        nodes = ["worktree_a", "worktree_b"][: len(tasks)]
        jobs = []
        for node, task in zip(nodes, tasks):
            branch = f"agent/{self.run_id}-{node[-1]}"
            path = self.root / node
            gitops.add_worktree(self.repo, path, branch, self.branch)
            self._task_branches.append(branch)
            self._node(node, worktree_path=str(path))
            self._edge("plan_md", node)
            jobs.append((node, task, branch, path))

        def code(job: tuple[str, dict[str, str], str, Path]) -> bool:
            node, task, _, path = job
            self._agent(
                node,
                "code",
                f"Implement only this task in the current directory; the plan is context, and other tasks in it "
                f"belong to other agents. Do not use git.\n\nTask: {task['title']}\n"
                f"{task['instructions']}\n\nTest command: {self.test_command}\n\n## Approved plan\n{plan}",
                path,
                write=True,
                share=len(jobs),
            )
            changed = gitops.commit_all(path, f"{task['title']}\n\nRun: {self.run_id}")
            self._node(node, status="passed", summary="Committed" if changed else "No file changes")
            return changed

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            changed = [f.result() for f in [pool.submit(code, j) for j in jobs]]
        if not any(changed):
            raise RunStopped("failed", "worktree_a", "No agent changed any file.")

        for node, task, branch, _ in jobs:
            self._merge(node, branch, task["title"])
            self._edge(node, "verifier")

    def _merge(self, node: str, branch: str, title: str) -> None:
        if gitops.merge(self.integration, branch, f"Merge: {title}"):
            return
        conflicted = gitops.conflicted_files(self.integration)
        while True:
            decision = self._gate(
                node,
                "merge_conflict",
                f"Merge conflict in {', '.join(conflicted)}. Resolve in {self.integration}, then approve.",
            )
            if decision["decision"] != "approved":
                raise RunStopped("rejected", node, "Merge conflict was not resolved.")
            if not gitops.has_conflict_markers(self.integration, conflicted):
                break
        gitops.commit_all(self.integration, f"Merge: {title}")
        self._node(node, status="passed", summary="Conflict resolved")

    def _verify_and_fix(self, base: str) -> None:
        for attempt in range(MAX_FIX_ROUNDS + 1):
            problems = self._check(base)
            if not problems:
                return
            if attempt == MAX_FIX_ROUNDS:
                raise RunStopped("failed", "verifier", f"Still failing after {MAX_FIX_ROUNDS} fix rounds.")
            self._log("main_session", "FIX_ROUND", f"Fix round {attempt + 1}: {problems[:200]}")
            self._agent(
                "worktree_a",
                "code",
                "Fix the problems below in the current directory. Do not use git, and do not weaken or delete "
                f"tests to make them pass.\n\nTest command: {self.test_command}\n\n{problems}\n\n"
                f"## Approved plan\n{self._read_artifact('plan.md')}",
                self.integration,
                write=True,
            )
            if not gitops.commit_all(self.integration, f"Fix round {attempt + 1}\n\nRun: {self.run_id}"):
                raise RunStopped("failed", "worktree_a", "Fix round changed nothing.")
            self._node("worktree_a", status="passed", summary=f"Fix round {attempt + 1} committed")

    def _check(self, base: str) -> str:
        """Tests, then review and security. Returns an empty string when everything passes."""
        self._node("verifier", status="running", model="none", badge="exit code", summary=self.test_command)
        passed, output = self._run_tests()
        self._artifact("test_output.txt", output)
        if not passed:
            self._node("verifier", status="failed", summary="✕ tests failed")
            return f"## Failing test output\n{output}"
        self._node("verifier", status="passed", summary="✓ tests pass (exit 0)")
        self._edge("verifier", "code_review")
        self._edge("verifier", "security_scan")

        diff = gitops.diff(self.integration, base)
        self._artifact("run.diff", diff)
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + "\n[diff truncated: read the changed files directly]"
        plan = self._read_artifact("plan.md")

        def review(node: str, focus: str) -> tuple[str, dict[str, Any]]:
            verdict = self._agent(
                node,
                "review",
                f"{focus} Verdict `fail` only for real defects that must be fixed before release.\n\n"
                f"## Plan\n{plan}\n\n## Diff\n{diff}",
                self.integration,
                schema=VERDICT_SCHEMA,
                share=2,
            ).structured_output
            ok = verdict.get("verdict") == "pass"
            self._node(node, status="passed" if ok else "failed", summary="✓ pass" if ok else "✕ findings")
            return node, verdict

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(review, "code_review", "Review this change against the plan."),
                pool.submit(review, "security_scan", "Security review: injection, auth, secrets, unsafe commands."),
            ]
            verdicts = [f.result() for f in futures]
        self._artifact("review.json", json.dumps(dict(verdicts), indent=2, ensure_ascii=False))
        failed = [(n, v) for n, v in verdicts if v.get("verdict") != "pass"]
        return "\n".join(f"## Findings from {n}\n{json.dumps(v.get('findings'), ensure_ascii=False)}" for n, v in failed)

    def _release(self, base: str) -> None:
        self._edge("code_review", "production_gate")
        self._edge("security_scan", "production_gate")
        decision = self._gate(
            "production_gate",
            "production_gate",
            f"Tests and reviews passed on `{self.branch}`. Approve the release (nothing is deployed or pushed).",
        )
        if decision["decision"] != "approved":
            raise RunStopped("rejected", "production_gate", "Release blocked by release manager.")
        self._node("production_gate", status="approved", summary="✓ release approved")
        self._node("main_session", status="passed", summary=f"Result on branch {self.branch}")
        self._log("main_session", "RESULT", f"Branch {self.branch} (from {base[:8]}) is ready to merge.")
        self._log("monitor_script", "SKIPPED", "Monitoring is not run in live mode until real checks exist (P6).")
        self.store.update_run_status(self.run_id, "completed")

    def _cleanup(self) -> None:
        """Remove worktrees. run/<id> is kept, and so is any unmerged task branch."""
        for name in ("worktree_a", "worktree_b", "integration"):
            gitops.remove_worktree(self.repo, self.root / name)
        for branch in self._task_branches:
            gitops.delete_merged_branch(self.repo, branch, self.branch)
        try:
            self.root.rmdir()
        except OSError:
            pass
