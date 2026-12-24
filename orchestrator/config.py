"""Configuration loader and path helpers for the AI SDLC Orchestrator."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKFLOW_PATH = PROJECT_ROOT / "workflow.json"
DEFAULT_DB_PATH = PROJECT_ROOT / ".orchestrator" / "state.db"
DEFAULT_TOKEN_PATH = PROJECT_ROOT / ".orchestrator" / "token"
DEFAULT_WEB_DIR = PROJECT_ROOT / "web"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 4321


def load_workflow(path: Path | str | None = None) -> dict[str, Any]:
    wf_path = Path(path) if path else DEFAULT_WORKFLOW_PATH
    with wf_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def find_claude_binary() -> str | None:
    """Locate Claude Code CLI binary across standard macOS install paths."""
    env_bin = os.environ.get("CLAUDE_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    found = shutil.which("claude")
    if found:
        return found

    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "claude",
        home / ".claude" / "local" / "claude",
        Path("/opt/homebrew/bin/claude"),
        Path("/usr/local/bin/claude"),
        home / ".npm-global" / "bin" / "claude",
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def estimate_cost(workflow: dict[str, Any], model_key: str, input_tokens: int, output_tokens: int) -> float:
    models = workflow.get("models", {})
    info = models.get(model_key, {})
    in_rate = float(info.get("input_per_1m", 0.0))
    out_rate = float(info.get("output_per_1m", 0.0))
    return round((input_tokens / 1_000_000.0) * in_rate + (output_tokens / 1_000_000.0) * out_rate, 6)
