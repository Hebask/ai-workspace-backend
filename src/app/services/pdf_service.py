from __future__ import annotations

from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from app.core.config import settings
from app.services.embeddings_service import EmbeddingsService


class PdfIngestError(Exception):
    """An ingestion error safe to return to HTTP and WebSocket callers."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _chunk_text(text: str, chunk_size: int, overlap: int) -> list[str]:
    if not 0 <= overlap < chunk_size:
        raise ValueError("Chunk overlap must be smaller than the chunk size")
    text = text.strip()
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + chunk_size, len(text))
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end == len(text):
            break
        start = end - overlap
    return chunks


def _cosine(a: list[float], b: list[float]) -> float:
    va = np.array(a, dtype=np.float32)
    vb = np.array(b, dtype=np.float32)
    denom = (np.linalg.norm(va) * np.linalg.norm(vb)) + 1e-12
    return float(np.dot(va, vb) / denom)


class PdfService:
    @staticmethod
    def save_pdf_bytes(user_id: str, pdf_bytes: bytes, filename: str) -> str:
        if not user_id or user_id in {".", ".."} or any(char in user_id for char in "/\\"):
            raise ValueError("Invalid storage owner")
        if len(pdf_bytes) > settings.pdf_max_upload_bytes:
            raise PdfIngestError(413, "PDF exceeds the upload size limit")
        out_dir = Path(settings.storage_dir) / "files" / user_id
        out_dir.mkdir(parents=True, exist_ok=True)

        # The caller's filename is only metadata. It cannot affect the disk path.
        path: Path | None = None
        try:
            with NamedTemporaryFile(dir=out_dir, suffix=".pdf", delete=False) as target:
                path = Path(target.name)
                target.write(pdf_bytes)
            return str(path)
        except BaseException:
            if path is not None:
                path.unlink(missing_ok=True)
            raise

    @staticmethod
    def read_pdf_text_by_page(source: str | BytesIO) -> list[tuple[int, str]]:
        pages: list[tuple[int, str]] = []
        characters = 0
        try:
            reader = PdfReader(source)
            if reader.is_encrypted:
                raise PdfIngestError(400, "Encrypted PDFs are unsupported")
            if len(reader.pages) > settings.pdf_max_pages:
                raise PdfIngestError(413, "PDF exceeds the page limit")
            for page_number, page in enumerate(reader.pages, start=1):
                text = page.extract_text() or ""
                characters += len(text)
                if characters > settings.pdf_max_text_chars:
                    raise PdfIngestError(413, "PDF exceeds the extracted text limit")
                pages.append((page_number, text))
        except (PdfReadError, ValueError, TypeError, KeyError, RecursionError) as exc:
            raise PdfIngestError(400, "PDF could not be read") from exc
        if not pages:
            raise PdfIngestError(400, "PDF must contain at least one page")
        return pages

    @staticmethod
    def plan_chunks(pages: list[tuple[int, str]]) -> list[tuple[int, list[str]]]:
        planned: list[tuple[int, list[str]]] = []
        count = 0
        for page_number, text in pages:
            chunks = _chunk_text(text, settings.rag_chunk_size, settings.rag_chunk_overlap)
            count += len(chunks)
            if count > settings.pdf_max_chunks:
                raise PdfIngestError(413, "PDF exceeds the chunk limit")
            planned.append((page_number, chunks))
        return planned

    @staticmethod
    async def embed_chunk(
        user_id: str,
        file_id: str,
        conversation_id: str | None,
        page_number: int,
        chunk_index: int,
        text: str,
    ) -> dict:
        embedding = await EmbeddingsService.embed_text(text)
        return {
            "user_id": user_id,
            "file_id": file_id,
            "conversation_id": conversation_id,
            "page": page_number,
            "chunk_index": chunk_index,
            "text": text,
            "embedding": embedding,
            "created_at": datetime.now(timezone.utc),
        }

    @staticmethod
    async def chunk_and_embed_pages(
        user_id: str,
        file_id: str,
        conversation_id: str | None,
        pages: list[tuple[int, str]],
    ) -> list[dict]:
        return [
            await PdfService.embed_chunk(user_id, file_id, conversation_id, page, index, text)
            for page, chunks in PdfService.plan_chunks(pages)
            for index, text in enumerate(chunks)
        ]

    @staticmethod
    async def retrieve_top_k(query: str, chunks: list[dict], k: int) -> list[dict]:
        if not chunks or k <= 0:
            return []
        query_embedding = await EmbeddingsService.embed_text(query)
        scored = []
        for chunk in chunks:
            embedding = chunk.get("embedding")
            if not isinstance(embedding, list) or len(embedding) != len(query_embedding):
                continue
            score = _cosine(query_embedding, embedding)
            scored.append((score, chunk))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [chunk for _, chunk in scored[:k]]
