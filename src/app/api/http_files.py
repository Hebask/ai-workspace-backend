from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Annotated, Any

from bson import ObjectId
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.routing import APIRoute
from starlette.responses import Response
from starlette.types import Message

from app.api.http_auth import get_current_user
from app.core.config import settings
from app.services.job_service import JobService
from app.services.pdf_ingest_worker import PdfIngestWorker
from app.services.pdf_service import PdfIngestError

logger = logging.getLogger(__name__)
_MULTIPART_OVERHEAD = 64 * 1024


class LimitedUploadRoute(APIRoute):
    """Enforce a size cap even before FastAPI parses the multipart request."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def bounded_upload(request: Request) -> Response:
            if request.method != "POST":
                return await handler(request)
            maximum = settings.pdf_max_upload_bytes + _MULTIPART_OVERHEAD
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    length = int(declared)
                except ValueError:
                    raise HTTPException(400, "Invalid Content-Length") from None
                if length < 0:
                    raise HTTPException(400, "Invalid Content-Length")
                if length > maximum:
                    raise HTTPException(413, "PDF upload request exceeds the size limit")

            received = 0

            async def receive() -> Message:
                nonlocal received
                message = await request.receive()
                if message["type"] == "http.request":
                    received += len(message.get("body", b""))
                    if received > maximum:
                        raise HTTPException(413, "PDF upload request exceeds the size limit")
                return message

            return await handler(Request(request.scope, receive))

        return bounded_upload


router = APIRouter(prefix="/files", tags=["files"], route_class=LimitedUploadRoute)
PdfFile = Annotated[UploadFile, File()]
ConversationId = Annotated[str | None, Form(max_length=128)]
CurrentUser = Annotated[dict, Depends(get_current_user)]


async def _read_upload(file: UploadFile) -> bytes:
    maximum = settings.pdf_max_upload_bytes
    if file.size is not None and file.size > maximum:
        raise HTTPException(413, "PDF exceeds the upload size limit")
    return await file.read(maximum + 1)


@router.post("/upload")
async def upload_pdf(
    file: PdfFile,
    user: CurrentUser,
    conversation_id: ConversationId = None,
) -> dict:
    try:
        return await PdfIngestWorker.ingest_upload(
            user_id=user["_id"],
            filename=file.filename or "",
            pdf_bytes=await _read_upload(file),
            conversation_id=conversation_id or None,
            plan=user.get("plan") or "free",
            source="http_upload",
            mime=file.content_type or "",
        )
    except PdfIngestError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("pdf_upload_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "PDF indexing failed") from None


@router.post("/upload-async")
async def upload_pdf_async(
    file: PdfFile,
    user: CurrentUser,
    background: BackgroundTasks,
    conversation_id: ConversationId = None,
) -> dict:
    owner = user["_id"]
    plan = user.get("plan") or "free"
    conversation_id = conversation_id or None
    try:
        prepared = await PdfIngestWorker.prepare_upload(
            user_id=owner,
            filename=file.filename or "",
            pdf_bytes=await _read_upload(file),
            conversation_id=conversation_id,
            mime=file.content_type or "",
        )
    except PdfIngestError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("pdf_preparation_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "PDF upload is unavailable") from None

    file_id = prepared.file["_id"]
    storage_path = prepared.file["storage_path"]
    job_id = str(ObjectId())
    try:
        await asyncio.to_thread(
            JobService.create,
            job_id,
            payload={
                "type": "pdf_ingest",
                "user_id": owner,
                "file_id": file_id,
                "conversation_id": conversation_id,
                "filename": prepared.file["filename"],
                "plan": plan,
            },
        )
    except BaseException as exc:
        await PdfIngestWorker.discard_upload(owner, file_id, storage_path)
        if not isinstance(exc, Exception):
            raise
        logger.warning("pdf_enqueue_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "PDF indexing queue is unavailable") from None

    background.add_task(
        PdfIngestWorker.ingest_pdf_job,
        job_id=job_id,
        user_id=owner,
        file_id=file_id,
        storage_path=storage_path,
        conversation_id=conversation_id,
        plan=plan,
        prepared=prepared,
    )
    return {"job_id": job_id, "file": prepared.file}


@router.get("/jobs/{job_id}")
async def job_status(job_id: str, user: CurrentUser) -> dict:
    try:
        result = await asyncio.to_thread(JobService.get, job_id)
    except Exception as exc:
        logger.warning("pdf_job_status_failed error_type=%s", type(exc).__name__)
        raise HTTPException(503, "PDF job status is unavailable") from None

    if not result or not (owner := (result.get("payload") or {}).get("user_id")):
        raise HTTPException(404, "Job not found")
    if owner != user["_id"]:
        raise HTTPException(403, "Forbidden")
    return result
