"""
Direct Social Publisher for Streamlit  (v3: "Login with ..." OAuth + scheduling + timestamps)
-------------------------------------------------------------------------------------------
Official Meta Graph API (Instagram + Facebook Pages) and LinkedIn REST APIs.
Everything here is free to use: Meta and LinkedIn do not charge for posting through their
APIs at normal volumes. The only "cost" is five minutes creating a free Developer App on
each platform (see OAUTH SETUP below) to get a Client ID/Secret — the same thing every
"Login with Facebook / LinkedIn" button on the internet requires.

What's new vs v2
  * Real "Login with Facebook/Instagram" and "Login with LinkedIn" buttons. Each user
    clicks Connect, authenticates on the platform's OWN login page, and is redirected
    back here with a token. This app NEVER sees, asks for, or stores anyone's password
    — that is the entire point of OAuth, and it's also the only flow Meta/LinkedIn allow
    for third-party posting apps. (A form that asked users to type their social-media
    password into this app would be a phishing pattern, rejected by every platform's
    terms of service, and is not something this module implements.)
  * Access tokens are stored per-user (keyed by the `owner` you pass in), encrypted at
    rest with Fernet (see APP_ENCRYPTION_KEY below), in the same SQLite file as the queue.
  * Falls back to the old single-account secrets (META_ACCESS_TOKEN, etc.) if a user
    hasn't connected their own account yet, so existing single-tenant deployments keep working.
  * Automatic posting: every post goes into a SQLite queue and a background scheduler
    publishes it at the scheduled time ("Publish now" = scheduled for this second).
  * Time stamping: created / scheduled / started / published timestamps are stored in
    UTC for every job and shown in the timezone you pick. Failed attempts are logged.
  * Formats: Post (image or video), Carousel (images; Instagram also allows videos),
    Story (image or video).  Reels are used for Instagram feed videos.
  * Multi-platform: tick several platforms and one job per platform is queued.

Embed in your existing Streamlit app
  from direct_social_publisher import render_direct_social_publisher, configure
  # optional, once at startup (otherwise st.secrets / env vars / ./social_queue.db are used):
  configure(db_path="/data/social_queue.db")
  # anywhere in your app (a page, tab, or sidebar section):
  render_direct_social_publisher(owner=st.session_state.get("user_id"))
  The module never calls st.set_page_config and prefixes every widget key, so it will not
  clash with your app. The scheduler thread is started lazily and shared by all sessions.

Run standalone
  streamlit run direct_social_publisher.py          # UI + in-process scheduler thread
  python direct_social_publisher.py --worker        # optional: always-on headless worker

IMPORTANT - scheduler lifetime
  The in-app scheduler thread only runs while the Streamlit server process is running.
  For reliable 24/7 auto-posting, deploy on a machine that stays on, or run the
  --worker command (e.g. systemd / Docker / pm2) next to the UI. Both share the same
  SQLite file (SCHEDULER_DB secret, default ./social_queue.db).

OAUTH SETUP (one-time, free)
  Meta (Instagram + Facebook):
    1. developers.facebook.com -> Create App -> type "Business" -> add the "Facebook Login
       for Business" product.
    2. Each user enters their own App ID / App Secret in the Connect accounts tab.
    3. Under Facebook Login -> Settings, add this app's deployed URL to "Valid OAuth
       Redirect URIs" and also put that exact URL in OAUTH_REDIRECT_URI below.
    4. The user connecting must be an admin of a Facebook Page (free to create) and, for
       Instagram, that Page must be linked to an Instagram Professional (Business/Creator,
       also free) account.
  LinkedIn:
    1. developer.linkedin.com -> Create App -> add the "Share on LinkedIn" and "Sign In
       with LinkedIn using OpenID Connect" products.
    2. Each user enters their own Client ID / Client Secret in the Connect accounts tab.
    3. Add the same OAUTH_REDIRECT_URI under Auth -> OAuth 2.0 settings -> Redirect URLs.

  The redirect URI and APP_ENCRYPTION_KEY are configured once by the app owner. User
  app credentials are stored encrypted per user in SCHEDULER_DB and never displayed
  after saving.

Secrets (.streamlit/secrets.toml)
  Required at app level:
    OAUTH_REDIRECT_URI        (this app's own public URL, e.g. https://yourapp.streamlit.app)
    APP_ENCRYPTION_KEY        (random string; generate with
                               python -c "from cryptography.fernet import Fernet;
                                          print(Fernet.generate_key().decode())")
  Each user enters their own Meta and/or LinkedIn OAuth App ID and secret in the
  Connect accounts tab. These are stored encrypted per user in SCHEDULER_DB; they are
  never displayed again after saving. Register OAUTH_REDIRECT_URI in each OAuth app.
  Required for the Media library:
    CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET
  Optional legacy fallback (single pre-issued account, no per-user login):
    META_ACCESS_TOKEN, INSTAGRAM_USER_ID,
    FACEBOOK_PAGE_ACCESS_TOKEN, FACEBOOK_PAGE_ID,
    LINKEDIN_ACCESS_TOKEN, LINKEDIN_AUTHOR_URN
  optional: META_GRAPH_VERSION, LINKEDIN_VERSION, SCHEDULER_DB

Media input: saved Cloudinary uploads or direct public HTTPS URLs (.jpg/.png/.gif
for images, .mp4/.mov/.m4v for video). Uploads are public and limited to 100 MB each.

Platform support matrix
  Instagram : post (image/video), reel (video, via the Reels container), carousel
              (2-10 images/videos), story (image/video)
  Facebook  : post (image/video), reel (video, via the Page /video_reels endpoint,
              separate from a regular video Post), carousel (2-10 images, no videos),
              story (image/video)
  LinkedIn  : post (image/video), reel (LinkedIn has no distinct Reels object, so this
              publishes the same way a video Post does), carousel (2-20 images)
              -- LinkedIn has no Stories API

"Open on <platform>" button
  Besides auto-publishing through the APIs above, each queued/composed item also gets
  an "Open <platform>" link to the platform's own site. The user may need to sign in
  there separately; connecting through OAuth does not sign in the user's browser.
  Links point to the appropriate starting surface (e.g. the account's own profile for
  Instagram, the Page itself for Facebook, LinkedIn's share box). Meta and LinkedIn do
  not publish an official way for an outside app to pre-fill a Reel/Post/Carousel
  composer with specific media, so this link opens the correct starting point and the
  UI tells the user which in-app button to press next (e.g. "+Create > Reel"); it does
  not and cannot auto-attach the media for them. Callers can customize
  OPEN_URL_OVERRIDES if Meta/LinkedIn publish a more specific URL later.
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


def configure(secrets: dict[str, Any] | None = None, db_path: str | None = None) -> None:
    """Optional. Override secrets (dict) and/or the SQLite path from your host app."""
    global _DB_PATH_OVERRIDE
    _SECRETS_CACHE.clear()
    if secrets:
        _SECRETS_CACHE.update(secrets)
    if db_path:
        _DB_PATH_OVERRIDE = db_path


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
        p = Path(".streamlit/secrets.toml")
        if p.exists():
            import tomllib
            data = tomllib.loads(p.read_text(encoding="utf-8"))
    for k, v in os.environ.items():  # env vars override / fill in
        if k.isupper() and k not in data:
            data[k] = v
    _SECRETS_CACHE.update(data)
    _SECRETS_CACHE["_loaded"] = True
    return _SECRETS_CACHE


def _required_secret(name: str) -> str:
    value = _load_secrets().get(name, "")
    if not value:
        raise RuntimeError(f"Missing secret {name}. Add it to .streamlit/secrets.toml.")
    return str(value)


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
        raise ValueError("Add at least one media URL.")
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
                      owner: str | None = None) -> dict[str, Any]:
    acct = get_account(owner, "Instagram")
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
                          owner: str | None = None) -> dict[str, Any]:
    acct = get_account(owner, "Facebook Page")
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
                     owner: str | None = None) -> dict[str, Any]:
    acct = get_account(owner, "LinkedIn")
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
                owner: str | None = None) -> dict[str, Any]:
    validate_job(platform, fmt, media, caption)
    if platform == "Instagram":
        return publish_instagram(fmt, media, caption, owner)
    if platform == "Facebook Page":
        return publish_facebook_page(fmt, media, caption, owner)
    return publish_linkedin(fmt, media, caption, owner)


# --------------------------------------------------------------------------------------
# Queue (SQLite) with timestamps
# --------------------------------------------------------------------------------------
_DB_LOCK = threading.Lock()
_WAKE = threading.Event()


def _db() -> sqlite3.Connection:
    path = _DB_PATH_OVERRIDE or str(_load_secrets().get("SCHEDULER_DB", "social_queue.db"))
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT, format TEXT, caption TEXT, media_json TEXT,
        status TEXT,               -- pending | running | published | failed | cancelled
        created_at TEXT, scheduled_at TEXT, started_at TEXT, published_at TEXT,
        attempts INTEGER DEFAULT 0, result_json TEXT, error TEXT, log TEXT DEFAULT '',
        owner TEXT)""")
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
    if "owner" not in cols:  # migrate DBs created by v2.0
        conn.execute("ALTER TABLE jobs ADD COLUMN owner TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS accounts(
        owner TEXT NOT NULL, platform TEXT NOT NULL,
        access_token_enc TEXT NOT NULL, extra_json TEXT DEFAULT '{}',
        connected_at TEXT, expires_at TEXT,
        PRIMARY KEY(owner, platform))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS oauth_apps(
        owner TEXT NOT NULL, provider TEXT NOT NULL,
        client_id_enc TEXT NOT NULL, client_secret_enc TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(owner, provider))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS media_assets(
        asset_id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL,
        media_type TEXT NOT NULL, url TEXT NOT NULL, bytes INTEGER NOT NULL,
        created_at TEXT NOT NULL)""")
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
# Per-user connected accounts: tokens only, encrypted at rest. No passwords are ever
# collected, transmitted, or stored by this module — see OAuth section below.
# --------------------------------------------------------------------------------------
def _owner_key(owner: str | None) -> str:
    return str(owner) if owner is not None else "__default__"


def _fernet():
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise RuntimeError("Encrypting tokens needs the 'cryptography' package: "
                           "pip install cryptography") from exc
    raw = str(_load_secrets().get("APP_ENCRYPTION_KEY", "")).encode()
    if not raw:
        raise RuntimeError(
            "Missing secret APP_ENCRYPTION_KEY. Generate one with:\n"
            "  python -c \"from cryptography.fernet import Fernet; "
            "print(Fernet.generate_key().decode())\"\n"
            "and add it to .streamlit/secrets.toml.")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw).digest()))


def save_account(owner: str | None, platform: str, access_token: str,
                 extra: dict[str, Any] | None = None, expires_at: datetime | None = None) -> None:
    """Stores (or replaces) one user's encrypted token for one platform."""
    enc = _fernet().encrypt(access_token.encode()).decode()
    with _DB_LOCK, _conn() as c:
        c.execute(
            "INSERT INTO accounts(owner,platform,access_token_enc,extra_json,connected_at,expires_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(owner,platform) DO UPDATE SET "
            "access_token_enc=excluded.access_token_enc, extra_json=excluded.extra_json, "
            "connected_at=excluded.connected_at, expires_at=excluded.expires_at",
            (_owner_key(owner), platform, enc, json.dumps(extra or {}),
             iso(utcnow()), iso(expires_at) if expires_at else None))


def get_account(owner: str | None, platform: str) -> dict[str, Any] | None:
    with _DB_LOCK, _conn() as c:
        row = c.execute("SELECT * FROM accounts WHERE owner=? AND platform=?",
                        (_owner_key(owner), platform)).fetchone()
    if not row:
        return None
    d = dict(row)
    d["access_token"] = _fernet().decrypt(d["access_token_enc"].encode()).decode()
    d["extra"] = json.loads(d["extra_json"] or "{}")
    return d


def delete_account(owner: str | None, platform: str) -> None:
    with _DB_LOCK, _conn() as c:
        c.execute("DELETE FROM accounts WHERE owner=? AND platform=?", (_owner_key(owner), platform))


def save_oauth_app(owner: str | None, provider: str, client_id: str,
                   client_secret: str | None) -> None:
    """Save a user's OAuth application credentials encrypted at rest."""
    if provider not in ("meta", "linkedin"):
        raise ValueError(f"Unsupported OAuth provider: {provider}")
    client_id = client_id.strip()
    client_secret = (client_secret or "").strip()
    if not client_id:
        raise ValueError("Enter the OAuth App ID / Client ID.")
    if not client_secret:
        existing = get_oauth_app(owner, provider)
        if not existing:
            raise ValueError("Enter the OAuth App Secret / Client Secret.")
        if client_id != existing["client_id"]:
            raise ValueError("Enter the new client secret when changing the client ID.")
        client_secret = existing["client_secret"]

    fernet = _fernet()
    client_id_enc = fernet.encrypt(client_id.encode()).decode()
    client_secret_enc = fernet.encrypt(client_secret.encode()).decode()
    with _DB_LOCK, _conn() as c:
        c.execute(
            """INSERT INTO oauth_apps(owner, provider, client_id_enc, client_secret_enc, updated_at)
               VALUES(?,?,?,?,?)
               ON CONFLICT(owner, provider) DO UPDATE SET
               client_id_enc=excluded.client_id_enc,
               client_secret_enc=excluded.client_secret_enc,
               updated_at=excluded.updated_at""",
            (_owner_key(owner), provider, client_id_enc, client_secret_enc, iso(utcnow())),
        )


def get_oauth_app(owner: str | None, provider: str) -> dict[str, str] | None:
    """Return one user's decrypted OAuth app credentials, if configured."""
    if provider not in ("meta", "linkedin"):
        raise ValueError(f"Unsupported OAuth provider: {provider}")
    with _DB_LOCK, _conn() as c:
        row = c.execute(
            "SELECT client_id_enc, client_secret_enc FROM oauth_apps WHERE owner=? AND provider=?",
            (_owner_key(owner), provider),
        ).fetchone()
    if not row:
        return None
    fernet = _fernet()
    return {
        "client_id": fernet.decrypt(row["client_id_enc"].encode()).decode(),
        "client_secret": fernet.decrypt(row["client_secret_enc"].encode()).decode(),
    }


def cloudinary_configured() -> bool:
    secrets = _load_secrets()
    return all(secrets.get(key) for key in (
        "CLOUDINARY_CLOUD_NAME", "CLOUDINARY_API_KEY", "CLOUDINARY_API_SECRET"))


def _cloudinary_signature(params: dict[str, str], api_secret: str) -> str:
    signed = "&".join(f"{key}={value}" for key, value in sorted(params.items()))
    return hashlib.sha1(f"{signed}{api_secret}".encode("utf-8")).hexdigest()


def upload_media_asset(
    owner: str | None,
    filename: str,
    content: bytes,
    content_type: str = "",
) -> dict[str, Any]:
    """Upload a supported image or video to Cloudinary and save it in this user's library."""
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

    owner_folder = hashlib.sha256(_owner_key(owner).encode("utf-8")).hexdigest()[:20]
    params = {
        "asset_folder": f"fca-marketing-app/{owner_folder}",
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
        "owner": _owner_key(owner),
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


def list_media_assets(owner: str | None = None) -> list[dict[str, Any]]:
    """Return saved media belonging to the requested app user."""
    with _DB_LOCK, _conn() as conn:
        rows = conn.execute(
            """SELECT asset_id, owner, filename, media_type, url, bytes, created_at
               FROM media_assets WHERE owner=? ORDER BY created_at DESC, filename""",
            (_owner_key(owner),),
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


def _oauth_app_credentials(owner: str | None, provider: str) -> dict[str, str]:
    app = get_oauth_app(owner, provider)
    if not app:
        label = "Meta App ID and App Secret" if provider == "meta" else \
            "LinkedIn Client ID and Client Secret"
        raise RuntimeError(f"Enter your {label} in the Connect accounts tab first.")
    return app


def meta_authorize_url(state: str, owner: str | None = None) -> str:
    cid = _oauth_app_credentials(owner, "meta")["client_id"]
    return (f"https://www.facebook.com/{_meta_version()}/dialog/oauth"
            f"?client_id={quote(cid)}&redirect_uri={quote(_redirect_uri(), safe='')}"
            f"&state={quote(state)}&scope={quote(META_OAUTH_SCOPES)}&response_type=code")


def linkedin_authorize_url(state: str, owner: str | None = None) -> str:
    cid = _oauth_app_credentials(owner, "linkedin")["client_id"]
    return ("https://www.linkedin.com/oauth/v2/authorization?response_type=code"
            f"&client_id={quote(cid)}&redirect_uri={quote(_redirect_uri(), safe='')}"
            f"&state={quote(state)}&scope={quote(LINKEDIN_OAUTH_SCOPES)}")


def complete_meta_login(code: str, owner: str | None = None) -> dict[str, Any]:
    """Exchanges the auth code for a long-lived user token and lists the user's Pages.
    Returns {"pages": [...]} — the caller (UI) lets the user pick one, then calls
    connect_meta_page(). Raises if the account has no Pages the user administers."""
    app = _oauth_app_credentials(owner, "meta")
    cid, secret = app["client_id"], app["client_secret"]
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


def connect_meta_page(owner: str | None, page: dict[str, Any]) -> str:
    """Stores the chosen Page's (already long-lived) access token, and its linked
    Instagram Business account if any. No further login step is needed to switch Pages
    later — call this again with a different entry from the same `pages` list."""
    expires_at = utcnow() + timedelta(days=59)  # Meta page tokens from a long-lived user
                                                 # token don't expire, but we re-check yearly
    save_account(owner, "Facebook Page", page["access_token"],
                {"page_id": page["id"], "page_name": page["name"]}, expires_at)
    msg = f'Connected Facebook Page "{page["name"]}".'
    ig = page.get("instagram_business_account")
    if ig:
        save_account(owner, "Instagram", page["access_token"],
                    {"ig_user_id": ig["id"], "username": ig.get("username", "")}, expires_at)
        msg += f' Linked Instagram @{ig.get("username", ig["id"])}.'
    else:
        msg += " (No Instagram Professional account linked to this Page.)"
    return msg


def complete_linkedin_login(owner: str | None, code: str) -> str:
    app = _oauth_app_credentials(owner, "linkedin")
    cid, secret = app["client_id"], app["client_secret"]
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
    save_account(owner, "LinkedIn", token, {"author_urn": author, "name": info.get("name", "")},
                expires_at)
    return f'Connected LinkedIn as {info.get("name", author)}.'


# --------------------------------------------------------------------------------------
# "Open on <platform>" — best-effort deep link to the platform's own site for a given
# format, used once the user is already connected (so the browser is already logged in
# as them there, via that platform's normal session cookie — not via anything this app
# controls). There is no official, stable way for a third-party app to open Instagram's
# or Facebook's native Reel/Post/Carousel composer pre-filled with specific media, so
# this links to the correct starting surface and tells the user which button to press
# next. Callers can customize OPEN_URL_OVERRIDES if a platform later publishes a more
# specific URL.
# --------------------------------------------------------------------------------------
OPEN_URL_OVERRIDES: dict[tuple[str, str] | str, str] = {}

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


def platform_open_url(platform: str, fmt: str, owner: str | None = None) -> str:
    """Best-effort URL to open so the user can finish posting on the platform itself.
    See the module docstring and _OPEN_INSTRUCTIONS for the caveats and the exact
    in-app step the UI tells the user to take next."""
    override = OPEN_URL_OVERRIDES.get((platform, fmt)) or OPEN_URL_OVERRIDES.get(platform)
    if override:
        return override

    acct = get_account(owner, _platform_for_connect(platform))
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


def _external_markdown_link(label: str, url: str) -> str:
    """Render a URL as a Markdown link without loading Streamlit's LinkButton bundle."""
    safe_url = quote(url, safe=":/?&=._-~%+")
    return f"[{label}](<{safe_url}>)"


def enqueue(platform: str, fmt: str, caption: str, media: list[dict[str, str]],
            scheduled_at: datetime, owner: str | None = None) -> int:
    """Public API: queue a job from your own code. Returns the job id."""
    validate_job(platform, fmt, media, caption)
    with _DB_LOCK, _conn() as c:
        cur = c.execute(
            "INSERT INTO jobs(platform,format,caption,media_json,status,created_at,scheduled_at,owner)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (platform, fmt, caption, json.dumps(media), "pending", iso(utcnow()),
             iso(scheduled_at), None if owner is None else str(owner)))
        job_id = int(cur.lastrowid)
    _WAKE.set()
    return job_id


def list_jobs(limit: int = 200, owner: str | None = None) -> list[dict[str, Any]]:
    with _DB_LOCK, _conn() as c:
        if owner is None:
            cur = c.execute("SELECT * FROM jobs ORDER BY scheduled_at DESC, id DESC LIMIT ?", (limit,))
        else:
            cur = c.execute("SELECT * FROM jobs WHERE owner=? ORDER BY scheduled_at DESC, id DESC "
                            "LIMIT ?", (str(owner), limit))
        return [dict(r) for r in cur]


def cancel_job(job_id: int, owner: str | None = None) -> None:
    with _DB_LOCK, _conn() as c:
        if owner is None:
            c.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status='pending'", (job_id,))
        else:
            c.execute(
                "UPDATE jobs SET status='cancelled' WHERE id=? AND status='pending' AND owner=?",
                (job_id, str(owner)),
            )


def retry_job(job_id: int, owner: str | None = None) -> None:
    with _DB_LOCK, _conn() as c:
        if owner is None:
            c.execute(
                "UPDATE jobs SET status='pending', scheduled_at=?, attempts=0, error=NULL "
                "WHERE id=? AND status IN ('failed','cancelled')",
                (iso(utcnow()), job_id),
            )
        else:
            c.execute(
                "UPDATE jobs SET status='pending', scheduled_at=?, attempts=0, error=NULL "
                "WHERE id=? AND status IN ('failed','cancelled') AND owner=?",
                (iso(utcnow()), job_id, str(owner)),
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
                                 json.loads(job["media_json"]), job["caption"], job["owner"])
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
# --------------------------------------------------------------------------------------
def _common_timezones() -> list[str]:
    return ["UTC", "Asia/Karachi", "Asia/Dubai", "Asia/Kolkata", "Europe/London",
            "Europe/Berlin", "America/New_York", "America/Chicago",
            "America/Los_Angeles", "Australia/Sydney"]


def _queue_view(kp: str, owner: str | None, tz_name: str) -> None:
    jobs = list_jobs(owner=owner)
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


def _oauth_credentials_form(kp: str, owner: str | None, provider: str) -> None:
    provider_label = "Meta" if provider == "meta" else "LinkedIn"
    app = get_oauth_app(owner, provider)
    with st.expander(f"{provider_label} developer app credentials", expanded=app is None):
        st.caption("Your app secret is encrypted at rest and never shown after saving. "
                   "Register the deployment's OAuth redirect URI in this developer app.")
        with st.form(f"{kp}_oauth_credentials_{provider}", clear_on_submit=True):
            client_id = st.text_input(
                f"{provider_label} {'App ID' if provider == 'meta' else 'Client ID'}",
                value=app["client_id"] if app else "",
            )
            client_secret = st.text_input(
                f"{provider_label} {'App Secret' if provider == 'meta' else 'Client Secret'}",
                type="password",
                help="Leave blank to keep the saved secret unchanged.",
            )
            submitted = st.form_submit_button("Save credentials")
        if submitted:
            try:
                save_oauth_app(owner, provider, client_id, client_secret)
                st.success(f"{provider_label} credentials saved encrypted for your account.")
            except (RuntimeError, ValueError) as exc:
                st.error(str(exc))
        elif app:
            st.caption("Credentials are saved for your account.")


def _accounts_view(kp: str, owner: str | None, allowed: list[str]) -> None:
    ss = st.session_state
    st.caption("Connect your own accounts below. Clicking Connect sends you to Facebook's or "
               "LinkedIn's own login page — this app never sees or stores your social password. "
               "Use your own developer app credentials below; they and the resulting access "
               "tokens are encrypted at rest.")

    for group in dict.fromkeys(_oauth_login_group(label) for label in allowed):
        _oauth_credentials_form(kp, owner, group)

    groups_shown: set[str] = set()
    for label in allowed:
        group = _oauth_login_group(label)
        acct_platform = _platform_for_connect(label)
        acct = get_account(owner, acct_platform)
        c1, c2, c3 = st.columns([3, 2, 2])
        c1.markdown(f"**{label}**")
        if acct:
            who = acct["extra"].get("page_name") or acct["extra"].get("username") \
                or acct["extra"].get("name") or "connected account"
            c2.success(f"Connected: {who}")
            c3.button("Disconnect", key=f"{kp}_disc_{label}",
                      on_click=delete_account, args=(owner, acct_platform),
                      use_container_width=True)
        else:
            c2.info("Not connected")
            if group not in groups_shown:  # one Connect button per login group (Meta covers
                groups_shown.add(group)     # both Instagram + Facebook Page in a single login)
                if not get_oauth_app(owner, group):
                    provider_label = "Meta" if group == "meta" else "LinkedIn"
                    c3.caption(f"Save your {provider_label} credentials above to connect.")
                elif c3.button("Connect", key=f"{kp}_conn_{group}", use_container_width=True):
                    state = new_oauth_state()
                    ss[f"{kp}_oauth_state"] = state
                    ss[f"{kp}_oauth_group"] = group
                    ss[f"{kp}_oauth_owner"] = _owner_key(owner)
                    try:
                        url = meta_authorize_url(state, owner) if group == "meta" \
                            else linkedin_authorize_url(state, owner)
                        label = f"Continue to {('Facebook' if group == 'meta' else 'LinkedIn')} login \u2192"
                        st.markdown(_external_markdown_link(label, url))
                        st.caption("Follow the link above, approve access, then you'll land back here.")
                    except Exception as exc:
                        st.error(f"Can't start login: {exc}")
            else:
                c3.caption("via Facebook login above")

    pending_pages = ss.get(f"{kp}_pending_meta_pages")
    if pending_pages:
        st.markdown("---")
        st.markdown("**Choose which Facebook Page to connect:**")
        names = [f'{p["name"]} (id {p["id"]})' for p in pending_pages]
        idx = st.selectbox("Page", range(len(names)), format_func=lambda i: names[i],
                           key=f"{kp}_page_pick")
        if st.button("Confirm Page", key=f"{kp}_page_confirm", type="primary"):
            try:
                msg = connect_meta_page(owner, pending_pages[idx])
                del ss[f"{kp}_pending_meta_pages"]
                st.success(msg)
                st.rerun()
            except Exception as exc:
                st.error(f"Couldn't finish connecting: {exc}")


def render_direct_social_publisher(
    key_prefix: str = "dsp",
    owner: str | None = None,
    platforms: list[str] | None = None,
    default_tz: str = "UTC",
    show_header: bool = True,
    auto_refresh_seconds: int = 10,
) -> None:
    """
    Embed in your Streamlit app. Safe to call on every rerun and from several pages.

    key_prefix   : change if you render this component more than once on a page.
    owner        : e.g. the logged-in user id; each user then sees only their own jobs.
    platforms    : restrict the selectable platforms, e.g. ["Instagram", "LinkedIn"].
    default_tz   : initial timezone for scheduling / display.
    show_header  : set False if your app already provides a title.
    auto_refresh_seconds : queue table refresh interval (0 disables; needs Streamlit>=1.37).
    """
    if st is None:
        raise RuntimeError("streamlit is not installed")
    kp = key_prefix
    owner = None if owner is None else str(owner)
    allowed = platforms or PLATFORMS
    ss = st.session_state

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
        if not state or state != expected_state or not group \
                or expected_owner != _owner_key(owner):
            st.error("Login link expired, was already used, or didn't match this session. "
                     "Please click Connect again.")
        else:
            ss.pop(f"{kp}_oauth_state", None)
            ss.pop(f"{kp}_oauth_group", None)
            ss.pop(f"{kp}_oauth_owner", None)
            try:
                if group == "meta":
                    result = complete_meta_login(code, owner)
                    pages = result["pages"]
                    if len(pages) == 1:
                        st.success(connect_meta_page(owner, pages[0]))
                    else:
                        ss[f"{kp}_pending_meta_pages"] = pages
                        st.info("Multiple Facebook Pages found — pick one below.")
                else:
                    st.success(complete_linkedin_login(owner, code))
            except Exception as exc:
                st.error(f"Login failed: {exc}")

    if show_header:
        st.subheader("Direct Social Publisher")
        st.caption("Schedule or instantly publish posts, carousels, videos and stories. "
                   "Times are stored in UTC and shown in your timezone.")

    tzs = _common_timezones()
    if default_tz not in tzs:
        tzs = [default_tz] + tzs
    tz_name = st.selectbox("Timezone", tzs, index=tzs.index(default_tz), key=f"{kp}_tz")

    assets = list_media_assets(owner)
    assets_by_id = {asset["asset_id"]: asset for asset in assets}
    tab_accounts, tab_media, tab_new, tab_queue = st.tabs(
        ["Connect accounts", "Media library", "Compose & schedule", "Queue & timestamps"])

    # ---------------- Connect accounts ----------------
    with tab_accounts:
        _accounts_view(kp, owner, allowed)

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
                            owner,
                            uploaded_file.name,
                            uploaded_file.getvalue(),
                            uploaded_file.type or "",
                        )
                        st.success(f"Saved {asset['filename']} to your media library.")
                    except (requests.RequestException, RuntimeError, ValueError) as exc:
                        st.error(f"{uploaded_file.name}: {exc}")
                assets = list_media_assets(owner)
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
        st.multiselect("Platforms", allowed, default=allowed[:1], key=f"{kp}_platforms")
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
                st.caption("Opens the platform's own site. You may need to sign in "
                           "there; this app can't auto-attach the media, so you'll "
                           "attach it yourself once it opens.")
                for p in picked_now:
                    oc1, oc2 = st.columns([1, 3])
                    oc1.markdown(_external_markdown_link(
                        f"Open {p}", platform_open_url(p, ss[f"{kp}_format"], owner)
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
                                      items, when, owner)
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
        view(kp, owner, tz_name)
        st.caption("The scheduler runs inside this server process; jobs publish even if you close the tab.")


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