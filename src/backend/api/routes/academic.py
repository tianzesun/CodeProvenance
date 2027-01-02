"""
API routes for managing Organizations, Courses, Assignments, Students, and Enrollments.
"""

import logging
import uuid
from datetime import date, datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.backend.api.middleware.auth import (
    dashboard_user,
    get_current_tenant,
    require_admin,
    require_user_permission,
)
from src.backend.application.services import academic_access
from src.backend.application.services.student_service import (
    AssignmentVersionService,
    StudentService,
)
from src.backend.config.database import get_db
from src.backend.models.database import (
    Assignment,
    AssignmentVersion,
    Case,
    Course,
    Enrollment,
    Job,
    Organization,
    Student,
    Term,
)

router = APIRouter(prefix="/api", tags=["academic"])
logger = logging.getLogger(__name__)


# ==================== Role dependencies ====================
#
# Guards are derived from the RBAC matrix in
# ``src.backend.api.middleware.auth`` rather than from role names inline, so a
# single matrix edit moves every route at once:
#
#   * term / course / roster writes are admin registry work;
#   * assignment writes belong to the professor teaching the course, resolved
#     against ``course_instructors`` here because the path only carries ids.

#: Registry writes: create/rename/delete terms.
require_term_write = require_user_permission("term:manage")

#: Registry writes: create/update/delete courses and bind a course to a term.
require_course_write = require_user_permission("course:manage")

#: Roster writes: enroll or remove a student in a course.
require_roster_write = require_user_permission("roster:manage")


def _require_uuid(value: str, label: str) -> None:
    """404 for a path id that is not a UUID.

    Every academic table keys on UUIDs. Anything else reached a UUID column and
    Postgres refused it, so a mistyped or truncated link answered 500.
    """
    try:
        uuid.UUID(str(value))
    except ValueError:
        raise HTTPException(status_code=404, detail=f"{label} not found") from None


def require_course_read_access(
    course_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Dependency: the caller must be allowed to read ``course_id``.

    Admins may read any course in their organization; professors only the
    courses they are assigned to.
    """
    _require_uuid(course_id, "Course")
    user = dashboard_user(request)
    if not academic_access.can_read_course(db, user, course_id):
        raise HTTPException(status_code=403, detail="Not authorized for this course")
    return user


def require_assignment_write_access(
    course_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Dependency: only the professor teaching ``course_id`` may write its assignments."""
    _require_uuid(course_id, "Course")
    user = dashboard_user(request)
    if not academic_access.can_manage_course_assignments(db, user, course_id):
        raise HTTPException(
            status_code=403, detail=academic_access.ASSIGNMENT_MANAGER_REQUIRED
        )
    return user


def require_assignment_read_access(
    assignment_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Dependency: the caller must be allowed to read the assignment's course."""
    _require_uuid(assignment_id, "Assignment")
    user = dashboard_user(request)
    course_id = academic_access.course_id_for_assignment(db, assignment_id)
    if course_id is None:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not academic_access.can_read_course(db, user, course_id):
        raise HTTPException(
            status_code=403, detail="Not authorized for this assignment"
        )
    return user


def require_assignment_write_access_by_id(
    assignment_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Dependency for ``/assignments/{id}``: resolve its course, then check rights."""
    _require_uuid(assignment_id, "Assignment")
    user = dashboard_user(request)
    course_id = academic_access.course_id_for_assignment(db, assignment_id)
    if course_id is None:
        raise HTTPException(status_code=404, detail="Assignment not found")
    if not academic_access.can_manage_course_assignments(db, user, course_id):
        raise HTTPException(
            status_code=403, detail=academic_access.ASSIGNMENT_MANAGER_REQUIRED
        )
    return user


# ==================== Request/Response Models ====================


class OrganizationCreate(BaseModel):
    name: str


class OrganizationResponse(BaseModel):
    id: str
    name: str
    created_at: str

    model_config = ConfigDict(from_attributes=True)


class TermCreate(BaseModel):
    name: str
    year: int
    description: str | None = None
    # Optional planning window. Either end may be omitted.
    start_date: date | None = None
    end_date: date | None = None


class TermUpdate(BaseModel):
    """Full replacement of the fields the admin term form edits.

    ``name`` and ``year`` are always applied. ``start_date`` / ``end_date`` are
    applied as given, so omitting or sending ``null`` clears that end of the
    window. ``description`` is only touched when the body includes it, which
    keeps a registry note intact when a client edits just the name or dates.
    """

    name: str
    year: int
    start_date: date | None = None
    end_date: date | None = None
    description: str | None = None


class TermResponse(BaseModel):
    id: str
    organization_id: str
    name: str
    year: int
    label: str
    description: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    course_count: int = 0
    created_at: str

    model_config = ConfigDict(from_attributes=True)


class CourseCreate(BaseModel):
    # Limits match the ``courses`` columns: longer text reached Postgres and
    # answered 500 instead of naming the field.
    name: str = Field(max_length=255)
    code: str | None = Field(default=None, max_length=50)
    term: str | None = Field(default=None, max_length=50)
    year: int | None = None
    department: str | None = Field(default=None, max_length=100)
    description: str | None = None
    # Registry term to attach. When set, ``term``/``year`` are mirrored from it.
    term_id: str | None = None


class CourseResponse(BaseModel):
    id: str
    organization_id: str
    name: str
    code: str | None
    term: str | None
    year: int | None
    term_id: str | None = None
    created_at: str

    model_config = ConfigDict(from_attributes=True)


class AssignmentCreate(BaseModel):
    # Limits match the ``assignments`` columns (see ``CourseCreate``).
    name: str = Field(max_length=255)
    term: str | None = Field(default=None, max_length=50)
    version: int = 1
    due_at: str | None = None
    settings: dict | None = None
    # Analytics metadata. ``assignment_type`` drives which detection mode and
    # engine weights are recommended for the assignment (see assignment_modes).
    assignment_type: str | None = Field(default=None, max_length=40)
    description: str | None = None
    max_score: float | None = None
    team_mode: str | None = Field(default=None, max_length=20)
    open_book: bool | None = None
    time_limited: bool | None = None


class AssignmentResponse(BaseModel):
    id: str
    course_id: str
    name: str
    term: str | None
    version: int
    due_at: str | None
    settings: dict | None
    assignment_type: str | None
    description: str | None
    created_at: str

    model_config = ConfigDict(from_attributes=True)


class StudentCreate(BaseModel):
    # Limits match the ``students`` columns (see ``CourseCreate``).
    email: EmailStr
    full_name: str = Field(max_length=255)
    student_number: str | None = Field(default=None, max_length=50)


class StudentResponse(BaseModel):
    id: str
    organization_id: str
    email: str
    full_name: str
    student_number: str | None
    created_at: str

    model_config = ConfigDict(from_attributes=True)


class EnrollmentCreate(BaseModel):
    student_id: str
    # The ``enrollments.role`` column is 20 characters (see ``CourseCreate``).
    role: str = Field(default="student", max_length=20)


class EnrollmentResponse(BaseModel):
    id: str
    course_id: str
    student_id: str
    role: str
    enrolled_at: str
    student: StudentResponse | None = None

    model_config = ConfigDict(from_attributes=True)


class AssignmentVersionCreate(BaseModel):
    version: int
    name: str
    description: str | None = None
    starter_files: dict | None = None
    settings: dict | None = None


class AssignmentVersionResponse(BaseModel):
    id: str
    assignment_id: str
    course_id: str
    version: int
    name: str
    description: str | None
    starter_files: dict | None
    settings: dict | None
    is_active: bool
    created_at: str

    model_config = ConfigDict(from_attributes=True)


# ==================== Shared Academic Helpers ====================

# Season display order within a year, used to sort the term registry.
TERM_SEASON_RANK: dict[str, int] = {
    "winter": 1,
    "spring": 2,
    "summer": 3,
    "fall": 4,
    "autumn": 4,
}


def term_label(name: str, year: int) -> str:
    """Render a term as its display label, e.g. ``("Fall", 2026) -> "Fall 2026"``."""
    return f"{name.strip().title()} {year}"


def _term_sort_key(term: Term) -> tuple[int, int, str]:
    """Order terms newest-first, then by season within the year.

    Mirrors the frontend ordering in ``src/frontend/lib/terms.ts`` so the API
    and UI present the same sequence. Unknown season names sort last.
    """
    rank = TERM_SEASON_RANK.get((term.name or "").strip().lower(), 99)
    return (-term.year, rank, term.name or "")


def _request_org_id(request: Request) -> str | None:
    """Resolve the caller's organization id from the authenticated request.

    ``get_current_tenant`` deliberately returns the *tenant id*, and this
    deployment keeps tenants and organizations as separate tables, so academic
    routes that scope by organization must read the session user instead (the
    same source ``list_my_courses`` uses). Kept as a helper so every term route
    scopes identically.
    """
    user = getattr(request.state, "user", None) or {}
    org_id = user.get("organization_id")
    return str(org_id) if org_id else None


def _term_date_to_response(value: date | None) -> str | None:
    """Serialize an optional term date as ``YYYY-MM-DD``, or ``None``."""
    return value.isoformat() if value else None


def _validate_term_window(start_date: date | None, end_date: date | None) -> None:
    """Reject an inverted planning window.

    Raises:
        HTTPException: 400 when both ends are set and start is after end.
    """
    if start_date and end_date and start_date > end_date:
        raise HTTPException(
            status_code=400, detail="Term start date must be on or before the end date"
        )


def _validate_term_name_and_year(raw_name: str, year: int) -> str:
    """Return the stripped term name, rejecting values the columns cannot hold.

    ``terms.name`` is ``VARCHAR(50)`` and ``terms.year`` an ``INTEGER``, so an
    over-long name or out-of-range year would otherwise fail at the database as
    an opaque 500.

    Raises:
        HTTPException: 400 for a blank or over-long name, or an implausible year.
    """
    name = raw_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Term name is required")
    if len(name) > 50:
        raise HTTPException(
            status_code=400, detail="Term name must be 50 characters or fewer"
        )
    if not 1900 <= year <= 2200:
        raise HTTPException(
            status_code=400, detail="Year must be between 1900 and 2200"
        )
    return name


def find_term_conflict(
    db: Session,
    organization_id: str,
    year: int,
    name: str,
    exclude_id: str | None = None,
) -> Term | None:
    """Find an existing term with the same ``(name, year)`` for the org.

    Matching is case-insensitive to mirror the registry's uniqueness rule. When
    ``exclude_id`` is given that row is ignored, so a term can be saved without
    colliding with itself.
    """
    query = db.query(Term).filter(
        Term.organization_id == organization_id,
        Term.year == year,
        func.lower(Term.name) == name.strip().lower(),
    )
    if exclude_id:
        query = query.filter(Term.id != exclude_id)
    return query.first()


def sync_term_on_courses(db: Session, term: Term) -> int:
    """Mirror a term's name/year onto every course linked to it.

    ``courses.term`` / ``courses.year`` are denormalized copies kept in sync
    with the registry (see :func:`resolve_course_term`), so renaming a term has
    to rewrite them or listings and reporting that read the text go stale. Only
    courses whose ``term_id`` points at this term are touched, which keeps other
    organizations' rows untouched.

    Returns:
        The number of course rows updated.
    """
    return (
        db.query(Course)
        .filter(Course.term_id == term.id)
        .update(
            {Course.term: term.name, Course.year: term.year},
            synchronize_session=False,
        )
    )


def sync_term_on_assignments(
    db: Session, term: Term, old_name: str, old_year: int
) -> int:
    """Carry a term rename onto the assignments of the courses linked to it.

    ``assignments.term`` is free text that defaults to the course's bare term
    name but may also hold the full ``"Fall 2026"`` label, so both forms are
    rewritten. Like :func:`sync_term_on_courses`, only rows under courses whose
    ``term_id`` points at this term are touched.

    Returns:
        The number of assignment rows updated.
    """
    linked_course_ids = select(Course.id).where(Course.term_id == term.id)
    renames = (
        (old_name, term.name),
        (term_label(old_name, old_year), term_label(term.name, term.year)),
    )
    updated = 0
    for old, new in renames:
        if old == new:
            continue
        updated += (
            db.query(Assignment)
            .filter(
                Assignment.course_id.in_(linked_course_ids),
                Assignment.term == old,
            )
            .update({Assignment.term: new}, synchronize_session=False)
        )
    return updated


def _term_to_response(term: Term, course_count: int) -> TermResponse:
    """Serialize a term registry row for the API."""
    return TermResponse(
        id=str(term.id),
        organization_id=str(term.organization_id),
        name=term.name,
        year=term.year,
        label=term_label(term.name, term.year),
        description=term.description,
        start_date=_term_date_to_response(term.start_date),
        end_date=_term_date_to_response(term.end_date),
        course_count=course_count,
        created_at=term.created_at.isoformat() if term.created_at else "",
    )


def resolve_course_term(
    db: Session,
    organization_id: str,
    term_id: str | None,
    term_name: str | None,
    year: int | None,
) -> tuple[str | None, str | None, int | None]:
    """Resolve a course's term to a ``(term_id, term_name, year)`` triple.

    A ``term_id`` from the org's registry wins, and its name/year are mirrored
    onto the course. Without one, a ``(term, year)`` pair matching an existing
    registry entry is linked to it so historical terms stay reusable; an unknown
    pair is stored as free text with no registry link.

    Raises:
        HTTPException: 404 when ``term_id`` does not exist, 403 when it belongs
            to another organization.
    """
    if term_id:
        _require_uuid(term_id, "Term")
        term = db.query(Term).filter(Term.id == term_id).first()
        if not term:
            raise HTTPException(status_code=404, detail="Term not found")
        if str(term.organization_id) != str(organization_id):
            raise HTTPException(
                status_code=403, detail="Term belongs to another organization"
            )
        return str(term.id), term.name, term.year

    name = (term_name or "").strip()
    if not name or year is None:
        return None, (name or None), year

    match = (
        db.query(Term)
        .filter(
            Term.organization_id == organization_id,
            Term.year == year,
            func.lower(Term.name) == name.lower(),
        )
        .first()
    )
    if match:
        return str(match.id), match.name, match.year
    return None, name, year


def _course_to_response(course: Course) -> CourseResponse:
    """Serialize a course row, including its registry ``term_id``."""
    return CourseResponse(
        id=str(course.id),
        organization_id=str(course.organization_id),
        name=course.name,
        code=course.code,
        term=course.term,
        year=course.year,
        term_id=str(course.term_id) if course.term_id else None,
        created_at=course.created_at.isoformat() if course.created_at else "",
    )


def _get_org_term_or_error(db: Session, request: Request, term_id: str) -> Term:
    """Load a term and require it to belong to the caller's organization.

    A caller with no organization is rejected rather than waved through, so a
    missing ``organization_id`` can never turn into cross-organization writes.
    """
    org_id = _request_org_id(request)
    term = db.query(Term).filter(Term.id == term_id).first()
    if not term:
        raise HTTPException(status_code=404, detail="Term not found")
    if not org_id or str(term.organization_id) != str(org_id):
        raise HTTPException(
            status_code=403, detail="Term belongs to another organization"
        )
    return term


def _require_org_access(org_id: str, user: dict) -> None:
    """404 unless ``org_id`` is the caller's own organization.

    Routes that take an organization id from the URL must compare it against the
    session before touching the row. ``require_admin`` only proves the caller
    holds the registry *role*; it says nothing about which organization they
    administer, so without this check any admin could read or write another
    organization's registry by editing the path.

    Mirrors :func:`_require_course_in_caller_org`, and fails closed when the
    caller carries no organization.
    """
    caller_org = (user or {}).get("organization_id")
    if not caller_org or not org_id or str(caller_org) != str(org_id):
        raise HTTPException(status_code=404, detail="Not found")


def _require_row_in_caller_org(row: Any, user: dict, label: str) -> None:
    """404 unless ``row`` belongs to the caller's organization.

    Used where the organization is not in the path and must be resolved from the
    row itself (e.g. a student fetched by id).
    """
    org_id = (user or {}).get("organization_id")
    if not org_id or str(getattr(row, "organization_id", "")) != str(org_id):
        raise HTTPException(status_code=404, detail=f"{label} not found")


def _require_course_in_caller_org(course: Course, user: dict) -> None:
    """404 unless ``course`` belongs to the caller's organization."""
    _require_row_in_caller_org(course, user, "Course")


# ==================== Term Routes ====================


@router.get("/terms", response_model=list[TermResponse])
async def list_terms(
    request: Request,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_tenant),
):
    """List the terms registered for the current user's organization."""
    org_id = _request_org_id(request)
    if not org_id:
        return []

    terms = (
        db.query(Term)
        .filter(Term.organization_id == org_id)
        .order_by(Term.year.desc(), Term.name)
        .all()
    )
    if not terms:
        return []

    counts = dict(
        db.query(Course.term_id, func.count(Course.id))
        .filter(Course.term_id.in_([t.id for t in terms]))
        .group_by(Course.term_id)
        .all()
    )
    return [
        _term_to_response(t, int(counts.get(t.id, 0)))
        for t in sorted(terms, key=_term_sort_key)
    ]


@router.post("/terms", response_model=TermResponse, status_code=status.HTTP_201_CREATED)
async def create_term(
    request: Request,
    term_data: TermCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_term_write),
):
    """Register a new academic term for the current user's organization.

    Admin-only: the term registry is part of the academic structure an
    administrator owns. Professors only ever read the terms their courses are
    already filed under (``GET /api/terms``).
    """
    org_id = _request_org_id(request)
    if not org_id:
        raise HTTPException(
            status_code=400, detail="No organization associated with user"
        )

    name = _validate_term_name_and_year(term_data.name, term_data.year)
    _validate_term_window(term_data.start_date, term_data.end_date)

    existing = find_term_conflict(db, org_id, term_data.year, name)
    if existing:
        # Idempotent: returning the existing term (rather than a 409) lets the
        # UI create-then-assign without a separate pre-check for conflicts.
        existing_count = (
            db.query(Course).filter(Course.term_id == existing.id).count()
        )
        return _term_to_response(existing, existing_count)

    term = Term(
        organization_id=org_id,
        name=name.title(),
        year=term_data.year,
        description=term_data.description,
        start_date=term_data.start_date,
        end_date=term_data.end_date,
    )
    db.add(term)
    try:
        db.commit()
    except IntegrityError:
        # The pre-check above is advisory: two concurrent requests can both pass
        # it and then collide on uq_terms_org_name_year. Without this the driver
        # surfaces the unique violation as an opaque 500.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Term '{name.title()} {term_data.year}' already exists",
        )
    db.refresh(term)
    return _term_to_response(term, 0)


@router.put("/terms/{term_id}", response_model=TermResponse)
async def update_term(
    request: Request,
    term_id: str,
    term_data: TermUpdate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_term_write),
):
    """Rename a term or adjust its planning window, mirroring the change on courses.

    Admin-only: reorganising the term registry is registry work, not teaching.

    Courses linked to the term keep ``term``/``year`` text copies that listings
    and reporting read, so the new name/year are written onto them in the same
    transaction. Only rows whose ``term_id`` points at this term change, which
    leaves other organizations (and unlinked free-text terms) untouched.

    Raises:
        HTTPException: 404 unknown term, 403 term from another organization,
            400 blank name or inverted date window, 409 when the new
            ``(name, year)`` is already registered for the organization.
    """
    _require_uuid(term_id, "Term")
    term = _get_org_term_or_error(db, request, term_id)

    name = _validate_term_name_and_year(term_data.name, term_data.year)
    _validate_term_window(term_data.start_date, term_data.end_date)

    conflict = find_term_conflict(
        db, term.organization_id, term_data.year, name, exclude_id=str(term.id)
    )
    if conflict:
        raise HTTPException(
            status_code=409,
            detail=f"{term_label(name, term_data.year)} is already registered",
        )

    old_name, old_year = term.name, term.year
    term.name = name.title()
    term.year = term_data.year
    term.start_date = term_data.start_date
    term.end_date = term_data.end_date
    if "description" in term_data.model_fields_set:
        term.description = term_data.description

    # Flush first so the mirrored course text carries the new name/year.
    try:
        db.flush()
    except IntegrityError:
        # The advisory pre-check above cannot close the race: a concurrent writer
        # can insert the same (name, year) first, and the unique constraint then
        # surfaces as an opaque 500.
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"{term_label(name, term_data.year)} is already registered",
        )
    sync_term_on_courses(db, term)
    sync_term_on_assignments(db, term, old_name, old_year)
    db.commit()
    db.refresh(term)

    course_count = db.query(Course).filter(Course.term_id == term.id).count()
    return _term_to_response(term, course_count)


@router.delete("/terms/{term_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_term(
    request: Request,
    term_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_term_write),
):
    """Unregister a term.

    Admin-only: deleting registry entries is administrative.

    Courses keep their mirrored ``term``/``year`` text, so removing a term from
    the registry never strips a course of its term label.
    """
    _require_uuid(term_id, "Term")
    term = _get_org_term_or_error(db, request, term_id)

    db.query(Course).filter(Course.term_id == term_id).update(
        {Course.term_id: None}, synchronize_session=False
    )
    db.delete(term)
    db.commit()


# ==================== Organization Routes ====================


@router.post(
    "/organizations",
    response_model=OrganizationResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_organization(
    org_data: OrganizationCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """Create a new organization."""
    org = Organization(name=org_data.name)
    db.add(org)
    db.commit()
    db.refresh(org)
    return OrganizationResponse(
        id=str(org.id),
        name=org.name,
        created_at=org.created_at.isoformat() if org.created_at else "",
    )


@router.get("/organizations", response_model=list[OrganizationResponse])
async def list_organizations(
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """List all organizations."""
    orgs = db.query(Organization).all()
    return [
        OrganizationResponse(
            id=str(o.id),
            name=o.name,
            created_at=o.created_at.isoformat() if o.created_at else "",
        )
        for o in orgs
    ]


@router.get("/organizations/{org_id}", response_model=OrganizationResponse)
async def get_organization(
    org_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """Get organization by ID (scoped to the caller's own organization)."""
    _require_org_access(org_id, current_user)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return OrganizationResponse(
        id=str(org.id),
        name=org.name,
        created_at=org.created_at.isoformat() if org.created_at else "",
    )


# ==================== Course Routes ====================


@router.post(
    "/organizations/{org_id}/courses",
    response_model=CourseResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_course(
    org_id: str,
    course_data: CourseCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_admin),
):
    """Create a new course within an organization (own organization only)."""
    _require_org_access(org_id, current_user)
    # Verify organization exists
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    term_id, term_name, year = resolve_course_term(
        db, org_id, course_data.term_id, course_data.term, course_data.year
    )
    course = Course(
        organization_id=org_id,
        name=course_data.name,
        code=course_data.code,
        term_id=term_id,
        term=term_name,
        year=year,
        department=course_data.department,
        description=course_data.description,
    )
    db.add(course)
    db.commit()
    db.refresh(course)
    return _course_to_response(course)


@router.get("/organizations/{org_id}/courses", response_model=list[CourseResponse])
async def list_courses(
    org_id: str,
    request: Request,
    term: str | None = Query(None, description="Filter by term"),
    db: Session = Depends(get_db),
    _tenant: str = Depends(get_current_tenant),
):
    """List courses for an organization, optionally filtered by term.

    A professor's listing is narrowed to the courses they are assigned to, so
    the org filter can never widen "my courses" into the whole catalog.
    """
    user = dashboard_user(request)
    _require_uuid(org_id, "Organization")
    query = db.query(Course).filter(Course.organization_id == org_id)
    query = query.filter(
        Course.id.in_(academic_access.visible_course_id_query(db, user))
    )
    if term:
        query = query.filter(Course.term == term)
    courses = query.order_by(Course.created_at.desc()).all()
    return [_course_to_response(c) for c in courses]


@router.get("/courses")
async def list_my_courses(
    request: Request,
    db: Session = Depends(get_db),
):
    """List the courses the caller may work on, with assignment counts.

    Admins see the whole organization's catalog (they own it); professors see
    only the courses they are assigned to, across every term and year, so past
    offerings and their assignments stay reachable.
    """
    user = getattr(request.state, "user", {}) or {}
    visible_ids = academic_access.visible_course_id_query(db, user)

    courses = (
        db.query(Course)
        .filter(Course.id.in_(visible_ids))
        .order_by(Course.created_at.desc())
        .all()
    )

    course_ids = [c.id for c in courses]
    counts = (
        dict(
            db.query(Assignment.course_id, func.count(Assignment.id))
            .filter(Assignment.course_id.in_(course_ids))
            .group_by(Assignment.course_id)
            .all()
        )
        if course_ids
        else {}
    )

    result = []
    for c in courses:
        count = int(counts.get(c.id, 0))
        result.append(
            {
                "id": str(c.id),
                "name": c.name,
                "code": c.code,
                "term": c.term,
                "year": c.year,
                "department": c.department,
                "assignmentCount": count,
            }
        )
    return result


@router.get("/courses/{course_id}", response_model=CourseResponse)
async def get_course(
    course_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_read_access),
):
    """Get course by ID.

    Read access is row-scoped: an admin reaches any course in their
    organization, a professor only a course they teach.
    """
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    return _course_to_response(course)


@router.post("/courses", status_code=status.HTTP_201_CREATED)
async def create_course_for_org(
    request: Request,
    course_data: CourseCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_write),
):
    """Create a new course in the current user's organization.

    Course maintenance (create/update/delete) is admin-only; professors
    keep the read endpoints and the assignment routes they maintain.
    """
    user = getattr(request.state, "user", {}) or {}
    org_id = user.get("organization_id")
    if not org_id:
        raise HTTPException(
            status_code=400, detail="No organization associated with user"
        )

    term_id, term_name, year = resolve_course_term(
        db, org_id, course_data.term_id, course_data.term, course_data.year
    )

    course = Course(
        organization_id=org_id,
        name=course_data.name,
        code=course_data.code,
        term_id=term_id,
        term=term_name,
        year=year,
        department=course_data.department,
        description=course_data.description,
    )
    db.add(course)
    db.commit()
    db.refresh(course)
    return {
        "id": str(course.id),
        "name": course.name,
        "code": course.code,
        "term": course.term,
        "year": course.year,
        "term_id": str(course.term_id) if course.term_id else None,
        "department": course.department,
        "assignmentCount": 0,
    }


@router.put("/courses/{course_id}")
async def update_course_by_id(
    course_id: str,
    course_data: CourseCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_write),
):
    """Update a course by ID (admin-only, scoped to the caller's org)."""
    _require_uuid(course_id, "Course")
    org_id = current_user.get("organization_id")
    if not org_id:
        raise HTTPException(
            status_code=400, detail="No organization associated with user"
        )
    course = (
        db.query(Course)
        .filter(Course.id == course_id, Course.organization_id == org_id)
        .first()
    )
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    term_id, term_name, year = resolve_course_term(
        db,
        str(course.organization_id),
        course_data.term_id,
        course_data.term,
        course_data.year,
    )
    course.name = course_data.name
    course.code = course_data.code
    course.term_id = term_id
    course.term = term_name
    course.year = year
    course.department = course_data.department
    # The Courses page leaves ``description`` out unless the user edited it, so a
    # missing field keeps the stored text (assigning it wiped it on every rename).
    if "description" in course_data.model_fields_set:
        course.description = course_data.description
    db.commit()
    db.refresh(course)
    return {
        "id": str(course.id),
        "name": course.name,
        "code": course.code,
        "term": course.term,
        "year": course.year,
        "term_id": str(course.term_id) if course.term_id else None,
        "department": course.department,
    }


def _history_attachments(db: Session, assignment_ids: list[str]) -> tuple[int, int]:
    """Count check-history rows and cases still pointing at ``assignment_ids``.

    ``jobs.assignment_id`` and ``cases.assignment_id`` are nullable foreign
    keys with no ON DELETE rule, so deleting an assignment (or a course that
    owns one) while they point at it surfaces as an opaque 500 from the driver.
    Evidence wins over structure: callers get the counts back and decide the
    message instead of orphaning history silently.
    """
    if not assignment_ids:
        return 0, 0
    jobs = db.query(func.count(Job.id)).filter(Job.assignment_id.in_(assignment_ids)).scalar() or 0
    cases = (
        db.query(func.count(Case.id)).filter(Case.assignment_id.in_(assignment_ids)).scalar() or 0
    )
    return jobs, cases


def _attachment_detail(jobs: int, cases: int) -> str:
    """Build the 409 detail naming which evidence blocks the deletion."""
    parts = []
    if jobs:
        parts.append(f"{jobs} check{'s' if jobs != 1 else ''}")
    if cases:
        parts.append(f"{cases} case{'s' if cases != 1 else ''}")
    return (
        "still has "
        + " and ".join(parts)
        + " attached. Check history and cases are kept, so remove those first."
    )


@router.delete("/courses/{course_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_course_by_id(
    course_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_write),
):
    """Delete a course by ID (admin-only, scoped to the caller's org)."""
    _require_uuid(course_id, "Course")
    org_id = current_user.get("organization_id")
    if not org_id:
        raise HTTPException(
            status_code=400, detail="No organization associated with user"
        )
    course = (
        db.query(Course)
        .filter(Course.id == course_id, Course.organization_id == org_id)
        .first()
    )
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    assignments = db.query(Assignment).filter(Assignment.course_id == course.id).all()
    if assignments:
        jobs, cases = _history_attachments(db, [a.id for a in assignments])
        if jobs or cases:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This course's assignments " + _attachment_detail(jobs, cases),
            )
        for assignment in assignments:
            db.delete(assignment)
    db.delete(course)
    db.commit()


def _parse_due_at(value: str | None) -> datetime | None:
    """Parse an ISO-8601 due date, returning ``None`` when absent or invalid.

    Invalid input is tolerated (a bad date must not block assignment creation)
    but surfaces as a warning log so the data problem is still visible.
    """
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        logger.warning("Ignoring unparseable due_at value: %r", value)
        return None


def _assignment_to_response(assignment: Assignment) -> AssignmentResponse:
    """Serialize an assignment for the API."""
    return AssignmentResponse(
        id=str(assignment.id),
        course_id=str(assignment.course_id),
        name=assignment.name,
        term=assignment.term,
        version=assignment.version,
        due_at=assignment.due_at.isoformat() if assignment.due_at else None,
        settings=assignment.settings,
        assignment_type=assignment.assignment_type or "programming",
        description=assignment.description,
        created_at=assignment.created_at.isoformat() if assignment.created_at else "",
    )


# ==================== Assignment Routes ====================


@router.post(
    "/courses/{course_id}/assignments",
    response_model=AssignmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_assignment(
    course_id: str,
    assignment_data: AssignmentCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_write_access),
):
    """Create a new assignment within a course.

    Only the professor assigned to the course may create assignments: an
    assignment is a teaching artefact. An admin creating a course assigns a
    professor to it, and that professor authors the assignments.
    """
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    assignment = Assignment(
        course_id=course_id,
        name=assignment_data.name,
        term=assignment_data.term or course.term,
        version=assignment_data.version,
        due_at=_parse_due_at(assignment_data.due_at),
        settings=assignment_data.settings or {},
        assignment_type=assignment_data.assignment_type or "programming",
        description=assignment_data.description,
        max_score=assignment_data.max_score,
        team_mode=assignment_data.team_mode or "individual",
        open_book=(
            True if assignment_data.open_book is None else assignment_data.open_book
        ),
        time_limited=(
            False
            if assignment_data.time_limited is None
            else assignment_data.time_limited
        ),
    )
    db.add(assignment)
    db.commit()
    db.refresh(assignment)
    return _assignment_to_response(assignment)


@router.get("/courses/{course_id}/assignments", response_model=list[AssignmentResponse])
async def list_assignments(
    course_id: str,
    term: str | None = Query(None, description="Filter by term"),
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_read_access),
):
    """List assignments for a course, optionally filtered by term.

    No term filter is applied by default, so a professor reviewing a past
    offering still sees that course's older assignments.
    """
    query = db.query(Assignment).filter(Assignment.course_id == course_id)
    if term:
        query = query.filter(Assignment.term == term)
    assignments = query.order_by(Assignment.created_at.desc()).all()
    return [_assignment_to_response(a) for a in assignments]


@router.get("/assignments/{assignment_id}", response_model=AssignmentResponse)
async def get_assignment(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_read_access),
):
    """Get assignment by ID (read access is scoped to the owning course)."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    return _assignment_to_response(assignment)


@router.delete("/assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_assignment_by_id(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_write_access_by_id),
):
    """Delete an assignment by ID."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")
    jobs, cases = _history_attachments(db, [assignment.id])
    if jobs or cases:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This assignment " + _attachment_detail(jobs, cases),
        )
    db.delete(assignment)
    db.commit()


# ==================== Student Routes ====================


@router.post(
    "/organizations/{org_id}/students",
    response_model=StudentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_student(
    org_id: str,
    student_data: StudentCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roster_write),
):
    """Create a new student profile (admin-only: the roster is registry data).

    Scoped to the caller's own organization, so an admin cannot add students to
    another organization's roster.
    """
    _require_org_access(org_id, current_user)
    org = db.query(Organization).filter(Organization.id == org_id).first()
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")

    # Check if student already exists
    existing = StudentService.get_student_by_email(db, org_id, student_data.email)
    if existing:
        raise HTTPException(
            status_code=400, detail="Student with this email already exists"
        )

    student = StudentService.create_student(
        db,
        org_id,
        student_data.email,
        student_data.full_name,
        student_data.student_number,
    )
    return StudentResponse(
        id=str(student.id),
        organization_id=str(student.organization_id),
        email=student.email,
        full_name=student.full_name,
        student_number=student.student_number,
        created_at=student.created_at.isoformat() if student.created_at else "",
    )


@router.get("/organizations/{org_id}/students", response_model=list[StudentResponse])
async def list_students(
    org_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_tenant),
):
    """List all students in the caller's own organization."""
    _require_org_access(org_id, current_user)
    students = db.query(Student).filter(Student.organization_id == org_id).all()
    return [
        StudentResponse(
            id=str(s.id),
            organization_id=str(s.organization_id),
            email=s.email,
            full_name=s.full_name,
            student_number=s.student_number,
            created_at=s.created_at.isoformat() if s.created_at else "",
        )
        for s in students
    ]


@router.get("/students/{student_id}", response_model=StudentResponse)
async def get_student(
    student_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(get_current_tenant),
):
    """Get student by ID (scoped to the caller's own organization)."""
    _require_uuid(student_id, "Student")
    student = db.query(Student).filter(Student.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")
    # The organization is not in the path here, so it is resolved from the row.
    _require_row_in_caller_org(student, current_user, "Student")
    return StudentResponse(
        id=str(student.id),
        organization_id=str(student.organization_id),
        email=student.email,
        full_name=student.full_name,
        student_number=student.student_number,
        created_at=student.created_at.isoformat() if student.created_at else "",
    )


# ==================== Enrollment Routes ====================


@router.post(
    "/courses/{course_id}/enrollments",
    response_model=EnrollmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def enroll_student(
    course_id: str,
    enrollment_data: EnrollmentCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roster_write),
):
    """Enroll a student in a course (admin-only: assigning users is registry work)."""
    _require_uuid(course_id, "Course")
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    _require_course_in_caller_org(course, current_user)

    _require_uuid(enrollment_data.student_id, "Student")
    student = db.query(Student).filter(Student.id == enrollment_data.student_id).first()
    # A student from another organization must not be enrollable here.
    if not student or str(student.organization_id) != str(course.organization_id):
        raise HTTPException(status_code=404, detail="Student not found")

    # Check if already enrolled
    existing = StudentService.get_enrollment(db, course_id, enrollment_data.student_id)
    if existing:
        raise HTTPException(
            status_code=400, detail="Student already enrolled in this course"
        )

    enrollment = StudentService.enroll_student(
        db, course_id, enrollment_data.student_id, enrollment_data.role
    )
    return EnrollmentResponse(
        id=str(enrollment.id),
        course_id=str(enrollment.course_id),
        student_id=str(enrollment.student_id),
        role=enrollment.role,
        enrolled_at=(
            enrollment.enrolled_at.isoformat() if enrollment.enrolled_at else ""
        ),
        student=StudentResponse(
            id=str(student.id),
            organization_id=str(student.organization_id),
            email=student.email,
            full_name=student.full_name,
            student_number=student.student_number,
            created_at=student.created_at.isoformat() if student.created_at else "",
        ),
    )


@router.get("/courses/{course_id}/enrollments", response_model=list[EnrollmentResponse])
async def list_enrollments(
    course_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_course_read_access),
):
    """List a course's roster (admin, or the professor teaching the course)."""
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")

    enrollments = StudentService.get_course_enrollments(db, course_id)
    student_ids = {e.student_id for e in enrollments}
    students_by_id = (
        {
            s.id: s
            for s in db.query(Student).filter(Student.id.in_(student_ids)).all()
        }
        if student_ids
        else {}
    )
    result = []
    for e in enrollments:
        student = students_by_id.get(e.student_id)
        result.append(
            EnrollmentResponse(
                id=str(e.id),
                course_id=str(e.course_id),
                student_id=str(e.student_id),
                role=e.role,
                enrolled_at=e.enrolled_at.isoformat() if e.enrolled_at else "",
                student=(
                    StudentResponse(
                        id=str(student.id),
                        organization_id=str(student.organization_id),
                        email=student.email,
                        full_name=student.full_name,
                        student_number=student.student_number,
                        created_at=(
                            student.created_at.isoformat() if student.created_at else ""
                        ),
                    )
                    if student
                    else None
                ),
            )
        )
    return result


@router.delete("/courses/{course_id}/enrollments/{enrollment_id}")
async def remove_enrollment(
    course_id: str,
    enrollment_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_roster_write),
):
    """Remove a student from a course (same roster permission as enrolling)."""
    _require_uuid(course_id, "Course")
    _require_uuid(enrollment_id, "Enrollment")
    course = db.query(Course).filter(Course.id == course_id).first()
    if not course:
        raise HTTPException(status_code=404, detail="Course not found")
    _require_course_in_caller_org(course, current_user)

    enrollment = (
        db.query(Enrollment)
        .filter(Enrollment.id == enrollment_id, Enrollment.course_id == course_id)
        .first()
    )
    if not enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    db.delete(enrollment)
    db.commit()
    return {"success": True, "message": "Enrollment removed"}


# ==================== Assignment Version Routes ====================


@router.post(
    "/assignments/{assignment_id}/versions",
    response_model=AssignmentVersionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_assignment_version(
    assignment_id: str,
    version_data: AssignmentVersionCreate,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_write_access_by_id),
):
    """Create a new version of an assignment (professor teaching the course)."""
    assignment = db.query(Assignment).filter(Assignment.id == assignment_id).first()
    if not assignment:
        raise HTTPException(status_code=404, detail="Assignment not found")

    # Check if version already exists
    existing = AssignmentVersionService.get_version(
        db, assignment_id, version_data.version
    )
    if existing:
        raise HTTPException(
            status_code=400, detail=f"Version {version_data.version} already exists"
        )

    # Deactivate other versions if this is the new active one
    if version_data.settings and version_data.settings.get("is_active"):
        db.query(AssignmentVersion).filter(
            AssignmentVersion.assignment_id == assignment_id,
            AssignmentVersion.is_active.is_(True),
        ).update({"is_active": False})

    av = AssignmentVersionService.create_version(
        db,
        assignment_id,
        assignment.course_id,
        version_data.version,
        version_data.name,
        version_data.description,
        version_data.starter_files,
        version_data.settings,
    )
    return AssignmentVersionResponse(
        id=str(av.id),
        assignment_id=str(av.assignment_id),
        course_id=str(av.course_id),
        version=av.version,
        name=av.name,
        description=av.description,
        starter_files=av.starter_files,
        settings=av.settings,
        is_active=av.is_active,
        created_at=av.created_at.isoformat() if av.created_at else "",
    )


@router.get(
    "/assignments/{assignment_id}/versions",
    response_model=list[AssignmentVersionResponse],
)
async def list_assignment_versions(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_read_access),
):
    """List all versions of an assignment (read access scoped to its course)."""
    versions = AssignmentVersionService.get_versions_for_assignment(db, assignment_id)
    return [
        AssignmentVersionResponse(
            id=str(v.id),
            assignment_id=str(v.assignment_id),
            course_id=str(v.course_id),
            version=v.version,
            name=v.name,
            description=v.description,
            starter_files=v.starter_files,
            settings=v.settings,
            is_active=v.is_active,
            created_at=v.created_at.isoformat() if v.created_at else "",
        )
        for v in versions
    ]


@router.get(
    "/assignments/{assignment_id}/versions/active",
    response_model=Optional[AssignmentVersionResponse],
)
async def get_active_assignment_version(
    assignment_id: str,
    db: Session = Depends(get_db),
    current_user: dict = Depends(require_assignment_read_access),
):
    """Get the currently active version of an assignment."""
    av = AssignmentVersionService.get_active_version(db, assignment_id)
    if not av:
        return None
    return AssignmentVersionResponse(
        id=str(av.id),
        assignment_id=str(av.assignment_id),
        course_id=str(av.course_id),
        version=av.version,
        name=av.name,
        description=av.description,
        starter_files=av.starter_files,
        settings=av.settings,
        is_active=av.is_active,
        created_at=av.created_at.isoformat() if av.created_at else "",
    )
