from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.core.redis import get_redis

_RESERVE = """
local used = tonumber(redis.call('GET', KEYS[1]) or '0')
local units = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if used + units > limit then
    return {0, used}
end
used = used + units
redis.call('SET', KEYS[1], used, 'EX', ARGV[3])
return {1, used}
"""


class UsageService:
    @staticmethod
    def _key(user_id: str, kind: str, now: datetime) -> str:
        return f"usage:{now.date().isoformat()}:{user_id}:{kind}"

    @staticmethod
    def get_used(user_id: str, kind: str) -> int:
        value = get_redis().get(UsageService._key(user_id, kind, datetime.now(UTC)))
        return int(value) if isinstance(value, str) else 0

    @staticmethod
    def limits_for_plan(plan: str) -> dict[str, int]:
        if (plan or "free").lower() == "pro":
            return {
                "chat": settings.pro_chat_per_day,
                "pdf_pages": settings.pro_pdf_pages_per_day,
                "image": settings.pro_image_per_day,
            }
        return {
            "chat": settings.free_chat_per_day,
            "pdf_pages": settings.free_pdf_pages_per_day,
            "image": settings.free_image_per_day,
        }

    @staticmethod
    def add_and_check(user_id: str, plan: str, kind: str, units: int) -> tuple[bool, int, int]:
        """Reserve permitted units atomically and return (allowed, used, limit)."""
        limits = UsageService.limits_for_plan(plan)
        if kind not in limits or units < 1:
            return False, 0, limits.get(kind, 0)

        now = datetime.now(UTC)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        seconds_until_reset = max(1, int((midnight - now).total_seconds()) + 1)
        key = UsageService._key(user_id, kind, now)
        limit = limits[kind]
        result = get_redis().eval(
            _RESERVE, 1, key, str(units), str(limit), str(seconds_until_reset)
        )
        if not isinstance(result, list) or len(result) != 2:
            raise RuntimeError("Usage reservation returned an invalid result")
        allowed, used = result
        return bool(allowed), int(used), limit
