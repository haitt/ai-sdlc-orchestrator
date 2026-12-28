import unittest

from orchestrator.providers import StepRequest
from orchestrator.providers.antigravity import AntigravityProvider, parse_agy_models_output
from orchestrator.providers.claude import ClaudeProvider


def flag(cmd, name):
    return cmd[cmd.index(name) + 1] if name in cmd else None


class ModelSelectionTest(unittest.TestCase):
    def test_agy_models_separated_by_tab_or_spaces(self):
        out = "gemini-4-neon-high\tGemini Neon (High)\ngemini-helium-low   Gemini Helium (Low)\n"
        self.assertEqual(
            [(m.id, m.label) for m in parse_agy_models_output(out)],
            [("gemini-4-neon-high", "Gemini Neon (High)"), ("gemini-helium-low", "Gemini Helium (Low)")],
        )

    def test_effort_suffix_becomes_a_flag(self):
        for provider in (ClaudeProvider(), AntigravityProvider()):
            cmd = provider.build_command(StepRequest(prompt="p", cwd=".", model="some-model@high"))
            self.assertEqual((flag(cmd, "--model"), flag(cmd, "--effort")), ("some-model", "high"))

    def test_no_effort_flag_by_default(self):
        cmd = ClaudeProvider().build_command(StepRequest(prompt="p", cwd=".", model="sonnet"))
        self.assertNotIn("--effort", cmd)

    def test_agy_agents_never_get_a_shell(self):
        for request in (
            StepRequest(prompt="p", cwd=".", read_only=True),
            StepRequest(prompt="p", cwd=".", tools=["Edit", "Bash"], allowed_tools=["Bash(pytest)"]),
        ):
            self.assertIn("command(*)", AntigravityProvider()._build_settings(request)["permissions"]["deny"])


if __name__ == "__main__":
    unittest.main()
