import asyncio
import re
import shutil
import time
from contextlib import asynccontextmanager
from pathlib import Path
import os
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import ai_runner
import claude_auth
import gemini_auth
import db
import github_service as gh
from worker import IssueWorker

def _load_env():
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

_load_env()

BASE_DIR = Path(__file__).resolve().parent
REPOS_DIR = BASE_DIR / "repos"

# Live sync timings (seconds).
# Every LIVE_CHECK_SECONDS each repo gets one cheap "anything changed?" request to
# GitHub (a 304 reply is free under GitHub's rate limit). Issues and linked PRs are
# re-synced right away when something changed, and at least every
# ISSUE_REFRESH_SECONDS anyway (PR links and debounce timers need this). The heavier
# git fetch + commit indexing runs every FULL_SYNC_SECONDS.
LIVE_CHECK_SECONDS = 2
ISSUE_REFRESH_SECONDS = 30
FULL_SYNC_SECONDS = 120

_repo_locks: dict[int, asyncio.Lock] = {}
_git_locks: dict[int, asyncio.Lock] = {}
_activity_etags: dict[int, str | None] = {}
_last_issue_sync: dict[int, float] = {}
_last_full_sync: dict[int, float] = {}


def _lock(repo_id: int) -> asyncio.Lock:
    """One sync at a time per repo, so the poller and the Sync button never collide."""
    if repo_id not in _repo_locks:
        _repo_locks[repo_id] = asyncio.Lock()
    return _repo_locks[repo_id]


def _git_lock(repo_id: int) -> asyncio.Lock:
    """Guards the repo's working copy. Held by the AI worker for a whole run and by
    git fetch, so they never run git in the same clone at once. Kept separate from
    _lock so issue syncing stays live while the AI is working."""
    if repo_id not in _git_locks:
        _git_locks[repo_id] = asyncio.Lock()
    return _git_locks[repo_id]


def _repo_and_token(repo_id: int) -> tuple[dict, str]:
    repo = db.get_repo(repo_id, include_secret=True)
    if not repo:
        raise ValueError("Repo not found")
    token = db.get_repo_token(repo)
    if not token:
        raise ValueError("No GitHub token configured")
    return repo, token


async def _sync_issues_unlocked(repo: dict, token: str) -> dict:
    gh_issues = await gh.fetch_open_issues(repo["github_owner"], repo["github_repo"], token)
    linked_prs = await gh.fetch_linked_prs(repo["github_owner"], repo["github_repo"], token)
    stats = db.sync_repo_issues(repo, gh_issues, linked_prs)
    _last_issue_sync[repo["id"]] = time.monotonic()
    return stats


async def sync_issues(repo_id: int) -> dict:
    """Issues + linked PRs only (no git). Used by the live poller."""
    async with _lock(repo_id):
        repo, token = _repo_and_token(repo_id)
        return await _sync_issues_unlocked(repo, token)


async def sync_single_repo(repo_id: int) -> dict:
    """Full sync: git fetch, commit indexing, issues and linked PRs."""
    async with _lock(repo_id):
        repo, token = _repo_and_token(repo_id)
        local_path = Path(repo["local_path"])
        try:
            indexed = 0
            repo_update: dict = {"clone_status": "READY", "clone_error": None}
            git_lock = _git_lock(repo_id)
            # If the AI worker is using the clone, skip git this time (issues still
            # sync) rather than making the caller wait for the whole AI run.
            if not git_lock.locked():
                async with git_lock:
                    await gh.clone_or_fetch_repo(
                        repo["github_owner"],
                        repo["github_repo"],
                        local_path,
                        repo["default_branch"],
                        token,
                    )
                    latest_sha, new_commits = await gh.extract_new_commits(
                        local_path, repo["default_branch"], repo.get("last_commit_sha")
                    )
                indexed = db.index_commits_fts(repo_id, new_commits)
                repo_update["last_commit_sha"] = latest_sha
            stats = await _sync_issues_unlocked(repo, token)
            db.update_repo(repo_id, repo_update)
            _last_full_sync[repo_id] = time.monotonic()
            stats["commits_indexed"] = indexed
            return stats
        except Exception as exc:
            db.update_repo(repo_id, {"clone_status": "ERROR", "clone_error": str(exc)[:400]})
            raise


_background_tasks: set[asyncio.Task] = set()


async def _quiet(coro) -> None:
    try:
        await coro
    except Exception:
        pass  # failures are recorded on the repo (clone_status / clone_error)


async def _live_tick(r: dict) -> None:
    repo_id = r["id"]
    if _lock(repo_id).locked():
        return  # a sync for this repo is already running
    now = time.monotonic()
    if now - _last_full_sync.get(repo_id, 0) >= FULL_SYNC_SECONDS:
        _last_full_sync[repo_id] = now  # don't retry a failing full sync every 2 s
        # git fetch can take a while: run it in the background so other repos stay live.
        task = asyncio.create_task(_quiet(sync_single_repo(repo_id)))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return
    repo, token = _repo_and_token(repo_id)
    changed, etag = await gh.check_issue_activity(
        repo["github_owner"], repo["github_repo"], token, _activity_etags.get(repo_id)
    )
    _activity_etags[repo_id] = etag
    if changed or now - _last_issue_sync.get(repo_id, 0) >= ISSUE_REFRESH_SECONDS:
        await sync_issues(repo_id)


async def live_poller() -> None:
    while True:
        repos = [
            r for r in db.list_repos()
            if r.get("enabled") and r.get("clone_status") != "CLONING"
        ]
        # return_exceptions: one repo failing (network, token) must not stop the others.
        await asyncio.gather(*(_live_tick(r) for r in repos), return_exceptions=True)
        await asyncio.sleep(LIVE_CHECK_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    task = asyncio.create_task(live_poller())
    worker = IssueWorker(git_lock=_git_lock)
    worker.start()
    try:
        yield
    finally:
        await worker.stop()
        task.cancel()
        # Don't leave a half-finished `claude auth login` / `agy login` running.
        await claude_auth.cancel_login()
        await gemini_auth.cancel_login()


app = FastAPI(title="Issue Automation Portal", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class GitHubConnectBody(BaseModel):
    token: str


class AddRepoBody(BaseModel):
    repo_url: str
    display_name: str = ""
    default_branch: str = ""
    token_override: str = ""
    git_author_name: str = "Muhammad Abrash"
    git_author_email: str = "muhammad.abrash@digitaltribe.dev"
    github_username: str = ""
    allow_branch_commit: bool = True
    allow_branch_push: bool = False
    allow_auto_pr: bool = False
    auto_trigger_assigned: bool = True
    debounce_seconds: int = 150
    skip_labels: str = "no-claude,already fixed,needs-human"
    ai_provider: str = ""  # "" = inherit the global default


class UpdateRepoBody(BaseModel):
    display_name: str | None = None
    default_branch: str | None = None
    token_override: str | None = None
    git_author_name: str | None = None
    git_author_email: str | None = None
    github_username: str | None = None
    allow_branch_commit: bool | None = None
    allow_branch_push: bool | None = None
    allow_auto_pr: bool | None = None
    auto_trigger_assigned: bool | None = None
    debounce_seconds: int | None = None
    skip_labels: str | None = None
    enabled: bool | None = None
    ai_provider: str | None = None  # "" = inherit the global default


class QueueIssueBody(BaseModel):
    ai_provider: str | None = None  # per-task override; None/"" = repo or global default


class AiConfigBody(BaseModel):
    default_ai_provider: str = "claude"
    claude_model_name: str | None = None
    gemini_model_name: str | None = None
    ai_rules: str | None = None


class ClaudeLoginCodeBody(BaseModel):
    code: str


class ReorderQueueBody(BaseModel):
    ordered_ids: list[int]


class PriorityBody(BaseModel):
    priority: int


@app.middleware("http")
async def check_api_secret(request: Request, call_next):
    secret = os.getenv("API_SECRET", "").strip()
    if secret and request.url.path.startswith("/api/") and request.method != "OPTIONS":
        if request.headers.get("x-api-key") != secret:
            return JSONResponse({"detail": "Unauthorized"}, status_code=401)
    return await call_next(request)

@app.get("/")
async def health():
    return {"ok": True, "service": "issue-bot"}


@app.get("/api/changes")
async def api_changes():
    """Tiny endpoint the dashboard polls; it reloads data only when this changes."""
    return {"version": db.data_fingerprint()}


@app.get("/api/ai/status")
async def api_ai_status():
    # check_cli_status runs `<cli> --version` (blocking), so keep it off the event loop.
    cli = await asyncio.to_thread(ai_runner.check_cli_status)
    provider = db.get_setting("default_ai_provider", "claude") or "claude"
    return {
        "cli": cli,
        "default_ai_provider": provider if provider in db.VALID_AI_PROVIDERS else "claude",
        "claude_model_name": db.get_setting("claude_model_name", ""),
        "gemini_model_name": db.get_setting("gemini_model_name", ""),
        "ai_rules": db.get_setting("ai_rules", "") or ai_runner.DEFAULT_AI_RULES,
        "default_ai_rules": ai_runner.DEFAULT_AI_RULES,
        "claude_install_command": claude_auth.INSTALL_COMMAND,
    }


@app.post("/api/ai/config")
async def api_ai_config(body: AiConfigBody):
    try:
        provider = db.normalize_ai_provider(body.default_ai_provider, allow_empty=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    db.set_setting("default_ai_provider", provider)
    if body.claude_model_name is not None:
        db.set_setting("claude_model_name", body.claude_model_name.strip())
    if body.gemini_model_name is not None:
        db.set_setting("gemini_model_name", body.gemini_model_name.strip())
    if body.ai_rules is not None:
        rules = body.ai_rules.strip()
        # Saving the built-in rules (or nothing) stores "", i.e. "use the default".
        db.set_setting("ai_rules", "" if rules == ai_runner.DEFAULT_AI_RULES.strip() else rules)
    return await api_ai_status()


# ---- Claude CLI: install + "Connect Claude" sign-in -------------------------

@app.post("/api/ai/claude/install")
async def api_claude_install():
    try:
        result = await asyncio.to_thread(claude_auth.install_cli)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**result, "status": await api_ai_status()}


AUTH_MODULES = {"claude": claude_auth, "gemini": gemini_auth}


def _auth_module(provider: str):
    mod = AUTH_MODULES.get(provider)
    if not mod:
        raise HTTPException(status_code=404, detail="Unknown AI provider")
    return mod


@app.post("/api/ai/{provider}/login/start")
async def api_ai_login_start(provider: str):
    """Starts the CLI's headless sign-in; returns the URL to open in your browser."""
    mod = _auth_module(provider)
    try:
        return await mod.start_login()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/ai/{provider}/login/complete")
async def api_ai_login_complete(provider: str, body: ClaudeLoginCodeBody):
    """Sends the code shown after signing in to the waiting CLI."""
    mod = _auth_module(provider)
    try:
        auth = await mod.complete_login(body.code)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"auth": auth, "status": await api_ai_status()}


@app.post("/api/ai/{provider}/login/cancel")
async def api_ai_login_cancel(provider: str):
    await _auth_module(provider).cancel_login()
    return {"ok": True}


@app.post("/api/ai/{provider}/logout")
async def api_ai_logout(provider: str):
    mod = _auth_module(provider)
    await mod.cancel_login()
    await mod.logout()
    return await api_ai_status()


@app.get("/api/github/status")
async def github_status():
    token = db.get_setting("github_default_token", "")
    return {
        "connected": bool(token),
        "username": db.get_setting("github_username", ""),
        "name": db.get_setting("github_name", ""),
        "avatar_url": db.get_setting("github_avatar", ""),
    }


@app.post("/api/github/connect")
async def github_connect(body: GitHubConnectBody):
    token = body.token.strip()
    if not token:
        raise HTTPException(status_code=400, detail="Token is required")
    try:
        user = await gh.verify_token(token)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    db.set_setting("github_default_token", token)
    db.set_setting("github_username", user["login"])
    db.set_setting("github_name", user["name"])
    db.set_setting("github_avatar", user["avatar_url"])
    return {"connected": True, **user}


@app.get("/api/github/repos")
async def api_github_repos():
    token = db.get_setting("github_default_token", "")
    if not token:
        return {"repos": []}
    try:
        items = await gh.fetch_user_repos(token)
        return {"repos": items}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/repos")
async def api_list_repos():
    return {"repos": db.list_repos()}


@app.post("/api/repos")
async def api_add_repo(body: AddRepoBody):
    try:
        owner, repo_name = gh.parse_repo_url(body.repo_url)
        ai_provider = db.normalize_ai_provider(body.ai_provider)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    token = body.token_override.strip() or db.get_setting("github_default_token", "")
    if not token:
        raise HTTPException(status_code=400, detail="Connect GitHub first or provide a repo PAT")

    try:
        meta = await gh.fetch_repo_meta(owner, repo_name, token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", f"{owner}-{repo_name}").lower().strip("-")
    local_path = REPOS_DIR / slug
    gh_user = body.github_username.strip() or db.get_setting("github_username", "Abrash-Official")

    try:
        created = db.create_repo(
            {
                "slug": slug,
                "display_name": body.display_name.strip() or repo_name,
                "github_owner": owner,
                "github_repo": repo_name,
                "repo_url": meta["html_url"],
                "default_branch": body.default_branch.strip() or meta["default_branch"],
                "local_path": str(local_path),
                "token_override": body.token_override.strip() or None,
                "git_author_name": body.git_author_name.strip() or "Muhammad Abrash",
                "git_author_email": body.git_author_email.strip() or "muhammad.abrash@digitaltribe.dev",
                "github_username": gh_user,
                "allow_branch_commit": body.allow_branch_commit,
                "allow_branch_push": body.allow_branch_push,
                "allow_auto_pr": body.allow_auto_pr,
                "auto_trigger_assigned": body.auto_trigger_assigned,
                "debounce_seconds": body.debounce_seconds,
                "skip_labels": body.skip_labels,
                "ai_provider": ai_provider,
            }
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Repo may already exist: {exc}")

    asyncio.create_task(_safe_sync(created["id"]))
    return {"repo": created}


async def _safe_sync(repo_id: int) -> None:
    try:
        await sync_single_repo(repo_id)
    except Exception:
        pass


@app.patch("/api/repos/{repo_id}")
async def api_update_repo(repo_id: int, body: UpdateRepoBody):
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    for bool_key in (
        "allow_branch_commit",
        "allow_branch_push",
        "allow_auto_pr",
        "auto_trigger_assigned",
        "enabled",
    ):
        if bool_key in payload:
            payload[bool_key] = int(bool(payload[bool_key]))
    if "token_override" in payload and payload["token_override"] == "":
        payload.pop("token_override")
    if "ai_provider" in payload:
        try:
            payload["ai_provider"] = db.normalize_ai_provider(payload["ai_provider"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    updated = db.update_repo(repo_id, payload)
    if not updated:
        raise HTTPException(status_code=404, detail="Repo not found")
    return {"repo": updated}


@app.post("/api/repos/{repo_id}/sync")
async def api_sync_repo(repo_id: int):
    try:
        stats = await sync_single_repo(repo_id)
        return {"ok": True, "stats": stats, "repo": db.get_repo(repo_id)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/repos/{repo_id}")
async def api_delete_repo(repo_id: int, delete_files: bool = False):
    repo = db.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    local_path = Path(repo["local_path"])
    db.delete_repo(repo_id)
    if delete_files and local_path.exists():
        shutil.rmtree(local_path, ignore_errors=True)
    return {"ok": True}


@app.get("/api/repos/{repo_id}/issues")
async def api_list_issues(repo_id: int, include_closed: bool = False):
    repo = db.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    return {"repo": repo, "issues": db.list_issues(repo_id, include_closed=include_closed)}


@app.get("/api/issues/{issue_row_id}")
async def api_issue_detail(issue_row_id: int, comments: bool = True):
    """Issue detail, GitHub comments and the latest AI run (logs, diff, summary, branch).

    comments=false skips the GitHub call; the dashboard uses it to refresh the AI
    run section every few seconds while a run is streaming logs.
    """
    issue = db.get_issue(issue_row_id)
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")
    gh_comments = []
    if comments:
        repo = db.get_repo(issue["repo_id"], include_secret=True)
        token = db.get_repo_token(repo) if repo else ""
        if token:
            gh_comments, body_html = await asyncio.gather(
                gh.fetch_issue_comments(
                    issue["github_owner"], issue["github_repo"], issue["issue_number"], token
                ),
                gh.fetch_issue_body_html(
                    issue["github_owner"], issue["github_repo"], issue["issue_number"], token
                ),
            )
            issue["body_html"] = body_html
    return {"issue": issue, "comments": gh_comments, "ai_run": db.get_latest_ai_run(issue_row_id)}


@app.post("/api/issues/{issue_row_id}/{action}")
async def api_issue_action(issue_row_id: int, action: str, body: QueueIssueBody | None = None):
    if action not in ("queue", "pause", "cancel", "resume"):
        raise HTTPException(status_code=400, detail="Unsupported action")
    ai_provider = None
    if action == "queue" and body is not None and body.ai_provider is not None:
        try:
            ai_provider = db.normalize_ai_provider(body.ai_provider)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if action in ("queue", "resume"):
        current = db.get_issue(issue_row_id)
        if not current:
            raise HTTPException(status_code=404, detail="Issue not found")
        prs = db.active_linked_prs(current.get("linked_prs"))
        if prs:
            db.set_issue_workflow(issue_row_id, "resume")  # marks it PR_LINKED, cancels waiting jobs
            nums = ", ".join(f"#{p['number']}" for p in prs)
            raise HTTPException(
                status_code=409,
                detail=f"Issue already has a linked pull request ({nums}); the AI will not start it.",
            )
    updated = db.set_issue_workflow(issue_row_id, action, ai_provider=ai_provider)
    if not updated:
        raise HTTPException(status_code=404, detail="Issue not found")
    return {"issue": updated, "queue": db.list_queue()}


@app.get("/api/queue")
async def api_get_queue():
    return db.list_queue()


@app.post("/api/queue/toggle-pause")
async def api_toggle_queue_pause():
    current = db.get_setting("queue_paused", "0") == "1"
    db.set_setting("queue_paused", "0" if current else "1")
    return db.list_queue()


@app.post("/api/queue/reorder")
async def api_reorder_queue(body: ReorderQueueBody):
    db.reorder_queue(body.ordered_ids)
    return db.list_queue()


@app.post("/api/queue/{queue_id}/priority")
async def api_queue_priority(queue_id: int, body: PriorityBody):
    db.set_queue_priority(queue_id, body.priority)
    return db.list_queue()


@app.delete("/api/queue/{queue_id}")
async def api_delete_queue_item(queue_id: int):
    db.remove_queue_item(queue_id)
    return db.list_queue()

