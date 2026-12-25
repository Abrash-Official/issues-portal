import asyncio
import contextlib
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
import attachments
import cleanup
import git_ops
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


async def sync_single_repo(repo_id: int, force_history: bool = False) -> dict:
    """Full sync: git fetch, commit indexing, issues and linked PRs, plus (every
    HISTORY_SYNC_SECONDS, or when forced) merged PRs and closed issues."""
    async with _lock(repo_id):
        repo, token = _repo_and_token(repo_id)
        local_path = Path(repo["local_path"])
        try:
            indexed = 0
            repo_update: dict = {"clone_status": "READY", "clone_error": None}
            git_lock = _git_lock(repo_id)
            # If the AI worker is using the clone, skip git this time (issues still
            # sync) rather than making the caller wait for the whole AI run.
            last_sha = repo.get("last_commit_sha")
            if db.get_setting(f"history_index_v2_{repo_id}", "") != "1":
                # Commits indexed by the old parser had bodies mixed into the file
                # list and only the newest 200: index them again once.
                db.reset_commit_index(repo_id)
                last_sha = None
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
                        local_path, repo["default_branch"], last_sha
                    )
                indexed = db.index_commits_fts(repo_id, new_commits)
                repo_update["last_commit_sha"] = latest_sha
                db.set_setting(f"history_index_v2_{repo_id}", "1")
            stats = await _sync_issues_unlocked(repo, token)
            stats.update(await _index_github_history(repo, token, force=force_history))
            db.update_repo(repo_id, repo_update)
            _last_full_sync[repo_id] = time.monotonic()
            stats["commits_indexed"] = indexed
            return stats
        except Exception as exc:
            db.update_repo(repo_id, {"clone_status": "ERROR", "clone_error": str(exc)[:400]})
            raise


# Merged PRs and closed issues change slowly: index them at most this often per
# repo during full syncs (and on every manual "Sync GitHub").
HISTORY_SYNC_SECONDS = 900
_last_history_sync: dict[int, float] = {}


async def _index_github_history(repo: dict, token: str, force: bool = False) -> dict:
    """Index recently merged PRs and recently closed issues for already-fixed detection."""
    repo_id = repo["id"]
    if not token or (not force and time.monotonic() - _last_history_sync.get(repo_id, -1e9) < HISTORY_SYNC_SECONDS):
        return {}
    prs = await gh.fetch_merged_prs(repo["github_owner"], repo["github_repo"], token)
    closed = await gh.fetch_closed_issues(repo["github_owner"], repo["github_repo"], token)
    out = {
        "prs_indexed": db.index_merged_prs(repo_id, prs or []),
        "closed_issues_indexed": db.index_closed_issues(repo_id, closed or []),
    }
    if prs is not None and closed is not None:
        _last_history_sync[repo_id] = time.monotonic()
    return out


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
    global _worker
    worker = IssueWorker(git_lock=_git_lock)
    _worker = worker
    worker.start()
    try:
        yield
    finally:
        await worker.stop()
        task.cancel()
        # Don't leave a half-finished `claude auth login` / `agy login` running.
        await claude_auth.cancel_login()
        await gemini_auth.cancel_login()


_worker: IssueWorker | None = None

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
    allowed_paths: str = ""  # "web/, docs/" limits AI edits to these folders; "" = whole repo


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
    allowed_paths: str | None = None  # "web/, docs/" limits AI edits to these folders; "" = whole repo


class QueueIssueBody(BaseModel):
    ai_provider: str | None = None  # per-task override; None/"" = repo or global default
    ai_model: str | None = None     # per-task model; "" = the provider's default from AI Models
    ai_effort: str | None = None    # low | medium | high | xhigh | max; "" = default
    instructions: str | None = None  # extra prompt from you for this attempt
    images: list[dict] | None = None  # [{"name", "data": "data:image/png;base64,..."}]
    # Only for "reject":
    retry: bool = False             # queue a new attempt with the instructions/images above
    delete_remote: bool = True      # also delete the bot's branch on GitHub if it was pushed
    # Only for "override" on a NEEDS_HUMAN issue (the server sets it there anyway):
    bypass_guardrail: bool = False  # skip the pre-AI guardrail; long text is shortened instead
    # Retry / override: forget the earlier Claude conversation and start a new one.
    fresh_session: bool = False


class AiConfigBody(BaseModel):
    default_ai_provider: str = "claude"
    claude_model_name: str | None = None
    gemini_model_name: str | None = None
    claude_effort: str | None = None
    gemini_effort: str | None = None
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
        "claude_effort": db.get_setting("claude_effort", ""),
        "gemini_effort": db.get_setting("gemini_effort", ""),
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
    for key in ("claude_effort", "gemini_effort"):
        value = getattr(body, key)
        if value is not None:
            if value and value not in ai_runner.EFFORT_LEVELS:
                raise HTTPException(status_code=400, detail=f"Unknown effort level: {value}")
            db.set_setting(key, value)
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
    allowed_paths = _clean_allowed_paths(body.allowed_paths)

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
    if allowed_paths:
        created = db.update_repo(created["id"], {"allowed_paths": allowed_paths})

    asyncio.create_task(_safe_sync(created["id"]))
    return {"repo": created}


async def _safe_sync(repo_id: int) -> None:
    try:
        await sync_single_repo(repo_id)
    except Exception:
        pass


def _clean_allowed_paths(value: str) -> str:
    prefixes = ai_runner.parse_allowed_paths(value)
    if any(".." in p.split("/") for p in prefixes):
        raise HTTPException(status_code=400, detail="Allowed paths must stay inside the repository (no '..').")
    return ", ".join(prefixes)[:2000]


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
    if "allowed_paths" in payload:
        payload["allowed_paths"] = _clean_allowed_paths(payload["allowed_paths"])
    updated = db.update_repo(repo_id, payload)
    if not updated:
        raise HTTPException(status_code=404, detail="Repo not found")
    return {"repo": updated}


@app.post("/api/repos/{repo_id}/sync")
async def api_sync_repo(repo_id: int):
    try:
        stats = await sync_single_repo(repo_id, force_history=True)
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
    if comments and issue["issue_number"] > 0:  # tasks you typed in aren't on GitHub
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
    repo_row = db.get_repo(issue["repo_id"]) or {}
    runs = db.get_ai_runs(issue_row_id, limit=6)
    return {
        "issue": issue,
        "comments": gh_comments,
        "ai_run": runs[0] if runs else None,
        "result_run": db.get_result_run(issue_row_id),
        "earlier_runs": [
            {k: r.get(k) for k in ("id", "provider", "model", "effort", "status", "started_at", "finished_at", "instructions")}
            for r in runs[1:]
        ],
        "repo": {
            "default_branch": repo_row.get("default_branch"),
            "allow_branch_commit": bool(repo_row.get("allow_branch_commit")),
            "allow_branch_push": bool(repo_row.get("allow_branch_push")),
        },
    }


def _queue_options(issue_row_id: int, body: QueueIssueBody | None) -> dict:
    """Validated per-task options for enqueue_issue (images are saved to disk)."""
    if body is None:
        return {"ai_provider": None}
    try:
        provider = db.normalize_ai_provider(body.ai_provider) if body.ai_provider is not None else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    effort = (body.ai_effort or "").strip()
    if effort and effort not in ai_runner.EFFORT_LEVELS:
        raise HTTPException(status_code=400, detail=f"Unknown effort level: {effort}")
    try:
        saved = attachments.save_uploads(issue_row_id, body.images or [])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "ai_provider": provider,
        "ai_model": (body.ai_model or "").strip()[:120],
        "ai_effort": effort,
        "user_prompt": (body.instructions or "").strip()[:8000] or None,
        "attachments": saved,
        "bypass_guardrail": bool(body.bypass_guardrail),
        "fresh_session": bool(body.fresh_session),
    }


def _blocked_by_pr(issue_row_id: int) -> None:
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


async def _reject(issue_row_id: int, body: QueueIssueBody) -> dict:
    """Throw away the AI's latest work: delete its branch (here and, if pushed, on
    GitHub), mark the run REJECTED, and optionally queue a new attempt."""
    issue = db.get_issue(issue_row_id)
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")
    run = db.get_result_run(issue_row_id)
    latest = db.get_latest_ai_run(issue_row_id)
    if not run and latest and latest["status"] in ("FAILED", "CANCELLED", "INTERRUPTED"):
        run = latest  # "Dismiss" / "Try again" after a failed run
    if not run:
        raise HTTPException(status_code=409, detail="There is no finished AI result to reject.")
    repo = db.get_repo(issue["repo_id"], include_secret=True)
    branch = run.get("branch_name") or git_ops.issue_branch_name(issue["issue_number"])
    notes = []
    async with _git_lock(repo["id"]):
        if run.get("pushed") and body.delete_remote:
            try:
                await asyncio.to_thread(
                    git_ops.delete_remote_branch, repo["local_path"], branch,
                    db.get_repo_token(repo), repo["github_owner"], repo["github_repo"],
                )
                notes.append(f"deleted {branch} on GitHub")
            except Exception as exc:
                notes.append(str(exc))
        try:
            removed = await asyncio.to_thread(git_ops.discard_branch, repo["local_path"], repo["default_branch"], branch)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Could not remove the AI's changes: {exc}")
        notes.append(f"deleted {branch} on the server (commit {removed} and its files are gone)" if removed
                     else f"no {branch} branch left on the server")
    db.reject_ai_run(run["id"], issue_row_id)
    if body.retry:
        _blocked_by_pr(issue_row_id)
        opts = _queue_options(issue_row_id, body)
        db.set_issue_workflow(issue_row_id, "queue", job_type="RETRY_WITH_FEEDBACK", priority=1, **opts)
    return {"notes": notes}


def _follow_up(issue_row_id: int, body: QueueIssueBody | None) -> None:
    """Ask the AI for more changes on top of its current result (keeps that result)."""
    if not db.get_result_run(issue_row_id):
        raise HTTPException(status_code=409, detail="There is no AI result to continue from. Queue it instead.")
    _blocked_by_pr(issue_row_id)
    opts = _queue_options(issue_row_id, body)
    if not opts.get("user_prompt") and not opts.get("attachments"):
        raise HTTPException(status_code=400, detail="Write what the AI should change (or attach an image).")
    db.set_issue_workflow(issue_row_id, "queue", job_type="FOLLOW_UP", priority=1, **opts)


def _override(issue_row_id: int, body: QueueIssueBody | None) -> None:
    """Run the AI again on an ALREADY_FIXED / OUT_OF_SCOPE / NEEDS_HUMAN verdict.
    Overriding NEEDS_HUMAN skips the guardrail (long text is shortened instead)."""
    issue = db.get_issue(issue_row_id)
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found")
    if issue["workflow_status"] not in db.TRIAGE_STATUSES:
        raise HTTPException(status_code=409, detail="Only Already fixed / Out of scope / Needs human issues can be overridden.")
    _blocked_by_pr(issue_row_id)
    opts = _queue_options(issue_row_id, body or QueueIssueBody())
    if issue["workflow_status"] == "NEEDS_HUMAN":
        opts["bypass_guardrail"] = True
    db.set_issue_workflow(issue_row_id, "queue", job_type="RETRY_WITH_FEEDBACK", priority=1, **opts)


async def _delete_task(issue_row_id: int) -> None:
    issue = db.get_issue(issue_row_id)
    if not issue or issue["issue_number"] >= 0:
        raise HTTPException(status_code=400, detail="Only tasks you created here can be deleted (GitHub issues are closed on GitHub).")
    if issue["workflow_status"] == "RUNNING":
        raise HTTPException(status_code=409, detail="Stop the AI first.")
    repo = db.get_repo(issue["repo_id"], include_secret=True)
    # Only the server's copy of ai/task-N is deleted. The branch on GitHub is left alone
    # on purpose, so a PR opened from it is never closed by tidying up the portal.
    async with _git_lock(repo["id"]):
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                git_ops.discard_branch, repo["local_path"], repo["default_branch"],
                git_ops.issue_branch_name(issue["issue_number"]),
            )
        with contextlib.suppress(Exception):
            # The deleted branch's commits are now unreachable: free them right away.
            await asyncio.to_thread(git_ops.prune_unreachable, repo["local_path"])
    # Disk cleanup is best effort: it never stops the delete.
    with contextlib.suppress(Exception):
        await asyncio.to_thread(cleanup.delete_claude_session_files, issue.get("claude_session") or "")
    db.delete_task(issue_row_id)
    with contextlib.suppress(Exception):
        await asyncio.to_thread(cleanup.delete_attachment_dir, attachments.ATTACH_DIR, issue_row_id)
    with contextlib.suppress(Exception):
        await asyncio.to_thread(db.compact_db)


async def _push(issue_row_id: int) -> dict:
    issue = db.get_issue(issue_row_id)
    run = db.get_result_run(issue_row_id) if issue else None
    if not run or not run.get("committed") or not run.get("branch_name"):
        raise HTTPException(status_code=409, detail="This AI result was not committed, so there is no branch to push. Download the patch instead.")
    repo = db.get_repo(issue["repo_id"], include_secret=True)
    token = db.get_repo_token(repo)
    if not token:
        raise HTTPException(status_code=400, detail="No GitHub token for this repo.")
    async with _git_lock(repo["id"]):
        try:
            await asyncio.to_thread(
                git_ops.push_branch, repo["local_path"], run["branch_name"], token,
                repo["github_owner"], repo["github_repo"],
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    db.set_ai_run_options(run["id"], pushed=1)
    return {"branch": run["branch_name"]}


class NewTaskBody(QueueIssueBody):
    title: str | None = None
    prompt: str = ""


@app.post("/api/repos/{repo_id}/tasks")
async def api_create_task(repo_id: int, body: NewTaskBody):
    """A job for the AI that isn't a GitHub issue ("add a dark mode", "write tests for X")."""
    repo = db.get_repo(repo_id)
    if not repo:
        raise HTTPException(status_code=404, detail="Repo not found")
    prompt = (body.prompt or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Describe the task for the AI.")
    title = (body.title or "").strip() or prompt.splitlines()[0][:90]
    issue_id = db.create_task(repo_id, title[:200], prompt[:20000])
    try:
        opts = _queue_options(issue_id, body)
    except HTTPException:
        db.delete_task(issue_id)
        raise
    opts.pop("user_prompt", None)  # the prompt is the task itself
    ai_provider = opts.pop("ai_provider", None)
    db.set_issue_workflow(issue_id, "queue", ai_provider=ai_provider, **opts)
    return {"issue": db.get_issue(issue_id), "queue": db.list_queue()}


@app.post("/api/issues/{issue_row_id}/{action}")
async def api_issue_action(issue_row_id: int, action: str, body: QueueIssueBody | None = None):
    """queue | pause | cancel (remove from queue) | resume | stop (end a running AI)
    | reject (throw away the AI's result, optionally retry) | push (push its branch)."""
    if action not in ("queue", "pause", "cancel", "resume", "stop", "reject", "push", "followup", "delete",
                      "override", "dismiss"):
        raise HTTPException(status_code=400, detail="Unsupported action")
    extra = {}
    if action == "stop":
        if _worker and _worker.stop_issue(issue_row_id):
            await asyncio.sleep(0.5)  # let the worker record the stop
        elif db.force_stop_issue(issue_row_id):
            # Left over from a restart: nothing is running it, so just clear it.
            extra = {"notes": ["the run was no longer active on the server; it has been cleared"]}
        else:
            raise HTTPException(status_code=409, detail="The AI is not working on this issue right now.")
        updated = db.get_issue(issue_row_id)
    elif action == "reject":
        extra = await _reject(issue_row_id, body or QueueIssueBody())
        updated = db.get_issue(issue_row_id)
    elif action == "push":
        extra = await _push(issue_row_id)
        updated = db.get_issue(issue_row_id)
    elif action == "followup":
        _follow_up(issue_row_id, body)
        updated = db.get_issue(issue_row_id)
    elif action == "override":
        _override(issue_row_id, body)
        updated = db.get_issue(issue_row_id)
    elif action == "dismiss":
        current = db.get_issue(issue_row_id)
        if current and current["workflow_status"] not in db.TRIAGE_STATUSES:
            raise HTTPException(status_code=409, detail="Nothing to dismiss.")
        updated = db.dismiss_triaged_issue(issue_row_id)
    elif action == "delete":
        await _delete_task(issue_row_id)
        return {"issue": None, "deleted": True, "queue": db.list_queue()}
    else:
        if action in ("queue", "resume"):
            _blocked_by_pr(issue_row_id)
        opts = _queue_options(issue_row_id, body) if action == "queue" else {}
        ai_provider = opts.pop("ai_provider", None)
        updated = db.set_issue_workflow(issue_row_id, action, ai_provider=ai_provider, **opts)
    if not updated:
        raise HTTPException(status_code=404, detail="Issue not found")
    return {"issue": updated, "queue": db.list_queue(), **extra}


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

