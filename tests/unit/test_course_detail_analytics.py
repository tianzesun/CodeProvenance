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
