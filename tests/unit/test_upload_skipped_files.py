"""Upload files that are not compared are named on the job, not dropped silently."""

import asyncio
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.backend.api import server

CODE = "def solve(values):\n    return sorted(values)\n"


class _NullThread:
    """Thread stand-in so the guest sweeper never starts during a test."""

    def __init__(self, **kwargs) -> None:
        """Accept and ignore the thread's arguments."""

    def start(self) -> None:
        """Do nothing."""


def _canvas_style_zip() -> bytes:
    """A class export with files the upload does not read beside two it does."""
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("main.py", CODE)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("alice/main.py", CODE)
        zf.writestr("bob/main.py", CODE.replace("values", "items"))
        zf.writestr("carol/main.mjs", "export const x = 1;\n")
        zf.writestr("dan/work.ipynb", "{}")
        zf.writestr("erin_submission.zip", inner.getvalue())
        zf.writestr("__MACOSX/alice/._main.py", b"\x00\x05")
        zf.writestr("empty_folder/", b"")
    return buffer.getvalue()


EXPECTED_SKIPPED = [
    {"path": "carol/main.mjs", "reason": "unsupported_type"},
    {"path": "dan/work.ipynb", "reason": "unsupported_type"},
    {"path": "erin_submission.zip", "reason": "nested_archive"},
]


def test_extract_zip_lists_members_it_does_not_extract(tmp_path) -> None:
    """Unsupported types and nested archives are listed; folders and macOS junk are not."""
    archive = tmp_path / "upload.zip"
    archive.write_bytes(_canvas_style_zip())
    out = tmp_path / "out"
    out.mkdir()
    skipped: list[dict[str, str]] = []

    extracted = server._extract_zip(archive, out, skipped=skipped)

    assert sorted(Path(p).relative_to(out).as_posix() for p in extracted) == [
        "alice/main.py",
        "bob/main.py",
    ]
    assert skipped == EXPECTED_SKIPPED


def test_skipped_file_list_is_capped_but_counted() -> None:
    """A huge export keeps an exact count and a bounded list."""
    skipped: list[dict[str, str]] = []
    for i in range(server.MAX_SKIPPED_FILES_LISTED + 5):
        server._note_skipped_file(skipped, f"s{i}/notes.pdf")

    summary = server._skipped_files_summary(skipped)

    assert summary["count"] == server.MAX_SKIPPED_FILES_LISTED + 5
    assert len(summary["files"]) == server.MAX_SKIPPED_FILES_LISTED
    assert server._skipped_files_summary([]) is None


def test_zip_upload_records_skipped_files_on_the_job(monkeypatch, tmp_path) -> None:
    """``/api/upload-zip`` stores the list on the job and hands it to the analysis."""
    dispatched: dict = {}
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_NullThread))
    monkeypatch.setattr(server, "dispatch_analysis", lambda **kw: dispatched.update(kw))
    monkeypatch.setattr(server, "_jobs", dict(server._jobs))
    monkeypatch.setattr(server, "UPLOADS_DIR", tmp_path / "uploads")
    client = TestClient(server.app)
    assert client.post("/api/auth/guest").status_code == 200

    response = client.post(
        "/api/upload-zip",
        files={"file": ("class.zip", _canvas_style_zip(), "application/zip")},
        data={"course_name": "Demo", "assignment_name": "A1"},
    )

    assert response.status_code == 200, response.text
    job_id = response.json()["job_id"]
    expected = {"count": 3, "files": EXPECTED_SKIPPED}
    assert server._jobs[job_id]["skipped_files"] == expected
    assert dispatched["job_overrides"]["skipped_files"] == expected


def test_file_upload_records_non_code_files(monkeypatch, tmp_path) -> None:
    """``/api/upload`` names the non-code files it left out."""
    monkeypatch.setattr(server, "threading", SimpleNamespace(Thread=_NullThread))
    monkeypatch.setattr(server, "dispatch_analysis", lambda **kw: None)
    monkeypatch.setattr(server, "_jobs", dict(server._jobs))
    monkeypatch.setattr(server, "UPLOADS_DIR", tmp_path / "uploads")
    client = TestClient(server.app)
    assert client.post("/api/auth/guest").status_code == 200

    response = client.post(
        "/api/upload",
        files=[
            ("files", ("a.py", CODE, "text/x-python")),
            ("files", ("b.py", CODE, "text/x-python")),
            ("files", ("c.mjs", "export const x = 1;\n", "text/javascript")),
        ],
        data={"course_name": "Demo", "assignment_name": "A1"},
    )

    assert response.status_code == 200, response.text
    assert server._jobs[response.json()["job_id"]]["skipped_files"] == {
        "count": 1,
        "files": [{"path": "c.mjs", "reason": "unsupported_type"}],
    }


def test_analysis_rebuild_keeps_the_skipped_files(monkeypatch, tmp_path) -> None:
    """The analysis rebuilds the job dict; the upload's skipped list must survive it."""
    job_id = "skipped-files-job"
    recorded = {"count": 1, "files": [{"path": "x.mjs", "reason": "unsupported_type"}]}
    monkeypatch.setattr(server, "_jobs", {job_id: {"skipped_files": recorded}})
    monkeypatch.setattr(server, "_persist_job", lambda *_: None)
    monkeypatch.setattr(server, "_update_job_status_in_db", lambda *_: None)
    monkeypatch.setattr(server, "_job_report_dir", lambda _: tmp_path / "reports")
    monkeypatch.setattr(server, "_get_upload_engine_weights", lambda *_: {"token": 1.0})

    def stop_after_rebuild(*args, **kwargs):
        """Stop the analysis right after the job dict was rebuilt."""
        raise RuntimeError("stop here")

    monkeypatch.setattr(server, "_build_settings_payload", stop_after_rebuild)

    asyncio.run(server._run_analysis_in_workspace(job_id, tmp_path, "Course", "A1"))

    assert server._jobs[job_id]["status"] == "failed"
    assert server._jobs[job_id]["skipped_files"] == recorded
