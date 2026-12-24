#!/usr/bin/env python3
"""Antigravity (`agy`) command hook forwarder to the AI SDLC Orchestrator.

Antigravity hooks are fail-open on non-zero exit codes, so this script ALWAYS
exits 0 and emits `{"decision": "deny", ...}` whenever the orchestrator server
cannot be reached or returns an error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


def forward_hook(payload: dict, url: str, token: str, timeout: float = 140.0) -> dict:
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Orchestrator-Token"] = token
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


def to_agy_decision(server_resp: dict) -> dict:
    hook_out = server_resp.get("hookSpecificOutput") or {}
    decision = hook_out.get("permissionDecision")
    reason = hook_out.get("permissionDecisionReason") or ""
    if decision == "allow":
        return {"decision": "allow", **({"reason": reason} if reason else {})}
    if decision in ("deny", "ask"):
        return {
            "decision": "deny",
            "reason": reason or "Blocked by AI SDLC Orchestrator production gate.",
        }
    return {"decision": "allow"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Forward agy hooks to Orchestrator")
    parser.add_argument("--url", default=os.environ.get("ORCHESTRATOR_AGY_HOOK_URL", "http://127.0.0.1:4321/api/hooks/agy"))
    parser.add_argument("--token", default=os.environ.get("ORCHESTRATOR_TOKEN", ""))
    parser.add_argument("--timeout", type=float, default=140.0)
    args = parser.parse_args()

    try:
        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
    except Exception as exc:
        print(json.dumps({"decision": "deny", "reason": f"Invalid hook stdin JSON: {exc}"}))
        return 0

    try:
        resp = forward_hook(payload, args.url, args.token, timeout=args.timeout)
        print(json.dumps(to_agy_decision(resp)))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        print(
            json.dumps(
                {
                    "decision": "deny",
                    "reason": f"Orchestrator server unreachable ({exc}); blocking tool execution (fail-closed).",
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
