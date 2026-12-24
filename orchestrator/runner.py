"""Pipeline execution engine supporting Claude Code CLI (stream-json), Git Worktrees, and Simulation mode."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, estimate_cost, find_claude_binary
from .db import StateStore
from .event_bus import EventBus
from .worktree import create_worktree, get_worktree_diff


class PipelineAbortError(Exception):
    """Raised when a user kills/aborts an active run."""


class PipelineRunner:
    """Orchestrates the 10-stage AI-Native SDLC workflow with real gates and live telemetry."""

    def __init__(self, store: StateStore, bus: EventBus, workflow: dict[str, Any]) -> None:
        self.store = store
        self.bus = bus
        self.workflow = workflow
        self._lock = threading.Lock()
        self._abort_flags: dict[str, threading.Event] = {}
        self._active_procs: dict[str, list[subprocess.Popen[str]]] = {}

    def start_run(
        self,
        *,
        title: str,
        repo_path: str,
        mode: str = "simulation",
        intent_text: str = "",
        simulate_anomaly: bool = True,
    ) -> dict[str, Any]:
        run = self.store.create_run(
            title=title or "AI-Native SDLC Run",
            repo_path=repo_path or str(PROJECT_ROOT),
            mode=mode,
            intent_text=intent_text or "Implement feature according to intent.md & spec.md",
            workflow_nodes=self.workflow["nodes"],
        )
        run_id = run["id"]
        self.store.save_artifact(
            run_id,
            "intent.md",
            f"# Intent: {run['title']}\n\n## Problem & Goal\n{run['intent_text']}\n\n## Constraints\n- Read-only exploration before planning\n- Human approval required on plan.md & production-gate\n",
        )
        self.store.save_artifact(
            run_id,
            "spec.md",
            f"# Spec: {run['title']}\n\n- Derived from `intent.md`\n- Target repo: `{run['repo_path']}`\n- Acceptance: unit tests pass in fresh verifier context, PR review + security scan clean.\n",
        )
        self.bus.publish("run_created", self.store.get_run(run_id) or run)

        abort_ev = threading.Event()
        with self._lock:
            self._abort_flags[run_id] = abort_ev
            self._active_procs[run_id] = []

        t = threading.Thread(
            target=self._execute_pipeline,
            args=(run_id, simulate_anomaly),
            daemon=True,
            name=f"pipeline-{run_id}",
        )
        t.start()
        return self.store.get_run(run_id) or run

    def abort_run(self, run_id: str) -> None:
        with self._lock:
            ev = self._abort_flags.get(run_id)
            if ev:
                ev.set()
            procs = list(self._active_procs.get(run_id, []))
        for proc in procs:
            try:
                proc.terminate()
            except Exception:
                pass
        # Unblock any pending gates for this run
        run = self.store.get_run(run_id)
        if run:
            for g in run.get("gates", []):
                if g["status"] == "pending":
                    self.store.resolve_gate(g["id"], "rejected", "Run aborted by operator", "operator")
                    self.bus.resolve_gate_waiter(g["id"], "rejected", "Run aborted by operator")
        self.store.update_run_status(run_id, "aborted")
        ev_rec = self.store.add_event(run_id, "main_session", "RUN_ABORTED", "Pipeline killed by operator.")
        self.bus.publish("event", ev_rec)
        self.bus.publish("run_updated", self.store.get_run(run_id) or {"id": run_id, "status": "aborted"})

    def _check_abort(self, run_id: str) -> None:
        ev = self._abort_flags.get(run_id)
        if ev and ev.is_set():
            raise PipelineAbortError("Aborted")

    def _sleep_interruptible(self, run_id: str, seconds: float) -> None:
        ev = self._abort_flags.get(run_id)
        if ev:
            if ev.wait(timeout=seconds):
                raise PipelineAbortError("Aborted")
        else:
            time.sleep(seconds)

    def _emit_edge(self, run_id: str, src: str, dst: str) -> None:
        self.bus.publish("edge_pulse", {"run_id": run_id, "from": src, "to": dst})

    def _log(self, run_id: str, node_id: str, event_type: str, msg: str, payload: dict[str, Any] | None = None) -> None:
        ev = self.store.add_event(run_id, node_id, event_type, msg, payload=payload)
        self.bus.publish("event", ev)

    def _set_node(self, run_id: str, node_id: str, **kwargs: Any) -> dict[str, Any]:
        ns = self.store.update_node(run_id, node_id, **kwargs)
        self.bus.publish("node_updated", ns)
        run = self.store.get_run(run_id)
        if run:
            self.bus.publish(
                "run_metrics",
                {
                    "run_id": run_id,
                    "total_input_tokens": run["total_input_tokens"],
                    "total_output_tokens": run["total_output_tokens"],
                    "total_cost_usd": run["total_cost_usd"],
                    "status": run["status"],
                },
            )
        return ns

    def _wait_for_human_gate(self, run_id: str, node_id: str, gate_type: str, prompt: str) -> dict[str, Any]:
        gate = self.store.create_gate(run_id, node_id, gate_type, prompt)
        self.store.update_run_status(run_id, "waiting_approval")
        self._set_node(run_id, node_id, status="waiting_approval", summary="Waiting for human approval...")
        self._log(run_id, node_id, "GATE_WAIT", prompt, {"gate_id": gate["id"]})
        self.bus.publish("gate_created", gate)
        self.bus.register_gate_waiter(gate["id"])

        while True:
            self._check_abort(run_id)
            res = self.bus.wait_for_gate(gate["id"], timeout=0.5)
            if res is not None:
                self.store.update_run_status(run_id, "running")
                return res

    def _run_claude_cli(
        self,
        run_id: str,
        node_id: str,
        prompt: str,
        cwd: str,
        model_key: str,
        allowed_tools: list[str] | None = None,
    ) -> str:
        """Invoke real `claude -p --output-format stream-json` and stream tool calls + token usage."""
        claude_bin = find_claude_binary()
        if not claude_bin:
            raise RuntimeError("Claude Code CLI binary (`claude`) not found in PATH.")

        model_info = self.workflow.get("models", {}).get(model_key, {})
        cli_model = model_info.get("cli_model") or "claude-sonnet-4-6"

        cmd = [
            claude_bin,
            "-p",
            prompt,
            "--model",
            cli_model,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if allowed_tools:
            cmd.extend(["--allowedTools", ",".join(allowed_tools)])

        self._log(run_id, node_id, "CLI_SPAWN", f"Spawning: {' '.join(cmd[:6])} ... (cwd={cwd})")
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        with self._lock:
            self._active_procs.setdefault(run_id, []).append(proc)

        collected_text: list[str] = []
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            self._check_abort(run_id)
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self._log(run_id, node_id, "STDOUT", line[:300])
                continue

            mtype = msg.get("type", "")
            if mtype == "assistant":
                content = (msg.get("message") or {}).get("content") or []
                for block in content:
                    if isinstance(block, dict):
                        if block.get("type") == "tool_use":
                            self._log(
                                run_id,
                                node_id,
                                "TOOL_CALL",
                                f"Tool `{block.get('name')}` called",
                                {"input": block.get("input")},
                            )
                        elif block.get("type") == "text":
                            txt = block.get("text", "")
                            collected_text.append(txt)
                            self._log(run_id, node_id, "ASSISTANT", txt[:280])
            elif mtype == "result":
                usage = msg.get("usage") or {}
                in_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                cost = float(msg.get("total_cost_usd") or estimate_cost(self.workflow, model_key, in_tok, out_tok))
                self._set_node(
                    run_id,
                    node_id,
                    add_input_tokens=in_tok,
                    add_output_tokens=out_tok,
                    add_cost_usd=cost,
                )
                if msg.get("result"):
                    collected_text.append(str(msg["result"]))

        proc.wait()
        if proc.returncode != 0:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"claude exited with {proc.returncode}: {err[:300]}")
        return "\n".join(collected_text).strip()

    def _run_node_step(
        self,
        run_id: str,
        node_id: str,
        mode: str,
        repo_path: str,
        model_key: str,
        prompt: str,
        sim_steps: list[tuple[str, str, int, int]],
        allowed_tools: list[str] | None = None,
    ) -> str:
        self._check_abort(run_id)
        self._set_node(run_id, node_id, status="running", model=model_key)

        if mode == "claude_cli":
            output = self._run_claude_cli(run_id, node_id, prompt, repo_path, model_key, allowed_tools)
            self._set_node(run_id, node_id, status="passed", summary="Completed via Claude CLI")
            return output

        # Simulation / Dry-Run mode (deterministic realistic telemetry without burning tokens)
        outputs: list[str] = []
        for event_type, message, in_tok, out_tok in sim_steps:
            self._sleep_interruptible(run_id, 0.55)
            cost = estimate_cost(self.workflow, model_key, in_tok, out_tok)
            self._set_node(
                run_id,
                node_id,
                add_input_tokens=in_tok,
                add_output_tokens=out_tok,
                add_cost_usd=cost,
                summary=message,
            )
            self._log(run_id, node_id, event_type, message)
            outputs.append(message)
        self._set_node(run_id, node_id, status="passed")
        return "\n".join(outputs)

    def _execute_pipeline(self, run_id: str, simulate_anomaly: bool) -> None:
        run = self.store.get_run(run_id)
        if not run:
            return
        mode = run["mode"]
        repo_path = run["repo_path"]
        intent = run["intent_text"]

        try:
            # 1. HUMAN · PO / engineer approves intent.md & spec.md
            self._set_node(run_id, "human_intent", status="running", summary="Preparing intent.md & spec.md")
            self._log(run_id, "human_intent", "ARTIFACT_READY", "Drafted intent.md and spec.md for PO / Engineer sign-off.")
            decision = self._wait_for_human_gate(
                run_id,
                "human_intent",
                "intent_approval",
                "Review `intent.md` & `spec.md` in the Artifacts tab, then approve to launch MAIN SESSION.",
            )
            if decision["decision"] != "approved":
                self._set_node(run_id, "human_intent", status="rejected", summary=f"Rejected: {decision.get('note', '')}")
                self.store.update_run_status(run_id, "rejected")
                return
            self._set_node(run_id, "human_intent", status="approved", summary="✓ intent.md & spec.md approved")
            self._emit_edge(run_id, "human_intent", "main_session")

            # 2. MAIN SESSION (OPUS · plan) reads CLAUDE.md and delegates to Explore
            self._set_node(run_id, "main_session", status="running", model="opus", badge="OPUS · plan")
            self._log(run_id, "main_session", "SESSION_START", "Loaded CLAUDE.md, intent.md, spec.md in Opus plan mode.")
            self._sleep_interruptible(run_id, 0.5)
            self._emit_edge(run_id, "main_session", "explore")

            # 3. Explore (Haiku, strictly read-only)
            explore_out = self._run_node_step(
                run_id,
                "explore",
                mode,
                repo_path,
                "haiku",
                f"Read-only exploration for intent: {intent}. List key files, modules, and test commands.",
                [
                    ("TOOL_CALL", "Glob **/*.{py,ts,tsx,js} (read-only)", 1800, 320),
                    ("TOOL_CALL", "Grep symbols & entrypoints (Write/Edit blocked by guardrail)", 2400, 480),
                    ("REPORT", "Identified 4 target files and existing test suite.", 1100, 350),
                ],
                allowed_tools=["Read", "Grep", "Glob"],
            )
            self._emit_edge(run_id, "explore", "plan_md")
            self._emit_edge(run_id, "main_session", "plan_md")

            # 4. plan.md Gate (with feedback loop if engineer challenges the plan)
            plan_round = 1
            while True:
                plan_md = (
                    f"# Implementation Plan (v{plan_round})\n\n"
                    f"## Files to Change\n"
                    f"- Task 1 (`worktree A`): Core domain logic & validation\n"
                    f"- Task 2 (`worktree B`): API handler & integration tests\n\n"
                    f"## Execution Order\n"
                    f"1. Parallel implementation in isolated git worktrees A & B\n"
                    f"2. Fresh-context verifier runs full test suite\n"
                    f"3. Automated Code Review (PR) + Security scan (Mythos 5)\n"
                    f"4. Human sign-off at `hook production-gate`\n\n"
                    f"## Risks & Mitigations\n"
                    f"- Merge conflicts isolated via separate git worktrees\n"
                    f"- Production commands hard-stopped by PreToolUse hook\n\n"
                    f"## Explore Notes\n{explore_out[:400]}\n"
                )
                self.store.save_artifact(run_id, "plan.md", plan_md)
                self.bus.publish("artifact_updated", {"run_id": run_id, "name": "plan.md", "content": plan_md})

                plan_dec = self._wait_for_human_gate(
                    run_id,
                    "plan_md",
                    "plan_approval",
                    f"Inspect `plan.md` (v{plan_round}: files · order · risks). Approve to spawn parallel worktrees, or Request Changes to revise.",
                )
                if plan_dec["decision"] == "approved":
                    self._set_node(run_id, "plan_md", status="approved", summary="✓ approved by engineer")
                    break
                note = plan_dec.get("note") or "Revise scope and risk section"
                self._log(run_id, "plan_md", "PLAN_CHALLENGED", f"Engineer requested changes: {note}")
                explore_out += f"\n- Revision feedback (v{plan_round}): {note}"
                plan_round += 1
                self._sleep_interruptible(run_id, 0.4)

            # Switch MAIN SESSION from OPUS · plan -> SONNET · code
            self._set_node(
                run_id,
                "main_session",
                status="running",
                model="sonnet",
                badge="SONNET · code",
                summary="Switched to Sonnet · delegating parallel worktrees A & B",
            )
            self._log(run_id, "main_session", "MODEL_SWITCH", "Switched MAIN SESSION from OPUS · plan → SONNET · code")
            self._emit_edge(run_id, "main_session", "worktree_a")
            self._emit_edge(run_id, "main_session", "worktree_b")
            self._emit_edge(run_id, "plan_md", "worktree_a")
            self._emit_edge(run_id, "plan_md", "worktree_b")

            # 5. Parallel worktree A & worktree B
            wt_a = create_worktree(repo_path, run_id, "worktree_a", "agent/task-1")
            wt_b = create_worktree(repo_path, run_id, "worktree_b", "agent/task-2")
            self._set_node(run_id, "worktree_a", worktree_path=wt_a["path"])
            self._set_node(run_id, "worktree_b", worktree_path=wt_b["path"])

            def run_wt_a() -> str:
                return self._run_node_step(
                    run_id,
                    "worktree_a",
                    mode,
                    wt_a["path"],
                    "sonnet",
                    f"Worktree A (Task 1): Implement core domain logic per plan.md for: {intent}",
                    [
                        ("WORKTREE", f"Isolated branch `{wt_a['branch']}` ready", 1200, 200),
                        ("TOOL_CALL", "Edit core module & add validation rules", 5400, 1450),
                        ("TOOL_CALL", "Bash: run unit tests for task 1 (passed)", 2100, 420),
                    ],
                )

            def run_wt_b() -> str:
                return self._run_node_step(
                    run_id,
                    "worktree_b",
                    mode,
                    wt_b["path"],
                    "sonnet",
                    f"Worktree B (Task 2): Implement integration layer & tests per plan.md for: {intent}",
                    [
                        ("WORKTREE", f"Isolated branch `{wt_b['branch']}` ready", 1150, 190),
                        ("TOOL_CALL", "Edit API/handler layer & wire schema", 4900, 1320),
                        ("TOOL_CALL", "Bash: run integration checks for task 2 (passed)", 1950, 390),
                    ],
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(run_wt_a)
                fb = pool.submit(run_wt_b)
                fa.result()
                fb.result()

            diff_a = get_worktree_diff(wt_a["path"])
            diff_b = get_worktree_diff(wt_b["path"])
            if diff_a:
                self.store.save_artifact(run_id, "worktree_a.diff", diff_a)
            if diff_b:
                self.store.save_artifact(run_id, "worktree_b.diff", diff_b)

            self._emit_edge(run_id, "worktree_a", "verifier")
            self._emit_edge(run_id, "worktree_b", "verifier")

            # 6. verifier · test (fresh context, report only)
            self._run_node_step(
                run_id,
                "verifier",
                mode,
                repo_path,
                "sonnet",
                "Fresh-context verification: run full test suite and report pass/fail without editing code.",
                [
                    ("FRESH_CONTEXT", "Started isolated verifier session (0 prior chat bias)", 1500, 220),
                    ("TOOL_CALL", "Bash: execute full test & lint suite", 2600, 510),
                    ("VERIFY_PASS", "✓ pass · 100% tests green, report-only check complete", 900, 260),
                ],
                allowed_tools=["Read", "Grep", "Glob", "Bash"],
            )
            self._set_node(run_id, "verifier", status="passed", summary="✓ pass · fresh context verified")
            self._emit_edge(run_id, "verifier", "code_review")
            self._emit_edge(run_id, "verifier", "security_scan")

            # 7. Parallel Code Review · PR & Security scan
            def run_review() -> str:
                return self._run_node_step(
                    run_id,
                    "code_review",
                    mode,
                    repo_path,
                    "claude",
                    "Perform standardized PR code review against spec.md and plan.md.",
                    [
                        ("PR_PASS", "Checked diff against plan.md & CLAUDE.md conventions", 3200, 680),
                        ("PR_DONE", "No blocking review findings on PR", 1100, 310),
                    ],
                    allowed_tools=["Read", "Grep", "Glob"],
                )

            def run_sec() -> str:
                return self._run_node_step(
                    run_id,
                    "security_scan",
                    mode,
                    repo_path,
                    "mythos",
                    "Run security scan for auth, injection, secrets, and unsafe commands.",
                    [
                        ("SEC_SCAN", "Scanning dependencies, secrets, and injection surfaces", 2800, 540),
                        ("SEC_DONE", "0 critical/high vulnerabilities detected", 950, 240),
                    ],
                    allowed_tools=["Read", "Grep", "Glob"],
                )

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f_rev = pool.submit(run_review)
                f_sec = pool.submit(run_sec)
                f_rev.result()
                f_sec.result()

            self._emit_edge(run_id, "code_review", "production_gate")
            self._emit_edge(run_id, "security_scan", "production_gate")

            # 8. hook production-gate (release mgr hard stop)
            rel_dec = self._wait_for_human_gate(
                run_id,
                "production_gate",
                "production_gate",
                "Agent stopped at `hook production-gate` before production deploy. Release manager must approve.",
            )
            if rel_dec["decision"] != "approved":
                self._set_node(run_id, "production_gate", status="rejected", summary="Release blocked by release mgr")
                self.store.update_run_status(run_id, "rejected")
                return
            self._set_node(run_id, "production_gate", status="approved", summary="✓ approved · deployed to prod")
            self._set_node(run_id, "main_session", status="passed", summary="Orchestration cycle completed")
            self._emit_edge(run_id, "production_gate", "monitor_script")

            # 9. monitor script (REAL zero-LLM Python script: 1d · 2d · 3d)
            self._set_node(run_id, "monitor_script", status="running", model="none", summary="Running 1d · 2d · 3d checks (no model)")
            self._log(run_id, "monitor_script", "SCRIPT_RUN", "Executing scripts/monitor.py (0 LLM tokens)")
            script_cmd = [sys.executable, str(PROJECT_ROOT / "scripts" / "monitor.py"), "--repo", repo_path]
            if simulate_anomaly:
                script_cmd.append("--simulate-anomaly")
            proc = subprocess.run(script_cmd, capture_output=True, text=True, timeout=30)
            monitor_out = proc.stdout.strip()
            self.store.save_artifact(run_id, "monitor_report.json", monitor_out)
            self._log(run_id, "monitor_script", "SCRIPT_RESULT", f"Exit={proc.returncode} (0 tokens)", {"stdout": monitor_out})

            if proc.returncode == 0:
                self._set_node(run_id, "monitor_script", status="passed", summary="1d · 2d · 3d healthy (0 tokens)")
                self.store.update_run_status(run_id, "completed")
                self.bus.publish("run_updated", self.store.get_run(run_id) or {"id": run_id, "status": "completed"})
                return

            # Anomaly detected -> trigger Claude headless diagnose -> loop back to HUMAN
            self._set_node(run_id, "monitor_script", status="failed", summary="Anomaly at 3d → escalating to headless")
            self._emit_edge(run_id, "monitor_script", "claude_headless")

            diag_out = self._run_node_step(
                run_id,
                "claude_headless",
                mode,
                repo_path,
                "claude",
                f"Headless diagnosis (`claude -p`): Analyze monitor report and draft next intent.md:\n{monitor_out}",
                [
                    ("HEADLESS", "Triggered `claude -p · diagnose` from monitor alert", 1900, 410),
                    ("DIAGNOSIS", "Root cause: cache stampede under 3d load spike; drafted follow-up intent.md", 2300, 620),
                ],
                allowed_tools=["Read", "Grep", "Glob"],
            )
            self.store.save_artifact(
                run_id,
                "diagnosis_intent.md",
                f"# Auto-Diagnosed Next Intent\n\nTriggered by `monitor script` anomaly -> `Claude headless`.\n\n## Findings\n{diag_out}\n",
            )
            self._emit_edge(run_id, "claude_headless", "human_intent")
            self._log(
                run_id,
                "human_intent",
                "LOOP_BACK",
                "Claude headless pushed diagnosis_intent.md back to HUMAN · PO / engineer to start next cycle.",
            )
            self.store.update_run_status(run_id, "completed")
            self.bus.publish("run_updated", self.store.get_run(run_id) or {"id": run_id, "status": "completed"})

        except PipelineAbortError:
            self.store.update_run_status(run_id, "aborted")
        except Exception as exc:
            self._log(run_id, "main_session", "ERROR", f"Pipeline error: {exc}")
            self.store.update_run_status(run_id, "failed")
            self.bus.publish("run_updated", self.store.get_run(run_id) or {"id": run_id, "status": "failed"})
        finally:
            with self._lock:
                self._abort_flags.pop(run_id, None)
                self._active_procs.pop(run_id, None)
