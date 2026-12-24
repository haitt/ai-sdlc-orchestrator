"""Git Worktree manager for isolated parallel agent execution (worktree A / B)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any


def _run_git(cwd: Path, args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def is_git_repo(repo_path: Path | str) -> bool:
    p = Path(repo_path)
    if not p.exists():
        return False
    code, out, _ = _run_git(p, ["rev-parse", "--is-inside-work-tree"])
    return code == 0 and out == "true"


def has_commits(repo_path: Path | str) -> bool:
    code, _, _ = _run_git(Path(repo_path), ["rev-parse", "--verify", "HEAD"])
    return code == 0


def create_worktree(repo_path: Path | str, run_id: str, name: str, branch: str) -> dict[str, Any]:
    """Create a real git worktree under <repo>/.orchestrator-worktrees/<run_id>/<name>."""
    repo = Path(repo_path).resolve()
    if not is_git_repo(repo) or not has_commits(repo):
        return {
            "ok": False,
            "simulated": True,
            "path": str(repo),
            "branch": branch,
            "reason": "Target directory is not an initialized git repo with commits; running in workspace.",
        }

    wt_root = repo / ".orchestrator-worktrees" / run_id
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / name
    safe_branch = f"{branch}-{run_id[-6:]}"

    if wt_path.exists():
        return {"ok": True, "simulated": False, "path": str(wt_path), "branch": safe_branch}

    code, out, err = _run_git(repo, ["worktree", "add", "-b", safe_branch, str(wt_path)])
    if code != 0:
        return {
            "ok": False,
            "simulated": True,
            "path": str(repo),
            "branch": safe_branch,
            "reason": err or out or "git worktree add failed",
        }
    return {"ok": True, "simulated": False, "path": str(wt_path), "branch": safe_branch}


def get_worktree_diff(worktree_path: Path | str) -> str:
    p = Path(worktree_path)
    if not p.exists() or not is_git_repo(p):
        return ""
    code_s, status_out, _ = _run_git(p, ["status", "--short"])
    code_d, diff_out, _ = _run_git(p, ["diff", "HEAD"])
    parts = []
    if code_s == 0 and status_out:
        parts.append(f"# git status\n{status_out}")
    if code_d == 0 and diff_out:
        parts.append(f"# git diff\n{diff_out}")
    return "\n\n".join(parts)


def list_worktrees(repo_path: Path | str) -> list[dict[str, str]]:
    p = Path(repo_path)
    if not is_git_repo(p):
        return []
    code, out, _ = _run_git(p, ["worktree", "list", "--porcelain"])
    if code != 0:
        return []
    items: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in out.splitlines():
        if not line.strip():
            if current:
                items.append(current)
                current = {}
            continue
        if " " in line:
            k, v = line.split(" ", 1)
            current[k] = v
        else:
            current[line] = "true"
    if current:
        items.append(current)
    return items


def remove_worktree(repo_path: Path | str, worktree_path: Path | str) -> bool:
    repo = Path(repo_path)
    if not is_git_repo(repo):
        return False
    code, _, _ = _run_git(repo, ["worktree", "remove", "--force", str(worktree_path)])
    return code == 0
