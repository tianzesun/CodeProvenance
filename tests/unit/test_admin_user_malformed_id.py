"""A malformed user id on the admin users page is "not found", not a 500."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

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


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(_ADMIN))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": _ADMIN["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    client = TestClient(server.app, raise_server_exceptions=False)
    client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return client


def test_updating_a_user_with_a_malformed_id_answers_404(monkeypatch) -> None:
    """The raw path segment reached the UUID column and Postgres raised a 500."""
    response = _client(monkeypatch).patch(
        "/api/admin/users/not-a-uuid", json={"suspended": False}
    )
    assert response.status_code == 404, response.text


def test_updating_an_unknown_well_formed_user_id_still_answers_404(monkeypatch) -> None:
    """The existing not-found answer for a well-formed id is unchanged."""
    response = _client(monkeypatch).patch(
        f"/api/admin/users/{uuid.uuid4()}", json={"suspended": False}
    )
    assert response.status_code == 404, response.text
