"""A malformed or non-object JSON body is the caller's error (400), never a 500."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt as jose_jwt

from src.backend.api import server
from src.backend.config.settings import settings as app_settings

ADMIN = {"id": str(uuid.uuid4()), "role": "admin", "tenant_id": None}


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(ADMIN))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": ADMIN["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    client = TestClient(server.app, raise_server_exceptions=False)
    client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return client


@pytest.fixture
def job_id(monkeypatch, tmp_path) -> str:
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server, "_jobs", {})
    new_id = str(uuid.uuid4())
    server._jobs[new_id] = {
        "id": new_id,
        "status": "completed",
        "threshold": 0.5,
        "owner_user_id": ADMIN["id"],
        "results": [{"file_a": "a.py", "file_b": "b.py", "score": 0.9}],
    }
    return new_id


_ENDPOINTS = [
    ("PATCH", "/api/job/{job_id}/review"),
    ("POST", "/api/assignment-modes/suggest"),
    ("POST", "/api/analyze/evidence-summary"),
    ("POST", "/api/admin/course-instructors"),
    ("DELETE", "/api/admin/course-instructors"),
    ("POST", "/api/admin/users/import"),
    ("POST", "/api/settings/ai-provider/test"),
    ("POST", "/api/settings/email/test"),
    ("POST", "/api/settings/weight-governance-evidence"),
]


@pytest.mark.parametrize(("method", "path"), _ENDPOINTS)
@pytest.mark.parametrize("body", ["{not json", "[1, 2]"])
def test_bad_json_body_is_a_400(monkeypatch, job_id, method, path, body) -> None:
    client = _client(monkeypatch)
    response = client.request(
        method,
        path.format(job_id=job_id),
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400, (path, body, response.status_code, response.text)
