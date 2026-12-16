"""Orca-style Git Worktree task isolation for TY-JARVIS-HUB.

Gives each write-mode agent task its own isolated ``git worktree`` and branch
so concurrent tasks or interrupted edits never dirty the primary repository
working tree (which would otherwise block dual-PC ``git pull --ff-only``).
"""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable, Optional


ROOT = Path(__file__).resolve().parent
DEFAULT_WORKTREE_BASE = ROOT / "WORKSPACE" / "worktrees"
DEFAULT_ROUTING_RULES_PATH = ROOT / "routing_rules.json"
BRANCH_PREFIX = "jarvis/task-"
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class WorktreeError(Exception):
    """Raised when a Git worktree operation fails."""


@dataclass
class WorktreeHandle:
    repo_dir: Path
    worktree_path: Path
    branch_name: str
    base_commit: str
    created_at: str


def is_worktree_isolation_enabled(rules_path: Optional[Path | str] = None) -> bool:
    """Return True when Orca-style worktree isolation is enabled via env or routing_rules.json."""
    raw = os.environ.get("ENABLE_WORKTREE_ISOLATION", "").strip().lower()
    if raw:
        return raw in {"1", "true", "yes", "on", "enabled"}
    target = Path(rules_path) if rules_path is not None else DEFAULT_ROUTING_RULES_PATH
    if not target.is_file():
        return False
    try:
        cfg = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return False
    section = cfg.get("worktree_isolation") if isinstance(cfg, dict) else None
    if isinstance(section, dict) and "enabled" in section:
        return bool(section["enabled"])
    return False


def _resolve_git_exe() -> str:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\cmd\git.exe"),
        Path(r"C:\Program Files\Git\bin\git.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    return "git"


def _run_git(
    args: list[str],
    cwd: Path,
    runner: Optional[Callable[..., Any]] = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess:
    cmd = [_resolve_git_exe(), *args]
    fn = runner or subprocess.run
    return fn(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def is_git_repo(path: Path | str) -> bool:
    p = Path(path)
    return p.is_dir() and (p / ".git").exists()


def _sanitize_task_id(task_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", str(task_id or "task").strip()).strip("-._")
    return (cleaned[:28] or "task").lower()


def create_task_worktree(
    repo_dir: Path | str,
    task_id: str,
    base_dir: Optional[Path | str] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> WorktreeHandle:
    """Create an isolated git worktree on a dedicated ``jarvis/task-*`` branch from HEAD."""
    repo = Path(repo_dir).resolve()
    if not is_git_repo(repo):
        raise WorktreeError(f"not a git repository: {repo}")

    head_res = _run_git(["rev-parse", "--short", "HEAD"], cwd=repo, runner=runner)
    if head_res.returncode != 0 or not (head_res.stdout or "").strip():
        err = (head_res.stderr or head_res.stdout or "").strip()[:200]
        raise WorktreeError(f"failed to resolve HEAD: {err}")
    base_commit = head_res.stdout.strip()

    wt_base = Path(base_dir).resolve() if base_dir is not None else DEFAULT_WORKTREE_BASE.resolve()
    wt_base.mkdir(parents=True, exist_ok=True)

    safe_id = _sanitize_task_id(task_id)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    repo_slug = _sanitize_task_id(repo.name)
    branch_name = f"{BRANCH_PREFIX}{safe_id}-{stamp}"
    wt_path = wt_base / f"{repo_slug}_{safe_id}_{stamp}"

    suffix = 1
    while wt_path.exists():
        branch_name = f"{BRANCH_PREFIX}{safe_id}-{stamp}-{suffix}"
        wt_path = wt_base / f"{repo_slug}_{safe_id}_{stamp}_{suffix}"
        suffix += 1

    res = _run_git(
        ["worktree", "add", "-b", branch_name, str(wt_path), "HEAD"],
        cwd=repo,
        runner=runner,
        timeout=60,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:240]
        raise WorktreeError(f"git worktree add failed: {err}")

    return WorktreeHandle(
        repo_dir=repo,
        worktree_path=wt_path,
        branch_name=branch_name,
        base_commit=base_commit,
        created_at=dt.datetime.now(dt.timezone.utc).isoformat(),
    )


def summarize_worktree_changes(
    worktree_path: Path | str,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Inspect changed/untracked files inside an isolated worktree."""
    wt = Path(worktree_path).resolve()
    status_res = _run_git(["status", "--porcelain"], cwd=wt, runner=runner)
    lines = [ln.rstrip() for ln in (status_res.stdout or "").splitlines() if ln.strip()]
    files = [ln[3:].strip() if len(ln) > 3 else ln.strip() for ln in lines]

    stat_res = _run_git(["diff", "--stat"], cwd=wt, runner=runner)
    stat_text = (stat_res.stdout or "").strip()

    return {
        "dirty": bool(lines),
        "files": files,
        "count": len(files),
        "stat": stat_text,
    }


def cleanup_task_worktree(
    handle: WorktreeHandle,
    *,
    keep_if_dirty: bool = True,
    delete_branch: bool = True,
    runner: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Remove an isolated worktree and optionally delete its temporary branch."""
    summary = (
        summarize_worktree_changes(handle.worktree_path, runner=runner)
        if handle.worktree_path.exists()
        else {"dirty": False, "files": [], "count": 0, "stat": ""}
    )
    if keep_if_dirty and summary["dirty"]:
        return {
            "removed": False,
            "kept_dirty": True,
            "branch": handle.branch_name,
            "worktree_path": str(handle.worktree_path),
            "changes": summary,
        }

    rm_res = _run_git(
        ["worktree", "remove", "--force", str(handle.worktree_path)],
        cwd=handle.repo_dir,
        runner=runner,
        timeout=60,
    )
    removed = rm_res.returncode == 0
    branch_deleted = False
    if removed and delete_branch and handle.branch_name.startswith(BRANCH_PREFIX):
        br_res = _run_git(["branch", "-D", handle.branch_name], cwd=handle.repo_dir, runner=runner)
        branch_deleted = br_res.returncode == 0

    return {
        "removed": removed,
        "kept_dirty": False,
        "branch": handle.branch_name,
        "branch_deleted": branch_deleted,
        "changes": summary,
    }


def list_task_worktrees(
    repo_dir: Path | str,
    runner: Optional[Callable[..., Any]] = None,
) -> list[dict[str, str]]:
    """List active ``jarvis/task-*`` worktrees registered in ``repo_dir``."""
    repo = Path(repo_dir).resolve()
    res = _run_git(["worktree", "list", "--porcelain"], cwd=repo, runner=runner)
    if res.returncode != 0:
        return []
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for raw_line in (res.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            if current:
                entries.append(current)
                current = {}
            continue
        if line.startswith("worktree "):
            current["path"] = line[len("worktree "):].strip()
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            current["branch"] = ref.removeprefix("refs/heads/")
    if current:
        entries.append(current)
    return [e for e in entries if e.get("branch", "").startswith(BRANCH_PREFIX)]


def prune_stale_worktrees(
    repo_dir: Path | str,
    runner: Optional[Callable[..., Any]] = None,
) -> bool:
    """Prune stale worktree metadata entries."""
    repo = Path(repo_dir).resolve()
    res = _run_git(["worktree", "prune"], cwd=repo, runner=runner)
    return res.returncode == 0
