"""SQLite persistence layer for runs, node states, gates, events, and artifacts."""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'simulation',
    status TEXT NOT NULL DEFAULT 'idle',
    intent_text TEXT DEFAULT '',
    total_input_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0,
    total_cost_usd REAL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS node_states (
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'idle',
    model TEXT DEFAULT '',
    badge TEXT DEFAULT '',
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    cost_usd REAL DEFAULT 0.0,
    summary TEXT DEFAULT '',
    worktree_path TEXT DEFAULT '',
    started_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, node_id),
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'orchestrator',
    message TEXT NOT NULL,
    payload_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS gates (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    gate_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    prompt TEXT NOT NULL,
    decision_note TEXT DEFAULT '',
    decided_by TEXT DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT DEFAULT '',
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS artifacts (
    run_id TEXT NOT NULL,
    name TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, name),
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_events_run_id ON events(run_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_gates_run_id ON gates(run_id, status);
"""


class StateStore:
    """Thread-safe SQLite store for orchestrator state and audit trail."""

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def create_run(
        self,
        title: str,
        repo_path: str,
        mode: str,
        intent_text: str,
        workflow_nodes: list[dict[str, Any]],
    ) -> dict[str, Any]:
        run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (id, title, repo_path, mode, status, intent_text, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (run_id, title, repo_path, mode, intent_text, now, now),
            )
            for node in workflow_nodes:
                conn.execute(
                    """
                    INSERT INTO node_states (run_id, node_id, status, model, badge, updated_at)
                    VALUES (?, ?, 'idle', ?, ?, ?)
                    """,
                    (run_id, node["id"], node.get("model", ""), node.get("badge", ""), now),
                )
        return self.get_run(run_id)  # type: ignore[return-value]

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            if not row:
                return None
            run = dict(row)
            nodes = conn.execute(
                "SELECT * FROM node_states WHERE run_id = ?", (run_id,)
            ).fetchall()
            run["nodes"] = {n["node_id"]: dict(n) for n in nodes}
            gates = conn.execute(
                "SELECT * FROM gates WHERE run_id = ? ORDER BY created_at DESC", (run_id,)
            ).fetchall()
            run["gates"] = [dict(g) for g in gates]
            artifacts = conn.execute(
                "SELECT name, content, updated_at FROM artifacts WHERE run_id = ?", (run_id,)
            ).fetchall()
            run["artifacts"] = {a["name"]: dict(a) for a in artifacts}
            return run

    def get_latest_run(self) -> dict[str, Any] | None:
        runs = self.list_runs(limit=1)
        if not runs:
            return None
        return self.get_run(runs[0]["id"])

    def update_run_status(self, run_id: str, status: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE runs SET status = ?, updated_at = ? WHERE id = ?",
                (status, utc_now(), run_id),
            )

    def update_node(
        self,
        run_id: str,
        node_id: str,
        *,
        status: str | None = None,
        model: str | None = None,
        badge: str | None = None,
        summary: str | None = None,
        worktree_path: str | None = None,
        add_input_tokens: int = 0,
        add_output_tokens: int = 0,
        add_cost_usd: float = 0.0,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM node_states WHERE run_id = ? AND node_id = ?",
                (run_id, node_id),
            ).fetchone()
            if not row:
                conn.execute(
                    """
                    INSERT INTO node_states (run_id, node_id, status, model, badge, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, node_id, status or "idle", model or "", badge or "", now),
                )
                row = conn.execute(
                    "SELECT * FROM node_states WHERE run_id = ? AND node_id = ?",
                    (run_id, node_id),
                ).fetchone()

            cur = dict(row)
            new_status = status if status is not None else cur["status"]
            started_at = cur["started_at"]
            finished_at = cur["finished_at"]
            if new_status == "running" and not started_at:
                started_at = now
            if new_status in ("passed", "failed", "approved", "rejected", "blocked"):
                finished_at = now

            new_in = cur["input_tokens"] + add_input_tokens
            new_out = cur["output_tokens"] + add_output_tokens
            new_cost = round(cur["cost_usd"] + add_cost_usd, 6)

            conn.execute(
                """
                UPDATE node_states
                SET status = ?, model = ?, badge = ?, summary = ?, worktree_path = ?,
                    input_tokens = ?, output_tokens = ?, cost_usd = ?,
                    started_at = ?, finished_at = ?, updated_at = ?
                WHERE run_id = ? AND node_id = ?
                """,
                (
                    new_status,
                    model if model is not None else cur["model"],
                    badge if badge is not None else cur["badge"],
                    summary if summary is not None else cur["summary"],
                    worktree_path if worktree_path is not None else cur["worktree_path"],
                    new_in,
                    new_out,
                    new_cost,
                    started_at,
                    finished_at,
                    now,
                    run_id,
                    node_id,
                ),
            )
            if add_input_tokens or add_output_tokens or add_cost_usd:
                conn.execute(
                    """
                    UPDATE runs
                    SET total_input_tokens = total_input_tokens + ?,
                        total_output_tokens = total_output_tokens + ?,
                        total_cost_usd = ROUND(total_cost_usd + ?, 6),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (add_input_tokens, add_output_tokens, add_cost_usd, now, run_id),
                )
            updated = conn.execute(
                "SELECT * FROM node_states WHERE run_id = ? AND node_id = ?",
                (run_id, node_id),
            ).fetchone()
            return dict(updated)

    def add_event(
        self,
        run_id: str,
        node_id: str,
        event_type: str,
        message: str,
        *,
        source: str = "orchestrator",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        payload_str = json.dumps(payload or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO events (run_id, node_id, event_type, source, message, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (run_id, node_id, event_type, source, message, payload_str, now),
            )
            event_id = cur.lastrowid
        return {
            "id": event_id,
            "run_id": run_id,
            "node_id": node_id,
            "event_type": event_type,
            "source": source,
            "message": message,
            "payload": payload or {},
            "created_at": now,
        }

    def list_events(self, run_id: str, node_id: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if node_id:
                rows = conn.execute(
                    """
                    SELECT * FROM events
                    WHERE run_id = ? AND node_id = ?
                    ORDER BY id DESC LIMIT ?
                    """,
                    (run_id, node_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()
            result = []
            for r in reversed(rows):
                item = dict(r)
                try:
                    item["payload"] = json.loads(item.pop("payload_json") or "{}")
                except json.JSONDecodeError:
                    item["payload"] = {}
                result.append(item)
            return result

    def create_gate(self, run_id: str, node_id: str, gate_type: str, prompt: str) -> dict[str, Any]:
        gate_id = f"gate_{uuid.uuid4().hex[:8]}"
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO gates (id, run_id, node_id, gate_type, status, prompt, created_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                """,
                (gate_id, run_id, node_id, gate_type, prompt, now),
            )
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return dict(row)

    def resolve_gate(
        self, gate_id: str, decision: str, note: str = "", decided_by: str = "engineer"
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE gates
                SET status = ?, decision_note = ?, decided_by = ?, decided_at = ?
                WHERE id = ?
                """,
                (decision, note, decided_by, now, gate_id),
            )
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return dict(row) if row else None

    def get_gate(self, gate_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM gates WHERE id = ?", (gate_id,)).fetchone()
            return dict(row) if row else None

    def save_artifact(self, run_id: str, name: str, content: str) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (run_id, name, content, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(run_id, name) DO UPDATE SET
                    content = excluded.content,
                    updated_at = excluded.updated_at
                """,
                (run_id, name, content, now),
            )
        return {"run_id": run_id, "name": name, "content": content, "updated_at": now}
