from __future__ import annotations

import re
import secrets
from pathlib import Path
from urllib.parse import quote

from app.core.config import settings
from app.core.redis import get_redis

_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{32}")
_MAX_TTL_SECONDS = 3600


def _path_component(value: str) -> bool:
    return (
        0 < len(value) <= 255
        and value not in {".", ".."}
        and value.isprintable()
        and "/" not in value
        and "\\" not in value
    )


class PublicLinkService:
    @staticmethod
    def image_path(user_id: str, filename: str) -> Path:
        if not _path_component(user_id) or not _path_component(filename):
            raise FileNotFoundError
        owner_directory = (Path(settings.storage_dir) / "images").resolve() / user_id
        path = (owner_directory / filename).resolve()
        if path.parent != owner_directory or not path.is_file():
            raise FileNotFoundError
        return path

    @staticmethod
    def private_image_url(user_id: str, filename: str) -> str:
        base = settings.public_base_url.rstrip("/")
        return f"{base}/images/{quote(user_id, safe='')}/{quote(filename, safe='')}"

    @staticmethod
    def create_image_token(user_id: str, filename: str, ttl_sec: int = 300) -> str:
        if not 1 <= ttl_sec <= _MAX_TTL_SECONDS:
            raise ValueError("Image link TTL must be between 1 and 3600 seconds")
        PublicLinkService.image_path(user_id, filename)
        token = secrets.token_urlsafe(24)
        redis = get_redis()
        redis.set(f"public_image:{token}", f"{user_id}:{filename}", ex=ttl_sec)
        return token

    @staticmethod
    def create_public_link(user_id: str, filename: str, ttl_sec: int = 300) -> str:
        token = PublicLinkService.create_image_token(user_id, filename, ttl_sec)
        return f"{settings.public_base_url.rstrip('/')}/images/public/{token}"

    @staticmethod
    def resolve_image_token(token: str) -> tuple[str, str] | None:
        if not _TOKEN_PATTERN.fullmatch(token):
            return None
        value = get_redis().get(f"public_image:{token}")
        if not isinstance(value, str):
            return None
        user_id, separator, filename = value.partition(":")
        return (user_id, filename) if separator else None
