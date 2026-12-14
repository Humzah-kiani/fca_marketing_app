import hashlib

import pytest

import direct_social_publisher as publisher


class FakeResponse:
    ok = True

    def json(self):
        return {
            "asset_id": "cloudinary-asset-1",
            "secure_url": "https://res.cloudinary.com/demo/video/upload/clip.mp4",
            "bytes": 11,
        }


def test_cloudinary_signature_sorts_parameters():
    actual = publisher._cloudinary_signature(
        {"timestamp": "123", "asset_folder": "fca-media"}, "secret"
    )
    expected = hashlib.sha1(
        b"asset_folder=fca-media&timestamp=123secret"
    ).hexdigest()

    assert actual == expected


def test_upload_saves_asset_to_owner_library(monkeypatch, tmp_path):
    publisher.configure(db_path=str(tmp_path / "publisher.sqlite"))
    publisher.set_current_owner("test-user")
    monkeypatch.setattr(
        publisher,
        "_load_secrets",
        lambda: {
            "CLOUDINARY_CLOUD_NAME": "demo",
            "CLOUDINARY_API_KEY": "api-key",
            "CLOUDINARY_API_SECRET": "api-secret",
        },
    )
    requests = []

    def fake_post(url, **kwargs):
        requests.append((url, kwargs))
        return FakeResponse()

    monkeypatch.setattr(publisher.requests, "post", fake_post)

    asset = publisher.upload_media_asset(
        "campaign.mp4", b"video bytes", "video/mp4"
    )

    assert requests[0][0] == "https://api.cloudinary.com/v1_1/demo/video/upload"
    assert requests[0][1]["data"]["api_key"] == "api-key"
    assert asset["media_type"] == "video"
    assert asset["url"].endswith("clip.mp4")
    assert publisher.list_media_assets() == [asset]
    assert publisher.list_media_assets(owner_id="another-user") == []


def test_upload_rejects_unsupported_media_before_network(monkeypatch):
    def unexpected_request(*_args, **_kwargs):
        raise AssertionError("unsupported uploads must not be sent")

    monkeypatch.setattr(publisher.requests, "post", unexpected_request)

    with pytest.raises(ValueError, match="Choose a JPG"):
        publisher.upload_media_asset("document.pdf", b"data")
