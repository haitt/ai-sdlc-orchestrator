"""Claude Code CLI provider adapter."""

from __future__ import annotations

import json
import subprocess
from typing import Any

from ..config import find_claude_binary
from .base import BaseProvider, ModelInfo, ProviderEvent, ProviderStatus, StepRequest, split_effort

CLAUDE_TIER_MAP: dict[str, str] = {
    "plan": "opus",
    "code": "sonnet",
    "explore": "haiku",
    "review": "sonnet",
}

EFFORTS = ["low", "medium", "high", "xhigh", "max"]
NO_XHIGH = ["low", "medium", "high", "max"]

CLAUDE_MODELS: list[ModelInfo] = [
    ModelInfo(id="opus", label="Opus (mới nhất)", tier="plan", efforts=EFFORTS),
    ModelInfo(id="sonnet", label="Sonnet (mới nhất)", tier="code", efforts=EFFORTS),
    ModelInfo(id="haiku", label="Haiku (mới nhất)", tier="explore", efforts=EFFORTS),
    ModelInfo(id="claude-opus-5-6", label="Opus 5.6", efforts=EFFORTS),
    ModelInfo(id="claude-opus-5-5", label="Opus 5.5", efforts=EFFORTS),
    ModelInfo(id="claude-opus-5", label="Opus 5", efforts=EFFORTS),
    ModelInfo(id="claude-opus-4-8", label="Opus 4.8", efforts=EFFORTS),
    ModelInfo(id="claude-opus-4-7", label="Opus 4.7", efforts=EFFORTS),
    ModelInfo(id="claude-opus-4-6", label="Opus 4.6", efforts=NO_XHIGH),
    ModelInfo(id="claude-opus-4-5", label="Opus 4.5 (ngừng 22/01/2027)", efforts=["low", "medium", "high"]),
    ModelInfo(id="claude-sonnet-5-6", label="Sonnet 5.6", efforts=EFFORTS),
    ModelInfo(id="claude-sonnet-5-5", label="Sonnet 5.5", efforts=EFFORTS),
    ModelInfo(id="claude-sonnet-5", label="Sonnet 5", efforts=EFFORTS),
    ModelInfo(id="claude-sonnet-4-6", label="Sonnet 4.6", efforts=NO_XHIGH),
    ModelInfo(id="claude-haiku-5-5", label="Haiku 5.5", efforts=EFFORTS),
    ModelInfo(id="claude-haiku-4-5", label="Haiku 4.5"),
    ModelInfo(id="claude-fable-5-2", label="Fable 5.2 (cần usage credits)", efforts=EFFORTS),
    ModelInfo(id="claude-fable-5-1", label="Fable 5.1 (cần usage credits)", efforts=EFFORTS),
    ModelInfo(id="claude-fable-5", label="Fable 5 (cần usage credits)", efforts=EFFORTS),
]

READ_ONLY_TOOLS = ["Read", "Grep", "Glob"]


class ClaudeProvider(BaseProvider):
    """Adapter for `claude -p --output-format stream-json`."""

    name = "claude"

    def check_status(self) -> ProviderStatus:
        binary = find_claude_binary()
        if not binary:
            return ProviderStatus(
                name=self.name,
                installed=False,
                authenticated=False,
                reason="Claude Code CLI (`claude`) not found in PATH.",
            )

        version: str | None = None
        try:
            ver_proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
            if ver_proc.returncode == 0:
                version = ver_proc.stdout.strip().splitlines()[0]
        except Exception:
            pass

        authenticated = False
        reason = ""
        try:
            auth_proc = subprocess.run([binary, "auth", "status"], capture_output=True, text=True, timeout=8)
            if auth_proc.returncode == 0 and auth_proc.stdout.strip():
                data = json.loads(auth_proc.stdout)
                authenticated = bool(data.get("loggedIn"))
                if not authenticated:
                    reason = "Not logged in. Run `claude login`."
            else:
                reason = (auth_proc.stderr or auth_proc.stdout or "Failed to check auth status").strip()[:200]
        except Exception as exc:
            reason = f"Auth check failed: {exc}"

        return ProviderStatus(
            name=self.name,
            installed=True,
            authenticated=authenticated,
            binary_path=binary,
            version=version,
            reason=reason,
        )

    def list_models(self) -> list[ModelInfo]:
        return list(CLAUDE_MODELS)

    def resolve_tier(self, tier: str, models: list[ModelInfo] | None = None) -> str:
        return CLAUDE_TIER_MAP.get(tier.strip().lower(), "sonnet")

    def build_command(self, req: StepRequest) -> list[str]:
        binary = find_claude_binary()
        if not binary:
            raise RuntimeError("Claude Code CLI (`claude`) not found in PATH.")

        model, effort = split_effort(req.model or "")
        model = model or self.resolve_tier(req.tier or "code")
        cmd = [
            binary,
            "-p",
            req.prompt,
            "--model",
            model,
            "--output-format",
            "stream-json",
            "--verbose",
        ]

        if effort:
            cmd.extend(["--effort", effort])

        if req.tools:
            cmd.extend(["--tools", ",".join(req.tools)])
        if req.permission_mode:
            cmd.extend(["--permission-mode", req.permission_mode])
        if req.isolated:
            cmd.extend(["--strict-mcp-config", "--settings", json.dumps({"disableAllHooks": True})])

        allowed = list(req.allowed_tools)
        if req.read_only and not allowed:
            allowed = list(READ_ONLY_TOOLS)
        if allowed:
            # One argument per rule: a Bash rule may itself contain commas.
            cmd.extend(["--allowedTools", *allowed])

        if req.blocked_tools:
            cmd.extend(["--disallowedTools", ",".join(req.blocked_tools)])

        if req.json_schema is not None:
            schema_arg = req.json_schema if isinstance(req.json_schema, str) else json.dumps(req.json_schema)
            cmd.extend(["--json-schema", schema_arg])

        if req.max_budget_usd is not None:
            cmd.extend(["--max-budget-usd", str(req.max_budget_usd)])

        return cmd

    def parse_stream_line(self, line: str) -> list[ProviderEvent]:
        stripped = line.strip()
        if not stripped:
            return []
        try:
            msg: dict[str, Any] = json.loads(stripped)
        except json.JSONDecodeError:
            return []

        events: list[ProviderEvent] = []
        mtype = msg.get("type", "")

        if mtype == "assistant":
            content = (msg.get("message") or {}).get("content") or []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    txt = str(block.get("text") or "")
                    if txt:
                        events.append(ProviderEvent(type="text", text=txt, raw=block))
                elif btype == "tool_use":
                    events.append(
                        ProviderEvent(
                            type="tool_call",
                            tool_name=str(block.get("name") or ""),
                            tool_input=dict(block.get("input") or {}),
                            raw=block,
                        )
                    )

        elif mtype == "user":
            content = (msg.get("message") or {}).get("content") or []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    raw_out = block.get("content")
                    out_str = raw_out if isinstance(raw_out, str) else json.dumps(raw_out)
                    events.append(
                        ProviderEvent(
                            type="tool_result",
                            tool_name=str(block.get("tool_use_id") or ""),
                            tool_output=out_str,
                            is_error=bool(block.get("is_error")),
                            raw=block,
                        )
                    )

        elif mtype == "result":
            usage = msg.get("usage") or {}
            out_details = usage.get("output_tokens_details") or {}
            cost = msg.get("total_cost_usd")
            events.append(
                ProviderEvent(
                    type="usage",
                    input_tokens=int(usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    cache_read_tokens=int(usage.get("cache_read_input_tokens") or 0),
                    cache_creation_tokens=int(usage.get("cache_creation_input_tokens") or 0),
                    thinking_tokens=int(out_details.get("thinking_tokens") or 0),
                    is_total_usage=True,
                    cost_usd=float(cost) if cost is not None else None,
                    raw=msg,
                )
            )

            for denial in msg.get("permission_denials") or []:
                if isinstance(denial, dict):
                    events.append(
                        ProviderEvent(
                            type="permission_denied",
                            tool_name=str(denial.get("tool_name") or denial.get("tool") or ""),
                            reason=str(denial.get("reason") or "Permission denied"),
                            raw=denial,
                        )
                    )
                else:
                    events.append(
                        ProviderEvent(
                            type="permission_denied",
                            reason=str(denial),
                            raw={"value": denial},
                        )
                    )

            events.append(
                ProviderEvent(
                    type="result",
                    text=str(msg.get("result") or ""),
                    is_error=bool(msg.get("is_error")),
                    raw=msg,
                )
            )

        return events
