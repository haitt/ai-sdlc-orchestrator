"""Thread-safe EventBus for real-time SSE streaming and Gate synchronization."""

from __future__ import annotations

import queue
import threading
from typing import Any


class EventBus:
    """Broadcasts JSON events to SSE clients and coordinates blocking approval gates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._gate_events: dict[str, threading.Event] = {}
        self._gate_results: dict[str, dict[str, Any]] = {}

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=500)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_name: str, data: dict[str, Any]) -> None:
        message = {"event": event_name, "data": data}
        with self._lock:
            dead: list[queue.Queue[dict[str, Any]]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(message)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

    def register_gate_waiter(self, gate_id: str) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._gate_events[gate_id] = ev
            if gate_id in self._gate_results:  # decided before anyone was waiting
                ev.set()
        return ev

    def wait_for_gate(self, gate_id: str, timeout: float | None = None) -> dict[str, Any] | None:
        with self._lock:
            ev = self._gate_events.get(gate_id)
            if ev is None:
                ev = threading.Event()
                self._gate_events[gate_id] = ev
            if gate_id in self._gate_results:
                ev.set()
        signaled = ev.wait(timeout=timeout)
        with self._lock:
            self._gate_events.pop(gate_id, None)
            if not signaled and gate_id not in self._gate_results:
                return None
            return self._gate_results.pop(gate_id, None)

    def resolve_gate_waiter(self, gate_id: str, decision: str, note: str = "") -> None:
        with self._lock:
            self._gate_results[gate_id] = {"decision": decision, "note": note}
            ev = self._gate_events.get(gate_id)
            if ev:
                ev.set()
