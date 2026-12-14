"""Multi-user Direct Social Publisher for the FCA marketing app.

Each authenticated app user receives an isolated publisher workspace. The app's existing
login supplies auth_user_row["id"] as the tenant key. Social OAuth tokens are encrypted at
rest; connected accounts, media assets, publishing jobs and history are scoped to that key.
The developer's Meta/LinkedIn OAuth app credentials and Cloudinary credentials are server
secrets and are never editable by ordinary users.

Supported integrations: Instagram Professional accounts linked to Facebook Pages,
Facebook Pages, and LinkedIn member profiles. Users connect through official OAuth pages;
the app never asks for social-network passwords. Existing app-level fallback access tokens
are deliberately disabled so one user's credentials can never be shared with another.

Post Studio bridge: imports rendered images/carousel slides or an already-built MP4 from the
existing AI Studio, uploads them to Cloudinary under the current user's folder, and fills
the publisher composer with the Studio caption and suggested format.

Storage/scheduler note: when the app's DATABASE_URL is configured, publisher accounts,
media metadata and jobs are stored in the same PostgreSQL database as app authentication.
Local development falls back to SQLite (or an explicit configure(db_path=...)). The worker
claims jobs globally, then loads the social token belonging to that job's owner. Set a
stable APP_ENCRYPTION_KEY in production so OAuth tokens remain decryptable across restarts.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import threading
from contextvars import ContextVar
from contextlib import contextmanager
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import requests

try:
    import streamlit as st
except Exception:  # allows --worker mode without streamlit installed
    st = None  # type: ignore

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------
FORMATS = ["Post", "Reel", "Carousel", "Story"]
PLATFORMS = ["Instagram", "Facebook Page", "LinkedIn"]
VIDEO_EXT = (".mp4", ".mov", ".m4v")
MAX_ATTEMPTS = 3
RETRY_DELAY_MIN = 5
POLL_SECONDS = 10
MAX_VIDEO_BYTES = 500 * 1024 * 1024  # LinkedIn path downloads video into memory
MAX_CLOUDINARY_UPLOAD_BYTES = 100_000_000
_OWNER_CONTEXT: ContextVar[str | None] = ContextVar("social_publisher_owner", default=None)


def set_current_owner(owner_id: str | int) -> None:
    """Set the tenant owner for the current Streamlit script context / API call."""
    value = str(owner_id).strip()
    if not value:
        raise ValueError("A non-empty authenticated user ID is required.")
    _OWNER_CONTEXT.set(value)


def _current_owner(owner_id: str | int | None = None) -> str:
    """Resolve an explicit owner or the authenticated owner's context value."""
    value = str(owner_id).strip() if owner_id is not None else _OWNER_CONTEXT.get()
    if not value:
        raise RuntimeError(
            "Publisher owner is missing. Render this module after require_login(), "
            "or pass the authenticated user's ID as owner_id."
        )
    return str(value)

# --------------------------------------------------------------------------------------
# Time helpers (everything stored in UTC, ISO-8601)
# --------------------------------------------------------------------------------------
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def fmt_local(s: str | None, tz: str) -> str:
    dt = parse_iso(s)
    return dt.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M:%S %Z") if dt else ""


# --------------------------------------------------------------------------------------
# Secrets (works inside Streamlit, in a background thread, and in --worker mode)
# --------------------------------------------------------------------------------------
_SECRETS_CACHE: dict[str, Any] = {}
_DB_PATH_OVERRIDE: str | None = None
_SECRETS_FILE_OVERRIDE: str | None = None


def configure(secrets: dict[str, Any] | None = None, db_path: str | None = None,
             secrets_file: str | None = None) -> None:
    """Optional. Override server secrets, force a local SQLite path, or set a secrets file."""
    global _DB_PATH_OVERRIDE, _SECRETS_FILE_OVERRIDE
    _SECRETS_CACHE.clear()
    if secrets:
        _SECRETS_CACHE.update(secrets)
    if db_path:
        _DB_PATH_OVERRIDE = db_path
    if secrets_file:
        _SECRETS_FILE_OVERRIDE = secrets_file


def _secrets_path() -> Path:
    return Path(_SECRETS_FILE_OVERRIDE or ".streamlit/secrets.toml")


def _load_secrets() -> dict[str, Any]:
    if _SECRETS_CACHE.get("_loaded"):
        return _SECRETS_CACHE
    overrides = dict(_SECRETS_CACHE)
    data: dict[str, Any] = {}
    try:
        if st is not None and hasattr(st, "secrets"):
            data.update(dict(st.secrets))
    except Exception:
        pass
    if not data:
        p = _secrets_path()
        if p.exists():
            import tomllib
            data.update(tomllib.loads(p.read_text(encoding="utf-8")))
    data.update(overrides)
    for k, v in os.environ.items():  # explicit environment variables take precedence
        if k.isupper():
            data[k] = v
    _SECRETS_CACHE.update(data)
    _SECRETS_CACHE["_loaded"] = True
    return _SECRETS_CACHE


def _cfg(name: str) -> str:
    """Read a server-managed setting only; public users cannot replace app credentials."""
    value = _load_secrets().get(name, "")
    return str(value) if value else ""


def _required_secret(name: str) -> str:
    value = _cfg(name)
    if not value:
        raise RuntimeError(
            f"Missing {name}. The platform operator must add it to deployment secrets "
            "or the server environment; end users cannot configure developer credentials."
        )
    return value


# --------------------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------------------
def _http_error(response: requests.Response) -> None:
    if response.ok:
        return
    try:
        body: Any = response.json()
    except Exception:
        body = response.text[:1500]
    raise RuntimeError(f"HTTP {response.status_code}: {body}")


def _meta_version() -> str:
    return str(_load_secrets().get("META_GRAPH_VERSION", "v27.0"))


def _meta_call(method: str, path: str, token: str, data: dict[str, Any] | None = None,
               timeout: int = 120) -> dict[str, Any]:
    url = f"https://graph.facebook.com/{_meta_version()}/{path.lstrip('/')}"
    payload = dict(data or {})
    payload["access_token"] = token
    if method == "GET":
        r = requests.get(url, params=payload, timeout=timeout)
    else:
        r = requests.post(url, data=payload, timeout=timeout)
    _http_error(r)
    result = r.json()
    if "error" in result:
        raise RuntimeError(result["error"].get("message", str(result["error"])))
    return result


def _meta_post(path: str, token: str, data: dict[str, Any]) -> dict[str, Any]:
    return _meta_call("POST", path, token, data)


def _meta_get(path: str, token: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return _meta_call("GET", path, token, params, timeout=30)


def is_video_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(VIDEO_EXT)


def media_item(url: str, kind: str | None = None) -> dict[str, str]:
    return {"url": url, "type": kind or ("video" if is_video_url(url) else "image")}


def _is_our_cloudinary_url(url: str) -> bool:
    parsed = urlparse(str(url))
    cloud_name = str(_load_secrets().get("CLOUDINARY_CLOUD_NAME", "")).strip()
    return bool(
        parsed.scheme == "https"
        and parsed.hostname == "res.cloudinary.com"
        and parsed.username is None
        and parsed.password is None
        and parsed.port in (None, 443)
        and cloud_name
        and parsed.path.startswith(f"/{cloud_name}/")
    )


# --------------------------------------------------------------------------------------
# Validation (shared by UI and scheduler)
# --------------------------------------------------------------------------------------
def validate_job(platform: str, fmt: str, media: list[dict[str, str]], caption: str) -> None:
    n = len(media)
    videos = sum(m["type"] == "video" for m in media)
    if n == 0:
        raise ValueError("Add at least one media URL.")
    if not all(m["url"].startswith("https://") for m in media):
        raise ValueError("Every media URL must start with https://")
    if platform == "LinkedIn" and not all(_is_our_cloudinary_url(m["url"]) for m in media):
        raise ValueError(
            "For LinkedIn, upload media to this app's Cloudinary Media Library first. "
            "Direct external URLs are not fetched by the server."
        )

    if fmt in ("Post", "Reel", "Story") and n != 1:
        raise ValueError(f"{fmt} needs exactly 1 media item.")
    if fmt == "Reel" and videos != 1:
        raise ValueError("Reel needs exactly 1 video (not an image).")
    if fmt == "Carousel":
        if not 2 <= n <= (20 if platform == "LinkedIn" else 10):
            raise ValueError(f"{platform} carousel needs 2-{20 if platform == 'LinkedIn' else 10} items.")
        if platform != "Instagram" and videos:
            raise ValueError(f"{platform} carousels support images only.")

    if platform == "LinkedIn" and fmt == "Story":
        raise ValueError("LinkedIn has no Stories API.")
    if fmt != "Story" and not caption.strip():
        raise ValueError("Enter a caption / post text.")


# --------------------------------------------------------------------------------------
# Instagram
# --------------------------------------------------------------------------------------
def _ig_wait(container_id: str, token: str, timeout_s: int) -> None:
    deadline = time.time() + timeout_s
    status = ""
    while time.time() < deadline:
        info = _meta_get(container_id, token, {"fields": "status_code,status"})
        status = str(info.get("status_code", ""))
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram media processing failed: {info}")
        time.sleep(5)
    raise RuntimeError(f"Instagram media not ready after {timeout_s}s (status={status}).")


def publish_instagram(fmt: str, media: list[dict[str, str]], caption: str,
                      owner_id: str | int | None = None) -> dict[str, Any]:
    acct = get_account("Instagram", owner_id=owner_id)
    if not acct:
        raise RuntimeError("Connect your own Instagram Professional account before publishing.")
    token, ig = acct["access_token"], acct["extra"]["ig_user_id"]
    has_video = any(m["type"] == "video" for m in media)
    wait = 600 if has_video else 90

    if fmt in ("Post", "Reel"):
        m = media[0]
        if fmt == "Reel" or m["type"] == "video":
            # A video Post is published as a Reel too (that's how Instagram's own API
            # works), but an explicit "Reel" selection always goes this path, even if
            # validate_job somehow let a non-video through — guarded above already.
            data = {"media_type": "REELS", "video_url": m["url"], "caption": caption,
                    "share_to_feed": "true"}
        else:
            data = {"image_url": m["url"], "caption": caption}
        container_id = str(_meta_post(f"{ig}/media", token, data)["id"])

    elif fmt == "Story":
        m = media[0]
        key = "video_url" if m["type"] == "video" else "image_url"
        container_id = str(_meta_post(f"{ig}/media", token,
                                      {"media_type": "STORIES", key: m["url"]})["id"])

    else:  # Carousel
        children: list[str] = []
        for m in media:
            if m["type"] == "video":
                d = {"media_type": "VIDEO", "video_url": m["url"], "is_carousel_item": "true"}
            else:
                d = {"image_url": m["url"], "is_carousel_item": "true"}
            children.append(str(_meta_post(f"{ig}/media", token, d)["id"]))
        for cid in children:
            _ig_wait(cid, token, wait)
        container_id = str(_meta_post(f"{ig}/media", token, {
            "media_type": "CAROUSEL", "children": ",".join(children), "caption": caption,
        })["id"])

    _ig_wait(container_id, token, wait)
    return _meta_post(f"{ig}/media_publish", token, {"creation_id": container_id})


# --------------------------------------------------------------------------------------
# Facebook Page
# --------------------------------------------------------------------------------------
def _fb_video_story(page_id: str, token: str, video_url: str) -> dict[str, Any]:
    start = _meta_post(f"{page_id}/video_stories", token, {"upload_phase": "start"})
    video_id, upload_url = str(start["video_id"]), start["upload_url"]
    up = requests.post(upload_url, headers={"Authorization": f"OAuth {token}",
                                            "file_url": video_url}, timeout=300)
    _http_error(up)
    return _meta_post(f"{page_id}/video_stories", token,
                      {"upload_phase": "finish", "video_id": video_id})


def _fb_publish_reel(page_id: str, token: str, video_url: str, caption: str) -> dict[str, Any]:
    """Facebook Page Reels use their own endpoint (/video_reels), separate from a
    regular video Post (/videos) — see Meta's Reels Publishing API docs."""
    start = _meta_post(f"{page_id}/video_reels", token, {"upload_phase": "start"})
    video_id, upload_url = str(start["video_id"]), start["upload_url"]
    up = requests.post(upload_url, headers={"Authorization": f"OAuth {token}",
                                            "file_url": video_url}, timeout=300)
    _http_error(up)
    return _meta_post(f"{page_id}/video_reels", token, {
        "upload_phase": "finish", "video_id": video_id,
        "video_state": "PUBLISHED", "description": caption,
    })


def publish_facebook_page(fmt: str, media: list[dict[str, str]], caption: str,
                          owner_id: str | int | None = None) -> dict[str, Any]:
    acct = get_account("Facebook Page", owner_id=owner_id)
    if not acct:
        raise RuntimeError("Connect your own Facebook Page before publishing.")
    token, page = acct["access_token"], acct["extra"]["page_id"]

    if fmt == "Reel":
        m = media[0]  # validate_job already guarantees this is a single video
        return _fb_publish_reel(page, token, m["url"], caption)

    if fmt == "Post":
        m = media[0]
        if m["type"] == "video":
            return _meta_post(f"{page}/videos", token,
                              {"file_url": m["url"], "description": caption})
        return _meta_post(f"{page}/photos", token, {"url": m["url"], "caption": caption})

    if fmt == "Story":
        m = media[0]
        if m["type"] == "video":
            return _fb_video_story(page, token, m["url"])
        photo = _meta_post(f"{page}/photos", token, {"url": m["url"], "published": "false"})
        return _meta_post(f"{page}/photo_stories", token, {"photo_id": str(photo["id"])})

    photo_ids = [str(_meta_post(f"{page}/photos", token,
                                {"url": m["url"], "published": "false"})["id"]) for m in media]
    data: dict[str, Any] = {"message": caption}
    for i, pid in enumerate(photo_ids):
        data[f"attached_media[{i}]"] = json.dumps({"media_fbid": pid})
    return _meta_post(f"{page}/feed", token, data)


# --------------------------------------------------------------------------------------
# LinkedIn
# --------------------------------------------------------------------------------------
def _li_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "LinkedIn-Version": str(_load_secrets().get("LINKEDIN_VERSION", "202611")),
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


def _download(url: str, max_bytes: int) -> tuple[bytes, str]:
    """Fetch media for LinkedIn without turning the server into a generic URL fetcher.

    LinkedIn's upload flow requires our server to download media first. In a public,
    multi-user app, arbitrary user-supplied URLs could otherwise become an SSRF vector.
    Require this app's Cloudinary delivery host; users can upload media through the
    Media Library or import it from Post Studio before publishing to LinkedIn.
    """
    if not _is_our_cloudinary_url(url):
        raise ValueError(
            "For LinkedIn publishing, upload the media to this app's Cloudinary Media "
            "Library first. Direct external URLs are not fetched by the server."
        )

    with requests.get(url, timeout=120, stream=True, allow_redirects=False) as r:
        _http_error(r)
        ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
        buf = bytearray()
        for chunk in r.iter_content(1024 * 1024):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise RuntimeError(f"Media too large (> {max_bytes // 1048576} MB).")
    return bytes(buf), ctype


def _li_upload_image(token: str, author: str, url: str) -> str:
    content, ctype = _download(url, 20 * 1024 * 1024)
    if ctype not in ("image/jpeg", "image/png", "image/gif"):
        raise RuntimeError(f"LinkedIn image URL returned Content-Type {ctype!r}.")
    init = requests.post("https://api.linkedin.com/rest/images?action=initializeUpload",
                         headers=_li_headers(token),
                         json={"initializeUploadRequest": {"owner": author}}, timeout=45)
    _http_error(init)
    value = init.json().get("value", {})
    if not value.get("uploadUrl") or not value.get("image"):
        raise RuntimeError(f"LinkedIn init failed: {init.text[:800]}")
    put = requests.put(value["uploadUrl"], data=content,
                       headers={"Content-Type": ctype}, timeout=120)
    _http_error(put)
    return str(value["image"])


def _li_upload_video(token: str, author: str, url: str) -> str:
    content, _ = _download(url, MAX_VIDEO_BYTES)
    init = requests.post("https://api.linkedin.com/rest/videos?action=initializeUpload",
                         headers=_li_headers(token), timeout=60,
                         json={"initializeUploadRequest": {
                             "owner": author, "fileSizeBytes": len(content),
                             "uploadCaptions": False, "uploadThumbnail": False}})
    _http_error(init)
    value = init.json().get("value", {})
    urn, upload_token = value.get("video"), value.get("uploadToken", "")
    parts: list[str] = []
    for ins in value.get("uploadInstructions", []):
        chunk = content[int(ins["firstByte"]): int(ins["lastByte"]) + 1]
        put = requests.put(ins["uploadUrl"], data=chunk, timeout=300,
                           headers={"Content-Type": "application/octet-stream"})
        _http_error(put)
        parts.append(put.headers.get("ETag", "").strip('"'))
    fin = requests.post("https://api.linkedin.com/rest/videos?action=finalizeUpload",
                        headers=_li_headers(token), timeout=60,
                        json={"finalizeUploadRequest": {
                            "video": urn, "uploadToken": upload_token,
                            "uploadedPartIds": parts}})
    _http_error(fin)
    return str(urn)


def publish_linkedin(fmt: str, media: list[dict[str, str]], caption: str,
                     owner_id: str | int | None = None) -> dict[str, Any]:
    acct = get_account("LinkedIn", owner_id=owner_id)
    if not acct:
        raise RuntimeError("Connect your own LinkedIn profile before publishing.")
    token, author = acct["access_token"], acct["extra"]["author_urn"]

    if fmt in ("Post", "Reel"):
        # LinkedIn's API has no separate "Reel" object — a native video post is the
        # closest equivalent, so "Reel" publishes the same way a video Post does.
        m = media[0]
        urn = (_li_upload_video if m["type"] == "video" else _li_upload_image)(token, author, m["url"])
        content: dict[str, Any] = {"media": {"id": urn, "title": caption[:60] or "Post"}}
    else:  # Carousel (multiImage)
        urns = [_li_upload_image(token, author, m["url"]) for m in media]
        content = {"multiImage": {"images": [{"id": u, "altText": f"Image {i + 1}"}
                                             for i, u in enumerate(urns)]}}

    payload = {
        "author": author, "commentary": caption, "visibility": "PUBLIC",
        "distribution": {"feedDistribution": "MAIN_FEED", "targetEntities": [],
                         "thirdPartyDistributionChannels": []},
        "content": content, "lifecycleState": "PUBLISHED", "isReshareDisabledByAuthor": False,
    }
    r = requests.post("https://api.linkedin.com/rest/posts", headers=_li_headers(token),
                      json=payload, timeout=90)
    _http_error(r)
    return {"id": r.headers.get("x-restli-id", ""), "status_code": r.status_code}


def publish_now(platform: str, fmt: str, media: list[dict[str, str]], caption: str,
                owner_id: str | int | None = None) -> dict[str, Any]:
    validate_job(platform, fmt, media, caption)
    owner = _current_owner(owner_id)
    if platform == "Instagram":
        return publish_instagram(fmt, media, caption, owner_id=owner)
    if platform == "Facebook Page":
        return publish_facebook_page(fmt, media, caption, owner_id=owner)
    return publish_linkedin(fmt, media, caption, owner_id=owner)


# --------------------------------------------------------------------------------------
# Queue (PostgreSQL in the app; SQLite for local development) with timestamps
# --------------------------------------------------------------------------------------
_DB_LOCK = threading.Lock()
_WAKE = threading.Event()


def _db_path() -> str:
    return _DB_PATH_OVERRIDE or str(_load_secrets().get("SCHEDULER_DB", "social_queue.db"))


def _postgres_configured() -> bool:
    """Use PostgreSQL by default; an explicit db_path override forces local SQLite."""
    if _DB_PATH_OVERRIDE:
        return False
    try:
        from config import DATABASE_URL
        return bool(DATABASE_URL)
    except Exception:
        return False


class _PostgresConnectionAdapter:
    """Small adapter so the existing publisher SQL can use ? placeholders on PostgreSQL."""

    def __init__(self, connection: Any):
        self.connection = connection

    def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()):
        import psycopg2.extras
        cursor = self.connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cursor.execute(sql.replace("?", "%s"), params)
        return cursor


_PG_SCHEMA_LOCK = threading.Lock()
_PG_SCHEMA_READY = False


def _ensure_postgres_schema(connection: Any) -> None:
    global _PG_SCHEMA_READY
    if _PG_SCHEMA_READY:
        return
    with _PG_SCHEMA_LOCK:
        if _PG_SCHEMA_READY:
            return
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dsp_jobs (
                    id BIGSERIAL PRIMARY KEY,
                    platform TEXT NOT NULL,
                    format TEXT NOT NULL,
                    caption TEXT NOT NULL DEFAULT '',
                    media_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    scheduled_at TEXT NOT NULL,
                    started_at TEXT,
                    published_at TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_json TEXT,
                    error TEXT,
                    log TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dsp_accounts (
                    owner TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    access_token_enc TEXT NOT NULL,
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    connected_at TEXT,
                    expires_at TEXT,
                    PRIMARY KEY (owner, platform)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS dsp_media_assets (
                    asset_id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    url TEXT NOT NULL,
                    bytes BIGINT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS dsp_jobs_due_idx ON dsp_jobs(status, scheduled_at)")
            cursor.execute("CREATE INDEX IF NOT EXISTS dsp_jobs_owner_idx ON dsp_jobs(owner, scheduled_at DESC)")
            cursor.execute("CREATE INDEX IF NOT EXISTS dsp_media_owner_idx ON dsp_media_assets(owner, created_at DESC)")
        _PG_SCHEMA_READY = True


def _db() -> sqlite3.Connection:
    """Local SQLite fallback used for development/tests when DATABASE_URL is absent."""
    path = _db_path()
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS dsp_jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL, format TEXT NOT NULL, caption TEXT NOT NULL, media_json TEXT NOT NULL,
        status TEXT NOT NULL, created_at TEXT NOT NULL, scheduled_at TEXT NOT NULL,
        started_at TEXT, published_at TEXT, attempts INTEGER DEFAULT 0,
        result_json TEXT, error TEXT, log TEXT DEFAULT '', owner TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dsp_accounts(
        owner TEXT NOT NULL, platform TEXT NOT NULL,
        access_token_enc TEXT NOT NULL, extra_json TEXT DEFAULT '{}',
        connected_at TEXT, expires_at TEXT,
        PRIMARY KEY(owner, platform))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dsp_media_assets(
        asset_id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL,
        media_type TEXT NOT NULL, url TEXT NOT NULL, bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS dsp_jobs_due_idx ON dsp_jobs(status, scheduled_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS dsp_jobs_owner_idx ON dsp_jobs(owner, scheduled_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS dsp_media_owner_idx ON dsp_media_assets(owner, created_at DESC)")
    return conn


@contextmanager
def _conn():
    if _postgres_configured():
        from db import get_conn
        with get_conn() as raw_connection:
            _ensure_postgres_schema(raw_connection)
            yield _PostgresConnectionAdapter(raw_connection)
        return

    connection = _db()
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# --------------------------------------------------------------------------------------
# Each user's connected account is encrypted at rest in the application database.
# Social passwords are never collected; only platform-issued OAuth tokens are stored.
# --------------------------------------------------------------------------------------
_ACCOUNTS_LOCK = threading.Lock()


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError("Encrypting tokens needs the 'cryptography' package: "
                           "pip install cryptography") from exc
    raw = str(_load_secrets().get("APP_ENCRYPTION_KEY", "")).encode()
    if not raw:
        if _postgres_configured():
            raise RuntimeError(
                "Set APP_ENCRYPTION_KEY in deployment secrets when using PostgreSQL. "
                "The key must remain stable so saved social tokens stay readable."
            )
        # Local-only fallback: use (or create once) a random key file next to the SQLite DB.
        key_path = Path(_db_path() + ".key")
        if not key_path.exists():
            try:
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as fh:
                    fh.write(secrets.token_urlsafe(32))
            except FileExistsError:
                pass  # another thread/process created it first
        raw = key_path.read_text().strip().encode()
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw).digest()))


def save_account(platform: str, access_token: str, extra: dict[str, Any] | None = None,
                 expires_at: datetime | None = None,
                 owner_id: str | int | None = None) -> None:
    """Store one user's platform account token encrypted at rest."""
    owner = _current_owner(owner_id)
    encrypted = _fernet().encrypt(access_token.encode()).decode()
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO dsp_accounts
               (owner, platform, access_token_enc, extra_json, connected_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(owner, platform) DO UPDATE SET
               access_token_enc=excluded.access_token_enc,
               extra_json=excluded.extra_json,
               connected_at=excluded.connected_at,
               expires_at=excluded.expires_at""",
            (owner, platform, encrypted, json.dumps(extra or {}),
             iso(utcnow()), iso(expires_at) if expires_at else None),
        )


def get_account(platform: str, owner_id: str | int | None = None) -> dict[str, Any] | None:
    owner = _current_owner(owner_id)
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        row = conn.execute(
            "SELECT * FROM dsp_accounts WHERE owner=? AND platform=?",
            (owner, platform),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["access_token"] = _fernet().decrypt(d["access_token_enc"].encode()).decode()
    d["extra"] = json.loads(d.get("extra_json") or "{}")
    return d


def delete_account(platform: str, owner_id: str | int | None = None) -> None:
    owner = _current_owner(owner_id)
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        conn.execute("DELETE FROM dsp_accounts WHERE owner=? AND platform=?", (owner, platform))


def cloudinary_configured() -> bool:
    secrets = _load_secrets()
    return all(secrets.get(key) for key in (
        "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"))


def _cloudinary_signature(params: dict[str, str], api_secret: str) -> str:
    signed = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
    return hashlib.sha1(f"{signed}{api_secret}".encode("utf-8")).hexdigest()


def upload_media_asset(
    filename: str,
    content: bytes,
    content_type: str = "",
) -> dict[str, Any]:
    """Upload a supported image or video to Cloudinary and save it in the media library."""
    safe_filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    extension = Path(safe_filename).suffix.lower()
    image_types = {
        ".jpg": ("image", {"image/jpeg"}),
        ".jpeg": ("image", {"image/jpeg"}),
        ".png": ("image", {"image/png"}),
        ".gif": ("image", {"image/gif"}),
    }
    video_types = {
        ".mp4": ("video", {"video/mp4"}),
        ".mov": ("video", {"video/quicktime"}),
        ".m4v": ("video", {"video/x-m4v", "video/mp4"}),
    }
    supported = {**image_types, **video_types}
    if extension not in supported:
        raise ValueError("Choose a JPG, PNG, GIF, MP4, MOV, or M4V file.")
    if not content:
        raise ValueError("The selected media file is empty.")
    if len(content) > MAX_CLOUDINARY_UPLOAD_BYTES:
        raise ValueError("Each upload must be 100 MB or smaller.")

    media_type, expected_types = supported[extension]
    if content_type and content_type not in expected_types | {"application/octet-stream"}:
        raise ValueError(f"{safe_filename} does not match its file type.")

    secrets = _load_secrets()
    cloud_name = str(secrets.get("CLOUDINARY_CLOUD_NAME", "")).strip()
    api_key = str(secrets.get("CLOUDINARY_API_KEY", "")).strip()
    api_secret = str(secrets.get("CLOUDINARY_API_SECRET", "")).strip()
    if not cloud_name or not api_key or not api_secret:
        raise RuntimeError(
            "Media uploads need CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, "
            "and CLOUDINARY_API_SECRET in the app's deployment secrets."
        )

    owner = _current_owner()
    folder_key = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:20]
    params = {
        "asset_folder": f"social-publisher-media/users/{folder_key}",
        "timestamp": str(int(time.time())),
    }
    signature = _cloudinary_signature(params, api_secret)
    response = requests.post(
        f"https://api.cloudinary.com/v1_1/{cloud_name}/{media_type}/upload",
        data={**params, "api_key": api_key, "signature": signature},
        files={"file": (safe_filename, content, content_type or "application/octet-stream")},
        timeout=300,
    )
    _http_error(response)
    try:
        uploaded = response.json()
    except ValueError as exc:
        raise RuntimeError("Cloudinary returned an unreadable upload response.") from exc
    if uploaded.get("error"):
        raise RuntimeError(uploaded["error"].get("message", "Cloudinary upload failed."))
    asset_id = uploaded.get("asset_id")
    secure_url = uploaded.get("secure_url")
    if not asset_id or not secure_url:
        raise RuntimeError("Cloudinary's upload response did not include an asset ID and URL.")

    asset = {
        "asset_id": str(asset_id),
        "owner": owner,
        "filename": safe_filename,
        "media_type": media_type,
        "url": str(secure_url),
        "bytes": int(uploaded.get("bytes", len(content))),
        "created_at": iso(utcnow()),
    }
    with _DB_LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO dsp_media_assets
               (asset_id, owner, filename, media_type, url, bytes, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(asset_id) DO NOTHING""",
            tuple(asset[key] for key in (
                "asset_id", "owner", "filename", "media_type", "url", "bytes", "created_at")),
        )
    return asset


def list_media_assets(owner_id: str | int | None = None) -> list[dict[str, Any]]:
    """Return only the current user's media assets."""
    owner = _current_owner(owner_id)
    with _DB_LOCK, _conn() as conn:
        rows = conn.execute(
            """SELECT asset_id, owner, filename, media_type, url, bytes, created_at
               FROM dsp_media_assets WHERE owner=? ORDER BY created_at DESC, filename""",
            (owner,),
        ).fetchall()
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------------------
# OAuth "Login with ..." — the only way this module links a social account.
# Flow: Connect button -> user is sent to the platform's real login/consent page ->
# platform redirects back to OAUTH_REDIRECT_URI with a one-time ?code=&state= ->
# this app exchanges the code for an access token server-side and stores it (encrypted).
# The `state` value is a random token checked against the one we issued, which stops a
# forged redirect (CSRF) from linking an account the user never approved.
# --------------------------------------------------------------------------------------
META_OAUTH_SCOPES = ("pages_show_list,pages_read_engagement,pages_manage_posts,"
                     "instagram_basic,instagram_content_publish,business_management")
LINKEDIN_OAUTH_SCOPES = "openid profile w_member_social"


def _redirect_uri() -> str:
    return _required_secret("OAUTH_REDIRECT_URI").rstrip("/")


def new_oauth_state() -> str:
    return secrets.token_urlsafe(24)


def meta_authorize_url(state: str) -> str:
    cid = _required_secret("META_APP_ID")
    return (f"https://www.facebook.com/{_meta_version()}/dialog/oauth"
            f"?client_id={quote(cid)}&redirect_uri={quote(_redirect_uri(), safe='')}"
            f"&state={quote(state)}&scope={quote(META_OAUTH_SCOPES)}&response_type=code")


def linkedin_authorize_url(state: str) -> str:
    cid = _required_secret("LINKEDIN_CLIENT_ID")
    return ("https://www.linkedin.com/oauth/v2/authorization?response_type=code"
            f"&client_id={quote(cid)}&redirect_uri={quote(_redirect_uri(), safe='')}"
            f"&state={quote(state)}&scope={quote(LINKEDIN_OAUTH_SCOPES)}")


def complete_meta_login(code: str) -> dict[str, Any]:
    """Exchanges the auth code for a long-lived user token and lists the user's Pages.
    Returns {"pages": [...]} — the caller (UI) lets the user pick one, then calls
    connect_meta_page(). Raises if the account has no Pages the user administers."""
    cid = _required_secret("META_APP_ID")
    secret = _required_secret("META_APP_SECRET")
    short = _meta_get("oauth/access_token", "", {
        "client_id": cid, "client_secret": secret,
        "redirect_uri": _redirect_uri(), "code": code})["access_token"]
    long_lived = _meta_get("oauth/access_token", "", {
        "grant_type": "fb_exchange_token", "client_id": cid,
        "client_secret": secret, "fb_exchange_token": short})
    user_token = long_lived["access_token"]
    pages = _meta_get("me/accounts", user_token,
                      {"fields": "id,name,access_token,instagram_business_account{id,username}"})
    data = pages.get("data", [])
    if not data:
        raise RuntimeError("No Facebook Pages found. You must be an admin of at least one "
                           "Facebook Page (free to create) to connect and post.")
    return {"pages": data}


def connect_meta_page(page: dict[str, Any], owner_id: str | int | None = None) -> str:
    """Stores the chosen Page and linked Instagram account for the current app user."""
    expires_at = utcnow() + timedelta(days=59)  # Meta page tokens from a long-lived user
                                                 # token don't expire, but we re-check yearly
    save_account("Facebook Page", page["access_token"],
                {"page_id": page["id"], "page_name": page["name"]}, expires_at,
                owner_id=owner_id)
    msg = f'Connected Facebook Page "{page["name"]}".'
    ig = page.get("instagram_business_account")
    if ig:
        save_account("Instagram", page["access_token"],
                    {"ig_user_id": ig["id"], "username": ig.get("username", "")}, expires_at,
                    owner_id=owner_id)
        msg += f' Linked Instagram @{ig.get("username", ig["id"])}.'
    else:
        msg += " (No Instagram Professional account linked to this Page.)"
    return msg


def complete_linkedin_login(code: str, owner_id: str | int | None = None) -> str:
    cid = _required_secret("LINKEDIN_CLIENT_ID")
    secret = _required_secret("LINKEDIN_CLIENT_SECRET")
    r = requests.post("https://www.linkedin.com/oauth/v2/accessToken", timeout=30,
                      data={"grant_type": "authorization_code", "code": code,
                            "redirect_uri": _redirect_uri(), "client_id": cid,
                            "client_secret": secret})
    _http_error(r)
    body = r.json()
    token = body["access_token"]
    expires_at = utcnow() + timedelta(seconds=int(body.get("expires_in", 60 * 24 * 3600)))
    me = requests.get("https://api.linkedin.com/v2/userinfo",
                      headers={"Authorization": f"Bearer {token}"}, timeout=30)
    _http_error(me)
    info = me.json()
    author = f"urn:li:person:{info['sub']}"
    save_account("LinkedIn", token, {"author_urn": author, "name": info.get("name", "")},
                expires_at, owner_id=owner_id)
    return f'Connected LinkedIn as {info.get("name", author)}.'


# --------------------------------------------------------------------------------------
# Optional low-level token-verification helpers. The public UI intentionally uses OAuth
# buttons only; end users never paste platform or developer credentials into the app.
# --------------------------------------------------------------------------------------
def discover_meta_pages(token: str) -> list[dict[str, Any]]:
    """Accepts a Facebook USER token (returns all Pages you admin) or a PAGE token (returns
    that Page). Each result has id, name, access_token and instagram_business_account."""
    cid, secret = _cfg("META_APP_ID"), _cfg("META_APP_SECRET")
    if cid and secret:  # upgrade a short-lived token to a long-lived one when we can
        try:
            token = _meta_get("oauth/access_token", "", {
                "grant_type": "fb_exchange_token", "client_id": cid,
                "client_secret": secret, "fb_exchange_token": token})["access_token"]
        except Exception:
            pass
    fields = "id,name,access_token,instagram_business_account{id,username}"
    try:
        pages = _meta_get("me/accounts", token, {"fields": fields}).get("data", [])
    except RuntimeError:
        pages = []
    if pages:
        return pages
    # Not a user token with Pages. A Page token can read the Instagram field on "me";
    # a plain user node rejects that field, which tells the two apart.
    try:
        me = _meta_get("me", token, {"fields": "id,name,instagram_business_account{id,username}"})
    except RuntimeError as exc:
        raise RuntimeError("That token has no Facebook Pages (or is invalid/expired). Use a "
                           "token with pages_show_list from an admin of a Page, or a Page "
                           "access token.") from exc
    return [{"id": me["id"], "name": me.get("name", me["id"]), "access_token": token,
             "instagram_business_account": me.get("instagram_business_account")}]


def connect_linkedin_token(token: str, author_urn: str = "") -> str:
    """Verify a pasted LinkedIn token and save it. The author URN is detected from the
    token's profile unless one is supplied (e.g. urn:li:organization:123)."""
    urn, name = author_urn.strip(), ""
    try:
        me = requests.get("https://api.linkedin.com/v2/userinfo",
                          headers={"Authorization": f"Bearer {token}"}, timeout=30)
        _http_error(me)
        info = me.json()
        name = info.get("name", "")
        urn = urn or f"urn:li:person:{info['sub']}"
    except Exception as exc:
        if not urn:
            raise RuntimeError("Couldn't read your LinkedIn profile with this token. Make sure "
                               "it has the openid and profile scopes, or enter the Author URN "
                               f"yourself. ({exc})") from exc
    if not urn.startswith(("urn:li:person:", "urn:li:organization:")):
        raise ValueError("Author URN must start with urn:li:person: or urn:li:organization:")
    save_account("LinkedIn", token, {"author_urn": urn, "name": name or urn})
    return f"Connected LinkedIn as {name or urn}."


# --------------------------------------------------------------------------------------
# "Open on <platform>" — best-effort deep link to the platform's own site for a given
# format, used once the user is already connected (so the browser is already logged in
# as them there, via that platform's normal session cookie — not via anything this app
# controls). There is no official, stable way for a third-party app to open Instagram's
# or Facebook's native Reel/Post/Carousel composer pre-filled with specific media, so
# this links to the correct starting surface and tells the user which button to press
# next. OPEN_URL_OVERRIDES can replace any entry (e.g. from configure()) if a platform
# later publishes a more specific URL.
# --------------------------------------------------------------------------------------
OPEN_URL_OVERRIDES: dict[tuple[str, str], str] = {}

_OPEN_INSTRUCTIONS: dict[str, dict[str, str]] = {
    "Instagram": {
        "Post": "Click **+ Create > Post**, then attach your media.",
        "Reel": "Click **+ Create > Reel**, then attach your video.",
        "Carousel": "Click **+ Create > Post**, then select multiple items to attach.",
        "Story": "Click **+ Create > Story**, then attach your media.",
    },
    "Facebook Page": {
        "Post": "Use the composer box at the top of the Page to write a post.",
        "Reel": "Click **Reels** in the Page's left menu, then **Create reel**.",
        "Carousel": "Start a post, then add multiple photos to it.",
        "Story": "Click **Add to Story** on the Page.",
    },
    "LinkedIn": {
        "Post": "The share box opens ready for text/media — attach your media and post.",
        "Reel": "The share box opens ready for a video — attach your video and post.",
        "Carousel": "The share box opens ready for images — attach multiple images (a "
                    "LinkedIn \"document\" carousel) and post.",
        "Story": "LinkedIn has no Stories composer.",
    },
}


def platform_open_url(platform: str, fmt: str) -> str:
    """Best-effort URL to open so the user can finish posting on the platform itself.
    See the module docstring and _OPEN_INSTRUCTIONS for the caveats and the exact
    in-app step the UI tells the user to take next."""
    if (platform, fmt) in OPEN_URL_OVERRIDES:
        return OPEN_URL_OVERRIDES[(platform, fmt)]
    if platform in OPEN_URL_OVERRIDES:  # a (platform, "*") style override, if ever added
        return OPEN_URL_OVERRIDES[platform]  # type: ignore[index]

    acct = get_account(_platform_for_connect(platform))
    extra = (acct or {}).get("extra", {})

    if platform == "Instagram":
        username = extra.get("username")
        return f"https://www.instagram.com/{username}/" if username else "https://www.instagram.com/"
    if platform == "Facebook Page":
        page_id = extra.get("page_id")
        return f"https://www.facebook.com/{page_id}" if page_id else "https://www.facebook.com/"

    # LinkedIn: this share-box deep link is widely used (not an officially documented
    # endpoint, but stable in practice) and opens the composer pre-set to the right tab.
    media_category = {"Reel": "VIDEO", "Carousel": "IMAGE"}.get(fmt, "NONE")
    return f"https://www.linkedin.com/feed/?shareActive=true&shareMediaCategory={media_category}"


def open_instructions(platform: str, fmt: str) -> str:
    return _OPEN_INSTRUCTIONS.get(platform, {}).get(fmt, "Attach your media and post.")


def enqueue(platform: str, fmt: str, caption: str, media: list[dict[str, str]],
           scheduled_at: datetime, owner_id: str | int | None = None) -> int:
    """Queue a job for the currently authenticated user. Returns the job id."""
    validate_job(platform, fmt, media, caption)
    owner = _current_owner(owner_id)
    with _DB_LOCK, _conn() as c:
        cur = c.execute(
            "INSERT INTO dsp_jobs(platform,format,caption,media_json,status,created_at,scheduled_at,owner)"
            " VALUES(?,?,?,?,?,?,?,?) RETURNING id",
            (platform, fmt, caption, json.dumps(media), "pending", iso(utcnow()),
             iso(scheduled_at), owner))
        job_id = int(cur.fetchone()["id"])
    _WAKE.set()
    return job_id


def list_jobs(limit: int = 200, owner_id: str | int | None = None) -> list[dict[str, Any]]:
    owner = _current_owner(owner_id)
    with _DB_LOCK, _conn() as c:
        cur = c.execute(
            "SELECT * FROM dsp_jobs WHERE owner=? ORDER BY scheduled_at DESC, id DESC LIMIT ?",
            (owner, limit),
        )
        return [dict(r) for r in cur]


def cancel_job(job_id: int, owner_id: str | int | None = None) -> None:
    owner = _current_owner(owner_id)
    with _DB_LOCK, _conn() as c:
        c.execute("UPDATE dsp_jobs SET status='cancelled' WHERE id=? AND owner=? AND status='pending'",
                  (job_id, owner))


def retry_job(job_id: int, owner_id: str | int | None = None) -> None:
    owner = _current_owner(owner_id)
    with _DB_LOCK, _conn() as c:
        c.execute(
            "UPDATE dsp_jobs SET status='pending', scheduled_at=?, attempts=0, error=NULL "
            "WHERE id=? AND owner=? AND status IN ('failed','cancelled')",
            (iso(utcnow()), job_id, owner),
        )
    _WAKE.set()


def _claim_due_job() -> dict[str, Any] | None:
    now = iso(utcnow())
    if _postgres_configured():
        # Multiple web/worker processes can safely compete for due jobs without
        # claiming the same row: SKIP LOCKED leaves jobs owned by another worker alone.
        with _DB_LOCK, _conn() as connection:
            row = connection.execute(
                "SELECT * FROM dsp_jobs WHERE status='pending' AND scheduled_at<=? "
                "ORDER BY scheduled_at LIMIT 1 FOR UPDATE SKIP LOCKED",
                (now,),
            ).fetchone()
            if not row:
                return None
            updated = connection.execute(
                "UPDATE dsp_jobs SET status='running', started_at=?, attempts=attempts+1 "
                "WHERE id=? RETURNING *",
                (now, row["id"]),
            ).fetchone()
            return dict(updated) if updated else None

    with _DB_LOCK:
        connection = _db()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM dsp_jobs WHERE status='pending' AND scheduled_at<=? "
                "ORDER BY scheduled_at LIMIT 1", (now,)
            ).fetchone()
            if not row:
                connection.execute("COMMIT")
                return None
            connection.execute(
                "UPDATE dsp_jobs SET status='running', started_at=?, attempts=attempts+1 WHERE id=?",
                (now, row["id"]),
            )
            updated = connection.execute("SELECT * FROM dsp_jobs WHERE id=?", (row["id"],)).fetchone()
            connection.execute("COMMIT")
            return dict(updated) if updated else None
        finally:
            connection.close()


def _finish_job(job: dict[str, Any], result: dict[str, Any] | None, error: str | None) -> None:
    now = iso(utcnow())
    attempts = int(job["attempts"])  # claim step already incremented the attempt counter
    with _DB_LOCK, _conn() as c:
        if error is None:
            c.execute("UPDATE dsp_jobs SET status='published', published_at=?, result_json=?, error=NULL,"
                      " log=log||? WHERE id=? AND owner=?",
                      (now, json.dumps(result), f"[{now}] published\n", job["id"], job["owner"]))
        elif attempts < MAX_ATTEMPTS:
            nxt = iso(utcnow() + timedelta(minutes=RETRY_DELAY_MIN))
            c.execute("UPDATE dsp_jobs SET status='pending', scheduled_at=?, error=?, log=log||? WHERE id=? AND owner=?",
                      (nxt, error, f"[{now}] attempt {attempts} failed: {error}\n", job["id"], job["owner"]))
        else:
            c.execute("UPDATE dsp_jobs SET status='failed', error=?, log=log||? WHERE id=? AND owner=?",
                      (error, f"[{now}] attempt {attempts} failed (giving up): {error}\n", job["id"], job["owner"]))


def process_due_jobs() -> int:
    done = 0
    while (job := _claim_due_job()) is not None:
        try:
            result = publish_now(job["platform"], job["format"],
                                json.loads(job["media_json"]), job["caption"],
                                owner_id=job["owner"])
            _finish_job(job, result, None)
        except Exception as exc:
            _finish_job(job, None, str(exc)[:1500])
        done += 1
    return done


def _recover_interrupted() -> None:
    """Mark only very stale jobs as interrupted; avoid resetting an active worker's job."""
    stale_before = iso(utcnow() - timedelta(hours=6))
    with _DB_LOCK, _conn() as c:
        c.execute(
            "UPDATE dsp_jobs SET status='failed', error='Interrupted while running; check the "
            "platform before retrying to avoid a duplicate post.' "
            "WHERE status='running' AND started_at < ?",
            (stale_before,),
        )


def _scheduler_loop() -> None:
    while True:
        try:
            process_due_jobs()
        except Exception as exc:  # never let the thread die
            print("scheduler error:", exc, file=sys.stderr)
        _WAKE.wait(timeout=POLL_SECONDS)
        _WAKE.clear()


_SCHED_LOCK = threading.Lock()
_SCHED: threading.Thread | None = None


def start_scheduler() -> threading.Thread:
    """Idempotent: starts one shared scheduler thread per process (safe on every rerun)."""
    global _SCHED
    with _SCHED_LOCK:
        if _SCHED is not None and _SCHED.is_alive():
            return _SCHED
        _load_secrets()  # snapshot secrets on the calling (Streamlit) thread
        if _SCHED is None:
            _recover_interrupted()
        _SCHED = threading.Thread(target=_scheduler_loop, name="social-scheduler", daemon=True)
        _SCHED.start()
        return _SCHED


# --------------------------------------------------------------------------------------
# Streamlit UI (embeddable)
# --------------------------------------------------------------------------------------
def _common_timezones() -> list[str]:
    return ["UTC", "Asia/Karachi", "Asia/Dubai", "Asia/Kolkata", "Europe/London",
            "Europe/Berlin", "America/New_York", "America/Chicago",
            "America/Los_Angeles", "Australia/Sydney"]


def _queue_view(kp: str, tz_name: str, owner_id: str | int) -> None:
    owner = _current_owner(owner_id)
    jobs = list_jobs(owner_id=owner)
    if not jobs:
        st.caption("No jobs yet.")
        return
    rows = [{
        "ID": j["id"], "Platform": j["platform"], "Format": j["format"],
        "Status": j["status"], "Tries": j["attempts"],
        "Created": fmt_local(j["created_at"], tz_name),
        "Scheduled": fmt_local(j["scheduled_at"], tz_name),
        "Started": fmt_local(j["started_at"], tz_name),
        "Published": fmt_local(j["published_at"], tz_name),
        "Caption": (j["caption"] or "")[:50],
        "Error": (j["error"] or "")[:120],
    } for j in jobs]
    st.dataframe(rows, use_container_width=True, hide_index=True)

    st.markdown("**Manage a job**")
    m1, m2, m3 = st.columns([2, 1, 1])
    sel = m1.selectbox("Job", [j["id"] for j in jobs], key=f"{kp}_sel")
    m2.button("Cancel pending", key=f"{kp}_cancel", use_container_width=True,
              on_click=cancel_job, args=(int(sel), owner))
    m3.button("Retry / requeue", key=f"{kp}_retry", use_container_width=True,
              on_click=retry_job, args=(int(sel), owner))
    job = next(j for j in jobs if j["id"] == sel)
    with st.expander("Timestamped log & API result"):
        st.code(job["log"] or "(no events yet)")
        if job["result_json"]:
            st.json(json.loads(job["result_json"]))


def _platform_for_connect(label: str) -> str:
    """Maps a UI platform label to the account-table platform key used for login
    (Instagram and Facebook Page share one Meta login)."""
    return "Facebook Page" if label == "Facebook Page" else label


def _oauth_login_group(label: str) -> str:
    return "meta" if label in ("Instagram", "Facebook Page") else "linkedin"


def _external_markdown_link(label: str, url: str) -> str:
    safe_url = quote(url, safe=":/?&=._-~%+")
    return f"[{label}](<{safe_url}>)"


def is_connected(label: str) -> bool:
    """A platform is connected only when this authenticated user has its own token."""
    return get_account(_platform_for_connect(label)) is not None


def _flash(kp: str, level: str, text: str) -> None:
    st.session_state[f"{kp}_flash"] = (level, text)


def _oauth_ready(group: str) -> bool:
    """OAuth app credentials are configured by the platform operator in server secrets."""
    if not _cfg("OAUTH_REDIRECT_URI"):
        return False
    if group == "meta":
        return bool(_cfg("META_APP_ID") and _cfg("META_APP_SECRET"))
    return bool(_cfg("LINKEDIN_CLIENT_ID") and _cfg("LINKEDIN_CLIENT_SECRET"))


def _accounts_view(kp: str, allowed: list[str]) -> None:
    ss = st.session_state
    flash = ss.pop(f"{kp}_flash", None)
    if flash:
        getattr(st, flash[0])(flash[1])

    st.caption(
        "Connect your own social accounts. The app uses its verified developer integrations "
        "to request permission from each platform; your social passwords are never collected. "
        "Your connections are private to your signed-in app account."
    )
    groups_shown: set[str] = set()
    for label in allowed:
        group = _oauth_login_group(label)
        acct_platform = _platform_for_connect(label)
        acct = get_account(acct_platform)
        c1, c2, c3 = st.columns([3, 2, 2])
        c1.markdown(f"**{label}**")
        if acct:
            extra = acct.get("extra", {})
            who = (extra.get("page_name") or extra.get("username") or extra.get("name")
                   or "Connected account")
            c2.success(f"Connected: {who}")
            if c3.button("Disconnect", key=f"{kp}_disc_{label}", use_container_width=True):
                try:
                    delete_account(acct_platform)
                    st.rerun()
                except Exception as exc:
                    st.error(f"Couldn't disconnect: {exc}")
        else:
            c2.info("Not connected")
            if not _oauth_ready(group):
                c3.caption("Integration setup pending")
            elif group not in groups_shown:
                groups_shown.add(group)
                platform_name = "Facebook / Instagram" if group == "meta" else "LinkedIn"
                if c3.button(f"Connect {platform_name}", key=f"{kp}_conn_{group}",
                             use_container_width=True):
                    state = new_oauth_state()
                    ss[f"{kp}_oauth_state"] = state
                    ss[f"{kp}_oauth_group"] = group
                    ss[f"{kp}_oauth_owner"] = _current_owner()
                    try:
                        url = meta_authorize_url(state) if group == "meta" else linkedin_authorize_url(state)
                        st.markdown(_external_markdown_link(
                            f"Continue to {('Facebook' if group == 'meta' else 'LinkedIn')} login →", url))
                        st.caption("Approve access on the platform, then you will return here.")
                    except Exception as exc:
                        st.error(f"Can't start login: {exc}")
            else:
                c3.caption("Facebook login also connects the linked Instagram account")

    pending_pages = ss.get(f"{kp}_pending_meta_pages")
    pending_owner = ss.get(f"{kp}_pending_meta_pages_owner")
    if pending_pages and str(pending_owner or "") == _current_owner():
        st.markdown("---")
        st.markdown("**Choose which Facebook Page to connect:**")
        names = [f'{page["name"]} (ID {page["id"]})' for page in pending_pages]
        idx = st.selectbox("Facebook Page", range(len(names)), format_func=lambda i: names[i],
                           key=f"{kp}_page_pick")
        if st.button("Confirm Page", key=f"{kp}_page_confirm", type="primary"):
            try:
                msg = connect_meta_page(pending_pages[idx], owner_id=_current_owner())
                del ss[f"{kp}_pending_meta_pages"]
                ss.pop(f"{kp}_pending_meta_pages_owner", None)
                _flash(kp, "success", msg)
                st.rerun()
            except Exception as exc:
                st.error(f"Couldn't finish connecting: {exc}")


def _studio_import_payload(ss: Any) -> tuple[list[tuple[str, bytes, str]], str, str]:
    """Return rendered Studio media, caption and suggested publisher format.

    Supports the AI Post Studio batch structure and the lower-level Post Studio
    editor. Does not alter the user's design or generated content.
    """
    media: list[tuple[str, bytes, str]] = []
    caption = str(ss.get("generated_post_text") or "").strip()
    fmt = "Post"

    # AI Post Studio: batch['posts'] contains designed post/carousel objects.
    batch = ss.get("batch")
    studio_carousel = None
    if isinstance(batch, dict) and batch.get("posts"):
        active = max(0, min(int(batch.get("active", 0)), len(batch["posts"]) - 1))
        studio_carousel = batch["posts"][active]
        copies = batch.get("copies") or []
        if active < len(copies) and isinstance(copies[active], dict):
            copy = copies[active]
            tags = " ".join(copy.get("hashtags", []) or [])
            caption = (str(copy.get("caption", "")).strip()
                       + ("\n\n" + tags if tags else "")).strip() or caption

    # The editor's current design is the fallback.
    if studio_carousel is None:
        studio_carousel = ss.get("carousel")

    if studio_carousel is not None:
        try:
            import post_studio as ps
            rendered = ps.render_carousel(studio_carousel, scale=1.0)
            for index, image in enumerate(rendered, start=1):
                data, _mime, ext = ps.export_image(image, "PNG", 95)
                media.append((f"studio_slide_{index}.{ext}", data, "image/png"))
            if len(media) > 1:
                fmt = "Carousel"
        except Exception as exc:
            raise RuntimeError(f"Could not render the current Post Studio design: {exc}") from exc

    # Prefer an already-built MP4 reel when the user has explicitly generated one.
    exports = ss.get("exports") or {}
    reel = exports.get("reel") if isinstance(exports, dict) else None
    if isinstance(reel, (tuple, list)) and len(reel) >= 3:
        data, filename, mime = reel[0], str(reel[1]), str(reel[2])
        if filename.lower().endswith(".mp4") and isinstance(data, (bytes, bytearray)):
            media = [(filename, bytes(data), mime or "video/mp4")]
            fmt = "Reel"

    # Use the app's latest generated copy if the AI studio has not provided a caption.
    if not caption:
        generated = ss.get("generated_posts")
        if isinstance(generated, list) and generated:
            caption = str(generated[0]).strip()
    return media, caption, fmt


def _import_studio_assets(st, key_prefix: str) -> None:
    """One-click import of the current Post Studio output into the media library."""
    ss = st.session_state
    st.markdown("**Use content generated in Post Studio**")
    st.caption("Imports the current design into the media library and pre-fills the caption. "
               "Cloudinary must be configured; uploaded media becomes publicly accessible.")
    if st.button("Import latest Studio design", key=f"{key_prefix}_import_studio",
                 use_container_width=True):
        if not cloudinary_configured():
            st.error("Configure Cloudinary credentials before importing generated media.")
            return
        try:
            media, caption, fmt = _studio_import_payload(ss)
            if not media:
                raise ValueError(
                    "No rendered Studio output found. Open Design Post, build/export a design, "
                    "then return here. A current carousel design can also be imported directly."
                )
            uploaded_ids = []
            for filename, content, mime in media:
                asset = upload_media_asset(filename, content, mime)
                uploaded_ids.append(asset["asset_id"])
            ss[f"{key_prefix}_imported_asset_ids"] = uploaded_ids
            ss[f"{key_prefix}_imported_caption"] = caption
            ss[f"{key_prefix}_imported_format"] = fmt
            # Set defaults before the corresponding widgets are created below.
            ss[f"{key_prefix}_format"] = fmt
            ss[f"{key_prefix}_caption"] = caption
            for i, asset_id in enumerate(uploaded_ids):
                ss[f"{key_prefix}_source_{i}"] = asset_id
            st.success(f"Imported {len(uploaded_ids)} Studio media item(s).")
            st.rerun()
        except Exception as exc:
            st.error(f"Studio import failed: {exc}")


def render_direct_social_publisher(
    key_prefix: str = "dsp",
    platforms: list[str] | None = None,
    default_tz: str = "UTC",
    show_header: bool = True,
    auto_refresh_seconds: int = 10,
    owner_id: str | int | None = None,
) -> None:
    """
    Embed in your Streamlit app. Safe to call on every rerun and from several pages.
    Multi-user: owner_id should be the authenticated user's immutable database ID.
    When omitted, it is taken from st.session_state.auth_user_row["id"].

    key_prefix   : change if you render this component more than once on a page.
    platforms    : restrict the selectable platforms, e.g. ["Instagram", "LinkedIn"].
    default_tz   : initial timezone for scheduling / display.
    show_header  : set False if your app already provides a title.
    auto_refresh_seconds : queue table refresh interval (0 disables; needs Streamlit>=1.37).
    """
    if st is None:
        raise RuntimeError("streamlit is not installed")
    kp = key_prefix
    allowed = platforms or PLATFORMS
    ss = st.session_state

    if owner_id is None:
        auth_row = ss.get("auth_user_row") or {}
        owner_id = auth_row.get("id")
    if owner_id is None:
        st.error("Please sign in to use the Social Publisher.")
        st.stop()
    set_current_owner(owner_id)
    current_owner = _current_owner()

    # Streamlit keeps session_state when someone logs out and another person logs in
    # in the same browser session. Clear every publisher widget/OAuth value on tenant
    # changes so the next user cannot see prior captions, pending Pages or selections.
    previous_owner = ss.get(f"{kp}_active_owner")
    if previous_owner and str(previous_owner) != current_owner:
        for state_key in list(ss.keys()):
            if state_key.startswith(f"{kp}_"):
                ss.pop(state_key, None)
        # The import bridge reads these shared Post Studio session keys. Clear them
        # too when the browser session changes tenant, so a new user cannot import
        # the previous user's draft/design from stale Streamlit session state.
        for state_key in (
            "batch", "carousel", "exports", "generated_post_text", "generated_posts",
            "generated_post_format", "generated_post_category", "guide", "hist",
            "last_sig", "pending_focus", "prev_snap", "redo", "gen", "flash",
        ):
            ss.pop(state_key, None)
    ss[f"{kp}_active_owner"] = current_owner

    start_scheduler()

    # ---------------- OAuth callback (Facebook/LinkedIn redirect back here) ----------------
    qp = st.query_params
    if "code" in qp:
        code = qp["code"]
        state = qp.get("state", "")
        expected_state = ss.get(f"{kp}_oauth_state")
        group = ss.get(f"{kp}_oauth_group")
        expected_owner = ss.get(f"{kp}_oauth_owner")
        st.query_params.clear()
        if (not state or state != expected_state or not group
                or str(expected_owner or "") != current_owner):
            st.error("Login link expired, was already used, or didn't match this session. "
                     "Please click Connect again.")
        else:
            ss.pop(f"{kp}_oauth_state", None)
            ss.pop(f"{kp}_oauth_group", None)
            ss.pop(f"{kp}_oauth_owner", None)
            try:
                if group == "meta":
                    result = complete_meta_login(code)
                    pages = result["pages"]
                    if len(pages) == 1:
                        st.success(connect_meta_page(pages[0], owner_id=current_owner))
                    else:
                        ss[f"{kp}_pending_meta_pages"] = pages
                        ss[f"{kp}_pending_meta_pages_owner"] = current_owner
                        st.info("Multiple Facebook Pages found — pick one below.")
                else:
                    st.success(complete_linkedin_login(code, owner_id=current_owner))
            except Exception as exc:
                st.error(f"Login failed: {exc}")

    if show_header:
        st.subheader("Direct Social Publisher")
        st.caption("Schedule or instantly publish posts, reels, carousels and stories. "
                   "Times are stored in UTC and shown in your timezone.")

    connected = [p for p in allowed if is_connected(p)]

    # ---------------- Not connected yet: show ONLY the login screen ----------------
    if not connected:
        st.info("Connect a social account below to start posting. Nothing else shows "
                "up until at least one platform is connected.")
        _accounts_view(kp, allowed)
        return

    # ---------------- Connected: show ONLY posting options from here on ----------------
    with st.expander("Manage connected accounts", expanded=False):
        _accounts_view(kp, allowed)
        if len(connected) < len(allowed):
            st.caption(f"Not yet connected: {', '.join(p for p in allowed if p not in connected)}.")

    tzs = _common_timezones()
    if default_tz not in tzs:
        tzs = [default_tz] + tzs
    tz_name = st.selectbox("Timezone", tzs, index=tzs.index(default_tz), key=f"{kp}_tz")

    assets = list_media_assets()
    assets_by_id = {asset["asset_id"]: asset for asset in assets}
    tab_media, tab_new, tab_queue = st.tabs(
        ["Media library", "Compose & schedule", "Queue & timestamps"])

    # ---------------- Media library ----------------
    with tab_media:
        st.caption(
            "Uploads are stored in Cloudinary and are publicly reachable by the connected "
            "social platforms. Do not upload confidential or client-sensitive media."
        )
        if not cloudinary_configured():
            st.info(
                "To enable uploads, add CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and "
                "CLOUDINARY_API_SECRET to the app's deployment secrets."
            )
        else:
            with st.form(f"{kp}_media_upload_form", clear_on_submit=True):
                uploads = st.file_uploader(
                    "Choose image or video files (up to 100 MB each)",
                    type=["jpg", "jpeg", "png", "gif", "mp4", "mov", "m4v"],
                    accept_multiple_files=True,
                    key=f"{kp}_media_uploads",
                )
                save_uploads = st.form_submit_button("Save to media library")
            if save_uploads:
                if not uploads:
                    st.warning("Choose at least one media file.")
                for uploaded_file in uploads or []:
                    try:
                        asset = upload_media_asset(
                            uploaded_file.name,
                            uploaded_file.getvalue(),
                            uploaded_file.type or "",
                        )
                        st.success(f"Saved {asset['filename']} to your media library.")
                    except (requests.RequestException, RuntimeError, ValueError) as exc:
                        st.error(f"{uploaded_file.name}: {exc}")
                assets = list_media_assets()
                assets_by_id = {asset["asset_id"]: asset for asset in assets}

        if assets:
            st.markdown("**Saved media**")
            for asset in assets:
                name_col, details_col, link_col = st.columns([4, 2, 1])
                name_col.write(asset["filename"])
                details_col.caption(
                    f"{asset['media_type']} · {asset['bytes'] / 1_000_000:.1f} MB"
                )
                link_col.markdown(_external_markdown_link("Open", asset["url"]))
        else:
            st.caption("Your saved uploads will appear here.")

    # ---------------- Compose ----------------
    with tab_new:
        _import_studio_assets(st, kp)
        # Refresh after an import so newly uploaded assets are selectable immediately.
        assets = list_media_assets()
        assets_by_id = {asset["asset_id"]: asset for asset in assets}
        st.multiselect("Platforms", connected, default=connected[:1], key=f"{kp}_platforms",
                       help="Only platforms you've connected above show up here.")
        fmt = st.radio("Format", FORMATS, horizontal=True, key=f"{kp}_format",
                       help="Post = single image/video. Reel = single video, published to "
                            "the platform's short-video surface. Carousel = multiple items. "
                            "Story = 24h story.")
        st.text_area("Caption / post text", height=140, key=f"{kp}_caption",
                     help="Ignored by Instagram/Facebook stories.")

        count = int(st.number_input("Number of items", 2, 20, 3, 1, key=f"{kp}_count")) \
            if fmt == "Carousel" else 1

        st.markdown("**Media** — select a saved upload or enter a direct public HTTPS URL.")
        for i in range(count):
            source_options = ["__public_url__"] + list(assets_by_id)
            source = st.selectbox(
                f"Item {i + 1} source",
                source_options,
                format_func=lambda value: (
                    "Public URL" if value == "__public_url__"
                    else assets_by_id[value]["filename"]
                ),
                key=f"{kp}_source_{i}",
            )
            if source == "__public_url__":
                c1, c2 = st.columns([4, 1])
                url = c1.text_input(
                    f"Item {i + 1} URL",
                    key=f"{kp}_url_{i}",
                    placeholder="https://your-domain.com/media/file.mp4",
                ).strip()
            else:
                asset = assets_by_id[source]
                url = asset["url"]
                c1, c2 = st.columns([4, 1])
                c1.caption(f"Using saved {asset['media_type']}: {asset['filename']}")
                kind = asset["media_type"]
            if url:
                if source == "__public_url__":
                    kind = c2.selectbox(
                        "Type",
                        ["image", "video"],
                        index=1 if is_video_url(url) else 0,
                        key=f"{kp}_kind_{i}",
                    )
                with st.expander(f"Preview item {i + 1}"):
                    try:
                        (st.video if kind == "video" else st.image)(url)
                    except Exception:
                        st.caption("Preview unavailable.")

        mode = st.radio("Publish", ["Now (automatic)", "Schedule for later"],
                        horizontal=True, key=f"{kp}_mode")
        if mode.startswith("Schedule"):
            tz = ZoneInfo(tz_name)
            default_dt = datetime.now(tz) + timedelta(hours=1)
            d1, d2 = st.columns(2)
            d1.date_input("Date", default_dt.date(), key=f"{kp}_date")
            d2.time_input("Time", default_dt.time().replace(second=0, microsecond=0),
                          key=f"{kp}_time", step=60)

        st.warning("Publishing is live and often can't be undone through the API. "
                   "Test with a private/test account first.")
        st.checkbox("I confirm the media and caption are ready.", key=f"{kp}_confirm")

        picked_now = ss.get(f"{kp}_platforms", [])
        if picked_now:
            with st.expander("Prefer to finish it yourself on the platform instead?"):
                st.caption("Opens the platform's own site; you may need to sign in there. "
                           "This app can't auto-attach the media, so you'll attach it "
                           "yourself once it opens.")
                for p in picked_now:
                    oc1, oc2 = st.columns([1, 3])
                    oc1.markdown(_external_markdown_link(
                        f"Open {p}", platform_open_url(p, ss[f"{kp}_format"])
                    ))
                    oc2.caption(open_instructions(p, ss[f"{kp}_format"]))

        def _submit() -> None:
            """Runs as a button callback, so it may reset widget state safely."""
            msgs: list[tuple[str, str]] = []
            try:
                picked = ss.get(f"{kp}_platforms", [])
                n = int(ss.get(f"{kp}_count", 3)) if ss[f"{kp}_format"] == "Carousel" else 1
                items: list[dict[str, str]] = []
                for i in range(n):
                    source = ss.get(f"{kp}_source_{i}", "__public_url__")
                    if source == "__public_url__":
                        u = (ss.get(f"{kp}_url_{i}") or "").strip()
                        kind = ss.get(f"{kp}_kind_{i}")
                    else:
                        asset = assets_by_id.get(source)
                        if not asset:
                            raise ValueError("A selected saved media item is no longer available.")
                        u = asset["url"]
                        kind = asset["media_type"]
                    if u:
                        items.append(media_item(u, kind))
                if not picked:
                    raise ValueError("Pick at least one platform.")
                if len(items) != n:
                    raise ValueError(f"Enter all {n} media URL(s).")
                if not ss.get(f"{kp}_confirm"):
                    raise ValueError("Tick the confirmation box first.")
                when = utcnow()
                if ss[f"{kp}_mode"].startswith("Schedule"):
                    local = datetime.combine(ss[f"{kp}_date"], ss[f"{kp}_time"],
                                             tzinfo=ZoneInfo(ss[f"{kp}_tz"]))
                    when = local.astimezone(timezone.utc)
                    if when <= utcnow():
                        raise ValueError("Scheduled time is in the past.")
                for p in picked:
                    try:
                        jid = enqueue(p, ss[f"{kp}_format"], (ss.get(f"{kp}_caption") or "").strip(),
                                     items, when, owner_id=current_owner)
                        msgs.append(("success", f"{p}: queued as job #{jid}, "
                                                f"publishes at {fmt_local(iso(when), ss[f'{kp}_tz'])}."))
                    except Exception as exc:
                        msgs.append(("error", f"{p}: {exc}"))
                ss[f"{kp}_confirm"] = False
            except Exception as exc:
                msgs.append(("error", str(exc)))
            ss[f"{kp}_msgs"] = msgs

        st.button("Queue it", type="primary", use_container_width=True,
                  key=f"{kp}_submit", on_click=_submit)
        for level, text in ss.pop(f"{kp}_msgs", []):
            getattr(st, level)(text)

    # ---------------- Queue ----------------
    with tab_queue:
        view = _queue_view
        if auto_refresh_seconds and hasattr(st, "fragment"):
            view = st.fragment(run_every=auto_refresh_seconds)(_queue_view)
        view(kp, tz_name, current_owner)
        st.caption("Your queue is private to your account. The server scheduler processes queued jobs for all users.")


# --------------------------------------------------------------------------------------
# Entrypoints
# --------------------------------------------------------------------------------------
def run_worker() -> None:
    print("Social worker started. Ctrl+C to stop.")
    _load_secrets()
    _recover_interrupted()
    _scheduler_loop()


if __name__ == "__main__":
    if "--worker" in sys.argv:
        run_worker()
    elif st is not None:
        st.set_page_config(page_title="Direct Social Publisher", layout="centered")
        render_direct_social_publisher()