import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.http_auth import router as auth_router
from app.api.http_billing import router as billing_router
from app.api.http_conversations import router as conversations_router
from app.api.http_files import router as files_router
from app.api.http_files_list import router as files_list_router
from app.api.http_images import router as images_router
from app.api.http_images_list import router as images_list_router
from app.api.http_usage import router as usage_router
from app.api.ws import router as ws_router
from app.core.config import settings
from app.core.db import close_mongo, get_mongo_client
from app.core.logging import log_event, setup_logging
from app.core.rate_limit import RequestRateLimit
from app.core.redis import close_redis, get_redis
from app.repositories.chat_repo import ChatRepo
from app.repositories.files_repo import FilesRepo
from app.repositories.usage_repo import UsageRepo
from app.repositories.users_repo import UsersRepo

logger = logging.getLogger("app")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    settings.signing_key()
    setup_logging(settings.debug)
    try:
        try:
            await UsersRepo.ensure_indexes()
            await ChatRepo.ensure_indexes()
            await FilesRepo.ensure_indexes()
            await UsageRepo.ensure_indexes()
        except Exception as exc:
            log_event(
                logger, logging.ERROR, "index_initialization_failed", error_type=type(exc).__name__
            )
            raise RuntimeError("Database indexes could not be initialized") from None

        log_event(logger, logging.INFO, "workspace_started")
        yield
    finally:
        close_mongo()
        await asyncio.to_thread(close_redis)


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    log_event(
        logger,
        logging.ERROR,
        "request_failed",
        method=request.method,
        error_type=type(exc).__name__,
    )
    return JSONResponse(status_code=500, content={"detail": "An internal error occurred"})


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    details = [
        {"loc": error["loc"], "msg": error["msg"], "type": error["type"]} for error in exc.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": details})


app.add_middleware(
    RequestRateLimit,
    paths={
        "/auth/login",
        "/auth/register",
        "/auth/refresh",
        "/files/upload",
        "/files/upload-async",
    },
    requests_per_window=60,
    window_seconds=60,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(ws_router)
app.include_router(files_router)
app.include_router(images_router)
app.include_router(files_list_router)
app.include_router(images_list_router)
app.include_router(conversations_router)
app.include_router(usage_router)
app.include_router(billing_router)


@app.get("/health")
async def health() -> dict[str, str | bool]:
    return {"ok": True, "env": settings.env}


async def _mongo_available() -> bool:
    reply = await get_mongo_client().admin.command("ping")
    return bool(reply.get("ok"))


async def _redis_available() -> bool:
    return bool(await asyncio.to_thread(get_redis().ping))


async def _dependency_status(probe: Callable[[], Awaitable[bool]]) -> str:
    try:
        async with asyncio.timeout(3):
            if await probe():
                return "ok"
    except Exception as exc:
        log_event(logger, logging.WARNING, "readiness_probe_failed", error_type=type(exc).__name__)
    return "unavailable"


@app.get("/ready")
async def ready() -> JSONResponse:
    mongo, redis = await asyncio.gather(
        _dependency_status(_mongo_available), _dependency_status(_redis_available)
    )
    is_ready = mongo == redis == "ok"
    return JSONResponse(
        content={"ok": is_ready, "dependencies": {"mongo": mongo, "redis": redis}},
        status_code=200 if is_ready else 503,
    )
