"""Tests for the /health endpoint."""

from fastapi.testclient import TestClient

from beerpong_api.main import app
from beerpong_api.settings import get_settings

client = TestClient(app)


def test_health_returns_ok() -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_cors_response_exposes_the_date_header_for_the_cooldown_clock() -> None:
    # Arrange
    allowed = [o for o in get_settings().CORS_ORIGINS if o != "*"]
    origin = allowed[0] if allowed else "http://localhost:3000"

    # Act
    resp = client.get("/health", headers={"Origin": origin})

    # Assert
    exposed = resp.headers.get("access-control-expose-headers", "")
    assert "date" in [h.strip().lower() for h in exposed.split(",")]
