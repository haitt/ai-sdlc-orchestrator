"""HTTP Server (REST API + SSE live stream + Claude Code Hook Receiver + Static UI)."""

from __future__ import annotations

import json
import mimetypes
import secrets
import queue
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .auth import TOKEN_HEADER, load_or_create_token
from .config import (
    DEFAULT_DB_PATH,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_WEB_DIR,
    DEFAULT_WORKFLOW_PATH,
    PROJECT_ROOT,
    find_claude_binary,
    load_workflow,
)
from .db import StateStore
from .event_bus import EventBus
from .hooks import HookInstallError, HookProcessor, generate_claude_settings, install_hooks_to_repo
from .providers import get_provider
from .runner import PipelineRunner
from .worktree import list_worktrees


LOOPBACK_HOSTS = ("127.0.0.1", "localhost")


class OrchestratorApp:
    """Container holding shared application services."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        db_path: Path | str = DEFAULT_DB_PATH,
        workflow_path: Path | str = DEFAULT_WORKFLOW_PATH,
        web_dir: Path | str = DEFAULT_WEB_DIR,
    ) -> None:
        self.host = host
        self.port = port
        self.workflow = load_workflow(workflow_path)
        self.store = StateStore(db_path)
        self.store.mark_interrupted_runs()
        self.token = load_or_create_token(Path(db_path).parent / "token")
        self.bus = EventBus()
        self.hooks = HookProcessor(self.store, self.bus, self.workflow)
        self.runner = PipelineRunner(self.store, self.bus, self.workflow)
        self.web_dir = Path(web_dir)


def make_handler(app: OrchestratorApp) -> type[BaseHTTPRequestHandler]:
    class OrchestratorHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Keep terminal output clean
            pass

        def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                return {}

        def _allowed_hosts(self) -> set[str]:
            port = self.server.server_address[1]
            return {f"{h}:{port}" for h in LOOPBACK_HOSTS}

        def _request_is_local(self) -> bool:
            """Reject DNS rebinding (Host) and cross-origin browser requests (Origin)."""
            allowed = self._allowed_hosts()
            if (self.headers.get("Host") or "").lower() not in allowed:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin.lower() in {f"http://{h}" for h in allowed}

        def _has_token(self) -> bool:
            given = self.headers.get(TOKEN_HEADER) or ""
            return secrets.compare_digest(given.encode(), app.token.encode())

        def _reject(self, status: int, message: str) -> None:
            self.close_connection = True
            self._send_json({"error": message}, status)

        def _serve_static(self, rel_path: str) -> None:
            clean = rel_path.lstrip("/") or "index.html"
            target = (app.web_dir / clean).resolve()
            if not str(target).startswith(str(app.web_dir.resolve())) or not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "File not found")
                return
            mime, _ = mimetypes.guess_type(str(target))
            data = target.read_bytes()
            if target.name == "index.html":
                data = data.replace(b"__ORCHESTRATOR_TOKEN__", app.token.encode())
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _handle_sse(self) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            q = app.bus.subscribe()
            try:
                self.wfile.write(b"event: connected\ndata: {\"ok\": true}\n\n")
                self.wfile.flush()
                while True:
                    try:
                        msg = q.get(timeout=15.0)
                        payload = json.dumps(msg["data"], ensure_ascii=False)
                        chunk = f"event: {msg['event']}\ndata: {payload}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                app.bus.unsubscribe(q)

        def do_GET(self) -> None:
            if not self._request_is_local():
                self._reject(HTTPStatus.FORBIDDEN, "Request origin not allowed")
                return
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(
                    {
                        "ok": True,
                        "claude_cli": find_claude_binary(),
                        "project_root": str(PROJECT_ROOT),
                        "host": app.host,
                        "port": app.port,
                    }
                )
                return

            if path == "/api/workflow":
                self._send_json(app.workflow)
                return

            if path == "/api/providers":
                providers_info: dict[str, Any] = {}
                for pname in ("claude", "antigravity"):
                    prov = app.runner.provider_factory(pname)
                    st = prov.check_status()
                    models = []
                    if st.installed and st.authenticated:
                        try:
                            models = [{"id": m.id, "label": m.label, "tier": m.tier, "efforts": m.efforts} for m in prov.list_models()]
                        except Exception:
                            models = []
                    providers_info[pname] = {
                        "name": st.name,
                        "installed": st.installed,
                        "authenticated": st.authenticated,
                        "ready": bool(st.installed and st.authenticated),
                        "binary_path": st.binary_path,
                        "version": st.version,
                        "reason": st.reason,
                        "models": models,
                    }
                self._send_json({"providers": providers_info})
                return

            if path == "/api/events/stream":
                self._handle_sse()
                return

            if path == "/api/runs":
                self._send_json({"runs": app.store.list_runs()})
                return

            if path.startswith("/api/runs/"):
                parts = path.strip("/").split("/")
                run_id = parts[2]
                if len(parts) == 3:
                    run = app.store.get_run(run_id)
                    if not run:
                        self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(run)
                    return
                if len(parts) == 4 and parts[3] == "events":
                    node_id = qs.get("node_id", [None])[0]
                    events = app.store.list_events(run_id, node_id=node_id)
                    self._send_json({"events": events})
                    return

            if path == "/api/hooks/config":
                self._send_json(generate_claude_settings(app.host, app.port, app.token))
                return

            if path == "/api/worktrees":
                repo = qs.get("repo", [str(PROJECT_ROOT)])[0]
                self._send_json({"worktrees": list_worktrees(repo)})
                return

            self._serve_static(path)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            # Read the body before any rejection so the client gets the response, not a reset.
            body = self._read_json()
            if not self._request_is_local():
                self._reject(HTTPStatus.FORBIDDEN, "Request origin not allowed")
                return
            if not self._has_token():
                self._reject(HTTPStatus.UNAUTHORIZED, "Missing or invalid API token")
                return

            if path == "/api/runs":
                try:
                    run = app.runner.start_run(
                        title=str(body.get("title") or "AI-Native SDLC Run"),
                        repo_path=str(body.get("repo_path") or ""),
                        mode=str(body.get("mode") or "simulation"),
                        provider=str(body["provider"]) if body.get("provider") else None,
                        tier_models=body.get("tier_models") if isinstance(body.get("tier_models"), dict) else None,
                        node_overrides=body.get("node_overrides") if isinstance(body.get("node_overrides"), dict) else None,
                        intent_text=str(body.get("intent_text") or ""),
                        simulate_anomaly=bool(body.get("simulate_anomaly", True)),
                        test_command=str(body.get("test_command") or ""),
                        budget_usd=float(body.get("budget_usd") or 5.0),
                        token_budget=int(body.get("token_budget") or 1_000_000),
                        deploy_command=str(body.get("deploy_command") or ""),
                        health_url=str(body.get("health_url") or ""),
                    )
                except (ValueError, TypeError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(run, HTTPStatus.CREATED)
                return

            if path.startswith("/api/runs/") and path.endswith("/provider"):
                run_id = path.strip("/").split("/")[2]
                run = app.store.get_run(run_id)
                if not run:
                    self._send_json({"error": "Run not found"}, HTTPStatus.NOT_FOUND)
                    return
                if run["status"] != "waiting_approval":
                    self._send_json(
                        {"error": "Provider can only be switched while waiting at a human gate."},
                        HTTPStatus.CONFLICT,
                    )
                    return
                new_provider = str(body.get("provider") or "").strip().lower()
                if new_provider:
                    try:
                        st = app.runner.provider_factory(new_provider).check_status()
                    except ValueError as exc:
                        self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                        return
                    if not (st.installed and st.authenticated):
                        self._send_json({"error": f"Provider {new_provider!r} is not ready: {st.reason}"}, HTTPStatus.BAD_REQUEST)
                        return
                tier_models = body.get("tier_models") if isinstance(body.get("tier_models"), dict) else None
                if tier_models is None and new_provider and new_provider != run.get("provider"):
                    tier_models = {}  # the old provider's model names don't carry over
                updated = app.store.update_run_provider_config(
                    run_id,
                    provider=new_provider or None,
                    tier_models=tier_models,
                    node_overrides=body.get("node_overrides") if isinstance(body.get("node_overrides"), dict) else None,
                )
                ev = app.store.add_event(
                    run_id,
                    "main_session",
                    "PROVIDER_SWITCHED",
                    f"Provider switched to {new_provider or run.get('provider')} for upcoming steps.",
                    provider=new_provider or str(run.get("provider") or ""),
                )
                app.bus.publish("event", ev)
                if updated:
                    app.bus.publish("run_updated", updated)
                self._send_json(updated or run)
                return

            if path.startswith("/api/runs/") and path.endswith("/resume"):
                run_id = path.strip("/").split("/")[2]
                try:
                    resumed = app.runner.resume_run(run_id)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(resumed)
                return

            if path.startswith("/api/runs/") and path.endswith("/abort"):
                run_id = path.strip("/").split("/")[2]
                app.runner.abort_run(run_id)
                self._send_json({"ok": True, "run_id": run_id})
                return

            if path.startswith("/api/runs/") and path.endswith("/artifacts"):
                run_id = path.strip("/").split("/")[2]
                name = str(body.get("name") or "")
                content = str(body.get("content") or "")
                if not name:
                    self._send_json({"error": "Artifact name required"}, HTTPStatus.BAD_REQUEST)
                    return
                art = app.store.save_artifact(run_id, name, content)
                app.bus.publish("artifact_updated", art)
                self._send_json(art)
                return

            if path.startswith("/api/gates/") and path.endswith("/decide"):
                gate_id = path.strip("/").split("/")[2]
                decision = str(body.get("decision") or "approved")
                note = str(body.get("note") or "")
                decided_by = str(body.get("decided_by") or "engineer")
                gate = app.store.resolve_gate(gate_id, decision, note, decided_by)
                if not gate:
                    self._send_json({"error": "Gate not found"}, HTTPStatus.NOT_FOUND)
                    return
                app.bus.resolve_gate_waiter(gate_id, decision, note)
                app.bus.publish("gate_resolved", gate)
                ev = app.store.add_event(
                    gate["run_id"],
                    gate["node_id"],
                    "GATE_DECISION",
                    f"Gate {decision} by {decided_by}" + (f": {note}" if note else ""),
                    payload=gate,
                )
                app.bus.publish("event", ev)
                self._send_json(gate)
                return

            if path == "/api/hooks/claude":
                non_blocking = bool(body.get("non_blocking", False))
                resp = app.hooks.handle_claude_hook(body, block_for_gate=not non_blocking)
                self._send_json(resp)
                return

            if path == "/api/hooks/agy":
                non_blocking = bool(body.get("non_blocking", False))
                resp = app.hooks.handle_agy_hook(body, block_for_gate=not non_blocking)
                self._send_json(resp)
                return

            if path == "/api/hooks/install":
                repo_path = str(body.get("repo_path") or PROJECT_ROOT)
                try:
                    res = install_hooks_to_repo(repo_path, app.host, app.port, app.token)
                except (HookInstallError, OSError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(res)
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return OrchestratorHandler


def create_server(app: OrchestratorApp) -> ThreadingHTTPServer:
    if app.host not in LOOPBACK_HOSTS:
        raise ValueError(f"Refusing to listen on {app.host!r}: only {', '.join(LOOPBACK_HOSTS)} are supported.")
    handler_cls = make_handler(app)
    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((app.host, app.port), handler_cls)
