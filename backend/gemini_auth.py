"""Sign in to the Antigravity CLI (`agy`, used for Gemini) from the dashboard.

Same idea as claude_auth.py, using the headless flow from the Antigravity docs:
`agy login --no-browser` prints a sign-in URL, you sign in with Google in your own
browser, the page shows an authorization code, and the CLI reads it from its prompt.
`agy login --status` exits 0 when signed in, `agy logout` signs out.

The prompt may insist on a real terminal, so on Linux/macOS the CLI runs inside a
pseudo-terminal. The CLI stores the login in the OS keyring (Secret Service on Linux).
"""

import asyncio
import os
import re
import subprocess
import sys
import time

from claude_auth import _URL, _clean, resolve_binary

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


def auth_status() -> dict:
    binary = resolve_binary("agy")
    if not binary:
        return {"logged_in": False, "error": "Antigravity CLI is not installed"}
    try:
        proc = subprocess.run(
            [binary, "login", "--status"],
            capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        return {"logged_in": False, "error": f"Could not read sign-in status: {exc}"[:300]}
    text = _clean((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    email = _EMAIL.search(text)
    return {
        "logged_in": proc.returncode == 0,
        "email": email.group(0) if email else "",
        "detail": text[-300:],
        # With GEMINI_API_KEY (or ADC) set, agy can run without a Google sign-in.
        "api_key_env_set": bool(os.environ.get("GEMINI_API_KEY")),
    }


class _Session:
    """`agy login --no-browser`, run in a pseudo-terminal when the OS has one."""

    def __init__(self) -> None:
        self.raw = ""
        self.started = time.monotonic()
        self.proc: asyncio.subprocess.Process | None = None
        self.master: int | None = None
        self.reader: asyncio.Task | None = None

    async def start(self, binary: str) -> None:
        env = os.environ.copy()
        env["BROWSER"] = "true"  # never try to open a browser on the server
        env.setdefault("TERM", "xterm-256color")
        args = [binary, "login", "--no-browser"]
        if sys.platform != "win32":
            import fcntl
            import pty
            import struct
            import termios

            master, slave = pty.openpty()
            # Very wide terminal, so the sign-in link isn't wrapped over several lines.
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 1000, 0, 0))
            env["COLUMNS"] = "1000"
            self.proc = await asyncio.create_subprocess_exec(
                *args, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
            )
            os.close(slave)
            self.master = master
            loop = asyncio.get_running_loop()
            loop.add_reader(master, self._on_pty_readable)
        else:
            self.proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env=env,
            )
            self.reader = asyncio.create_task(self._read_pipe())

    def _on_pty_readable(self) -> None:
        try:
            chunk = os.read(self.master, 4096)
        except OSError:  # EIO: the CLI exited and closed the terminal
            chunk = b""
        if not chunk:
            self._close_master()
            return
        self.raw += chunk.decode("utf-8", errors="replace")

    async def _read_pipe(self) -> None:
        while True:
            chunk = await self.proc.stdout.read(1024)
            if not chunk:
                break
            self.raw += chunk.decode("utf-8", errors="replace")

    def _close_master(self) -> None:
        if self.master is not None:
            try:
                asyncio.get_running_loop().remove_reader(self.master)
            except Exception:
                pass
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None

    def url(self) -> str:
        urls = _URL.findall(self.raw) + _URL.findall(_clean(self.raw))
        for u in urls:
            if "accounts.google" in u or "oauth" in u or "auth" in u or "login" in u:
                return u.rstrip(").,")
        return urls[0].rstrip(").,") if urls else ""

    def output(self) -> str:
        return _clean(self.raw).strip()

    async def send(self, text: str) -> None:
        if self.master is not None:
            os.write(self.master, (text + "\r").encode())
        elif self.proc and self.proc.stdin:
            self.proc.stdin.write((text + "\n").encode())
            await self.proc.stdin.drain()

    async def kill(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.kill()
            await self.proc.wait()
        self._close_master()
        if self.reader:
            self.reader.cancel()


_session: _Session | None = None
LOGIN_SESSION_MAX_SECONDS = 15 * 60


async def cancel_login() -> None:
    global _session
    if _session:
        await _session.kill()
        _session = None


async def start_login() -> dict:
    global _session
    binary = resolve_binary("agy")
    if not binary:
        raise RuntimeError("The Antigravity CLI (agy) is not installed on the server.")
    await cancel_login()
    _session = _Session()
    await _session.start(binary)

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        url = _session.url()
        if url:
            return {"url": url}
        if _session.proc.returncode is not None:
            break
        await asyncio.sleep(0.2)
    output = _session.output()
    await cancel_login()
    if "already" in output.lower() and "sign" in output.lower():
        raise RuntimeError("The Antigravity CLI is already signed in. Click Re-check.")
    raise RuntimeError(f"agy did not print a sign-in link. Output: {output[-600:] or '(none)'}")


async def complete_login(code: str) -> dict:
    global _session
    code = (code or "").strip()
    if not code:
        raise RuntimeError("Paste the code shown after you signed in.")
    session = _session
    if not session or time.monotonic() - session.started > LOGIN_SESSION_MAX_SECONDS:
        await cancel_login()
        raise RuntimeError("The sign-in session expired. Click Connect again.")

    if session.proc.returncode is None:
        await session.send(code)
        try:
            await asyncio.wait_for(session.proc.wait(), timeout=90)
        except asyncio.TimeoutError:
            pass
    output = session.output()
    await cancel_login()

    status = await asyncio.to_thread(auth_status)
    if not status.get("logged_in"):
        hint = ""
        if "keyring" in output.lower() or "secret service" in output.lower() or "dbus" in output.lower():
            hint = (" The CLI could not save the login in the system keyring; on a headless "
                    "Linux server that needs a running Secret Service (e.g. gnome-keyring).")
        raise RuntimeError(
            f"Sign-in did not complete.{hint} CLI said: {output[-400:] or '(nothing)'}"
        )
    return status


async def logout() -> dict:
    binary = resolve_binary("agy")
    if binary:
        proc = await asyncio.create_subprocess_exec(
            binary, "logout",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=30)
    return await asyncio.to_thread(auth_status)
