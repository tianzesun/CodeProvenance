"""Editing a course keeps its description unless the request sets one.

The Courses page only sends ``description`` once the user has touched that
field (it cannot know the stored text). The update handler assigned
``course_data.description`` regardless, so renaming a course erased its
description.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.backend.api.routes.academic import CourseCreate, update_course_by_id

ORG_ID = "11111111-1111-1111-1111-111111111111"
COURSE_ID = "22222222-2222-2222-2222-222222222222"


class _FakeQuery:
    """Query stand-in returning one preset course."""

    def __init__(self, row):
        self._row = row

    def filter(self, *args):
        return self

    def first(self):
        return self._row


class _FakeDb:
    """Session stand-in that hands back the preset course."""

    def __init__(self, row):
        self._row = row
        self.committed = False

    def query(self, _model):
        return _FakeQuery(self._row)

    def commit(self):
        self.committed = True

    def refresh(self, _row):
        return None


def _course() -> SimpleNamespace:
    return SimpleNamespace(
        id=COURSE_ID,
        organization_id=ORG_ID,
        name="Intro Programming",
        code="CS101",
        term=None,
        term_id=None,
        year=None,
        department="CS",
        description="Weekly labs in Python.",
    )


def _update(course: SimpleNamespace, body: dict) -> None:
    db = _FakeDb(course)
    asyncio.run(
        update_course_by_id(
            COURSE_ID,
            CourseCreate(**body),
            db=db,
            current_user={"id": "u1", "organization_id": ORG_ID, "role": "admin"},
        )
    )
    assert db.committed


def test_update_without_description_keeps_the_stored_one() -> None:
    course = _course()
    _update(course, {"name": "Intro to Programming", "code": "CS101"})
    assert course.name == "Intro to Programming"
    assert course.description == "Weekly labs in Python."


def test_update_with_description_changes_it() -> None:
    course = _course()
    _update(course, {"name": "Intro Programming", "description": "New text"})
    assert course.description == "New text"


def test_update_with_null_description_clears_it() -> None:
    course = _course()
    _update(course, {"name": "Intro Programming", "description": None})
    assert course.description is None
