"""
Direct Social Publisher for Streamlit  (v5: every user links their own socials)
-------------------------------------------------------------------------------------
Official Meta Graph API (Instagram + Facebook Pages) and LinkedIn REST APIs. Free to use:
the only setup is a free Developer App per platform (see OAUTH SETUP) whose Client ID /
Secret power the "Log in with ..." buttons.

Multi-user (new in v5)
  Just call render_direct_social_publisher(): the signed-in user is read from
  st.session_state["auth_user_row"] (what login_app sets), and everything becomes private
  to them. Optional overrides: owner=, user_label=, is_admin=, content_provider=.
  * Each user connects THEIR OWN Instagram / Facebook Page / LinkedIn. Connections, the
    posting queue and the media library are stored per user; scheduled jobs always run with
    the accounts of the user who queued them. Nobody can see, cancel or post through
    another user's accounts.
  * Users link an account two ways: the "Log in with Facebook / LinkedIn" buttons (they
    sign in on the platform's own page and are sent back), or by pasting their own access
    token. Passwords are never requested: Meta and LinkedIn only allow third-party posting
    with tokens, and a password box would be a phishing pattern.
  * The developer-app keys (META_APP_ID ...) belong to the app, not to each user. Set them
    once in secrets/.env, or an admin can enter them in the "App keys" tab (is_admin=True).
  * Generated posts: by default the composer offers the user's designs from Design Post
    (caption + rendered images) and their saved text posts under "Use something you
    generated"; images are uploaded to the user's media library automatically. To supply
    your own list pass content_provider returning
    [{"label": str, "caption": str, "images": [(filename, bytes), ...] or a callable}].
  * With nobody signed in the module behaves like v4 (one shared set of accounts). An admin can move accounts connected in that mode to their own
    login from the Accounts tab.

Login callback note
  When the platform redirects back, Streamlit starts a new browser session: the user signs
  in to the host app once more, then opens the Publish section, where the account is linked
  (the ?code=&state= stays in the URL until then). The login `state` is
  stored in the database, bound to the user and single-use (15 minutes), so a forged or
  replayed callback can't attach an account to someone else.

Embed in your existing Streamlit app
  from direct_social_publisher import render_direct_social_publisher, configure
  configure(db_path="/data/social_queue.db")      # optional, once at startup
  render_direct_social_publisher()
  The module never calls st.set_page_config and prefixes every widget key.

Run standalone
  streamlit run direct_social_publisher.py          # UI + in-process scheduler thread
  python direct_social_publisher.py --worker        # optional: always-on headless worker

IMPORTANT - scheduler lifetime
  The in-app scheduler thread only runs while the Streamlit server is running. For reliable
  24/7 auto-posting use a machine that stays on, or run --worker next to the UI. Both share
  the same SQLite file (SCHEDULER_DB secret, default ./social_queue.db).

OAUTH SETUP (one-time, free)
  Meta (Instagram + Facebook):
    1. developers.facebook.com -> Create App -> type "Business" -> add "Facebook Login for
       Business".
    2. Copy App ID / App Secret into META_APP_ID / META_APP_SECRET.
    3. Under Facebook Login -> Settings add this app's deployed URL to "Valid OAuth
       Redirect URIs" and use the exact same URL as OAUTH_REDIRECT_URI.
    4. Each user must administer a Facebook Page and, for Instagram, link an Instagram
       Professional (Business/Creator) account to it. While the Meta app is in Development
       mode only people added as testers/roles on the app can log in; switch it Live (App
       Review for the permissions below) to let any adviser connect.
  LinkedIn:
    1. developer.linkedin.com -> Create App -> add "Share on LinkedIn" and "Sign In with
       LinkedIn using OpenID Connect".
    2. Copy Client ID / Secret into LINKEDIN_CLIENT_ID / LINKEDIN_CLIENT_SECRET and add
       OAUTH_REDIRECT_URI under Auth -> OAuth 2.0 settings -> Redirect URLs.

Secrets (.streamlit/secrets.toml or environment / .env)
  OAUTH_REDIRECT_URI, APP_ENCRYPTION_KEY (python -c "from cryptography.fernet import
  Fernet; print(Fernet.generate_key().decode())"), META_APP_ID, META_APP_SECRET,
  LINKEDIN_CLIENT_ID, LINKEDIN_CLIENT_SECRET.
  Media uploads: CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET.
  Optional: META_GRAPH_VERSION, LINKEDIN_VERSION, SCHEDULER_DB.
  Access tokens are stored encrypted in SCHEDULER_DB, never in this file. Legacy
  pre-issued tokens (META_ACCESS_TOKEN, FACEBOOK_PAGE_ACCESS_TOKEN, LINKEDIN_ACCESS_TOKEN
  ...) are only honoured in single-owner mode, never handed to signed-in users.

Media input: library uploads (Cloudinary) or direct public HTTPS URLs (.jpg/.png/.gif
for images, .mp4/.mov/.m4v for video). Uploads are public and limited to 100 MB each.

Platform support matrix
  Instagram : post (image/video), reel (video), carousel (2-10 images/videos), story
  Facebook  : post (image/video), reel (video, /video_reels), carousel (2-10 images), story
  LinkedIn  : post (image/video), reel (published like a video post), carousel (2-20
              images) -- LinkedIn has no Stories API

"Open on <platform>"
  Each composed item can also be finished by hand on the platform's own site. There is no
  official way to pre-fill a composer with media, so the link opens the right starting point
  and the UI says which button to press next. OPEN_URL_OVERRIDES can swap in better URLs.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import secrets
import sqlite3
import sys
import threading
from collections import Counter
from contextlib import contextmanager
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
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
_SINGLE_OWNER = "default"  # owner used when the host app passes no user (legacy mode):
                           # every visitor then shares one set of accounts, as in v4.
DEFAULT_OWNER = _SINGLE_OWNER
CAPTION_LIMITS = {"Instagram": 2200, "Facebook Page": 63206, "LinkedIn": 3000}
OAUTH_STATE_TTL_MIN = 15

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
    """Optional. Override secrets (dict), the SQLite path, or a local secrets file."""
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
    if _SECRETS_CACHE.get("_loaded") or any(k in _SECRETS_CACHE for k in (
            "META_ACCESS_TOKEN", "FACEBOOK_PAGE_ACCESS_TOKEN", "LINKEDIN_ACCESS_TOKEN")):
        return _SECRETS_CACHE
    data: dict[str, Any] = dict(_SECRETS_CACHE)
    try:
        if st is not None and hasattr(st, "secrets"):
            data = dict(st.secrets)
    except Exception:
        data = {}
    if not data:
        p = _secrets_path()
        if p.exists():
            import tomllib
            data = tomllib.loads(p.read_text(encoding="utf-8"))
    for k, v in os.environ.items():  # env vars override / fill in
        if k.isupper() and k not in data:
            data[k] = v
    _SECRETS_CACHE.update(data)
    _SECRETS_CACHE["_loaded"] = True
    return _SECRETS_CACHE


def _cfg(name: str) -> str:
    """A setting from secrets/env first, then from values the user entered in the UI."""
    value = _load_secrets().get(name, "")
    if value:
        return str(value)
    try:
        return get_setting(name)
    except Exception:
        return ""


def _required_secret(name: str) -> str:
    value = _cfg(name)
    if not value:
        raise RuntimeError(f"Missing {name}. Enter it under 'App keys' in the app "
                           "or add it to .streamlit/secrets.toml.")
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
    return str(_load_secrets().get("META_GRAPH_VERSION", "v26.0"))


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


# --------------------------------------------------------------------------------------
# Validation (shared by UI and scheduler)
# --------------------------------------------------------------------------------------
def validate_job(platform: str, fmt: str, media: list[dict[str, str]], caption: str) -> None:
    n = len(media)
    videos = sum(m["type"] == "video" for m in media)
    if n == 0:
        raise ValueError("Add at least one image or video.")
    if not all(m["url"].startswith("https://") for m in media):
        raise ValueError("Every media URL must start with https://")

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
    limit = CAPTION_LIMITS.get(platform)
    if fmt != "Story" and limit and len(caption) > limit:
        raise ValueError(f"Caption is {len(caption) - limit} characters over the {limit:,}-character limit.")


def _account_for(platform: str, owner: str) -> dict[str, Any] | None:
    """This user's connected account. Returns None only in legacy single-owner mode,
    where the caller falls back to the pre-issued secrets; a signed-in user who hasn't
    connected gets a clear error instead of someone else's account."""
    acct = get_account(platform) if owner == _SINGLE_OWNER else get_account(platform, owner=owner)
    if acct is None and owner != _SINGLE_OWNER:
        raise RuntimeError(f"{platform} isn't connected for this user. Connect it under Accounts.")
    return acct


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
                      owner: str = _SINGLE_OWNER) -> dict[str, Any]:
    acct = _account_for("Instagram", owner)
    if acct:
        token, ig = acct["access_token"], acct["extra"]["ig_user_id"]
    else:
        token = _required_secret("META_ACCESS_TOKEN")
        ig = _required_secret("INSTAGRAM_USER_ID")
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
                          owner: str = _SINGLE_OWNER) -> dict[str, Any]:
    acct = _account_for("Facebook Page", owner)
    if acct:
        token, page = acct["access_token"], acct["extra"]["page_id"]
    else:
        token = _required_secret("FACEBOOK_PAGE_ACCESS_TOKEN")
        page = _required_secret("FACEBOOK_PAGE_ID")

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
        "LinkedIn-Version": str(_load_secrets().get("LINKEDIN_VERSION", "202608")),
        "X-Restli-Protocol-Version": "2.0.0",
        "Content-Type": "application/json",
    }


def _download(url: str, max_bytes: int) -> tuple[bytes, str]:
    with requests.get(url, timeout=120, stream=True) as r:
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
                     owner: str = _SINGLE_OWNER) -> dict[str, Any]:
    acct = _account_for("LinkedIn", owner)
    if acct:
        token, author = acct["access_token"], acct["extra"]["author_urn"]
    else:
        token = _required_secret("LINKEDIN_ACCESS_TOKEN")
        author = _required_secret("LINKEDIN_AUTHOR_URN")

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
                owner: str = _SINGLE_OWNER) -> dict[str, Any]:
    validate_job(platform, fmt, media, caption)
    if platform == "Instagram":
        return publish_instagram(fmt, media, caption, owner=owner)
    if platform == "Facebook Page":
        return publish_facebook_page(fmt, media, caption, owner=owner)
    return publish_linkedin(fmt, media, caption, owner=owner)


# --------------------------------------------------------------------------------------
# Queue (SQLite) with timestamps
# --------------------------------------------------------------------------------------
_DB_LOCK = threading.Lock()
_WAKE = threading.Event()


def _db_path() -> str:
    return _DB_PATH_OVERRIDE or str(_load_secrets().get("SCHEDULER_DB", "social_queue.db"))


def _db() -> sqlite3.Connection:
    path = _db_path()
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT, format TEXT, caption TEXT, media_json TEXT,
        status TEXT,               -- pending | running | published | failed | cancelled
        created_at TEXT, scheduled_at TEXT, started_at TEXT, published_at TEXT,
        attempts INTEGER DEFAULT 0, result_json TEXT, error TEXT, log TEXT DEFAULT '',
        owner TEXT)""")  # the app user this job belongs to (jobs run with THEIR accounts)
    conn.execute("""CREATE TABLE IF NOT EXISTS accounts(
        owner TEXT NOT NULL, platform TEXT NOT NULL,
        access_token_enc TEXT NOT NULL, extra_json TEXT DEFAULT '{}',
        connected_at TEXT, expires_at TEXT,
        PRIMARY KEY(owner, platform))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS app_settings(
        name TEXT PRIMARY KEY, value_enc TEXT NOT NULL, updated_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS media_assets(
        asset_id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL,
        media_type TEXT NOT NULL, url TEXT NOT NULL, bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS oauth_states(
        state TEXT PRIMARY KEY, owner TEXT NOT NULL, grp TEXT NOT NULL,
        created_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner, scheduled_at)")
    return conn


@contextmanager
def _conn():
    c = _db()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


# --------------------------------------------------------------------------------------
# One connected account per platform PER USER (owner), stored encrypted in SQLite. No
# passwords are ever collected, transmitted, or stored by this module — only access tokens.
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
        # No key configured: use (or create once) a random key file next to the DB.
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
                 expires_at: datetime | None = None, owner: str = _SINGLE_OWNER) -> None:
    """Store or replace this user's connected account with its token encrypted at rest."""
    encrypted = _fernet().encrypt(access_token.encode()).decode()
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO accounts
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


def get_account(platform: str, owner: str = _SINGLE_OWNER) -> dict[str, Any] | None:
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        row = conn.execute(
            "SELECT * FROM accounts WHERE owner=? AND platform=?",
            (owner, platform),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["access_token"] = _fernet().decrypt(d["access_token_enc"].encode()).decode()
    d["extra"] = json.loads(d.get("extra_json") or "{}")
    return d


def delete_account(platform: str, owner: str = _SINGLE_OWNER) -> None:
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        conn.execute("DELETE FROM accounts WHERE owner=? AND platform=?", (owner, platform))


def legacy_connections_available(owner: str) -> bool:
    """True if accounts connected back when everyone shared one set (owner 'default')
    exist that `owner` hasn't got yet — lets an admin move them to their own login."""
    with _DB_LOCK, _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM accounts WHERE owner=? AND platform NOT IN "
            "(SELECT platform FROM accounts WHERE owner=?)", (_SINGLE_OWNER, owner)).fetchone()
    return bool(row["n"])


def adopt_legacy_accounts(owner: str) -> int:
    """Move the old shared accounts, their queued jobs and media library to `owner`."""
    with _ACCOUNTS_LOCK, _DB_LOCK, _conn() as conn:
        moved = conn.execute(
            "UPDATE accounts SET owner=? WHERE owner=? AND platform NOT IN "
            "(SELECT platform FROM accounts WHERE owner=?)",
            (owner, _SINGLE_OWNER, owner)).rowcount
        if moved:
            conn.execute("UPDATE jobs SET owner=? WHERE owner=?", (owner, _SINGLE_OWNER))
            conn.execute("UPDATE media_assets SET owner=? WHERE owner=?", (owner, _SINGLE_OWNER))
    return int(moved)


def save_setting(name: str, value: str) -> None:
    """Store a user-entered setting (e.g. an app key) encrypted at rest."""
    encrypted = _fernet().encrypt(value.encode()).decode()
    with _DB_LOCK, _conn() as conn:
        conn.execute(
            """INSERT INTO app_settings(name, value_enc, updated_at) VALUES (?, ?, ?)
               ON CONFLICT(name) DO UPDATE SET value_enc=excluded.value_enc,
               updated_at=excluded.updated_at""",
            (name, encrypted, iso(utcnow())))


def get_setting(name: str) -> str:
    with _DB_LOCK, _conn() as conn:
        row = conn.execute("SELECT value_enc FROM app_settings WHERE name=?", (name,)).fetchone()
    return _fernet().decrypt(row["value_enc"].encode()).decode() if row else ""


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
    owner: str = _SINGLE_OWNER,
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

    params = {
        "asset_folder": "social-publisher-media",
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
            """INSERT OR REPLACE INTO media_assets
               (asset_id, owner, filename, media_type, url, bytes, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            tuple(asset[key] for key in (
                "asset_id", "owner", "filename", "media_type", "url", "bytes", "created_at")),
        )
    return asset


def list_media_assets(owner: str = _SINGLE_OWNER) -> list[dict[str, Any]]:
    """Return this user's saved media (every user has their own library)."""
    with _DB_LOCK, _conn() as conn:
        rows = conn.execute(
            """SELECT asset_id, owner, filename, media_type, url, bytes, created_at
               FROM media_assets WHERE owner=? ORDER BY created_at DESC, filename""",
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


def new_oauth_state(owner: str = _SINGLE_OWNER, group: str = "") -> str:
    """Issue a single-use login `state` bound to `owner` and remember it in the DB.
    Streamlit starts a brand-new session when the platform redirects back, so the
    state can't live in session memory — the DB is what ties the callback to the user."""
    state = secrets.token_urlsafe(24)
    cutoff = iso(utcnow() - timedelta(minutes=OAUTH_STATE_TTL_MIN))
    with _DB_LOCK, _conn() as conn:
        conn.execute("DELETE FROM oauth_states WHERE created_at < ?", (cutoff,))
        conn.execute("INSERT INTO oauth_states(state, owner, grp, created_at) VALUES (?,?,?,?)",
                     (state, owner, group, iso(utcnow())))
    return state


def consume_oauth_state(state: str) -> dict[str, str] | None:
    """Validate and burn a `state` from a login callback. None if unknown/expired/reused."""
    if not state:
        return None
    with _DB_LOCK, _conn() as conn:
        row = conn.execute("SELECT * FROM oauth_states WHERE state=?", (state,)).fetchone()
        conn.execute("DELETE FROM oauth_states WHERE state=?", (state,))
    if not row:
        return None
    age = utcnow() - parse_iso(row["created_at"])
    if age > timedelta(minutes=OAUTH_STATE_TTL_MIN):
        return None
    return {"owner": row["owner"], "group": row["grp"]}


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


def connect_meta_page(page: dict[str, Any], owner: str = _SINGLE_OWNER) -> str:
    """Stores the chosen Page's (already long-lived) access token, and its linked
    Instagram Business account if any, as THE connected account for each platform —
    connecting again (e.g. a different Page) simply replaces it."""
    expires_at = utcnow() + timedelta(days=59)  # Meta page tokens from a long-lived user
                                                 # token don't expire, but we re-check yearly
    save_account("Facebook Page", page["access_token"],
                {"page_id": page["id"], "page_name": page["name"]}, expires_at, owner=owner)
    msg = f'Connected Facebook Page "{page["name"]}".'
    ig = page.get("instagram_business_account")
    if ig:
        save_account("Instagram", page["access_token"],
                    {"ig_user_id": ig["id"], "username": ig.get("username", "")}, expires_at,
                    owner=owner)
        msg += f' Linked Instagram @{ig.get("username", ig["id"])}.'
    else:
        msg += " (No Instagram Professional account linked to this Page.)"
    return msg


def complete_linkedin_login(code: str, owner: str = _SINGLE_OWNER) -> str:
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
                expires_at, owner=owner)
    return f'Connected LinkedIn as {info.get("name", author)}.'


# --------------------------------------------------------------------------------------
# Connect with a token the user pastes in (no developer-app keys or redirect needed).
# Every token is verified with a live API call BEFORE it is saved.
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


def connect_linkedin_token(token: str, author_urn: str = "", owner: str = _SINGLE_OWNER) -> str:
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
    save_account("LinkedIn", token, {"author_urn": urn, "name": name or urn}, owner=owner)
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


def platform_open_url(platform: str, fmt: str, owner: str = _SINGLE_OWNER) -> str:
    """Best-effort URL to open so the user can finish posting on the platform itself.
    See the module docstring and _OPEN_INSTRUCTIONS for the caveats and the exact
    in-app step the UI tells the user to take next."""
    if (platform, fmt) in OPEN_URL_OVERRIDES:
        return OPEN_URL_OVERRIDES[(platform, fmt)]
    if platform in OPEN_URL_OVERRIDES:  # a (platform, "*") style override, if ever added
        return OPEN_URL_OVERRIDES[platform]  # type: ignore[index]

    acct = get_account(_platform_for_connect(platform), owner=owner)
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
           scheduled_at: datetime, owner: str = _SINGLE_OWNER) -> int:
    """Public API: queue a job from your own code. Returns the job id."""
    validate_job(platform, fmt, media, caption)
    with _DB_LOCK, _conn() as c:
        cur = c.execute(
            "INSERT INTO jobs(platform,format,caption,media_json,status,created_at,scheduled_at,owner)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (platform, fmt, caption, json.dumps(media), "pending", iso(utcnow()),
             iso(scheduled_at), owner))
        job_id = int(cur.lastrowid)
    _WAKE.set()
    return job_id


def list_jobs(limit: int = 200, owner: str = _SINGLE_OWNER) -> list[dict[str, Any]]:
    with _DB_LOCK, _conn() as c:
        cur = c.execute("SELECT * FROM jobs WHERE owner=? ORDER BY scheduled_at DESC, id DESC LIMIT ?",
                        (owner, limit))
        return [dict(r) for r in cur]


def cancel_job(job_id: int, owner: str = _SINGLE_OWNER) -> None:
    with _DB_LOCK, _conn() as c:
        c.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND owner=? AND status='pending'",
                  (job_id, owner))


def retry_job(job_id: int, owner: str = _SINGLE_OWNER) -> None:
    with _DB_LOCK, _conn() as c:
        c.execute(
            "UPDATE jobs SET status='pending', scheduled_at=?, attempts=0, error=NULL "
            "WHERE id=? AND owner=? AND status IN ('failed','cancelled')",
            (iso(utcnow()), job_id, owner),
        )
    _WAKE.set()


def _claim_due_job() -> dict[str, Any] | None:
    with _DB_LOCK:
        c = _db()
        try:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT * FROM jobs WHERE status='pending' AND scheduled_at<=? "
                            "ORDER BY scheduled_at LIMIT 1", (iso(utcnow()),)).fetchone()
            if not row:
                c.execute("COMMIT")
                return None
            c.execute("UPDATE jobs SET status='running', started_at=?, attempts=attempts+1 WHERE id=?",
                      (iso(utcnow()), row["id"]))
            c.execute("COMMIT")
            return dict(row)
        finally:
            c.close()


def _finish_job(job: dict[str, Any], result: dict[str, Any] | None, error: str | None) -> None:
    now = iso(utcnow())
    attempts = int(job["attempts"]) + 1  # claim incremented it in DB
    with _DB_LOCK, _conn() as c:
        if error is None:
            c.execute("UPDATE jobs SET status='published', published_at=?, result_json=?, error=NULL,"
                      " log=log||? WHERE id=?",
                      (now, json.dumps(result), f"[{now}] published\n", job["id"]))
        elif attempts < MAX_ATTEMPTS:
            nxt = iso(utcnow() + timedelta(minutes=RETRY_DELAY_MIN))
            c.execute("UPDATE jobs SET status='pending', scheduled_at=?, error=?, log=log||? WHERE id=?",
                      (nxt, error, f"[{now}] attempt {attempts} failed: {error}\n", job["id"]))
        else:
            c.execute("UPDATE jobs SET status='failed', error=?, log=log||? WHERE id=?",
                      (error, f"[{now}] attempt {attempts} failed (giving up): {error}\n", job["id"]))


def process_due_jobs() -> int:
    done = 0
    while (job := _claim_due_job()) is not None:
        try:
            result = publish_now(job["platform"], job["format"],
                                json.loads(job["media_json"]), job["caption"],
                                owner=job.get("owner") or _SINGLE_OWNER)
            _finish_job(job, result, None)
        except Exception as exc:
            _finish_job(job, None, str(exc)[:1500])
        done += 1
    return done


def _recover_interrupted() -> None:
    """Jobs left 'running' by a crashed process are NOT retried (could double-post)."""
    with _DB_LOCK, _conn() as c:
        c.execute("UPDATE jobs SET status='failed', error='Interrupted while running; check the "
                  "platform before retrying to avoid a duplicate post.' WHERE status='running'")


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
#   Layout: hero banner with channel status  ->  Compose | Queue | Media | Accounts tabs.
#   Compose is two columns: the steps on the left, a live preview + publish panel on the right.
# --------------------------------------------------------------------------------------
PLATFORM_ICONS = {"Instagram": "📸", "Facebook Page": "📘", "LinkedIn": "💼"}
FORMAT_LABELS = {"Post": "🖼️ Post", "Reel": "🎬 Reel", "Carousel": "🎠 Carousel", "Story": "⏳ Story"}
FORMAT_HELP = {
    "Post": "One image or one video.",
    "Reel": "One video, published to the platform's short-video surface.",
    "Carousel": "2-10 items (LinkedIn up to 20), in the order you pick them.",
    "Story": "One image or video that disappears after 24 hours. Not available on LinkedIn.",
}
STATUS_ICONS = {"pending": "🕒", "running": "⏳", "published": "✅", "failed": "❌", "cancelled": "⛔"}
LOGIN_NAMES = {"meta": "Facebook", "linkedin": "LinkedIn"}
META_PLATFORMS = ["Instagram", "Facebook Page"]  # the default, easy path: one Facebook login

_CSS = """
<style>
.dsp-hero{background:linear-gradient(120deg,#0f1f33 0%,#1e3a5f 100%);border-radius:14px;padding:22px 28px;margin:0 0 18px 0;box-shadow:0 8px 24px rgba(15,31,51,.18)}
.dsp-hero h2{color:#fff !important;margin:0 0 4px 0;font-size:1.45rem;border:0;padding:0}
.dsp-hero p{color:#c7d4e6;margin:0;font-size:.92rem;line-height:1.5}
.dsp-chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
.dsp-chip{display:inline-flex;align-items:center;gap:6px;padding:4px 12px;border-radius:999px;font-size:.78rem;font-weight:600;background:rgba(255,255,255,.08);color:#aebedb;border:1px solid rgba(255,255,255,.16)}
.dsp-chip.on{background:rgba(34,197,94,.18);border-color:rgba(134,239,172,.55);color:#bbf7d0}
.dsp-step{display:flex;align-items:center;gap:10px;font-weight:700;margin:6px 0 8px 0;font-size:1rem}
.dsp-step b{display:inline-flex;flex:0 0 24px;height:24px;border-radius:50%;background:#2563eb;color:#fff;align-items:center;justify-content:center;font-size:.8rem}
.dsp-pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:.74rem;font-weight:700;letter-spacing:.3px}
.dsp-pill.on{background:#eafaf0;color:#15803d;border:1px solid #bfe8cf}
.dsp-pill.off{background:#eef2f7;color:#52657a;border:1px solid #e3e9f0}
.dsp-pill.warn{background:#fff7e6;color:#b45309;border:1px solid #f3d9a8}
.dsp-pv-head{display:flex;align-items:center;gap:10px;margin-bottom:10px}
.dsp-avatar{width:38px;height:38px;border-radius:50%;background:linear-gradient(135deg,#2563eb,#7c3aed);color:#fff;display:flex;align-items:center;justify-content:center;font-weight:700}
.dsp-pv-sub{font-size:.76rem;opacity:.65}
.dsp-pv-empty{border:1.5px dashed rgba(128,128,128,.45);border-radius:10px;padding:34px 10px;text-align:center;opacity:.65;font-size:.88rem;margin-bottom:8px}
.dsp-pv-caption{white-space:pre-wrap;word-break:break-word;font-size:.92rem;line-height:1.5;margin-top:8px}
</style>
"""


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def _step(n: int, title: str) -> str:
    return f'<div class="dsp-step"><b>{n}</b><span>{_esc(title)}</span></div>'


def _common_timezones() -> list[str]:
    return ["UTC", "Asia/Karachi", "Asia/Dubai", "Asia/Kolkata", "Europe/London",
            "Europe/Berlin", "America/New_York", "America/Chicago",
            "America/Los_Angeles", "Australia/Sydney"]


def _platform_for_connect(label: str) -> str:
    """Maps a UI platform label to the account-table platform key used for login
    (Instagram and Facebook Page share one Meta login)."""
    return "Facebook Page" if label == "Facebook Page" else label


def _oauth_login_group(label: str) -> str:
    return "meta" if label in ("Instagram", "Facebook Page") else "linkedin"


def _external_markdown_link(label: str, url: str) -> str:
    safe_url = quote(url, safe=":/?&=._-~%+")
    return f"[{label}](<{safe_url}>)"


def _legacy_secret_connected(label: str) -> bool:
    """True if a pre-issued token (not from the Login buttons) is set in secrets."""
    s = _load_secrets()
    if label == "Instagram":
        return bool(s.get("META_ACCESS_TOKEN")) and bool(s.get("INSTAGRAM_USER_ID"))
    if label == "Facebook Page":
        return bool(s.get("FACEBOOK_PAGE_ACCESS_TOKEN")) and bool(s.get("FACEBOOK_PAGE_ID"))
    if label == "LinkedIn":
        return bool(s.get("LINKEDIN_ACCESS_TOKEN")) and bool(s.get("LINKEDIN_AUTHOR_URN"))
    return False


def _status_for(label: str, owner: str) -> dict[str, Any]:
    """Connection state of one platform for one user (name shown on the channel card)."""
    acct = get_account(_platform_for_connect(label), owner=owner)
    if acct:
        extra = acct.get("extra", {})
        name = extra.get("page_name") or extra.get("name") or "Connected account"
        if label == "Instagram" and extra.get("username"):
            name = "@" + extra["username"]
        return {"connected": True, "name": name, "legacy": False,
                "expires_at": acct.get("expires_at") if label == "LinkedIn" else None}
    # Pre-issued secrets are one shared identity: only offered in legacy single-owner mode.
    if owner == _SINGLE_OWNER and _legacy_secret_connected(label):
        return {"connected": True, "name": "Pre-issued secret", "legacy": True, "expires_at": None}
    return {"connected": False, "name": "", "legacy": False, "expires_at": None}


def is_connected(label: str, owner: str = _SINGLE_OWNER) -> bool:
    """True once `label` can actually publish for this user."""
    return _status_for(label, owner)["connected"]


def _oauth_ready(group: str) -> bool:
    """True when the 'Log in with ...' button can work (app credentials + redirect URI)."""
    if not _cfg("OAUTH_REDIRECT_URI"):
        return False
    if group == "meta":
        return bool(_cfg("META_APP_ID") and _cfg("META_APP_SECRET"))
    return bool(_cfg("LINKEDIN_CLIENT_ID") and _cfg("LINKEDIN_CLIENT_SECRET"))


def _flash(kp: str, level: str, text: str) -> None:
    """Show a message on the next rerun (st.rerun() would otherwise swallow it)."""
    st.session_state.setdefault(f"{kp}_flash", []).append((level, text))


def _oauth_link(kp: str, owner: str, group: str) -> str | None:
    """Login URL for this user, created once and reused for 10 minutes so every rerun
    doesn't mint (and store) a new state."""
    ss = st.session_state
    cached = ss.get(f"{kp}_oauth_link_{group}")
    if cached and time.time() - cached[1] < 600:
        return cached[0]
    try:
        state = new_oauth_state(owner, group)
        url = meta_authorize_url(state) if group == "meta" else linkedin_authorize_url(state)
    except Exception as exc:
        st.error(f"Can't start login: {exc}")
        return None
    ss[f"{kp}_oauth_link_{group}"] = (url, time.time())
    return url


def _handle_oauth_callback(kp: str, owner: str) -> None:
    """Finish a 'Log in with ...' round trip (?code=&state= in the URL)."""
    qp = st.query_params
    if "state" not in qp or ("code" not in qp and "error" not in qp):
        return
    state, code = qp.get("state", ""), qp.get("code", "")
    problem = qp.get("error_description") or qp.get("error") or ""
    st.query_params.clear()
    rec = consume_oauth_state(state)
    if rec is None or rec["owner"] != owner:
        _flash(kp, "error", "This login link expired, was already used, or was started by a "
                            "different user. Please click the login button again.")
        return
    if problem or not code:
        _flash(kp, "warning", f"Login was cancelled or refused{': ' + problem if problem else ''}.")
        return
    try:
        if rec["group"] == "meta":
            pages = complete_meta_login(code)["pages"]
            if len(pages) == 1:
                _flash(kp, "success", connect_meta_page(pages[0], owner=owner))
            else:
                st.session_state[f"{kp}_pending_meta_pages"] = pages
                _flash(kp, "info", "Several Facebook Pages found: choose which one to connect.")
        else:
            _flash(kp, "success", complete_linkedin_login(code, owner=owner))
    except Exception as exc:
        _flash(kp, "error", f"Login failed: {exc}")


# ---------------------------------------------------------------- header + channels
def _hero(user_label: str, statuses: dict[str, dict[str, Any]], allowed: list[str]) -> None:
    who = f"Publishing as <b>{_esc(user_label)}</b>. " if user_label else ""
    chips = "".join(
        f'<span class="dsp-chip{" on" if statuses[p]["connected"] else ""}">'
        f'{PLATFORM_ICONS.get(p, "")} {_esc(p)} · '
        f'{"connected" if statuses[p]["connected"] else "not connected"}</span>'
        for p in allowed)
    st.markdown(
        f'<div class="dsp-hero"><h2>📣 Publish</h2>'
        f'<p>{who}Post what you generated to your own social accounts, now or on a schedule.</p>'
        f'<div class="dsp-chips">{chips}</div></div>', unsafe_allow_html=True)


def _expiry_note(expires_at: str | None) -> str:
    dt = parse_iso(expires_at)
    if not dt:
        return ""
    days = (dt - utcnow()).days
    if days < 0:
        return ":red[Token expired: log in again]"
    if days <= 14:
        return f":orange[Log in again within {days} day{'s' if days != 1 else ''}]"
    return f"Token valid for about {days} days"


def _channel_cards(kp: str, owner: str, allowed: list[str],
                   statuses: dict[str, dict[str, Any]], is_admin: bool,
                   login_buttons: bool = True) -> None:
    cols = st.columns(len(allowed))
    for col, label in zip(cols, allowed):
        s, group = statuses[label], _oauth_login_group(label)
        with col, st.container(border=True):
            st.markdown(f"**{PLATFORM_ICONS.get(label, '')} {label}**")
            if s["connected"]:
                st.markdown('<span class="dsp-pill on">● Connected</span>', unsafe_allow_html=True)
                st.caption(s["name"])
                note = _expiry_note(s["expires_at"])
                if note:
                    st.caption(note)
                if not s["legacy"] and st.button("Disconnect", key=f"{kp}_disc_{label}",
                                                 use_container_width=True):
                    try:
                        delete_account(_platform_for_connect(label), owner=owner)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Couldn't disconnect: {exc}")
            else:
                st.markdown('<span class="dsp-pill off">Not connected</span>', unsafe_allow_html=True)
                if not login_buttons:
                    st.caption("Use the login button above.")
                elif _oauth_ready(group):
                    url = _oauth_link(kp, owner, group)
                    if url:
                        st.link_button(f"Log in with {LOGIN_NAMES[group]}", url,
                                       type="primary", use_container_width=True)
                    if label == "Instagram":
                        st.caption("Uses the Facebook Page your Instagram Professional account is linked to.")
                else:
                    st.caption("One-click login isn't set up. " + (
                        "Add your app keys in the “App keys” tab below, or paste a token."
                        if is_admin else "Ask your administrator, or paste a token below."))


def _page_picker(kp: str, owner: str) -> None:
    ss = st.session_state
    pages = ss.get(f"{kp}_pending_meta_pages")
    if not pages:
        return
    with st.container(border=True):
        st.markdown("**Choose which Facebook Page to connect**")
        names = [f'{p["name"]} (id {p["id"]})' for p in pages]
        idx = st.selectbox("Page", range(len(names)), format_func=lambda i: names[i],
                           key=f"{kp}_page_pick")
        c1, c2 = st.columns(2)
        if c1.button("Connect this Page", key=f"{kp}_page_confirm", type="primary",
                     use_container_width=True):
            try:
                msg = connect_meta_page(pages[idx], owner=owner)
                del ss[f"{kp}_pending_meta_pages"]
                _flash(kp, "success", msg)
                st.rerun()
            except Exception as exc:
                st.error(f"Couldn't finish connecting: {exc}")
        if c2.button("Cancel", key=f"{kp}_page_cancel", use_container_width=True):
            del ss[f"{kp}_pending_meta_pages"]
            st.rerun()


def _credentials_forms(kp: str, owner: str, allowed: list[str], is_admin: bool) -> None:
    """Paste-a-token connection (per user) and, for admins, the developer-app keys that
    switch on the Login buttons. Passwords are never requested."""
    has_meta = any(p in allowed for p in ("Instagram", "Facebook Page"))
    has_li = "LinkedIn" in allowed
    titles = ([("meta", "Facebook + Instagram token")] if has_meta else []) + \
             ([("li", "LinkedIn token")] if has_li else []) + \
             ([("keys", "App keys (admin)")] if is_admin else [])
    if not titles:
        return
    tabs = dict(zip([k for k, _ in titles], st.tabs([t for _, t in titles])))

    if "meta" in tabs:
        with tabs["meta"]:
            st.caption("Paste a Facebook access token with pages_show_list, pages_manage_posts, "
                       "pages_read_engagement, instagram_basic and instagram_content_publish. "
                       "A user token lets you pick a Page; a Page token connects it directly. "
                       "One token links the Page and its Instagram account.")
            with st.form(f"{kp}_meta_tok_form", clear_on_submit=True):
                token = st.text_input("Access token", type="password")
                go = st.form_submit_button("Verify & connect")
            if go:
                token = token.strip()
                if not token:
                    st.warning("Paste an access token first.")
                else:
                    try:
                        pages = discover_meta_pages(token)
                        if len(pages) == 1:
                            _flash(kp, "success", connect_meta_page(pages[0], owner=owner))
                        else:
                            st.session_state[f"{kp}_pending_meta_pages"] = pages
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Couldn't verify token: {str(exc).replace(token, '***')}")

    if "li" in tabs:
        with tabs["li"]:
            st.caption("Paste a LinkedIn access token with w_member_social (plus openid/profile "
                       "so your profile can be detected). To post as a Company Page enter its "
                       "URN (urn:li:organization:123) and use a token with w_organization_social.")
            with st.form(f"{kp}_li_tok_form", clear_on_submit=True):
                token = st.text_input("Access token", type="password")
                urn = st.text_input("Author URN (optional)", placeholder="urn:li:person:abc123")
                go = st.form_submit_button("Verify & connect")
            if go:
                token = token.strip()
                if not token:
                    st.warning("Paste an access token first.")
                else:
                    try:
                        _flash(kp, "success", connect_linkedin_token(token, urn, owner=owner))
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Couldn't verify token: {str(exc).replace(token, '***')}")

    if "keys" in tabs:
        with tabs["keys"]:
            st.caption("App-wide: these developer-app keys turn on the one-click login buttons "
                       "for EVERY user. Leave a field empty to keep what's saved. Stored encrypted.")
            fields = [("OAUTH_REDIRECT_URI", "Redirect URI (this app's public URL)", False)]
            if has_meta:
                fields += [("META_APP_ID", "Meta App ID", False),
                           ("META_APP_SECRET", "Meta App Secret", True)]
            if has_li:
                fields += [("LINKEDIN_CLIENT_ID", "LinkedIn Client ID", False),
                           ("LINKEDIN_CLIENT_SECRET", "LinkedIn Client Secret", True)]
            with st.form(f"{kp}_appkeys_form", clear_on_submit=True):
                values = {}
                for name, text, secret in fields:
                    tag = " (saved)" if _cfg(name) else ""
                    values[name] = st.text_input(text + tag, type="password" if secret else "default",
                                                 key=f"{kp}_cfg_{name}")
                saved = st.form_submit_button("Save app keys")
            if saved:
                try:
                    for name, value in values.items():
                        if value.strip():
                            save_setting(name, value.strip())
                    _flash(kp, "success", "App keys saved.")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Couldn't save: {exc}")


def _accounts_view(kp: str, owner: str, allowed: list[str],
                   statuses: dict[str, dict[str, Any]], is_admin: bool) -> None:
    st.caption("These connections belong to you alone: other people using this app connect "
               "their own. You log in on the platform's own page (or paste a token); this app "
               "never sees or stores your social-media password, only the encrypted token.")
    big = (not any(s["connected"] for s in statuses.values()) and _oauth_ready("meta")
           and any(p in allowed for p in META_PLATFORMS))
    if big:
        url = _oauth_link(kp, owner, "meta")
        if url:
            st.link_button("Log in with Facebook: connects Facebook + Instagram", url,
                           type="primary", use_container_width=True)
            st.caption("You sign in on Facebook's own page and are sent back. Your Instagram "
                       "must be a Professional account linked to your Facebook Page.")
    _channel_cards(kp, owner, allowed, statuses, is_admin, login_buttons=not big)

    if is_admin and owner != _SINGLE_OWNER and legacy_connections_available(owner):
        with st.container(border=True):
            st.markdown("**Accounts from the old shared setup were found**")
            st.caption("Before each user had their own login, one set of accounts was shared. "
                       "You can move those accounts, their queued posts and media to your login.")
            if st.button("Move them to my account", key=f"{kp}_adopt"):
                n = adopt_legacy_accounts(owner)
                _flash(kp, "success", f"Moved {n} connected account(s) to your login.")
                st.rerun()

    st.markdown("**Or connect with an access token**")
    _credentials_forms(kp, owner, allowed, is_admin)


# ---------------------------------------------------------------- media helpers
def _upload_form(kp: str, owner: str, where: str) -> list[str]:
    """Upload files to Cloudinary + this user's library. Returns the new asset ids."""
    new_ids: list[str] = []
    with st.form(f"{kp}_media_upload_form_{where}", clear_on_submit=True):
        uploads = st.file_uploader(
            "Choose image or video files (up to 100 MB each)",
            type=["jpg", "jpeg", "png", "gif", "mp4", "mov", "m4v"],
            accept_multiple_files=True, key=f"{kp}_media_uploads_{where}")
        save = st.form_submit_button("Save to my media library")
    if save:
        if not uploads:
            st.warning("Choose at least one media file.")
        for f in uploads or []:
            try:
                asset = upload_media_asset(f.name, f.getvalue(), f.type or "", owner=owner)
                new_ids.append(asset["asset_id"])
                st.success(f"Saved {asset['filename']} to your media library.")
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                st.error(f"{f.name}: {exc}")
    return new_ids


def _collect_media(kp: str, owner: str) -> list[dict[str, str]]:
    """Library picks (in the order chosen) followed by pasted URLs."""
    ss = st.session_state
    by_id = {a["asset_id"]: a for a in list_media_assets(owner=owner)}
    items = [media_item(by_id[i]["url"], by_id[i]["media_type"])
             for i in ss.get(f"{kp}_lib_pick", []) if i in by_id]
    for line in (ss.get(f"{kp}_urls") or "").splitlines():
        if line.strip():
            items.append(media_item(line.strip()))
    return items


def _load_generated(kp: str, owner: str, item: dict[str, Any]) -> None:
    """Button callback: copy a generated post into the composer (caption + designed images)."""
    ss = st.session_state
    msgs: list[tuple[str, str]] = []
    ss[f"{kp}_caption"] = item.get("caption", "") or ""
    images = item.get("images") or []
    if callable(images):
        try:
            images = images()
        except Exception as exc:
            images = []
            msgs.append(("warning", f"Caption loaded, but the design couldn't be rendered: {exc}"))
    if images:
        if not cloudinary_configured():
            msgs.append(("warning", "Caption loaded. To attach the designed images, add the "
                                    "Cloudinary keys so they can be hosted for the platforms."))
        else:
            ids: list[str] = []
            for name, data in images:
                try:
                    ids.append(upload_media_asset(name, data, "", owner=owner)["asset_id"])
                except Exception as exc:
                    msgs.append(("error", f"{name}: {exc}"))
            if ids:
                ss[f"{kp}_lib_pick"] = ids
                ss[f"{kp}_urls"] = ""
                ss[f"{kp}_format"] = "Carousel" if len(ids) > 1 else "Post"
    if not any(level == "error" for level, _ in msgs):
        msgs.append(("success", f"Loaded “{item.get('label', 'post')}” into the composer."))
    ss[f"{kp}_msgs"] = msgs


def _quick_post(kp: str, owner: str, connected: list[str], item: dict[str, Any]) -> None:
    """One-click path: publish a generated post (caption + images) to every connected
    platform right now. Images are hosted via the user's media library first."""
    ss = st.session_state
    msgs: list[tuple[str, str]] = []
    try:
        caption = (item.get("caption") or "").strip()
        images = item.get("images") or []
        if callable(images):
            images = images()
        media: list[dict[str, str]] = []
        if images:
            if not cloudinary_configured():
                raise RuntimeError("Posting images needs the Cloudinary keys (CLOUDINARY_CLOUD_NAME, "
                                   "CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET) so the platforms can fetch them.")
            for name, data in images:
                asset = upload_media_asset(name, data, "", owner=owner)
                media.append(media_item(asset["url"], asset["media_type"]))
        fmt = "Carousel" if len(media) > 1 else "Post"
        for p in connected:
            try:
                validate_job(p, fmt, media, caption)
                jid = enqueue(p, fmt, caption, media, utcnow(), owner=owner)
                msgs.append(("success", f"{p}: publishing now (job #{jid}). Track it in the Queue tab."))
            except ValueError as exc:
                msgs.append(("warning", f"{p} skipped: {exc}"))
            except Exception as exc:
                msgs.append(("error", f"{p}: {exc}"))
    except Exception as exc:
        msgs.append(("error", str(exc)))
    ss[f"{kp}_qmsgs"] = msgs


def _submit(kp: str, owner: str, connected: list[str]) -> None:
    """Publish/Schedule button callback (runs before the rerun, so it may reset widgets)."""
    ss = st.session_state
    msgs: list[tuple[str, str]] = []
    try:
        picked = [p for p in connected if ss.get(f"{kp}_pf_{p}")]
        fmt = ss[f"{kp}_format"]
        items = _collect_media(kp, owner)
        caption = (ss.get(f"{kp}_caption") or "").strip()
        if not picked:
            raise ValueError("Pick at least one platform.")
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
                jid = enqueue(p, fmt, caption, items, when, owner=owner)
                msgs.append(("success", f"{p}: queued as job #{jid}, publishes at "
                                        f"{fmt_local(iso(when), ss[f'{kp}_tz'])}."))
            except Exception as exc:
                msgs.append(("error", f"{p}: {exc}"))
        ss[f"{kp}_confirm"] = False
    except Exception as exc:
        msgs.append(("error", str(exc)))
    ss[f"{kp}_msgs"] = msgs


# ---------------------------------------------------------------- compose tab
def _preview(user_label: str, picked: list[str], media: list[dict[str, str]], caption: str) -> None:
    with st.container(border=True):
        name = user_label or "Your account"
        where = " · ".join(picked) if picked else "No platform selected"
        st.markdown(
            f'<div class="dsp-pv-head"><div class="dsp-avatar">{_esc(name[:1].upper())}</div>'
            f'<div><b>{_esc(name)}</b><div class="dsp-pv-sub">{_esc(where)} · Just now</div></div></div>',
            unsafe_allow_html=True)
        if media:
            first = media[0]
            try:
                (st.video if first["type"] == "video" else st.image)(first["url"])
            except Exception:
                st.caption("Preview unavailable for this file.")
            if len(media) > 1:
                st.caption(f"1 of {len(media)} · carousel order")
                try:
                    st.image([m["url"] for m in media[1:6] if m["type"] == "image"], width=64)
                except Exception:
                    pass
        else:
            st.markdown('<div class="dsp-pv-empty">Your image or video appears here</div>',
                        unsafe_allow_html=True)
        st.markdown(f'<div class="dsp-pv-caption">{_esc(caption) if caption.strip() else "Your caption appears here…"}</div>',
                    unsafe_allow_html=True)


def _compose_tab(kp: str, owner: str, allowed: list[str], connected: list[str],
                 user_label: str, default_tz: str,
                 content_provider: Callable[[], list[dict[str, Any]]] | None) -> None:
    ss = st.session_state
    items: list[dict[str, Any]] = []
    if content_provider:
        try:
            items = content_provider() or []
        except Exception as exc:
            st.caption(f"Couldn't load your generated posts: {exc}")

    if items:
        with st.container(border=True):
            st.markdown("**⚡ Quick post: publish something you generated in one click**")
            qi = st.selectbox("Generated post", range(len(items)), key=f"{kp}_quick_pick",
                              format_func=lambda i: items[i]["label"], label_visibility="collapsed")
            qcap = (items[qi].get("caption") or "").strip().replace("\n", " ")
            st.caption(qcap[:220] + ("…" if len(qcap) > 220 else ""))
            names = " & ".join("Facebook" if p == "Facebook Page" else p for p in connected)
            st.button(f"🚀 Post to {names} now", type="primary", use_container_width=True,
                      key=f"{kp}_quick_go", on_click=_quick_post, args=(kp, owner, connected, items[qi]))
            for level, text in ss.pop(f"{kp}_qmsgs", []):
                getattr(st, level)(text)
            st.caption("Goes live immediately. Want to edit the caption or schedule it? Use the full composer below.")

    left, right = st.columns([3, 2], gap="large")

    # ------------------------------ left: the steps
    with left:
        st.markdown(_step(1, "Where to post"), unsafe_allow_html=True)
        pcols = st.columns(len(allowed))
        for col, label in zip(pcols, allowed):
            icon = PLATFORM_ICONS.get(label, "")
            if label in connected:
                col.checkbox(f"{icon} {label}", value=(label == connected[0]), key=f"{kp}_pf_{label}")
            else:
                col.checkbox(f"{icon} {label}", value=False, disabled=True, key=f"{kp}_pfx_{label}",
                             help="Not connected: add it in the Accounts tab.")
        picked = [p for p in connected if ss.get(f"{kp}_pf_{p}")]

        st.markdown(_step(2, "Format"), unsafe_allow_html=True)
        fmt = st.radio("Format", FORMATS, horizontal=True, key=f"{kp}_format",
                       format_func=lambda f: FORMAT_LABELS[f], label_visibility="collapsed")
        st.caption(FORMAT_HELP[fmt])

        st.markdown(_step(3, "Caption"), unsafe_allow_html=True)
        if items:
            with st.expander(f"✨ Edit something you generated first ({len(items)})"):
                idx = st.selectbox("Generated post", range(len(items)),
                                   format_func=lambda i: items[i]["label"], key=f"{kp}_gen_pick")
                preview = (items[idx].get("caption") or "").strip().replace("\n", " ")
                st.caption(preview[:220] + ("…" if len(preview) > 220 else ""))
                st.button("Load into composer", key=f"{kp}_gen_load", use_container_width=True,
                          on_click=_load_generated, args=(kp, owner, items[idx]))
        st.text_area("Caption", height=170, key=f"{kp}_caption", label_visibility="collapsed",
                     placeholder="Write the caption / post text. Ignored by Instagram and "
                                 "Facebook stories.")
        caption = ss.get(f"{kp}_caption", "") or ""
        limit = min([CAPTION_LIMITS[p] for p in picked], default=CAPTION_LIMITS["Instagram"])
        over = len(caption) > limit
        st.caption((":red[" if over else "") + f"{len(caption):,} / {limit:,} characters" +
                   ("]" if over else ""))

        st.markdown(_step(4, "Media"), unsafe_allow_html=True)
        if cloudinary_configured():
            with st.expander("⬆️ Upload new files"):
                new_ids = _upload_form(kp, owner, "compose")
                if new_ids:  # pre-select what was just uploaded (multiselect is created below)
                    ss[f"{kp}_lib_pick"] = list(ss.get(f"{kp}_lib_pick", [])) + new_ids
        else:
            st.caption("Uploads need the Cloudinary keys in the app's settings. You can still "
                       "paste public HTTPS links below.")
        assets = list_media_assets(owner=owner)
        by_id = {a["asset_id"]: a for a in assets}
        st.multiselect("From my media library", list(by_id), key=f"{kp}_lib_pick",
                       format_func=lambda i: f'{"🎬" if by_id[i]["media_type"] == "video" else "🖼️"} {by_id[i]["filename"]}',
                       placeholder="Choose files in the order they should appear")
        st.text_area("Or paste public HTTPS links (one per line)", key=f"{kp}_urls", height=80,
                     placeholder="https://your-domain.com/media/file.jpg",
                     help="Video links must end in .mp4, .mov or .m4v.")

    media = _collect_media(kp, owner)

    # ------------------------------ right: preview + publish
    with right:
        st.markdown(_step(5, "Preview"), unsafe_allow_html=True)
        _preview(user_label, picked, media, caption)

        st.markdown(_step(6, "When"), unsafe_allow_html=True)
        tzs = _common_timezones()
        if default_tz not in tzs:
            tzs = [default_tz] + tzs
        tz_name = st.selectbox("Timezone", tzs, index=tzs.index(default_tz), key=f"{kp}_tz")
        mode = st.radio("Publish", ["Now (automatic)", "Schedule for later"], horizontal=True,
                        key=f"{kp}_mode", label_visibility="collapsed")
        scheduling = mode.startswith("Schedule")
        if scheduling:
            default_dt = datetime.now(ZoneInfo(tz_name)) + timedelta(hours=1)
            d1, d2 = st.columns(2)
            d1.date_input("Date", default_dt.date(), key=f"{kp}_date")
            d2.time_input("Time", default_dt.time().replace(second=0, microsecond=0),
                          key=f"{kp}_time", step=60)

        issues: list[str] = [] if picked else ["Pick at least one platform."]
        for p in picked:
            try:
                validate_job(p, fmt, media, caption)
            except ValueError as exc:
                issues.append(f"**{p}**: {exc}")
        if issues:
            st.warning("Before you can post:\n\n" + "\n".join(f"- {i}" for i in issues))
        else:
            st.success(f"Ready for {', '.join(picked)}.")

        st.checkbox("I've checked the caption and media: this goes live.", key=f"{kp}_confirm")
        label = "Schedule post" if scheduling else (
            f"Publish now to {len(picked)} platform{'s' if len(picked) != 1 else ''}")
        st.button(label, type="primary", use_container_width=True, key=f"{kp}_submit",
                  disabled=bool(issues) or not ss.get(f"{kp}_confirm"),
                  on_click=_submit, args=(kp, owner, connected))
        for level, text in ss.pop(f"{kp}_msgs", []):
            getattr(st, level)(text)
        st.caption("Publishing is live and often can't be undone through the API. "
                   "Try a private/test account first.")

        if picked:
            with st.expander("Prefer to finish it yourself on the platform?"):
                st.caption("Opens the platform's own site (you may need to sign in there). "
                           "It can't auto-attach media, so you attach it yourself.")
                for p in picked:
                    st.markdown(_external_markdown_link(
                        f"Open {p}", platform_open_url(p, fmt, owner=owner)))
                    st.caption(open_instructions(p, fmt))


# ---------------------------------------------------------------- queue + media tabs
def _queue_view(kp: str, owner: str, tz_name: str) -> None:
    jobs = list_jobs(owner=owner)
    if not jobs:
        st.info("Nothing queued yet. Compose a post and it will show up here with its timestamps.")
        return
    counts = Counter(j["status"] for j in jobs)
    m1, m2, m3 = st.columns(3)
    m1.metric("Scheduled", counts["pending"] + counts["running"])
    m2.metric("Published", counts["published"])
    m3.metric("Failed", counts["failed"])
    show = st.radio("Show", ["All", "Scheduled", "Published", "Failed"], horizontal=True,
                    key=f"{kp}_qfilter", label_visibility="collapsed")
    wanted = {"All": None, "Scheduled": ("pending", "running"), "Published": ("published",),
              "Failed": ("failed", "cancelled")}[show]
    for j in [j for j in jobs if wanted is None or j["status"] in wanted][:40]:
        with st.container(border=True):
            c1, c2 = st.columns([5, 2])
            c1.markdown(f"**{STATUS_ICONS.get(j['status'], '')} {PLATFORM_ICONS.get(j['platform'], '')} "
                        f"{j['platform']}** · {j['format']} · job #{j['id']}")
            if j["status"] == "published":
                c1.caption(f"Published {fmt_local(j['published_at'], tz_name)}")
            else:
                c1.caption(f"{j['status'].capitalize()} · scheduled for "
                           f"{fmt_local(j['scheduled_at'], tz_name)}")
            snippet = (j["caption"] or "").strip().replace("\n", " ")
            if snippet:
                c1.write(snippet[:140] + ("…" if len(snippet) > 140 else ""))
            if j["error"] and j["status"] != "published":
                c1.markdown(f":red[{(j['error'] or '')[:200]}]")
            if j["status"] == "pending":
                c2.button("Cancel", key=f"{kp}_cancel_{j['id']}", use_container_width=True,
                          on_click=cancel_job, args=(int(j["id"]), owner))
            elif j["status"] in ("failed", "cancelled"):
                c2.button("Retry", key=f"{kp}_retry_{j['id']}", use_container_width=True,
                          on_click=retry_job, args=(int(j["id"]), owner))
            with st.expander("Timestamps, log & API result"):
                st.caption(f"Created {fmt_local(j['created_at'], tz_name)} · "
                           f"started {fmt_local(j['started_at'], tz_name) or '-'} · "
                           f"attempts {j['attempts']}")
                st.code(j["log"] or "(no events yet)")
                if j["result_json"]:
                    st.json(json.loads(j["result_json"]))


def _media_tab(kp: str, owner: str) -> None:
    st.caption("Uploads are stored in Cloudinary and are publicly reachable by the connected "
               "social platforms. Don't upload confidential or client-sensitive media.")
    if cloudinary_configured():
        _upload_form(kp, owner, "library")
    else:
        st.info("To enable uploads, add CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY and "
                "CLOUDINARY_API_SECRET to the app's deployment secrets.")
    assets = list_media_assets(owner=owner)
    if not assets:
        st.caption("Your saved uploads will appear here.")
        return
    st.markdown(f"**My media ({len(assets)})**")
    for start in range(0, len(assets), 4):
        cols = st.columns(4)
        for col, asset in zip(cols, assets[start:start + 4]):
            with col, st.container(border=True):
                if asset["media_type"] == "image":
                    try:
                        st.image(asset["url"], use_container_width=True)
                    except Exception:
                        st.caption("Preview unavailable")
                else:
                    st.markdown("🎬 **Video**")
                st.caption(f"{asset['filename']} · {asset['bytes'] / 1_000_000:.1f} MB")
                st.markdown(_external_markdown_link("Open", asset["url"]))


# ---------------------------------------------------------------- who is signed in
def _session_identity() -> dict[str, Any] | None:
    """The user the host app signed in (login_app stores it in st.session_state), so the
    host doesn't have to pass anything. None when nobody is signed in (standalone use)."""
    row = st.session_state.get("auth_user_row")
    if not row:
        return None
    uid = row.get("advisor_id") or row.get("id")
    if uid is None:
        return None
    return {"owner": f"advisor-{uid}", "advisor_id": row.get("advisor_id"),
            "label": row.get("full_name") or row.get("username") or "",
            "is_admin": row.get("role") == "admin"}


def _default_generated_posts(advisor_id: Any) -> list[dict[str, Any]]:
    """What this app's user generated: designs from Design Post (caption + rendered images)
    first, then their saved text posts. Anything unavailable is skipped, never fatal."""
    items: list[dict[str, Any]] = []
    batch = st.session_state.get("batch")
    if batch:
        try:
            import post_studio as ps
            from post_studio_ai import _caption_text, _writeback

            _writeback(st.session_state)  # pick up edits made in the design editor

            def _images(car: Any, n: int) -> Callable[[], list[tuple[str, bytes]]]:
                def render() -> list[tuple[str, bytes]]:
                    out = []
                    for j, image in enumerate(ps.render_carousel(car, 1.0)):
                        data, _mime, ext = ps.export_image(image, "PNG")
                        out.append((f"post_{n:02d}_{j + 1:02d}.{ext}", data))
                    return out
                return render

            for i, car in enumerate(batch["posts"]):
                slides = len(car.slides)
                label = f"Design {i + 1}" + (f" (carousel, {slides} slides)" if slides > 1 else "")
                items.append({"label": label, "caption": _caption_text(batch, i),
                              "images": _images(car, i + 1)})
        except Exception:
            pass
    if advisor_id is not None:
        try:
            import db
            rows = db.fetch_all(
                """SELECT gp.id, gp.post_text, gb.category, gb.created_at
                   FROM generated_posts gp JOIN generation_batches gb ON gb.id = gp.batch_id
                   WHERE gb.advisor_id = %s
                   ORDER BY gb.created_at DESC, gp.post_index ASC LIMIT 25""", (advisor_id,))
            for r in rows:
                day = r["created_at"].strftime("%d %b") if hasattr(r["created_at"], "strftime") else ""
                items.append({"label": f"Text post #{r['id']} · {r['category']} · {day}",
                              "caption": r["post_text"], "images": []})
        except Exception:
            pass
    return items


# ---------------------------------------------------------------- entry point
def render_direct_social_publisher(
    key_prefix: str = "dsp",
    platforms: list[str] | None = None,
    default_tz: str = "UTC",
    show_header: bool = True,
    auto_refresh_seconds: int = 10,
    owner: str | None = None,
    user_label: str | None = None,
    is_admin: bool | None = None,
    content_provider: Callable[[], list[dict[str, Any]]] | None = None,
) -> None:
    """
    Embed in your Streamlit app. Safe to call on every rerun and from several pages.

    All four of these are optional: by default the signed-in user is detected from
    st.session_state["auth_user_row"] (set by login_app), so `render_direct_social_publisher()`
    alone is enough. Pass them only to override.
    owner            : id of the user. Connections, queue and media are private to this value.
                       With nobody signed in, the legacy single-owner mode (shared accounts).
    user_label       : name shown in the header and the preview card.
    is_admin         : lets this user edit the app-wide developer keys (Accounts -> App keys).
    content_provider : callable returning the user's generated posts; see module docstring.
                       Default: their designs in Design Post plus their saved text posts.
    key_prefix       : change if you render this component more than once on a page.
    platforms        : default is Facebook + Instagram; add "LinkedIn" to include it.
    auto_refresh_seconds : queue refresh interval (0 disables; needs Streamlit>=1.37).
    """
    if st is None:
        raise RuntimeError("streamlit is not installed")
    kp = key_prefix
    allowed = platforms or META_PLATFORMS
    ss = st.session_state
    me = _session_identity()
    owner = owner or (me["owner"] if me else _SINGLE_OWNER)
    if user_label is None:
        user_label = me["label"] if me else ""
    if is_admin is None:
        is_admin = me["is_admin"] if me else True
    if content_provider is None and me:
        content_provider = lambda: _default_generated_posts(me["advisor_id"])  # noqa: E731

    start_scheduler()
    st.markdown(_CSS, unsafe_allow_html=True)
    _handle_oauth_callback(kp, owner)

    statuses = {p: _status_for(p, owner) for p in allowed}
    connected = [p for p in allowed if statuses[p]["connected"]]

    if show_header:
        _hero(user_label, statuses, allowed)
    for level, text in ss.pop(f"{kp}_flash", []):
        getattr(st, level)(text)
    _page_picker(kp, owner)

    # ---------------- Not connected yet: onboarding only ----------------
    if not connected:
        st.markdown("#### Connect your social accounts to start posting")
        _accounts_view(kp, owner, allowed, statuses, is_admin)
        return

    tab_compose, tab_queue, tab_media, tab_accounts = st.tabs(
        ["✍️ Compose", "🗓️ Queue", "🖼️ Media", "🔗 Accounts"])

    with tab_compose:
        _compose_tab(kp, owner, allowed, connected, user_label, default_tz, content_provider)

    with tab_queue:
        tz_name = ss.get(f"{kp}_tz", default_tz)
        view = _queue_view
        if auto_refresh_seconds and hasattr(st, "fragment"):
            view = st.fragment(run_every=auto_refresh_seconds)(_queue_view)
        view(kp, owner, tz_name)
        st.caption("The scheduler runs inside the server; jobs publish even if you close the tab.")

    with tab_media:
        _media_tab(kp, owner)

    with tab_accounts:
        _accounts_view(kp, owner, allowed, statuses, is_admin)
        if len(connected) < len(allowed):
            st.caption("Not yet connected: " + ", ".join(p for p in allowed if p not in connected) + ".")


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
        st.set_page_config(page_title="Direct Social Publisher", layout="wide")
        render_direct_social_publisher()