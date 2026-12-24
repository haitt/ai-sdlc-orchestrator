"""Live pipeline with a scripted provider: real git, real test command, no model calls."""

from __future__ import annotations

import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from orchestrator.config import DEFAULT_WORKFLOW_PATH, load_workflow
from orchestrator.db import StateStore
from orchestrator.event_bus import EventBus
from orchestrator.providers import ProviderStatus, StepResult
from orchestrator.runner import PipelineRunner

TEST_COMMAND = "python3 -c 'import calc; assert calc.add(2, 3) == 5'"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


class FakeProvider:
    """Plays the agents: `code` is called with (cwd, prompt) to edit files."""

    def __init__(self, code, tasks=1, review="pass"):
        self.code, self.tasks, self.review = code, tasks, review
        self.requests = []

    def check_status(self):
        return ProviderStatus(name="fake", installed=True, authenticated=True)

    def resolve_tier(self, tier, models=None):
        return tier

    def cancel(self):
        pass

    def run_step(self, req, on_event=None, cancel_event=None):
        self.requests.append(req)
        structured = None
        properties = (req.json_schema or {}).get("properties", {})
        if "tasks" in properties:
            tasks = [{"title": f"t{i}", "instructions": f"task-{i}"} for i in range(self.tasks)]
            structured = {"plan_markdown": "plan", "tasks": tasks}
        elif "verdict" in properties:
            structured = {"verdict": self.review, "findings": []}
        elif req.permission_mode == "acceptEdits":
            self.code(Path(req.cwd), req.prompt)
        return StepResult(text="ok", structured_output=structured)


class TestLivePipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.email", "t@example.com")
        git(self.repo, "config", "user.name", "t")
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.store = StateStore(root / "data" / "state.db")
        self.bus = EventBus()
        self.runner = PipelineRunner(self.store, self.bus, load_workflow(DEFAULT_WORKFLOW_PATH))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_pipeline(self, provider, on_gate=lambda gate, run: "approved"):
        self.runner.provider_factory = lambda name: provider
        run_id = self.runner.start_run(
            title="live", repo_path=str(self.repo), mode="claude_cli", test_command=TEST_COMMAND
        )["id"]
        seen: list[str] = []
        done: set[str] = set()
        deadline = time.time() + 30
        while time.time() < deadline:
            run = self.store.get_run(run_id)
            for gate in run["gates"]:
                if gate["status"] == "pending" and gate["id"] not in done:
                    done.add(gate["id"])
                    seen.append(gate["gate_type"])
                    decision = on_gate(gate, run)
                    self.store.resolve_gate(gate["id"], decision, "", "tester")
                    self.bus.resolve_gate_waiter(gate["id"], decision, "")
            # The pipeline thread deregisters itself after cleanup.
            if run_id not in self.runner._abort_flags:
                return self.store.get_run(run_id), seen
            time.sleep(0.05)
        self.fail("pipeline did not finish")

    def assert_repo_untouched(self) -> None:
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.repo, "worktree", "list").splitlines()), 1)

    def test_fix_lands_on_run_branch(self) -> None:
        def code(cwd, prompt):
            (cwd / "calc.py").write_text("def add(a, b):\n    return a + b\n")

        run, gates = self.run_pipeline(FakeProvider(code))
        self.assertEqual(run["status"], "completed")
        self.assertEqual(gates, ["intent_approval", "plan_approval", "production_gate"])
        self.assertIn("a + b", git(self.repo, "show", f"run/{run['id']}:calc.py"))
        self.assertNotIn("agent/", git(self.repo, "branch"))
        self.assert_repo_untouched()

    def test_failing_tests_trigger_fix_round_then_give_up(self) -> None:
        count = []

        def code(cwd, prompt):
            count.append(prompt)
            (cwd / f"note{len(count)}.txt").write_text("still broken")

        run, gates = self.run_pipeline(FakeProvider(code))
        self.assertEqual(run["status"], "failed")
        self.assertEqual(len(count), 3)  # first attempt and two fix rounds
        self.assertIn("AssertionError", count[1])
        self.assertNotIn("production_gate", gates)
        self.assert_repo_untouched()

    def test_review_failure_blocks_release(self) -> None:
        count = []

        def code(cwd, prompt):
            count.append(1)
            (cwd / "calc.py").write_text(f"def add(a, b):\n    return a + b  # {len(count)}\n")

        run, gates = self.run_pipeline(FakeProvider(code, review="fail"))
        self.assertEqual(run["status"], "failed")
        self.assertNotIn("production_gate", gates)

    def test_merge_conflict_stops_at_gate(self) -> None:
        def code(cwd, prompt):
            value = "a + b" if "Task: t0" in prompt else "b + a"
            (cwd / "calc.py").write_text(f"def add(a, b):\n    return {value}\n")

        def on_gate(gate, run):
            if gate["gate_type"] != "merge_conflict":
                return "approved"
            path = Path(run["nodes"]["worktree_b"]["worktree_path"]).parent / "integration"
            (path / "calc.py").write_text("def add(a, b):\n    return a + b\n")
            return "approved"

        run, gates = self.run_pipeline(FakeProvider(code, tasks=2), on_gate)
        self.assertEqual(run["status"], "completed")
        self.assertIn("merge_conflict", gates)
        self.assert_repo_untouched()

    def test_rejected_release(self) -> None:
        def code(cwd, prompt):
            (cwd / "calc.py").write_text("def add(a, b):\n    return a + b\n")

        run, _ = self.run_pipeline(
            FakeProvider(code), lambda g, r: "rejected" if g["gate_type"] == "production_gate" else "approved"
        )
        self.assertEqual(run["status"], "rejected")

    def test_abort_cleans_up(self) -> None:
        def on_gate(gate, run):
            if gate["gate_type"] == "plan_approval":
                self.runner.abort_run(run["id"])
                return "rejected"
            return "approved"

        run, _ = self.run_pipeline(FakeProvider(lambda cwd, prompt: None), on_gate)
        self.assertEqual(run["status"], "aborted")
        self.assert_repo_untouched()

    def test_start_refuses_without_git_or_test_command(self) -> None:
        with self.assertRaises(ValueError):
            self.runner.start_run(title="x", repo_path=self.tmp.name, mode="claude_cli", test_command="true")
        with self.assertRaises(ValueError):
            self.runner.start_run(title="x", repo_path=str(self.repo), mode="claude_cli")
        self.assertEqual(self.store.list_runs(), [])


if __name__ == "__main__":
    unittest.main()
