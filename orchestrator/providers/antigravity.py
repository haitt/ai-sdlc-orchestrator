"""Antigravity (`agy`) CLI provider adapter."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .base import BaseProvider, ModelInfo, ProviderEvent, ProviderStatus, StepRequest

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
MODEL_LINE_RE = re.compile(r"^([a-z0-9][a-z0-9._-]+)\s{2,}(.+)$")

READ_ONLY_AGY_TOOLS = ["view_file", "grep_search", "find_by_name", "list_dir"]


def find_agy_binary() -> str | None:
    """Locate Antigravity CLI (`agy`) binary across standard macOS install paths."""
    env_bin = os.environ.get("AGY_BIN")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin

    found = shutil.which("agy")
    if found:
        return found

    home = Path.home()
    candidates = [
        home / ".local" / "bin" / "agy",
        Path("/opt/homebrew/bin/agy"),
        Path("/usr/local/bin/agy"),
    ]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def parse_agy_models_output(output: str) -> list[ModelInfo]:
    """Parse `agy models` stdout (handling spinner/CR lines) into ModelInfo entries."""
    models: list[ModelInfo] = []
    seen: set[str] = set()
    for raw_line in output.replace("\r", "\n").splitlines():
        clean = ANSI_RE.sub("", raw_line).strip()
        if not clean:
            continue
        match = MODEL_LINE_RE.match(clean)
        if not match:
            continue
        model_id, label = match.group(1).strip(), match.group(2).strip()
        if model_id in seen:
            continue
        seen.add(model_id)
        models.append(ModelInfo(id=model_id, label=label))
    return models


class AntigravityProvider(BaseProvider):
    """Adapter for `agy -p --output-format stream-json`."""

    name = "antigravity"

    def __init__(self) -> None:
        super().__init__()
        self._cached_models: list[ModelInfo] | None = None

    def check_status(self) -> ProviderStatus:
        binary = find_agy_binary()
        if not binary:
            return ProviderStatus(
                name=self.name,
                installed=False,
                authenticated=False,
                reason="Antigravity CLI (`agy`) not found in PATH.",
            )

        version: str | None = None
        try:
            ver_proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
            if ver_proc.returncode == 0:
                version = ver_proc.stdout.strip().splitlines()[0]
        except Exception:
            pass

        try:
            models = self.list_models()
            authenticated = len(models) > 0
            reason = "" if authenticated else "No models returned; run `agy login`."
        except Exception as exc:
            authenticated = False
            reason = f"Failed to query `agy models`: {exc}"

        return ProviderStatus(
            name=self.name,
            installed=True,
            authenticated=authenticated,
            binary_path=binary,
            version=version,
            reason=reason,
        )

    def list_models(self) -> list[ModelInfo]:
        binary = find_agy_binary()
        if not binary:
            return []
        proc = subprocess.run([binary, "models"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"agy models failed ({proc.returncode}): {err[:200]}")
        models = parse_agy_models_output(proc.stdout)
        self._cached_models = models
        return models

    def resolve_tier(self, tier: str, models: list[ModelInfo] | None = None) -> str:
        """Select an appropriate Gemini model dynamically from `agy models` for the given tier."""
        available = models if models is not None else (self._cached_models or self.list_models())
        if not available:
            raise RuntimeError("No models available from `agy models`.")

        gemini_models = [m for m in available if m.id.startswith("gemini-")]
        pool = gemini_models or available
        normalized = tier.strip().lower()

        preference_patterns: dict[str, list[str]] = {
            "plan": ["orchestrator", "-high", "-xhigh", "-medium"],
            "code": ["-medium", "-high", "neon", "hydrogen"],
            "explore": ["helium-low", "-low", "helium-medium", "-medium"],
            "review": ["-high", "-medium", "carbon", "neon"],
        }
        for pattern in preference_patterns.get(normalized, ["-medium", "-high"]):
            for model in pool:
                if pattern in model.id:
                    return model.id
        return pool[0].id

    def build_command(self, req: StepRequest) -> list[str]:
        binary = find_agy_binary()
        if not binary:
            raise RuntimeError("Antigravity CLI (`agy`) not found in PATH.")

        model = req.model or self.resolve_tier(req.tier or "code")
        cmd = [
            binary,
            "-p",
            req.prompt,
            "--model",
            model,
            "--output-format",
            "stream-json",
        ]

        if req.timeout_seconds and req.timeout_seconds > 0:
            cmd.extend(["--print-timeout", f"{int(req.timeout_seconds)}s"])

        if req.json_schema is not None:
            schema_arg = req.json_schema if isinstance(req.json_schema, str) else json.dumps(req.json_schema)
            cmd.extend(["--json-schema", schema_arg])

        settings_obj = self._build_settings(req)
        if settings_obj:
            cmd.extend(["--settings", json.dumps(settings_obj)])

        return cmd

    def _build_settings(self, req: StepRequest) -> dict[str, Any]:
        """Build session-only `--settings` permissions without using --dangerously-skip-permissions."""
        allow_rules: list[str] = []
        deny_rules: list[str] = []

        tools = list(req.allowed_tools)
        if req.read_only and not tools:
            tools = list(READ_ONLY_AGY_TOOLS)

        for tool in tools:
            if "(" in tool:
                allow_rules.append(tool)
            else:
                allow_rules.append(f"{tool}(*)")

        for blocked in req.blocked_tools:
            if "(" in blocked:
                deny_rules.append(blocked)
            else:
                deny_rules.append(f"{blocked}(*)")

        perms: dict[str, Any] = {}
        if allow_rules:
            perms["allow"] = allow_rules
        if deny_rules:
            perms["deny"] = deny_rules
        return {"permissions": perms} if perms else {}

    def parse_stream_line(self, line: str) -> list[ProviderEvent]:
        stripped = line.strip()
        if not stripped:
            return []
        try:
            msg: dict[str, Any] = json.loads(stripped)
        except json.JSONDecodeError:
            return []

        events: list[ProviderEvent] = []
        ev_name = msg.get("event", "")

        if ev_name == "step_update":
            su = msg.get("step_update") or {}
            stype = su.get("step_type", "")
            state = su.get("state", "")

            if stype == "agent_response":
                delta = su.get("text_delta")
                if delta:
                    events.append(ProviderEvent(type="text", text=str(delta), raw=su))
                usage = su.get("usage")
                if state == "DONE" and isinstance(usage, dict):
                    events.append(
                        ProviderEvent(
                            type="usage",
                            input_tokens=int(usage.get("input_tokens") or 0),
                            output_tokens=int(usage.get("output_tokens") or 0),
                            cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                            thinking_tokens=int(usage.get("thinking_tokens") or 0),
                            raw=su,
                        )
                    )

            elif stype == "tool":
                tool_name = str(su.get("tool_name") or "")
                tinfo = su.get("tool_info") or {}
                params = dict(tinfo.get("parameters") or {})
                if state == "ACTIVE":
                    events.append(
                        ProviderEvent(
                            type="tool_call",
                            tool_name=tool_name,
                            tool_input=params,
                            raw=su,
                        )
                    )
                elif state == "DONE":
                    events.append(
                        ProviderEvent(
                            type="tool_result",
                            tool_name=tool_name,
                            tool_output=str(tinfo.get("output") or ""),
                            is_error=False,
                            raw=su,
                        )
                    )
                elif state == "ERROR":
                    err_obj = tinfo.get("error") or {}
                    err_msg = str(err_obj.get("message") or tinfo.get("output") or "Tool error")
                    if "permission" in err_msg.lower() or "denied" in err_msg.lower():
                        events.append(
                            ProviderEvent(
                                type="permission_denied",
                                tool_name=tool_name,
                                reason=err_msg,
                                raw=su,
                            )
                        )
                    events.append(
                        ProviderEvent(
                            type="tool_result",
                            tool_name=tool_name,
                            tool_output=err_msg,
                            is_error=True,
                            raw=su,
                        )
                    )

        elif ev_name == "result":
            res = msg.get("result") or {}
            usage = res.get("usage") or {}
            if isinstance(usage, dict) and usage:
                events.append(
                    ProviderEvent(
                        type="usage",
                        input_tokens=int(usage.get("input_tokens") or 0),
                        output_tokens=int(usage.get("output_tokens") or 0),
                        cache_read_tokens=int(usage.get("cache_read_tokens") or 0),
                        thinking_tokens=int(usage.get("thinking_tokens") or 0),
                        is_total_usage=True,
                        raw=res,
                    )
                )

            for denied in res.get("denied_actions") or []:
                if isinstance(denied, dict):
                    action = str(denied.get("action") or "")
                    display = str(denied.get("display_name") or "")
                    events.append(
                        ProviderEvent(
                            type="permission_denied",
                            tool_name=action,
                            reason=f"Action denied in headless mode: {action} ({display})".strip(),
                            raw=denied,
                        )
                    )

            events.append(
                ProviderEvent(
                    type="result",
                    text=str(res.get("response") or ""),
                    is_error=res.get("status") != "SUCCESS",
                    raw=res,
                )
            )

        return events
