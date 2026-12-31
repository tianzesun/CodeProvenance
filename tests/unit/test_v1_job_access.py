"""The v1 job API applies per-person access to dashboard sessions."""

import types
import uuid

import pytest
from fastapi import HTTPException

from src.backend.api import server
from src.backend.api.routes import analyze
from src.backend.application.services import sharing

JOB_ID = uuid.uuid4()
OWNER = {"id": str(uuid.uuid4()), "role": "professor", "tenant_id": "t1"}
COLLEAGUE = {"id": str(uuid.uuid4()), "role": "professor", "tenant_id": "t1"}
API_KEY = {"id": "", "role": "api", "tenant_id": "t1"}


def _request(user):
    return types.SimpleNamespace(state=types.SimpleNamespace(user=user, tenant_id="t1"))


@pytest.fixture
def owned_job(monkeypatch):
    """A job in workspace t1 owned by OWNER, shared with nobody."""
    shared: set[str] = set()
    monkeypatch.setattr(
        server, "_get_job", lambda job_id: {"id": job_id, "owner_user_id": OWNER["id"]}
    )
    monkeypatch.setattr(
        sharing,
        "access_scope",
        lambda db, user: sharing.AccessScope(
            user_id=user["id"],
            tenant_id="t1",
            organization_id="org-1",
            is_admin=False,
            shared_job_ids=frozenset(shared),
        ),
    )
    return shared


def test_the_owner_keeps_access(owned_job) -> None:
    analyze._require_session_job_access(_request(OWNER), JOB_ID)


def test_a_colleague_in_the_same_workspace_gets_404(owned_job) -> None:
    with pytest.raises(HTTPException) as exc:
        analyze._require_session_job_access(_request(COLLEAGUE), JOB_ID)
    assert exc.value.status_code == 404


def test_sharing_the_job_lets_the_colleague_in(owned_job) -> None:
    owned_job.add(str(JOB_ID))
    analyze._require_session_job_access(_request(COLLEAGUE), JOB_ID)


def test_api_keys_keep_workspace_scope(owned_job) -> None:
    analyze._require_session_job_access(_request(API_KEY), JOB_ID)
    analyze._require_session_job_access(_request(None), JOB_ID)


@pytest.mark.parametrize(
    ("endpoint", "kwargs"),
    [
        (analyze.get_job_status, {"include_results": False}),
        (analyze.get_job_results, {"threshold": None, "limit": 10, "offset": 0}),
        (analyze.get_job_report, {"report_format": "json"}),
    ],
)
def test_every_v1_job_endpoint_applies_the_rule(
    owned_job, monkeypatch, endpoint, kwargs
) -> None:
    monkeypatch.setattr(analyze, "get_current_tenant", lambda request: "t1")
    monkeypatch.setattr(analyze, "set_tenant_context", lambda db, tenant_id: None)
    monkeypatch.setattr(
        analyze.JobService,
        "get_job_by_id",
        staticmethod(lambda db, job_id, tenant_id: object()),
    )

    with pytest.raises(HTTPException) as exc:
        endpoint(JOB_ID, _request(COLLEAGUE), db=None, **kwargs)
    assert exc.value.status_code == 404


def _analyze(monkeypatch, user, assignment_id):
    """Call POST /api/v1/analyze up to job creation; return the assignment it used."""
    monkeypatch.setattr(analyze, "get_current_tenant", lambda request: "t1")
    monkeypatch.setattr(analyze.rate_limiter, "check_rate_limit", lambda *a: None)
    monkeypatch.setattr(analyze, "set_tenant_context", lambda db, tenant_id: None)
    created: list[object] = []

    class Stop(Exception):
        pass

    def create_job(**kwargs):
        created.append(kwargs.get("assignment_id"))
        raise Stop

    monkeypatch.setattr(analyze.JobService, "create_job", staticmethod(create_job))
    body = {
        "submissions": [
            {"name": "a.py", "content": "print(1)"},
            {"name": "b.py", "content": "print(2)"},
        ],
        "assignment_id": assignment_id,
    }
    try:
        analyze.analyze_submissions(_request(user), body, db=None)
    except Stop:
        return created[0]
    raise AssertionError("no job was created")


def test_a_signed_in_person_cannot_file_under_a_course_they_cannot_read(
    monkeypatch,
) -> None:
    """Same rule as the dashboard upload (``_assignment_access_error``)."""
    monkeypatch.setattr(
        server.academic_access, "course_id_for_assignment", lambda db, aid: "course-1"
    )
    monkeypatch.setattr(
        server.academic_access, "can_read_course", lambda db, user, cid: False
    )
    with pytest.raises(HTTPException) as exc:
        _analyze(monkeypatch, COLLEAGUE, str(uuid.uuid4()))
    assert exc.value.status_code == 403

    monkeypatch.setattr(
        server.academic_access, "can_read_course", lambda db, user, cid: True
    )
    allowed = str(uuid.uuid4())
    assert _analyze(monkeypatch, OWNER, allowed) == allowed


@pytest.mark.parametrize("user", [OWNER, API_KEY])
@pytest.mark.parametrize("assignment_id", ["not-an-id", 42, str(uuid.uuid4())])
def test_a_malformed_or_unknown_assignment_is_refused(
    monkeypatch, user, assignment_id
) -> None:
    """It reached the jobs table and failed there, a 500 after validation."""
    monkeypatch.setattr(
        server.academic_access, "course_id_for_assignment", lambda db, aid: None
    )
    with pytest.raises(HTTPException) as exc:
        _analyze(monkeypatch, user, assignment_id)
    # A signed-in person gets the dashboard upload's 403 for an unknown assignment.
    unknown_for_person = user is OWNER and isinstance(assignment_id, str) and (
        assignment_id != "not-an-id"
    )
    assert exc.value.status_code == (403 if unknown_for_person else 400)


def test_no_assignment_is_still_fine(monkeypatch) -> None:
    assert _analyze(monkeypatch, API_KEY, None) is None


def _dispatched_user(monkeypatch, tmp_path, user):
    """Run POST /api/v1/analyze to dispatch; return the user handed to the run."""
    from src.backend.workers import dispatch

    monkeypatch.setattr(analyze, "get_current_tenant", lambda request: "t1")
    monkeypatch.setattr(analyze.rate_limiter, "check_rate_limit", lambda *a: None)
    monkeypatch.setattr(analyze, "set_tenant_context", lambda db, tenant_id: None)
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(
        analyze.JobService,
        "create_job",
        staticmethod(lambda **kwargs: types.SimpleNamespace(id=JOB_ID)),
    )
    monkeypatch.setattr(
        analyze.SubmissionService,
        "create_submission",
        staticmethod(lambda **kwargs: types.SimpleNamespace(id=uuid.uuid4())),
    )
    seen: list[object] = []
    monkeypatch.setattr(
        dispatch, "dispatch_analysis", lambda **kwargs: seen.append(kwargs["current_user"])
    )
    body = {
        "submissions": [
            {"name": "a.py", "content": "print(1)"},
            {"name": "b.py", "content": "print(2)"},
        ]
    }
    analyze.analyze_submissions(_request(user), body, db=None)
    return seen[0]


def test_a_signed_in_person_owns_the_job_they_submit(monkeypatch, tmp_path) -> None:
    """The run had no user, so the job had no owner and its submitter got 404."""
    dispatched = _dispatched_user(monkeypatch, tmp_path, OWNER)
    assert dispatched is not None and dispatched["id"] == OWNER["id"]
    job = {"id": str(JOB_ID), "owner_user_id": dispatched["id"]}
    assert server._job_is_accessible(job, OWNER)


def test_an_api_key_job_still_has_no_person_owner(monkeypatch, tmp_path) -> None:
    assert _dispatched_user(monkeypatch, tmp_path, API_KEY) is None


def test_results_name_each_pair_by_its_submissions(monkeypatch) -> None:
    """Result rows hold the compared file names, which must resolve to submissions.

    The results were looked up as if they held ``submissions.id``, so every pair
    of every API job came back as "Unknown" vs "Unknown". Two clients sending
    ``main.py`` are stored as ``main.py`` and ``main_2.py``; a name the client sent
    without an extension is stored with ``.py``.
    """
    monkeypatch.setattr(analyze, "get_current_tenant", lambda request: "t1")
    monkeypatch.setattr(analyze, "set_tenant_context", lambda db, tenant_id: None)
    monkeypatch.setattr(
        analyze.JobService,
        "get_job_by_id",
        staticmethod(lambda db, job_id, tenant_id: types.SimpleNamespace(status="completed")),
    )
    first, second, third = (str(uuid.uuid4()) for _ in range(3))
    prefix = f"{JOB_ID}/submissions"
    rows = [
        (first, "main.py", [f"{prefix}/main.py"]),
        (second, "main.py", [f"{prefix}/main_2.py"]),
        (third, "lab3", [f"{prefix}/lab3.py"]),
    ]

    def result(a: str, b: str) -> types.SimpleNamespace:
        return types.SimpleNamespace(
            id=uuid.uuid4(),
            submission_a_id=a,
            submission_b_id=b,
            similarity_score=0.9,
            confidence_lower=None,
            confidence_upper=None,
            matching_blocks=[],
        )

    stored = [result("lab3.py", "main_2.py"), result("main.py", "main_2.py"), result("x.py", first)]
    monkeypatch.setattr(
        analyze.SimilarityResultService,
        "get_results_by_job",
        staticmethod(lambda db, job_id, threshold, limit, offset: stored),
    )
    db = types.SimpleNamespace(
        execute=lambda query: types.SimpleNamespace(all=lambda: rows)
    )

    out = analyze.get_job_results(
        JOB_ID, _request(API_KEY), threshold=None, limit=10, offset=0, db=db
    )

    assert [(r["submission_a"], r["submission_b"]) for r in out] == [
        ({"id": third, "name": "lab3"}, {"id": second, "name": "main.py"}),
        ({"id": first, "name": "main.py"}, {"id": second, "name": "main.py"}),
        # An unmatched name is shown as stored; a stored id still resolves.
        ({"id": "x.py", "name": "x.py"}, {"id": first, "name": "main.py"}),
    ]
