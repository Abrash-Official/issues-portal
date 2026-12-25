import asyncio
import contextlib
import json
import os
import subprocess
from pathlib import Path
from typing import Callable, Awaitable

from claude_auth import auth_status as claude_auth_status, resolve_binary
import gemini_auth

DEFAULT_AI_RULES = """1. Only modify files directly required to resolve this issue.
2. Do not reformat unrelated code or install new dependencies unless explicitly requested.
3. Do not run heavy builds or start dev servers.
4. Do not run git commit, git push, or switch branches. Python handles all Git operations.
5. End your final response with either:
   STATUS: READY_FOR_REVIEW
   followed by 3 short bullet points in plain language that a non-developer can follow
   (what now works differently, not how the code does it), then one line "Files:" listing
   the files you changed, OR
   STATUS: NEEDS_INPUT
   followed by the exact question you need answered before editing.
6. Keep that final response short: under 150 words, no long introduction."""


def _cli_version(binary: str) -> str:
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
        out = (proc.stdout or proc.stderr or "").strip().splitlines()
        return out[0][:80] if out else "installed"
    except Exception:
        return "installed"


def check_cli_status() -> dict:
    claude_bin = resolve_binary("claude")
    agy_bin = resolve_binary("agy")
    return {
        "claude": {
            "installed": bool(claude_bin),
            "binary": claude_bin or "",
            "version": _cli_version(claude_bin) if claude_bin else "",
            "label": "Claude Pro (Claude CLI)",
            "models": CLAUDE_MODELS,
            "efforts": EFFORT_LEVELS,
            "auth": claude_auth_status() if claude_bin else {"logged_in": False},
        },
        "gemini": {
            "installed": bool(agy_bin),
            "binary": agy_bin or "",
            "version": _cli_version(agy_bin) if agy_bin else "",
            "label": "Gemini (Antigravity CLI)",
            "models": gemini_models(agy_bin) if agy_bin else [],
            "efforts": EFFORT_LEVELS,
            "auth": gemini_auth.auth_status() if agy_bin else {"logged_in": False},
        },
    }


# Model pickers. Claude has no command that lists models, so these are the aliases
# and names from the Claude Code docs; any other model name can still be typed in.
CLAUDE_MODELS = [
    {"id": "opus", "label": "Opus (latest)"},
    {"id": "sonnet", "label": "Sonnet (latest)"},
    {"id": "haiku", "label": "Haiku (latest)"},
    {"id": "fable", "label": "Fable"},
    {"id": "opusplan", "label": "Opus plans, Sonnet edits"},
    {"id": "claude-opus-5-5", "label": "claude-opus-5-5"},
    {"id": "claude-sonnet-5-5", "label": "claude-sonnet-5-5"},
    {"id": "claude-haiku-5-5", "label": "claude-haiku-5-5"},
]
# `--effort` for both CLIs; which levels work depends on the model.
EFFORT_LEVELS = ["low", "medium", "high", "xhigh", "max"]

_gemini_models_cache: tuple[float, list[dict]] = (0.0, [])


def gemini_models(binary: str) -> list[dict]:
    """`agy models` lists the model slugs `--model` accepts (cached for 10 minutes)."""
    global _gemini_models_cache
    import time
    if time.monotonic() - _gemini_models_cache[0] < 600 and _gemini_models_cache[1]:
        return _gemini_models_cache[1]
    models: list[dict] = []
    try:
        proc = subprocess.run([binary, "models"], capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
        for line in (proc.stdout or "").splitlines():
            line = line.strip().lstrip("*-• ").strip()
            if not line or line.lower().startswith(("available", "model", "slug", "name", "---")):
                continue
            slug = line.split()[0].strip("`,:")
            if slug and len(slug) < 80 and (any(ch.isdigit() for ch in slug) or "gemini" in slug.lower()):
                label = line if len(line) < 90 else slug
                if not any(m["id"] == slug for m in models):
                    models.append({"id": slug, "label": label})
    except Exception:
        models = []
    _gemini_models_cache = (time.monotonic(), models)
    return models


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "\n…(cut)"


def build_prompt(issue: dict, comments: list[dict], ai_rules: str, context: dict | None = None) -> str:
    """context (all optional): instructions, note_images, issue_images, previous_runs,
    history, linked_prs."""
    context = context or {}
    rules_text = (ai_rules or DEFAULT_AI_RULES).strip()
    comment_blocks = []
    for c in comments[-10:]:
        comment_blocks.append(f"- {c.get('author', 'user')}: {c.get('body', '').strip()}")
    comments_section = "\n".join(comment_blocks) if comment_blocks else "None"

    if (issue.get("issue_number") or 0) < 0:
        parts = [
            f"You are doing a task in this repository: {issue.get('title')}\n",
            f"Task description from the reviewer:\n{issue.get('body_text') or 'No description provided.'}\n",
        ]
    else:
        parts = [
            f"You are fixing GitHub Issue #{issue.get('issue_number')}: {issue.get('title')}\n",
            f"Issue Description:\n{issue.get('body_text') or 'No description provided.'}\n",
        ]
    if context.get("issue_images"):
        parts.append(
            "Images from the issue description (open each with the Read tool and look at it):\n"
            + "\n".join(f"- {p}" for p in context["issue_images"]) + "\n"
        )
    if comments:
        parts.append(f"Recent Comments:\n{comments_section}\n")

    history = context.get("history") or []
    mentions = [h for h in history if h.get("mentions_issue")]
    if mentions:
        parts.append(
            "IMPORTANT: these commits already on the default branch mention this issue. Check whether the "
            "issue is already fixed. If it is, change nothing and answer STATUS: NEEDS_INPUT saying it "
            "is already fixed and by which commit.\n"
            + "\n".join(f"- {h['ref_id'][:10]} {h['title']} (files: {_clip(h.get('files_changed') or '', 200)})" for h in mentions) + "\n"
        )
    related = [h for h in history if not h.get("mentions_issue")]
    if related:
        parts.append(
            "Possibly related earlier commits (for context; useful to see how similar things were done):\n"
            + "\n".join(f"- {h['ref_id'][:10]} {h['title']} (files: {_clip(h.get('files_changed') or '', 160)})" for h in related) + "\n"
        )
    closed_prs = [p for p in (context.get("linked_prs") or []) if p.get("state") == "CLOSED"]
    if closed_prs:
        parts.append(
            "Earlier pull requests for this issue were closed without merging:\n"
            + "\n".join(f"- #{p['number']} {p.get('title', '')} ({p.get('url', '')})" for p in closed_prs) + "\n"
        )

    previous = context.get("previous_runs") or []
    if previous:
        blocks = []
        for i, run in enumerate(reversed(previous), 1):
            files = [ln[len("diff --git a/"):].split(" b/")[0] for ln in (run.get("diff_text") or "").splitlines() if ln.startswith("diff --git a/")]
            verdict = {
                "REJECTED": "REJECTED by the reviewer. Its commit and files were deleted and are NOT in the code "
                            "now; don't assume anything from it exists, and don't simply redo it",
                "CANCELLED": "stopped by the reviewer; its changes were thrown away",
                "FAILED": "failed; nothing was kept",
                "CONTINUED": "kept; its changes are part of your starting point",
                "NEEDS_INPUT": "asked a question",
                "READY_FOR_REVIEW": "finished",
            }.get(run.get("status"), (run.get("status") or "").lower())
            blocks.append(
                f"Attempt {i} ({verdict}). Its summary:\n{_clip(run.get('summary_text') or '', 1500)}\n"
                + (f"Files it changed: {', '.join(files)}\n" if files else "")
                + (f"Reviewer's instructions for that attempt: {_clip(run.get('instructions') or '', 800)}\n" if run.get("instructions") else "")
            )
        parts.append("Earlier AI attempts on this issue (oldest first):\n\n" + "\n".join(blocks))

    cont = context.get("continue_from")
    if cont:
        parts.append(
            "THIS IS A FOLLOW-UP. The changes from your last attempt are already in the working tree "
            "(or committed on this branch). Do not start over and do not undo them unless asked: build on "
            "them to do what the reviewer asks below.\n"
            f"What you reported last time:\n{_clip(cont.get('summary_text') or '', 1500)}\n"
        )

    if context.get("instructions") or context.get("note_images"):
        parts.append(
            ("The reviewer's follow-up request (do this now):\n" if cont else
             "Instructions from the reviewer for THIS attempt (these take priority):\n")
            + (context.get("instructions") or "(no text)") + "\n"
            + ("Images the reviewer attached (open each with the Read tool):\n"
               + "\n".join(f"- {p}" for p in context["note_images"]) + "\n" if context.get("note_images") else "")
        )

    parts.append(f"Strict Rules:\n{rules_text}\n")
    return "\n".join(parts)


# The Claude CLI accepts these aliases in lowercase ("Opus" -> "opus").
CLAUDE_MODEL_ALIASES = {"opus", "sonnet", "haiku", "default", "opusplan"}


def _build_command(
    provider: str,
    prompt: str,
    model_name: str = "",
    gemini_mode: bool = True,
    effort: str = "",
    add_dirs: list[str] | None = None,
) -> list[str]:
    effort = effort if effort in EFFORT_LEVELS else ""
    if provider == "gemini":
        # Antigravity CLI headless mode: `agy -p "<prompt>"`. Without an edit mode the
        # CLI "soft-denies" file edits in headless runs, so ask it to accept edits.
        cmd = [resolve_binary("agy") or "agy", "-p", prompt]
        if gemini_mode:
            cmd.extend(["--mode", "accept-edits"])
        if model_name:
            cmd.extend(["--model", model_name])
        if effort:
            cmd.extend(["--effort", effort])
        return cmd

    if model_name.strip().lower() in CLAUDE_MODEL_ALIASES:
        model_name = model_name.strip().lower()
    cmd = [
        resolve_binary("claude") or "claude",
        "-p",
        prompt,
        # One JSON event per line as the AI works, so the dashboard can show each step.
        "--output-format",
        "stream-json",
        "--verbose",
        "--allowedTools",
        "Read,Glob,Grep,Edit,Write",
    ]
    if model_name:
        cmd.extend(["--model", model_name])
    if effort:
        cmd.extend(["--effort", effort])
    for folder in add_dirs or []:
        # Lets Claude open the attached images, which live outside the git clone.
        cmd.extend(["--add-dir", folder])
    return cmd


# ---- Turning Claude's stream-json events into readable progress -------------

def _short(text: str, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _rel(path: str, repo_path: str) -> str:
    path = str(path or "")
    try:
        if path and os.path.isabs(path):
            rel = os.path.relpath(path, repo_path)
            if rel == ".":
                return ""
            if not rel.startswith(".."):
                return rel.replace(os.sep, "/")
    except ValueError:
        pass
    return path


def describe_tool(name: str, inp: dict, repo_path: str) -> str:
    """Plain-English line for one tool call, e.g. "Reading src/app.ts"."""
    inp = inp or {}
    path = _rel(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "", repo_path)
    if name == "Read":
        return f"Reading {path}"
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return f"Editing {path}"
    if name == "Write":
        return f"Writing {path}"
    if name == "Glob":
        return f"Looking for files matching {inp.get('pattern', '')}"
    if name == "Grep":
        where = f" in {path}" if path else ""
        return f"Searching the code for \"{_short(inp.get('pattern', ''), 60)}\"{where}"
    if name == "Bash":
        return f"Running: {_short(inp.get('description') or inp.get('command', ''), 120)}"
    if name == "TodoWrite":
        todos = inp.get("todos") or []
        doing = next((t for t in todos if t.get("status") == "in_progress"), None)
        return f"Plan: {_short((doing or {}).get('content') or (doing or {}).get('activeForm') or f'{len(todos)} steps', 120)}"
    if name in ("Task", "Agent"):
        return f"Starting a helper agent: {_short(inp.get('description', ''), 80)}"
    if name == "WebFetch":
        return f"Reading web page {inp.get('url', '')}"
    if name == "WebSearch":
        return f"Searching the web for \"{_short(inp.get('query', ''), 60)}\""
    return f"Using {name}"


class ClaudeStream:
    """Reads `claude -p --output-format stream-json` lines. Each line becomes either
    a readable log line or nothing; `activity` is what the AI is doing right now and
    `result` is its final answer."""

    def __init__(self, repo_path: str):
        self.repo_path = repo_path
        self.activity = ""
        self.result = ""
        self.is_error = False
        self.texts: list[str] = []

    def feed(self, line: str) -> list[str]:
        try:
            event = json.loads(line)
        except ValueError:
            return [line] if line.strip() else []
        if not isinstance(event, dict):
            return []
        kind = event.get("type")
        out: list[str] = []
        if kind == "system" and event.get("subtype") == "init":
            model = event.get("model") or ""
            self.activity = "Reading the issue"
            out.append(f"● Claude started{f' (model {model})' if model else ''}")
        elif kind == "system" and event.get("subtype") == "api_retry":
            out.append("… Claude API busy, retrying")
        elif kind == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if block.get("type") == "text" and (block.get("text") or "").strip():
                    text = block["text"].strip()
                    self.texts.append(text)
                    out.append(f"» {_short(text.splitlines()[0], 220)}")
                elif block.get("type") == "tool_use":
                    desc = describe_tool(block.get("name", ""), block.get("input") or {}, self.repo_path)
                    self.activity = desc
                    out.append(f"→ {desc}")
        elif kind == "user":
            content = (event.get("message") or {}).get("content") or []
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result" and block.get("is_error"):
                    body = block.get("content")
                    if isinstance(body, list):
                        body = " ".join(b.get("text", "") for b in body if isinstance(b, dict))
                    out.append(f"  ✗ {_short(body, 200)}")
        elif kind == "result":
            self.is_error = bool(event.get("is_error"))
            self.result = (event.get("result") or "\n".join(event.get("errors") or [])).strip()
            secs = round((event.get("duration_ms") or 0) / 1000)
            bits = [f"{secs // 60}m {secs % 60}s" if secs >= 60 else f"{secs}s"]
            if event.get("num_turns"):
                bits.append(f"{event['num_turns']} steps")
            if event.get("total_cost_usd"):
                bits.append(f"~${event['total_cost_usd']:.2f}")
            self.activity = "Finished"
            out.append(f"{'✗ Claude stopped with an error' if self.is_error else '✓ Claude finished'} · {' · '.join(bits)}")
            for denied in event.get("permission_denials") or []:
                out.append(f"  ✗ Not allowed: {describe_tool(denied.get('tool_name', ''), denied.get('tool_input') or {}, self.repo_path)}")
        return out

    def final_text(self) -> str:
        return self.result or (self.texts[-1] if self.texts else "")


# The running AI CLI's pid, so a restarted server can stop one the old server left behind.
CLI_PID_FILE = Path(__file__).resolve().parent / "ai_cli.pid"


def _kill_proc_tree(pid: int) -> None:
    import signal
    try:
        if os.name == "posix":
            os.killpg(pid, signal.SIGKILL)  # the CLI runs in its own process group
        else:
            os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def kill_orphaned_cli() -> int:
    """At startup nothing of ours is running yet: stop an AI CLI that is still editing
    files for a server that was killed. Returns its pid, or 0."""
    try:
        pid = int(CLI_PID_FILE.read_text().strip() or 0)
    except (OSError, ValueError):
        return 0
    CLI_PID_FILE.unlink(missing_ok=True)
    if pid <= 0 or pid == os.getpid():
        return 0
    try:
        os.kill(pid, 0)
    except OSError:
        return 0
    _kill_proc_tree(pid)
    return pid


async def _run_cli(cmd, repo_path, on_line, timeout_seconds):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=repo_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
        limit=32 * 1024 * 1024,  # stream-json lines carry whole file contents
        start_new_session=(os.name == "posix"),
    )
    with contextlib.suppress(OSError):
        CLI_PID_FILE.write_text(str(proc.pid))

    async def _read_stream():
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            await on_line(raw.decode("utf-8", errors="replace").rstrip())

    try:
        await asyncio.wait_for(_read_stream(), timeout=timeout_seconds)
        await asyncio.wait_for(proc.wait(), timeout=30)
    except asyncio.TimeoutError:
        _kill_proc_tree(proc.pid)
        await proc.wait()
        raise RuntimeError(f"AI execution timed out after {timeout_seconds}s")
    except asyncio.CancelledError:
        # Stopped, or server shutting down: don't leave the CLI editing files in the background.
        _kill_proc_tree(proc.pid)
        raise
    finally:
        with contextlib.suppress(OSError):
            if CLI_PID_FILE.read_text().strip() == str(proc.pid):
                CLI_PID_FILE.unlink()
    return proc.returncode


async def run_ai_task(
    provider: str,
    repo_path: str,
    prompt: str,
    on_log: Callable[[str], Awaitable[None]] | None = None,
    model_name: str = "",
    timeout_seconds: int = 900,
    on_activity: Callable[[str], Awaitable[None]] | None = None,
    effort: str = "",
    add_dirs: list[str] | None = None,
) -> dict:
    provider = provider if provider in ("claude", "gemini") else "claude"
    binary = "agy" if provider == "gemini" else "claude"
    if not resolve_binary(binary):
        raise RuntimeError(f"CLI '{binary}' is not installed on the VPS")

    async def log(line: str) -> None:
        if on_log:
            await on_log(line)

    async def activity(text: str) -> None:
        if on_activity and text:
            await on_activity(text)

    if provider == "claude":
        stream = ClaudeStream(repo_path)

        async def on_line(line: str) -> None:
            before = stream.activity
            for out in stream.feed(line):
                await log(out)
            if stream.activity != before:
                await activity(stream.activity)

        exit_code = await _run_cli(_build_command("claude", prompt, model_name, effort=effort, add_dirs=add_dirs), repo_path, on_line, timeout_seconds)
        output = stream.final_text()
        if stream.is_error and exit_code == 0:
            exit_code = 1
    else:
        lines: list[str] = []

        async def on_line(line: str) -> None:
            lines.append(line)
            await log(line)
            if line.strip():
                await activity(_short(line, 140))

        await activity("Gemini is working")
        exit_code = await _run_cli(_build_command("gemini", prompt, model_name, effort=effort), repo_path, on_line, timeout_seconds)
        joined = "\n".join(lines)
        low = joined.lower()
        if exit_code != 0 and ("unknown" in low or "flag" in low) and ("mode" in low or "effort" in low):
            # This agy build doesn't know --mode / --effort: run again without them.
            await log("(retrying without --mode / --effort)")
            lines.clear()
            exit_code = await _run_cli(
                _build_command("gemini", prompt, model_name, gemini_mode=False), repo_path, on_line, timeout_seconds
            )
        output = "\n".join(lines).strip()

    return {
        "exit_code": exit_code,
        "output": output,
        "needs_input": "STATUS: NEEDS_INPUT" in output,
        "provider": provider,
    }
