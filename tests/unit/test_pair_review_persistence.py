"""Pair review decisions must survive being saved, and set the job status."""

import json
import uuid
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from jose import jwt as jose_jwt

from src.backend.api import server
from src.backend.config.settings import settings as app_settings

USER = {"id": str(uuid.uuid4()), "role": "professor", "tenant_id": None}


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(USER))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": USER["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    client = TestClient(server.app)
    client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return client


def test_decisions_persist_and_drive_the_job_status(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server, "_jobs", {})
    job_id = str(uuid.uuid4())
    server._jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "threshold": 0.5,
        "owner_user_id": USER["id"],
        "results": [
            {"file_a": "a.py", "file_b": "b.py", "score": 0.9},
            {"file_a": "a.py", "file_b": "c.py", "score": 0.8},
        ],
    }
    server._persist_job(job_id)
    client = _client(monkeypatch)

    for key, status in (("a.py::b.py", "confirmed"), ("a.py::c.py", "dismissed")):
        response = client.patch(
            f"/api/job/{job_id}/review",
            json={"pair_reviews": {key: {"status": status}}},
        )
        assert response.status_code == 200, response.text

    job = server._get_job(job_id)
    statuses = {r["file_b"]: r.get("review_status") for r in job["results"]}
    assert statuses == {"b.py": "confirmed", "c.py": "dismissed"}
    # The dismissal came last, but a confirmed pair keeps the job confirmed.
    assert job["review_status"] == "confirmed"
    on_disk = json.loads(server._job_metadata_path(job_id).read_text())
    assert {r["file_b"]: r.get("review_status") for r in on_disk["results"]} == statuses


def test_csv_export_shows_decisions_made_after_an_earlier_download(
    monkeypatch, tmp_path
) -> None:
    # The CSV has a review_status column. It was cached on first download, so a
    # professor who exported, then confirmed a pair, got the old status again.
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server, "_jobs", {})
    cached: dict[str, str] = {}
    monkeypatch.setattr(
        server,
        "_persist_report_record",
        lambda job_id, report_type, fmt, path, tenant_id=None: cached.__setitem__(
            fmt, path
        ),
    )
    monkeypatch.setattr(
        server,
        "_resolve_cached_report",
        lambda job_id, report_type, fmt: (
            server.PathLib(cached[fmt]) if fmt in cached else None
        ),
    )
    job_id = str(uuid.uuid4())
    server._jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "threshold": 0.5,
        "owner_user_id": USER["id"],
        "results": [{"file_a": "a.py", "file_b": "b.py", "score": 0.9}],
    }
    server._persist_job(job_id)
    client = _client(monkeypatch)

    first = client.get(f"/report/{job_id}/download-csv")
    assert first.status_code == 200, first.text
    assert "confirmed" not in first.text

    response = client.patch(
        f"/api/job/{job_id}/review",
        json={"pair_reviews": {"a.py::b.py": {"status": "confirmed"}}},
    )
    assert response.status_code == 200, response.text

    second = client.get(f"/report/{job_id}/download-csv")
    assert second.status_code == 200, second.text
    assert "confirmed" in second.text


def test_csv_export_neutralises_spreadsheet_formulas_in_file_names(
    monkeypatch, tmp_path
) -> None:
    # Submission names come from students' own folder and file names. A name
    # starting with "=", "+", "-" or "@" ran as a formula when a professor
    # opened the export in Excel or Sheets.
    import csv
    import io

    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server, "_jobs", {})
    monkeypatch.setattr(server, "_persist_report_record", lambda *a, **k: None)
    job_id = str(uuid.uuid4())
    server._jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "threshold": 0.5,
        "owner_user_id": USER["id"],
        "results": [
            {"file_a": '=HYPERLINK("x","y").py', "file_b": "@sum.py", "score": 0.9},
            {"file_a": "+a.py", "file_b": "-b.py", "score": 0.4},
            {"file_a": "plain.py", "file_b": "other.py", "score": 0.1},
        ],
    }
    server._persist_job(job_id)
    client = _client(monkeypatch)

    response = client.get(f"/report/{job_id}/download-csv")
    assert response.status_code == 200, response.text

    rows = list(csv.reader(io.StringIO(response.text)))[1:]
    names = [(row[0], row[1]) for row in rows]
    assert ("'=HYPERLINK(\"x\",\"y\").py", "'@sum.py") in names
    assert ("'+a.py", "'-b.py") in names
    assert ("plain.py", "other.py") in names
    # Scores stay numbers.
    assert {row[2] for row in rows} == {"0.9", "0.4", "0.1"}


def test_csv_export_opens_in_excel_with_accented_names_intact(
    monkeypatch, tmp_path
) -> None:
    # Excel reads a CSV without a UTF-8 byte-order mark in the local code page,
    # so an accented folder name ("é") showed as "Ã©" when a professor opened
    # the export. The app's other CSV downloads already start with the mark.
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path)
    monkeypatch.setattr(server, "_jobs", {})
    monkeypatch.setattr(server, "_persist_report_record", lambda *a, **k: None)
    job_id = str(uuid.uuid4())
    server._jobs[job_id] = {
        "id": job_id,
        "status": "completed",
        "threshold": 0.5,
        "owner_user_id": USER["id"],
        "results": [{"file_a": "élève_a.py", "file_b": "b.py", "score": 0.9}],
    }
    client = _client(monkeypatch)

    response = client.get(f"/report/{job_id}/download-csv")
    assert response.status_code == 200, response.text
    assert response.content.startswith(b"\xef\xbb\xbf")
    assert "charset=utf-8" in response.headers["content-type"].lower()
    assert response.content.decode("utf-8-sig").splitlines()[1].startswith("élève_a.py,")
