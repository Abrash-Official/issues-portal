import asyncio
import json
import os
import subprocess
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
            "auth": claude_auth_status() if claude_bin else {"logged_in": False},
        },
        "gemini": {
            "installed": bool(agy_bin),
            "binary": agy_bin or "",
            "version": _cli_version(agy_bin) if agy_bin else "",
            "label": "Gemini (Antigravity CLI)",
            "auth": gemini_auth.auth_status() if agy_bin else {"logged_in": False},
        },
    }


def build_prompt(issue: dict, comments: list[dict], ai_rules: str) -> str:
    rules_text = (ai_rules or DEFAULT_AI_RULES).strip()
    comment_blocks = []
    for c in comments[-10:]:
        comment_blocks.append(f"- {c.get('author', 'user')}: {c.get('body', '').strip()}")
    comments_section = "\n".join(comment_blocks) if comment_blocks else "None"

    return (
        f"You are fixing GitHub Issue #{issue.get('issue_number')}: {issue.get('title')}\n\n"
        f"Issue Description:\n{issue.get('body_text') or 'No description provided.'}\n\n"
        f"Recent Comments:\n{comments_section}\n\n"
        f"Strict Rules:\n{rules_text}\n"
    )


# The Claude CLI accepts these aliases in lowercase ("Opus" -> "opus").
CLAUDE_MODEL_ALIASES = {"opus", "sonnet", "haiku", "default", "opusplan"}


def _build_command(provider: str, prompt: str, model_name: str = "", gemini_mode: bool = True) -> list[str]:
    if provider == "gemini":
        # Antigravity CLI headless mode: `agy -p "<prompt>"`. Without an edit mode the
        # CLI "soft-denies" file edits in headless runs, so ask it to accept edits.
        cmd = [resolve_binary("agy") or "agy", "-p", prompt]
        if gemini_mode:
            cmd.extend(["--mode", "accept-edits"])
        if model_name:
            cmd.extend(["--model", model_name])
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


async def _run_cli(cmd, repo_path, on_line, timeout_seconds):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=repo_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
        limit=32 * 1024 * 1024,  # stream-json lines carry whole file contents
    )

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
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"AI execution timed out after {timeout_seconds}s")
    except asyncio.CancelledError:
        # Server shutting down: don't leave the CLI editing files in the background.
        proc.kill()
        raise
    return proc.returncode


async def run_ai_task(
    provider: str,
    repo_path: str,
    prompt: str,
    on_log: Callable[[str], Awaitable[None]] | None = None,
    model_name: str = "",
    timeout_seconds: int = 900,
    on_activity: Callable[[str], Awaitable[None]] | None = None,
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

        exit_code = await _run_cli(_build_command("claude", prompt, model_name), repo_path, on_line, timeout_seconds)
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
        exit_code = await _run_cli(_build_command("gemini", prompt, model_name), repo_path, on_line, timeout_seconds)
        joined = "\n".join(lines)
        if exit_code != 0 and "mode" in joined.lower() and ("unknown" in joined.lower() or "flag" in joined.lower()):
            # This agy build doesn't know --mode: run again without it.
            await log("(retrying without --mode accept-edits)")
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
