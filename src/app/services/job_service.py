from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from redis.exceptions import WatchError

from app.core.redis import get_redis

_TERMINAL_STATES = {"done", "error", "cancelled"}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class JobService:
    @staticmethod
    def _key(job_id: str) -> str:
        return f"job:{job_id}"

    @staticmethod
    def create(job_id: str, payload: dict[str, Any], ttl_sec: int = 6 * 60 * 60) -> None:
        data = {
            "job_id": job_id,
            "status": "queued",
            "stage": "created",
            "progress": 0,
            "total": payload.get("total"),
            "error": None,
            "result": None,
            "cancel_requested": False,
            "updated_at": _now_iso(),
            "payload": payload,
        }
        created = get_redis().set(JobService._key(job_id), json.dumps(data), ex=ttl_sec, nx=True)
        if not created:
            raise ValueError("Job ID already exists")

    @staticmethod
    def get(job_id: str) -> dict[str, Any] | None:
        data = get_redis().get(JobService._key(job_id))
        return json.loads(data) if isinstance(data, str) else None

    @staticmethod
    def update(job_id: str, **updates: Any) -> None:
        key = JobService._key(job_id)
        with get_redis().pipeline() as pipe:
            for _ in range(5):
                try:
                    pipe.watch(key)
                    current = pipe.get(key)
                    if not isinstance(current, str):
                        return
                    data = json.loads(current)
                    if data.get("status") in _TERMINAL_STATES:
                        return
                    data.update(updates)
                    data["updated_at"] = _now_iso()
                    pipe.multi()
                    pipe.set(key, json.dumps(data), xx=True, keepttl=True)
                    pipe.execute()
                    return
                except WatchError:
                    continue
        raise RuntimeError("Job changed concurrently. Retry the update.")

    @staticmethod
    def request_cancel(job_id: str) -> None:
        JobService.update(job_id, cancel_requested=True, stage="cancel_requested")

    @staticmethod
    def is_cancel_requested(job_id: str) -> bool:
        return bool((JobService.get(job_id) or {}).get("cancel_requested"))
