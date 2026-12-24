"""Images given to the AI: ones you attach when queueing / rejecting, and the images
in the issue description. They are stored per issue outside the git clone (so they
never end up in a commit) and the AI CLI is given read access to that folder."""

import base64
import re
import time
from pathlib import Path

import httpx

BASE_DIR = Path(__file__).resolve().parent
ATTACH_DIR = BASE_DIR / "attachments"

MAX_IMAGES = 6
MAX_IMAGE_BYTES = 8 * 1024 * 1024
_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/gif": "gif", "image/webp": "webp"}
_DATA_URL = re.compile(r"^data:(image/[a-z+.-]+);base64,(.+)$", re.S)
_IMG_SRC = re.compile(r"<img[^>]+src=\"([^\"]+)\"", re.I)


def issue_dir(issue_row_id: int) -> Path:
    path = ATTACH_DIR / f"issue-{int(issue_row_id)}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def save_uploads(issue_row_id: int, images: list[dict]) -> list[str]:
    """images: [{"name": "...", "data": "data:image/png;base64,..."}] -> saved file paths."""
    if len(images) > MAX_IMAGES:
        raise ValueError(f"Attach at most {MAX_IMAGES} images.")
    folder = issue_dir(issue_row_id)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    saved = []
    for i, img in enumerate(images, 1):
        m = _DATA_URL.match((img or {}).get("data") or "")
        if not m or m.group(1) not in _EXT:
            raise ValueError("Only PNG, JPEG, GIF or WebP images can be attached.")
        raw = base64.b64decode(m.group(2), validate=False)
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError("An attached image is larger than 8 MB.")
        path = folder / f"note-{stamp}-{i}.{_EXT[m.group(1)]}"
        path.write_bytes(raw)
        saved.append(str(path))
    return saved


async def download_issue_images(issue_row_id: int, body_html: str, limit: int = 5) -> list[str]:
    """Download the images in the issue description. body_html comes from GitHub with
    signed links for private-repo uploads, so a plain GET works for a few minutes."""
    urls = []
    for src in _IMG_SRC.findall(body_html or ""):
        src = src.replace("&amp;", "&")
        if src.startswith("https://") and src not in urls:
            urls.append(src)
    if not urls:
        return []
    folder = issue_dir(issue_row_id)
    saved = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=True) as client:
        for i, url in enumerate(urls[:limit], 1):
            try:
                resp = await client.get(url)
                ctype = resp.headers.get("content-type", "").split(";")[0].strip()
                if resp.status_code != 200 or ctype not in _EXT or len(resp.content) > MAX_IMAGE_BYTES:
                    continue
                path = folder / f"issue-image-{i}.{_EXT[ctype]}"
                path.write_bytes(resp.content)
                saved.append(str(path))
            except httpx.HTTPError:
                continue
    return saved
