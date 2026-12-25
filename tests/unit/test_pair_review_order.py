"""A pair is the same pair whichever file is named first.

The review endpoints stored and looked pairs up in the order the client sent
them, so a pair reviewed as (A, B) and then as (B, A) counted as two reviewed
pairs, both "current", and its history showed only half of its decisions.
"""

import uuid
from types import SimpleNamespace

import pytest

from src.backend.api.routes import reviews
from src.backend.config.database import SessionLocal
from src.backend.models.database import Job, PairReview, User


@pytest.fixture
def review_job(job_tenant_id, monkeypatch):
    """A job and a reviewer; job access is granted."""
    job_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(
            User(
                id=user_id,
                email=f"pair-order-{user_id}@example.com",
                full_name="Reviewer",
                password_hash="x",
                role="professor",
                is_active=True,
            )
        )
        db.add(
            Job(id=job_id, tenant_id=job_tenant_id, name="pair order", status="completed")
        )
        db.commit()
    monkeypatch.setattr(reviews, "_require_job_access", lambda *_a, **_k: None)
    try:
        yield job_id, user_id
    finally:
        with SessionLocal() as db:
            db.query(PairReview).filter(PairReview.job_id == job_id).delete()
            db.query(Job).filter(Job.id == job_id).delete()
            db.query(User).filter(User.id == user_id).delete()
            db.commit()


def _review(db, job_id, user_id, first, second, disposition):
    request = SimpleNamespace(state=SimpleNamespace(user={"id": user_id}))
    payload = reviews.ReviewCreate(
        submission_a=first,
        submission_b=second,
        similarity_score=0.5,
        disposition=disposition,
    )
    return reviews.create_review(job_id, payload, request, db)


def test_a_pair_reviewed_in_either_order_is_one_pair(review_job) -> None:
    job_id, user_id = review_job
    request = SimpleNamespace(state=SimpleNamespace(user={"id": user_id}))
    with SessionLocal() as db:
        _review(db, job_id, user_id, "alpha.py", "beta.py", "conversation")
        _review(db, job_id, user_id, "beta.py", "alpha.py", "no_action")

        summary = reviews.get_review_summary(job_id, request, db)
        assert summary.reviewed_total == 1
        assert summary.by_disposition == {"no_action": 1}

        listed = reviews.list_reviews(
            job_id, request, band=None, disposition=None, limit=200, offset=0, db=db
        )
        assert listed["count"] == 1

        history = reviews.get_pair_review_history(
            job_id, request, submission_a="beta.py", submission_b="alpha.py", db=db
        )
        assert history["count"] == 2
