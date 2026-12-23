"""A database failure listing courses or assignments is an error, not an empty list."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from src.backend.api import server


@pytest.fixture
def client(monkeypatch):
    from tests.unit.test_ai_detector_async_job import TestAssignmentResolution

    user = {"id": "u-courses", "role": "professor", "tenant_id": None}
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: user)
    monkeypatch.setattr(server, "_require_current_user", lambda *a, **k: user)

    def database_down(*args, **kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(server.academic_access, "visible_course_id_query", database_down)
    cookies = TestAssignmentResolution()._cookie_jar("u-courses")
    return TestClient(server.app, cookies=cookies)


@pytest.mark.parametrize("path", ["/api/courses", "/api/assignments"])
def test_a_failed_lookup_is_a_500_with_a_reference(client, path) -> None:
    """It returned 200 with no rows, which the pages showed as "No courses yet"."""
    resp = client.get(path)
    assert resp.status_code == 500, resp.text
    error = resp.json()["error"]
    assert "Reference:" in error
    assert "connection reset" not in error
