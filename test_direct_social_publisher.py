import pytest

import direct_social_publisher as publisher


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
