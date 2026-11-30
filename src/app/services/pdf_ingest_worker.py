from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from bson import ObjectId

from app.core.config import settings
from app.repositories.chat_repo import ChatRepo
from app.repositories.files_repo import FilesRepo
from app.repositories.usage_repo import UsageRepo
from app.services.job_service import JobService
from app.services.pdf_service import PdfIngestError, PdfService
from app.services.usage_service import UsageService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedPDF:
    file: dict
    chunks_by_page: list[tuple[int, list[str]]]


class _JobCancelled(Exception):
    pass


async def _check_cancelled(job_id: str | None) -> None:
    if job_id is None:
        return
    cancel_requested = await asyncio.to_thread(JobService.is_cancel_requested, job_id)
    if cancel_requested:
        raise _JobCancelled()


class PdfIngestWorker:
    @staticmethod
    async def discard_upload(user_id: str, file_id: str, storage_path: str) -> None:
        try:
            await FilesRepo.delete_file(user_id, file_id)
        except Exception as exc:
            logger.warning("pdf_metadata_cleanup_failed error_type=%s", type(exc).__name__)
        await PdfIngestWorker._remove_upload(storage_path)

    @staticmethod
    async def _remove_upload(storage_path: str) -> None:
        try:
            await asyncio.to_thread(Path(storage_path).unlink, missing_ok=True)
        except OSError as exc:
            logger.warning("pdf_file_cleanup_failed error_type=%s", type(exc).__name__)

    @staticmethod
    async def prepare_upload(
        *,
        user_id: str,
        filename: str,
        pdf_bytes: bytes,
        conversation_id: str | None,
        mime: str = "application/pdf",
    ) -> PreparedPDF:
        if mime not in {"application/pdf", "application/octet-stream"}:
            raise PdfIngestError(400, "Only PDF uploads are supported")
        if not filename or len(filename) > 255 or not filename.isprintable():
            raise PdfIngestError(400, "Upload filename is invalid")
        if len(pdf_bytes) > settings.pdf_max_upload_bytes:
            raise PdfIngestError(413, "PDF exceeds the upload size limit")
        if b"%PDF-" not in pdf_bytes[:1024]:
            raise PdfIngestError(400, "Upload does not contain a PDF")
        if conversation_id and not await ChatRepo.get_conversation(user_id, conversation_id):
            raise PdfIngestError(404, "Conversation not found")

        def parse() -> list[tuple[int, list[str]]]:
            return PdfService.plan_chunks(PdfService.read_pdf_text_by_page(BytesIO(pdf_bytes)))

        chunks_by_page = await asyncio.to_thread(parse)
        save_task = asyncio.create_task(
            asyncio.to_thread(PdfService.save_pdf_bytes, user_id, pdf_bytes, filename)
        )
        try:
            storage_path = await asyncio.shield(save_task)
        except asyncio.CancelledError:
            # The filesystem operation continues in its worker thread on cancellation.
            try:
                saved = await save_task
            except OSError:
                pass
            else:
                await PdfIngestWorker._remove_upload(saved)
            raise

        file_id = str(ObjectId())
        try:
            file_doc = await FilesRepo.create_file(
                user_id=user_id,
                conversation_id=conversation_id,
                filename=filename,
                storage_path=storage_path,
                size_bytes=len(pdf_bytes),
                mime=mime,
                file_id=file_id,
            )
        except BaseException:
            await PdfIngestWorker.discard_upload(user_id, file_id, storage_path)
            raise
        return PreparedPDF(file=file_doc, chunks_by_page=chunks_by_page)

    @staticmethod
    async def _index_pages(
        prepared: PreparedPDF,
        *,
        plan: str,
        source: str,
        job_id: str | None = None,
    ) -> int:
        file = prepared.file
        pages = prepared.chunks_by_page
        owner = file["user_id"]
        file_id = file["_id"]
        await _check_cancelled(job_id)
        allowed, _, _ = await asyncio.to_thread(
            UsageService.add_and_check, owner, plan, "pdf_pages", len(pages)
        )
        if not allowed:
            raise PdfIngestError(429, "PDF page quota exceeded")

        # The charge covers pages accepted for indexing, including failed attempts.
        try:
            await UsageRepo.log_event(
                owner, "pdf_pages", len(pages), meta={"source": source, "file_id": file_id}
            )
        except Exception as exc:
            logger.warning("pdf_usage_logging_failed error_type=%s", type(exc).__name__)

        documents: list[dict] = []
        for index, (page_number, chunks) in enumerate(pages, start=1):
            for chunk_index, text in enumerate(chunks):
                await _check_cancelled(job_id)
                documents.append(
                    await PdfService.embed_chunk(
                        owner, file_id, file["conversation_id"], page_number, chunk_index, text
                    )
                )
            if job_id:
                await asyncio.to_thread(
                    JobService.update, job_id, stage="chunk_embed", progress=index
                )
        await _check_cancelled(job_id)
        inserted = await FilesRepo.insert_chunks(documents)
        await _check_cancelled(job_id)
        return inserted

    @staticmethod
    async def ingest_upload(
        *,
        user_id: str,
        filename: str,
        pdf_bytes: bytes,
        conversation_id: str | None,
        plan: str,
        source: str = "ws_upload",
        mime: str = "application/pdf",
        on_stage: Callable[[str], Awaitable[None]] | None = None,
    ) -> dict:
        if on_stage is not None:
            await on_stage("extract_text")
        prepared = await PdfIngestWorker.prepare_upload(
            user_id=user_id,
            filename=filename,
            pdf_bytes=pdf_bytes,
            conversation_id=conversation_id,
            mime=mime,
        )
        try:
            if on_stage is not None:
                await on_stage("chunk_embed")
            count = await PdfIngestWorker._index_pages(prepared, plan=plan, source=source)
        except BaseException:
            await PdfIngestWorker.discard_upload(
                user_id, prepared.file["_id"], prepared.file["storage_path"]
            )
            raise
        return {"file": prepared.file, "pages": len(prepared.chunks_by_page), "chunks": count}

    @staticmethod
    async def ingest_pdf_job(
        job_id: str,
        user_id: str,
        plan: str,
        file_id: str,
        storage_path: str,
        conversation_id: str | None,
        *,
        prepared: PreparedPDF | None = None,
    ) -> None:
        try:
            await _check_cancelled(job_id)
            await asyncio.to_thread(
                JobService.update, job_id, status="running", stage="extract_text", progress=0
            )
            if prepared is None:
                pages = await asyncio.to_thread(PdfService.read_pdf_text_by_page, storage_path)
                prepared = PreparedPDF(
                    file={"_id": file_id, "user_id": user_id, "conversation_id": conversation_id},
                    chunks_by_page=PdfService.plan_chunks(pages),
                )
            total_pages = len(prepared.chunks_by_page)
            await asyncio.to_thread(JobService.update, job_id, total=total_pages)
            count = await PdfIngestWorker._index_pages(
                prepared, plan=plan, source="ingest_job", job_id=job_id
            )
        except (asyncio.CancelledError, _JobCancelled) as exc:
            await PdfIngestWorker.discard_upload(user_id, file_id, storage_path)
            await asyncio.to_thread(
                JobService.update, job_id, status="cancelled", stage="cancelled"
            )
            if isinstance(exc, asyncio.CancelledError):
                raise
        except Exception as exc:
            await PdfIngestWorker.discard_upload(user_id, file_id, storage_path)
            if isinstance(exc, PdfIngestError):
                message = exc.detail
                stage = "quota_exceeded" if exc.status_code == 429 else "error"
            else:
                logger.warning("pdf_job_failed error_type=%s", type(exc).__name__)
                message, stage = "PDF indexing failed", "error"
            await asyncio.to_thread(
                JobService.update, job_id, status="error", stage=stage, error=message
            )
        else:
            await asyncio.to_thread(
                JobService.update,
                job_id,
                status="done",
                stage="done",
                result={"chunks_inserted": count, "pages": total_pages},
            )
