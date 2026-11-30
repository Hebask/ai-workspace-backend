from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import main


def test_liveness_performs_no_dependency_io(monkeypatch):
    mongo = AsyncMock(side_effect=AssertionError("liveness queried Mongo"))
    redis = AsyncMock(side_effect=AssertionError("liveness queried Redis"))
    monkeypatch.setattr(main, "_mongo_available", mongo)
    monkeypatch.setattr(main, "_redis_available", redis)

    response = TestClient(main.app).get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "env": main.settings.env}
    mongo.assert_not_called()
    redis.assert_not_called()


def test_readiness_reports_degraded_dependencies_without_raw_errors(monkeypatch):
    monkeypatch.setattr(main, "_mongo_available", AsyncMock(return_value=True))
    monkeypatch.setattr(
        main, "_redis_available", AsyncMock(side_effect=RuntimeError("synthetic Redis detail"))
    )

    response = TestClient(main.app).get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False,
        "dependencies": {"mongo": "ok", "redis": "unavailable"},
    }


def test_readiness_returns_ok_when_both_backends_answer(monkeypatch):
    for name in ("_mongo_available", "_redis_available"):
        monkeypatch.setattr(main, name, AsyncMock(return_value=True))

    response = TestClient(main.app).get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "dependencies": {"mongo": "ok", "redis": "ok"},
    }


def test_startup_requires_signing_configuration_before_connecting(monkeypatch):
    index_init = AsyncMock()
    monkeypatch.setattr(main.UsersRepo, "ensure_indexes", index_init)
    monkeypatch.setattr(main.settings, "jwt_secret", None)

    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        with TestClient(main.app):
            pass
    index_init.assert_not_called()
