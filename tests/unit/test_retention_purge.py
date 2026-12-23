"""The retention sweep removes an expired analysis completely, not just its row."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from src.backend.api import server
from src.backend.config.database import SessionLocal
from src.backend.models.database import Job, Tenant


def _seed(tenant_id: str, job_id: str, age_days: int) -> None:
    with SessionLocal() as db:
        db.add(
            Job(
                id=job_id,
                tenant_id=tenant_id,
                name="Retention test",
                status="completed",
                created_at=datetime.now() - timedelta(days=age_days),
            )
        )
        db.commit()


def test_expired_job_loses_its_files_and_cache_entry(monkeypatch, tmp_path) -> None:
    """A purged job used to reopen from its job.json, with the students' code still on disk."""
    monkeypatch.setattr(server, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path / "reports")
    tenant_id = str(uuid.uuid4())
    old_job, new_job = str(uuid.uuid4()), str(uuid.uuid4())
    with SessionLocal() as db:
        db.add(
            Tenant(
                id=tenant_id,
                name="Retention tenant",
                api_key_hash=f"retention-{tenant_id}",
                retention_days=30,
            )
        )
        db.commit()
    try:
        _seed(tenant_id, old_job, age_days=60)
        _seed(tenant_id, new_job, age_days=1)
        for job_id in (old_job, new_job):
            (server.UPLOADS_DIR / job_id).mkdir(parents=True)
            (server.UPLOADS_DIR / job_id / "main.py").write_text("print('hi')\n")
            server._job_report_dir(job_id).mkdir(parents=True)
            server._job_metadata_path(job_id).write_text("{}")
            server._jobs[job_id] = {"id": job_id, "status": "completed"}

        assert server._purge_expired_jobs() >= 1

        assert not (server.UPLOADS_DIR / old_job).exists()
        assert not server._job_report_dir(old_job).exists()
        assert old_job not in server._jobs
        with SessionLocal() as db:
            assert db.query(Job).filter(Job.id == old_job).first() is None
            assert db.query(Job).filter(Job.id == new_job).first() is not None
        # A job inside the retention window is untouched.
        assert (server.UPLOADS_DIR / new_job / "main.py").exists()
        assert server._job_metadata_path(new_job).exists()
        assert new_job in server._jobs
    finally:
        for job_id in (old_job, new_job):
            server._jobs.pop(job_id, None)
        with SessionLocal() as db:
            db.query(Job).filter(Job.tenant_id == tenant_id).delete(
                synchronize_session=False
            )
            db.query(Tenant).filter(Tenant.id == tenant_id).delete(
                synchronize_session=False
            )
            db.commit()
