"""Deleting an AI task leaves nothing behind on the server: DB rows, attachments,
Claude session files and the deleted branch's commits. Other tasks are untouched.

Run from the backend folder:  python -m pytest tests  (or: python tests/test_task_cleanup.py)
Needs the backend's requirements (FastAPI etc.) and git.
"""
import asyncio
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import attachments  # noqa: E402
import cleanup  # noqa: E402
import db  # noqa: E402
import git_ops  # noqa: E402
import main  # noqa: E402
import worker  # noqa: E402


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd, capture_output=True, text=True,
    )


def _setup(tmp: Path):
    db.DB_PATH = tmp / "test.db"
    db.init_db()
    attachments.ATTACH_DIR = tmp / "attachments"
    os.environ["CLAUDE_CONFIG_DIR"] = str(tmp / "claude")
    # Local clone with main pushed to a bare "GitHub".
    origin, clone = tmp / "origin.git", tmp / "clone"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], capture_output=True, check=True)
    subprocess.run(["git", "clone", str(origin), str(clone)], capture_output=True, check=True)
    (clone / "app.py").write_text("x = 1\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "init")
    _git(clone, "push", "origin", "HEAD:main")
    rid = db.create_repo(dict(
        slug="o-r", display_name="r", github_owner="o", github_repo="r", repo_url="u",
        default_branch="main", local_path=str(clone), git_author_name="Bot",
        git_author_email="bot@example.com", github_username="me",
    ))["id"]
    return rid, clone


def _fake_session(root: Path, sid: str, project: str = "-srv-issue-bot-repos-r") -> list[Path]:
    """Files the Claude CLI keeps for one conversation."""
    proj = root / "projects" / project
    (proj / sid / "subagents").mkdir(parents=True, exist_ok=True)
    (proj / sid / "tool-results").mkdir(parents=True, exist_ok=True)
    (proj / sid / "tool-results" / "out.txt").write_text("x")
    (proj / f"{sid}.jsonl").write_text("{}\n")
    (proj / f"{sid}.jsonl.bak").write_text("{}\n")
    for kind in ("file-history", "image-cache"):
        (root / kind / sid).mkdir(parents=True, exist_ok=True)
        (root / kind / sid / "f").write_text("x")
    return [proj / f"{sid}.jsonl", proj / f"{sid}.jsonl.bak", proj / sid,
            root / "file-history" / sid, root / "image-cache" / sid]


def _count(sql, *args):
    conn = db.get_conn()
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def test_delete_task_removes_everything_it_owns():
    tmp = Path(tempfile.mkdtemp())
    rid, clone = _setup(tmp)
    claude = tmp / "claude"
    gone_task = db.create_task(rid, "Task 1", "do it")
    kept_task = db.create_task(rid, "Task 2", "keep it")
    sid_gone, sid_kept = str(uuid.uuid4()), str(uuid.uuid4())
    db.set_claude_session(gone_task, sid_gone, "h")
    db.set_claude_session(kept_task, sid_kept, "h")
    gone_files = _fake_session(claude, sid_gone)
    kept_files = _fake_session(claude, sid_kept)
    (claude / "settings.json").write_text("{}")
    run_id = db.create_ai_run(gone_task, rid, "claude")
    db.enqueue_issue(rid, gone_task, is_manual=True)
    for task in (gone_task, kept_task):
        folder = attachments.issue_dir(task)
        (folder / "shot.png").write_bytes(b"png")
    # The task's branch holds a commit that only it references.
    _git(clone, "checkout", "-b", "ai/task-1")
    (clone / "new.py").write_text("y = 2\n")
    _git(clone, "add", ".")
    _git(clone, "commit", "-m", "task 1 work")
    sha = _git(clone, "rev-parse", "HEAD").stdout.strip()
    _git(clone, "checkout", "main")

    asyncio.run(main._delete_task(gone_task))

    assert db.get_issue(gone_task) is None
    assert _count("SELECT COUNT(*) FROM ai_runs WHERE id = ?", run_id) == 0
    assert _count("SELECT COUNT(*) FROM job_queue WHERE issue_row_id = ?", gone_task) == 0
    assert not (attachments.ATTACH_DIR / f"issue-{gone_task}").exists()
    assert not any(p.exists() for p in gone_files)
    # Another task's files, and global config, are untouched.
    assert db.get_issue(kept_task) is not None
    assert (attachments.ATTACH_DIR / f"issue-{kept_task}" / "shot.png").exists()
    assert all(p.exists() for p in kept_files)
    assert (claude / "settings.json").exists()
    # Local branch and its now-unreachable commit are gone; main is intact.
    assert not git_ops.branch_exists(str(clone), "ai/task-1")
    assert _git(clone, "cat-file", "-e", sha).returncode != 0
    assert _git(clone, "cat-file", "-e", "main").returncode == 0


def test_rotating_to_a_new_session_deletes_the_old_files():
    tmp = Path(tempfile.mkdtemp())
    rid, _ = _setup(tmp)
    task = db.create_task(rid, "Task 1", "do it")
    old = str(uuid.uuid4())
    db.set_claude_session(task, old, "h")
    files = _fake_session(tmp / "claude", old)
    w = worker.IssueWorker()
    sid, resume, _, _ = w._claude_session({"fresh_session": 1}, db.get_issue(task), db.get_repo(rid), "")
    assert not resume and sid != old
    assert not any(p.exists() for p in files)


def test_invalid_session_ids_are_ignored():
    tmp = Path(tempfile.mkdtemp())
    os.environ["CLAUDE_CONFIG_DIR"] = str(tmp / "claude")
    sentinel = tmp / "claude" / "projects" / "p" / "keep.jsonl"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("{}")
    (tmp / "claude" / "file-history").mkdir()
    (tmp / "outside").mkdir()
    for bad in ("", "   ", None, "../", "..", "../../outside", "*", "keep",
                str(uuid.uuid4()) + "/..", "../" + str(uuid.uuid4()),
                "{" + str(uuid.uuid4()) + "}", str(uuid.uuid4()).replace("-", "")):
        assert cleanup.delete_claude_session_files(bad) == 0, bad
    assert sentinel.exists() and (tmp / "outside").exists()
    assert (tmp / "claude" / "file-history").exists()
    # A valid id with nothing on disk is fine too.
    assert cleanup.delete_claude_session_files(str(uuid.uuid4())) == 0


def test_attachment_cleanup_stays_inside_its_folder():
    tmp = Path(tempfile.mkdtemp())
    root = tmp / "attachments"
    root.mkdir()
    assert cleanup.delete_attachment_dir(root, 99) is False  # missing: no error
    (root / "issue-5").mkdir()
    assert cleanup.delete_attachment_dir(root, 5) is True and not (root / "issue-5").exists()
    assert root.exists()


def test_new_databases_use_incremental_auto_vacuum():
    tmp = Path(tempfile.mkdtemp())
    db.DB_PATH = tmp / "fresh.db"
    db.init_db()
    assert _count("PRAGMA auto_vacuum") == 2  # INCREMENTAL
    db.compact_db()  # runs without error


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL PASSED")
