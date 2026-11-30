from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
from datetime import datetime, timezone
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from app.api.http_auth import resolve_access_user
from app.core.config import settings
from app.repositories.chat_repo import ChatRepo
from app.repositories.files_repo import FilesRepo
from app.repositories.usage_repo import UsageRepo
from app.services.chat_service import ChatService
from app.services.image_service import ImageService, InvalidImageSize
from app.services.pdf_ingest_worker import PdfIngestWorker
from app.services.pdf_service import PdfIngestError, PdfService
from app.services.public_link_service import PublicLinkService
from app.services.usage_service import UsageService
from app.tools.mcp_client import MCPClient

router = APIRouter(tags=["ws"])
logger = logging.getLogger(__name__)
_MAX_IN_FLIGHT = 4
_MAX_CONTROL_FRAME_BYTES = 64 * 1024

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Token = Annotated[str, StringConstraints(max_length=4096)]
Message = Annotated[str, StringConstraints(max_length=20_000)]
Filename = Annotated[str, StringConstraints(max_length=255)]


class ClientMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    action: Annotated[str, StringConstraints(min_length=1, max_length=32)]
    token: Token | None = None
    job_id: Identifier | None = None
    conversation_id: Identifier | None = None
    file_id: Identifier | None = None
    message: Message | None = None
    question: Message | None = None
    prompt: Message | None = None
    filename: Filename | None = None
    content_b64: str | None = None
    size: Identifier | None = None
    tool: Identifier | None = None
    args: dict[str, Any] | None = None
    limit: int | None = Field(default=None, ge=1, le=100)
    top_k: int | None = Field(default=None, ge=1, le=50)
    ttl_sec: int | None = Field(default=None, ge=1, le=3600)


def _json(obj: dict[str, Any]) -> str:
    def default(value: object) -> str:
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)

    return json.dumps(obj, default=default)


def _encoded_upload_limit() -> int:
    return 4 * ((settings.pdf_max_upload_bytes + 2) // 3)


def _invalid_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


@router.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    user: dict[str, Any] | None = None
    running_jobs: dict[str, asyncio.Task[None]] = {}
    disconnected = False
    send_lock = asyncio.Lock()

    async def send(obj: dict[str, Any]) -> None:
        async with send_lock:
            if not disconnected:
                await ws.send_text(_json(obj))

    async def reserve_usage(user: dict[str, Any], job_id: str, kind: str, source: str) -> bool:
        allowed, used, limit = await run_in_threadpool(
            UsageService.add_and_check, user["_id"], user.get("plan", "free"), kind, 1
        )
        if allowed:
            await UsageRepo.log_event(user["_id"], kind, 1, meta={"source": source})
        else:
            await send(
                {
                    "type": "error",
                    "error": "Quota exceeded",
                    "kind": kind,
                    "used": used,
                    "limit": limit,
                    "job_id": job_id,
                }
            )
        return allowed

    async def handle_chat(
        user: dict[str, Any], job_id: str, conversation_id: str | None, message: str
    ) -> None:
        await send({"type": "started", "action": "chat", "job_id": job_id})

        if not await reserve_usage(user, job_id, "chat", "ws_chat"):
            return

        conv = await ChatRepo.ensure_conversation(user["_id"], conversation_id, title="New chat")
        if not conv:
            await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
            return
        conversation_id_local = conv["_id"]
        await send(
            {"type": "conversation", "job_id": job_id, "conversation_id": conversation_id_local}
        )

        await ChatRepo.add_message(
            user_id=user["_id"],
            conversation_id=conversation_id_local,
            role="user",
            content=message,
        )
        await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

        history = await ChatRepo.get_messages(user["_id"], conversation_id_local, limit=50)
        openai_input = [{"role": "system", "content": "You are a helpful assistant."}]
        for m in history:
            role = m.get("role", "user")
            if role not in ("user", "assistant", "system"):
                role = "user"
            openai_input.append({"role": role, "content": m.get("content", "")})

        full = ""
        async for delta in ChatService.stream_reply(openai_input):
            full += delta
            await send({"type": "delta", "job_id": job_id, "delta": delta})

        await ChatRepo.add_message(
            user_id=user["_id"],
            conversation_id=conversation_id_local,
            role="assistant",
            content=full,
            meta={"provider": "openai", "model": settings.openai_model},
        )
        await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

        await send(
            {
                "type": "result",
                "action": "chat",
                "job_id": job_id,
                "conversation_id": conversation_id_local,
                "message": full,
            }
        )

    async def perform_job(user: dict[str, Any], job_id: str, data: ClientMessage) -> None:
        action = data.action
        if action == "assistant":
            message = (data.message or "").strip()
            conversation_id = data.conversation_id

            if not message:
                await send({"type": "error", "job_id": job_id, "error": "Missing message"})
                return

            await send({"type": "started", "action": "assistant", "job_id": job_id})

            if not await reserve_usage(user, job_id, "chat", "ws_assistant"):
                return

            conv = await ChatRepo.ensure_conversation(
                user["_id"], conversation_id, title="New chat"
            )
            if not conv:
                await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
                return
            conversation_id_local = conv["_id"]

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="user",
                content=message,
                meta={"kind": "assistant"},
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            msg_l = message.lower()
            artifacts: list[dict] = []
            final_text = ""

            wants_image = any(
                k in msg_l
                for k in ["generate an image", "create an image", "/image", "image of", "draw "]
            )
            if wants_image:
                size = ImageService.resolve_size(None)
                if not await reserve_usage(user, job_id, "image", "ws_assistant_image"):
                    return
                prompt = re.sub(r"^/image\s+", "", message, flags=re.IGNORECASE).strip() or message
                await send(
                    {
                        "type": "progress",
                        "action": "assistant",
                        "job_id": job_id,
                        "stage": "image_generate",
                    }
                )
                image_doc = await ImageService.generate_and_save(
                    user_id=user["_id"], prompt=prompt, size=size
                )
                url = PublicLinkService.private_image_url(user["_id"], image_doc["filename"])
                artifacts = [
                    {
                        "type": "image",
                        "url": url,
                        "filename": image_doc["filename"],
                        "prompt": prompt,
                    }
                ]
                final_text = f"Done. Generated image: {url}"
            else:
                m = re.search(r"\b([0-9a-fA-F]{24})\b", message)
                if m:
                    file_id = m.group(1)
                    question = message.replace(file_id, "").strip() or "Summarize this PDF."
                    await send(
                        {
                            "type": "progress",
                            "action": "assistant",
                            "job_id": job_id,
                            "stage": "ask_pdf",
                        }
                    )

                    file_doc = await FilesRepo.get_file(user["_id"], file_id)
                    if not file_doc:
                        final_text = "I couldn't find that file_id in your account."
                    else:
                        all_chunks = await FilesRepo.get_chunks_for_file(
                            user["_id"], file_id, limit=3000
                        )
                        top_k = await PdfService.retrieve_top_k(
                            question, all_chunks, k=settings.rag_top_k
                        )

                        context_lines = [
                            f"[{i}] (page {ch['page']}) {ch['text']}"
                            for i, ch in enumerate(top_k, start=1)
                        ]
                        system = (
                            "You answer strictly from the provided PDF snippets. "
                            "If the answer is not in the snippets, say you don't know. "
                            "Cite sources like [1], [2] referencing the snippet numbers."
                        )
                        user_prompt = (
                            "PDF snippets:\n"
                            + "\n\n".join(context_lines)
                            + f"\n\nQuestion: {question}"
                        )
                        openai_input = [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user_prompt},
                        ]

                        async for delta in ChatService.stream_reply(openai_input):
                            final_text += delta
                            await send({"type": "delta", "job_id": job_id, "delta": delta})

                        citations = [
                            {"snippet": i + 1, "page": ch["page"]} for i, ch in enumerate(top_k)
                        ]
                        artifacts = [
                            {"type": "pdf_citations", "file_id": file_id, "citations": citations}
                        ]
                else:
                    history = await ChatRepo.get_messages(
                        user["_id"], conversation_id_local, limit=50
                    )
                    openai_input = [{"role": "system", "content": "You are a helpful assistant."}]
                    for mm in history:
                        r = mm.get("role", "user")
                        if r not in ("user", "assistant", "system"):
                            r = "user"
                        openai_input.append({"role": r, "content": mm.get("content", "")})
                    async for delta in ChatService.stream_reply(openai_input):
                        final_text += delta
                        await send({"type": "delta", "job_id": job_id, "delta": delta})

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="assistant",
                content=final_text,
                meta={"provider": "openai", "model": settings.openai_model, "artifacts": artifacts},
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            await send(
                {
                    "type": "result",
                    "action": "assistant",
                    "job_id": job_id,
                    "conversation_id": conversation_id_local,
                    "message": final_text,
                    "artifacts": artifacts,
                }
            )
            return

        if action == "ask_pdf":
            file_id = data.file_id
            question = (data.question or "").strip()
            conversation_id = data.conversation_id
            top_k_req = int(data.top_k or settings.rag_top_k)

            if not file_id:
                await send({"type": "error", "job_id": job_id, "error": "Missing file_id"})
                return
            if not question:
                await send({"type": "error", "job_id": job_id, "error": "Missing question"})
                return

            await send({"type": "started", "action": "ask_pdf", "job_id": job_id})

            conv = await ChatRepo.ensure_conversation(
                user["_id"], conversation_id, title="New chat"
            )
            if not conv:
                await send({"type": "error", "job_id": job_id, "error": "Conversation not found"})
                return
            conversation_id_local = conv["_id"]

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="user",
                content=question,
                meta={"kind": "ask_pdf", "file_id": file_id},
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            file_doc = await FilesRepo.get_file(user["_id"], file_id)
            if not file_doc:
                await send({"type": "error", "job_id": job_id, "error": "File not found"})
                return

            if not await reserve_usage(user, job_id, "chat", "ws_ask_pdf"):
                return

            all_chunks = await FilesRepo.get_chunks_for_file(user["_id"], file_id, limit=3000)
            top_chunks = await PdfService.retrieve_top_k(question, all_chunks, k=top_k_req)

            context_lines = []
            for i, ch in enumerate(top_chunks, start=1):
                context_lines.append(f"[{i}] (page {ch['page']}) {ch['text']}")

            system = (
                "You answer strictly from the provided PDF snippets.\n"
                "If the answer is not in the snippets, say you don't know.\n"
                "Cite sources like [1], [2] referencing the snippet numbers."
            )
            user_prompt = (
                "PDF snippets:\n" + "\n\n".join(context_lines) + f"\n\nQuestion: {question}"
            )

            openai_input = [
                {"role": "system", "content": system},
                {"role": "user", "content": user_prompt},
            ]

            full = ""
            async for delta in ChatService.stream_reply(openai_input):
                full += delta
                await send({"type": "delta", "job_id": job_id, "delta": delta})

            citations = [{"snippet": i + 1, "page": ch["page"]} for i, ch in enumerate(top_chunks)]

            await ChatRepo.add_message(
                user_id=user["_id"],
                conversation_id=conversation_id_local,
                role="assistant",
                content=full,
                meta={"kind": "ask_pdf", "file_id": file_id, "citations": citations},
            )
            await ChatRepo.touch_conversation(user["_id"], conversation_id_local)

            await send(
                {
                    "type": "result",
                    "action": "ask_pdf",
                    "job_id": job_id,
                    "conversation_id": conversation_id_local,
                    "answer": full,
                    "citations": citations,
                }
            )
            return

        if action == "image_generate":
            prompt = (data.prompt or "").strip()
            size = ImageService.resolve_size(data.size)

            if not prompt:
                await send({"type": "error", "job_id": job_id, "error": "Missing prompt"})
                return

            if not await reserve_usage(user, job_id, "image", "ws_image_generate"):
                return

            await send({"type": "started", "action": "image_generate", "job_id": job_id})

            image_doc = await ImageService.generate_and_save(
                user_id=user["_id"], prompt=prompt, size=size
            )
            url = PublicLinkService.private_image_url(user["_id"], image_doc["filename"])

            await send(
                {
                    "type": "result",
                    "action": "image_generate",
                    "job_id": job_id,
                    "image": {
                        "url": url,
                        "filename": image_doc["filename"],
                        "prompt": prompt,
                        "size": size,
                    },
                }
            )
            return

        if action == "image_public_link":
            filename = (data.filename or "").strip()
            ttl_sec = int(data.ttl_sec or 600)

            if not filename:
                await send({"type": "error", "job_id": job_id, "error": "Missing filename"})
                return

            await send({"type": "started", "action": "image_public_link", "job_id": job_id})
            try:
                url = await run_in_threadpool(
                    PublicLinkService.create_public_link, user["_id"], filename, ttl_sec
                )
            except FileNotFoundError:
                await send({"type": "error", "job_id": job_id, "error": "Image not found"})
                return

            await send(
                {
                    "type": "result",
                    "action": "image_public_link",
                    "job_id": job_id,
                    "url": url,
                    "ttl_sec": ttl_sec,
                }
            )
            return

        if action == "mcp_tool_list":
            await send({"type": "started", "action": "mcp_tool_list", "job_id": job_id})
            client = MCPClient(settings.mcp_base_url)
            tools = await client.list_tools()
            await send(
                {"type": "result", "action": "mcp_tool_list", "job_id": job_id, "tools": tools}
            )
            return

        if action == "mcp_tool_call":
            tool = data.tool
            if not tool:
                await send({"type": "error", "job_id": job_id, "error": "Missing tool"})
                return
            args = data.args or {}
            await send({"type": "started", "action": "mcp_tool_call", "job_id": job_id})
            client = MCPClient(settings.mcp_base_url)
            result = await client.call_tool(tool, args)
            await send(
                {
                    "type": "result",
                    "action": "mcp_tool_call",
                    "job_id": job_id,
                    "tool": tool,
                    "result": result,
                }
            )
            return

        if action == "chat":
            message = (data.message or "").strip()
            if not message:
                await send({"type": "error", "job_id": job_id, "error": "Missing message"})
                return
            await handle_chat(user, job_id, data.conversation_id, message)
            return

        if action == "upload_pdf":
            content_b64 = data.content_b64 or ""
            if not content_b64:
                await send({"type": "error", "job_id": job_id, "error": "Missing content_b64"})
                return
            if len(content_b64) > _encoded_upload_limit():
                await send({"type": "error", "job_id": job_id, "error": "PDF upload is too large"})
                return
            try:
                pdf_bytes = base64.b64decode(content_b64, validate=True)
            except (ValueError, binascii.Error):
                await send({"type": "error", "job_id": job_id, "error": "Invalid base64 PDF"})
                return

            await send({"type": "started", "action": action, "job_id": job_id})

            async def on_stage(stage: str) -> None:
                await send({"type": "progress", "action": action, "job_id": job_id, "stage": stage})

            result = await PdfIngestWorker.ingest_upload(
                user_id=user["_id"],
                filename=data.filename or "upload.pdf",
                pdf_bytes=pdf_bytes,
                conversation_id=data.conversation_id,
                plan=user.get("plan", "free"),
                on_stage=on_stage,
            )
            await send({"type": "result", "action": action, "job_id": job_id, **result})

    async def run_job(user: dict[str, Any], job_id: str, data: ClientMessage) -> None:
        try:
            await perform_job(user, job_id, data)
        except asyncio.CancelledError:
            await send({"type": "cancelled", "job_id": job_id})
            raise
        except (PdfIngestError, InvalidImageSize) as exc:
            await send({"type": "error", "job_id": job_id, "error": str(exc)})
        except WebSocketDisconnect:
            return
        except Exception as exc:
            logger.warning("event=websocket_job_failed error_type=%s", type(exc).__name__)
            await send({"type": "error", "job_id": job_id, "error": "Action failed"})

    job_actions = {
        "assistant",
        "ask_pdf",
        "chat",
        "image_generate",
        "image_public_link",
        "mcp_tool_call",
        "mcp_tool_list",
        "upload_pdf",
    }

    try:
        await send({"type": "hello", "message": "WS connected. Send {action:'auth', token:'...'}"})
        while True:
            frame = await ws.receive()
            if frame["type"] == "websocket.disconnect":
                break
            raw = frame.get("text")
            if not isinstance(raw, str):
                await send({"type": "error", "error": "Expected a text frame"})
                continue
            frame_size = len(raw) if raw.isascii() else len(raw.encode("utf-8"))
            if frame_size > settings.ws_max_message_bytes:
                async with send_lock:
                    disconnected = True
                    await ws.close(code=1009)
                break

            try:
                parsed = json.loads(raw, parse_constant=_invalid_json_constant)
            except (ValueError, RecursionError):
                await send({"type": "error", "error": "Invalid JSON"})
                continue
            try:
                data = ClientMessage.model_validate(parsed)
            except ValidationError:
                await send({"type": "error", "error": "Invalid request fields"})
                continue

            action = data.action
            if action != "upload_pdf" and frame_size > _MAX_CONTROL_FRAME_BYTES:
                await send({"type": "error", "error": "Request is too large"})
                continue
            if action == "auth":
                if user is not None:
                    await send({"type": "error", "error": "Socket is already authenticated"})
                    continue
                token = (data.token or "").strip().removeprefix("Bearer ").strip()
                if not token:
                    await send({"type": "error", "error": "Missing token"})
                    continue
                try:
                    record = await resolve_access_user(token)
                except HTTPException:
                    await send({"type": "error", "error": "Invalid credentials"})
                    continue
                except Exception as exc:
                    logger.warning("event=websocket_auth_failed error_type=%s", type(exc).__name__)
                    await send({"type": "error", "error": "Authentication unavailable"})
                    continue
                user = {
                    "_id": record["_id"],
                    "email": record["email"],
                    "plan": record.get("plan", "free"),
                }
                await send({"type": "authed", "user": user})
                continue

            if user is None:
                await send({"type": "error", "error": "Authenticate before sending actions"})
                continue

            if action in job_actions:
                job_id = data.job_id or f"job_{uuid4().hex}"
                active = running_jobs.get(job_id)
                if active and not active.done():
                    await send(
                        {"type": "error", "job_id": job_id, "error": "Job ID already in use"}
                    )
                    continue
                if len(running_jobs) >= _MAX_IN_FLIGHT:
                    await send({"type": "error", "job_id": job_id, "error": "Too many active jobs"})
                    continue

                def forget(completed: asyncio.Task[None], *, identifier: str = job_id) -> None:
                    if running_jobs.get(identifier) is completed:
                        running_jobs.pop(identifier)
                    if not completed.cancelled() and completed.exception() is not None:
                        logger.warning("event=websocket_task_failed")

                task = asyncio.create_task(run_job(user, job_id, data))
                running_jobs[job_id] = task
                task.add_done_callback(forget)
                continue

            try:
                if action == "cancel":
                    active = running_jobs.get(data.job_id or "")
                    if active and not active.done() and not active.cancelling():
                        active.cancel()
                        await send({"type": "cancelling", "job_id": data.job_id})
                    else:
                        await send(
                            {
                                "type": "error",
                                "job_id": data.job_id,
                                "error": "Job not found or already finished",
                            }
                        )
                elif action == "list_conversations":
                    conversations = await ChatRepo.list_conversations(
                        user["_id"], limit=data.limit or 50
                    )
                    await send({"type": "result", "action": action, "conversations": conversations})
                elif action == "get_messages":
                    messages: list[dict[str, Any]] = []
                    if data.conversation_id is not None:
                        messages = await ChatRepo.get_messages(
                            user["_id"], data.conversation_id, limit=data.limit or 50
                        )
                    await send({"type": "result", "action": action, "messages": messages})
                elif action == "tool_list":
                    job_id = data.job_id or f"job_{uuid4().hex}"
                    await send({"type": "started", "action": action, "job_id": job_id})
                    await send({"type": "result", "action": action, "job_id": job_id, "tools": []})
                elif action == "ping":
                    await send({"type": "pong", "ts": datetime.now(timezone.utc).isoformat()})
                else:
                    await send({"type": "error", "error": "Unknown action"})
            except WebSocketDisconnect:
                break
            except Exception as exc:
                logger.warning("event=websocket_action_failed error_type=%s", type(exc).__name__)
                await send({"type": "error", "error": "Action failed"})
    except WebSocketDisconnect:
        pass
    finally:
        disconnected = True
        active_jobs = tuple(running_jobs.values())
        for task in active_jobs:
            task.cancel()
        if active_jobs:
            await asyncio.gather(*active_jobs, return_exceptions=True)
