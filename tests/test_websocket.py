from __future__ import annotations

import asyncio
from threading import Event
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api import ws


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    app = FastAPI()
    app.include_router(ws.router)
    resolver = AsyncMock(
        return_value={
            "_id": "fixture-owner",
            "email": "fixture@example.invalid",
            "plan": "pro",
            "password_hash": "fixture hash",
        }
    )
    monkeypatch.setattr(ws, "resolve_access_user", resolver)
    yield TestClient(app), resolver


def authenticate(socket):
    assert socket.receive_json()["type"] == "hello"
    socket.send_json({"action": "auth", "token": "fixture"})
    assert socket.receive_json()["type"] == "authed"


def test_authenticates_from_current_account_and_prevents_reauth(client):
    api, resolver = client
    with api.websocket_connect("/ws") as connection:
        assert connection.receive_json()["type"] == "hello"
        connection.send_json({"action": "ping"})
        assert connection.receive_json()["type"] == "error"
        connection.send_json({"action": "auth", "token": "Bearer fixture"})
        assert connection.receive_json() == {
            "type": "authed",
            "user": {"_id": "fixture-owner", "email": "fixture@example.invalid", "plan": "pro"},
        }
        connection.send_json({"action": "auth", "token": "different fixture"})
        assert connection.receive_json()["error"] == "Socket is already authenticated"
        connection.send_json({"action": "ping"})
        assert connection.receive_json()["type"] == "pong"
    resolver.assert_awaited_once_with("fixture")


def test_authentication_and_provider_errors_omit_underlying_detail(client, monkeypatch):
    api, resolver = client
    resolver.side_effect = HTTPException(401, "synthetic diagnostic")
    with api.websocket_connect("/ws") as connection:
        assert connection.receive_json()["type"] == "hello"
        connection.send_json({"action": "auth", "token": "fixture"})
        assert connection.receive_json() == {"type": "error", "error": "Invalid credentials"}

    resolver.side_effect = None
    monkeypatch.setattr(
        ws.MCPClient, "list_tools", AsyncMock(side_effect=RuntimeError("synthetic diagnostic"))
    )
    with api.websocket_connect("/ws") as connection:
        authenticate(connection)
        connection.send_json({"action": "mcp_tool_list", "job_id": "fixture-job"})
        assert connection.receive_json()["type"] == "started"
        assert connection.receive_json() == {
            "type": "error",
            "job_id": "fixture-job",
            "error": "Action failed",
        }


def test_checks_frame_size_json_and_field_types(client, monkeypatch):
    api, _ = client
    monkeypatch.setattr(ws.settings, "ws_max_message_bytes", 1024)
    with api.websocket_connect("/ws") as connection:
        authenticate(connection)
        connection.send_bytes(b"binary")
        assert connection.receive_json()["error"] == "Expected a text frame"
        connection.send_json(["ping"])
        assert connection.receive_json()["error"] == "Invalid request fields"
        connection.send_json({"action": "ping", "limit": True})
        assert connection.receive_json()["error"] == "Invalid request fields"
        connection.send_text('{"action":"mcp_tool_call","args":{"number":NaN}}')
        assert connection.receive_json()["error"] == "Invalid JSON"
        connection.send_text("é" * 513)
        with pytest.raises(WebSocketDisconnect) as caught:
            connection.receive_json()
        assert caught.value.code == 1009


def test_keeps_control_frames_responsive_and_cancels_jobs_on_disconnect(client, monkeypatch):
    api, _ = client
    finished = Event()
    active: set[str] = set()

    async def await_cancellation(_provider, name, _arguments):
        active.add(name)
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(name)
            if not active:
                finished.set()

    monkeypatch.setattr(ws.MCPClient, "call_tool", await_cancellation)
    with api.websocket_connect("/ws") as connection:
        authenticate(connection)
        for index in range(4):
            ident = f"job-{index}"
            connection.send_json({"action": "mcp_tool_call", "tool": ident, "job_id": ident})
            assert connection.receive_json() == {
                "type": "started",
                "action": "mcp_tool_call",
                "job_id": ident,
            }
        connection.send_json({"action": "mcp_tool_call", "tool": "duplicate", "job_id": "job-0"})
        assert connection.receive_json()["error"] == "Job ID already in use"
        connection.send_json({"action": "mcp_tool_call", "tool": "extra", "job_id": "job-5"})
        assert connection.receive_json()["error"] == "Too many active jobs"
        connection.send_json({"action": "ping"})
        assert connection.receive_json()["type"] == "pong"
        connection.send_json({"action": "cancel", "job_id": "job-0"})
        assert connection.receive_json() == {"type": "cancelling", "job_id": "job-0"}
        assert connection.receive_json() == {"type": "cancelled", "job_id": "job-0"}
    assert finished.wait(timeout=2)


def test_upload_uses_shared_ingestion_and_keeps_progress_events(client, monkeypatch):
    api, _ = client

    async def ingest(**kwargs):
        assert kwargs["user_id"] == "fixture-owner"
        assert kwargs["plan"] == "pro"
        assert kwargs["filename"] == "fixture.pdf"
        assert kwargs["pdf_bytes"] == b"%PDF-fixture"
        await kwargs["on_stage"]("extract_text")
        await kwargs["on_stage"]("chunk_embed")
        return {"file": {"_id": "fixture-file"}, "pages": 1, "chunks": 2}

    ingestion = AsyncMock(side_effect=ingest)
    monkeypatch.setattr(ws.PdfIngestWorker, "ingest_upload", ingestion)
    with api.websocket_connect("/ws") as connection:
        authenticate(connection)
        connection.send_json({"action": "upload_pdf", "content_b64": "invalid!"})
        assert connection.receive_json()["error"] == "Invalid base64 PDF"
        connection.send_json(
            {
                "action": "upload_pdf",
                "job_id": "fixture-job",
                "filename": "fixture.pdf",
                "content_b64": "JVBERi1maXh0dXJl",
            }
        )
        assert connection.receive_json()["type"] == "started"
        assert connection.receive_json()["stage"] == "extract_text"
        assert connection.receive_json()["stage"] == "chunk_embed"
        assert connection.receive_json() == {
            "type": "result",
            "action": "upload_pdf",
            "job_id": "fixture-job",
            "file": {"_id": "fixture-file"},
            "pages": 1,
            "chunks": 2,
        }
    ingestion.assert_awaited_once()


def test_assistant_images_reserve_image_quota_before_calling_provider(client, monkeypatch):
    from unittest.mock import Mock, call

    api, _ = client
    usage = Mock(side_effect=[(True, 1, 500), (False, 100, 100)])
    monkeypatch.setattr(ws.UsageService, "add_and_check", usage)
    monkeypatch.setattr(ws.UsageRepo, "log_event", AsyncMock())
    monkeypatch.setattr(
        ws.ChatRepo, "ensure_conversation", AsyncMock(return_value={"_id": "fixture-conversation"})
    )
    monkeypatch.setattr(ws.ChatRepo, "add_message", AsyncMock())
    monkeypatch.setattr(ws.ChatRepo, "touch_conversation", AsyncMock())
    generate = AsyncMock()
    monkeypatch.setattr(ws.ImageService, "generate_and_save", generate)

    with api.websocket_connect("/ws") as connection:
        authenticate(connection)
        connection.send_json(
            {"action": "assistant", "job_id": "fixture-job", "message": "/image green balloon"}
        )
        assert connection.receive_json()["type"] == "started"
        assert connection.receive_json() == {
            "type": "error",
            "job_id": "fixture-job",
            "error": "Quota exceeded",
            "kind": "image",
            "used": 100,
            "limit": 100,
        }
    assert usage.call_args_list == [
        call("fixture-owner", "pro", "chat", 1),
        call("fixture-owner", "pro", "image", 1),
    ]
    generate.assert_not_awaited()
