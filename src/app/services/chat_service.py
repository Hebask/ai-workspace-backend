from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from openai.types.responses import ResponseInputParam

from app.core.config import settings
from app.services.openai_client import get_openai_client


class ChatService:
    @staticmethod
    async def stream_reply(messages: list[dict[str, Any]]) -> AsyncIterator[str]:
        if not settings.openai_api_key:
            yield "OPENAI_API_KEY is not set."
            return

        inputs: ResponseInputParam = []
        for message in messages:
            role = message.get("role")
            content = message.get("content")
            if role not in ("user", "assistant", "system", "developer") or not isinstance(
                content, str
            ):
                raise ValueError("Invalid chat message")
            inputs.append({"role": role, "content": content})

        client = get_openai_client()
        stream = await client.responses.create(
            model=settings.openai_model, input=inputs, stream=True
        )
        async for event in stream:
            if event.type == "response.output_text.delta" and event.delta:
                yield event.delta
            elif event.type == "error":
                yield "\n[Error] Model provider unavailable."
                return
