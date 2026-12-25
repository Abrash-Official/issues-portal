"""Removing what a deleted task (or a replaced Claude conversation) leaves on the
server's disk. Every helper here is best effort: cleanup never breaks a delete."""

import os
import shutil
import uuid
from pathlib import Path


def claude_config_dir() -> Path:
    """Where the Claude CLI keeps its data: $CLAUDE_CONFIG_DIR, else ~/.claude."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _valid_session_id(session_id: str) -> str:
    """The id in canonical UUID form, or "" (so it can never be a path like ../x)."""
    value = (session_id or "").strip()
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return ""
    return canonical if canonical == value.lower() else ""


def _remove(path: Path) -> int:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
            return 1
        if path.is_dir():
            shutil.rmtree(path)
            return 1
    except OSError:
        pass
    return 0


def delete_claude_session_files(session_id: str) -> int:
    """Delete one Claude conversation's files: its transcript in every project folder
    (and leftover <id>.jsonl.* copies), its subagent/tool-results folder, file history
    and image cache. Other sessions and global config are never touched. Returns how
    many files/folders were removed."""
    sid = _valid_session_id(session_id)
    if not sid:
        return 0
    root = claude_config_dir()
    removed = 0
    projects = root / "projects"
    try:
        project_dirs = [p for p in projects.iterdir() if p.is_dir() and not p.is_symlink()]
    except OSError:
        project_dirs = []
    for project in project_dirs:
        try:
            matches = list(project.glob(f"{sid}.jsonl")) + list(project.glob(f"{sid}.jsonl.*"))
        except OSError:
            matches = []
        for path in matches:
            removed += _remove(path)
        removed += _remove(project / sid)
    removed += _remove(root / "file-history" / sid)
    removed += _remove(root / "image-cache" / sid)
    return removed


def delete_attachment_dir(attach_root: Path, issue_row_id: int) -> bool:
    """Delete <attach_root>/issue-<id> if it exists (only that folder, nothing above it)."""
    try:
        root = Path(attach_root).resolve()
        folder = (root / f"issue-{int(issue_row_id)}").resolve()
    except (OSError, ValueError):
        return False
    if folder.parent != root or not folder.is_dir():
        return False
    return bool(_remove(folder))
