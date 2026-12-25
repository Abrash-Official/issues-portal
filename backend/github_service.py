import asyncio
import base64
import os
import re
from pathlib import Path
import httpx

GITHUB_API = "https://api.github.com"


def parse_repo_url(raw: str) -> tuple[str, str]:
    cleaned = raw.strip().rstrip("/")
    cleaned = re.sub(r"\.git$", "", cleaned)
    m = re.match(r"^(?:https?://github\.com/|git@github\.com:)?([^/\s]+)/([^/\s]+)$", cleaned)
    if not m:
        raise ValueError("Invalid GitHub repository link. Use https://github.com/owner/repo or owner/repo")
    return m.group(1), m.group(2)


def _headers(token: str) -> dict[str, str]:
    h = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "issue-bot/1.0",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


async def verify_token(token: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(f"{GITHUB_API}/user", headers=_headers(token))
        if resp.status_code != 200:
            raise ValueError(f"GitHub auth failed ({resp.status_code}): {resp.text[:200]}")
        data = resp.json()
        return {
            "login": data.get("login", ""),
            "name": data.get("name") or data.get("login", ""),
            "avatar_url": data.get("avatar_url", ""),
        }


async def fetch_repo_meta(owner: str, repo: str, token: str) -> dict:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(f"{GITHUB_API}/repos/{owner}/{repo}", headers=_headers(token))
        if resp.status_code != 200:
            raise ValueError(f"Cannot access {owner}/{repo} ({resp.status_code}): {resp.text[:200]}")
        data = resp.json()
        return {
            "default_branch": data.get("default_branch", "master"),
            "private": bool(data.get("private", False)),
            "html_url": data.get("html_url", f"https://github.com/{owner}/{repo}"),
            "clone_url": data.get("clone_url", f"https://github.com/{owner}/{repo}.git"),
        }


async def fetch_open_issues(owner: str, repo: str, token: str) -> list[dict]:
    issues: list[dict] = []
    page = 1
    async with httpx.AsyncClient(timeout=25) as client:
        while page <= 10:
            resp = await client.get(
                f"{GITHUB_API}/repos/{owner}/{repo}/issues",
                headers=_headers(token),
                params={"state": "open", "per_page": 100, "page": page},
            )
            if resp.status_code != 200:
                raise ValueError(f"Failed fetching issues ({resp.status_code}): {resp.text[:200]}")
            batch = resp.json()
            if not batch:
                break
            for item in batch:
                if "pull_request" not in item:
                    issues.append(item)
            if len(batch) < 100:
                break
            page += 1
    return issues


async def check_issue_activity(
    owner: str, repo: str, token: str, etag: str | None
) -> tuple[bool, str | None]:
    """Cheap "did anything change?" check for a repository's issues and PRs.

    Asks for the single most recently updated issue/PR. Any edit, comment, label,
    assignment, close or new PR moves something to the top and changes the ETag.
    A 304 Not Modified reply does not count against GitHub's rate limit, so this
    can run every couple of seconds. Returns (changed, new_etag).
    """
    headers = _headers(token)
    if etag:
        headers["If-None-Match"] = etag
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/issues",
            headers=headers,
            params={"state": "all", "sort": "updated", "direction": "desc", "per_page": 1},
        )
    if resp.status_code == 304:
        return False, etag
    if resp.status_code != 200:
        raise ValueError(f"Activity check failed ({resp.status_code})")
    return True, resp.headers.get("etag") or etag


LINKED_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issues(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        closedByPullRequestsReferences(first: 10, includeClosedPrs: true) {
          nodes { number title url state isDraft author { login } }
        }
      }
    }
  }
}
"""


async def fetch_linked_prs(owner: str, repo: str, token: str) -> dict[int, list[dict]] | None:
    """Pull requests linked to each open issue (the PRs GitHub shows in the
    issue's "Development" section, e.g. via "Fixes #123" or a manual link).

    Returns {issue_number: [pr, ...]} where pr["state"] is OPEN, MERGED or CLOSED,
    or None if GitHub could not be queried (callers then keep what they knew).
    """
    result: dict[int, list[dict]] = {}
    cursor = None
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            for _ in range(10):
                resp = await client.post(
                    f"{GITHUB_API}/graphql",
                    headers=_headers(token),
                    json={
                        "query": LINKED_PRS_QUERY,
                        "variables": {"owner": owner, "name": repo, "cursor": cursor},
                    },
                )
                if resp.status_code != 200:
                    return None
                payload = resp.json()
                if payload.get("errors"):
                    return None
                issues = ((payload.get("data") or {}).get("repository") or {}).get("issues") or {}
                for node in issues.get("nodes") or []:
                    prs = []
                    for pr in (node.get("closedByPullRequestsReferences") or {}).get("nodes") or []:
                        if not pr:
                            continue
                        prs.append(
                            {
                                "number": pr.get("number"),
                                "title": pr.get("title") or "",
                                "url": pr.get("url") or "",
                                "state": pr.get("state") or "OPEN",
                                "draft": bool(pr.get("isDraft")),
                                "author": (pr.get("author") or {}).get("login", ""),
                            }
                        )
                    if prs:
                        result[int(node["number"])] = prs
                page = issues.get("pageInfo") or {}
                if not page.get("hasNextPage"):
                    break
                cursor = page.get("endCursor")
    except httpx.HTTPError:
        return None
    return result


async def fetch_issue_comments(owner: str, repo: str, issue_number: int, token: str) -> list[dict]:
    """Comments with both the Markdown source (for the AI prompt) and GitHub's own
    rendered HTML (for the dashboard: private image links come back signed)."""
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/issues/{issue_number}/comments",
            headers={**_headers(token), "Accept": "application/vnd.github.full+json"},
            params={"per_page": 50},
        )
        if resp.status_code != 200:
            return []
        return [
            {
                "id": c.get("id"),
                "author": (c.get("user") or {}).get("login", ""),
                "avatar_url": (c.get("user") or {}).get("avatar_url", ""),
                "body": c.get("body") or "",
                "body_html": c.get("body_html") or "",
                "created_at": c.get("created_at", ""),
            }
            for c in resp.json()
        ]


async def fetch_issue_body_html(owner: str, repo: str, issue_number: int, token: str) -> str:
    """The issue description rendered by GitHub. Images uploaded to a private repo
    (github.com/user-attachments/...) only load through the short-lived signed links
    GitHub puts in this HTML, so the dashboard shows this instead of the raw text."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(
                f"{GITHUB_API}/repos/{owner}/{repo}/issues/{issue_number}",
                headers={**_headers(token), "Accept": "application/vnd.github.html+json"},
            )
        if resp.status_code != 200:
            return ""
        return resp.json().get("body_html") or ""
    except httpx.HTTPError:
        return ""


def _git_auth_args(token: str) -> list[str]:
    if not token:
        return []
    b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraheader=AUTHORIZATION: basic {b64}"]


async def _run_git(args: list[str], cwd: Path | None = None) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def _ensure_local_exclude(repo_path: Path) -> None:
    exclude = repo_path / ".git" / "info" / "exclude"
    if not exclude.exists():
        return
    content = exclude.read_text(errors="replace")
    if "CLAUDE.md" not in content:
        with exclude.open("a") as f:
            f.write("\nCLAUDE.md\n")


async def clone_or_fetch_repo(
    owner: str, repo: str, local_path: Path, default_branch: str, token: str
) -> None:
    clone_url = f"https://github.com/{owner}/{repo}.git"
    auth = _git_auth_args(token)
    if not (local_path / ".git").exists():
        local_path.parent.mkdir(parents=True, exist_ok=True)
        code, _, err = await _run_git(auth + ["clone", clone_url, str(local_path)])
        if code != 0:
            raise RuntimeError(f"git clone failed: {err.strip()}")
        _ensure_local_exclude(local_path)
    else:
        code, _, err = await _run_git(
            auth + ["fetch", "origin", default_branch], cwd=local_path
        )
        if code != 0:
            raise RuntimeError(f"git fetch failed: {err.strip()}")
        _ensure_local_exclude(local_path)


# Record / field separators for `git log`: commit bodies can contain anything except
# these control characters, so multi-line bodies never leak into the file list.
_REC, _FIELD, _FILES = "\x1e", "\x1f", "\x1d"
INITIAL_COMMIT_LIMIT = 1000


def parse_git_log(out: str) -> list[dict]:
    """Parse `git log --pretty=format:%x1e%H%x1f%s%x1f%b%x1d --name-only` output."""
    commits = []
    for record in out.split(_REC):
        if not record.strip():
            continue
        header, _, files_part = record.partition(_FILES)
        fields = header.split(_FIELD)
        sha = fields[0].strip() if fields else ""
        if not sha:
            continue
        subject = fields[1].strip() if len(fields) > 1 else ""
        body = fields[2].strip() if len(fields) > 2 else ""
        files = [ln.strip() for ln in files_part.splitlines() if ln.strip()]
        commits.append({
            "sha": sha[:12],
            "subject": subject,
            "body": body[:2000],
            "files": ", ".join(files[:40]),
        })
    return commits


async def extract_new_commits(
    local_path: Path, default_branch: str, last_sha: str | None
) -> tuple[str | None, list[dict]]:
    """Commits to index: every commit since last_sha, or the newest 1000 on the
    first sync (or if last_sha is no longer in the history, e.g. after a force push)."""
    ref = f"origin/{default_branch}"
    code, head_out, _ = await _run_git(["rev-parse", ref], cwd=local_path)
    if code != 0:
        return last_sha, []
    latest_sha = head_out.strip()
    if not latest_sha or latest_sha == last_sha:
        return latest_sha, []

    fmt = f"--pretty=format:%x1e%H%x1f%s%x1f%b%x1d"
    if last_sha:
        known, _, _ = await _run_git(["merge-base", "--is-ancestor", last_sha, ref], cwd=local_path)
        if known != 0:
            last_sha = None
    cmd = ["log", f"{last_sha}..{ref}", fmt, "--name-only"] if last_sha else \
          ["log", ref, "-n", str(INITIAL_COMMIT_LIMIT), fmt, "--name-only"]
    code, out, _ = await _run_git(cmd, cwd=local_path)
    if code != 0 or not out.strip():
        return latest_sha, []
    return latest_sha, parse_git_log(out)


MERGED_PRS_QUERY = """
query($owner: String!, $name: String!, $count: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, first: $count, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title body url mergedAt
        files(first: 40) { nodes { path } }
        closingIssuesReferences(first: 10) { nodes { number } }
      }
    }
  }
}
"""


async def fetch_merged_prs(owner: str, repo: str, token: str, count: int = 100) -> list[dict] | None:
    """The most recently merged pull requests with their changed files and the issues
    they close. None if GitHub could not be asked."""
    try:
        async with httpx.AsyncClient(timeout=40) as client:
            resp = await client.post(
                f"{GITHUB_API}/graphql",
                headers=_headers(token),
                json={"query": MERGED_PRS_QUERY, "variables": {"owner": owner, "name": repo, "count": count}},
            )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    payload = resp.json()
    if payload.get("errors"):
        return None
    nodes = ((((payload.get("data") or {}).get("repository") or {}).get("pullRequests") or {}).get("nodes")) or []
    prs = []
    for n in nodes:
        if not n:
            continue
        closes = [int(x["number"]) for x in ((n.get("closingIssuesReferences") or {}).get("nodes") or []) if x]
        prs.append({
            "number": int(n["number"]),
            "title": n.get("title") or "",
            "body": n.get("body") or "",
            "url": n.get("url") or "",
            "merged_at": n.get("mergedAt") or "",
            "files": [f["path"] for f in ((n.get("files") or {}).get("nodes") or []) if f],
            "closes": closes,
        })
    return prs


async def fetch_closed_issues(owner: str, repo: str, token: str, count: int = 100) -> list[dict] | None:
    """The most recently closed issues (pull requests filtered out)."""
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.get(
                f"{GITHUB_API}/repos/{owner}/{repo}/issues",
                headers=_headers(token),
                params={"state": "closed", "sort": "updated", "direction": "desc", "per_page": count},
            )
    except httpx.HTTPError:
        return None
    if resp.status_code != 200:
        return None
    return [
        {
            "number": int(i["number"]),
            "title": i.get("title") or "",
            "body": i.get("body") or "",
            "state_reason": i.get("state_reason") or "",
            "closed_at": i.get("closed_at") or "",
        }
        for i in resp.json()
        if "pull_request" not in i
    ]


async def fetch_user_repos(token: str) -> list[dict]:
    repos: list[dict] = []
    page = 1
    async with httpx.AsyncClient(timeout=25) as client:
        while page <= 3:
            resp = await client.get(
                f"{GITHUB_API}/user/repos",
                headers=_headers(token),
                params={
                    "per_page": 100,
                    "page": page,
                    "sort": "updated",
                    "affiliation": "owner,collaborator,organization_member",
                },
            )
            if resp.status_code != 200:
                raise ValueError(f"Failed listing repos ({resp.status_code}): {resp.text[:200]}")
            batch = resp.json()
            if not batch:
                break
            for r in batch:
                repos.append(
                    {
                        "full_name": r.get("full_name", ""),
                        "name": r.get("name", ""),
                        "html_url": r.get("html_url", ""),
                        "default_branch": r.get("default_branch", "main"),
                        "private": bool(r.get("private", False)),
                    }
                )
            if len(batch) < 100:
                break
            page += 1
    return repos
