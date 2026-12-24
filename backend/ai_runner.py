import asyncio
import subprocess
from typing import Callable, Awaitable

from claude_auth import auth_status as claude_auth_status, resolve_binary

DEFAULT_AI_RULES = """1. Only modify files directly required to resolve this issue.
2. Do not reformat unrelated code or install new dependencies unless explicitly requested.
3. Do not run heavy builds or start dev servers.
4. Do not run git commit, git push, or switch branches. Python handles all Git operations.
5. End your final response with either:
   STATUS: READY_FOR_REVIEW
   followed by 3 short bullet points of what you changed, OR
   STATUS: NEEDS_INPUT
   followed by the exact question you need answered before editing."""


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


def _build_command(provider: str, prompt: str, model_name: str = "") -> list[str]:
    if provider == "gemini":
        cmd = [resolve_binary("agy") or "agy", "ask"]
        if model_name:
            cmd.extend(["--model", model_name])
        cmd.append(prompt)
        return cmd

    if model_name.strip().lower() in CLAUDE_MODEL_ALIASES:
        model_name = model_name.strip().lower()
    cmd = [
        resolve_binary("claude") or "claude",
        "-p",
        prompt,
        "--output-format",
        "text",
        "--allowedTools",
        "Read,Glob,Grep,Edit,Write",
    ]
    if model_name:
        cmd.extend(["--model", model_name])
    return cmd


async def run_ai_task(
    provider: str,
    repo_path: str,
    prompt: str,
    on_log: Callable[[str], Awaitable[None]] | None = None,
    model_name: str = "",
    timeout_seconds: int = 480,
) -> dict:
    provider = provider if provider in ("claude", "gemini") else "claude"
    binary = "agy" if provider == "gemini" else "claude"
    if not resolve_binary(binary):
        raise RuntimeError(f"CLI '{binary}' is not installed on the VPS")

    cmd = _build_command(provider, prompt, model_name=model_name)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=repo_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    lines: list[str] = []

    async def _read_stream():
        assert proc.stdout is not None
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").rstrip()
            lines.append(line)
            if on_log:
                await on_log(line)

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

    output = "\n".join(lines).strip()
    needs_input = "STATUS: NEEDS_INPUT" in output
    return {
        "exit_code": proc.returncode,
        "output": output,
        "needs_input": needs_input,
        "provider": provider,
    }