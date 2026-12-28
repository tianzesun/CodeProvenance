"""Originality PDF and CSV report rows are filed under the job's tenant, once.

Both downloads called ``_persist_report_record`` without a tenant, so the row
fell back to the deployment's first tenant; and the CSV, rebuilt into the same
file on every download, added a new row to the job's report list each time.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from src.backend.api import server

JOB_ID = "report-tenant-job"
TENANT_ID = "tenant-of-the-job"


@pytest.fixture
def csv_download(monkeypatch, tmp_path) -> list[tuple[Any, ...]]:
    """Serve the CSV download for a job of ``TENANT_ID``; return the rows recorded."""
    job = {
        "id": JOB_ID,
        "tenant_id": TENANT_ID,
        "results": [{"file_a": "a.py", "file_b": "b.py", "score": 0.5, "features": {}}],
    }
    recorded: list[tuple[Any, ...]] = []
    catalogued: dict[tuple[str, str, str], Path] = {}

    def fake_persist(job_id, report_type, fmt, file_path, tenant_id=None) -> None:
        recorded.append((job_id, report_type, fmt, tenant_id))
        catalogued[(job_id, report_type, fmt)] = Path(file_path)

    monkeypatch.setattr(server, "_require_job_access", lambda job_id, request: job)
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    (tmp_path / JOB_ID).mkdir()  # the analysis writes its reports here first
    monkeypatch.setattr(server, "_persist_report_record", fake_persist)
    monkeypatch.setattr(
        server,
        "_resolve_cached_report",
        lambda job_id, report_type, fmt: catalogued.get((job_id, report_type, fmt)),
    )
    return recorded


def test_csv_report_row_uses_the_jobs_tenant(csv_download) -> None:
    """The row carries the job's tenant, not the first tenant's."""
    asyncio.run(server.download_report_csv(JOB_ID, None))

    assert csv_download == [(JOB_ID, "originality", "csv", TENANT_ID)]


def test_repeated_csv_downloads_are_catalogued_once(csv_download) -> None:
    """Three exports of the same job leave one CSV row in its report list."""
    for _ in range(3):
        response = asyncio.run(server.download_report_csv(JOB_ID, None))
        assert response.status_code == 200

    assert len(csv_download) == 1
