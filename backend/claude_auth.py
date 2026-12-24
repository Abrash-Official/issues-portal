"""Install and sign in to the Claude Code CLI on the server from the dashboard.

Sign-in uses the flow the Claude Code docs describe for machines without a browser
(SSH, containers, servers): `claude auth login` prints a sign-in URL, you approve
access in your own browser, the page shows a code, and the CLI reads that code from
standard input. The credentials are stored by the CLI itself (in ~/.claude for the
user running the backend), so later `claude -p` runs by the worker use them.
"""

import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

INSTALL_COMMAND = "curl -fsSL https://claude.ai/install.sh | bash"

_ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_URL = re.compile(r"https://[^\s\"'<>\x07\x1b]+")


def resolve_binary(name: str) -> str:
    """Find a CLI even when ~/.local/bin is not on the service's PATH
    (the official Claude installer puts `claude` there)."""
    found = shutil.which(name)
    if found:
        return found
    for candidate in (Path.home() / ".local" / "bin" / name, Path("/usr/local/bin") / name):
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return ""


def auth_status() -> dict:
    """Ask the CLI whether it is signed in (`claude auth status --json`)."""
    binary = resolve_binary("claude")
    if not binary:
        return {"logged_in": False, "error": "Claude CLI is not installed"}
    try:
        proc = subprocess.run(
            [binary, "auth", "status", "--json"], capture_output=True, text=True, timeout=20
        )
        data = json.loads(proc.stdout or "{}")
    except Exception as exc:  # not JSON, timeout, ...
        return {"logged_in": False, "error": f"Could not read sign-in status: {exc}"[:300]}
    return {
        "logged_in": bool(data.get("loggedIn")),
        "method": data.get("authMethod") or "",
        "email": data.get("email") or "",
        "subscription": data.get("subscriptionType") or data.get("planTier") or "",
        "expires_at": data.get("loginExpiresAt") or "",
        # With ANTHROPIC_API_KEY set, `claude -p` bills the API key instead of the subscription.
        "api_key_env_set": bool(os.environ.get("ANTHROPIC_API_KEY")),
    }


def install_cli() -> dict:
    """Run the official native installer (Linux/macOS)."""
    if platform.system() == "Windows":
        raise RuntimeError("The one-click installer only runs on a Linux/macOS server.")
    if not shutil.which("curl") or not shutil.which("bash"):
        raise RuntimeError("curl and bash are needed to install the Claude CLI.")
    proc = subprocess.run(
        ["bash", "-c", INSTALL_COMMAND], capture_output=True, text=True, timeout=600
    )
    output = _clean((proc.stdout or "") + (proc.stderr or ""))
    if proc.returncode != 0:
        raise RuntimeError(f"Installer failed (exit {proc.returncode}): {output[-800:]}")
    return {"output": output[-2000:], "binary": resolve_binary("claude")}


def _clean(text: str) -> str:
    return _ANSI_CSI.sub("", _ANSI_OSC.sub("", text)).replace("\r", "")


class _LoginSession:
    def __init__(self, proc: asyncio.subprocess.Process):
        self.proc = proc
        self.raw = ""
        self.started = time.monotonic()
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.proc.stdout is not None
        while True:
            chunk = await self.proc.stdout.read(1024)  # prompts may not end with a newline
            if not chunk:
                break
            self.raw += chunk.decode("utf-8", errors="replace")

    def url(self) -> str:
        # Look in the raw text too: terminals may wrap the link in an OSC 8 hyperlink.
        urls = _URL.findall(self.raw) + _URL.findall(_clean(self.raw))
        for u in urls:
            if "oauth" in u or "authorize" in u or "login" in u:
                return u.rstrip(").,")
        return urls[0].rstrip(").,") if urls else ""

    def output(self) -> str:
        return _clean(self.raw).strip()

    async def kill(self) -> None:
        if self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        self.reader.cancel()


_session: _LoginSession | None = None
LOGIN_SESSION_MAX_SECONDS = 15 * 60


async def cancel_login() -> None:
    global _session
    if _session:
        await _session.kill()
        _session = None


async def start_login() -> dict:
    """Start `claude auth login` and return the sign-in URL to open in a browser."""
    global _session
    binary = resolve_binary("claude")
    if not binary:
        raise RuntimeError("Claude CLI is not installed on the server. Install it first.")
    await cancel_login()

    env = os.environ.copy()
    env["BROWSER"] = "true"  # the server has no browser; don't try to open one
    proc = await asyncio.create_subprocess_exec(
        binary, "auth", "login", "--claudeai",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
    )
    _session = _LoginSession(proc)

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        url = _session.url()
        if url:
            return {"url": url}
        if proc.returncode is not None:
            break
        await asyncio.sleep(0.2)
    output = _session.output()
    await cancel_login()
    raise RuntimeError(f"The CLI did not print a sign-in link. Output: {output[-600:] or '(none)'}")


async def complete_login(code: str) -> dict:
    """Send the code shown in the browser to the waiting `claude auth login`."""
    global _session
    code = (code or "").strip()
    if not code:
        raise RuntimeError("Paste the code shown after you signed in.")
    session = _session
    if not session or time.monotonic() - session.started > LOGIN_SESSION_MAX_SECONDS:
        await cancel_login()
        raise RuntimeError("The sign-in session expired. Click Connect again.")

    if session.proc.returncode is None:
        assert session.proc.stdin is not None
        session.proc.stdin.write((code + "\n").encode())
        await session.proc.stdin.drain()
        try:
            await asyncio.wait_for(session.proc.wait(), timeout=90)
        except asyncio.TimeoutError:
            pass
    output = session.output()
    await cancel_login()

    status = await asyncio.to_thread(auth_status)
    if not status.get("logged_in"):
        raise RuntimeError(
            "Sign-in did not complete. Check the code and try again. "
            f"CLI said: {output[-400:] or '(nothing)'}"
        )
    return status


async def logout() -> dict:
    binary = resolve_binary("claude")
    if binary:
        proc = await asyncio.create_subprocess_exec(
            binary, "auth", "logout",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=30)
    return await asyncio.to_thread(auth_status)
