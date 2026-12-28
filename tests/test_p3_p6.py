"""Tests for P3 (Antigravity pipeline), P4 (Web/Provider API & DB migration), P5 (Guardrails & agy_hook), and P6 (Post-release & recovery)."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.config import DEFAULT_WORKFLOW_PATH, PROJECT_ROOT, load_workflow
from orchestrator.db import StateStore
from orchestrator.event_bus import EventBus
from orchestrator.hooks import HookProcessor, generate_claude_settings, install_hooks_to_repo
from orchestrator.providers import AntigravityProvider, ProviderStatus, StepRequest
from orchestrator.providers.base import _try_parse_json
from orchestrator.runner import PipelineRunner
from orchestrator.server import OrchestratorApp, create_server


class TestP3AntigravityPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = AntigravityProvider()

    def test_build_settings_maps_read_only_and_write_roles(self) -> None:
        ro = self.provider._build_settings(
            StepRequest(prompt="x", cwd="/tmp", tools=["Read", "Grep", "Glob"], permission_mode="dontAsk", isolated=True)
        )
        self.assertIn("view_file(*)", ro["permissions"]["allow"])
        self.assertIn("write_file(*)", ro["permissions"]["deny"])
        self.assertIn("run_command(*)", ro["permissions"]["deny"])
        self.assertNotIn("disableAllHooks", ro)  # agy 1.6.4 rejects it

        rw = self.provider._build_settings(
            StepRequest(
                prompt="x",
                cwd="/tmp",
                tools=["Read", "Write", "Edit", "Bash"],
                permission_mode="acceptEdits",
                allowed_tools=["Bash(pytest -q)", "Bash(pytest -q *)"],
            )
        )
        self.assertIn("write_file(*)", rw["permissions"]["allow"])
        self.assertIn("replace_file_content(*)", rw["permissions"]["allow"])
        self.assertIn("run_command(pytest -q)", rw["permissions"]["allow"])
        self.assertNotIn("run_command(*)", rw["permissions"]["allow"])

    def test_try_parse_json_strips_markdown_fences(self) -> None:
        fenced = '```json\n{"verdict": "pass", "findings": []}\n```'
        parsed = _try_parse_json(fenced)
        self.assertEqual(parsed, {"verdict": "pass", "findings": []})


class TestP5GuardrailsAndAgyHook(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.workflow = load_workflow(DEFAULT_WORKFLOW_PATH)
        self.store = StateStore(Path(self.tmpdir.name) / "test.db")
        self.bus = EventBus()
        self.hooks = HookProcessor(self.store, self.bus, self.workflow)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_claude_settings_has_on_failure_block_and_session_start_matcher(self) -> None:
        cfg = generate_claude_settings("127.0.0.1", 4321, "tok")
        pre = cfg["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(pre["onFailure"], "block")
        self.assertEqual(cfg["hooks"]["SessionStart"][0]["matcher"], ".*")

    def test_agy_hook_script_fails_closed_with_exit_zero_when_server_down(self) -> None:
        script = PROJECT_ROOT / "scripts" / "agy_hook.py"
        payload = json.dumps({
            "hookEventName": "PreToolUse",
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
            "cwd": self.tmpdir.name,
        })
        proc = subprocess.run(
            [sys.executable, str(script), "--url", "http://127.0.0.1:59999/api/hooks/agy", "--timeout", "1"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0)
        out = json.loads(proc.stdout)
        self.assertEqual(out["decision"], "deny")
        self.assertIn("unreachable", out["reason"].lower())

    def test_agy_hook_blocks_git_push_main_and_explore_write_file(self) -> None:
        deny_resp = self.hooks.handle_agy_hook(
            {
                "hookEventName": "PreToolUse",
                "agent_type": "Explore",
                "toolCall": {"name": "write_file", "args": {"Path": "app.py"}},
                "cwd": self.tmpdir.name,
            }
        )
        self.assertEqual(deny_resp["hookSpecificOutput"]["permissionDecision"], "deny")

        gate_resp = self.hooks.handle_agy_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
                "cwd": self.tmpdir.name,
            },
            block_for_gate=False,
        )
        self.assertEqual(gate_resp["hookSpecificOutput"]["permissionDecision"], "ask")

        # Narrowed deploy pattern should not trigger on benign text
        ok_resp = self.hooks.handle_agy_hook(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cat deploy_notes.md"}},
                "cwd": self.tmpdir.name,
            },
            block_for_gate=False,
        )
        self.assertEqual(ok_resp["status"], "ok")

    def test_install_hooks_writes_both_claude_and_agy(self) -> None:
        res = install_hooks_to_repo(self.tmpdir.name, host="127.0.0.1", port=4321, token="secret")
        self.assertTrue(Path(res["settings_path"]).is_file())
        self.assertTrue(Path(res["agy_hooks_path"]).is_file())
        agy_cfg = json.loads(Path(res["agy_hooks_path"]).read_text(encoding="utf-8"))
        self.assertIn("PreToolUse", agy_cfg["hooks"])
        self.assertGreater(agy_cfg["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"], 120)


class TestP4AndP6ServerAndMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "state.db"
        self.app = OrchestratorApp(host="127.0.0.1", port=0, db_path=self.db_path)
        self.server = create_server(self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmpdir.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"X-Orchestrator-Token": self.app.token, "Content-Type": "application/json"}
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_get_providers_and_gate_provider_switch(self) -> None:
        with patch.object(
            self.app.runner,
            "provider_factory",
            side_effect=lambda name: type(
                "Stub",
                (),
                {
                    "check_status": lambda self: ProviderStatus(name=name, installed=True, authenticated=True, version="1.0"),
                    "list_models": lambda self: [],
                },
            )(),
        ):
            status, data = self._req("GET", "/api/providers")
            self.assertEqual(status, 200)
            self.assertIn("claude", data["providers"])
            self.assertIn("antigravity", data["providers"])

            run = self.app.store.create_run("r1", self.tmpdir.name, "live", "intent", self.app.workflow["nodes"])
            # Not at gate -> 409
            st1, _ = self._req("POST", f"/api/runs/{run['id']}/provider", {"provider": "antigravity"})
            self.assertEqual(st1, 409)

            # At gate -> 200
            self.app.store.update_run_status(run["id"], "waiting_approval")
            st2, updated = self._req("POST", f"/api/runs/{run['id']}/provider", {"provider": "antigravity"})
            self.assertEqual(st2, 200)
            self.assertEqual(updated["provider"], "antigravity")

    def test_mark_interrupted_runs_and_monitor_check_cmd(self) -> None:
        run = self.app.store.create_run("r2", self.tmpdir.name, "simulation", "intent", self.app.workflow["nodes"])
        marked = self.app.store.mark_interrupted_runs()
        self.assertIn(run["id"], marked)
        loaded = self.app.store.get_run(run["id"])
        assert loaded is not None
        self.assertEqual(loaded["status"], "interrupted")

        monitor_script = PROJECT_ROOT / "scripts" / "monitor.py"
        ok_proc = subprocess.run(
            [sys.executable, str(monitor_script), "--repo", self.tmpdir.name, "--check-cmd", "true"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(ok_proc.returncode, 0)
        fail_proc = subprocess.run(
            [sys.executable, str(monitor_script), "--repo", self.tmpdir.name, "--check-cmd", "false"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(fail_proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
