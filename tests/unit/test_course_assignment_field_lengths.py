"""Course and assignment text longer than its column is refused as invalid input.

The request schemas had no length limits, so an over-long course code, term or
department (or assignment name, type or team mode) reached Postgres, which
refused it, and the API answered 500.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.backend.api.routes.academic import AssignmentCreate, CourseCreate
from src.backend.models.database import Assignment, Course


@pytest.mark.parametrize("field", ["name", "code", "term", "department"])
def test_course_text_longer_than_its_column_is_rejected(field: str) -> None:
    limit = Course.__table__.c[field].type.length
    body = {"name": "Intro"}
    body[field] = "x" * limit
    CourseCreate(**body)  # exactly the column size is fine

    body[field] = "x" * (limit + 1)
    with pytest.raises(ValidationError):
        CourseCreate(**body)


@pytest.mark.parametrize("field", ["name", "term", "assignment_type", "team_mode"])
def test_assignment_text_longer_than_its_column_is_rejected(field: str) -> None:
    limit = Assignment.__table__.c[field].type.length
    body = {"name": "A1"}
    body[field] = "x" * limit
    AssignmentCreate(**body)

    body[field] = "x" * (limit + 1)
    with pytest.raises(ValidationError):
        AssignmentCreate(**body)
