from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.http_auth import UsersRepo
from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token, create_token, decode_token
from app.main import app


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret", SecretStr(token_urlsafe(48)))
    user = {
        "_id": "fixture-account",
        "email": "example@example.test",
        "plan": "pro",
        "created_at": datetime.now(UTC),
        "password_hash": "not-a-real-hash",
    }
    monkeypatch.setattr(UsersRepo, "get_by_id", AsyncMock(return_value=user))
    return user


def test_http_identity_comes_from_the_current_account(account):
    token = create_access_token(account["_id"], "previous@example.test")
    response = TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 200
    assert response.json()["plan"] == "pro"
    assert response.json()["email"] == account["email"]
    assert "password_hash" not in response.json()


@pytest.mark.parametrize("mode", ["malformed", "expired", "refresh"])
def test_bad_access_tokens_return_a_redacted_401(account, mode):
    if mode == "refresh":
        token = create_refresh_token(account["_id"], account["email"])
    elif mode == "expired":
        token = create_token({"sub": account["_id"], "type": "access"}, timedelta(minutes=-1))
    else:
        token = "invalid-token-fixture"

    response = TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.json() == {"detail": "Invalid credentials"}


def test_refresh_uses_current_account_details(account):
    token = create_refresh_token(account["_id"], "previous@example.test")

    response = TestClient(app).post("/auth/refresh", json={"refresh_token": token})
    assert response.status_code == 200
    assert decode_token(response.json()["access_token"])["email"] == account["email"]


def test_token_for_removed_account_is_rejected(account, monkeypatch):
    monkeypatch.setattr(UsersRepo, "get_by_id", AsyncMock(return_value=None))
    token = create_access_token(account["_id"], account["email"])

    response = TestClient(app).get("/auth/me", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 401


def test_registration_validation_excludes_password_input():
    invalid_password = "short"
    response = TestClient(app).post(
        "/auth/register",
        json={"email": "example@example.com", "password": invalid_password},
    )

    assert response.status_code == 422
    assert not any("input" in error for error in response.json()["detail"])
    assert invalid_password not in response.text


def test_server_errors_do_not_echo_raw_details(monkeypatch):
    from app.services.auth_service import AuthService

    raw_detail = "synthetic upstream error detail"
    monkeypatch.setattr(AuthService, "login", AsyncMock(side_effect=RuntimeError(raw_detail)))

    response = TestClient(app, raise_server_exceptions=False).post(
        "/auth/login",
        json={"email": "example@example.com", "password": "fixture-password"},
    )

    assert response.status_code == 500
    assert response.json() == {"detail": "An internal error occurred"}
