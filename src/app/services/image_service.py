from __future__ import annotations

import base64
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, TypeGuard, get_args
from uuid import uuid4

import httpx

from app.core.config import settings
from app.services.openai_client import get_openai_client

ImageSize = Literal[
    "auto",
    "1024x1024",
    "1536x1024",
    "1024x1536",
    "256x256",
    "512x512",
    "1792x1024",
    "1024x1792",
]
_SUPPORTED_SIZES = frozenset(get_args(ImageSize))


class InvalidImageSize(ValueError):
    pass


def _is_supported_size(size: str) -> TypeGuard[ImageSize]:
    return size in _SUPPORTED_SIZES


class ImageService:
    @staticmethod
    def _user_dir(user_id: str) -> Path:
        base = Path(settings.storage_dir)
        out = base / "images" / user_id
        out.mkdir(parents=True, exist_ok=True)
        return out

    @staticmethod
    def resolve_size(size: str | None) -> ImageSize:
        chosen_size = size or settings.openai_image_size
        if not _is_supported_size(chosen_size):
            raise InvalidImageSize("Unsupported image size")
        return chosen_size

    @staticmethod
    async def generate_and_save(user_id: str, prompt: str, size: str | None = None) -> dict:
        chosen_size = ImageService.resolve_size(size)
        client = get_openai_client()
        model = settings.openai_image_model

        resp = await client.images.generate(
            model=model,
            prompt=prompt,
            size=chosen_size,
        )

        if not resp.data:
            raise RuntimeError("Image provider returned no images")
        item = resp.data[0]

        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        filename = f"{ts}_{uuid4().hex}.png"
        path = ImageService._user_dir(user_id) / filename

        # Case A: URL returned
        url = getattr(item, "url", None)
        if url:
            async with httpx.AsyncClient(timeout=60) as http:
                r = await http.get(url)
                r.raise_for_status()
                path.write_bytes(r.content)
            return {
                "filename": filename,
                "path": str(path),
                "size": chosen_size,
                "model": model,
                "source": "url",
            }

        # Case B: base64 returned
        b64 = getattr(item, "b64_json", None)
        if b64:
            img_bytes = base64.b64decode(b64)
            path.write_bytes(img_bytes)
            return {
                "filename": filename,
                "path": str(path),
                "size": chosen_size,
                "model": model,
                "source": "b64",
            }

        raise RuntimeError("Image generation returned neither url nor b64_json")
