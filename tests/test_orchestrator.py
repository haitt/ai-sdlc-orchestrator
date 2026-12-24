"""Automated test suite for the AI-Native SDLC Orchestrator."""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from orchestrator.config import DEFAULT_WORKFLOW_PATH, load_workflow
from orchestrator.db import StateStore
from orchestrator.event_bus import EventBus
from orchestrator.hooks import HookInstallError, HookProcessor, install_hooks_to_repo
from orchestrator.runner import PipelineRunner
from orchestrator.server import OrchestratorApp, create_server


class TestOrchestratorCore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.workflow = load_workflow(DEFAULT_WORKFLOW_PATH)
        self.store = StateStore(self.db_path)
        self.bus = EventBus()
        self.hooks = HookProcessor(self.store, self.bus, self.workflow)
        self.runner = PipelineRunner(self.store, self.bus, self.workflow)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_explore_read_only_guardrail_denies_write(self) -> None:
        resp = self.hooks.handle_claude_hook(
            {
                "hook_event_name": "PreToolUse",
                "agent_type": "Explore",
                "tool_name": "Write",
                "tool_input": {"file_path": "src/app.py"},
                "cwd": self.tmpdir.name,
            }
        )
        out = resp["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("read-only", out["permissionDecisionReason"])

    def test_model_switch_updates_main_session_badge(self) -> None:
        resp = self.hooks.handle_claude_hook(
            {
                "hook_event_name": "PostModelSwitch",
                "model": "claude-sonnet-4-6",
                "cwd": self.tmpdir.name,
            }
        )
        run = self.store.get_run(resp["run_id"])
        assert run is not None
        self.assertEqual(run["nodes"]["main_session"]["badge"], "SONNET · code")

    def test_production_gate_blocks_until_human_approves(self) -> None:
        result_holder: dict = {}

        def call_hook() -> None:
            result_holder["resp"] = self.hooks.handle_claude_hook(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": "Bash",
                    "tool_input": {"command": "git push origin main"},
                    "cwd": self.tmpdir.name,
                },
                block_for_gate=True,
                gate_timeout=5.0,
            )

        t = threading.Thread(target=call_hook)
        t.start()

        gate_id = None
        for _ in range(50):
            latest = self.store.get_latest_run()
            if latest and latest["gates"]:
                gate_id = latest["gates"][0]["id"]
                break
            time.sleep(0.05)

        self.assertIsNotNone(gate_id)
        assert gate_id is not None
        self.store.resolve_gate(gate_id, "approved", "LGTM ship it", "release_mgr")
        self.bus.resolve_gate_waiter(gate_id, "approved", "LGTM ship it")
        t.join(timeout=5.0)

        out = result_holder["resp"]["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "allow")

    def test_gate_decision_before_waiter_is_not_lost(self) -> None:
        self.bus.resolve_gate_waiter("g1", "approved")
        self.bus.register_gate_waiter("g1")
        result = self.bus.wait_for_gate("g1", timeout=1.0)
        assert result is not None
        self.assertEqual(result["decision"], "approved")

    def test_install_hooks_to_repo(self) -> None:
        res = install_hooks_to_repo(self.tmpdir.name, host="127.0.0.1", port=4321)
        self.assertTrue(res["ok"])
        settings_file = Path(res["settings_path"])
        self.assertTrue(settings_file.is_file())
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertIn("PreToolUse", data["hooks"])
        self.assertIn("PostModelSwitch", data["hooks"])

    def test_install_keeps_existing_hooks_and_is_idempotent(self) -> None:
        claude = Path(self.tmpdir.name) / ".claude"
        claude.mkdir()
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "./lint.sh"}]}
        old = {"type": "http", "url": "http://127.0.0.1:4321/api/hooks/claude"}
        (claude / "settings.json").write_text(
            json.dumps({"model": "opus", "hooks": {"PreToolUse": [mine, {"hooks": [old]}], "WorktreeCreate": [{"hooks": [old]}]}})
        )
        (claude / "settings.local.json").write_text(json.dumps({"hooks": {"PreToolUse": [mine]}}))

        install_hooks_to_repo(self.tmpdir.name, token="t1")
        install_hooks_to_repo(self.tmpdir.name, token="t2")

        local = json.loads((claude / "settings.local.json").read_text())["hooks"]
        self.assertEqual(local["PreToolUse"][0], mine)
        self.assertEqual(len(local["PreToolUse"]), 2)
        self.assertEqual(local["PreToolUse"][1]["hooks"][0]["headers"]["X-Orchestrator-Token"], "t2")
        self.assertNotIn("WorktreeCreate", local)
        shared = json.loads((claude / "settings.json").read_text())
        self.assertEqual(shared["model"], "opus")
        self.assertEqual(shared["hooks"], {"PreToolUse": [mine]})

    def test_install_refuses_broken_settings(self) -> None:
        claude = Path(self.tmpdir.name) / ".claude"
        claude.mkdir()
        (claude / "settings.json").write_text("{ broken")
        with self.assertRaises(HookInstallError):
            install_hooks_to_repo(self.tmpdir.name)
        self.assertEqual((claude / "settings.json").read_text(), "{ broken")
        self.assertFalse((claude / "settings.local.json").exists())

    def test_full_pipeline_simulation_with_gates_and_monitor_loop(self) -> None:
        run = self.runner.start_run(
            title="Test Full SDLC Loop",
            repo_path=self.tmpdir.name,
            mode="simulation",
            intent_text="Verify end-to-end orchestration",
            simulate_anomaly=True,
        )
        run_id = run["id"]

        approved_gates: set[str] = set()
        deadline = time.time() + 20.0
        while time.time() < deadline:
            cur = self.store.get_run(run_id)
            assert cur is not None
            for g in cur["gates"]:
                if g["status"] == "pending" and g["id"] not in approved_gates:
                    approved_gates.add(g["id"])
                    self.store.resolve_gate(g["id"], "approved", "approved in test", "tester")
                    self.bus.resolve_gate_waiter(g["id"], "approved", "approved in test")
            if cur["status"] == "completed":
                break
            time.sleep(0.1)

        final = self.store.get_run(run_id)
        assert final is not None
        self.assertEqual(final["status"], "completed")
        self.assertEqual(len(approved_gates), 3)
        self.assertIn("plan.md", final["artifacts"])
        self.assertIn("monitor_report.json", final["artifacts"])
        self.assertIn("diagnosis_intent.md", final["artifacts"])
        self.assertEqual(final["nodes"]["verifier"]["status"], "passed")
        self.assertEqual(final["nodes"]["claude_headless"]["status"], "passed")


class TestHTTPServer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.app = OrchestratorApp(
            host="127.0.0.1",
            port=0,
            db_path=Path(self.tmpdir.name) / "http_test.db",
            workflow_path=DEFAULT_WORKFLOW_PATH,
        )
        self.httpd = create_server(self.app)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmpdir.cleanup()

    def test_health_and_workflow_endpoints(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/api/health")
        r1 = conn.getresponse()
        health = json.loads(r1.read().decode("utf-8"))
        self.assertEqual(r1.status, 200)
        self.assertTrue(health["ok"])

        conn.request("GET", "/api/workflow")
        r2 = conn.getresponse()
        wf = json.loads(r2.read().decode("utf-8"))
        self.assertEqual(r2.status, 200)
        self.assertEqual(wf["name"], "ai-native-sdlc")
        self.assertEqual(len(wf["nodes"]), 12)
        conn.close()

    def _status(self, method: str, path: str, headers: dict[str, str]) -> int:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, body=b"{}" if method == "POST" else None, headers=headers)
        response = conn.getresponse()
        response.read()
        status = response.status
        conn.close()
        return status

    def test_post_requires_token_and_local_origin(self) -> None:
        token = {"X-Orchestrator-Token": self.app.token}
        path = "/api/gates/none/decide"
        self.assertEqual(self._status("POST", path, {}), 401)
        self.assertEqual(self._status("POST", path, {"X-Orchestrator-Token": "wrong"}), 401)
        self.assertEqual(self._status("POST", path, {**token, "Origin": "http://evil.example"}), 403)
        self.assertEqual(self._status("GET", "/api/hooks/config", {"Host": "evil.example"}), 403)
        # Authorised request reaches the handler: unknown gate is a 404.
        self.assertEqual(self._status("POST", path, token), 404)

    def test_index_carries_token(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", "/")
        body = conn.getresponse().read().decode("utf-8")
        conn.close()
        self.assertIn(self.app.token, body)


if __name__ == "__main__":
    unittest.main()
