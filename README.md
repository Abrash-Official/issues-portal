<p align="center">
  <img src="frontend/favicon.svg" width="72" alt="Issue Portal logo" />
</p>

<h1 align="center">Issue Automation Portal</h1>

<p align="center">
  A self-hosted dashboard that watches your GitHub repositories, picks up issues assigned to you,
  and lines them up in a queue for an AI coding agent to fix, with strict, per-repo Git guardrails.
</p>

---

## Table of contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Project structure](#project-structure)
- [How issues flow through the system](#how-issues-flow-through-the-system)
- [Getting started (local)](#getting-started-local)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [API reference](#api-reference)
- [Database schema](#database-schema)
- [Security notes](#security-notes)
- [Roadmap](#roadmap)

---

## What it does

- **Connect GitHub** with a Personal Access Token (fine-grained PAT recommended). The token is verified against the GitHub API, and your login, name and avatar are stored.
- **Add repositories** by picking one from your GitHub account or pasting a link (`https://github.com/owner/repo`, `owner/repo`, or `git@github.com:owner/repo.git`). The backend clones the repo locally and syncs its open issues.
- **Search** connected repositories, and search your GitHub repositories by name or owner when adding one.
- **Browse issues** in a GitHub-style list: filter by *All open*, *Assigned to me*, *Queued / active* or *Paused / cancelled*, search by `#number`, title or assignee, and filter by label.
- **Inspect an issue** in a side drawer showing its description, labels and live GitHub comments.
- **Auto-queue assigned issues.** When an issue is assigned to your username, it waits through a configurable *debounce* (default 150 s, so accidental assignments can be undone), then enters the queue automatically. Issues carrying a *skip label* (`no-claude`, `already fixed`, `needs-human` by default) are ignored.
- **Manage the live AI queue:** pause or resume the whole queue, reorder jobs, bump a job to priority 1, or remove it.
- **Per-repo Git restrictions** decide what the AI agent may do:
  - Commits to `master` / `main` are always blocked.
  - Allow local `add` and `commit` on issue branches.
  - Allow `git push` of issue branches.
  - Allow automatic pull request creation.
  - Use a per-repo token override, for example a read-only token for office repositories.
- **Commit history indexing.** New commits on the default branch are indexed into an SQLite FTS5 table, which gives the agent searchable project history (for spotting duplicates or issues that are already fixed).
- **AI worker:** queued issues are fixed one at a time by the Claude CLI (`claude`) or Gemini through the Antigravity CLI (`agy`), on a `fix/issue-<n>` branch. Logs, a summary and the git diff appear live in the issue panel. See [AI worker](#ai-worker).
- **Live updates:** changes made on GitHub (new issues, edits, comments, labels, assignees, closes, linked PRs) show up on the dashboard within a few seconds, without pressing Sync. A **Live** indicator in the header shows the connection state. See [Live sync](#live-sync).
- **Responsive UI** with light and dark themes. It works on phones, tablets and desktops.

## Architecture

```
┌──────────────────────────┐      /api/*       ┌─────────────────────────────┐
│  Browser                 │ ────────────────▶ │  Netlify                    │
│  frontend/index.html     │                   │  static site + Function     │
│  (Tailwind + Lucide)     │ ◀──────────────── │  netlify/functions/proxy    │
└──────────────────────────┘                   └──────────────┬──────────────┘
                                                              │ adds x-api-key
                                                              ▼
                                               ┌─────────────────────────────┐
                                               │  VPS: FastAPI (uvicorn)     │
                                               │  backend/main.py   :8085    │
                                               │  ├─ db.py  (SQLite + FTS5)  │
                                               │  └─ github_service.py       │
                                               │       (GitHub REST + git)   │
                                               └──────────────┬──────────────┘
                                                              │
                                                              ▼
                                                    GitHub API / git clone
```

- **Frontend:** a single static `index.html` with no build step. It uses the Tailwind CSS Play CDN, [Lucide](https://lucide.dev) icons and the Inter font.
- **Proxy:** a Netlify Function forwards `/api/*` calls to the VPS and injects the shared `API_SECRET`, so the secret never reaches the browser.
- **Backend:** FastAPI with an async background poller, SQLite in WAL mode, and `httpx` for GitHub API calls. Repositories are cloned under `backend/repos/<slug>`.

## Project structure

```
issues-portal/
├── .github/workflows/
│   └── deploy-backend.yml     # SSH into the VPS and run update.sh when backend/ changes
├── backend/
│   ├── main.py                # FastAPI app, routes, API-key middleware, background poller
│   ├── db.py                  # SQLite schema, queue logic, issue sync and debounce rules
│   ├── github_service.py      # GitHub REST calls, clone/fetch, commit extraction
│   ├── worker.py              # IssueWorker: takes queued jobs and runs them one at a time
│   ├── ai_runner.py           # Builds the prompt and runs the claude / agy CLI
│   ├── claude_auth.py         # Install the Claude CLI and the "Connect Claude" sign-in
│   ├── gemini_auth.py         # "Connect Google account" sign-in for the agy CLI
│   ├── git_ops.py             # Issue branches, diff, commit and push (main/master always blocked)
│   └── .env.example
├── frontend/
│   ├── index.html             # Entire UI (Tailwind CDN + Lucide icons)
│   ├── favicon.svg            # App icon (Lucide "bot", ISC license)
│   ├── netlify.toml           # Publish settings, /api/* redirect, build-skip rule
│   ├── netlify/functions/
│   │   └── proxy.mjs          # Forwards /api/* to the VPS with x-api-key
│   └── .env.example
├── update.sh                  # VPS: git pull, restart uvicorn in tmux if backend changed
└── README.md
```

## How issues flow through the system

Every synced issue has a `workflow_status`:

| Status             | Meaning                                                                        |
| ------------------ | ------------------------------------------------------------------------------ |
| `OPEN`             | Synced from GitHub; nothing happening yet.                                     |
| `PENDING_DEBOUNCE` | Assigned to you; waiting out the debounce window before it is queued.          |
| `QUEUED`           | Waiting in the job queue.                                                      |
| `RUNNING`          | Being worked on by the AI worker.                                              |
| `NEEDS_INPUT`      | The agent asked a question and needs a human.                                  |
| `READY_FOR_REVIEW` | A fix is ready on an issue branch.                                             |
| `PR_OPENED`        | A pull request was created.                                                    |
| `PR_LINKED`        | Someone (you or anyone else) already linked a PR, so the AI will not start it. |
| `PAUSED`           | Manually paused; its queue job is held.                                        |
| `CANCELLED`        | Manually cancelled; its queue job is dropped.                                  |

Sync rules (`db.sync_repo_issues`):

1. A new or `OPEN` issue that is assigned to you, has no skip label, and has auto-trigger on moves to `PENDING_DEBOUNCE`. With a debounce of `0` it goes straight to `QUEUED`.
2. Once the debounce has elapsed and the issue is still eligible, it is enqueued with priority 2.
3. If you are unassigned during the debounce, the issue returns to `OPEN`. If you are unassigned while it is auto-queued, the queue job is cancelled.
4. Issues that disappear from GitHub's open list are marked `closed`, and their waiting jobs are cancelled.
5. **Linked pull requests.** Every sync also asks GitHub's GraphQL API which PRs are linked to each open issue: the ones shown in the issue's *Development* section, linked with `Fixes #123` or by hand.
   - If an **open or merged** PR exists and the AI has **not started** (`OPEN`, `PENDING_DEBOUNCE`, `QUEUED` or `PAUSED`), its waiting job is cancelled and the issue becomes `PR_LINKED`.
   - If the AI is **already working** on it (an `ACTIVE` job, or `RUNNING` / `NEEDS_INPUT`), it is left to finish.
   - "Queue AI" and "Resume" on an issue with a linked PR are refused with `409 Conflict`.
   - If the PR is **closed without merging**, the issue returns to `OPEN` and normal auto-queueing applies again.
   - If GitHub can't be reached, the previously stored links are kept.

The queue is ordered by `ACTIVE` first, then priority (1 before 2), then manual position, then creation time.

## Live sync

```
GitHub ──(every 2 s: 1 conditional request per repo)──▶ backend ──(every 2 s: GET /api/changes)──▶ page
```

1. **Backend → GitHub.** Every 2 seconds the backend asks GitHub for the single most recently updated issue or PR of each repo, sending the previous `ETag`. If nothing changed, GitHub answers `304 Not Modified`, which [does not count against the rate limit](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests-if-appropriate). When something did change, the issues and linked PRs are re-synced immediately. They are also re-synced every 30 seconds regardless, which catches PR links and debounce timers. `git fetch` runs every 2 minutes in the background, and only one sync runs per repo at a time.
2. **Page → backend.** While the tab is visible, the page calls `GET /api/changes` every 2 seconds. It returns a short hash of everything the dashboard shows, and the page reloads its data only when that hash changes, keeping your filters, search and scroll position. Polling pauses while the tab is hidden and backs off (up to 30 s) if the server is unreachable.

**Cost note:** every page poll goes through the Netlify proxy function. One tab kept open and visible for 8 hours makes about 14,400 requests a day. On Netlify's Free plan that uses a noticeable share of the monthly credits, so raise `LIVE_POLL_MS` (for example to `5000`) if you run low.

## AI worker

`IssueWorker` starts with the backend. Every 6 seconds it picks the next waiting job, unless the queue is paused or a job is already running:

1. **Pre-checks.** It skips jobs whose repo isn't `READY` or is disabled, so one broken repo doesn't block the rest. If the issue has gained a linked PR since it was queued, the job is dropped and the issue becomes `PR_LINKED`.
2. **Model choice.** The per-task model (picked next to **Queue AI**) wins, then the repo's **Default AI model**, then the global default from **AI Models** (Claude unless changed). Optional model names and the AI rules are also set in **AI Models**.
3. **Branch.** It fetches `origin/<default>` with the repo token and creates `fix/issue-<n>` from it. Work on `main` / `master` is always refused.
4. **AI run.** It runs the CLI in the clone (15-minute timeout). Claude runs with `--output-format stream-json --verbose`; each event becomes a readable step in the run log ("Reading src/app.ts", "Editing …", "Running: …"), and the current step is shown as **Working on now** in the issue panel and the queue panel. Gemini runs as `agy -p "<prompt>" --mode accept-edits` (retried without `--mode` if the installed `agy` doesn't know it), and its text output is streamed as-is.
5. **Commit and push.** It commits as the repo's Git author if *Allow local add & commit* is on; otherwise the changes are thrown away after the diff is saved. It pushes only if *Allow git push* is on.
6. **Result.** The panel shows the AI's final answer split into **What changed** (the short part after the `STATUS:` line) and a folded **Full explanation**, then **Files changed**: one card per file with line numbers and added/removed counts. The issue becomes `READY_FOR_REVIEW`, or `NEEDS_INPUT` when the AI asked a question or changed nothing. Runs that crash are recorded as `FAILED`.

While a run is working, the worker holds a per-repo git lock, so the 2-minute `git fetch` skips that repo instead of interfering. Issue syncing stays live. If the server restarts mid-run (for example after an auto-deploy), the job goes back to the front of the queue and its run is marked `INTERRUPTED`.

### Reviewing the AI's work

The issue panel only shows the actions that fit the issue's state:

| State | What you see |
|---|---|
| Not handled / rejected / removed | **Queue AI** (defaults) or **With prompt…**: pick the AI, model and effort, add instructions and screenshots (drag & drop, paste or upload, up to 6) |
| Waiting in the queue | **Pause** (keeps its place, skipped for now) and **Remove from queue** (nothing on GitHub changes) |
| Paused | **Resume** and **Remove from queue** |
| AI running | Live progress and **Stop AI** (ends the run, its unfinished changes are thrown away) |
| Ready for review | **Ask for changes** (keeps the changes; the AI continues from them), **Reject & try again** (throws them away, new instructions/images) and **Reject** (just throws them away) |
| Needs input | **Reply** (continues from where it stopped), **Start over…**, **Dismiss** |
| Failed | **Try again…** and **Dismiss** |

**Follow-ups.** *Ask for changes* / *Reply* queue a `FOLLOW_UP` job at the front of the queue. The worker checks out the AI's branch (when it was committed) or re-applies its saved diff on a fresh branch, and tells the AI it is continuing its own work. The previous run is marked `CONTINUED`, and **Files changed** shows everything on the branch, not just the latest step. If a follow-up fails or you stop it, the earlier result is left exactly as it was.

**AI tasks (no GitHub issue).** **New AI task** on a repo page (also offered when a repo has no open issues) takes a free-form prompt, images, AI, model and effort. Tasks are stored as issue rows with negative numbers (Task 1 = `-1`), shown with a *Task* badge, never closed by GitHub sync, and worked on in branch `ai/task-<n>` with commits titled `chore: AI task <n>: …`. Everything else (live progress, review, follow-ups, reject, push, patch) works the same; **Delete task** removes a task, its runs and its local branch.

**Outcomes that change no code.** Besides *Ready for review* and *Needs input*, a run can end as:

| Status | Meaning | What you can do |
|---|---|---|
| `ALREADY_FIXED` | The AI checked the code and history and found the fix already there (it names the commit/PR/file). Nothing is committed. | **Override & try with instructions…** or **Dismiss** (back to Open) |
| `OUT_OF_SCOPE` | The cause is not in this repo; the AI names the *Responsible side* (Backend / API, Frontend / UI, Database / Data Sync, Security / Permissions, Infrastructure / External Service), why, and what must change. Nothing is committed. | same |
| `NEEDS_HUMAN` | The pre-AI guardrail stopped it **before** the AI ran (0 tokens): possible prompt injection in the issue title/description/comments, issue text over 30 000 characters or a prompt over 60 000, or an auto-triggered issue with no description, images, comments or instructions. | **Run AI anyway…** (skips the guardrail; long text is shortened to stay far below the 128 KiB command-line limit) or **Dismiss** |

A dismissed verdict is not auto-queued again by the assignment trigger. The **Needs Attention** tab lists all three. Custom AI rules saved before these statuses existed get the status protocol appended automatically. Claude runs with `--max-turns 40`, and a CLI that exits with an error and no `STATUS:` line is recorded as **Failed** with its partial edits thrown away.

**History the AI checks first.** The BM25 index (`history_fts`) holds commits on the default branch (newest 1000 on the first sync, then every new commit), the last 100 merged PRs (title, body, changed files, issues they close) and the last 100 closed issues; PRs and closed issues refresh every 15 minutes and on **Sync GitHub**. The prompt lists matches as `[COMMIT]`, `[MERGED PR]`, `[CLOSED ISSUE]`, marking those that mention the issue number, and GitHub issue text is fenced inside `<untrusted_github_issue>` tags.

**Clean starts are enforced.** Every new attempt (first run, *Queue AI*, *Reject & try again*) starts on a fresh `fix/issue-<n>` made from the latest `origin/<default>`, and the worker refuses to start if that branch has any extra commit or leftover file (the log says "Fresh branch … from the latest master (sha); nothing from earlier attempts"). After every run the server's clone goes back to the default branch at what is on GitHub. Only *Ask for changes* / *Reply* deliberately build on the previous result.

Rejecting deletes the bot's `fix/issue-<n>` branch on the server (and on GitHub, if it was pushed), marks the run `REJECTED` and the issue `REJECTED`, which is never picked up automatically again. With *try again*, a new job goes to the front of the queue.

**Getting the changes onto your computer.** The run shows where its work is:
- *Pushed*: the `git fetch` / `git switch` commands and a **Create pull request** link.
- *Committed but not pushed* (the repo has *Allow git push* off): the work exists only in the server's clone, which is why `git pull` doesn't show it. **Push branch to GitHub** pushes it on request; **Download .patch** + `git apply` works too.
- *Not committed* (*Allow local add & commit* off): **Download .patch**.

**What the AI is given.** Besides the issue text and the last 10 comments, the prompt now includes:
- the images in the issue description (downloaded through GitHub's signed links) and the images you attached, stored in `backend/attachments/issue-<id>/` (outside the clone; Claude gets `--add-dir` for that folder);
- your instructions for this attempt;
- up to 3 earlier attempts on the issue: their summary, the files they changed, whether you rejected them, and what you asked for then;
- commits already on the default branch that mention `#<n>` (it is told to check whether the issue is already fixed and, if so, change nothing and say so), plus commits whose message looks related, from the indexed git history;
- linked pull requests that were closed without merging. (Open or merged linked PRs still stop the AI from starting at all.)

**Model and effort.** **AI Models** has a model picker (or type any name) and an effort level (`low` … `max`) per CLI; each task can override both. Claude gets `--model` / `--effort`; Claude's list is the aliases from the Claude Code docs (`opus`, `sonnet`, `haiku`, `fable`, `opusplan`, full IDs). Gemini gets `--model` / `--effort`, and its list comes from `agy models`.

### Connecting the AI CLIs

#### Claude

Everything happens in **AI Models** in the header:

1. **Install Claude CLI.** This button runs the official installer (`curl -fsSL https://claude.ai/install.sh | bash`) on the server. The CLI lands in `~/.local/bin/claude`, which the backend finds even if that folder isn't on its `PATH`.
2. **Connect Claude account.** The server starts `claude auth login` and a Claude sign-in tab opens. Sign in, click **Authorize**, then paste the code Claude shows into the dashboard and click **Finish connecting**. This is the headless sign-in flow from the Claude Code docs. One paste is needed because Claude's sign-in page can't redirect back to your server.
3. The card then shows **Connected**, with your email, plan and sign-in expiry. **Disconnect** runs `claude auth logout`.

The login is stored by the CLI in `~/.claude` of the user that runs uvicorn, and the worker's `claude -p` runs use it. If `ANTHROPIC_API_KEY` is set in the server environment, the CLI bills that key instead of your subscription; the card warns about this. No `.env` changes are needed.

#### Gemini (Antigravity CLI)

Install `agy` on the server yourself (see the Antigravity docs). Then click **Connect Google account** on the Gemini card. The server runs `agy login --no-browser` inside a pseudo-terminal, a Google sign-in tab opens, and you paste the authorization code back into the dashboard, the same way as for Claude. Status comes from `agy login --status` and **Disconnect** runs `agy logout`.

`agy` keeps the login in the OS keyring (Secret Service on Linux). On a headless server without a running keyring the sign-in may not be saved; the error message says so. The alternatives from the Antigravity docs are `GEMINI_API_KEY` or Google Cloud ADC (`AGY_ADC_AUTH=true`).

### Issue text

The issue panel shows the description and comments as GitHub renders them (fetched with `Accept: application/vnd.github.html+json`), sanitized with DOMPurify. That way headings, lists and code look like they do on GitHub, and images uploaded to a private repo load through the short-lived signed links GitHub includes. If an image still can't be loaded, a link to it is shown instead. AI summaries are rendered from Markdown with marked.

## Getting started (local)

### Prerequisites

- Python **3.10+** (the code uses `X | None` type syntax)
- `git` on your `PATH`
- SQLite with **FTS5** (included in standard CPython builds)
- Optional: [Netlify CLI](https://docs.netlify.com/cli/get-started/) to run the proxy locally

### 1. Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install fastapi "uvicorn[standard]" httpx pydantic

cp .env.example .env               # set API_SECRET (or leave it empty to disable auth locally)
uvicorn main:app --host 0.0.0.0 --port 8085 --reload
```

On startup the backend creates `bot.db` and the `repos/` folder. A health check is served at `GET /`.

### 2. Frontend

The frontend calls relative `/api/...` URLs, so it must be served next to the proxy:

```bash
cd frontend
cp .env.example .env               # BACKEND_URL=http://localhost:8085, API_SECRET=<same as backend>
netlify dev
```

Then open the URL that Netlify CLI prints, usually `http://localhost:8888`.

> **Note:** `index.html` loads `https://admin-portal-u.netlify.app/guard.js`, an external access guard for the hosted deployment. The page restyles its sign-in screen and adds a show/hide password button to it (`enhanceGuardOverlay()` in `index.html`) without changing its login logic. Remove that `<script>` tag if you fork this project.

## Configuration

### Backend (`backend/.env`)

| Variable     | Description                                                                                  |
| ------------ | -------------------------------------------------------------------------------------------- |
| `API_SECRET` | Shared secret. When set, every `/api/*` request must send a matching `x-api-key` header.     |

Constants in `backend/main.py`:

- `LIVE_CHECK_SECONDS = 2`: how often each repo is asked "did anything change?".
- `ISSUE_REFRESH_SECONDS = 30`: maximum time between issue and linked-PR syncs, even when nothing seemed to change.
- `FULL_SYNC_SECONDS = 120`: how often `git fetch` and commit indexing run.

In `frontend/index.html`:

- `LIVE_POLL_MS = 2000`: how often the page asks the backend whether data changed.
- `REPOS_DIR = backend/repos`: where repositories are cloned.

### Frontend / Netlify (`frontend/.env` or Netlify environment variables)

| Variable      | Description                                           |
| ------------- | ----------------------------------------------------- |
| `BACKEND_URL` | Base URL of the FastAPI server, e.g. `http://1.2.3.4:8085` |
| `API_SECRET`  | Must match the backend's `API_SECRET`.                |

### Per-repository settings (set in the UI)

Display name, default branch, Git author name and email, assignee username, debounce seconds, skip labels, token override, and the commit, push, PR and auto-trigger permissions.

## Deployment

### Backend on a VPS

The production backend lives at `/srv/issue-bot` and runs inside a `tmux` session named `issue-bot`:

```bash
cd /srv/issue-bot/backend
tmux new -d -s issue-bot 'uvicorn main:app --host 0.0.0.0 --port 8085'
```

**Restarts never leave a stuck job.** `update.sh` stops the server with Ctrl-C first (a clean shutdown stops the AI CLI) and makes sure no old server is left. On startup the server kills an AI CLI left running by a killed server (`backend/ai_cli.pid`), and before every queue check the worker repairs anything still marked active that isn't really running: the job goes back to the front of the queue, its run is marked *Interrupted*. **Stop** also works on such a leftover run and just clears it.

**Auto-deploy:** `.github/workflows/deploy-backend.yml` runs on pushes to `main` that touch `backend/**` or `update.sh`. It connects over SSH and runs `update.sh`, which pulls the latest code and restarts uvicorn only if files under `backend/` changed.

Required GitHub Actions secrets:

| Secret        | Value                                   |
| ------------- | --------------------------------------- |
| `VPS_HOST`    | VPS IP address or hostname              |
| `VPS_USER`    | SSH user                                |
| `VPS_SSH_KEY` | Private key authorized on the VPS       |

### Frontend on Netlify

1. Create a Netlify site from this repository with **Base directory** set to `frontend`.
2. Leave the build command empty; the publish directory is `.` (taken from `netlify.toml`).
3. Add the `BACKEND_URL` and `API_SECRET` environment variables.
4. `netlify.toml` rewrites `/api/*` to the proxy function. Its `ignore` rule skips builds when nothing in `frontend/` changed.

## API reference

All routes are prefixed with `/api` and require `x-api-key` when `API_SECRET` is set.

| Method   | Path                                   | Description                                              |
| -------- | -------------------------------------- | -------------------------------------------------------- |
| `GET`    | `/changes`                             | `{ version }`: a hash that changes whenever dashboard data changes |
| `GET`    | `/ai/status`                           | CLI status (`claude`, `agy`), default provider, model names, AI rules |
| `POST`   | `/ai/config`                           | `{ default_ai_provider, claude_model_name?, gemini_model_name?, ai_rules? }` |
| `POST`   | `/ai/claude/install`                   | Run the official Claude CLI installer on the server     |
| `POST`   | `/ai/{claude\|gemini}/login/start`     | Start the CLI's headless sign-in; returns `{ url }` to open |
| `POST`   | `/ai/{claude\|gemini}/login/complete`  | `{ code }`: finish signing in with the code from the browser |
| `POST`   | `/ai/{claude\|gemini}/login/cancel`    | Abandon a sign-in in progress                            |
| `POST`   | `/ai/{claude\|gemini}/logout`          | `claude auth logout` / `agy logout`                      |
| `GET`    | `/github/status`                       | Connection status, username, avatar                      |
| `POST`   | `/github/connect`                      | `{ token }`: verify and store the default PAT            |
| `GET`    | `/github/repos`                        | Repositories the PAT can access                          |
| `GET`    | `/repos`                               | Connected repos with open, assigned and queued counts    |
| `POST`   | `/repos`                               | Add a repo, then clone and sync it in the background     |
| `PATCH`  | `/repos/{id}`                          | Update settings and permissions                          |
| `POST`   | `/repos/{id}/sync`                     | Fetch, index commits and sync issues now                 |
| `DELETE` | `/repos/{id}?delete_files=true`        | Remove a repo (optionally delete the clone)              |
| `GET`    | `/repos/{id}/issues?include_closed=`   | Issues for a repo                                        |
| `GET`    | `/issues/{id}?comments=`               | Issue detail, GitHub comments (unless `comments=false`) and the latest `ai_run` |
| `POST`   | `/issues/{id}/{action}`                | `queue` (`{ ai_provider?, ai_model?, ai_effort?, instructions?, images? }`), `pause`, `cancel` (remove from queue), `resume`, `stop` (end a running AI), `reject` (`{ retry?, delete_remote?, …queue fields }`), `followup` (queue fields; continue from the current result), `push` (push the committed branch), `delete` (tasks only) |
| `POST`   | `/repos/{id}/tasks`                    | `{ prompt, title?, images?, ai_provider?, ai_model?, ai_effort? }`: create an AI task and queue it |
| `GET`    | `/queue`                               | `{ paused, active, waiting[] }`                          |
| `POST`   | `/queue/toggle-pause`                  | Pause or resume the whole queue                          |
| `POST`   | `/queue/reorder`                       | `{ ordered_ids: [] }`                                    |
| `POST`   | `/queue/{id}/priority`                 | `{ priority: 1 }`                                        |
| `DELETE` | `/queue/{id}`                          | Remove a job from the queue                              |

## Database schema

SQLite (`backend/bot.db`, WAL mode):

- `settings`: key/value pairs (default token, GitHub profile, `queue_paused`).
- `repos`: one row per connected repository, with its permissions and sync state.
- `issues`: mirrored GitHub issues plus workflow fields (branch, AI summary, PR URL, changed files…).
- `job_queue`: AI jobs with status `WAITING`, `ACTIVE`, `PAUSED` or `CANCELLED`, plus priority and position.
- `issue_messages`: conversation log between the agent and a human.
- `ai_runs`: one row per AI attempt: provider, model, effort, your instructions and attachments, status (`RUNNING`, `READY_FOR_REVIEW`, `NEEDS_INPUT`, `FAILED`, `REJECTED`, `CANCELLED`, `CONTINUED`, `INTERRUPTED`), branch, `committed` / `pushed`, streamed logs (newest 200 KB), the current step (`activity`), diff and summary.
- `repos.ai_provider` / `job_queue.ai_provider`: per-repo and per-task model override (`''` means inherit).
- `history_fts`: an FTS5 index of commit subjects, bodies and changed files.

## Security notes

- GitHub tokens are stored **in plain text** in `bot.db`. Protect the VPS, and prefer fine-grained, least-privilege PATs (read-only for office repositories).
- Always set `API_SECRET` in production. Without it the API is open to anyone who can reach port 8085.
- CORS is `*`. Access is controlled by the API key and the Netlify proxy, so consider firewalling port 8085 so that only Netlify can reach it.
- Never commit `.env` files or `bot.db`; both are already in `.gitignore`.

## Roadmap

- Automatic pull request creation (the *Allow automatic pull request* switch is stored but not acted on yet).
- Answering a `NEEDS_INPUT` question from the dashboard and resuming the same run.
- A `requirements.txt` for the backend.
- Encryption at rest for stored tokens.

---

<sub>Favicon: "bot" icon from [Lucide](https://lucide.dev), ISC License.</sub>
