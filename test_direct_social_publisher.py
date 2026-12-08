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
        },
    )


@pytest.mark.parametrize("platform", publisher.PLATFORMS)
def test_reel_requires_one_video(platform):
    publisher.validate_job(platform, "Reel", [
        {"url": "https://example.com/clip.mp4", "type": "video"},
    ], "A caption")

    with pytest.raises(ValueError, match="exactly 1 video"):
        publisher.validate_job(platform, "Reel", [
            {"url": "https://example.com/photo.jpg", "type": "image"},
        ], "A caption")

    with pytest.raises(ValueError, match="exactly 1 media item"):
        publisher.validate_job(platform, "Reel", [
            {"url": "https://example.com/first.mp4", "type": "video"},
            {"url": "https://example.com/second.mp4", "type": "video"},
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
        lambda owner, platform: {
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
        owner="advisor-1",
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


def test_oauth_credentials_are_encrypted_and_scoped_to_owner(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_oauth_app("advisor-1", "meta", "123456", "meta-secret")
    publisher.save_oauth_app("advisor-2", "meta", "654321", "other-secret")

    assert publisher.get_oauth_app("advisor-1", "meta") == {
        "client_id": "123456",
        "client_secret": "meta-secret",
    }
    assert publisher.get_oauth_app("advisor-2", "meta") == {
        "client_id": "654321",
        "client_secret": "other-secret",
    }
    assert publisher.get_oauth_app("advisor-1", "linkedin") is None

    with publisher._conn() as conn:
        rows = conn.execute(
            "SELECT client_id_enc, client_secret_enc FROM oauth_apps ORDER BY owner"
        ).fetchall()
    stored = " ".join(value for row in rows for value in row)
    assert "123456" not in stored
    assert "meta-secret" not in stored
    assert "654321" not in stored
    assert "other-secret" not in stored


def test_oauth_urls_use_each_owners_app_id_without_exposing_secret(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_oauth_app("advisor-1", "meta", "123456", "meta-secret")
    publisher.save_oauth_app("advisor-1", "linkedin", "linkedin-client", "li-secret")
    publisher.save_oauth_app("advisor-2", "meta", "654321", "other-secret")

    meta_one = parse_qs(urlparse(publisher.meta_authorize_url("state", "advisor-1")).query)
    meta_two = parse_qs(urlparse(publisher.meta_authorize_url("state", "advisor-2")).query)
    linkedin = parse_qs(urlparse(publisher.linkedin_authorize_url("state", "advisor-1")).query)

    assert meta_one["client_id"] == ["123456"]
    assert meta_two["client_id"] == ["654321"]
    assert linkedin["client_id"] == ["linkedin-client"]
    assert "meta-secret" not in str(meta_one)
    assert "li-secret" not in str(linkedin)


def test_oauth_secret_is_retained_when_id_unchanged(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_oauth_app("advisor-1", "meta", "123456", "meta-secret")

    publisher.save_oauth_app("advisor-1", "meta", "123456", "")
    with pytest.raises(ValueError, match="new client secret"):
        publisher.save_oauth_app("advisor-1", "meta", "new-id", "")

    assert publisher.get_oauth_app("advisor-1", "meta") == {
        "client_id": "123456",
        "client_secret": "meta-secret",
    }


def test_meta_callback_exchanges_code_with_owners_app_credentials(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_oauth_app("advisor-1", "meta", "123456", "meta-secret")
    calls = []

    def fake_meta_get(path, token, params=None):
        calls.append((path, token, params))
        if path == "oauth/access_token":
            if params.get("grant_type") == "fb_exchange_token":
                return {"access_token": "long-lived-token"}
            return {"access_token": "short-lived-token"}
        return {"data": [{"id": "page-1", "name": "Page"}]}

    monkeypatch.setattr(publisher, "_meta_get", fake_meta_get)

    result = publisher.complete_meta_login("authorization-code", "advisor-1")

    assert result == {"pages": [{"id": "page-1", "name": "Page"}]}
    assert calls[0][2]["client_id"] == "123456"
    assert calls[0][2]["client_secret"] == "meta-secret"
    assert calls[0][2]["code"] == "authorization-code"
    assert calls[1][2]["client_id"] == "123456"
    assert calls[1][2]["client_secret"] == "meta-secret"


def test_linkedin_callback_exchanges_code_with_owners_app_credentials(monkeypatch, tmp_path):
    configure_oauth_test(monkeypatch, tmp_path)
    publisher.save_oauth_app("advisor-1", "linkedin", "client-123", "linkedin-secret")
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

    result = publisher.complete_linkedin_login("advisor-1", "authorization-code")

    assert result == "Connected LinkedIn as Advisor."
    assert post_calls[0][1]["data"]["client_id"] == "client-123"
    assert post_calls[0][1]["data"]["client_secret"] == "linkedin-secret"
    assert publisher.get_account("advisor-1", "LinkedIn")["access_token"] == "member-token"
    assert publisher.get_account("advisor-2", "LinkedIn") is None
