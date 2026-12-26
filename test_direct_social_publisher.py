import pytest
from urllib.parse import parse_qs, urlparse

import direct_social_publisher as publisher


def configure_oauth_test(monkeypatch, tmp_path):
    publisher.configure(db_path=str(tmp_path / "oauth.sqlite"))
    monkeypatch.setattr(
        publisher,
        "_load_secrets",
        lambda: {
            "APP_ENCRYPTION_KEY": "test-key",
            "OAUTH_REDIRECT_URI": "https://app.example/",
            "META_GRAPH_VERSION": "v26.0",
            "META_APP_ID": "123456",
            "META_APP_SECRET": "meta-secret",
            "LINKEDIN_CLIENT_ID": "linkedin-client",
            "LINKEDIN_CLIENT_SECRET": "linkedin-secret",
        },
    )


@pytest.mark.parametrize("platform", publisher.PLATFORMS)
def test_reel_requires_one_video(platform, monkeypatch):
    monkeypatch.setattr(publisher, "_load_secrets", lambda: {"CLOUDINARY_CLOUD_NAME": "demo"})
    media_url = (
        "https://res.cloudinary.com/demo/video/upload/clip.mp4"
        if platform == "LinkedIn"
        else "https://example.com/clip.mp4"
    )
    publisher.validate_job(platform, "Reel", [
        {"url": media_url, "type": "video"},
    ], "A caption")

    with pytest.raises(ValueError, match="exactly 1 video"):
        publisher.validate_job(platform, "Reel", [
            {"url": media_url.replace("clip.mp4", "photo.jpg"), "type": "image"},
        ], "A caption")

    with pytest.raises(ValueError, match="exactly 1 media item"):
        publisher.validate_job(platform, "Reel", [
            {"url": media_url.replace("clip.mp4", "first.mp4"), "type": "video"},
            {"url": media_url.replace("clip.mp4", "second.mp4"), "type": "video"},
        ], "A caption")


def test_facebook_reel_uses_reels_upload_endpoint(monkeypatch):
    calls = []

    def fake_meta_post(path, token, data):
        calls.append((path, token, data))
        if data.get("upload_phase") == "start":
            return {"video_id": "video-123", "upload_url": "https://upload.example"}
        return {"id": "reel-123"}

    class UploadResponse:
        ok = True

    monkeypatch.setattr(
        publisher, "get_account",
        lambda platform, owner_id=None: {
            "access_token": "test-token",
            "extra": {"page_id": "page-123"},
        },
    )
    monkeypatch.setattr(publisher, "_meta_post", fake_meta_post)
    monkeypatch.setattr(publisher.requests, "post", lambda *args, **kwargs: UploadResponse())

    result = publisher.publish_facebook_page(
        "Reel",
        [{"url": "https://example.com/clip.mp4", "type": "video"}],
        "A caption",
    )

    assert result == {"id": "reel-123"}
    assert calls == [
        ("page-123/video_reels", "test-token", {"upload_phase": "start"}),
        (
            "page-123/video_reels",
            "test-token",
            {
                "upload_phase": "finish",
                "video_id": "video-123",
                "video_state": "PUBLISHED",
                "description": "A caption",
            },
        ),
    ]


def test_external_markdown_link_encodes_markdown_delimiters():
    actual = publisher._external_markdown_link(
        "Open", "https://example.com/video clip (final).mp4?token=abc&download=1"
    )

    assert actual == (
        "[Open](<https://example.com/video%20clip%20%28final%29.mp4"
        "?token=abc&download=1>)"
    )


def test_shared_connected_account_token_is_encrypted(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_account(
        "Facebook Page",
        "secret-access-token",
        {"page_id": "page-123", "page_name": "Test Page"},
    )

    account = publisher.get_account("Facebook Page")
    assert account["access_token"] == "secret-access-token"
    assert account["extra"] == {"page_id": "page-123", "page_name": "Test Page"}

    with publisher._conn() as conn:
        rows = conn.execute(
            "SELECT owner, access_token_enc FROM accounts WHERE platform=?",
            ("Facebook Page",),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["owner"] == "default"
    assert "secret-access-token" not in rows[0]["access_token_enc"]


def test_accounts_view_renders_connection_setup(monkeypatch):
    class FakeColumn:
        def markdown(self, *_args, **_kwargs):
            pass

        def info(self, *_args, **_kwargs):
            pass

        def caption(self, *_args, **_kwargs):
            pass

    class FakeStreamlit:
        session_state = {}

        def __init__(self):
            self.messages = []

        def info(self, message):
            self.messages.append(message)

        def caption(self, *_args, **_kwargs):
            pass

        def columns(self, *_args, **_kwargs):
            return (FakeColumn(), FakeColumn(), FakeColumn())

    fake_st = FakeStreamlit()
    rendered_forms = []
    monkeypatch.setattr(publisher, "st", fake_st)
    monkeypatch.setattr(publisher, "get_account", lambda _platform: None)
    monkeypatch.setattr(publisher, "_legacy_secret_connected", lambda _platform: False)
    monkeypatch.setattr(publisher, "_oauth_ready", lambda _group: False)
    monkeypatch.setattr(
        publisher,
        "_credentials_forms",
        lambda key, platforms: rendered_forms.append((key, platforms)),
    )

    publisher._accounts_view("dsp_default", publisher.PLATFORMS)

    assert rendered_forms == [("dsp_default", publisher.PLATFORMS)]
    assert any("shared with everyone" in message for message in fake_st.messages)


def test_oauth_urls_use_app_level_client_ids_without_exposing_secrets(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)

    meta = parse_qs(urlparse(publisher.meta_authorize_url("state")).query)
    linkedin = parse_qs(urlparse(publisher.linkedin_authorize_url("state")).query)

    assert meta["client_id"] == ["123456"]
    assert linkedin["client_id"] == ["linkedin-client"]
    assert "meta-secret" not in str(meta)
    assert "linkedin-secret" not in str(linkedin)


def test_meta_callback_exchanges_code_with_app_level_credentials(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    calls = []

    def fake_meta_get(path, token, params=None):
        calls.append((path, token, params))
        if path == "oauth/access_token":
            if params.get("grant_type") == "fb_exchange_token":
                return {"access_token": "long-lived-token"}
            return {"access_token": "short-lived-token"}
        return {"data": [{"id": "page-1", "name": "Page"}]}

    monkeypatch.setattr(publisher, "_meta_get", fake_meta_get)

    result = publisher.complete_meta_login("authorization-code")

    assert result == {"pages": [{"id": "page-1", "name": "Page"}]}
    assert calls[0][2]["client_id"] == "123456"
    assert calls[0][2]["client_secret"] == "meta-secret"
    assert calls[0][2]["code"] == "authorization-code"
    assert calls[1][2]["client_id"] == "123456"
    assert calls[1][2]["client_secret"] == "meta-secret"


def test_linkedin_callback_exchanges_code_with_app_level_credentials(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    post_calls = []
    get_calls = []

    class FakeResponse:
        ok = True

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    def fake_post(url, **kwargs):
        post_calls.append((url, kwargs))
        return FakeResponse({"access_token": "member-token", "expires_in": 3600})

    def fake_get(url, **kwargs):
        get_calls.append((url, kwargs))
        return FakeResponse({"sub": "member-1", "name": "Advisor"})

    monkeypatch.setattr(publisher.requests, "post", fake_post)
    monkeypatch.setattr(publisher.requests, "get", fake_get)

    result = publisher.complete_linkedin_login("authorization-code")

    assert result == "Connected LinkedIn as Advisor."
    assert post_calls[0][1]["data"]["client_id"] == "linkedin-client"
    assert post_calls[0][1]["data"]["client_secret"] == "linkedin-secret"
    assert get_calls[0][1]["headers"]["Authorization"] == "Bearer member-token"
    assert publisher.get_account("LinkedIn")["access_token"] == "member-token"
