from secrets import token_urlsafe

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_settings_load_existing_env_aliases(monkeypatch):
    monkeypatch.setenv("PDF_MAX_PAGES", "25")
    monkeypatch.setenv("RAG_CHUNK_SIZE", "400")
    monkeypatch.setenv("RAG_CHUNK_OVERLAP", "0")
    settings = Settings(_env_file=None)

    assert settings.pdf_max_pages == 25
    assert settings.rag_chunk_size == 400
    assert settings.rag_chunk_overlap == 0


def test_chunk_overlap_cannot_equal_chunk_size(monkeypatch):
    monkeypatch.setenv("RAG_CHUNK_SIZE", "100")
    monkeypatch.setenv("RAG_CHUNK_OVERLAP", "100")

    with pytest.raises(ValidationError, match="RAG_CHUNK_OVERLAP"):
        Settings(_env_file=None)


def test_weak_signing_key_validation_does_not_display_input(monkeypatch):
    weak_value = "short-value"
    monkeypatch.setenv("JWT_SECRET", weak_value)

    with pytest.raises(ValidationError, match="JWT_SECRET") as error:
        Settings(_env_file=None)
    assert weak_value not in str(error.value)


def test_signing_configuration_is_secret_in_diagnostics(monkeypatch):
    key = token_urlsafe(48)
    monkeypatch.setenv("JWT_SECRET", key)
    settings = Settings(_env_file=None)

    assert settings.signing_key() == key
    assert key not in repr(settings)
