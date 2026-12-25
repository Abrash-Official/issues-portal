"""AI task numbers (and so ai/task-N branch names) are never reused after a delete.

Run from the backend folder:  python -m pytest tests  (or: python tests/test_task_numbering.py)
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import db  # noqa: E402
import git_ops  # noqa: E402


def _fresh_db() -> None:
    db.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
    db.init_db()


def _repo(slug: str) -> int:
    return db.create_repo(dict(
        slug=slug, display_name=slug, github_owner="o", github_repo=slug, repo_url="u",
        default_branch="main", local_path=f"/tmp/{slug}", git_author_name="Bot",
        git_author_email="bot@example.com", github_username="me",
    ))["id"]


def _number(issue_row_id: int) -> int:
    return db.get_issue(issue_row_id)["issue_number"]


def test_deleted_task_number_is_not_reused():
    _fresh_db()
    rid = _repo("one")
    t1 = db.create_task(rid, "Task 1", "do 1")
    assert _number(t1) == -1
    db.delete_task(t1)
    t2 = db.create_task(rid, "Task 2", "do 2")
    assert _number(t2) == -2
    assert git_ops.issue_branch_name(_number(t2)) == "ai/task-2"


def test_deleting_newest_task_does_not_free_its_number():
    _fresh_db()
    rid = _repo("one")
    db.create_task(rid, "Task 1", "do 1")
    t2 = db.create_task(rid, "Task 2", "do 2")
    t3 = db.create_task(rid, "Task 3", "do 3")
    assert (_number(t2), _number(t3)) == (-2, -3)
    db.delete_task(t3)  # Task 2 still exists
    t4 = db.create_task(rid, "Task 4", "do 4")
    assert _number(t4) == -4
    assert git_ops.issue_branch_name(_number(t4)) == "ai/task-4"


def test_repos_have_independent_counters():
    _fresh_db()
    a, b = _repo("a"), _repo("b")
    assert [_number(db.create_task(a, f"A{i}", "x")) for i in range(3)] == [-1, -2, -3]
    first_b = db.create_task(b, "B1", "x")
    assert _number(first_b) == -1
    db.delete_task(first_b)
    assert _number(db.create_task(b, "B2", "x")) == -2
    assert _number(db.create_task(a, "A4", "x")) == -4


def test_backfill_counts_up_from_existing_tasks():
    """Repos from before the counter existed continue after their highest task."""
    _fresh_db()
    rid = _repo("old")
    db.create_task(rid, "Task 1", "x")
    db.create_task(rid, "Task 2", "x")
    conn = db.get_conn()
    conn.execute("UPDATE repos SET last_task_number = 0 WHERE id = ?", (rid,))
    conn.commit()
    conn.close()
    db.init_db()  # the migration backfills the counter
    conn = db.get_conn()
    assert conn.execute("SELECT last_task_number FROM repos WHERE id = ?", (rid,)).fetchone()[0] == 2
    conn.close()
    assert _number(db.create_task(rid, "Task 3", "x")) == -3


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL PASSED")
