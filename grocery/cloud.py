"""Keep the SQLite database in a private GitHub repo, so a hosted copy of the app keeps its data.

Hosts like Streamlit Community Cloud wipe local files whenever the app restarts. With these set
(as Streamlit secrets or in .env), the app downloads the database when it starts and uploads it a few
seconds after every change:

    GROCERY_DATA_REPO   = "your-name/GroceryBot-data"   (a PRIVATE repo)
    GROCERY_DATA_TOKEN  = fine-grained token with Contents: read and write on that repo only
    GROCERY_DATA_BRANCH = "main"         (optional)
    GROCERY_DATA_PATH   = "grocery.db"   (optional)

If the download fails for any reason other than "no file yet", uploading is switched off so an
empty database can never overwrite your saved one.
"""
from __future__ import annotations

import base64
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import requests

from . import db

API = "https://api.github.com"
DEBOUNCE_SECONDS = 3.0

_lock = threading.RLock()
_timer: threading.Timer | None = None
_state = {"started": False, "sha": None, "blocked": None, "error": None, "last_sync": None, "pending": False}


def _cfg() -> dict | None:
    repo, token = os.getenv("GROCERY_DATA_REPO", "").strip(), os.getenv("GROCERY_DATA_TOKEN", "").strip()
    if not repo or not token:
        return None
    return {"repo": repo, "token": token, "branch": os.getenv("GROCERY_DATA_BRANCH", "main").strip() or "main",
            "path": os.getenv("GROCERY_DATA_PATH", "grocery.db").strip() or "grocery.db"}


def enabled() -> bool:
    return _cfg() is not None


def _headers(cfg, accept="application/vnd.github+json") -> dict:
    return {"Authorization": f"Bearer {cfg['token']}", "Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}


def _url(cfg) -> str:
    return f"{API}/repos/{cfg['repo']}/contents/{cfg['path']}"


def _remote_sha(cfg) -> str | None:
    """SHA of the saved database, or None if there isn't one yet. Raises on any other problem."""
    r = requests.get(_url(cfg), params={"ref": cfg["branch"]}, headers=_headers(cfg), timeout=20)
    if r.status_code == 404:
        _check_repo(cfg)  # 404 also means "no access"; make sure the repo itself is reachable
        return None
    r.raise_for_status()
    return r.json()["sha"]


def _check_repo(cfg) -> None:
    r = requests.get(f"{API}/repos/{cfg['repo']}", headers=_headers(cfg), timeout=20)
    if r.status_code == 404:
        raise RuntimeError(f"Can't see the repo {cfg['repo']}. Check GROCERY_DATA_REPO and that the token "
                           "has access to it.")
    r.raise_for_status()


def _download(cfg) -> bytes:
    r = requests.get(_url(cfg), params={"ref": cfg["branch"]}, headers=_headers(cfg, "application/vnd.github.raw+json"),
                     timeout=60)
    r.raise_for_status()
    return r.content


def _write_local(data: bytes) -> None:
    path = Path(db.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".download")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _snapshot() -> bytes:
    """A consistent copy of the database file, even if another session is writing."""
    fd, tmp = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        src, dst = sqlite3.connect(db.DB_PATH), sqlite3.connect(tmp)
        with dst:
            src.backup(dst)
        src.close()
        dst.close()
        return Path(tmp).read_bytes()
    finally:
        os.remove(tmp)


def _fail(msg: str) -> None:
    _state["error"] = msg


# ---------------------------------------------------------------- public
def start() -> None:
    """Download the saved database once per server process. Call before db.init_db()."""
    cfg = _cfg()
    if not cfg:
        return
    with _lock:
        if _state["started"]:
            return
        _state["started"] = True
        try:
            sha = _remote_sha(cfg)
            if sha:
                _write_local(_download(cfg))
            _state.update(sha=sha, blocked=None, error=None, last_sync=time.time())
        except (requests.RequestException, RuntimeError, KeyError, ValueError) as e:
            _state["blocked"] = f"Couldn't load your saved data from GitHub: {e}"
        db.on_write.append(schedule_upload)


def refresh() -> None:
    """Pick up changes saved by another copy of the app (e.g. your PC). Call once per browser session."""
    cfg = _cfg()
    if not cfg or _state["blocked"]:
        return
    with _lock:
        if _state["pending"]:
            return
        try:
            sha = _remote_sha(cfg)
            if sha and sha != _state["sha"]:
                _write_local(_download(cfg))
                _state.update(sha=sha, last_sync=time.time(), error=None)
        except (requests.RequestException, RuntimeError, KeyError, ValueError, OSError) as e:
            _fail(f"Couldn't check GitHub for newer data: {e}")


def schedule_upload() -> None:
    """Upload a few seconds after the last change, so a burst of edits becomes one commit."""
    global _timer
    if not _cfg() or _state["blocked"]:
        return
    with _lock:
        _state["pending"] = True
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(DEBOUNCE_SECONDS, upload)
        _timer.daemon = True
        _timer.start()


def upload() -> bool:
    cfg = _cfg()
    if not cfg or _state["blocked"]:
        return False
    with _lock:
        try:
            body = {"message": "Update grocery data", "branch": cfg["branch"],
                    "content": base64.b64encode(_snapshot()).decode()}
            for attempt in range(2):
                if _state["sha"]:
                    body["sha"] = _state["sha"]
                r = requests.put(_url(cfg), json=body, headers=_headers(cfg), timeout=60)
                if r.status_code in (409, 422) and attempt == 0:
                    # Someone else saved in between; last save wins (it's one person's list).
                    _state["sha"] = _remote_sha(cfg)
                    continue
                r.raise_for_status()
                _state.update(sha=r.json()["content"]["sha"], last_sync=time.time(), error=None, pending=False)
                return True
        except (requests.RequestException, RuntimeError, KeyError, ValueError, OSError) as e:
            _fail(f"Couldn't save to GitHub: {e}")
        return False


def fetch(path: str) -> bytes | None:
    """Another file from the private data repo (e.g. a coupon list), or None if it isn't there."""
    cfg = _cfg()
    if not cfg:
        return None
    r = requests.get(f"{API}/repos/{cfg['repo']}/contents/{path}", params={"ref": cfg["branch"]},
                     headers=_headers(cfg, "application/vnd.github.raw+json"), timeout=20)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.content


def status() -> dict:
    return {"enabled": enabled(), **_state}
