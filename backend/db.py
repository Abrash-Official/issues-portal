import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bot.db"

PROTECTED_STATUSES = {
    "PENDING_DEBOUNCE",
    "QUEUED",
    "RUNNING",
    "NEEDS_INPUT",
    "READY_FOR_REVIEW",
    "PR_OPENED",
    "PAUSED",
    "CANCELLED",
    "ACCEPTED",
    "REJECTED",
    "ALREADY_FIXED",
    "OUT_OF_SCOPE",
    "PR_LINKED",
    "NEEDS_HUMAN",
}

# Outcomes where the AI made no change and a person should decide what happens next.
TRIAGE_STATUSES = {"ALREADY_FIXED", "OUT_OF_SCOPE", "NEEDS_HUMAN"}

# Statuses where the AI has not started work yet. If a pull request already
# exists for the issue (opened by a human or anyone else), these are stopped.
NOT_STARTED_STATUSES = {"OPEN", "PENDING_DEBOUNCE", "QUEUED", "PAUSED"}

# A linked PR "counts" while it is open or merged; a PR closed without merging
# no longer blocks the issue.
ACTIVE_PR_STATES = {"OPEN", "MERGED"}


def active_linked_prs(linked: list[dict] | None) -> list[dict]:
    return [p for p in (linked or []) if (p.get("state") or "").upper() in ACTIVE_PR_STATES]


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


VALID_AI_PROVIDERS = {"claude", "gemini"}


def normalize_ai_provider(value: str | None, allow_empty: bool = True) -> str:
    """'' means "inherit" (repo -> global default, job -> repo/global)."""
    v = (value or "").strip().lower()
    if v in VALID_AI_PROVIDERS or (allow_empty and v == ""):
        return v
    raise ValueError("ai_provider must be 'claude', 'gemini' or empty")


def init_db() -> None:
    if not Path(DB_PATH).exists():
        # Lets compact_db() hand freed pages back to the disk. SQLite only accepts this
        # on a brand-new file, before WAL mode (get_conn) is switched on.
        raw = sqlite3.connect(DB_PATH)
        try:
            raw.execute("PRAGMA auto_vacuum = INCREMENTAL;")
            raw.execute("VACUUM;")
        finally:
            raw.close()
    conn = get_conn()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS repos (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                slug                  TEXT UNIQUE NOT NULL,
                display_name          TEXT NOT NULL,
                github_owner          TEXT NOT NULL,
                github_repo           TEXT NOT NULL,
                repo_url              TEXT NOT NULL,
                default_branch        TEXT NOT NULL DEFAULT 'master',
                local_path            TEXT NOT NULL,
                token_override        TEXT,
                git_author_name       TEXT NOT NULL,
                git_author_email      TEXT NOT NULL,
                github_username       TEXT NOT NULL,
                allow_branch_commit   INTEGER NOT NULL DEFAULT 1,
                allow_branch_push     INTEGER NOT NULL DEFAULT 0,
                allow_auto_pr         INTEGER NOT NULL DEFAULT 0,
                auto_trigger_assigned INTEGER NOT NULL DEFAULT 1,
                debounce_seconds      INTEGER NOT NULL DEFAULT 150,
                skip_labels           TEXT NOT NULL DEFAULT 'no-claude,already fixed,needs-human',
                ai_provider           TEXT DEFAULT '',
                clone_status          TEXT NOT NULL DEFAULT 'CLONING',
                clone_error           TEXT,
                last_commit_sha       TEXT,
                last_synced_at        TEXT,
                enabled               INTEGER NOT NULL DEFAULT 1,
                created_at            TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS issues (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_id            INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                issue_number       INTEGER NOT NULL,
                title              TEXT NOT NULL,
                url                TEXT NOT NULL,
                body_text          TEXT,
                gh_state           TEXT NOT NULL DEFAULT 'open',
                author_login       TEXT,
                author_avatar      TEXT,
                assignees_json     TEXT NOT NULL DEFAULT '[]',
                labels_json        TEXT NOT NULL DEFAULT '[]',
                comments_count     INTEGER NOT NULL DEFAULT 0,
                gh_created_at      TEXT,
                gh_updated_at      TEXT,
                workflow_status    TEXT NOT NULL DEFAULT 'OPEN',
                branch_name        TEXT,
                claude_session     TEXT,
                ai_summary         TEXT,
                ai_question        TEXT,
                pr_title           TEXT,
                pr_description     TEXT,
                pr_url             TEXT,
                changed_files_json TEXT NOT NULL DEFAULT '[]',
                linked_prs_json    TEXT NOT NULL DEFAULT '[]',
                duplicate_ref      TEXT,
                first_assigned_at  TEXT,
                updated_at         TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(repo_id, issue_number)
            );

            CREATE INDEX IF NOT EXISTS idx_issues_repo_state
                ON issues (repo_id, gh_state, workflow_status);

            CREATE TABLE IF NOT EXISTS job_queue (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                repo_id      INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                issue_row_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
                job_type     TEXT NOT NULL DEFAULT 'INITIAL_FIX',
                priority     INTEGER NOT NULL DEFAULT 2,
                position     INTEGER NOT NULL DEFAULT 0,
                is_manual    INTEGER NOT NULL DEFAULT 0,
                user_prompt  TEXT,
                reset_target TEXT,
                ai_provider  TEXT DEFAULT '',
                status       TEXT NOT NULL DEFAULT 'WAITING',
                created_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_queue_order
                ON job_queue (status, priority ASC, position ASC, created_at ASC);

            CREATE TABLE IF NOT EXISTS issue_messages (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                issue_row_id INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
                sender       TEXT NOT NULL,
                message      TEXT NOT NULL,
                created_at   TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS ai_runs (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                issue_row_id  INTEGER NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
                repo_id       INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
                provider      TEXT NOT NULL,
                status        TEXT NOT NULL DEFAULT 'RUNNING',
                branch_name   TEXT,
                logs          TEXT NOT NULL DEFAULT '',
                diff_text     TEXT,
                summary_text  TEXT,
                started_at    TEXT NOT NULL DEFAULT (datetime('now')),
                finished_at   TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_ai_runs_issue
                ON ai_runs (issue_row_id, id DESC);

            CREATE VIRTUAL TABLE IF NOT EXISTS history_fts USING fts5(
                repo_id UNINDEXED,
                ref_type,
                ref_id,
                title,
                body,
                files_changed
            );
            """
        )
        # Migrations for databases created before a column existed.
        _ensure_column(conn, "issues", "linked_prs_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "repos", "ai_provider", "TEXT DEFAULT ''")
        _ensure_column(conn, "job_queue", "ai_provider", "TEXT DEFAULT ''")
        _ensure_column(conn, "ai_runs", "activity", "TEXT DEFAULT ''")
        _ensure_column(conn, "ai_runs", "committed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ai_runs", "pushed", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "ai_runs", "model", "TEXT DEFAULT ''")
        _ensure_column(conn, "ai_runs", "effort", "TEXT DEFAULT ''")
        _ensure_column(conn, "ai_runs", "instructions", "TEXT DEFAULT ''")
        _ensure_column(conn, "ai_runs", "attachments_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "job_queue", "ai_model", "TEXT DEFAULT ''")
        _ensure_column(conn, "job_queue", "ai_effort", "TEXT DEFAULT ''")
        _ensure_column(conn, "job_queue", "attachments_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "job_queue", "bypass_guardrail", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "repos", "allowed_paths", "TEXT DEFAULT ''")
        _ensure_column(conn, "issues", "claude_session_hash", "TEXT DEFAULT ''")
        _ensure_column(conn, "job_queue", "fresh_session", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "repos", "last_task_number", "INTEGER NOT NULL DEFAULT 0")
        # Never below the highest task that exists, so numbers keep counting up from there.
        conn.execute(
            "UPDATE repos SET last_task_number = MAX(last_task_number, COALESCE("
            "(SELECT MAX(-issue_number) FROM issues WHERE repo_id = repos.id AND issue_number < 0), 0))"
        )
        conn.commit()
    finally:
        conn.close()


def data_fingerprint() -> str:
    """A short hash of everything the dashboard shows.

    The frontend polls this every couple of seconds and only reloads data when
    it changes. Columns that change on every sync without meaning anything
    (updated_at, last_synced_at) are left out on purpose.
    """
    h = hashlib.sha1()
    conn = get_conn()
    try:
        for sql in (
            "SELECT id, repo_id, issue_number, title, gh_state, workflow_status, gh_updated_at, "
            "comments_count, assignees_json, labels_json, linked_prs_json, pr_url, ai_question "
            "FROM issues ORDER BY id",
            "SELECT id, status, priority, position FROM job_queue "
            "WHERE status IN ('WAITING', 'ACTIVE', 'PAUSED') ORDER BY id",
            "SELECT id, display_name, clone_status, clone_error, last_commit_sha, enabled, "
            "default_branch, allow_branch_commit, allow_branch_push, allow_auto_pr, "
            "auto_trigger_assigned, github_username, allowed_paths FROM repos ORDER BY id",
            "SELECT key, value FROM settings WHERE key IN ('queue_paused', 'github_username', "
            "'default_ai_provider', 'claude_model_name', 'gemini_model_name') ORDER BY key",
            "SELECT id, status, length(logs), activity, finished_at FROM ai_runs ORDER BY id DESC LIMIT 50",
        ):
            for row in conn.execute(sql):
                h.update(repr(tuple(row)).encode())
                h.update(b"\n")
            h.update(b"|")
        return h.hexdigest()[:16]
    finally:
        conn.close()


def get_setting(key: str, default: str = "") -> str:
    conn = get_conn()
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default
    finally:
        conn.close()


def set_setting(key: str, value: str) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()
    finally:
        conn.close()


def get_repo_token(repo: dict) -> str:
    if repo.get("token_override"):
        return repo["token_override"]
    return get_setting("github_default_token", "")


def list_repos() -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute("SELECT * FROM repos ORDER BY created_at DESC").fetchall()
        result = []
        for r in rows:
            item = dict(r)
            repo_id = item["id"]
            username = (item.get("github_username") or "").lower()
            issues = conn.execute(
                "SELECT assignees_json, workflow_status FROM issues "
                "WHERE repo_id = ? AND gh_state = 'open'",
                (repo_id,),
            ).fetchall()
            open_count = len(issues)
            assigned_count = 0
            queued_count = 0
            for iss in issues:
                assignees = json.loads(iss["assignees_json"] or "[]")
                if any((a.get("login") or "").lower() == username for a in assignees):
                    assigned_count += 1
                if iss["workflow_status"] in ("QUEUED", "RUNNING", "PENDING_DEBOUNCE"):
                    queued_count += 1
            item["has_token_override"] = bool(item.pop("token_override", None))
            item["open_issues_count"] = open_count
            item["assigned_to_me_count"] = assigned_count
            item["queued_count"] = queued_count
            result.append(item)
        return result
    finally:
        conn.close()


def get_repo(repo_id: int, include_secret: bool = False) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM repos WHERE id = ?", (repo_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        if not include_secret:
            item["has_token_override"] = bool(item.pop("token_override", None))
        return item
    finally:
        conn.close()


def create_repo(data: dict) -> dict:
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            INSERT INTO repos (
                slug, display_name, github_owner, github_repo, repo_url,
                default_branch, local_path, token_override, git_author_name,
                git_author_email, github_username, allow_branch_commit,
                allow_branch_push, allow_auto_pr, auto_trigger_assigned,
                debounce_seconds, skip_labels, ai_provider, clone_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CLONING')
            """,
            (
                data["slug"],
                data["display_name"],
                data["github_owner"],
                data["github_repo"],
                data["repo_url"],
                data["default_branch"],
                data["local_path"],
                data.get("token_override") or None,
                data["git_author_name"],
                data["git_author_email"],
                data["github_username"],
                int(bool(data.get("allow_branch_commit", True))),
                int(bool(data.get("allow_branch_push", False))),
                int(bool(data.get("allow_auto_pr", False))),
                int(bool(data.get("auto_trigger_assigned", True))),
                int(data.get("debounce_seconds", 150)),
                data.get("skip_labels", "no-claude,already fixed,needs-human"),
                data.get("ai_provider", "") or "",
            ),
        )
        conn.commit()
        return get_repo(cur.lastrowid)
    finally:
        conn.close()


def update_repo(repo_id: int, fields: dict) -> dict | None:
    allowed = {
        "display_name",
        "default_branch",
        "token_override",
        "git_author_name",
        "git_author_email",
        "github_username",
        "allow_branch_commit",
        "allow_branch_push",
        "allow_auto_pr",
        "auto_trigger_assigned",
        "debounce_seconds",
        "skip_labels",
        "ai_provider",
        "allowed_paths",
        "clone_status",
        "clone_error",
        "last_commit_sha",
        "last_synced_at",
        "enabled",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return get_repo(repo_id)
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [repo_id]
    conn = get_conn()
    try:
        conn.execute(f"UPDATE repos SET {cols} WHERE id = ?", vals)
        conn.commit()
        return get_repo(repo_id)
    finally:
        conn.close()


def delete_repo(repo_id: int) -> None:
    conn = get_conn()
    try:
        conn.execute("DELETE FROM history_fts WHERE repo_id = ?", (repo_id,))
        conn.execute("DELETE FROM repos WHERE id = ?", (repo_id,))
        conn.commit()
    finally:
        conn.close()


def _next_queue_position(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(position), 0) AS mx FROM job_queue WHERE status = 'WAITING'"
    ).fetchone()
    return int(row["mx"]) + 1


def enqueue_issue(
    repo_id: int,
    issue_row_id: int,
    job_type: str = "INITIAL_FIX",
    priority: int = 2,
    is_manual: bool = False,
    user_prompt: str | None = None,
    conn: sqlite3.Connection | None = None,
    ai_provider: str | None = None,
    ai_model: str | None = None,
    ai_effort: str | None = None,
    attachments: list[str] | None = None,
    bypass_guardrail: bool = False,
    fresh_session: bool = False,
) -> int:
    own = conn is None
    if own:
        conn = get_conn()
    try:
        linked_row = conn.execute(
            "SELECT linked_prs_json FROM issues WHERE id = ?", (issue_row_id,)
        ).fetchone()
        if linked_row and active_linked_prs(json.loads(linked_row["linked_prs_json"] or "[]")):
            # Someone already opened a PR for this issue: never start the AI on it.
            conn.execute(
                "UPDATE issues SET workflow_status = 'PR_LINKED', first_assigned_at = NULL, "
                "updated_at = ? WHERE id = ?",
                (utc_now(), issue_row_id),
            )
            if own:
                conn.commit()
            return 0
        existing = conn.execute(
            "SELECT id FROM job_queue WHERE issue_row_id = ? AND status IN ('WAITING', 'ACTIVE')",
            (issue_row_id,),
        ).fetchone()
        if existing:
            # Queueing again while it waits just updates the waiting job's options.
            updates = {
                "ai_provider": ai_provider, "ai_model": ai_model, "ai_effort": ai_effort,
                "user_prompt": user_prompt,
                "attachments_json": json.dumps(attachments) if attachments is not None else None,
                "bypass_guardrail": 1 if bypass_guardrail else None,
                "fresh_session": 1 if fresh_session else None,
            }
            updates = {k: v for k, v in updates.items() if v is not None}
            if updates:
                conn.execute(
                    f"UPDATE job_queue SET {', '.join(f'{k} = ?' for k in updates)} "
                    "WHERE id = ? AND status = 'WAITING'",
                    (*updates.values(), existing["id"]),
                )
                if own:
                    conn.commit()
            return int(existing["id"])
        pos = _next_queue_position(conn)
        cur = conn.execute(
            """
            INSERT INTO job_queue (repo_id, issue_row_id, job_type, priority, position, is_manual,
                                   user_prompt, ai_provider, ai_model, ai_effort, attachments_json,
                                   bypass_guardrail, fresh_session, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'WAITING')
            """,
            (repo_id, issue_row_id, job_type, priority, pos, int(is_manual), user_prompt,
             ai_provider or "", ai_model or "", ai_effort or "", json.dumps(attachments or []),
             int(bool(bypass_guardrail)), int(bool(fresh_session))),
        )
        conn.execute(
            "UPDATE issues SET workflow_status = 'QUEUED', updated_at = ? WHERE id = ?",
            (utc_now(), issue_row_id),
        )
        if own:
            conn.commit()
        return int(cur.lastrowid)
    finally:
        if own:
            conn.close()


def _has_triage_verdict(conn: sqlite3.Connection, issue_row_id: int) -> bool:
    """True if the latest AI run ended ALREADY_FIXED / OUT_OF_SCOPE / NEEDS_HUMAN. A
    dismissed issue goes back to OPEN but must not be auto-queued again (it would just
    spend tokens on the same verdict); queueing it by hand still works."""
    row = conn.execute(
        "SELECT status FROM ai_runs WHERE issue_row_id = ? ORDER BY id DESC LIMIT 1", (issue_row_id,)
    ).fetchone()
    return bool(row and row["status"] in TRIAGE_STATUSES)


def dismiss_triaged_issue(issue_row_id: int) -> dict | None:
    """Dismiss an ALREADY_FIXED / OUT_OF_SCOPE / NEEDS_HUMAN verdict: back to OPEN."""
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE issues SET workflow_status = 'OPEN', first_assigned_at = NULL, updated_at = ? "
            "WHERE id = ? AND workflow_status IN ('ALREADY_FIXED', 'OUT_OF_SCOPE', 'NEEDS_HUMAN')",
            (utc_now(), issue_row_id),
        )
        conn.commit()
    finally:
        conn.close()
    return get_issue(issue_row_id)


def _stop_not_started(conn: sqlite3.Connection, row_id: int, now_str: str) -> None:
    """Cancel queued/paused jobs and mark the issue as handled by a linked PR."""
    conn.execute(
        "UPDATE job_queue SET status = 'CANCELLED' "
        "WHERE issue_row_id = ? AND status IN ('WAITING', 'PAUSED')",
        (row_id,),
    )
    conn.execute(
        "UPDATE issues SET workflow_status = 'PR_LINKED', first_assigned_at = NULL, "
        "updated_at = ? WHERE id = ?",
        (now_str, row_id),
    )


def sync_repo_issues(
    repo: dict, gh_issues: list[dict], linked_prs: dict[int, list[dict]] | None = None
) -> dict:
    """Mirror GitHub's open issues into the database and drive auto-queueing.

    linked_prs maps issue number -> linked pull requests. None means GitHub
    could not be asked this time, so the stored links are kept as they are.
    """
    repo_id = repo["id"]
    target_user = (repo.get("github_username") or "").strip().lower()
    auto_trigger = bool(repo.get("auto_trigger_assigned", 1))
    debounce_sec = int(repo.get("debounce_seconds", 150))
    skip_labels = {
        s.strip().lower()
        for s in (repo.get("skip_labels") or "").split(",")
        if s.strip()
    }
    now_str = utc_now()
    now_dt = datetime.now(timezone.utc)

    conn = get_conn()
    stats = {"synced": 0, "queued": 0, "debouncing": 0, "closed": 0, "pr_linked": 0}
    try:
        open_numbers = set()
        for item in gh_issues:
            num = int(item["number"])
            open_numbers.add(num)
            assignees = [
                {"login": a.get("login", ""), "avatar_url": a.get("avatar_url", "")}
                for a in item.get("assignees", [])
            ]
            labels = [
                {
                    "name": lb.get("name", ""),
                    "color": lb.get("color", "6b7280"),
                    "description": lb.get("description") or "",
                }
                for lb in item.get("labels", [])
            ]
            is_assigned_to_me = bool(target_user) and any(
                (a["login"] or "").lower() == target_user for a in assignees
            )
            has_skip_label = any((lb["name"] or "").lower() in skip_labels for lb in labels)
            eligible_for_auto = auto_trigger and is_assigned_to_me and not has_skip_label

            existing = conn.execute(
                "SELECT id, workflow_status, first_assigned_at, linked_prs_json FROM issues "
                "WHERE repo_id = ? AND issue_number = ?",
                (repo_id, num),
            ).fetchone()

            if linked_prs is not None:
                linked = linked_prs.get(num, [])
            elif existing is not None:
                linked = json.loads(existing["linked_prs_json"] or "[]")
            else:
                linked = []
            has_pr = bool(active_linked_prs(linked))

            if existing is None:
                initial_status = "OPEN"
                first_assigned = None
                if has_pr:
                    initial_status = "PR_LINKED"
                    stats["pr_linked"] += 1
                elif eligible_for_auto:
                    if debounce_sec <= 0:
                        initial_status = "QUEUED"
                    else:
                        initial_status = "PENDING_DEBOUNCE"
                        stats["debouncing"] += 1
                    first_assigned = now_str

                cur = conn.execute(
                    """
                    INSERT INTO issues (
                        repo_id, issue_number, title, url, body_text, gh_state,
                        author_login, author_avatar, assignees_json, labels_json,
                        comments_count, gh_created_at, gh_updated_at,
                        workflow_status, first_assigned_at, updated_at, linked_prs_json
                    ) VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        repo_id,
                        num,
                        item.get("title", ""),
                        item.get("html_url", ""),
                        item.get("body") or "",
                        (item.get("user") or {}).get("login", ""),
                        (item.get("user") or {}).get("avatar_url", ""),
                        json.dumps(assignees),
                        json.dumps(labels),
                        int(item.get("comments", 0)),
                        item.get("created_at", ""),
                        item.get("updated_at", ""),
                        initial_status,
                        first_assigned,
                        now_str,
                        json.dumps(linked),
                    ),
                )
                if initial_status == "QUEUED":
                    enqueue_issue(repo_id, int(cur.lastrowid), priority=2, is_manual=False, conn=conn)
                    stats["queued"] += 1
            else:
                row_id = int(existing["id"])
                wf = existing["workflow_status"]
                first_assigned = existing["first_assigned_at"]

                conn.execute(
                    """
                    UPDATE issues
                    SET title = ?, url = ?, body_text = ?, gh_state = 'open',
                        author_login = ?, author_avatar = ?, assignees_json = ?,
                        labels_json = ?, comments_count = ?, gh_updated_at = ?, updated_at = ?,
                        linked_prs_json = ?
                    WHERE id = ?
                    """,
                    (
                        item.get("title", ""),
                        item.get("html_url", ""),
                        item.get("body") or "",
                        (item.get("user") or {}).get("login", ""),
                        (item.get("user") or {}).get("avatar_url", ""),
                        json.dumps(assignees),
                        json.dumps(labels),
                        int(item.get("comments", 0)),
                        item.get("updated_at", ""),
                        now_str,
                        json.dumps(linked),
                        row_id,
                    ),
                )

                has_active_job = conn.execute(
                    "SELECT 1 FROM job_queue WHERE issue_row_id = ? AND status = 'ACTIVE'",
                    (row_id,),
                ).fetchone()

                if has_pr:
                    # A PR already exists. Work the AI has not started is stopped;
                    # anything already running is left to finish.
                    if wf in NOT_STARTED_STATUSES and not has_active_job:
                        _stop_not_started(conn, row_id, now_str)
                        stats["pr_linked"] += 1
                    stats["synced"] += 1
                    continue

                if wf == "PR_LINKED":
                    # The linked PR was closed without merging: the issue is open again.
                    conn.execute(
                        "UPDATE issues SET workflow_status = 'OPEN', updated_at = ? WHERE id = ?",
                        (now_str, row_id),
                    )
                    wf = "OPEN"

                if wf == "OPEN" and eligible_for_auto and not _has_triage_verdict(conn, row_id):
                    if debounce_sec <= 0:
                        enqueue_issue(repo_id, row_id, priority=2, is_manual=False, conn=conn)
                        stats["queued"] += 1
                    else:
                        conn.execute(
                            "UPDATE issues SET workflow_status = 'PENDING_DEBOUNCE', "
                            "first_assigned_at = ? WHERE id = ?",
                            (now_str, row_id),
                        )
                        stats["debouncing"] += 1

                elif wf == "PENDING_DEBOUNCE":
                    if not eligible_for_auto:
                        conn.execute(
                            "UPDATE issues SET workflow_status = 'OPEN', "
                            "first_assigned_at = NULL WHERE id = ?",
                            (row_id,),
                        )
                    else:
                        elapsed = debounce_sec
                        if first_assigned:
                            started = datetime.strptime(
                                first_assigned, "%Y-%m-%d %H:%M:%S"
                            ).replace(tzinfo=timezone.utc)
                            elapsed = (now_dt - started).total_seconds()
                        if elapsed >= debounce_sec:
                            enqueue_issue(repo_id, row_id, priority=2, is_manual=False, conn=conn)
                            stats["queued"] += 1
                        else:
                            stats["debouncing"] += 1

                elif wf == "QUEUED" and not is_assigned_to_me:
                    auto_job = conn.execute(
                        "SELECT id FROM job_queue WHERE issue_row_id = ? "
                        "AND status = 'WAITING' AND is_manual = 0",
                        (row_id,),
                    ).fetchone()
                    if auto_job:
                        conn.execute(
                            "UPDATE job_queue SET status = 'CANCELLED' WHERE id = ?",
                            (auto_job["id"],),
                        )
                        conn.execute(
                            "UPDATE issues SET workflow_status = 'OPEN', "
                            "first_assigned_at = NULL WHERE id = ?",
                            (row_id,),
                        )

            stats["synced"] += 1

        existing_open = conn.execute(
            "SELECT id, issue_number, workflow_status FROM issues "
            "WHERE repo_id = ? AND gh_state = 'open' AND issue_number > 0",  # tasks (< 0) aren't on GitHub
            (repo_id,),
        ).fetchall()
        for row in existing_open:
            if int(row["issue_number"]) not in open_numbers:
                conn.execute(
                    "UPDATE issues SET gh_state = 'closed', updated_at = ? WHERE id = ?",
                    (now_str, row["id"]),
                )
                conn.execute(
                    "UPDATE job_queue SET status = 'CANCELLED' "
                    "WHERE issue_row_id = ? AND status = 'WAITING'",
                    (row["id"],),
                )
                stats["closed"] += 1

        conn.execute(
            "UPDATE repos SET last_synced_at = ? WHERE id = ?",
            (now_str, repo_id),
        )
        conn.commit()
        return stats
    finally:
        conn.close()


def index_history(repo_id: int, rows: list[dict]) -> int:
    """Add rows ({ref_type, ref_id, title, body, files}) to the BM25 history index.
    A row that is already there (same repo, ref_type, ref_id) is replaced, so
    re-syncing never creates duplicates."""
    if not rows:
        return 0
    conn = get_conn()
    try:
        for r in rows:
            conn.execute(
                "DELETE FROM history_fts WHERE repo_id = ? AND ref_type = ? AND ref_id = ?",
                (repo_id, r["ref_type"], r["ref_id"]),
            )
            conn.execute(
                "INSERT INTO history_fts (repo_id, ref_type, ref_id, title, body, files_changed) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (repo_id, r["ref_type"], r["ref_id"], r.get("title") or "",
                 (r.get("body") or "")[:2000], r.get("files") or ""),
            )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


def index_commits_fts(repo_id: int, commits: list[dict]) -> int:
    return index_history(repo_id, [
        {"ref_type": "COMMIT", "ref_id": c["sha"], "title": c["subject"], "body": c["body"], "files": c["files"]}
        for c in commits
    ])


def index_merged_prs(repo_id: int, prs: list[dict]) -> int:
    rows = []
    for p in prs:
        closes = " ".join(f"Closes #{n}" for n in p.get("closes") or [])
        body = (f"{closes}\n" if closes else "") + (p.get("body") or "")
        rows.append({"ref_type": "PR", "ref_id": f"#{p['number']}", "title": p.get("title") or "",
                     "body": body, "files": ", ".join((p.get("files") or [])[:40])})
    return index_history(repo_id, rows)


def index_closed_issues(repo_id: int, issues: list[dict]) -> int:
    rows = []
    for i in issues:
        reason = {"completed": "Closed as completed.", "not_planned": "Closed as not planned."}.get(i.get("state_reason") or "", "Closed.")
        rows.append({"ref_type": "CLOSED_ISSUE", "ref_id": f"#{i['number']}", "title": i.get("title") or "",
                     "body": f"{reason}\n{i.get('body') or ''}", "files": ""})
    return index_history(repo_id, rows)


def reset_commit_index(repo_id: int) -> None:
    """Drop indexed commits so they are indexed again (used once after the parser fix)."""
    conn = get_conn()
    try:
        conn.execute("DELETE FROM history_fts WHERE repo_id = ? AND ref_type = 'COMMIT'", (repo_id,))
        conn.commit()
    finally:
        conn.close()


def list_issues(repo_id: int, include_closed: bool = False) -> list[dict]:
    conn = get_conn()
    try:
        sql = """
            SELECT i.*, r.slug AS repo_slug, r.display_name AS repo_name,
                   r.github_username AS repo_target_user
            FROM issues i
            JOIN repos r ON r.id = i.repo_id
            WHERE i.repo_id = ?
        """
        params: list = [repo_id]
        if not include_closed:
            sql += " AND i.gh_state = 'open'"
        # AI tasks (negative numbers) first, newest first, then GitHub issues newest first.
        sql += " ORDER BY (i.issue_number < 0) DESC, ABS(i.issue_number) DESC"
        rows = conn.execute(sql, params).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["assignees"] = json.loads(item.pop("assignees_json", "[]") or "[]")
            item["labels"] = json.loads(item.pop("labels_json", "[]") or "[]")
            item["changed_files"] = json.loads(item.pop("changed_files_json", "[]") or "[]")
            item["linked_prs"] = json.loads(item.pop("linked_prs_json", "[]") or "[]")
            out.append(item)
        return out
    finally:
        conn.close()


def get_issue(issue_row_id: int) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            """
            SELECT i.*, r.slug AS repo_slug, r.display_name AS repo_name,
                   r.github_owner, r.github_repo, r.github_username AS repo_target_user
            FROM issues i
            JOIN repos r ON r.id = i.repo_id
            WHERE i.id = ?
            """,
            (issue_row_id,),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["assignees"] = json.loads(item.pop("assignees_json", "[]") or "[]")
        item["labels"] = json.loads(item.pop("labels_json", "[]") or "[]")
        item["changed_files"] = json.loads(item.pop("changed_files_json", "[]") or "[]")
        item["linked_prs"] = json.loads(item.pop("linked_prs_json", "[]") or "[]")
        return item
    finally:
        conn.close()


def set_issue_workflow(issue_row_id: int, action: str, ai_provider: str | None = None, **queue_options) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id, repo_id, workflow_status FROM issues WHERE id = ?",
            (issue_row_id,),
        ).fetchone()
        if not row:
            return None
        now_str = utc_now()
        if action == "pause":
            conn.execute(
                "UPDATE job_queue SET status = 'PAUSED' WHERE issue_row_id = ? AND status = 'WAITING'",
                (issue_row_id,),
            )
            conn.execute(
                "UPDATE issues SET workflow_status = 'PAUSED', updated_at = ? WHERE id = ?",
                (now_str, issue_row_id),
            )
        elif action == "cancel":
            conn.execute(
                "UPDATE job_queue SET status = 'CANCELLED' WHERE issue_row_id = ? AND status IN ('WAITING', 'PAUSED')",
                (issue_row_id,),
            )
            conn.execute(
                "UPDATE issues SET workflow_status = 'CANCELLED', updated_at = ? WHERE id = ?",
                (now_str, issue_row_id),
            )
        elif action == "resume":
            linked = conn.execute(
                "SELECT linked_prs_json FROM issues WHERE id = ?", (issue_row_id,)
            ).fetchone()
            if active_linked_prs(json.loads(linked["linked_prs_json"] or "[]")):
                _stop_not_started(conn, issue_row_id, now_str)
                conn.commit()
                return get_issue(issue_row_id)
            paused_job = conn.execute(
                "SELECT id FROM job_queue WHERE issue_row_id = ? AND status = 'PAUSED' ORDER BY id DESC LIMIT 1",
                (issue_row_id,),
            ).fetchone()
            if paused_job:
                conn.execute(
                    "UPDATE job_queue SET status = 'WAITING' WHERE id = ?",
                    (paused_job["id"],),
                )
                conn.execute(
                    "UPDATE issues SET workflow_status = 'QUEUED', updated_at = ? WHERE id = ?",
                    (now_str, issue_row_id),
                )
            else:
                conn.execute(
                    "UPDATE issues SET workflow_status = 'OPEN', first_assigned_at = NULL, updated_at = ? WHERE id = ?",
                    (now_str, issue_row_id),
                )
        elif action == "queue":
            enqueue_issue(
                int(row["repo_id"]),
                issue_row_id,
                job_type=queue_options.pop("job_type", "INITIAL_FIX"),
                priority=queue_options.pop("priority", 2),
                is_manual=True,
                conn=conn,
                ai_provider=ai_provider,
                **queue_options,
            )
        conn.commit()
        return get_issue(issue_row_id)
    finally:
        conn.close()


def list_queue() -> dict:
    conn = get_conn()
    try:
        rows = conn.execute(
            """
            SELECT q.*, i.issue_number, i.title AS issue_title, i.url AS issue_url,
                   i.workflow_status, r.display_name AS repo_name, r.slug AS repo_slug,
                   CASE q.status WHEN 'ACTIVE' THEN (
                       SELECT a.activity FROM ai_runs a
                       WHERE a.issue_row_id = q.issue_row_id AND a.status = 'RUNNING'
                       ORDER BY a.id DESC LIMIT 1
                   ) END AS activity
            FROM job_queue q
            JOIN issues i ON i.id = q.issue_row_id
            JOIN repos r ON r.id = q.repo_id
            WHERE q.status IN ('ACTIVE', 'WAITING')
            ORDER BY
                CASE q.status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                q.priority ASC,
                q.position ASC,
                q.created_at ASC
            """
        ).fetchall()
        items = [dict(r) for r in rows]
        active = [x for x in items if x["status"] == "ACTIVE"]
        waiting = [x for x in items if x["status"] == "WAITING"]
        return {
            "paused": get_setting("queue_paused", "0") == "1",
            "active": active[0] if active else None,
            "waiting": waiting,
        }
    finally:
        conn.close()


def reorder_queue(ordered_ids: list[int]) -> None:
    conn = get_conn()
    try:
        for idx, qid in enumerate(ordered_ids, start=1):
            conn.execute(
                "UPDATE job_queue SET position = ? WHERE id = ? AND status = 'WAITING'",
                (idx, int(qid)),
            )
        conn.commit()
    finally:
        conn.close()


def set_queue_priority(queue_id: int, priority: int) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE job_queue SET priority = ? WHERE id = ? AND status = 'WAITING'",
            (int(priority), int(queue_id)),
        )
        conn.commit()
    finally:
        conn.close()


def remove_queue_item(queue_id: int) -> None:
    conn = get_conn()
    try:
        row = conn.execute("SELECT issue_row_id FROM job_queue WHERE id = ?", (queue_id,)).fetchone()
        if row:
            conn.execute("UPDATE job_queue SET status = 'CANCELLED' WHERE id = ?", (queue_id,))
            conn.execute(
                "UPDATE issues SET workflow_status = 'OPEN', updated_at = ? WHERE id = ? AND workflow_status = 'QUEUED'",
                (utc_now(), row["issue_row_id"]),
            )
            conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# AI runs (Phase 2 worker)
# ---------------------------------------------------------------------------

MAX_RUN_LOG_CHARS = 200_000  # keep the newest part of very chatty runs


def create_ai_run(issue_id: int, repo_id: int, provider: str) -> int:
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO ai_runs (issue_row_id, repo_id, provider, status, started_at) "
            "VALUES (?, ?, ?, 'RUNNING', ?)",
            (issue_id, repo_id, provider, utc_now()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def append_ai_run_log(run_id: int, line: str) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE ai_runs SET logs = substr(logs || ? || char(10), -?) WHERE id = ?",
            (line, MAX_RUN_LOG_CHARS, run_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_ai_run_activity(run_id: int, activity: str) -> None:
    """One short line saying what the AI is doing right now ("Editing src/app.ts")."""
    conn = get_conn()
    try:
        conn.execute("UPDATE ai_runs SET activity = ? WHERE id = ?", ((activity or "")[:300], run_id))
        conn.commit()
    finally:
        conn.close()


def set_ai_run_options(run_id: int, **fields) -> None:
    """Record what a run used or did: model, effort, instructions, attachments_json,
    committed, pushed."""
    allowed = {"model", "effort", "instructions", "attachments_json", "committed", "pushed"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if not fields:
        return
    conn = get_conn()
    try:
        conn.execute(
            f"UPDATE ai_runs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), run_id),
        )
        conn.commit()
    finally:
        conn.close()


def get_ai_runs(issue_id: int, limit: int = 5) -> list[dict]:
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM ai_runs WHERE issue_row_id = ? ORDER BY id DESC LIMIT ?", (issue_id, limit)
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def reject_ai_run(run_id: int, issue_row_id: int) -> None:
    """You rejected the AI's work: the run is marked REJECTED and the issue goes to
    REJECTED (it is not picked up again automatically; you can queue it again)."""
    conn = get_conn()
    try:
        now = utc_now()
        conn.execute("UPDATE ai_runs SET status = 'REJECTED' WHERE id = ?", (run_id,))
        conn.execute(
            "UPDATE issues SET workflow_status = 'REJECTED', branch_name = NULL, ai_question = NULL, "
            "updated_at = ? WHERE id = ?",
            (now, issue_row_id),
        )
        conn.commit()
    finally:
        conn.close()


def create_task(repo_id: int, title: str, prompt: str) -> int:
    """A job you typed in yourself (no GitHub issue). Stored as an issue row with a
    negative number: task 1 is -1, task 2 is -2, ... Numbers come from a per-repo
    counter, so a deleted task's number (and its ai/task-N branch) is never reused."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")  # two tasks created at once can't get the same number
        row = conn.execute(
            "SELECT r.last_task_number AS last, "
            "COALESCE((SELECT MAX(-issue_number) FROM issues WHERE repo_id = r.id AND issue_number < 0), 0) AS top "
            "FROM repos r WHERE r.id = ?",
            (repo_id,),
        ).fetchone()
        if not row:
            conn.rollback()
            raise ValueError(f"Repo {repo_id} not found")
        next_num = max(int(row["last"] or 0), int(row["top"] or 0)) + 1
        conn.execute("UPDATE repos SET last_task_number = ? WHERE id = ?", (next_num, repo_id))
        number = -next_num
        cur = conn.execute(
            "INSERT INTO issues (repo_id, issue_number, title, url, body_text, gh_state, author_login, "
            "gh_created_at, gh_updated_at, workflow_status, updated_at) "
            "VALUES (?, ?, ?, '', ?, 'open', 'you', ?, ?, 'OPEN', ?)",
            (repo_id, number, title, prompt, utc_now(), utc_now(), utc_now()),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def delete_task(issue_row_id: int) -> None:
    conn = get_conn()
    try:
        conn.execute("DELETE FROM job_queue WHERE issue_row_id = ?", (issue_row_id,))
        conn.execute("DELETE FROM ai_runs WHERE issue_row_id = ?", (issue_row_id,))
        conn.execute("DELETE FROM issues WHERE id = ? AND issue_number < 0", (issue_row_id,))
        conn.commit()
    finally:
        conn.close()


def compact_db() -> None:
    """After a big delete: return freed pages to the disk (auto_vacuum=INCREMENTAL
    databases only) and fold the WAL file back into the database so it doesn't grow."""
    conn = get_conn()
    try:
        conn.execute("PRAGMA incremental_vacuum;").fetchall()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def get_result_run(issue_row_id: int) -> dict | None:
    """The AI's current result for an issue: the newest READY_FOR_REVIEW / NEEDS_INPUT run,
    unless you rejected the work since then. A follow-up that failed doesn't hide it."""
    for run in get_ai_runs(issue_row_id, limit=10):
        if run["status"] in ("READY_FOR_REVIEW", "NEEDS_INPUT"):
            return run
        if run["status"] in ("REJECTED", "RUNNING", "CONTINUED"):
            return None
    return None


def set_ai_run_status(run_id: int, status: str) -> None:
    conn = get_conn()
    try:
        conn.execute("UPDATE ai_runs SET status = ? WHERE id = ?", (status, run_id))
        conn.commit()
    finally:
        conn.close()


def search_history(repo_id: int, issue_number: int, title: str, limit: int = 8) -> list[dict]:
    """History that may already fix this issue: first anything that mentions #N
    (commits, merged PRs, closed issues), then BM25 matches on the title's keywords.
    Returns dicts with ref_type, ref_id, title, body, files_changed, mentions_issue."""
    conn = get_conn()
    try:
        found: dict[tuple, dict] = {}
        cols = "ref_type, ref_id, title, body, files_changed"
        if issue_number > 0:
            rows = conn.execute(
                f"SELECT {cols} FROM history_fts WHERE repo_id = ? AND history_fts MATCH ? "
                "ORDER BY rank LIMIT 50",
                (repo_id, f'"{issue_number}"'),
            ).fetchall()
            pattern = re.compile(rf"#{issue_number}\b")
            for r in rows:
                if r["ref_type"] == "CLOSED_ISSUE" and r["ref_id"] == f"#{issue_number}":
                    continue  # the issue itself (closed before, reopened now)
                if pattern.search(f"{r['title']} {r['body']}"):
                    found[(r["ref_type"], r["ref_id"])] = {**dict(r), "mentions_issue": True}
        mentions = list(found.values())[:limit]
        found = {(m["ref_type"], m["ref_id"]): m for m in mentions}
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", title or "") if w.lower() not in _STOP_WORDS][:8]
        if words and len(found) < limit:
            query = " OR ".join(f'"{w}"' for w in words)
            try:
                rows = conn.execute(
                    f"SELECT {cols} FROM history_fts WHERE repo_id = ? AND history_fts MATCH ? "
                    "ORDER BY rank LIMIT ?",
                    (repo_id, query, limit * 2),
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            for r in rows:
                if len(found) >= limit:
                    break
                if issue_number > 0 and r["ref_type"] == "CLOSED_ISSUE" and r["ref_id"] == f"#{issue_number}":
                    continue
                found.setdefault((r["ref_type"], r["ref_id"]), {**dict(r), "mentions_issue": False})
        return list(found.values())[:limit]
    finally:
        conn.close()


_STOP_WORDS = {"from", "with", "that", "this", "when", "should", "have", "into", "missing",
               "issue", "error", "page", "need", "needs", "and", "the", "for", "are", "not"}


def finish_ai_run(
    run_id: int, status: str, branch_name: str, diff_text: str, summary_text: str
) -> None:
    """Close a run and copy the useful bits onto the issue for the dashboard."""
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE ai_runs SET status = ?, branch_name = ?, diff_text = ?, summary_text = ?, "
            "finished_at = ? WHERE id = ?",
            (status, branch_name or None, diff_text or "", summary_text or "", utc_now(), run_id),
        )
        row = conn.execute("SELECT issue_row_id FROM ai_runs WHERE id = ?", (run_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE issues SET branch_name = COALESCE(?, branch_name), ai_summary = ?, "
                "ai_question = ?, updated_at = ? WHERE id = ?",
                (
                    branch_name or None,
                    summary_text or "",
                    (summary_text or "") if status == "NEEDS_INPUT" else None,
                    utc_now(),
                    row["issue_row_id"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def mark_queue_active(job_id: int, issue_id: int) -> None:
    conn = get_conn()
    try:
        conn.execute("UPDATE job_queue SET status = 'ACTIVE' WHERE id = ?", (job_id,))
        conn.execute(
            "UPDATE issues SET workflow_status = 'RUNNING', updated_at = ? WHERE id = ?",
            (utc_now(), issue_id),
        )
        conn.commit()
    finally:
        conn.close()


def finish_queue_job(job_id: int, issue_id: int, issue_status: str) -> None:
    conn = get_conn()
    try:
        conn.execute("UPDATE job_queue SET status = 'DONE' WHERE id = ?", (job_id,))
        conn.execute(
            "UPDATE issues SET workflow_status = ?, updated_at = ? WHERE id = ?",
            (issue_status, utc_now(), issue_id),
        )
        conn.commit()
    finally:
        conn.close()


def skip_queue_job(job_id: int, issue_id: int, issue_status: str) -> None:
    """Drop a waiting job without running it (e.g. a PR was linked meanwhile)."""
    conn = get_conn()
    try:
        conn.execute("UPDATE job_queue SET status = 'CANCELLED' WHERE id = ?", (job_id,))
        conn.execute(
            "UPDATE issues SET workflow_status = ?, first_assigned_at = NULL, updated_at = ? "
            "WHERE id = ?",
            (issue_status, utc_now(), issue_id),
        )
        conn.commit()
    finally:
        conn.close()


def _status_after_lost_run(conn, issue_id: int, fallback: str) -> str:
    """Status for an issue whose run was lost: back to the earlier result if there is one."""
    waiting = conn.execute(
        "SELECT 1 FROM job_queue WHERE issue_row_id = ? AND status = 'WAITING'", (issue_id,)
    ).fetchone()
    if waiting:
        return "QUEUED"
    for r in conn.execute(
        "SELECT status FROM ai_runs WHERE issue_row_id = ? AND status NOT IN ('RUNNING') ORDER BY id DESC LIMIT 10",
        (issue_id,),
    ).fetchall():
        if r["status"] in ("READY_FOR_REVIEW", "NEEDS_INPUT"):
            return r["status"]
        if r["status"] in ("REJECTED", "CONTINUED"):
            break
    return fallback


def recover_interrupted_jobs(busy_issue_id: int | None = None, restarted: bool = True) -> int:
    """Make the database match what is really running.

    Called at startup (nothing runs after a restart, e.g. an auto-deploy) and before
    every worker tick while the worker is idle (busy_issue_id=None). It fixes:
      - ACTIVE jobs nobody is running -> back to the front of the queue;
      - RUNNING AI runs nobody is running -> INTERRUPTED;
      - issues stuck on RUNNING with no active job -> their real status.
    Without this a lost job blocks the queue forever and can't be stopped.
    """
    reason = ("Interrupted: the server restarted. The job was put back in the queue."
              if restarted else "Interrupted: the AI process was lost. The job was put back in the queue.")
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, issue_row_id FROM job_queue WHERE status = 'ACTIVE' AND issue_row_id IS NOT ?",
            (busy_issue_id,),
        ).fetchall()
        runs = conn.execute(
            "SELECT id FROM ai_runs WHERE status = 'RUNNING' AND issue_row_id IS NOT ?", (busy_issue_id,)
        ).fetchall()
        stuck = conn.execute(
            "SELECT i.id FROM issues i WHERE i.workflow_status = 'RUNNING' AND i.id IS NOT ? "
            "AND NOT EXISTS (SELECT 1 FROM job_queue q WHERE q.issue_row_id = i.id AND q.status = 'ACTIVE')",
            (busy_issue_id,),
        ).fetchall()
        if not (rows or runs or stuck):
            return 0
        now = utc_now()
        for r in rows:
            conn.execute("UPDATE job_queue SET status = 'WAITING', priority = 1, position = 0 WHERE id = ?", (r["id"],))
            conn.execute("UPDATE issues SET workflow_status = 'QUEUED', updated_at = ? WHERE id = ?", (now, r["issue_row_id"]))
        for r in runs:
            conn.execute(
                "UPDATE ai_runs SET status = 'INTERRUPTED', finished_at = ?, activity = NULL, "
                "logs = COALESCE(logs, '') || ? || char(10) WHERE id = ?",
                (now, reason, r["id"]),
            )
        for r in stuck:
            conn.execute(
                "UPDATE issues SET workflow_status = ?, updated_at = ? WHERE id = ?",
                (_status_after_lost_run(conn, r["id"], "NEEDS_INPUT"), now, r["id"]),
            )
        conn.commit()
        return len(rows) + len(runs) + len(stuck)
    finally:
        conn.close()


def force_stop_issue(issue_id: int) -> bool:
    """Stop an issue that the worker isn't actually running (e.g. left over from a
    restart): drop its queued/active jobs and end its RUNNING runs. Returns True if
    anything was changed."""
    conn = get_conn()
    try:
        now = utc_now()
        jobs = conn.execute(
            "UPDATE job_queue SET status = 'CANCELLED' WHERE issue_row_id = ? AND status IN ('ACTIVE', 'WAITING')",
            (issue_id,),
        ).rowcount
        runs = conn.execute(
            "UPDATE ai_runs SET status = 'CANCELLED', finished_at = ?, activity = NULL, "
            "logs = COALESCE(logs, '') || '■ Stopped by you (the run was no longer active on the server).' || char(10) "
            "WHERE issue_row_id = ? AND status = 'RUNNING'",
            (now, issue_id),
        ).rowcount
        row = conn.execute("SELECT workflow_status FROM issues WHERE id = ?", (issue_id,)).fetchone()
        stuck = bool(row and row["workflow_status"] in ("RUNNING", "QUEUED"))
        if stuck or jobs or runs:
            conn.execute(
                "UPDATE issues SET workflow_status = ?, updated_at = ? WHERE id = ?",
                (_status_after_lost_run(conn, issue_id, "CANCELLED"), now, issue_id),
            )
        conn.commit()
        return bool(jobs or runs or stuck)
    finally:
        conn.close()


def get_latest_ai_run(issue_id: int) -> dict | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT * FROM ai_runs WHERE issue_row_id = ? ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def set_claude_session(issue_row_id: int, session_id: str, session_hash: str) -> None:
    """The Claude CLI conversation this issue/task continues in ("" = none)."""
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE issues SET claude_session = ?, claude_session_hash = ? WHERE id = ?",
            (session_id or "", session_hash or "", issue_row_id),
        )
        conn.commit()
    finally:
        conn.close()
