"""Student and enrolment text longer than its column is refused as invalid input.

``StudentCreate`` and ``EnrollmentCreate`` had no length limits, so an over-long
name, student number or enrolment role reached Postgres, which refused it, and
adding a student to the roster answered 500.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.backend.api.routes.academic import EnrollmentCreate, StudentCreate
from src.backend.models.database import Enrollment, Student


@pytest.mark.parametrize("field", ["full_name", "student_number"])
def test_student_text_longer_than_its_column_is_rejected(field: str) -> None:
    limit = Student.__table__.c[field].type.length
    body = {"email": "student@example.ca", "full_name": "Test Student"}
    body[field] = "x" * limit
    StudentCreate(**body)  # exactly the column size is fine

    body[field] = "x" * (limit + 1)
    with pytest.raises(ValidationError):
        StudentCreate(**body)


def test_enrollment_role_longer_than_its_column_is_rejected() -> None:
    limit = Enrollment.__table__.c["role"].type.length
    student_id = "00000000-0000-0000-0000-000000000001"
    EnrollmentCreate(student_id=student_id, role="x" * limit)

    with pytest.raises(ValidationError):
        EnrollmentCreate(student_id=student_id, role="x" * (limit + 1))
