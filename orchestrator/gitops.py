"""Git operations for live runs. Every failure raises instead of being silently simulated."""

from __future__ import annotations

import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace", timeout=120)
    if check and proc.returncode != 0:
        raise GitError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc


def require_repo_root(path: Path) -> None:
    """A live run needs the top level of a git repository that has at least one commit."""
    if not path.is_dir():
        raise ValueError(f"Repository directory does not exist: {path}")
    top = _git(path, "rev-parse", "--show-toplevel", check=False)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != path.resolve():
        raise ValueError(f"Not the root of a git repository: {path}")
    if _git(path, "rev-parse", "--verify", "HEAD", check=False).returncode != 0:
        raise ValueError(f"Repository has no commits yet: {path}")


def head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def is_dirty(repo: Path) -> bool:
    return bool(_git(repo, "status", "--porcelain").stdout.strip())


def add_worktree(repo: Path, path: Path, branch: str, start: str) -> None:
    _git(repo, "worktree", "add", "-q", "-b", branch, str(path), start)


def remove_worktree(repo: Path, path: Path) -> None:
    if path.exists():
        _git(repo, "worktree", "remove", "--force", str(path), check=False)


def delete_merged_branch(repo: Path, branch: str, into: str) -> None:
    if _git(repo, "merge-base", "--is-ancestor", branch, into, check=False).returncode == 0:
        _git(repo, "branch", "-q", "-D", branch, check=False)


def _identity(cwd: Path) -> list[str]:
    if _git(cwd, "config", "user.email", check=False).stdout.strip():
        return []
    return ["-c", "user.name=AI SDLC Orchestrator", "-c", "user.email=orchestrator@localhost"]


def commit_all(worktree: Path, message: str) -> bool:
    """Commit everything except Python caches. Returns False when there was nothing to commit."""
    _git(worktree, "add", "-A")
    _git(worktree, "reset", "-q", "--", "*.pyc", check=False)
    merging = _git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False).returncode == 0
    if not merging and _git(worktree, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git(worktree, *_identity(worktree), "commit", "-q", "--no-verify", "-m", message)
    return True


def merge(worktree: Path, branch: str, message: str) -> bool:
    """Merge branch; False means conflicts are left in the worktree for a person."""
    proc = _git(
        worktree, *_identity(worktree), "merge", "-q", "--no-ff", "--no-verify", "-m", message, branch, check=False
    )
    if proc.returncode == 0:
        return True
    if conflicted_files(worktree):
        return False
    raise GitError(f"git merge failed: {(proc.stderr or proc.stdout).strip()[:400]}")


def conflicted_files(worktree: Path) -> list[str]:
    return _git(worktree, "diff", "--name-only", "--diff-filter=U").stdout.split("\n")[:-1]


def has_conflict_markers(worktree: Path, files: list[str]) -> bool:
    for name in files:
        path = worktree / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(("<<<<<<< ", ">>>>>>> ")):
                return True
    return False


def diff(worktree: Path, base: str) -> str:
    return _git(worktree, "diff", f"{base}..HEAD").stdout
