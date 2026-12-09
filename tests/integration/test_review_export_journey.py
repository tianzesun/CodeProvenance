"""Statuses set on the results page come out of the holdout export as labels.

The export used to read only ``pair_reviews``, which the results page never writes,
so a pilot's reviews produced no labels. This walks the real path: upload, analysis,
``PATCH /api/job/{id}/review`` as the results page sends it, then ``load_class``.

Marked ``integration`` (needs a database). Run with:
pytest tests/integration/test_review_export_journey.py
"""

import time

import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.integration

ORIGINAL = """def mean(values):
    total = 0
    for value in values:
        total += value
    return total / len(values)


def main():
    numbers = [int(x) for x in input().split()]
    print(round(mean(numbers), 2))


main()
"""

COPY = ORIGINAL.replace("total", "acc").replace("value", "item")

OTHER = """import sys

counts = {}
for word in sys.stdin.read().split():
    counts[word] = counts.get(word, 0) + 1
for word, count in sorted(counts.items(), key=lambda kv: -kv[1])[:3]:
    print(word, count)
"""


def test_results_page_statuses_become_labels(signed_in_client: TestClient) -> None:
    """Confirmed exports as a copy, Dismissed as clean, Needs review not at all."""
    from scripts.export_review_holdout import load_class
    from src.backend.config.database import SessionLocal
    from src.backend.models.database import SimilarityResult

    client = signed_in_client
    files = [
        ("files", ("student_a.py", ORIGINAL, "text/x-python")),
        ("files", ("student_b.py", COPY, "text/x-python")),
        ("files", ("student_c.py", OTHER, "text/x-python")),
    ]
    data = {"course_name": "Export Course", "assignment_name": "Export HW"}
    response = client.post("/api/upload", files=files, data=data)
    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    try:
        deadline = time.time() + 90
        job: dict = {}
        while time.time() < deadline:
            job = client.get(f"/api/job/{job_id}").json()
            if job.get("status") == "completed":
                break
            time.sleep(2)
        assert job.get("status") == "completed", f"job stuck: {job.get('status')}"

        # The results page keys a pair as "<file_a>::<file_b>" in the order the job lists it.
        key = {
            frozenset((r["file_a"], r["file_b"])): f"{r['file_a']}::{r['file_b']}"
            for r in job["results"]
        }
        decisions = {
            key[frozenset(("student_a.py", "student_b.py"))]: {"status": "confirmed"},
            key[frozenset(("student_a.py", "student_c.py"))]: {"status": "dismissed"},
            key[frozenset(("student_b.py", "student_c.py"))]: {
                "status": "needs_review"
            },
        }
        saved = client.patch(
            f"/api/job/{job_id}/review", json={"pair_reviews": decisions}
        )
        assert saved.status_code == 200, saved.text

        with SessionLocal() as db:
            stored = {
                (r.submission_a_id, r.submission_b_id): r.review_status
                for r in db.query(SimilarityResult).filter(
                    SimilarityResult.job_id == job_id
                )
            }
            exported = load_class(db, job_id)

        assert stored[("student_a.py", "student_b.py")] == "confirmed"
        assert exported is not None
        assert sorted(exported.files) == [
            "submission001.py",
            "submission002.py",
            "submission003.py",
        ]
        assert exported.rows == [
            ("submission001.py", "submission002.py", 1, "status:confirmed"),
            ("submission001.py", "submission003.py", 0, "status:dismissed"),
        ]
    finally:
        client.delete(f"/api/job/{job_id}")
