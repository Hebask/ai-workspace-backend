from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core import rate_limit
from app.core.rate_limit import RequestRateLimit


def test_expensive_routes_are_rate_limited_until_window_resets(monkeypatch):
    now = 100.0
    monkeypatch.setattr(rate_limit, "monotonic", lambda: now)
    app = FastAPI()

    @app.post("/ask")
    def ask():
        return {"status": "ok"}

    @app.get("/health")
    def health():
        return {"status": "ok"}

    app.add_middleware(RequestRateLimit, paths={"/ask"}, requests_per_window=2, window_seconds=10)
    client = TestClient(app)

    assert client.post("/ask").status_code == 200
    assert client.post("/ask").status_code == 200
    response = client.post("/ask")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "10"
    assert client.get("/health").status_code == 200

    now = 111.0
    assert client.post("/ask").status_code == 200
