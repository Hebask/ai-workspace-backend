from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.api import http_files
from app.core.config import settings
from app.repositories.chat_repo import ChatRepo
from app.repositories.files_repo import FilesRepo
from app.repositories.usage_repo import UsageRepo
from app.services.embeddings_service import EmbeddingsService
from app.services.job_service import JobService
from app.services.pdf_service import PdfService, _chunk_text
from app.services.usage_service import UsageService


def make_pdf(*pages: str, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(300, 300)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject(
                    {
                        NameObject("/F1"): DictionaryObject(
                            {
                                NameObject("/Type"): NameObject("/Font"),
                                NameObject("/Subtype"): NameObject("/Type1"),
                                NameObject("/BaseFont"): NameObject("/Helvetica"),
                            }
                        )
                    }
                )
            }
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 5 200 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if encrypted:
        writer.encrypt("synthetic-pdf-fixture")
    data = BytesIO()
    writer.write(data)
    return data.getvalue()


@dataclass
class UploadState:
    files: dict[str, dict] = field(default_factory=dict)
    chunks: list[dict] = field(default_factory=list)
    jobs: dict[str, dict] = field(default_factory=dict)
    events: list[tuple] = field(default_factory=list)
    owner: dict = field(default_factory=lambda: {"_id": "account-1", "plan": "pro"})
    allow_pages: bool = True
    fail_insert: bool = False
    cancel_on_embedding: bool = False
    fail_enqueue: bool = False


@pytest.fixture
def upload_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    state = UploadState()
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))

    async def create_file(*, file_id: str, **fields) -> dict:
        document = {"_id": file_id, **fields}
        state.files[file_id] = document
        return document

    async def delete_file(owner: str, file_id: str) -> None:
        assert state.files[file_id]["user_id"] == owner
        del state.files[file_id]
        state.chunks[:] = [chunk for chunk in state.chunks if chunk["file_id"] != file_id]

    async def insert_chunks(chunks: list[dict]) -> int:
        state.chunks.extend(chunks)
        if state.fail_insert:
            raise RuntimeError("synthetic backend detail")
        return len(chunks)

    async def get_conversation(owner: str, conversation_id: str) -> dict | None:
        if (owner, conversation_id) == ("account-1", "owned-conversation"):
            return {"_id": conversation_id}
        return None

    def reserve(owner: str, plan: str, kind: str, pages: int) -> tuple[bool, int, int]:
        state.events.append(("reserve", owner, plan, kind, pages))
        return state.allow_pages, 0, 10

    async def record(owner: str, kind: str, pages: int, *, meta: dict) -> None:
        state.events.append(("record", owner, kind, pages, meta["source"]))

    async def embed(text: str) -> list[float]:
        state.events.append(("embed", text))
        if state.cancel_on_embedding:
            next(iter(state.jobs.values()))["cancel_requested"] = True
        return [1.0, 0.0] if "orchard" in text else [0.0, 1.0]

    def create_job(job_id: str, payload: dict) -> None:
        if state.fail_enqueue:
            raise RuntimeError("synthetic Redis detail")
        state.jobs[job_id] = {"payload": payload, "status": "queued"}

    def update_job(job_id: str, **updates) -> None:
        state.jobs[job_id].update(updates)

    def cancelled(job_id: str) -> bool:
        return bool(state.jobs[job_id].get("cancel_requested"))

    monkeypatch.setattr(FilesRepo, "create_file", create_file)
    monkeypatch.setattr(FilesRepo, "delete_file", delete_file)
    monkeypatch.setattr(FilesRepo, "insert_chunks", insert_chunks)
    monkeypatch.setattr(ChatRepo, "get_conversation", get_conversation)
    monkeypatch.setattr(UsageService, "add_and_check", reserve)
    monkeypatch.setattr(UsageRepo, "log_event", record)
    monkeypatch.setattr(EmbeddingsService, "embed_text", embed)
    monkeypatch.setattr(JobService, "create", create_job)
    monkeypatch.setattr(JobService, "update", update_job)
    monkeypatch.setattr(JobService, "get", state.jobs.get)
    monkeypatch.setattr(JobService, "is_cancel_requested", cancelled)

    app = FastAPI()
    app.include_router(http_files.router)
    app.dependency_overrides[http_files.get_current_user] = lambda: state.owner
    with TestClient(app) as client:
        yield client, state


def upload(client: TestClient, pdf: bytes, *, asynchronous: bool = False, **fields):
    return client.post(
        "/files/upload-async" if asynchronous else "/files/upload",
        files={"file": ("sample.pdf", pdf, "application/pdf")},
        data=fields or None,
    )


def test_valid_pdf_charges_once_before_embedding_and_is_retrievable(upload_api):
    client, state = upload_api
    response = upload(
        client,
        make_pdf("orchard opens at nine", "pond closes at eight"),
        conversation_id="owned-conversation",
    )

    assert response.status_code == 200
    assert response.json()["pages"] == response.json()["chunks"] == 2
    assert state.events[0] == ("reserve", "account-1", "pro", "pdf_pages", 2)
    assert state.events[1] == ("record", "account-1", "pdf_pages", 2, "http_upload")
    assert [event[0] for event in state.events] == ["reserve", "record", "embed", "embed"]
    assert [chunk["conversation_id"] for chunk in state.chunks] == ["owned-conversation"] * 2
    results = asyncio.run(PdfService.retrieve_top_k("orchard", state.chunks, 1))
    assert results[0]["page"] == 1


def test_duplicate_upload_filenames_never_overwrite(upload_api):
    client, _ = upload_api
    first = upload(client, make_pdf("first page")).json()["file"]["storage_path"]
    second = upload(client, make_pdf("second page")).json()["file"]["storage_path"]
    assert first != second
    assert Path(first).is_file()
    assert Path(second).is_file()


def test_quota_rejection_does_not_embed_or_retain_the_upload(upload_api, tmp_path):
    client, state = upload_api
    state.allow_pages = False

    response = upload(client, make_pdf("sample text"))

    assert response.status_code == 429
    assert state.events == [("reserve", "account-1", "pro", "pdf_pages", 1)]
    assert not state.files and not state.chunks and not list(tmp_path.rglob("*.pdf"))


def test_invalid_pdf_and_foreign_conversation_stop_before_quota(upload_api, tmp_path):
    client, state = upload_api
    assert upload(client, b"%PDF-1.7\nmalformed").status_code == 400
    assert upload(client, make_pdf("sample"), conversation_id="another-account").status_code == 404
    assert not state.files and not state.events and not list(tmp_path.rglob("*.pdf"))


def test_encrypted_pdf_is_rejected_before_quota(upload_api):
    client, state = upload_api
    assert upload(client, make_pdf("encrypted sample", encrypted=True)).status_code == 400
    assert not state.files and not state.events


@pytest.mark.parametrize("setting,limit", [("pdf_max_pages", 1), ("pdf_max_text_chars", 4)])
def test_pdf_parser_limits_are_enforced(upload_api, monkeypatch, setting, limit):
    client, state = upload_api
    monkeypatch.setattr(settings, setting, limit)
    assert upload(client, make_pdf("text on page one", "text on page two")).status_code == 413
    assert not state.files and not state.events


def test_chunk_limit_is_checked_before_quota(upload_api, monkeypatch):
    client, state = upload_api
    monkeypatch.setattr(settings, "rag_chunk_size", 5)
    monkeypatch.setattr(settings, "rag_chunk_overlap", 1)
    monkeypatch.setattr(settings, "pdf_max_chunks", 1)
    assert upload(client, make_pdf("sample text with multiple chunks")).status_code == 413
    assert not state.files and not state.events


def test_oversized_multipart_stream_is_rejected_before_form_parse(upload_api, monkeypatch):
    client, state = upload_api
    monkeypatch.setattr(settings, "pdf_max_upload_bytes", 10)
    body = iter(
        [
            b'--bodycap\r\nContent-Disposition: form-data; name="file"; filename="sample.pdf"\r\n'
            b"Content-Type: application/pdf\r\n\r\n",
            b"x" * (70 * 1024),
            b"\r\n--bodycap--\r\n",
        ]
    )
    response = client.post(
        "/files/upload",
        content=body,
        headers={"Content-Type": "multipart/form-data; boundary=bodycap"},
    )

    assert response.status_code == 413
    assert not state.files and not state.events


def test_file_byte_limit_is_separate_from_request_overhead(upload_api, monkeypatch):
    client, state = upload_api
    monkeypatch.setattr(settings, "pdf_max_upload_bytes", 10)
    assert upload(client, make_pdf("sample text")).status_code == 413
    assert not state.files and not state.events


def test_partial_database_write_is_removed_and_error_is_redacted(upload_api, tmp_path):
    client, state = upload_api
    state.fail_insert = True

    response = upload(client, make_pdf("sample text"), asynchronous=True)
    status = client.get(f"/files/jobs/{response.json()['job_id']}")

    assert response.status_code == status.status_code == 200
    assert status.json()["status"] == "error"
    assert status.json()["error"] == "PDF indexing failed"
    assert not state.files and not state.chunks and not list(tmp_path.rglob("*.pdf"))


def test_failed_queue_creation_removes_prepared_upload(upload_api, tmp_path):
    client, state = upload_api
    state.fail_enqueue = True

    response = upload(client, make_pdf("sample text"), asynchronous=True)

    assert response.status_code == 503
    assert response.json()["detail"] == "PDF indexing queue is unavailable"
    assert not state.files and not state.events and not list(tmp_path.rglob("*.pdf"))


def test_background_cancel_cleans_up_and_job_status_is_user_scoped(upload_api, tmp_path):
    client, state = upload_api
    state.cancel_on_embedding = True
    response = upload(client, make_pdf("page one", "page two"), asynchronous=True)

    status_url = f"/files/jobs/{response.json()['job_id']}"
    assert client.get(status_url).json()["status"] == "cancelled"
    assert [event[0] for event in state.events] == ["reserve", "record", "embed"]
    assert not state.files and not state.chunks and not list(tmp_path.rglob("*.pdf"))

    state.owner = {"_id": "another-account", "plan": "free"}
    assert client.get(status_url).status_code == 403


def test_invalid_overlap_fails_instead_of_looping():
    with pytest.raises(ValueError, match="overlap"):
        _chunk_text("sample text", 5, 5)
    assert _chunk_text("abcdefgh", 4, 2) == ["abcd", "cdef", "efgh"]


def test_background_upload_records_done_with_page_and_chunk_totals(upload_api):
    client, state = upload_api
    response = upload(client, make_pdf("first page", "second page"), asynchronous=True)
    job = client.get(f"/files/jobs/{response.json()['job_id']}").json()

    assert response.status_code == 200
    assert job["status"] == "done"
    assert job["result"] == {"chunks_inserted": 2, "pages": 2}
    assert state.events[0] == ("reserve", "account-1", "pro", "pdf_pages", 2)
    assert job["payload"]["file_id"] == response.json()["file"]["_id"]
