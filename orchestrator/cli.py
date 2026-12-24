"""CLI entrypoint for the AI-Native SDLC Agent Orchestrator."""

from __future__ import annotations

import argparse
import json
import sys
import webbrowser

from .auth import load_or_create_token
from .config import DEFAULT_HOST, DEFAULT_PORT, DEFAULT_TOKEN_PATH, find_claude_binary
from .hooks import HookInstallError, install_hooks_to_repo
from .server import OrchestratorApp, create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai-sdlc-orchestrator",
        description="AI-Native SDLC Agent Orchestrator & Live Control Plane",
    )
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Start the live Control Plane server")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.add_argument("--open", action="store_true", help="Open dashboard in default browser")

    p_hooks = sub.add_parser("init-hooks", help="Install Claude Code HTTP hooks into a target repository")
    p_hooks.add_argument("repo_path", help="Path to target repository")
    p_hooks.add_argument("--host", default=DEFAULT_HOST)
    p_hooks.add_argument("--port", type=int, default=DEFAULT_PORT)

    args = parser.parse_args(argv)
    cmd = args.command or "serve"

    if cmd == "init-hooks":
        try:
            res = install_hooks_to_repo(
                args.repo_path,
                host=args.host,
                port=args.port,
                token=load_or_create_token(DEFAULT_TOKEN_PATH),
            )
        except (HookInstallError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    host = getattr(args, "host", DEFAULT_HOST)
    port = getattr(args, "port", DEFAULT_PORT)
    open_browser = getattr(args, "open", False)

    app = OrchestratorApp(host=host, port=port)
    httpd = create_server(app)
    url = f"http://{host}:{port}"
    claude_bin = find_claude_binary() or "not found (Simulation & HTTP Hooks modes ready)"

    print("=" * 64)
    print("  AI-NATIVE SDLC ORCHESTRATOR · LIVE CONTROL PLANE")
    print("=" * 64)
    print(f"  Dashboard : {url}")
    print(f"  Hook URL  : {url}/api/hooks/claude")
    print(f"  Claude CLI: {claude_bin}")
    print("  Press Ctrl+C to stop.")
    print("=" * 64)

    if open_browser:
        webbrowser.open(url)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down orchestrator...")
        httpd.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
