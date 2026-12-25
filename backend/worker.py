import asyncio
import contextlib
import json
import traceback
from datetime import datetime, timezone
from typing import Callable

import db
import github_service as gh
import git_ops
import ai_runner
import attachments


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
        # The job being worked on, so "Stop" in the dashboard can end it.
        self._job_task: asyncio.Task | None = None
        self._job_issue_id: int | None = None
        self._stop_requested = False
        self._continue_from: dict | None = None

    def stop_issue(self, issue_row_id: int) -> bool:
        """Stop the AI if it is working on this issue right now."""
        if self._job_task and not self._job_task.done() and self._job_issue_id == issue_row_id:
            self._stop_requested = True
            self._job_task.cancel()
            return True
        return False

    def _repo_git_lock(self, repo_id: int):
        return self._git_lock(repo_id) if self._git_lock else contextlib.nullcontext()

    def start(self) -> None:
        if self._task is None or self._task.done():
            killed = ai_runner.kill_orphaned_cli()
            if killed:
                print(f"[worker] stopped an AI CLI left running by the previous server (pid {killed})")
            recovered = db.recover_interrupted_jobs()
            if recovered:
                print(f"[worker] fixed {recovered} job(s)/run(s) interrupted by a restart")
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
        # The worker is idle here (a tick waits for its job), so anything still marked
        # ACTIVE/RUNNING is left over and would block the queue: fix it first.
        if db.recover_interrupted_jobs(restarted=False):
            print("[worker] repaired a lost job")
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
            self._stop_requested = False
            self._job_issue_id = issue["id"]
            self._job_task = asyncio.create_task(self._run_job(job, issue, repo))
            try:
                await asyncio.shield(self._job_task)
            except asyncio.CancelledError:
                if not self._job_task.done():
                    # The server is shutting down: stop the job too (it is re-queued on restart).
                    self._job_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await self._job_task
                    raise
                if not self._stop_requested:
                    raise
            finally:
                self._job_task = None
                self._job_issue_id = None

    async def _gather_context(self, job: dict, issue: dict, repo: dict, token: str, log) -> tuple[list, dict, list[str]]:
        """Comments, images, earlier attempts and related history for the prompt."""
        comments: list[dict] = []
        issue_images: list[str] = []
        if token and issue["issue_number"] > 0:  # tasks you typed in have nothing on GitHub
            try:
                comments = await gh.fetch_issue_comments(
                    repo["github_owner"], repo["github_repo"], issue["issue_number"], token
                )
            except Exception:
                comments = []
            try:
                body_html = await gh.fetch_issue_body_html(
                    repo["github_owner"], repo["github_repo"], issue["issue_number"], token
                )
                issue_images = await attachments.download_issue_images(issue["id"], body_html)
            except Exception:
                issue_images = []
        note_images = [p for p in json.loads(job.get("attachments_json") or "[]") if p]
        # Earlier attempts, oldest first in the prompt (the run just created is RUNNING).
        previous = [r for r in db.get_ai_runs(issue["id"], limit=5) if r["status"] != "RUNNING"][:3]
        history = db.search_history(repo["id"], issue["issue_number"], issue.get("title") or "")
        context = {
            "instructions": (job.get("user_prompt") or "").strip(),
            "note_images": note_images,
            "issue_images": issue_images,
            "previous_runs": previous,
            "history": history,
            "linked_prs": issue.get("linked_prs") or [],
            "continue_from": self._continue_from,
        }
        bits = []
        if issue_images:
            bits.append(f"{len(issue_images)} image(s) from the issue")
        if note_images:
            bits.append(f"{len(note_images)} image(s) you attached")
        if context["instructions"]:
            bits.append("your instructions")
        if self._continue_from:
            bits.append("follow-up on the previous changes")
        if previous:
            bits.append(f"{len(previous)} earlier attempt(s)")
        if history:
            mentions = sum(1 for h in history if h.get("mentions_issue"))
            bits.append(f"{len(history)} related commit(s)" + (f", {mentions} mentioning #{issue['issue_number']}" if mentions else ""))
        if comments:
            bits.append(f"{len(comments)} comment(s)")
        await log("Context for the AI: " + (", ".join(bits) if bits else "issue text only"))
        folders = sorted({str(attachments.issue_dir(issue["id"]))} if (issue_images or note_images) else set())
        return comments, context, folders

    async def _run_job(self, job: dict, issue: dict, repo: dict) -> None:
        # A follow-up continues from the last result instead of starting over.
        self._continue_from = None
        if job.get("job_type") == "FOLLOW_UP":
            last = next((r for r in db.get_ai_runs(issue["id"], limit=3)
                         if r["status"] in ("READY_FOR_REVIEW", "NEEDS_INPUT")), None)
            self._continue_from = last
        provider = self._resolve_provider(job, repo)
        model_name = (job.get("ai_model") or "").strip() or db.get_setting(f"{provider}_model_name", "")
        effort = (job.get("ai_effort") or "").strip() or db.get_setting(f"{provider}_effort", "")
        ai_rules = db.get_setting("ai_rules", ai_runner.DEFAULT_AI_RULES)
        run_id = db.create_ai_run(issue["id"], repo["id"], provider)
        db.set_ai_run_options(
            run_id, model=model_name, effort=effort,
            instructions=(job.get("user_prompt") or "").strip(),
            attachments_json=job.get("attachments_json") or "[]",
        )
        db.mark_queue_active(job["id"], issue["id"])

        async def _log(line: str) -> None:
            db.append_ai_run_log(run_id, line)

        async def _activity(text: str) -> None:
            db.set_ai_run_activity(run_id, text)

        branch = ""
        try:
            options = " · ".join(x for x in (model_name and f"model {model_name}", effort and f"effort {effort}") if x)
            await _log(f"[{datetime.now(timezone.utc).isoformat()}] Starting issue #{issue['issue_number']} with {provider}" + (f" ({options})" if options else ""))

            token = db.get_repo_token(repo)
            await _activity("Preparing a clean branch")
            # git_ops uses blocking subprocess calls: run them in a thread so the API
            # and live sync keep responding while git works.
            cont = self._continue_from
            if cont:
                db.set_ai_run_status(cont["id"], "CONTINUED")
                branch = await asyncio.to_thread(
                    git_ops.prepare_followup_branch,
                    repo["local_path"], repo["default_branch"], issue["issue_number"], token,
                    bool(cont.get("committed")), cont.get("diff_text") or "",
                )
                await _log(f"Continuing on {branch} with the previous changes")
            else:
                branch = await asyncio.to_thread(
                    git_ops.ensure_clean_issue_branch,
                    repo["local_path"],
                    repo["default_branch"],
                    issue["issue_number"],
                    token,
                )
                base = await asyncio.to_thread(git_ops.short_sha, repo["local_path"], f"origin/{repo['default_branch']}")
                await _log(f"Fresh branch {branch} from the latest {repo['default_branch']} ({base}); nothing from earlier attempts")

            await _activity("Collecting the issue, images and history")
            comments, context, folders = await self._gather_context(job, issue, repo, token, _log)
            prompt = ai_runner.build_prompt(issue, comments, ai_rules, context)
            result = await ai_runner.run_ai_task(
                provider=provider,
                repo_path=repo["local_path"],
                prompt=prompt,
                on_log=_log,
                on_activity=_activity,
                model_name=model_name,
                effort=effort,
                add_dirs=folders,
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
                await _log(f"Committed on {git_result['branch']}" + (" and pushed to GitHub" if git_result.get("pushed") else " (only on the server, not pushed)"))
            elif git_result.get("has_changes"):
                await _log("Not committed (Allow local add & commit is off): the changes are kept only as the diff below")
            db.set_ai_run_options(run_id, committed=int(bool(git_result.get("committed"))), pushed=int(bool(git_result.get("pushed"))))

            diff = git_result["diff"]
            committed = bool(git_result.get("committed"))
            has_changes = git_result["has_changes"]
            if cont and not has_changes and cont.get("committed"):
                # Nothing new this time: the earlier commit is still the result.
                diff = await asyncio.to_thread(git_ops.branch_diff, repo["local_path"], repo["default_branch"])
                committed, has_changes = True, bool(diff)
                db.set_ai_run_options(run_id, committed=1, pushed=int(bool(cont.get("pushed"))))
            final_status = "NEEDS_INPUT" if (result["needs_input"] or not has_changes) else "READY_FOR_REVIEW"
            db.finish_ai_run(
                run_id=run_id,
                status=final_status,
                branch_name=branch if committed else "",
                diff_text=diff,
                summary_text=result["output"][-6000:],
            )
            db.finish_queue_job(job["id"], issue["id"], final_status)
            await self._back_to_default(repo, _log)
        except asyncio.CancelledError:
            if not self._stop_requested:
                raise  # server shutdown: recover_interrupted_jobs re-queues it on restart
            await _log("■ Stopped by you. Changes from this run were thrown away.")
            cont = self._continue_from
            if branch:
                with contextlib.suppress(Exception):
                    if cont:  # keep the earlier result's branch, drop only this run's edits
                        await asyncio.to_thread(git_ops.reset_worktree, repo["local_path"])
                    else:
                        await asyncio.to_thread(git_ops.discard_branch, repo["local_path"], repo["default_branch"], branch)
            db.finish_ai_run(run_id=run_id, status="CANCELLED", branch_name="", diff_text="", summary_text="Stopped by you before it finished.")
            self._restore_previous(job, issue, "CANCELLED")
            await self._back_to_default(repo, _log)
        except Exception as exc:
            await _log(f"ERROR: {exc}")
            db.finish_ai_run(run_id=run_id, status="FAILED", branch_name="", diff_text="", summary_text=str(exc))
            if self._continue_from:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(git_ops.reset_worktree, repo["local_path"])
            self._restore_previous(job, issue, "NEEDS_INPUT")
            await self._back_to_default(repo, _log)

    async def _back_to_default(self, repo: dict, log) -> None:
        """After every run the clone goes back to the default branch (at what is on
        GitHub), so the next job and the git sync always start from current code."""
        try:
            await asyncio.to_thread(git_ops.return_to_default, repo["local_path"], repo["default_branch"])
        except Exception as exc:
            await log(f"Warning: could not switch back to {repo['default_branch']}: {exc}")

    def _restore_previous(self, job: dict, issue: dict, fallback_status: str) -> None:
        """A follow-up that failed or was stopped leaves the earlier result as it was."""
        cont = self._continue_from
        if cont:
            db.set_ai_run_status(cont["id"], cont["status"])
            db.finish_queue_job(job["id"], issue["id"], cont["status"])
        else:
            db.finish_queue_job(job["id"], issue["id"], fallback_status)
