from __future__ import annotations

from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import http_images, ws
from app.services import public_link_service

_OWNER = "fixture-owner"
_IMAGE_BYTES = b"synthetic image payload"


class FakeRedis:
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.data[key] = value
        self.ttls[key] = ex

    def get(self, key: str) -> str | None:
        return self.data.get(key)


@pytest.fixture
def image_app(monkeypatch, tmp_path):
    monkeypatch.setattr(public_link_service.settings, "storage_dir", str(tmp_path))
    image_dir = tmp_path / "images" / _OWNER
    image_dir.mkdir(parents=True)
    (image_dir / "fixture.png").write_bytes(_IMAGE_BYTES)
    other_dir = image_dir.parent / "other-owner"
    other_dir.mkdir()
    target = other_dir / "fixture.png"
    target.write_bytes(b"unrelated image")
    (image_dir / "shared-symlink.png").symlink_to(target)
    redis = FakeRedis()
    monkeypatch.setattr(public_link_service, "get_redis", lambda: redis)

    async def resolve_owner(_token):
        return {"_id": _OWNER, "email": "fixture@example.invalid", "plan": "free"}

    monkeypatch.setattr(ws, "resolve_access_user", resolve_owner)
    app = FastAPI()
    app.include_router(http_images.router)
    app.include_router(ws.router)
    return app, redis


def test_websocket_creates_a_ttl_limited_link_usable_without_auth(image_app):
    app, redis = image_app
    client = TestClient(app)
    with client.websocket_connect("/ws") as connection:
        assert connection.receive_json()["type"] == "hello"
        connection.send_json({"action": "auth", "token": "fixture"})
        assert connection.receive_json()["type"] == "authed"
        connection.send_json(
            {
                "action": "image_public_link",
                "job_id": "fixture-job",
                "filename": "fixture.png",
                "ttl_sec": 90,
            }
        )
        assert connection.receive_json()["type"] == "started"
        result = connection.receive_json()
    assert result["type"] == "result"
    assert result["ttl_sec"] == 90
    url_path = urlsplit(result["url"]).path
    token = url_path.rsplit("/", 1)[1]
    assert redis.ttls[f"public_image:{token}"] == 90
    response = client.get(url_path)
    assert response.status_code == 200
    assert response.content == _IMAGE_BYTES
    assert response.headers["cache-control"] == "private, no-store"
    redis.data.clear()
    assert client.get(url_path).status_code == 404


def test_private_images_require_ownership_and_reject_cross_owner_symlinks(image_app):
    app, _ = image_app
    client = TestClient(app)
    assert client.get(f"/images/{_OWNER}/fixture.png").status_code == 401
    app.dependency_overrides[http_images.get_current_user] = lambda: {"_id": _OWNER}
    assert client.get(f"/images/{_OWNER}/fixture.png").content == _IMAGE_BYTES
    assert client.get("/images/other-owner/fixture.png").status_code == 403
    assert client.get(f"/images/{_OWNER}/shared-symlink.png").status_code == 404
    with pytest.raises(FileNotFoundError):
        public_link_service.PublicLinkService.create_image_token(_OWNER, "shared-symlink.png")


@pytest.mark.asyncio
async def test_image_generation_validates_size_and_uses_unique_filenames(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services import image_service

    generate = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="c3ludGhldGlj")])
    )
    monkeypatch.setattr(
        image_service,
        "get_openai_client",
        lambda: SimpleNamespace(images=SimpleNamespace(generate=generate)),
    )
    monkeypatch.setattr(image_service.settings, "storage_dir", str(tmp_path))
    service = image_service.ImageService
    with pytest.raises(image_service.InvalidImageSize, match="Unsupported image size"):
        await service.generate_and_save(_OWNER, "fixture prompt", "300x300")
    generate.assert_not_awaited()

    first, second = await asyncio.gather(
        service.generate_and_save(_OWNER, "fixture prompt", "1024x1024"),
        service.generate_and_save(_OWNER, "fixture prompt", "1536x1024"),
    )
    assert first["filename"] != second["filename"]
    assert first["size"] == "1024x1024"
    assert second["size"] == "1536x1024"
    assert len(list((tmp_path / "images" / _OWNER).glob("*.png"))) == 2
