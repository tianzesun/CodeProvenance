"""A malformed course, assignment or other academic id in a URL is "not found", not a 500."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt as jose_jwt

from src.backend.api import server
from src.backend.config.settings import settings as app_settings

_ADMIN = {
    "id": str(uuid.uuid4()),
    "role": "admin",
    "organization_id": str(uuid.uuid4()),
    "tenant_id": str(uuid.uuid4()),
    "email": "admin@example.test",
}


def _client(monkeypatch, user: dict) -> TestClient:
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(user))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": user["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    client = TestClient(server.app, raise_server_exceptions=False)
    client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return client


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/courses/abc"),
        ("GET", "/api/courses/abc/sharing"),
        ("PUT", "/api/courses/abc/sharing"),
        ("DELETE", "/api/courses/abc"),
        ("GET", "/api/courses/abc/assignments"),
        ("GET", "/api/courses/abc/enrollments"),
        ("DELETE", "/api/courses/abc/enrollments/abc"),
        ("GET", "/api/assignments/abc"),
        ("GET", "/api/assignments/abc/versions"),
        ("DELETE", "/api/terms/abc"),
        ("GET", "/api/organizations/abc/courses"),
    ],
)
def test_academic_endpoints_answer_404_for_a_malformed_id(monkeypatch, method, path) -> None:
    """A mistyped or truncated link reached a UUID column and was a 500."""
    response = _client(monkeypatch, _ADMIN).request(
        method, path, json={"workspace": False, "user_ids": []}
    )
    assert response.status_code == 404, response.text
