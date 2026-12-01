from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings

_client: AsyncIOMotorClient[dict[str, Any]] | None = None


def get_mongo_client() -> AsyncIOMotorClient[dict[str, Any]]:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(
            settings.mongo_uri,
            serverSelectionTimeoutMS=3000,
            connectTimeoutMS=3000,
            socketTimeoutMS=5000,
        )
    return _client


def get_db():
    return get_mongo_client()[settings.mongo_db]


def close_mongo() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None
