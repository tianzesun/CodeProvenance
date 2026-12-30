"""Case linking and status rules (cases router + CaseService)."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt as jose_jwt

from src.backend.api import server
from src.backend.config.database import SessionLocal
from src.backend.config.settings import settings as app_settings
from src.backend.models.database import (
    Assignment,
    Case,
    CaseResultLink,
    Course,
    CourseInstructor,
    Job,
    Organization,
    SimilarityResult,
    TimelineEvent,
    User,
)


def _ids() -> dict[str, str]:
    return {
        name: str(uuid.uuid4())
        for name in (
            "org_mine",
            "org_other",
            "course_mine",
            "course_other",
            "assignment_mine",
            "assignment_other",
            "job_mine",
            "job_other",
            "result_mine",
            "result_other",
            "user",
            "colleague",
        )
    }


@pytest.fixture
def seeded(job_tenant_id):
    ids = _ids()
    with SessionLocal() as db:
        for org in ("org_mine", "org_other"):
            db.add(Organization(id=ids[org], name=f"Case test {ids[org]}"))
        db.flush()
        for side in ("mine", "other"):
            db.add(
                Course(
                    id=ids[f"course_{side}"],
                    organization_id=ids[f"org_{side}"],
                    name=f"Case test course {side}",
                )
            )
            db.flush()
            db.add(
                Assignment(
                    id=ids[f"assignment_{side}"],
                    course_id=ids[f"course_{side}"],
                    name=f"Case test assignment {side}",
                )
            )
            db.flush()
            db.add(
                Job(
                    id=ids[f"job_{side}"],
                    tenant_id=job_tenant_id,
                    name="case test",
                    status="completed",
                    assignment_id=ids[f"assignment_{side}"],
                )
            )
            db.flush()
            db.add(
                SimilarityResult(
                    id=ids[f"result_{side}"],
                    job_id=ids[f"job_{side}"],
                    submission_a_id="a.py",
                    submission_b_id="b.py",
                    similarity_score=0.9,
                )
            )
        for who in ("user", "colleague"):
            db.add(
                User(
                    id=ids[who],
                    organization_id=ids["org_mine"],
                    email=f"case-test-{ids[who]}@example.com",
                    full_name=f"Case Test {who}",
                    password_hash="x",
                    role="professor",
                    is_active=True,
                )
            )
        db.flush()
        # The professor teaches the course, which is what lets them reach its
        # analyses (owners live in job.json, not in the jobs row). The colleague
        # is in the same organization with no course role and nothing shared.
        db.add(
            CourseInstructor(
                course_id=ids["course_mine"], user_id=ids["user"], role="instructor"
            )
        )
        db.commit()
    try:
        yield ids
    finally:
        with SessionLocal() as db:
            case_ids = [
                c.id
                for c in db.query(Case).filter(Case.organization_id == ids["org_mine"])
            ]
            if case_ids:
                db.query(TimelineEvent).filter(
                    TimelineEvent.case_id.in_(case_ids)
                ).delete(synchronize_session=False)
                db.query(CaseResultLink).filter(
                    CaseResultLink.case_id.in_(case_ids)
                ).delete(synchronize_session=False)
                db.query(Case).filter(Case.id.in_(case_ids)).delete(
                    synchronize_session=False
                )
            db.query(CourseInstructor).filter(
                CourseInstructor.course_id.in_(
                    [ids["course_mine"], ids["course_other"]]
                )
            ).delete(synchronize_session=False)
            for side in ("mine", "other"):
                db.query(SimilarityResult).filter(
                    SimilarityResult.id == ids[f"result_{side}"]
                ).delete()
                db.query(Job).filter(Job.id == ids[f"job_{side}"]).delete()
                db.query(Assignment).filter(
                    Assignment.id == ids[f"assignment_{side}"]
                ).delete()
                db.query(Course).filter(Course.id == ids[f"course_{side}"]).delete()
            db.query(User).filter(User.id.in_([ids["user"], ids["colleague"]])).delete(
                synchronize_session=False
            )
            for org in ("org_mine", "org_other"):
                db.query(Organization).filter(Organization.id == ids[org]).delete()
            db.commit()


def _client_as(seeded, monkeypatch, who: str) -> TestClient:
    user = {
        "id": seeded[who],
        "role": "professor",
        "tenant_id": None,
        "organization_id": seeded["org_mine"],
    }
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(user))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": user["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    test_client = TestClient(server.app)
    test_client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return test_client


@pytest.fixture
def client(seeded, monkeypatch) -> TestClient:
    return _client_as(seeded, monkeypatch, "user")


def _new_case(client: TestClient) -> str:
    response = client.post("/api/cases", json={"title": "Case test"})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_only_results_from_the_callers_organization_can_be_linked(
    client, seeded
) -> None:
    case_id = _new_case(client)

    def link(result_id: str) -> int:
        return client.post(
            f"/api/cases/{case_id}/link", json={"result_id": result_id}
        ).status_code

    assert link(seeded["result_other"]) == 404
    assert link(str(uuid.uuid4())) == 404  # unknown id: was a 500
    assert link(seeded["result_mine"]) == 201
    assert link(seeded["result_mine"]) == 201  # idempotent, not a duplicate

    body = client.get(f"/api/cases/{case_id}").json()
    assert body["result_ids"] == [seeded["result_mine"]]


def test_assigning_a_reviewer_does_not_reopen_a_closed_case(client, seeded) -> None:
    case_id = _new_case(client)

    closed = client.patch(
        f"/api/cases/{case_id}",
        json={"status": "CLOSED", "investigator_id": seeded["user"]},
    ).json()
    assert closed["status"] == "CLOSED"
    assert closed["closed_at"]

    reassigned = client.post(
        f"/api/cases/{case_id}/assign", json={"reviewer_id": seeded["user"]}
    ).json()
    assert reassigned["status"] == "CLOSED"

    reopened = client.patch(f"/api/cases/{case_id}", json={"status": "OPEN"}).json()
    assert reopened["status"] == "OPEN"
    assert not reopened["closed_at"]


def _open_pair(client: TestClient, job_id: str, file_a="a.py", file_b="b.py"):
    return client.post(
        "/api/cases/from-pair",
        json={"job_id": job_id, "file_a": file_a, "file_b": file_b},
    )


def test_a_case_opened_from_a_pair_is_linked_to_its_result(client, seeded) -> None:
    # File names in either order find the row, which stores them sorted.
    response = _open_pair(client, seeded["job_mine"], "b.py", "a.py")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True
    case = body["case"]
    assert case["priority"] == "HIGH"  # the seeded pair scores 0.9
    assert case["title"].startswith("b.py and a.py")

    detail = client.get(f"/api/cases/{case['id']}").json()
    assert detail["result_ids"] == [seeded["result_mine"]]


def test_opening_a_case_on_the_same_pair_again_returns_the_first(
    client, seeded
) -> None:
    first = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]
    again = _open_pair(client, seeded["job_mine"])
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["case"]["id"] == first

    listed = client.get(f"/api/cases/for-job/{seeded['job_mine']}").json()
    assert listed == [
        {"file_a": "a.py", "file_b": "b.py", "case_id": first, "status": "OPEN"}
    ]


def test_a_case_cannot_be_opened_on_another_organizations_pair(client, seeded) -> None:
    assert _open_pair(client, seeded["job_other"]).status_code == 404
    assert _open_pair(client, seeded["job_mine"], "a.py", "c.py").status_code == 404
    assert client.get(f"/api/cases/for-job/{seeded['job_other']}").status_code == 404


def test_a_colleague_cannot_open_a_case_on_a_private_analysis(
    seeded, monkeypatch
) -> None:
    """Same organization is not enough: analyses are private unless shared."""
    colleague = _client_as(seeded, monkeypatch, "colleague")

    assert _open_pair(colleague, seeded["job_mine"]).status_code == 404
    case_id = colleague.post(
        "/api/cases", json={"title": "Colleague's own case"}
    ).json()["id"]
    link = colleague.post(
        f"/api/cases/{case_id}/link", json={"result_id": seeded["result_mine"]}
    )
    assert link.status_code == 404


def test_cases_need_organization_membership() -> None:
    """A non-member got a 500 from the organizations foreign key, now a clear 403."""
    from fastapi import HTTPException

    from src.backend.api.routes import cases

    for user in ({"id": "u", "tenant_id": str(uuid.uuid4())}, {"id": "u"}):
        with pytest.raises(HTTPException) as exc:
            cases.get_current_tenant(user)
        assert exc.value.status_code == 403
        assert "Ask an administrator" in exc.value.detail
    org = str(uuid.uuid4())
    assert cases.get_current_tenant({"id": "u", "organization_id": org}) == {
        "id": uuid.UUID(org)
    }


def test_the_timeline_names_the_assigned_reviewer(client, seeded) -> None:
    """The timeline is part of the record a committee reads, so not a bare id."""
    case_id = _new_case(client)

    assigned = client.post(
        f"/api/cases/{case_id}/assign", json={"reviewer_id": seeded["colleague"]}
    )
    assert assigned.status_code == 200, assigned.text

    events = client.get(f"/api/cases/{case_id}/timeline").json()
    descriptions = [e.get("description") or "" for e in events]
    assert "Assigned to Case Test colleague" in descriptions
    assert not any(seeded["colleague"] in d for d in descriptions)


def test_a_case_lists_its_linked_pairs_for_the_evidence_panel(client, seeded) -> None:
    case_id = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]

    detail = client.get(f"/api/cases/{case_id}").json()
    assert detail["results"] == [
        {
            "result_id": seeded["result_mine"],
            "job_id": seeded["job_mine"],
            "file_a": "a.py",
            "file_b": "b.py",
            "score": 0.9,
        }
    ]
    assert detail["hidden_results"] == 0


def test_a_duplicate_link_is_not_counted_as_a_withheld_pair(client, seeded) -> None:
    """Links stored twice before linking was idempotent are one pair, not a hidden one.

    The case page told the case's own professor that a pair sat in an analysis they
    could not open, and to ask its owner to share it, when the pair was already listed.
    """
    case_id = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]
    with SessionLocal() as db:
        db.add(
            CaseResultLink(
                id=uuid.uuid4(),
                case_id=case_id,
                similarity_result_id=seeded["result_mine"],
                created_at=datetime.utcnow(),
            )
        )
        db.commit()

    detail = client.get(f"/api/cases/{case_id}").json()
    assert [r["result_id"] for r in detail["results"]] == [seeded["result_mine"]]
    assert detail["result_ids"] == [seeded["result_mine"]]
    assert detail["hidden_results"] == 0


def test_analytics_does_not_count_a_duplicate_link_as_a_second_pair(
    client, seeded
) -> None:
    """A case linking one pair twice is not a case "linking two or more flagged pairs".

    The links table has no unique constraint, so older rows hold duplicates; the case
    page counts each pair once, and the analytics overview must agree with it.
    """
    case_id = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]
    with SessionLocal() as db:
        db.add(
            CaseResultLink(
                id=uuid.uuid4(),
                case_id=case_id,
                similarity_result_id=seeded["result_mine"],
                created_at=datetime.utcnow(),
            )
        )
        db.commit()

    overview = client.get("/api/analytics/overview").json()
    assert overview["summary"]["repeats"] == 0
    buckets = {row["label"]: row["value"] for row in overview["repeat_offenders"]}
    assert buckets["0–1 linked pairs"] == 1
    assert buckets["2–3 linked pairs"] == 0


def test_a_shared_case_hides_pairs_from_an_analysis_the_viewer_cannot_open(
    client, seeded, monkeypatch
) -> None:
    """Sharing a case is not sharing its analysis: no file names or scores leak."""
    from src.backend.models.database import ResourceShare

    case_id = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]
    shared = client.put(
        f"/api/cases/{case_id}/sharing",
        json={"workspace": False, "user_ids": [seeded["colleague"]]},
    )
    assert shared.status_code == 200, shared.text
    try:
        colleague = _client_as(seeded, monkeypatch, "colleague")
        detail = colleague.get(f"/api/cases/{case_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["results"] == []
        assert detail.json()["hidden_results"] == 1
    finally:
        with SessionLocal() as db:
            db.query(ResourceShare).filter(
                ResourceShare.resource_type == "case",
                ResourceShare.resource_id == case_id,
            ).delete(synchronize_session=False)
            db.commit()


def test_the_timeline_records_who_linked_a_result(client, seeded) -> None:
    """Every other case event names its actor; a linked result named nobody."""
    case_id = _new_case(client)
    linked = client.post(
        f"/api/cases/{case_id}/link", json={"result_id": seeded["result_mine"]}
    )
    assert linked.status_code == 201, linked.text
    from_pair = _open_pair(client, seeded["job_mine"]).json()["case"]["id"]

    for opened in (case_id, from_pair):
        events = client.get(f"/api/cases/{opened}/timeline").json()
        link_events = [e for e in events if e.get("title") == "Result Linked"]
        assert len(link_events) == 1
        assert link_events[0]["user_id"] == seeded["user"]


def test_analytics_does_not_count_a_low_priority_case_as_medium_risk(
    client, seeded
) -> None:
    """The term chart's "Medium risk" series counts MEDIUM cases, not LOW ones.

    Every priority below HIGH fell into the medium bucket, so a case a professor
    had marked LOW still showed on the chart as a medium-risk case.
    """
    for priority in ("LOW", "MEDIUM", "HIGH"):
        response = client.post(
            "/api/cases", json={"title": f"{priority} case", "priority": priority}
        )
        assert response.status_code == 201, response.text

    terms = client.get("/api/analytics/overview").json()["semester_risk"]
    assert sum(row["high"] for row in terms) == 1
    assert sum(row["medium"] for row in terms) == 1
