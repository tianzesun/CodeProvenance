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


def test_a_submission_with_no_code_is_named_not_dropped(tmp_path) -> None:
    """An empty student folder or file is listed; an empty file beside real work is not."""
    (tmp_path / "alice").mkdir()
    (tmp_path / "alice" / "main.py").write_text(CODE)
    (tmp_path / "alice" / "__init__.py").write_text("")
    (tmp_path / "bob").mkdir()
    (tmp_path / "bob" / "main.py").write_text(CODE.replace("values", "items"))
    (tmp_path / "carol").mkdir()
    (tmp_path / "carol" / "main.py").write_text("   \n")
    skipped: list[dict[str, str]] = []

    submissions = server._read_files_from_dir(tmp_path, skipped=skipped)

    assert sorted(submissions) == ["alice.py", "bob.py"]
    assert skipped == [{"path": "carol/main.py", "reason": "empty"}]


def test_a_loose_empty_file_is_named(tmp_path) -> None:
    """A top-level upload of separate files lists the one with no code."""
    (tmp_path / "a.py").write_text(CODE)
    (tmp_path / "b.py").write_text(CODE.replace("values", "items"))
    (tmp_path / "c.py").write_text("")
    skipped: list[dict[str, str]] = []

    assert sorted(server._read_files_from_dir(tmp_path, skipped=skipped)) == ["a.py", "b.py"]
    assert skipped == [{"path": "c.py", "reason": "empty"}]


def test_empty_files_join_the_job_skipped_list() -> None:
    """Merging keeps the upload's entries first and the count exact."""
    upload = {"count": 1, "files": [{"path": "x.mjs", "reason": "unsupported_type"}]}
    empty = [{"path": "c.py", "reason": "empty"}]

    assert server._merge_skipped_files(upload, empty) == {
        "count": 2,
        "files": upload["files"] + empty,
    }
    assert server._merge_skipped_files(None, empty) == {"count": 1, "files": empty}
    assert server._merge_skipped_files(None, []) is None


def test_os_metadata_files_are_not_listed_as_skipped(tmp_path) -> None:
    """Finder and Explorer metadata is not student work, so it is not named.

    ``.DS_Store`` (one per folder a Mac zipped), ``Thumbs.db`` and
    ``desktop.ini`` were listed as files that "were not compared", pushing real
    skipped files out of the names the results page shows.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(".DS_Store", b"\x00\x00\x00\x01Bud1")
        zf.writestr("alice/.DS_Store", b"\x00\x00\x00\x01Bud1")
        zf.writestr("alice/main.py", CODE)
        zf.writestr("bob/main.py", CODE.replace("values", "items"))
        zf.writestr("bob/Thumbs.db", b"\xd0\xcf\x11\xe0")
        zf.writestr("bob\\Desktop.ini", "[.ShellClassInfo]\n")
        zf.writestr("carol/main.mjs", "export const x = 1;\n")
    archive = tmp_path / "upload.zip"
    archive.write_bytes(buffer.getvalue())
    out = tmp_path / "out"
    out.mkdir()
    skipped: list[dict[str, str]] = []

    server._extract_zip(archive, out, skipped=skipped)

    assert skipped == [{"path": "carol/main.mjs", "reason": "unsupported_type"}]
