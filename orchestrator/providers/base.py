"""Base interfaces, normalized events, and shared subprocess runner for providers."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

EventType = Literal[
    "text",
    "tool_call",
    "tool_result",
    "usage",
    "permission_denied",
    "result",
]


@dataclass
class ProviderEvent:
    """Normalized streaming event emitted by any CLI provider."""

    type: EventType
    text: str = ""
    tool_name: str = ""
    tool_input: dict[str, Any] = field(default_factory=dict)
    tool_output: str = ""
    is_error: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    thinking_tokens: int = 0
    is_total_usage: bool = False
    cost_usd: float | None = None
    reason: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderStatus:
    """Installation and authentication status for a provider CLI."""

    name: str
    installed: bool
    authenticated: bool
    binary_path: str | None = None
    version: str | None = None
    reason: str = ""


@dataclass
class ModelInfo:
    """Model metadata returned by a provider."""

    id: str
    label: str
    tier: str | None = None
    efforts: list[str] = field(default_factory=list)  # empty: no separate effort setting


def split_effort(model: str) -> tuple[str, str]:
    """`model@effort` -> (model, effort); either part may be empty."""
    name, _, effort = model.partition("@")
    return name, effort


@dataclass
class StepRequest:
    """Parameters for running a single non-interactive agent step."""

    prompt: str
    cwd: str
    model: str | None = None
    tier: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    blocked_tools: list[str] = field(default_factory=list)
    read_only: bool = False
    tools: list[str] = field(default_factory=list)  # tools that exist at all
    permission_mode: str | None = None
    isolated: bool = False  # ignore MCP servers and hooks configured on this machine
    json_schema: dict[str, Any] | str | None = None
    timeout_seconds: float | None = None
    max_budget_usd: float | None = None
    max_tokens: int | None = None


@dataclass
class StepResult:
    """Aggregated outcome of a single provider step."""

    text: str
    events: list[ProviderEvent] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    denied_actions: list[str] = field(default_factory=list)
    exit_code: int = 0
    stderr: str = ""
    structured_output: Any = None


class ProviderError(RuntimeError):
    """Raised when a provider step fails, times out, or is cancelled."""


class BaseProvider(ABC):
    """Abstract base class for CLI agent providers."""

    name: str = "base"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[str]] = set()

    @abstractmethod
    def check_status(self) -> ProviderStatus:
        """Check whether the CLI binary is installed and authenticated."""

    @abstractmethod
    def list_models(self) -> list[ModelInfo]:
        """Return available models for this provider."""

    @abstractmethod
    def resolve_tier(self, tier: str, models: list[ModelInfo] | None = None) -> str:
        """Map a workflow tier ('plan', 'code', 'explore', 'review') to a model ID/alias."""

    @abstractmethod
    def build_command(self, req: StepRequest) -> list[str]:
        """Build the CLI command line for a non-interactive step."""

    @abstractmethod
    def parse_stream_line(self, line: str) -> list[ProviderEvent]:
        """Parse one NDJSON line from stdout into zero or more normalized ProviderEvents."""

    def cancel(self) -> None:
        """Terminate all active subprocesses (and their process groups) for this provider."""
        with self._lock:
            procs = list(self._active_procs)
        for proc in procs:
            self._terminate_process_tree(proc)

    def _terminate_process_tree(self, proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                return
        deadline = time.monotonic() + 2.0
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def run_step(
        self,
        req: StepRequest,
        on_event: Callable[[ProviderEvent], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> StepResult:
        """Execute a single step via subprocess, streaming stdout and draining stderr concurrently."""
        cmd = self.build_command(req)
        proc = subprocess.Popen(
            cmd,
            cwd=req.cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        with self._lock:
            self._active_procs.add(proc)

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for chunk in proc.stderr:
                stderr_chunks.append(chunk)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        timed_out = threading.Event()
        timer: threading.Timer | None = None
        if req.timeout_seconds and req.timeout_seconds > 0:
            def _on_timeout() -> None:
                timed_out.set()
                self._terminate_process_tree(proc)

            timer = threading.Timer(req.timeout_seconds, _on_timeout)
            timer.daemon = True
            timer.start()

        events: list[ProviderEvent] = []
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    self._terminate_process_tree(proc)
                    raise ProviderError(f"{self.name} step cancelled")
                if timed_out.is_set():
                    raise ProviderError(f"{self.name} step timed out after {req.timeout_seconds}s")

                for ev in self.parse_stream_line(raw_line):
                    events.append(ev)
                    if on_event:
                        on_event(ev)

            proc.wait()
            stderr_thread.join(timeout=2.0)
        finally:
            if timer is not None:
                timer.cancel()
            with self._lock:
                self._active_procs.discard(proc)

        if cancel_event and cancel_event.is_set():
            raise ProviderError(f"{self.name} step cancelled")
        if timed_out.is_set():
            raise ProviderError(f"{self.name} step timed out after {req.timeout_seconds}s")

        stderr_text = "".join(stderr_chunks).strip()
        result = self._aggregate_events(events, proc.returncode or 0, stderr_text)
        if result.exit_code != 0:
            detail = stderr_text or next(
                (str(e.raw.get("subtype") or e.text) for e in events if e.type == "result"), ""
            )
            raise ProviderError(f"{self.name} exited with {result.exit_code}: {detail[:300]}")
        return result

    def _aggregate_events(
        self,
        events: list[ProviderEvent],
        exit_code: int,
        stderr_text: str,
    ) -> StepResult:
        text_parts: list[str] = []
        result_text: str | None = None
        in_tok = 0
        out_tok = 0
        total_in_tok: int | None = None
        total_out_tok: int | None = None
        cost_usd: float | None = None
        denied: list[str] = []

        for ev in events:
            if ev.type == "text" and ev.text:
                text_parts.append(ev.text)
            elif ev.type == "result":
                if ev.text:
                    result_text = ev.text
            elif ev.type == "usage":
                if ev.is_total_usage:
                    total_in_tok = ev.input_tokens
                    total_out_tok = ev.output_tokens
                else:
                    in_tok += ev.input_tokens
                    out_tok += ev.output_tokens
                if ev.cost_usd is not None:
                    cost_usd = ev.cost_usd if ev.is_total_usage else (cost_usd or 0.0) + ev.cost_usd
            elif ev.type == "permission_denied":
                label = ev.tool_name or ev.reason
                if label and label not in denied:
                    denied.append(label)

        if total_in_tok is not None:
            in_tok = total_in_tok
        if total_out_tok is not None:
            out_tok = total_out_tok

        final_text = result_text if result_text is not None else "".join(text_parts).strip()
        structured: Any = next(
            (e.raw["structured_output"] for e in events if e.type == "result" and "structured_output" in e.raw),
            None,
        )
        if structured is None and final_text:
            structured = _try_parse_json(final_text)

        return StepResult(
            text=final_text,
            events=events,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost_usd,
            denied_actions=denied,
            exit_code=exit_code,
            stderr=stderr_text,
            structured_output=structured,
        )


def _try_parse_json(text: str) -> Any:
    """Parse JSON directly, or extract from a ```json ... ``` markdown fence."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == "```":
            inner = "\n".join(lines[1:-1]).strip()
            try:
                return json.loads(inner)
            except json.JSONDecodeError:
                pass
    return None
