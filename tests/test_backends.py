from concurrent.futures import ThreadPoolExecutor
from os import environ
from uuid import uuid4

import pytest
from redis import Redis

from app.services import job_service, usage_service
from app.services.job_service import JobService
from app.services.usage_service import UsageService


@pytest.fixture
def redis_instance(monkeypatch):
    url = environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("set TEST_REDIS_URL to use a disposable local Redis instance")
    client = Redis.from_url(url, decode_responses=True)
    monkeypatch.setattr(job_service, "get_redis", lambda: client)
    monkeypatch.setattr(usage_service, "get_redis", lambda: client)
    yield client
    client.close()


@pytest.mark.integration
def test_parallel_reservations_do_not_exceed_quota(redis_instance, monkeypatch):
    user = uuid4().hex
    monkeypatch.setattr(usage_service.settings, "free_pdf_pages_per_day", 5)

    def reserve(_):
        return UsageService.add_and_check(user, "free", "pdf_pages", 2)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(reserve, range(12)))

    assert sum(allowed for allowed, _, _ in results) == 2
    assert max(used for _, used, _ in results) == 4
    assert UsageService.get_used(user, "pdf_pages") == 4
    assert all(limit == 5 for _, _, limit in results)


@pytest.mark.integration
def test_cancellation_and_expiration_survive_a_status_update(redis_instance):
    job_id = uuid4().hex
    JobService.create(job_id, {"type": "pdf_ingest"}, ttl_sec=30)
    JobService.request_cancel(job_id)
    JobService.update(job_id, status="running", progress=1)
    data = JobService.get(job_id)
    assert data is not None and data["cancel_requested"] is True
    assert redis_instance.ttl(f"job:{job_id}") in range(1, 31)

    JobService.update(job_id, status="cancelled")
    JobService.update(job_id, status="done")
    assert (JobService.get(job_id) or {})["status"] == "cancelled"
    redis_instance.delete(f"job:{job_id}")
    JobService.update(job_id, status="running")
    assert JobService.get(job_id) is None
