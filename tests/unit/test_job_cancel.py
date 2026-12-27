"""Unit tests for job cancellation and the queue overview (real DB rows)."""

import uuid

import pytest
from fastapi.testclient import TestClient

from src.backend.api import server
from src.backend.config.database import SessionLocal
from src.backend.models.database import Job, SimilarityResult, Tenant, User


def _delete_cancel_test_rows() -> None:
    """Remove cancel-test rows so reruns never pollute the workspace listing."""
    with SessionLocal() as db:
        # A run that wrongly completes leaves result rows behind.
        db.query(SimilarityResult).filter(
            SimilarityResult.job_id.like("cancel-%")
        ).delete(synchronize_session=False)
        db.query(Job).filter(Job.id.like("cancel-%")).delete(synchronize_session=False)
        db.query(User).filter(User.email.like("cancel-%@%")).delete(
            synchronize_session=False
        )
        db.query(Tenant).filter(Tenant.name.like("Cancel Workspace %")).delete(
            synchronize_session=False
        )
        db.commit()


@pytest.fixture(autouse=True)
def _isolated_cancel_rows():
    """Each test starts with no cancel-test rows from earlier tests."""
    _delete_cancel_test_rows()
    yield
    _delete_cancel_test_rows()


def _cookie_jar() -> dict[str, str]:
    """Return a valid session cookie accepted by the auth middleware."""
    from datetime import datetime, timedelta, timezone

    from jose import jwt as jose_jwt

    from src.backend.api.server import AUTH_COOKIE_NAME
    from src.backend.config.settings import settings as app_settings

    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": "admin-1", "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    return {AUTH_COOKIE_NAME: token}


def _fake_admin(*args, **kwargs):
    return {"id": "admin-1", "role": "admin"}


def _fake_professor(*args, **kwargs):
    return {"id": "prof-1", "role": "professor"}


def _make_tenant(db, tag: str):
    """Create a tenant + admin user with collision-proof identifiers."""
    tenant = Tenant(
        name=f"Cancel Workspace {tag}",
        api_key_hash=f"test-hash-{uuid.uuid4().hex}",
    )
    db.add(tenant)
    db.flush()
    db.add(
        User(
            tenant_id=tenant.id,
            email=f"cancel-{tag}-{uuid.uuid4().hex[:8]}@example.com",
            full_name="Cancel Admin",
            password_hash="already-hashed",
            role="admin",
            is_active=True,
        )
    )
    db.commit()
    return tenant


def _make_job(db, tenant_id, status: str, tag: str) -> str:
    """Create a job row and return its id."""
    job_id = f"cancel-{tag}-{uuid.uuid4().hex[:8]}"
    db.add(Job(id=job_id, tenant_id=tenant_id, name=f"Cancel job {tag}", status=status))
    db.commit()
    return job_id


class TestCancelJobEndpoint:
    """POST /api/jobs/{id}/cancel behavior."""

    def test_cancel_queued_job(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that a queued job flips to cancelled in the DB."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_admin)
        with SessionLocal() as db:
            tenant = _make_tenant(db, "queued")
            job_id = _make_job(db, tenant.id, "queued", "q1")
        client = TestClient(server.app)
        response = client.post(f"/api/jobs/{job_id}/cancel", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "cancelled"
        with SessionLocal() as db:
            row = db.query(Job).filter(Job.id == job_id).first()
            assert row is not None and row.status == "cancelled"

    def test_cancel_unknown_job_is_404(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that an unknown id returns 404, not 500."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_admin)
        client = TestClient(server.app)
        response = client.post("/api/jobs/does-not-exist/cancel", cookies=_cookie_jar())
        assert response.status_code == 404

    def test_cancel_completed_job_conflicts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that terminal jobs cannot be cancelled."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_admin)
        with SessionLocal() as db:
            tenant = _make_tenant(db, "done")
            job_id = _make_job(db, tenant.id, "completed", "c1")
        client = TestClient(server.app)
        response = client.post(f"/api/jobs/{job_id}/cancel", cookies=_cookie_jar())
        assert response.status_code == 409

    def test_admin_cannot_cancel_another_workspaces_job(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An admin of one workspace gets 404 for another workspace's job, which keeps running."""
        with SessionLocal() as db:
            own = _make_tenant(db, "own")
            other = _make_tenant(db, "other")
            own_tenant_id = str(own.id)
            job_id = _make_job(db, other.id, "queued", "x1")
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "admin-1", "role": "admin", "tenant_id": own_tenant_id},
        )
        client = TestClient(server.app)
        response = client.post(f"/api/jobs/{job_id}/cancel", cookies=_cookie_jar())
        assert response.status_code == 404
        with SessionLocal() as db:
            assert db.query(Job).filter(Job.id == job_id).first().status == "queued"

    def test_cancel_requires_admin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that professors cannot cancel jobs."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_professor)
        client = TestClient(server.app)
        response = client.post("/api/jobs/anything/cancel", cookies=_cookie_jar())
        assert response.status_code == 403


class TestJobQueueEndpoint:
    """GET /api/jobs/queue behavior."""

    def test_queue_overview_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that the overview carries counts, workers and active jobs."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_admin)
        with SessionLocal() as db:
            tenant = _make_tenant(db, "queue")
            mine = {
                _make_job(db, tenant.id, "queued", "qq"),
                _make_job(db, tenant.id, "processing", "qp"),
            }
        client = TestClient(server.app)
        response = client.get("/api/jobs/queue", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        body = response.json()
        assert "db_counts" in body and "workers" in body
        assert "celery_error" in body and "active_jobs" in body
        assert "checked_at" in body
        assert body["db_counts"].get("queued", 0) >= 1
        returned_ids = {job["id"] for job in body["active_jobs"]}
        assert mine <= returned_ids

    def test_queue_lists_only_the_admins_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workspace admin's queue view doesn't name another workspace's analyses."""
        with SessionLocal() as db:
            own = _make_tenant(db, "queue-own")
            other = _make_tenant(db, "queue-other")
            own_tenant_id = str(own.id)
            mine = _make_job(db, own.id, "queued", "qo")
            theirs = _make_job(db, other.id, "queued", "qx")
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "admin-1", "role": "admin", "tenant_id": own_tenant_id},
        )
        client = TestClient(server.app)
        response = client.get("/api/jobs/queue?limit=100", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        returned_ids = {job["id"] for job in response.json()["active_jobs"]}
        assert mine in returned_ids
        assert theirs not in returned_ids

    def test_queue_counts_only_the_admins_workspace(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The status counters beside the list count the same jobs the list shows."""
        with SessionLocal() as db:
            own = _make_tenant(db, "count-own")
            other = _make_tenant(db, "count-other")
            own_tenant_id = str(own.id)
            _make_job(db, own.id, "queued", "co")
            _make_job(db, other.id, "queued", "cx1")
            _make_job(db, other.id, "queued", "cx2")
            _make_job(db, other.id, "failed", "cx3")
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "admin-1", "role": "admin", "tenant_id": own_tenant_id},
        )
        client = TestClient(server.app)
        response = client.get("/api/jobs/queue", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        counts = response.json()["db_counts"]
        assert counts.get("queued", 0) == 1
        assert counts.get("failed", 0) == 0

    def test_queue_reports_every_active_job_beyond_the_list_limit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Kill-all cancels every active job, so the total isn't capped by ``limit``."""
        with SessionLocal() as db:
            own = _make_tenant(db, "total-own")
            own_tenant_id = str(own.id)
            for n in range(3):
                _make_job(db, own.id, "queued", f"t{n}")
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "admin-1", "role": "admin", "tenant_id": own_tenant_id},
        )
        client = TestClient(server.app)
        response = client.get("/api/jobs/queue?limit=1", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        body = response.json()
        assert len(body["active_jobs"]) == 1
        assert body["active_total"] == 3

    def test_queue_requires_admin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that professors cannot view the queue."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_professor)
        client = TestClient(server.app)
        response = client.get("/api/jobs/queue", cookies=_cookie_jar())
        assert response.status_code == 403


class TestCooperativeCancel:
    """Flag checks and stage-guard behavior."""

    def test_job_cancelled_flag(self) -> None:
        """Test that the flag follows the DB row and tolerates ghosts."""
        with SessionLocal() as db:
            tenant = _make_tenant(db, "flag")
            cancelled_id = _make_job(db, tenant.id, "cancelled", "f1")
            queued_id = _make_job(db, tenant.id, "queued", "f2")
        assert server._job_cancelled(cancelled_id) is True
        assert server._job_cancelled(queued_id) is False
        assert server._job_cancelled("ghost-job-id") is False

    def test_stage_change_raises_when_cancelled(self) -> None:
        """Test that a stage transition aborts a cancelled job."""
        with SessionLocal() as db:
            tenant = _make_tenant(db, "stage")
            job_id = _make_job(db, tenant.id, "queued", "s1")
            # Simulate the admin kill landing in the DB first.
            row = db.query(Job).filter(Job.id == job_id).first()
            assert row is not None
            row.status = "cancelled"
            db.commit()
        server._jobs[job_id] = {"id": job_id, "progress": {"stage": "queued"}}
        try:
            with pytest.raises(server._JobCancelled):
                server._set_job_progress(job_id, "reading_submissions")
            # Same-stage ticks never consult the flag.
            server._set_job_progress(job_id, "queued")
        finally:
            server._jobs.pop(job_id, None)

    def test_stage_change_proceeds_when_live(self) -> None:
        """Test that uncancelled jobs pass the guard untouched."""
        with SessionLocal() as db:
            tenant = _make_tenant(db, "live")
            job_id = _make_job(db, tenant.id, "queued", "s2")
        server._jobs[job_id] = {"id": job_id, "progress": {"stage": "queued"}}
        try:
            server._set_job_progress(job_id, "reading_submissions")
            assert server._jobs[job_id]["progress"]["stage"] == "reading_submissions"
        finally:
            server._jobs.pop(job_id, None)

    def test_background_wrapper_keeps_cancelled(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that a cancelled pipeline never becomes failed."""
        job_id = "cancel-bg-test"

        async def boom(*args, **kwargs):
            raise server._JobCancelled(job_id)

        monkeypatch.setattr(server, "_run_analysis", boom)
        server._jobs[job_id] = {"id": job_id, "status": "cancelled"}
        try:
            server._run_analysis_background(job_id, ".")
            assert server._jobs[job_id]["status"] == "cancelled"
        finally:
            server._jobs.pop(job_id, None)


class TestCancelAllJobsEndpoint:
    """POST /api/jobs/cancel-all behavior."""

    def test_cancels_active_leaves_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Test that active jobs cancel while terminal rows are untouched."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_admin)
        with SessionLocal() as db:
            tenant = _make_tenant(db, "bulk")
            mine_active = {
                _make_job(db, tenant.id, "queued", "bq"),
                _make_job(db, tenant.id, "processing", "bp"),
            }
            mine_done = _make_job(db, tenant.id, "completed", "bd")
            mine_failed = _make_job(db, tenant.id, "failed", "bf")
        client = TestClient(server.app)
        response = client.post("/api/jobs/cancel-all", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        body = response.json()
        assert mine_active <= set(body["cancelled"])
        with SessionLocal() as db:
            statuses = {
                row.id: row.status
                for row in db.query(Job)
                .filter(Job.id.in_(list(mine_active) + [mine_done, mine_failed]))
                .all()
            }
        assert all(statuses[job_id] == "cancelled" for job_id in mine_active)
        assert statuses[mine_done] == "completed"
        assert statuses[mine_failed] == "failed"

    def test_cancel_all_leaves_another_workspaces_jobs_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workspace admin's cancel-all stops their own jobs, not another workspace's."""
        with SessionLocal() as db:
            own = _make_tenant(db, "bulk-own")
            other = _make_tenant(db, "bulk-other")
            own_tenant_id = str(own.id)
            mine = _make_job(db, own.id, "queued", "bo")
            theirs = _make_job(db, other.id, "processing", "bx")
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "admin-1", "role": "admin", "tenant_id": own_tenant_id},
        )
        client = TestClient(server.app)
        response = client.post("/api/jobs/cancel-all", cookies=_cookie_jar())
        assert response.status_code == 200, response.text
        assert mine in response.json()["cancelled"]
        assert theirs not in response.json()["cancelled"]
        with SessionLocal() as db:
            assert db.query(Job).filter(Job.id == mine).first().status == "cancelled"
            assert db.query(Job).filter(Job.id == theirs).first().status == "processing"

    def test_cancel_all_requires_admin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Test that professors cannot bulk-cancel jobs."""
        monkeypatch.setattr(server, "_authenticate_request", _fake_professor)
        client = TestClient(server.app)
        response = client.post("/api/jobs/cancel-all", cookies=_cookie_jar())
        assert response.status_code == 403


class TestCancelDuringRun:
    """A cancel that lands before or during a run is what the job shows."""

    @staticmethod
    def _run(monkeypatch, tmp_path, cancel_while_reading: bool) -> tuple[str, str]:
        monkeypatch.setattr(server, "REPORTS_DIR", tmp_path / "reports")
        upload = tmp_path / "upload"
        upload.mkdir()
        (upload / "first.py").write_text("def f(x):\n    return x + 1\n")
        (upload / "second.py").write_text("def g(y):\n    return y * 2\n")
        with SessionLocal() as db:
            tenant = _make_tenant(db, "run")
            tenant_id = str(tenant.id)
            job_id = _make_job(
                db, tenant.id, "queued" if cancel_while_reading else "cancelled", "run"
            )
        if cancel_while_reading:
            read = server._read_files_from_dir

            def read_then_cancel(*args, **kwargs):
                files = read(*args, **kwargs)
                # The admin presses Cancel while the upload is being read.
                server._update_job_status_in_db(job_id, "cancelled", "Cancelled by admin")
                server._jobs[job_id]["status"] = "cancelled"
                return files

            monkeypatch.setattr(server, "_read_files_from_dir", read_then_cancel)
        try:
            server._run_analysis_background(
                job_id, upload, "C", "A", None, "", 0.5,
                {"id": None, "tenant_id": tenant_id},
            )
            with SessionLocal() as db:
                db_status = db.query(Job.status).filter(Job.id == job_id).scalar()
            return server._get_job(job_id)["status"], db_status
        finally:
            server._jobs.pop(job_id, None)

    def test_a_job_cancelled_while_queued_shows_cancelled(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """It read "processing" forever: the run rebuilt the job and stopped."""
        assert self._run(monkeypatch, tmp_path, False) == ("cancelled", "cancelled")

    def test_a_cancel_while_reading_the_upload_is_kept(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        """The "analyzing" write overwrote the cancel and the job completed."""
        assert self._run(monkeypatch, tmp_path, True) == ("cancelled", "cancelled")


class TestDatabaseErrorDuringRun:
    """A database error before the run completes ends the job, not an endless spinner."""

    def test_a_database_error_before_completion_marks_the_job_failed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        from sqlalchemy.exc import OperationalError

        monkeypatch.setattr(server, "REPORTS_DIR", tmp_path / "reports")
        upload = tmp_path / "upload"
        upload.mkdir()
        (upload / "first.py").write_text("def f(x):\n    return x + 1\n")
        (upload / "second.py").write_text("def g(y):\n    return y * 2\n")
        with SessionLocal() as db:
            tenant = _make_tenant(db, "dberr")
            tenant_id = str(tenant.id)
            job_id = _make_job(db, tenant.id, "queued", "dberr")
        real_update = server._update_job_status_in_db

        def flaky_update(jid, status, error_message=None):
            if status == "analyzing":
                # The remote database drops the connection at the first write.
                raise OperationalError("UPDATE jobs", {}, Exception("connection reset"))
            return real_update(jid, status, error_message)

        monkeypatch.setattr(server, "_update_job_status_in_db", flaky_update)
        try:
            server._run_analysis_background(
                job_id, upload, "C", "A", None, "", 0.5,
                {"id": None, "tenant_id": tenant_id},
            )
            job = server._get_job(job_id)
            assert job["status"] == "failed"
            assert "connection reset" not in (job.get("error") or "")
            with SessionLocal() as db:
                assert db.query(Job.status).filter(Job.id == job_id).scalar() == "failed"
        finally:
            server._jobs.pop(job_id, None)


class TestJobRowTimesAreUtc:
    """Job-row times are written as the instant they happened, whatever the host's zone."""

    @pytest.fixture
    def toronto_host(self, monkeypatch: pytest.MonkeyPatch):
        import time

        monkeypatch.setenv("TZ", "America/Toronto")
        time.tzset()
        yield
        monkeypatch.undo()
        time.tzset()

    @staticmethod
    def _seconds_from_db_now(column) -> float:
        from sqlalchemy import func as sa_func

        with SessionLocal() as db:
            value, db_now = db.query(column, sa_func.now()).filter(
                Job.id.like("cancel-%")
            ).one()
        return abs((db_now - value).total_seconds())

    def test_status_timestamps_are_not_shifted_by_the_host_zone(
        self, toronto_host
    ) -> None:
        """A naive local time was read as UTC: completed_at landed hours early."""
        with SessionLocal() as db:
            tenant = _make_tenant(db, "utc-status")
            job_id = _make_job(db, tenant.id, "processing", "utc-status")
        server._update_job_status_in_db(job_id, "completed")
        assert self._seconds_from_db_now(Job.completed_at) < 600

    def test_ai_detector_row_created_at_is_not_shifted(self, toronto_host) -> None:
        """The queue watchdog read a new job's age as the host's UTC offset."""
        with SessionLocal() as db:
            tenant = _make_tenant(db, "utc-ai")
            tenant_id = str(tenant.id)
        job_id = f"cancel-utc-ai-{uuid.uuid4().hex[:8]}"
        server._ensure_job_row_for_ai_detector(job_id, {"tenant_id": tenant_id}, 1)
        assert self._seconds_from_db_now(Job.created_at) < 600

    def test_worker_start_failure_failed_at_is_not_shifted(self, toronto_host) -> None:
        """A worker that cannot load the server stamped failed_at in host time."""
        from src.backend.workers.analysis_tasks import _mark_failed_without_server

        with SessionLocal() as db:
            tenant = _make_tenant(db, "utc-worker")
            job_id = _make_job(db, tenant.id, "queued", "utc-worker")
        _mark_failed_without_server(job_id)
        assert self._seconds_from_db_now(Job.failed_at) < 600

    def test_report_record_generated_at_is_not_shifted(self, toronto_host) -> None:
        """The job's report list showed each report as generated hours earlier."""
        from sqlalchemy import func as sa_func

        from src.backend.models.database import Report

        with SessionLocal() as db:
            tenant = _make_tenant(db, "utc-report")
            tenant_id = str(tenant.id)
            job_id = _make_job(db, tenant.id, "completed", "utc-report")
        try:
            server._persist_report_record(
                job_id, "originality", "pdf", "/nonexistent/report.pdf", tenant_id
            )
            with SessionLocal() as db:
                value, db_now = db.query(
                    Report.generated_at, sa_func.now()
                ).filter(Report.job_id == job_id).one()
            assert abs((db_now - value).total_seconds()) < 600
        finally:
            with SessionLocal() as db:
                db.query(Report).filter(Report.job_id == job_id).delete(
                    synchronize_session=False
                )
                db.commit()
