import asyncio
import contextlib
import traceback
from datetime import datetime, timezone
from typing import Callable

import db
import github_service as gh
import git_ops
import ai_runner


class IssueWorker:
    def __init__(
        self,
        poll_seconds: int = 6,
        git_lock: Callable[[int], asyncio.Lock] | None = None,
    ):
        self.poll_seconds = poll_seconds
        # Per-repo lock shared with main.py's git fetch, so the two never run git
        # in the same clone at the same time.
        self._git_lock = git_lock
        self._task: asyncio.Task | None = None
        self._running = False

    def _repo_git_lock(self, repo_id: int):
        return self._git_lock(repo_id) if self._git_lock else contextlib.nullcontext()

    def start(self) -> None:
        if self._task is None or self._task.done():
            recovered = db.recover_interrupted_jobs()
            if recovered:
                print(f"[worker] re-queued {recovered} job(s) interrupted by a restart")
            self._running = True
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while self._running:
            try:
                await self._tick()
            except Exception:
                traceback.print_exc()
            await asyncio.sleep(self.poll_seconds)

    def _resolve_provider(self, job: dict, repo: dict) -> str:
        task_provider = (job.get("ai_provider") or "").strip().lower()
        if task_provider in ("claude", "gemini"):
            return task_provider
        repo_provider = (repo.get("ai_provider") or "").strip().lower()
        if repo_provider in ("claude", "gemini"):
            return repo_provider
        global_default = (db.get_setting("default_ai_provider", "claude") or "claude").strip().lower()
        return global_default if global_default in ("claude", "gemini") else "claude"

    def _next_runnable(self, waiting: list[dict]) -> tuple[dict, dict, dict] | None:
        """First waiting job whose repo is ready. A repo that is still cloning or
        broken must not hold up jobs for other repos."""
        for job in waiting:
            issue = db.get_issue(job["issue_row_id"])
            repo = db.get_repo(job["repo_id"], include_secret=True)
            if not issue or not repo:
                continue
            if repo.get("clone_status") != "READY" or not repo.get("enabled"):
                continue
            return job, issue, repo
        return None

    async def _tick(self) -> None:
        queue_state = db.list_queue()
        if queue_state.get("paused") or queue_state.get("active"):
            return

        picked = self._next_runnable(queue_state.get("waiting") or [])
        if not picked:
            return
        job, issue, repo = picked

        # Last check before starting: if someone opened a PR for this issue since
        # it was queued, don't start the AI on it.
        if db.active_linked_prs(issue.get("linked_prs")):
            db.skip_queue_job(job["id"], issue["id"], "PR_LINKED")
            return

        async with self._repo_git_lock(repo["id"]):
            await self._run_job(job, issue, repo)

    async def _run_job(self, job: dict, issue: dict, repo: dict) -> None:
        provider = self._resolve_provider(job, repo)
        model_name = db.get_setting(f"{provider}_model_name", "")
        ai_rules = db.get_setting("ai_rules", ai_runner.DEFAULT_AI_RULES)
        run_id = db.create_ai_run(issue["id"], repo["id"], provider)
        db.mark_queue_active(job["id"], issue["id"])

        async def _log(line: str) -> None:
            db.append_ai_run_log(run_id, line)

        async def _activity(text: str) -> None:
            db.set_ai_run_activity(run_id, text)

        try:
            await _log(f"[{datetime.now(timezone.utc).isoformat()}] Starting issue #{issue['issue_number']} with {provider}")

            token = db.get_repo_token(repo)
            await _activity("Preparing a clean branch")
            # git_ops uses blocking subprocess calls: run them in a thread so the API
            # and live sync keep responding while git works.
            branch = await asyncio.to_thread(
                git_ops.ensure_clean_issue_branch,
                repo["local_path"],
                repo["default_branch"],
                issue["issue_number"],
                token,
            )
            await _log(f"Checked out clean branch: {branch}")

            comments = []
            if token:
                try:
                    comments = await gh.fetch_issue_comments(
                        repo["github_owner"], repo["github_repo"], issue["issue_number"], token
                    )
                except Exception:
                    comments = []

            prompt = ai_runner.build_prompt(issue, comments, ai_rules)
            result = await ai_runner.run_ai_task(
                provider=provider,
                repo_path=repo["local_path"],
                prompt=prompt,
                on_log=_log,
                on_activity=_activity,
                model_name=model_name,
            )

            if result["exit_code"] not in (0, None):
                await _log(f"AI CLI exited with code {result['exit_code']}")

            await _activity("Saving the changes")
            git_result = await asyncio.to_thread(
                git_ops.commit_and_optionally_push,
                repo_path=repo["local_path"],
                default_branch=repo["default_branch"],
                issue_number=issue["issue_number"],
                issue_title=issue["title"],
                author_name=repo["git_author_name"],
                author_email=repo["git_author_email"],
                allow_commit=bool(repo.get("allow_branch_commit")),
                allow_push=bool(repo.get("allow_branch_push")),
                token=token,
                github_owner=repo["github_owner"],
                github_repo=repo["github_repo"],
            )
            if git_result.get("committed"):
                await _log(f"Committed on {git_result['branch']}" + (" and pushed" if git_result.get("pushed") else " (not pushed)"))

            final_status = "NEEDS_INPUT" if (result["needs_input"] or not git_result["has_changes"]) else "READY_FOR_REVIEW"
            db.finish_ai_run(
                run_id=run_id,
                status=final_status,
                branch_name=branch,
                diff_text=git_result["diff"],
                summary_text=result["output"][-4000:],
            )
            db.finish_queue_job(job["id"], issue["id"], final_status)
        except Exception as exc:
            await _log(f"ERROR: {exc}")
            db.finish_ai_run(run_id=run_id, status="FAILED", branch_name="", diff_text="", summary_text=str(exc))
            db.finish_queue_job(job["id"], issue["id"], "NEEDS_INPUT")