"""Claude Code Hook processor, guardrail enforcer, and .claude/settings.json generator."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from .auth import TOKEN_HEADER
from .config import DEFAULT_HOST, DEFAULT_PORT, PROJECT_ROOT
from .db import StateStore
from .event_bus import EventBus


DEFAULT_GATE_PATTERNS = [
    r"git\s+push\s+.*\b(main|master|prod|production)\b",
    r"\bdeploy(?:\s+(?:to\s+)?(?:prod|production|staging)|\s+--prod)\b",
    r"\bkubectl\s+apply\b",
    r"\bterraform\s+apply\b",
    r"\bnpm\s+publish\b",
    r"\bgh\s+release\s+create\b",
]

SHELL_TOOLS = {"Bash", "run_command"}
WRITE_TOOLS = {
    "Write",
    "Edit",
    "MultiEdit",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}


def get_gate_patterns(workflow: dict[str, Any] | None = None) -> list[str]:
    """Read production_gate.protected_patterns from workflow.json, with safe fallback."""
    if workflow:
        for node in workflow.get("nodes", []):
            if node.get("id") == "production_gate" and isinstance(node.get("protected_patterns"), list):
                pats = [str(p) for p in node["protected_patterns"] if p]
                if pats:
                    return pats
    return list(DEFAULT_GATE_PATTERNS)


def build_hook_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, provider: str = "claude") -> str:
    scheme = "http"
    return f"{scheme}://{host}:{port}/api/hooks/{provider}"


def infer_node_from_hook(payload: dict[str, Any], workflow: dict[str, Any] | None = None) -> str:
    """Map an incoming hook payload to a topology node ID."""
    event_name = str(payload.get("hook_event_name") or payload.get("event") or "")
    agent_type = str(payload.get("agent_type") or payload.get("subagent_type") or "").lower()
    cwd = str(payload.get("cwd") or "").lower()
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") or {}
    cmd = str(tool_input.get("command") or tool_input.get("CommandLine") or "")

    if event_name == "PreToolUse" and tool_name in SHELL_TOOLS:
        for pat in get_gate_patterns(workflow):
            if re.search(pat, cmd, re.IGNORECASE):
                return "production_gate"

    if "worktree_a" in cwd or "task-1" in cwd or "task_a" in cwd:
        return "worktree_a"
    if "worktree_b" in cwd or "task-2" in cwd or "task_b" in cwd:
        return "worktree_b"

    if "explore" in agent_type or "haiku" in agent_type:
        return "explore"
    if "verif" in agent_type or "test" in agent_type:
        return "verifier"
    if "review" in agent_type or "pr" in agent_type:
        return "code_review"
    if "security" in agent_type or "scan" in agent_type or "mythos" in agent_type:
        return "security_scan"
    if "diagnose" in agent_type or "headless" in agent_type:
        return "claude_headless"

    file_path = str(tool_input.get("file_path") or tool_input.get("path") or "").lower()
    if file_path.endswith("plan.md"):
        return "plan_md"
    if file_path.endswith("intent.md") or file_path.endswith("spec.md"):
        return "human_intent"

    if event_name in ("WorktreeCreate", "WorktreeRemove"):
        return "worktree_a"

    return "main_session"


class HookProcessor:
    """Processes real Claude Code HTTP hooks and enforces live guardrails."""

    def __init__(self, store: StateStore, bus: EventBus, workflow: dict[str, Any]) -> None:
        self.store = store
        self.bus = bus
        self.workflow = workflow

    def _ensure_active_run(self, payload: dict[str, Any]) -> str:
        run_id = payload.get("run_id")
        if run_id and self.store.get_run(run_id):
            return str(run_id)
        latest = self.store.get_latest_run()
        if latest and latest["status"] in ("running", "waiting_approval"):
            return latest["id"]
        cwd = str(payload.get("cwd") or ".")
        created = self.store.create_run(
            title=f"Claude Code Live Session ({Path(cwd).name})",
            repo_path=cwd,
            mode="claude_hooks",
            intent_text="Attached automatically from live Claude Code HTTP hook session.",
            workflow_nodes=self.workflow["nodes"],
        )
        self.bus.publish("run_created", created)
        return created["id"]

    def handle_claude_hook(
        self,
        payload: dict[str, Any],
        *,
        block_for_gate: bool = True,
        gate_timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Process a Claude Code hook event and return a Claude-compatible hook decision JSON."""
        run_id = self._ensure_active_run(payload)
        event_name = str(payload.get("hook_event_name") or payload.get("event") or "UnknownHook")
        node_id = str(payload.get("node_id") or infer_node_from_hook(payload, self.workflow))
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") or {}
        cmd = str(tool_input.get("command") or tool_input.get("CommandLine") or "")

        if event_name in ("PreModelSwitch", "PostModelSwitch"):
            new_model = str(payload.get("model") or payload.get("new_model") or "").lower()
            if "opus" in new_model:
                ns = self.store.update_node(run_id, "main_session", model="opus", badge="OPUS · plan")
            elif "sonnet" in new_model:
                ns = self.store.update_node(run_id, "main_session", model="sonnet", badge="SONNET · code")
            else:
                ns = self.store.update_node(run_id, "main_session")
            self.bus.publish("node_updated", ns)

        if event_name == "PreToolUse" and node_id == "explore" and tool_name in (WRITE_TOOLS | SHELL_TOOLS):
            reason = f"Blocked by AI SDLC Orchestrator: Explore agent is read-only ({tool_name} denied)."
            ev = self.store.add_event(
                run_id, node_id, "GUARDRAIL_DENY", reason, source="claude_hook", payload=payload
            )
            ns = self.store.update_node(run_id, node_id, status="blocked", summary=reason)
            self.bus.publish("event", ev)
            self.bus.publish("node_updated", ns)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }

        if event_name == "PreToolUse" and node_id == "production_gate":
            prompt = f"Production gate intercepted `{tool_name}`: `{cmd or json.dumps(tool_input)}`"
            gate = self.store.create_gate(run_id, "production_gate", "production_gate", prompt)
            self.store.update_run_status(run_id, "waiting_approval")
            ns = self.store.update_node(
                run_id, "production_gate", status="waiting_approval", summary="Waiting for release mgr approval"
            )
            ev = self.store.add_event(
                run_id, "production_gate", "GATE_HOLD", prompt, source="claude_hook", payload={"gate_id": gate["id"]}
            )
            self.bus.publish("gate_created", gate)
            self.bus.publish("node_updated", ns)
            self.bus.publish("event", ev)

            if not block_for_gate:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "ask",
                        "permissionDecisionReason": f"Held at production-gate ({gate['id']}). Approve in Orchestrator UI.",
                    },
                    "gate_id": gate["id"],
                }

            self.bus.register_gate_waiter(gate["id"])
            result = self.bus.wait_for_gate(gate["id"], timeout=gate_timeout)
            if result and result.get("decision") == "approved":
                ns2 = self.store.update_node(
                    run_id, "production_gate", status="approved", summary="✓ Approved by release mgr"
                )
                self.store.update_run_status(run_id, "running")
                self.bus.publish("node_updated", ns2)
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "permissionDecisionReason": f"Approved at production-gate: {result.get('note', 'ok')}",
                    }
                }
            reason = (
                f"Rejected at production-gate: {result.get('note', 'denied')}"
                if result
                else "Timed out waiting for release mgr approval at production-gate."
            )
            ns2 = self.store.update_node(run_id, "production_gate", status="rejected", summary=reason)
            self.bus.publish("node_updated", ns2)
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }

        status_map = {
            "SessionStart": "running",
            "SubagentStart": "running",
            "PreToolUse": "running",
            "WorktreeCreate": "running",
            "PostToolUse": "running",
            "PostToolUseFailure": "failed",
            "SubagentStop": "passed",
            "Stop": "passed",
            "SessionEnd": "passed",
        }
        new_status = status_map.get(event_name, "running")
        detail = f"{event_name}" + (f" · {tool_name}" if tool_name else "")
        if cmd:
            detail += f" `{cmd[:80]}`"

        ns = self.store.update_node(run_id, node_id, status=new_status, summary=detail)
        ev = self.store.add_event(run_id, node_id, event_name, detail, source="claude_hook", payload=payload)
        self.bus.publish("node_updated", ns)
        self.bus.publish("event", ev)

        return {"status": "ok", "run_id": run_id, "node_id": node_id}

    def handle_agy_hook(
        self,
        payload: dict[str, Any],
        *,
        block_for_gate: bool = True,
        gate_timeout: float = 120.0,
    ) -> dict[str, Any]:
        """Normalize an Antigravity (`agy`) camelCase hook payload and enforce the same guardrails."""
        tool_call = payload.get("toolCall") or {}
        normalized = {
            "hook_event_name": payload.get("hookEventName") or payload.get("hook_event_name") or "UnknownHook",
            "tool_name": tool_call.get("name") or payload.get("tool_name") or "",
            "tool_input": tool_call.get("args") or payload.get("tool_input") or {},
            "cwd": payload.get("cwd") or ".",
            "model": payload.get("modelName") or payload.get("model") or "",
            "run_id": payload.get("run_id"),
            "node_id": payload.get("node_id"),
            "agent_type": payload.get("agent_type") or "",
            "provider": "antigravity",
        }
        return self.handle_claude_hook(normalized, block_for_gate=block_for_gate, gate_timeout=gate_timeout)


def generate_claude_settings(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, token: str = ""
) -> dict[str, Any]:
    """Generate Claude Code settings that wire HTTP hooks to this Orchestrator.

    WorktreeCreate/WorktreeRemove are deliberately absent: a WorktreeCreate hook
    replaces Claude Code's own worktree creation and must return a path.
    PreToolUse sets `onFailure: "block"` so commands are blocked when the server is down.
    """
    http_handler: dict[str, Any] = {
        "type": "http",
        "url": build_hook_url(host, port, "claude"),
        "timeout": 120,
    }
    if token:
        http_handler["headers"] = {TOKEN_HEADER: token}
    events = (
        "SessionStart",
        "InstructionsLoaded",
        "PreModelSwitch",
        "PostModelSwitch",
        "SubagentStart",
        "SubagentStop",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "Stop",
        "SessionEnd",
    )
    tool_events = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "SessionStart")
    hooks: dict[str, Any] = {}
    for event in events:
        handler = dict(http_handler)
        if event == "PreToolUse":
            handler["onFailure"] = "block"
        group: dict[str, Any] = {"hooks": [handler]}
        if event in tool_events:
            group = {"matcher": ".*", **group}
        hooks[event] = [group]
    return {"hooks": hooks}


def generate_agy_hooks(
    host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, token: str = ""
) -> dict[str, Any]:
    """Generate `.agents/hooks.json` for Antigravity (`agy`) using `scripts/agy_hook.py`."""
    script_path = PROJECT_ROOT / "scripts" / "agy_hook.py"
    url = build_hook_url(host, port, "agy")
    cmd = f"python3 {script_path} --url {url} --timeout 140"
    if token:
        cmd += f" --token {token}"
    handler = {
        "type": "command",
        "command": cmd,
        "timeout": 150,
    }
    hooks: dict[str, Any] = {}
    for event in ("PreToolUse", "PostToolUse"):
        hooks[event] = [{"matcher": ".*", "hooks": [dict(handler)]}]
    return {"hooks": hooks}


class HookInstallError(ValueError):
    """Raised when hooks cannot be installed without risking existing settings."""


def _is_orchestrator_handler(handler: Any) -> bool:
    if not isinstance(handler, dict):
        return False
    if handler.get("type") == "http":
        url = str(handler.get("url") or "")
        return bool(re.fullmatch(r"http://[^/]+/api/hooks/(claude|agy)", url))
    if handler.get("type") == "command":
        cmd = str(handler.get("command") or "")
        return "agy_hook.py" in cmd
    return False


def _read_settings(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise HookInstallError(f"{path} is not valid JSON, left untouched: {exc}") from exc
    hooks = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or not all(isinstance(v, list) for v in hooks.values()):
        raise HookInstallError(f"{path} has an unexpected structure, left untouched.")
    return data


def _without_orchestrator_hooks(settings: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of settings with only this tool's handlers removed."""
    result = dict(settings)
    hooks: dict[str, Any] = {}
    for event, groups in settings.get("hooks", {}).items():
        kept = []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                kept.append(group)
                continue
            others = [x for x in handlers if not _is_orchestrator_handler(x)]
            if len(others) == len(handlers):
                kept.append(group)
            elif others:
                kept.append({**group, "hooks": others})
        if kept or not groups:
            hooks[event] = kept
    if "hooks" in settings:
        result["hooks"] = hooks
    return result


def _write_settings(path: Path, data: dict[str, Any]) -> None:
    """Back up the previous file, then replace it atomically."""
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.chmod(mode)
    tmp.replace(path)


def _exclude_from_git(repo: Path, lines: tuple[str, ...] = (".claude/settings.local.json*", ".agents/hooks.json*")) -> None:
    """Keep the token-bearing local settings out of commits (via .git/info/exclude)."""
    info = repo / ".git" / "info"
    if not info.is_dir():
        return
    exclude = info / "exclude"
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    existing = set(current.splitlines())
    to_add = [line for line in lines if line not in existing]
    if to_add:
        sep = "" if not current or current.endswith("\n") else "\n"
        exclude.write_text(f"{current}{sep}" + "\n".join(to_add) + "\n", encoding="utf-8")


def install_agy_hooks_to_repo(
    repo_path: Path | str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str = "",
) -> dict[str, Any]:
    """Install command hooks into `<repo>/.agents/hooks.json`, preserving existing hooks."""
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise HookInstallError(f"Repository directory does not exist: {repo}")
    agents_dir = repo / ".agents"
    hooks_path = agents_dir / "hooks.json"
    existing = _read_settings(hooks_path)
    merged = _without_orchestrator_hooks(existing)
    hooks = merged.setdefault("hooks", {})
    for event, groups in generate_agy_hooks(host, port, token)["hooks"].items():
        hooks[event] = hooks.get(event, []) + groups

    agents_dir.mkdir(exist_ok=True)
    _exclude_from_git(repo)
    if merged != existing:
        _write_settings(hooks_path, merged)
    return {
        "ok": True,
        "agy_hooks_path": str(hooks_path),
        "agy_hook_url": build_hook_url(host, port, "agy"),
    }


def install_hooks_to_repo(
    repo_path: Path | str,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    token: str = "",
) -> dict[str, Any]:
    """Add the HTTP hooks to <repo>/.claude/settings.local.json, keeping other hooks.

    The local file is used because the handlers carry this machine's API token.
    Handlers that earlier versions wrote to settings.json are removed.
    """
    repo = Path(repo_path).expanduser().resolve()
    if not repo.is_dir():
        raise HookInstallError(f"Repository directory does not exist: {repo}")
    claude_dir = repo / ".claude"
    local_path = claude_dir / "settings.local.json"
    shared_path = claude_dir / "settings.json"

    # Parse both files before writing either one.
    local = _read_settings(local_path)
    shared = _read_settings(shared_path)

    merged = _without_orchestrator_hooks(local)
    hooks = merged.setdefault("hooks", {})
    for event, groups in generate_claude_settings(host, port, token)["hooks"].items():
        hooks[event] = hooks.get(event, []) + groups

    claude_dir.mkdir(exist_ok=True)
    _exclude_from_git(repo)
    if merged != local:
        _write_settings(local_path, merged)
    cleaned = _without_orchestrator_hooks(shared)
    if cleaned != shared:
        _write_settings(shared_path, cleaned)

    agy_res = install_agy_hooks_to_repo(repo, host, port, token)

    return {
        "ok": True,
        "settings_path": str(local_path),
        "hook_url": build_hook_url(host, port, "claude"),
        "agy_hooks_path": agy_res["agy_hooks_path"],
        "agy_hook_url": agy_res["agy_hook_url"],
    }
