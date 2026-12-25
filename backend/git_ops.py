import base64
import os
import subprocess
from pathlib import Path

PROTECTED_BRANCHES = {"main", "master"}


def _auth_args(token: str) -> list[str]:
    """Send the token as an HTTP header (same as github_service) instead of putting
    it in the remote URL, so it never lands in .git/config, logs or error text."""
    if not token:
        return []
    b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraheader=AUTHORIZATION: basic {b64}"]


def github_remote_url(owner: str, repo: str) -> str:
    return f"https://github.com/{owner}/{repo}.git"


def _redact(text: str, token: str) -> str:
    if not token:
        return text
    b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return text.replace(token, "***").replace(b64, "***")


def _run_git(repo_path: str, args: list[str], env: dict | None = None) -> tuple[int, str, str]:
    merged_env = os.environ.copy()
    merged_env["GIT_TERMINAL_PROMPT"] = "0"
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_path,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def get_current_branch(repo_path: str) -> str:
    code, out, err = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if code != 0:
        raise RuntimeError(f"Failed to read branch: {err}")
    return out


BOT_BRANCH_PREFIXES = ("fix/issue-", "ai/task-")


def issue_branch_name(issue_number: int) -> str:
    """fix/issue-<n> for GitHub issues; ai/task-<n> for tasks you typed in (stored
    with negative numbers)."""
    return f"ai/task-{-issue_number}" if issue_number < 0 else f"fix/issue-{issue_number}"


def is_bot_branch(name: str) -> bool:
    return name.startswith(BOT_BRANCH_PREFIXES) and name not in PROTECTED_BRANCHES


def branch_diff(repo_path: str, default_branch: str) -> str:
    """Everything the bot's branch changed compared with the default branch."""
    _, out, _ = _run_git(repo_path, ["diff", f"origin/{default_branch}...HEAD"])
    return out[:120000]


def prepare_followup_branch(
    repo_path: str, default_branch: str, issue_number: int, token: str,
    previous_committed: bool, previous_diff: str,
) -> str:
    """Start a follow-up from the AI's previous result instead of from scratch:
    check out its branch if it was committed, otherwise re-apply its diff on a clean branch."""
    branch_name = issue_branch_name(issue_number)
    code, _, _ = _run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{branch_name}"])
    if previous_committed and code == 0:
        code, _, err = _run_git(repo_path, [*_auth_args(token), "fetch", "origin", default_branch, "--prune"])
        if code != 0:
            raise RuntimeError(f"git fetch failed: {_redact(err, token)}")
        _run_git(repo_path, ["reset", "--hard"])
        _run_git(repo_path, ["clean", "-fd"])
        code, _, err = _run_git(repo_path, ["checkout", branch_name])
        if code != 0:
            raise RuntimeError(f"Could not check out {branch_name}: {err}")
        return branch_name
    branch_name = ensure_clean_issue_branch(repo_path, default_branch, issue_number, token)
    if previous_diff.strip():
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False, encoding="utf-8") as fh:
            fh.write(previous_diff if previous_diff.endswith("\n") else previous_diff + "\n")
            patch = fh.name
        try:
            code, _, err = _run_git(repo_path, ["apply", "--whitespace=nowarn", patch])
        finally:
            Path(patch).unlink(missing_ok=True)
        if code != 0:
            raise RuntimeError(f"Could not re-apply the previous changes: {err[:300]}")
    return branch_name


def ensure_clean_issue_branch(
    repo_path: str, default_branch: str, issue_number: int, token: str = ""
) -> str:
    if not Path(repo_path).exists():
        raise RuntimeError(f"Repo path not found: {repo_path}")

    branch_name = issue_branch_name(issue_number)
    code, _, err = _run_git(repo_path, [*_auth_args(token), "fetch", "origin", default_branch, "--prune"])
    if code != 0:
        raise RuntimeError(f"git fetch failed: {_redact(err, token)}")
    _run_git(repo_path, ["reset", "--hard"])
    _run_git(repo_path, ["clean", "-fd"])

    code, _, err = _run_git(repo_path, ["checkout", default_branch])
    if code != 0:
        raise RuntimeError(f"Could not checkout {default_branch}: {err}")

    # Start from exactly what is on GitHub, not from a stale local branch.
    code, _, err = _run_git(repo_path, ["reset", "--hard", f"origin/{default_branch}"])
    if code != 0:
        raise RuntimeError(f"Could not update {default_branch}: {err}")

    code, _, err = _run_git(repo_path, ["checkout", "-B", branch_name])
    if code != 0:
        raise RuntimeError(f"Could not create branch {branch_name}: {err}")

    current = get_current_branch(repo_path)
    if current in PROTECTED_BRANCHES or current == default_branch:
        raise RuntimeError(f"Blocked operation on protected branch: {current}")

    # Safety check: a fresh attempt must contain nothing from earlier (rejected) attempts.
    _, head, _ = _run_git(repo_path, ["rev-parse", "HEAD"])
    _, base, _ = _run_git(repo_path, ["rev-parse", f"origin/{default_branch}"])
    _, dirty, _ = _run_git(repo_path, ["status", "--porcelain"])
    if head != base or dirty.strip():
        raise RuntimeError(f"{branch_name} is not a clean copy of origin/{default_branch}; refusing to start")

    return branch_name


def get_status_and_diff(repo_path: str) -> dict:
    _, status_out, _ = _run_git(repo_path, ["status", "--porcelain"])
    changed_files = [line[3:].strip() for line in status_out.splitlines() if line.strip()]
    # Mark new files as "intent to add" so `git diff` shows their content too.
    _run_git(repo_path, ["add", "--intent-to-add", "--all"])
    _, diff_out, _ = _run_git(repo_path, ["diff"])
    return {
        "has_changes": len(changed_files) > 0,
        "changed_files": changed_files,
        "diff": diff_out[:120000],
    }


def commit_and_optionally_push(
    repo_path: str,
    default_branch: str,
    issue_number: int,
    issue_title: str,
    author_name: str,
    author_email: str,
    allow_commit: bool,
    allow_push: bool,
    token: str = "",
    github_owner: str = "",
    github_repo: str = "",
) -> dict:
    current = get_current_branch(repo_path)
    if current in PROTECTED_BRANCHES or current == default_branch:
        raise RuntimeError(f"Blocked commit/push on protected branch: {current}")

    info = get_status_and_diff(repo_path)
    if not info["has_changes"]:
        return {"committed": False, "pushed": False, "branch": current, **info}

    if not allow_commit:
        _run_git(repo_path, ["reset", "--hard"])
        _run_git(repo_path, ["clean", "-fd"])
        return {"committed": False, "pushed": False, "branch": current, **info}

    code, _, err = _run_git(repo_path, ["add", "-A"])
    if code != 0:
        raise RuntimeError(f"git add failed: {err}")

    author_env = {
        "GIT_AUTHOR_NAME": author_name,
        "GIT_AUTHOR_EMAIL": author_email,
        "GIT_COMMITTER_NAME": author_name,
        "GIT_COMMITTER_EMAIL": author_email,
    }
    clean_title = issue_title.replace('"', "'").strip()[:72]
    commit_msg = f"fix: #{issue_number} {clean_title}" if issue_number > 0 else f"chore: AI task {-issue_number}: {clean_title}"

    code, _, err = _run_git(repo_path, ["commit", "-m", commit_msg], env=author_env)
    if code != 0:
        raise RuntimeError(f"git commit failed: {err}")

    pushed = False
    if allow_push and token and github_owner and github_repo:
        remote_url = github_remote_url(github_owner, github_repo)
        code, _, err = _run_git(repo_path, [*_auth_args(token), "push", remote_url, f"HEAD:refs/heads/{current}"])
        if code != 0:
            raise RuntimeError(f"git push failed: {_redact(err, token)}")
        pushed = True

    # Show everything on the branch (a follow-up builds on the earlier commit).
    info["diff"] = branch_diff(repo_path, default_branch) or info["diff"]
    return {"committed": True, "pushed": pushed, "branch": current, **info}


def branch_exists(repo_path: str, branch_name: str) -> bool:
    code, _, _ = _run_git(repo_path, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch_name}"])
    return code == 0


def return_to_default(repo_path: str, default_branch: str) -> None:
    """Leave the clone on the default branch, at exactly what is on GitHub, with no
    leftover files. The bot's branches are kept (they hold its results)."""
    _run_git(repo_path, ["reset", "--hard"])
    _run_git(repo_path, ["clean", "-fd"])
    code, _, err = _run_git(repo_path, ["checkout", default_branch])
    if code != 0:
        raise RuntimeError(f"Could not check out {default_branch}: {err}")
    _run_git(repo_path, ["reset", "--hard", f"origin/{default_branch}"])


def discard_branch(repo_path: str, default_branch: str, branch_name: str) -> str:
    """Delete one of the bot's branches and everything on it: its commits and the files
    it added. Returns the commit that was removed ("" if the branch didn't exist).
    Raises if the branch is still there afterwards."""
    if not branch_name or branch_name in PROTECTED_BRANCHES or branch_name == default_branch:
        return ""
    return_to_default(repo_path, default_branch)
    if not branch_exists(repo_path, branch_name):
        return ""
    _, sha, _ = _run_git(repo_path, ["rev-parse", "--short", f"refs/heads/{branch_name}"])
    code, _, err = _run_git(repo_path, ["branch", "-D", branch_name])
    if code != 0 or branch_exists(repo_path, branch_name):
        raise RuntimeError(f"Could not delete branch {branch_name}: {err}")
    return sha


def push_branch(repo_path: str, branch_name: str, token: str, github_owner: str, github_repo: str) -> None:
    """Push a local issue branch (committed earlier by the worker) to GitHub."""
    if not is_bot_branch(branch_name):
        raise RuntimeError(f"Refusing to push branch {branch_name}")
    code, _, err = _run_git(repo_path, ["rev-parse", "--verify", f"refs/heads/{branch_name}"])
    if code != 0:
        raise RuntimeError(f"Branch {branch_name} no longer exists on the server")
    remote_url = github_remote_url(github_owner, github_repo)
    code, _, err = _run_git(
        repo_path, [*_auth_args(token), "push", remote_url, f"refs/heads/{branch_name}:refs/heads/{branch_name}"]
    )
    if code != 0:
        raise RuntimeError(f"git push failed: {_redact(err, token)}")


def delete_remote_branch(repo_path: str, branch_name: str, token: str, github_owner: str, github_repo: str) -> None:
    """Delete the bot's fix/issue-<n> branch on GitHub (used when you reject its work)."""
    if not is_bot_branch(branch_name):
        raise RuntimeError(f"Refusing to delete branch {branch_name}")
    remote_url = github_remote_url(github_owner, github_repo)
    code, _, err = _run_git(repo_path, [*_auth_args(token), "push", remote_url, "--delete", branch_name])
    if code != 0 and "remote ref does not exist" not in err:
        raise RuntimeError(f"Could not delete the branch on GitHub: {_redact(err, token)}")


def prune_unreachable(repo_path: str) -> None:
    """Free the commits of deleted bot branches right away: expire unreachable reflog
    entries, then drop loose objects nothing points to. Local only (never the remote),
    much faster than `git gc`. Call it under the repo's git lock."""
    if not Path(repo_path, ".git").exists():
        return
    try:
        _run_git(repo_path, ["reflog", "expire", "--expire-unreachable=now", "--all"])
        _run_git(repo_path, ["prune", "--expire=now"])
    except (OSError, subprocess.SubprocessError):
        pass


def changed_paths(repo_path: str) -> list[str]:
    """Every path the working tree changed, added, deleted or renamed (both sides of
    a rename), untracked files included, relative to the repo root."""
    # Not _run_git: its .strip() would eat the leading space of " M path".
    out = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=repo_path, capture_output=True, text=True, timeout=120, check=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    ).stdout
    paths: list[str] = []
    entries = out.split("\0")
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        paths.append(path)
        if "R" in code or "C" in code:  # -z puts the rename's source in the next entry
            if i < len(entries) and entries[i]:
                paths.append(entries[i])
            i += 1
    return sorted(set(paths))


def reset_worktree(repo_path: str) -> None:
    """Throw away uncommitted changes, keeping the current branch and its commits."""
    _run_git(repo_path, ["reset", "--hard"])
    _run_git(repo_path, ["clean", "-fd"])


def short_sha(repo_path: str, ref: str = "HEAD") -> str:
    _, out, _ = _run_git(repo_path, ["rev-parse", "--short", ref])
    return out
