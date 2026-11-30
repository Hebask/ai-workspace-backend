from __future__ import annotations

import math
from collections.abc import Collection
from threading import Lock
from time import monotonic

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


class RequestRateLimit:
    """Bound expensive local requests by client address and time window."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        paths: Collection[str],
        requests_per_window: int,
        window_seconds: int,
        max_clients: int = 4096,
    ):
        self.app = app
        self.paths = frozenset(paths)
        self.requests_per_window = requests_per_window
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._clients: dict[str, int] = {}
        self._ends_at = 0.0
        self._lock = Lock()

    def _retry_after(self, client: str) -> int | None:
        with self._lock:
            now = monotonic()
            if now >= self._ends_at:
                self._clients.clear()
                self._ends_at = now + self.window_seconds
            count = self._clients.get(client)
            full = count is None and len(self._clients) >= self.max_clients
            if full or count is not None and count >= self.requests_per_window:
                return max(1, math.ceil(self._ends_at - now))
            self._clients[client] = (count or 0) + 1
            return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"].rstrip("/") in self.paths
        ):
            client = scope.get("client")
            retry = self._retry_after(client[0] if client else "unknown")
            if retry is not None:
                response = JSONResponse(
                    {"detail": "Request limit reached. Try again later."},
                    status_code=429,
                    headers={"Retry-After": str(retry)},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
