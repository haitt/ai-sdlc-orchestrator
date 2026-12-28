"""Unit tests for the provider abstraction layer and real CLI stream-json fixtures."""

from __future__ import annotations

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from orchestrator.config import DEFAULT_WORKFLOW_PATH, load_workflow
from orchestrator.providers import (
    AntigravityProvider,
    ClaudeProvider,
    ModelInfo,
    ProviderEvent,
    StepRequest,
    get_provider,
)
from orchestrator.providers.antigravity import parse_agy_models_output

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _parse_fixture(provider, filename: str) -> list[ProviderEvent]:
    events: list[ProviderEvent] = []
    text = (FIXTURES_DIR / filename).read_text(encoding="utf-8")
    for line in text.splitlines():
        events.extend(provider.parse_stream_line(line))
    return events


class TestClaudeProvider(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = ClaudeProvider()

    def test_parse_claude_simple_ok_fixture(self) -> None:
        events = _parse_fixture(self.provider, "claude_simple_ok.jsonl")
        types = [e.type for e in events]
        self.assertEqual(types, ["text", "usage", "result"])
        self.assertEqual(events[0].text, "OK")
        self.assertEqual(events[1].input_tokens, 2)
        self.assertEqual(events[1].output_tokens, 4)
        self.assertAlmostEqual(events[1].cost_usd or 0.0, 0.00245364, places=6)
        self.assertEqual(events[2].text, "OK")

        agg = self.provider._aggregate_events(events, 0, "")
        self.assertEqual(agg.text, "OK")
        self.assertEqual(agg.input_tokens, 2)
        self.assertEqual(agg.output_tokens, 4)
        self.assertEqual(agg.denied_actions, [])

    def test_parse_claude_tool_use_and_permission_denial(self) -> None:
        lines = [
            json.dumps({
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "Write", "input": {"file_path": "a.py"}},
                    ]
                },
            }),
            json.dumps({
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "content": "denied", "is_error": True},
                    ]
                },
            }),
            json.dumps({
                "type": "result",
                "result": "",
                "is_error": False,
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "permission_denials": [{"tool_name": "Write", "reason": "read-only mode"}],
            }),
        ]
        events: list[ProviderEvent] = []
        for line in lines:
            events.extend(self.provider.parse_stream_line(line))

        self.assertEqual([e.type for e in events], ["tool_call", "tool_result", "usage", "permission_denied", "result"])
        self.assertEqual(events[0].tool_name, "Write")
        self.assertTrue(events[1].is_error)
        self.assertEqual(events[3].tool_name, "Write")
        agg = self.provider._aggregate_events(events, 0, "")
        self.assertEqual(agg.denied_actions, ["Write"])

    def test_tier_mapping_uses_aliases(self) -> None:
        self.assertEqual(self.provider.resolve_tier("plan"), "opus")
        self.assertEqual(self.provider.resolve_tier("code"), "sonnet")
        self.assertEqual(self.provider.resolve_tier("explore"), "haiku")
        self.assertEqual(self.provider.resolve_tier("review"), "sonnet")

    def test_build_command_flags(self) -> None:
        req = StepRequest(
            prompt="hello",
            cwd="/tmp",
            tier="explore",
            read_only=True,
            blocked_tools=["Write", "Bash"],
            json_schema={"type": "object"},
            max_budget_usd=0.5,
        )
        with patch("orchestrator.providers.claude.find_claude_binary", return_value="/usr/local/bin/claude"):
            cmd = self.provider.build_command(req)
        self.assertIn("haiku", cmd)
        self.assertIn("--allowedTools", cmd)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1 :][:3], ["Read", "Grep", "Glob"])
        self.assertIn("--disallowedTools", cmd)
        self.assertIn("Write,Bash", cmd)
        self.assertIn("--json-schema", cmd)
        self.assertIn("--max-budget-usd", cmd)


class TestAntigravityProvider(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = AntigravityProvider()

    def test_parse_agy_worktree_success_fixture(self) -> None:
        events = _parse_fixture(self.provider, "agy_worktree_success.jsonl")
        tool_calls = [e for e in events if e.type == "tool_call"]
        tool_results = [e for e in events if e.type == "tool_result"]
        denied = [e for e in events if e.type == "permission_denied"]
        results = [e for e in events if e.type == "result"]

        self.assertEqual([e.tool_name for e in tool_calls], ["write_file", "run_command"])
        self.assertEqual(len(tool_results), 2)
        self.assertTrue(all(not e.is_error for e in tool_results))
        self.assertEqual(denied, [])
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].is_error)

        agg = self.provider._aggregate_events(events, 0, "")
        self.assertEqual(agg.input_tokens, 14708)
        self.assertEqual(agg.output_tokens, 264)
        self.assertIn("wt_test.txt", agg.text)

    def test_parse_agy_permission_denied_fixture(self) -> None:
        events = _parse_fixture(self.provider, "agy_permission_denied.jsonl")
        denied = [e for e in events if e.type == "permission_denied"]
        tool_errors = [e for e in events if e.type == "tool_result" and e.is_error]

        self.assertGreaterEqual(len(denied), 1)
        self.assertEqual(denied[0].tool_name, "write_file")
        self.assertEqual(len(tool_errors), 1)
        self.assertIn("permission check failed", tool_errors[0].tool_output)

        agg = self.provider._aggregate_events(events, 0, "")
        self.assertEqual(agg.denied_actions, ["write_file"])

    def test_parse_agy_models_output_with_spinner(self) -> None:
        sample = (
            "\r⠋ Fetching available models...\r⠙ Fetching available models...\r"
            "gemini-4-neon-high            Gemini Neon (High)\n"
            "gemini-4-neon-medium          Gemini Neon (Medium)\n"
            "gemini-helium-low             Gemini Helium (Low)\n"
            "gemini-pro-orchestrator-neon  Orchestrator (Neon)\n"
        )
        models = parse_agy_models_output(sample)
        self.assertEqual(len(models), 4)
        self.assertEqual(models[0], ModelInfo(id="gemini-4-neon-high", label="Gemini Neon (High)"))

        self.assertEqual(self.provider.resolve_tier("plan", models), "gemini-pro-orchestrator-neon")
        self.assertEqual(self.provider.resolve_tier("code", models), "gemini-4-neon-medium")
        self.assertEqual(self.provider.resolve_tier("explore", models), "gemini-helium-low")
        self.assertEqual(self.provider.resolve_tier("review", models), "gemini-4-neon-high")

    def test_build_command_uses_settings_not_skip_permissions(self) -> None:
        req = StepRequest(
            prompt="code task",
            cwd="/tmp/wt",
            model="gemini-4-neon-medium",
            allowed_tools=["write_file", "run_command(pytest *)"],
            blocked_tools=["run_command(git push *)"],
            timeout_seconds=120,
            json_schema={"type": "object"},
        )
        with patch("orchestrator.providers.antigravity.find_agy_binary", return_value="/usr/local/bin/agy"):
            cmd = self.provider.build_command(req)
        self.assertNotIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--print-timeout", cmd)
        self.assertIn("120s", cmd)
        self.assertIn("--settings", cmd)
        settings_idx = cmd.index("--settings") + 1
        settings = json.loads(cmd[settings_idx])
        self.assertEqual(settings["permissions"]["allow"], ["write_file(*)", "run_command(pytest *)"])
        self.assertEqual(settings["permissions"]["deny"], ["run_command(git push *)", "command(*)"])


class TestWorkflowTiersAndRegistry(unittest.TestCase):
    def test_get_provider(self) -> None:
        self.assertIsInstance(get_provider("claude"), ClaudeProvider)
        self.assertIsInstance(get_provider("antigravity"), AntigravityProvider)
        self.assertIsInstance(get_provider("gemini"), AntigravityProvider)
        with self.assertRaises(ValueError):
            get_provider("unknown")

    def test_workflow_nodes_declare_valid_tiers_and_claude_aliases(self) -> None:
        wf = load_workflow(DEFAULT_WORKFLOW_PATH)
        for key in ("opus", "sonnet", "haiku"):
            self.assertEqual(wf["models"][key]["cli_model"], key)

        valid_tiers = {"plan", "code", "explore", "review"}
        ai_types = {"orchestrator", "agent", "worktree_agent", "verifier", "headless_agent"}
        for node in wf["nodes"]:
            if node["type"] in ai_types:
                self.assertIn("tier", node, f"Node {node['id']} missing tier")
                self.assertIn(node["tier"], valid_tiers)


if __name__ == "__main__":
    unittest.main()
