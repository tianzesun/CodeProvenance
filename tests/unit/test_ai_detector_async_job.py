"""Unit tests for the async AI-detection job and the code-LM cache."""

import pytest

from src.backend.api import server
from src.backend.engines.ai import orchestrator as orchestrator_module
from src.backend.engines.ai.perplexity import (
    PerplexityScorer,
    _TRANSFORMER_CACHE,
    _load_cached_transformer,
)


class TestTransformerCache:
    """Loaded code LMs are cached process-wide and shared across scorers."""

    def test_cache_hit_returns_same_objects_without_reload(self) -> None:
        sentinel_tokenizer = object()
        sentinel_model = object()
        _TRANSFORMER_CACHE["cache/test-model"] = (sentinel_tokenizer, sentinel_model)
        try:
            loaded = _load_cached_transformer("cache/test-model")
            assert loaded == (sentinel_tokenizer, sentinel_model)
        finally:
            del _TRANSFORMER_CACHE["cache/test-model"]

    def test_scorers_share_the_cached_model(self) -> None:
        sentinel_tokenizer = object()
        sentinel_model = object()
        _TRANSFORMER_CACHE["cache/test-model"] = (sentinel_tokenizer, sentinel_model)
        try:
            first = PerplexityScorer(model_path="cache/test-model")
            second = PerplexityScorer(model_path="cache/test-model")
            assert first._transformer_available
            assert second._transformer_available
            assert first._huggingface is sentinel_model
            assert second._huggingface is sentinel_model
            assert first._tokenizer is sentinel_tokenizer
        finally:
            del _TRANSFORMER_CACHE["cache/test-model"]


class TestFinalizeAIDetectionJob:
    """The background finalizer drives the ai_detector job lifecycle."""

    def _seed_job(self, job_id: str) -> None:
        server._jobs[job_id] = {
            "id": job_id,
            "job_type": "ai_detector",
            "status": "processing",
            "summary": {
                "total_files": 1,
                "flagged_files": 0,
                "highest_ai_probability": 0.0,
                "average_ai_probability": 0.0,
            },
        }

    def test_completed_job_populates_summary_and_ai_detection(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(server, "_persist_job", lambda job_id: None)
        monkeypatch.setattr(
            server, "_persist_ai_detection_results", lambda job_id, summary: None
        )
        monkeypatch.setattr(
            server,
            "_build_ai_detection_summary",
            lambda submissions: {
                "flagged_count": 1,
                "highest_score": 0.9,
                "average_score": 0.6,
            },
        )
        self._seed_job("job-ok")
        try:
            server._finalize_ai_detection_job("job-ok", {"student.py": "x = 1\n" * 30})
            job = server._jobs["job-ok"]
            assert job["status"] == "completed"
            assert job["summary"]["flagged_files"] == 1
            assert job["summary"]["highest_ai_probability"] == 0.9
            assert job["ai_detection"]["average_score"] == 0.6
        finally:
            server._jobs.pop("job-ok", None)

    def test_failure_marks_job_failed(self, monkeypatch) -> None:
        monkeypatch.setattr(server, "_persist_job", lambda job_id: None)

        def boom(submissions):
            raise RuntimeError("model exploded")

        monkeypatch.setattr(server, "_build_ai_detection_summary", boom)
        self._seed_job("job-bad")
        try:
            server._finalize_ai_detection_job("job-bad", {"student.py": "x = 1\n" * 30})
            assert server._jobs["job-bad"]["status"] == "failed"
        finally:
            server._jobs.pop("job-bad", None)


class TestFinalizeUpdatesTheJobRow:
    """A run filed under an assignment has a ``jobs`` row; it must leave "processing"."""

    def _seed(self, monkeypatch, tag: str) -> tuple[str, str]:
        import uuid

        from src.backend.config.database import SessionLocal
        from src.backend.models.database import Job, Tenant

        monkeypatch.setattr(server, "_persist_job", lambda job_id: None)
        monkeypatch.setattr(
            server, "_persist_ai_detection_results", lambda job_id, summary: None
        )
        job_id = f"aifin-{tag}-{uuid.uuid4().hex[:8]}"
        with SessionLocal() as db:
            tenant = Tenant(
                name=f"AI Finalize Workspace {tag}",
                api_key_hash=f"test-hash-{uuid.uuid4().hex}",
            )
            db.add(tenant)
            db.flush()
            tenant_id = str(tenant.id)
            # As /api/ai-detect writes it for an assignment-scoped upload.
            db.add(Job(id=job_id, tenant_id=tenant_id, name="A1", status="processing"))
            db.commit()
        server._jobs[job_id] = {
            "id": job_id,
            "job_type": "ai_detector",
            "status": "processing",
            "tenant_id": tenant_id,
            "summary": {},
        }
        return job_id, tenant_id

    def _cleanup(self, job_id: str, tenant_id: str) -> None:
        from src.backend.config.database import SessionLocal
        from src.backend.models.database import Job, Tenant

        server._jobs.pop(job_id, None)
        with SessionLocal() as db:
            db.query(Job).filter(Job.id == job_id).delete(synchronize_session=False)
            db.query(Tenant).filter(Tenant.id == tenant_id).delete(
                synchronize_session=False
            )
            db.commit()

    def _db_job(self, job_id: str):
        from src.backend.config.database import SessionLocal
        from src.backend.models.database import Job

        with SessionLocal() as db:
            return db.query(Job).filter(Job.id == job_id).first()

    def test_completed_run_marks_the_row_completed(self, monkeypatch) -> None:
        job_id, tenant_id = self._seed(monkeypatch, "ok")
        monkeypatch.setattr(
            server,
            "_build_ai_detection_summary",
            lambda submissions: {"flagged_count": 0, "highest_score": 0.1, "average_score": 0.1},
        )
        try:
            server._finalize_ai_detection_job(job_id, {"a.py": "x = 1\n" * 30})
            row = self._db_job(job_id)
            assert row.status == "completed"
            assert row.completed_at is not None
        finally:
            self._cleanup(job_id, tenant_id)

    def test_failed_run_marks_the_row_failed(self, monkeypatch) -> None:
        job_id, tenant_id = self._seed(monkeypatch, "bad")

        def boom(submissions):
            raise RuntimeError("model exploded")

        monkeypatch.setattr(server, "_build_ai_detection_summary", boom)
        try:
            server._finalize_ai_detection_job(job_id, {"a.py": "x = 1\n" * 30})
            row = self._db_job(job_id)
            assert row.status == "failed"
            # The row carries a generic message, not the exception text.
            assert "exploded" not in (row.error_message or "")
        finally:
            self._cleanup(job_id, tenant_id)


class TestAIDetectionSummaryFailures:
    """Files the detector could not score must not count as real low scores."""

    # 20 lines: at or above the orchestrator's minimum scoring length.
    GOOD_CODE = "def add(a, b):\n    return a + b\n" * 10

    def _patch_orchestrator(self, monkeypatch) -> None:
        real_cls = orchestrator_module.AIDetectionOrchestrator

        class FlakyOrchestrator(real_cls):
            def analyze(self, code, language="python"):
                if "RAISE" in code:
                    raise RuntimeError("secret internal detail")
                if "SWALLOWED" in code:
                    return {"ai_probability": 0.0, "error": "legacy engine failed"}
                return super().analyze(code, language=language)

        monkeypatch.setattr(
            orchestrator_module, "AIDetectionOrchestrator", FlakyOrchestrator
        )

    def test_failed_files_are_excluded_from_batch_statistics(self, monkeypatch) -> None:
        self._patch_orchestrator(monkeypatch)
        summary = server._build_ai_detection_summary(
            {
                "good.py": self.GOOD_CODE,
                "raised.py": "RAISE",
                "swallowed.py": "SWALLOWED",
            }
        )

        good = next(e for e in summary["submissions"] if e["name"] == "good.py")
        assert summary["total_files"] == 3
        assert summary["failed_files"] == 2
        assert sum(summary["distribution"].values()) == 1
        assert summary["average_score"] == good["ai_probability"]

    def test_failed_entries_do_not_leak_exception_text(self, monkeypatch) -> None:
        self._patch_orchestrator(monkeypatch)
        summary = server._build_ai_detection_summary(
            {"good.py": self.GOOD_CODE, "raised.py": "RAISE"}
        )

        failed = next(e for e in summary["submissions"] if e["name"] == "raised.py")
        assert failed["status"] == "Not scored"
        assert "secret internal detail" not in str(failed)

    def test_every_file_failing_raises(self, monkeypatch) -> None:
        self._patch_orchestrator(monkeypatch)
        with pytest.raises(ValueError, match="every submitted file"):
            server._build_ai_detection_summary({"a.py": "RAISE", "b.py": "SWALLOWED"})

    def test_orchestrator_init_failure_raises_instead_of_crashing(
        self, monkeypatch
    ) -> None:
        def broken_init(self):
            raise RuntimeError("cannot load")

        monkeypatch.setattr(
            orchestrator_module.AIDetectionOrchestrator, "__init__", broken_init
        )
        # Used to hit UnboundLocalError on calibration_info.
        with pytest.raises(ValueError, match="every submitted file"):
            server._build_ai_detection_summary({"a.py": self.GOOD_CODE})


class TestAssignmentResolution:
    """POST /api/ai-detect with assignment_id resolves course via organization_id.

    Regression: the endpoint compared course.tenant_id (nonexistent) against
    current_user["tenant_id"], crashing with AttributeError for every
    authenticated user who selected an assignment.
    """

    def _cookie_jar(self, user_id: str) -> dict[str, str]:
        from datetime import datetime, timedelta, timezone

        from jose import jwt as jose_jwt

        from src.backend.api.server import AUTH_COOKIE_NAME
        from src.backend.config.settings import settings as app_settings

        now = datetime.now(timezone.utc)
        token = jose_jwt.encode(
            {"sub": user_id, "exp": now + timedelta(minutes=30), "iat": now},
            app_settings.auth_jwt_secret or "unit-test-secret",
            algorithm="HS256",
        )
        return {AUTH_COOKIE_NAME: token}

    def _seed_org_course_assignment(self, org_suffix: str):
        """Create org + course + assignment + user with matching organization_id."""
        import uuid as uuid_mod

        from src.backend.config.database import SessionLocal
        from src.backend.models.database import (
            Assignment,
            Course,
            CourseInstructor,
            Organization,
            User,
        )

        with SessionLocal() as db:
            # Idempotent: clears any row this tag leaked in a previous run
            # (older pattern bugs left user rows behind that would otherwise
            # violate users_email_key on the next insert).
            db.query(Assignment).filter(
                Assignment.name.like(f"AI-Det Assignment {org_suffix}%")
            ).delete(synchronize_session=False)
            db.query(Course).filter(
                Course.name.like(f"AI-Det Course {org_suffix}%")
            ).delete(synchronize_session=False)
            db.query(User).filter(User.email.like(f"ai-detect-{org_suffix}@%")).delete(
                synchronize_session=False
            )
            db.query(Organization).filter(
                Organization.name.like(f"AI-Det Org {org_suffix}%")
            ).delete(synchronize_session=False)
            db.commit()

        org_id = str(uuid_mod.uuid4())
        course_id = str(uuid_mod.uuid4())
        assignment_id = str(uuid_mod.uuid4())
        user_id = str(uuid_mod.uuid4())

        with SessionLocal() as db:
            db.add(Organization(id=org_id, name=f"AI-Det Org {org_suffix}"))
            db.add(
                Course(
                    id=course_id,
                    organization_id=org_id,
                    name=f"AI-Det Course {org_suffix}",
                )
            )
            db.add(
                Assignment(
                    id=assignment_id,
                    course_id=course_id,
                    name=f"AI-Det Assignment {org_suffix}",
                )
            )
            db.add(
                User(
                    id=user_id,
                    organization_id=org_id,
                    email=f"ai-detect-{org_suffix}@example.com",
                    full_name=f"AI Det {org_suffix}",
                    password_hash="x",
                    role="professor",
                    is_active=True,
                )
            )
            db.flush()
            # The professor teaches the course, which is what grants access.
            db.add(CourseInstructor(course_id=course_id, user_id=user_id))
            db.commit()
        return org_id, course_id, assignment_id, user_id

    def _cleanup(self, org_suffix: str) -> None:
        from src.backend.config.database import SessionLocal
        from src.backend.models.database import (
            Assignment,
            Course,
            Organization,
            User,
        )

        with SessionLocal() as db:
            db.query(Assignment).filter(
                Assignment.name.like(f"AI-Det Assignment {org_suffix}%")
            ).delete(synchronize_session=False)
            db.query(Course).filter(
                Course.name.like(f"AI-Det Course {org_suffix}%")
            ).delete(synchronize_session=False)
            db.query(User).filter(User.email.like(f"ai-detect-{org_suffix}@%")).delete(
                synchronize_session=False
            )
            db.query(Organization).filter(
                Organization.name.like(f"AI-Det Org {org_suffix}%")
            ).delete(synchronize_session=False)
            db.commit()

    def test_same_org_assignment_resolves_without_error(self, monkeypatch) -> None:
        """A user in the same org as the course gets a 200, not an AttributeError."""
        from fastapi.testclient import TestClient

        tag = "same-org"
        org_id, course_id, assignment_id, user_id = self._seed_org_course_assignment(
            tag
        )
        try:

            def fake_auth(*args, **kwargs):
                return {
                    "id": user_id,
                    "role": "professor",
                    "tenant_id": None,
                    "organization_id": org_id,
                }

            monkeypatch.setattr(server, "_authenticate_request", fake_auth)
            monkeypatch.setattr(server, "_finalize_ai_detection_job", lambda *a: None)

            client = TestClient(server.app)
            resp = client.post(
                "/api/ai-detect",
                data={"assignment_id": assignment_id},
                files=[
                    (
                        "files",
                        (
                            "test.py",
                            b"print('hello world this is long enough')\n",
                            "text/x-python",
                        ),
                    )
                ],
                cookies=self._cookie_jar(user_id),
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert "job_id" in body
            server._jobs.pop(body["job_id"], None)
        finally:
            self._cleanup(tag)

    def test_cross_org_assignment_returns_403(self, monkeypatch) -> None:
        """A user in a different org than the course gets 403, not a crash."""
        from fastapi.testclient import TestClient

        tag_a, tag_b = "org-a", "org-b"
        org_a, _, assignment_id, _ = self._seed_org_course_assignment(tag_a)
        org_b, _, _, user_b_id = self._seed_org_course_assignment(tag_b)
        try:

            def fake_auth(*args, **kwargs):
                return {
                    "id": user_b_id,
                    "role": "professor",
                    "tenant_id": None,
                    "organization_id": org_b,
                }

            monkeypatch.setattr(server, "_authenticate_request", fake_auth)

            client = TestClient(server.app)
            resp = client.post(
                "/api/ai-detect",
                data={"assignment_id": assignment_id},
                files=[
                    (
                        "files",
                        (
                            "test.py",
                            b"print('hello world this is long enough')\n",
                            "text/x-python",
                        ),
                    )
                ],
                cookies=self._cookie_jar(user_b_id),
            )
            assert resp.status_code == 403, resp.text
        finally:
            self._cleanup(tag_a)
            self._cleanup(tag_b)

    def test_same_org_professor_not_teaching_the_course_gets_403(
        self, monkeypatch
    ) -> None:
        """Sharing an organization is not access: the course must be theirs."""
        from fastapi.testclient import TestClient

        from src.backend.config.database import SessionLocal
        from src.backend.models.database import CourseInstructor

        tag = "same-org-not-teaching"
        org_id, course_id, assignment_id, user_id = self._seed_org_course_assignment(
            tag
        )
        with SessionLocal() as db:
            db.query(CourseInstructor).filter(
                CourseInstructor.course_id == course_id
            ).delete(synchronize_session=False)
            db.commit()
        try:
            monkeypatch.setattr(
                server,
                "_authenticate_request",
                lambda *a, **k: {
                    "id": user_id,
                    "role": "professor",
                    "tenant_id": None,
                    "organization_id": org_id,
                },
            )
            resp = TestClient(server.app).post(
                "/api/ai-detect",
                data={"assignment_id": assignment_id},
                files=[
                    ("files", ("t.py", b"print('long enough text')\n", "text/x-python"))
                ],
                cookies=self._cookie_jar(user_id),
            )
            assert resp.status_code == 403, resp.text
        finally:
            self._cleanup(tag)

    def test_upload_without_code_files_leaves_no_job_row(self, monkeypatch) -> None:
        """A rejected upload must not leave a "processing" analysis behind.

        With an assignment chosen, the jobs row was written before the files
        were checked, so an upload with no code files returned 400 but left a
        row that stayed "processing" forever.
        """
        import uuid as uuid_mod

        from fastapi.testclient import TestClient

        from src.backend.config.database import SessionLocal
        from src.backend.models.database import Job, Tenant

        tag = "no-code-files"
        org_id, _course_id, assignment_id, user_id = self._seed_org_course_assignment(
            tag
        )
        tenant_id = str(uuid_mod.uuid4())
        with SessionLocal() as db:
            db.add(
                Tenant(
                    id=tenant_id,
                    name="AI-Det Tenant no-code",
                    api_key_hash=f"ai-det-{tenant_id}",
                )
            )
            db.commit()
        try:
            monkeypatch.setattr(
                server,
                "_authenticate_request",
                lambda *a, **k: {
                    "id": user_id,
                    "role": "professor",
                    "tenant_id": tenant_id,
                    "organization_id": org_id,
                },
            )
            monkeypatch.setattr(server, "_finalize_ai_detection_job", lambda *a: None)
            resp = TestClient(server.app).post(
                "/api/ai-detect",
                data={"assignment_id": assignment_id},
                files=[("files", ("notes.txt", b"not a code file at all", "text/plain"))],
                cookies=self._cookie_jar(user_id),
            )
            assert resp.status_code == 400, resp.text
            with SessionLocal() as db:
                left = db.query(Job).filter(Job.tenant_id == tenant_id).count()
            assert left == 0

            # A valid upload still records the row, linked to its assignment.
            resp = TestClient(server.app).post(
                "/api/ai-detect",
                data={"assignment_id": assignment_id},
                files=[("files", ("t.py", b"print('long enough text')\n", "text/x-python"))],
                cookies=self._cookie_jar(user_id),
            )
            assert resp.status_code == 200, resp.text
            server._jobs.pop(resp.json()["job_id"], None)
            with SessionLocal() as db:
                rows = db.query(Job).filter(Job.tenant_id == tenant_id).all()
            assert [str(r.assignment_id) for r in rows] == [assignment_id]
        finally:
            with SessionLocal() as db:
                db.query(Job).filter(Job.tenant_id == tenant_id).delete(
                    synchronize_session=False
                )
                db.query(Tenant).filter(Tenant.id == tenant_id).delete(
                    synchronize_session=False
                )
                db.commit()
            self._cleanup(tag)


class TestUploadFiles:
    """What ``POST /api/ai-detect`` keeps from the files a professor drops in."""

    @pytest.fixture
    def client(self, monkeypatch, tmp_path):
        from fastapi.testclient import TestClient

        monkeypatch.setattr(server, "UPLOADS_DIR", tmp_path / "uploads")
        monkeypatch.setattr(server, "_job_report_dir", lambda job_id: tmp_path / job_id)
        monkeypatch.setattr(server, "_persist_job", lambda job_id: None)
        monkeypatch.setattr(server, "_finalize_ai_detection_job", lambda *a: None)
        monkeypatch.setattr(
            server,
            "_authenticate_request",
            lambda *a, **k: {"id": "u-ai-upload", "role": "professor", "tenant_id": None},
        )
        cookies = TestAssignmentResolution()._cookie_jar("u-ai-upload")
        return TestClient(server.app, cookies=cookies)

    def _post(self, client, files):
        return client.post(
            "/api/ai-detect",
            files=[("files", (name, body, "application/octet-stream")) for name, body in files],
        )

    def test_two_files_with_the_same_name_are_both_scored(self, client) -> None:
        """Two students' ``main.py`` dropped together used to overwrite each other."""
        first = b"def area(w, h):\n    return w * h\n\nprint(area(3, 4))\n"
        second = b"import math\n\nradius = float(input())\nprint(math.pi * radius ** 2)\n"
        resp = self._post(client, [("main.py", first), ("main.py", second)])
        assert resp.status_code == 200, resp.text
        job = server._jobs.pop(resp.json()["job_id"])
        assert job["file_count"] == 2
        assert sorted(job["submissions"].values()) == sorted(
            [first.decode(), second.decode()]
        )

    def test_a_corrupt_zip_is_a_400_not_a_500(self, client) -> None:
        resp = self._post(client, [("class.zip", b"this is not a zip archive")])
        assert resp.status_code == 400, resp.text
        assert "zip" in resp.json()["error"].lower()

    def test_an_oversized_file_is_rejected_like_the_plagiarism_upload(
        self, client, monkeypatch
    ) -> None:
        monkeypatch.setattr(server.settings, "MAX_FILE_LINES", 5)
        resp = self._post(client, [("big.py", b"x = 1\n" * 50)])
        assert resp.status_code == 400, resp.text
        assert "line per-file limit" in resp.json()["error"]
