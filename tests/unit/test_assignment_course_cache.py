"""A database error while resolving an assignment's course must not be remembered.

``_assignment_course_id`` is cached for the life of the process. It returned None
on a database error, and that None was cached too, so one dropped connection made
every analysis of the assignment unreachable for the course's other instructors
and the people it was shared with until the server restarted.
"""

from __future__ import annotations

from sqlalchemy.exc import OperationalError

from src.backend.api import server


def test_a_failed_lookup_is_retried_not_cached(monkeypatch) -> None:
    server._lookup_assignment_course_id.cache_clear()
    calls = {"n": 0}

    def flaky(db, assignment_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("connection dropped"))
        return "course-1"

    monkeypatch.setattr(server.academic_access, "course_id_for_assignment", flaky)
    try:
        assert server._assignment_course_id("assignment-flaky") is None
        assert server._assignment_course_id("assignment-flaky") == "course-1"
        # A successful answer is still cached.
        assert server._assignment_course_id("assignment-flaky") == "course-1"
        assert calls["n"] == 2
    finally:
        server._lookup_assignment_course_id.cache_clear()
