"""Local API token: required on every state-changing request."""

from __future__ import annotations

import os
import secrets
from pathlib import Path

TOKEN_HEADER = "X-Orchestrator-Token"


def load_or_create_token(path: Path | str) -> str:
    """Return the persisted token, creating it (mode 0600) on first use."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = p.read_text(encoding="utf-8").strip()
        if token:
            return token
        fd = os.open(p, os.O_WRONLY | os.O_TRUNC)
    token = secrets.token_urlsafe(32)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(token)
    return token
