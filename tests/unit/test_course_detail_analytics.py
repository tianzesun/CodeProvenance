"""GET /api/courses/{id} analytics must cover the course's own assignments."""

import uuid

from src.backend.api import server
from src.backend.config.database import SessionLocal
from src.backend.models.database import (
    Assignment,
    Course,
    Job,
    Organization,
    SimilarityResult,
)


def test_course_analytics_lists_assignments_and_their_pairs(job_tenant_id) -> None:
    """The assignments were looked up by ``course_id IN (assignment ids)``.

    That matched nothing, so the course detail returned no assignment rows and
    a summary of zero pairs however many analyses the course had.
    """
    ids = {name: str(uuid.uuid4()) for name in ("org", "course", "assignment", "job")}
    result_ids = [str(uuid.uuid4()) for _ in range(2)]
    with SessionLocal() as db:
        db.add(Organization(id=ids["org"], name=f"Course detail test {ids['org']}"))
        db.flush()
        db.add(Course(id=ids["course"], organization_id=ids["org"], name="Detail test"))
        db.flush()
        db.add(Assignment(id=ids["assignment"], course_id=ids["course"], name="A1"))
        db.flush()
        db.add(
            Job(
                id=ids["job"],
                tenant_id=job_tenant_id,
                name="course detail test",
                status="completed",
                assignment_id=ids["assignment"],
            )
        )
        db.flush()
        for result_id, (a, b, score) in zip(
            result_ids, [("a.py", "b.py", 0.9), ("a.py", "c.py", 0.1)], strict=True
        ):
            db.add(
                SimilarityResult(
                    id=result_id,
                    job_id=ids["job"],
                    submission_a_id=a,
                    submission_b_id=b,
                    similarity_score=score,
                )
            )
        db.commit()
    try:
        with SessionLocal() as db:
            rows, pairs, _ = server._course_analytics_payload(db, [ids["assignment"]])

        assert [row["assignment"]["id"] for row in rows] == [ids["assignment"]]
        assert rows[0]["stats"]["pair_count"] == 2
        assert rows[0]["stats"]["max_similarity"] == 0.9
        assert len(pairs) == 2
    finally:
        with SessionLocal() as db:
            db.query(SimilarityResult).filter(SimilarityResult.id.in_(result_ids)).delete(
                synchronize_session=False
            )
            db.query(Job).filter(Job.id == ids["job"]).delete()
            db.query(Assignment).filter(Assignment.id == ids["assignment"]).delete()
            db.query(Course).filter(Course.id == ids["course"]).delete()
            db.query(Organization).filter(Organization.id == ids["org"]).delete()
            db.commit()


def test_course_analytics_count_a_rerun_pair_once(job_tenant_id) -> None:
    """Analysing an assignment again counted every pair once per analysis.

    Re-running a check (after adding starter code, say) doubled the course
    page's pair and flagged-pair counts. The newest analysis of a pair counts;
    a pair only an earlier upload compared (a separate late batch) still counts.
    """
    from datetime import datetime, timedelta, timezone

    ids = {name: str(uuid.uuid4()) for name in ("org", "course", "assignment")}
    job_ids = [str(uuid.uuid4()) for _ in range(2)]
    result_ids: list[str] = []
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        db.add(Organization(id=ids["org"], name=f"Course rerun test {ids['org']}"))
        db.flush()
        db.add(Course(id=ids["course"], organization_id=ids["org"], name="Rerun test"))
        db.flush()
        db.add(Assignment(id=ids["assignment"], course_id=ids["course"], name="A1"))
        db.flush()
        for job_id, created in zip(job_ids, (now - timedelta(days=1), now), strict=True):
            db.add(
                Job(
                    id=job_id,
                    tenant_id=job_tenant_id,
                    name="course rerun test",
                    status="completed",
                    assignment_id=ids["assignment"],
                    created_at=created,
                )
            )
        db.flush()
        pairs = [
            (job_ids[0], "a.py", "b.py", 0.9),
            (job_ids[0], "a.py", "late.py", 0.8),
            # The re-run scored the same pair lower (starter code now removed).
            (job_ids[1], "a.py", "b.py", 0.2),
        ]
        for job_id, a, b, score in pairs:
            result_id = str(uuid.uuid4())
            result_ids.append(result_id)
            db.add(
                SimilarityResult(
                    id=result_id,
                    job_id=job_id,
                    submission_a_id=a,
                    submission_b_id=b,
                    similarity_score=score,
                )
            )
        db.commit()
    try:
        with SessionLocal() as db:
            rows, all_pairs, summary = server._course_analytics_payload(
                db, [ids["assignment"]]
            )

        stats = rows[0]["stats"]
        assert stats["pair_count"] == 2
        assert stats["max_similarity"] == 0.8
        assert stats["flagged_pairs"] == 1
        assert len(all_pairs) == 2
        assert summary["pair_count"] == 2
    finally:
        with SessionLocal() as db:
            db.query(SimilarityResult).filter(SimilarityResult.id.in_(result_ids)).delete(
                synchronize_session=False
            )
            db.query(Job).filter(Job.id.in_(job_ids)).delete(synchronize_session=False)
            db.query(Assignment).filter(Assignment.id == ids["assignment"]).delete()
            db.query(Course).filter(Course.id == ids["course"]).delete()
            db.query(Organization).filter(Organization.id == ids["org"]).delete()
            db.commit()
