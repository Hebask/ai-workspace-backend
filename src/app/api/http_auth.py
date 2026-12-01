from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from jose import JWTError
from pydantic import BaseModel, EmailStr, field_validator

from app.core.security import create_access_token, create_refresh_token, decode_token
from app.repositories.users_repo import UsersRepo
from app.services.auth_service import AuthService

router = APIRouter(prefix="/auth", tags=["auth"])


class AuthResponse(BaseModel):
    user: dict
    access_token: str
    refresh_token: str


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

    @field_validator("password")
    @classmethod
    def validate_password_length(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be at most 72 bytes")
        return value


class RegisterRequest(LoginRequest):
    @field_validator("password")
    @classmethod
    def validate_minimum_password_length(cls, value: str) -> str:
        if len(value) < 8:
            raise ValueError("Password must be at least 8 characters")
        return value


class RefreshRequest(BaseModel):
    refresh_token: str


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Bearer"}
    )


async def _resolve_token_user(token: str, token_type: Literal["access", "refresh"]) -> dict:
    if not token or len(token) > 8192:
        raise _invalid_credentials()
    try:
        payload = decode_token(token)
    except JWTError:
        raise _invalid_credentials() from None

    user_id = payload.get("sub")
    if payload.get("type") != token_type or not isinstance(user_id, str) or not user_id:
        raise _invalid_credentials()
    user = await UsersRepo.get_by_id(user_id)
    if user is None:
        raise _invalid_credentials()
    return user


async def resolve_access_user(token: str) -> dict:
    """Verify an access token and load its current account and plan."""
    return await _resolve_token_user(token, "access")


async def get_current_user(authorization: str = Header(default="")) -> dict:
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer":
        raise _invalid_credentials()
    return await resolve_access_user(token.strip())


@router.post("/register", response_model=AuthResponse)
async def register(req: RegisterRequest):
    return await AuthService.register(req.email, req.password)


@router.post("/login", response_model=AuthResponse)
async def login(req: LoginRequest):
    return await AuthService.login(req.email, req.password)


@router.get("/me")
async def me(user: dict = Depends(get_current_user)):
    return {
        "_id": user["_id"],
        "email": user["email"],
        "plan": user.get("plan", "free"),
        "created_at": user["created_at"],
    }


@router.post("/refresh")
async def refresh(req: RefreshRequest):
    token = req.refresh_token.strip()
    scheme, _, bearer_value = token.partition(" ")
    if scheme.lower() == "bearer":
        token = bearer_value.strip()

    user = await _resolve_token_user(token, "refresh")
    return {
        "access_token": create_access_token(user["_id"], user["email"]),
        "refresh_token": create_refresh_token(user["_id"], user["email"]),
    }
