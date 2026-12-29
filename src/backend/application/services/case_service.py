"""Case Management Service for Academic Integrity Investigation Platform."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from src.backend.application.services.timeline_service import (
    TimelineEventType,
    TimelineService,
)
from src.backend.models.database import Case, CaseComment, CaseResultLink, User


class CaseStatus(str):
    """Case status values."""

    OPEN = "OPEN"
    UNDER_REVIEW = "UNDER_REVIEW"
    ESCALATED = "ESCALATED"
    CLOSED = "CLOSED"


class CasePriority(str):
    """Case priority values."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    URGENT = "URGENT"


class CaseService:
    """Service for managing investigation cases."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.timeline = TimelineService(db)

    def create_case(
        self,
        organization_id: uuid.UUID,
        title: str,
        assignment_id: uuid.UUID | None = None,
        created_by_id: uuid.UUID | None = None,
        priority: str = "MEDIUM",
    ) -> Case:
        """Create a new investigation case."""
        case = Case(
            id=uuid.uuid4(),
            organization_id=organization_id,
            assignment_id=assignment_id,
            title=title,
            status=CaseStatus.OPEN,
            priority=priority,
            created_by_id=created_by_id,
            created_at=datetime.utcnow(),
            updated_at=datetime.utcnow(),
        )
        self.db.add(case)
        self.db.commit()
        self.db.refresh(case)

        # Log timeline event
        self.timeline.create_event(
            case_id=case.id,
            user_id=created_by_id,
            event_type=TimelineEventType.SUBMISSION_UPLOADED,
            title="Case Created",
            description=title,
        )

        return case

    def get_case(self, case_id: uuid.UUID) -> Case | None:
        """Get a case by ID."""
        result = self.db.execute(select(Case).where(Case.id == case_id))
        return result.scalar_one_or_none()

    def get_cases_by_organization(
        self,
        organization_id: uuid.UUID,
        status: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Case]:
        """Get cases for an organization, newest first, optionally filtered by status.

        The id breaks ties in creation time, so pages read with ``offset`` neither
        repeat nor skip a case.
        """
        query = select(Case).where(Case.organization_id == organization_id)
        if status:
            query = query.where(Case.status == status)
        query = (
            query.order_by(desc(Case.created_at), desc(Case.id)).offset(offset).limit(limit)
        )
        result = self.db.execute(query)
        return list(result.scalars())

    def assign_reviewer(
        self,
        case_id: uuid.UUID,
        reviewer_id: uuid.UUID,
        assigned_by: uuid.UUID | None = None,
    ) -> Case:
        """Assign a reviewer to a case.

        Only an OPEN case moves to UNDER_REVIEW: assigning used to force that
        status, so it silently reopened a closed (dismissed) case and undid a
        CLOSED status sent in the same update.
        """
        case = self.get_case(case_id)
        if case:
            case.investigator_id = reviewer_id
            if case.status == CaseStatus.OPEN:
                case.status = CaseStatus.UNDER_REVIEW
            case.updated_at = datetime.utcnow()
            self.db.commit()
            self.db.refresh(case)

            # The timeline is part of the record a committee reads: name the
            # reviewer instead of printing their id.
            reviewer = self.db.get(User, reviewer_id)
            reviewer_name = (
                (reviewer.full_name or reviewer.email) if reviewer else str(reviewer_id)
            )
            self.timeline.create_event(
                case_id=case_id,
                # The actor is whoever assigned, not the reviewer assigned.
                user_id=assigned_by or reviewer_id,
                event_type="reviewer_assigned",
                title="Reviewer Assigned",
                description=f"Assigned to {reviewer_name}",
            )
        return case

    def link_result(
        self,
        case_id: uuid.UUID,
        result_id: uuid.UUID,
        linked_by: uuid.UUID | None = None,
    ) -> CaseResultLink:
        """Link a similarity result to a case (idempotent).

        Linking the same result again returns the existing link: the database
        lacks the model's unique constraint, so duplicates were stored.
        ``linked_by`` is recorded on the timeline event as its actor.
        """
        existing = (
            self.db.execute(
                select(CaseResultLink).where(
                    CaseResultLink.case_id == case_id,
                    CaseResultLink.similarity_result_id == result_id,
                )
            )
            .scalars()
            .first()
        )  # .first(): rows duplicated before this fix exist
        if existing is not None:
            return existing
        link = CaseResultLink(
            id=uuid.uuid4(),
            case_id=case_id,
            similarity_result_id=result_id,
            created_at=datetime.utcnow(),
        )
        self.db.add(link)
        self.db.commit()
        self.db.refresh(link)

        self.timeline.create_event(
            case_id=case_id,
            # The case record names who did each step; this one named nobody.
            user_id=linked_by,
            event_type=TimelineEventType.RESULT_LINKED,
            title="Result Linked",
            description=f"Linked result {result_id}",
        )

        return link

    def add_comment(
        self,
        case_id: uuid.UUID,
        user_id: uuid.UUID,
        body: str,
    ) -> CaseComment:
        """Add a comment to a case."""
        comment = CaseComment(
            id=uuid.uuid4(),
            case_id=case_id,
            user_id=user_id,
            body=body,
            created_at=datetime.utcnow(),
        )
        self.db.add(comment)
        self.db.commit()
        self.db.refresh(comment)

        self.timeline.create_event(
            case_id=case_id,
            user_id=user_id,
            event_type=TimelineEventType.REVIEWER_NOTE_ADDED,
            title="Note Added",
            description=body[:100],
        )

        return comment

    def update_status(
        self,
        case_id: uuid.UUID,
        status: str,
        user_id: uuid.UUID | None = None,
    ) -> Case:
        """Update case status."""
        case = self.get_case(case_id)
        if case:
            case.status = status
            case.updated_at = datetime.utcnow()
            if status == CaseStatus.CLOSED:
                case.closed_at = datetime.utcnow()
            else:
                case.closed_at = None  # a reopened case is no longer closed
            self.db.commit()
            self.db.refresh(case)

            self.timeline.create_event(
                case_id=case_id,
                user_id=user_id,
                event_type="status_changed",
                title="Status Updated",
                description=f"Status changed to {status}",
            )
        return case

    def get_case_with_results(self, case_id: uuid.UUID) -> dict[str, Any]:
        """Get a case with all linked results and comments."""
        case = self.get_case(case_id)
        if not case:
            return {}

        # Get linked results
        result_links = (
            self.db.execute(
                select(CaseResultLink).where(CaseResultLink.case_id == case_id)
            )
            .scalars()
            .all()
        )

        result_ids = [link.similarity_result_id for link in result_links]

        # Get comments
        comments = (
            self.db.execute(
                select(CaseComment)
                .where(CaseComment.case_id == case_id)
                .order_by(desc(CaseComment.created_at))
            )
            .scalars()
            .all()
        )

        # Serialize case and comments to avoid SQLAlchemy state issues
        case_dict = {}
        for key, value in case.__dict__.items():
            if key.startswith("__") or key == "_sa_instance_state":
                continue
            if isinstance(value, uuid.UUID):
                case_dict[key] = str(value)
            elif isinstance(value, datetime):
                case_dict[key] = value.isoformat()
            else:
                case_dict[key] = value

        if case.assignment is not None:
            case_dict["assignment"] = {
                "id": str(case.assignment.id),
                "title": case.assignment.name,
                "course_name": (
                    case.assignment.course.name if case.assignment.course else None
                ),
            }
        if case.investigator is not None:
            case_dict["investigator"] = {
                "id": str(case.investigator.id),
                "name": case.investigator.full_name,
            }

        comments_list = []
        for c in comments:
            comment_dict = {}
            for key, value in c.__dict__.items():
                if key.startswith("__") or key == "_sa_instance_state":
                    continue
                if isinstance(value, uuid.UUID):
                    comment_dict[key] = str(value)
                elif isinstance(value, datetime):
                    comment_dict[key] = value.isoformat()
                else:
                    comment_dict[key] = value
            comments_list.append(comment_dict)

        return {
            "case": case_dict,
            "result_ids": [str(rid) for rid in result_ids],
            "comments": comments_list,
        }
