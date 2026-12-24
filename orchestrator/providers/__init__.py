"""Provider abstraction layer for AI CLI backends (Claude Code, Antigravity)."""

from __future__ import annotations

from .antigravity import AntigravityProvider
from .base import (
    BaseProvider,
    ModelInfo,
    ProviderEvent,
    ProviderStatus,
    StepRequest,
    StepResult,
)
from .claude import ClaudeProvider

__all__ = [
    "AntigravityProvider",
    "BaseProvider",
    "ClaudeProvider",
    "ModelInfo",
    "ProviderEvent",
    "ProviderStatus",
    "StepRequest",
    "StepResult",
    "get_provider",
]


def get_provider(name: str) -> BaseProvider:
    """Return a provider instance by name ('claude' or 'antigravity')."""
    normalized = name.strip().lower()
    if normalized == "claude":
        return ClaudeProvider()
    if normalized in ("antigravity", "agy", "gemini"):
        return AntigravityProvider()
    raise ValueError(f"Unknown provider: {name!r}")
