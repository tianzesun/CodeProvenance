"""Regression tests for Plagiarism Checker upload, job and review handling."""

import asyncio
import zipfile

import pytest
from fastapi import HTTPException

from src.backend.api import server

CODE = "def solve(values):\n    return sorted(values)\n"


def test_uppercase_extensions_are_read(tmp_path) -> None:
    (tmp_path / "Alice.PY").write_text(CODE)
    (tmp_path / "Bob.Java").write_text("class Bob { int x = 1; int y = 2; }\n")

    assert len(server._read_files_from_dir(tmp_path)) == 2


def test_common_cpp_extensions_are_read(tmp_path) -> None:
    """C++ classes often use .cc/.cxx/.hh; they were silently skipped."""
    for name in ("one.cc", "two.cxx", "three.hh"):
        (tmp_path / name).write_text("int main() { return 0; }\n")

    assert sorted(server._read_files_from_dir(tmp_path)) == [
        "one.cc",
        "three.hh",
        "two.cxx",
    ]
    assert server._infer_language_from_filename("two.cxx") == "cpp"


def test_macos_archive_junk_is_not_extracted(tmp_path) -> None:
    archive = tmp_path / "upload.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("sub/carol.py", CODE)
        zf.writestr("__MACOSX/sub/._carol.py", b"\x00\x05\x16\x07binary")
        zf.writestr("sub/._dave.py", b"\x00\x05\x16\x07binary")
    out = tmp_path / "out"
    out.mkdir()

    extracted = server._extract_zip(archive, out)

    assert [p.replace(str(out), "") for p in extracted] == ["/sub/carol.py"]


def test_dependency_and_vcs_folders_are_not_extracted(monkeypatch, tmp_path) -> None:
    # A student who zips their whole project folder brings a virtualenv or
    # node_modules: thousands of library files that hit the per-upload file
    # limit (rejecting the class) or join that student's submission as code
    # identical to any classmate who did the same.
    monkeypatch.setattr(server.settings, "MAX_FILES_PER_JOB", 5)
    archive = tmp_path / "upload.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("A1/alice/main.py", CODE)
        zf.writestr("A1/bob/main.js", "function solve(v) { return v.sort(); }\n")
        zf.writestr("A1/bob/node_modules/lib/index.js", "module.exports = 1;\n")
        zf.writestr("A1/carol/main.py", CODE)
        for n in range(6):
            zf.writestr(
                f"A1/carol/.venv/lib/python3.12/site-packages/pkg/m{n}.py", CODE
            )
            zf.writestr(f"A1/dave/venv/Lib/site-packages/pkg/m{n}.py", CODE)
        zf.writestr("A1/dave/main.py", CODE)
        zf.writestr("A1/erin/.git/hooks/update.py", CODE)
        zf.writestr("A1/erin/main.py", CODE)
    out = tmp_path / "out"
    out.mkdir()

    extracted = server._extract_zip(archive, out)

    assert sorted(p.replace(str(out), "") for p in extracted) == [
        "/A1/alice/main.py",
        "/A1/bob/main.js",
        "/A1/carol/main.py",
        "/A1/dave/main.py",
        "/A1/erin/main.py",
    ]


def test_too_few_files_fails_the_job_visibly(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "_jobs", {})
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(server, "_update_job_status_in_db", lambda *a, **k: None)
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "only.py").write_text(CODE)

    asyncio.run(
        server._run_analysis(
            "job-few", job_dir, "C", "A", None, "", 0.5, None, "", "", []
        )
    )

    job = server._jobs["job-few"]
    assert job["status"] == "failed"
    assert "At least 2 submissions with code" in job["error"]


def test_analysis_failure_does_not_expose_the_exception(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(server, "_jobs", {})
    monkeypatch.setattr(server, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(server, "_update_job_status_in_db", lambda *a, **k: None)

    def boom(*args, **kwargs):
        raise RuntimeError("password=hunter2 at /srv/secret/path.py")

    monkeypatch.setattr(server, "_read_files_from_dir", boom)
    job_dir = tmp_path / "job"
    job_dir.mkdir()

    asyncio.run(
        server._run_analysis(
            "job-boom", job_dir, "C", "A", None, "", 0.5, None, "", "", []
        )
    )

    job = server._jobs["job-boom"]
    assert job["status"] == "failed"
    assert "hunter2" not in str(job)
    assert "job-boom" in job["error"]


def _pairs(*statuses_and_scores):
    return [
        {"file_a": f"a{i}", "file_b": f"b{i}", "score": score, "review_status": status}
        for i, (status, score) in enumerate(statuses_and_scores)
    ]


@pytest.mark.parametrize(
    ("pairs", "expected"),
    [
        (_pairs(("confirmed", 0.9), ("dismissed", 0.8)), "confirmed"),
        (_pairs(("dismissed", 0.9), ("escalated", 0.8)), "escalated"),
        (_pairs(("dismissed", 0.9), ("unreviewed", 0.8)), "needs_review"),
        (_pairs(("dismissed", 0.9), ("dismissed", 0.8)), "dismissed"),
        (_pairs(("unreviewed", 0.9)), "unreviewed"),
        # Pairs below the threshold do not hold the job open.
        (_pairs(("dismissed", 0.9), ("unreviewed", 0.1)), "dismissed"),
        # A copy confirmed below the threshold (a spot check) is still a copy.
        (_pairs(("dismissed", 0.9), ("confirmed", 0.4)), "confirmed"),
        (_pairs(("unreviewed", 0.4), ("escalated", 0.3)), "escalated"),
        (_pairs(("dismissed", 0.2)), "unreviewed"),
    ],
)
def test_job_status_is_derived_from_flagged_pairs(pairs, expected) -> None:
    assert server._derive_job_review_status(pairs, 0.5) == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"a::b": {"status": "made_up"}},
        {"a::b": {"notes": 5}},
        {"a::b": "confirmed"},
        ["a::b"],
    ],
)
def test_invalid_pair_reviews_are_rejected(raw) -> None:
    with pytest.raises(HTTPException) as excinfo:
        server._validated_pair_reviews(raw)
    assert excinfo.value.status_code == 400


def test_pair_reviews_accept_legacy_keys_and_strip_notes() -> None:
    cleaned = server._validated_pair_reviews(
        {"a::b": {"review_status": "confirmed", "review_notes": "  same bug  "}}
    )

    assert cleaned == {"a::b": {"status": "confirmed", "notes": "same bug"}}


def test_loose_top_level_file_keeps_students_separate(tmp_path) -> None:
    """A solution file beside ``A1/<student>/`` must not merge the class into one."""
    (tmp_path / "solution.py").write_text(CODE)
    for student in ("alice", "bob", "carol"):
        folder = tmp_path / "A1" / student
        folder.mkdir(parents=True)
        (folder / "main.py").write_text(f"def solve():\n    return '{student}'\n")

    submissions = server._read_files_from_dir(tmp_path)

    assert sorted(submissions) == ["alice.py", "bob.py", "carol.py", "solution.py"]


def test_loose_file_inside_a_wrapper_keeps_students_separate(tmp_path) -> None:
    """A file beside ``submissions/A1/<student>/`` must not merge the class either."""
    (tmp_path / "submissions").mkdir()
    (tmp_path / "submissions" / "rubric.py").write_text(CODE)
    for student in ("alice", "bob"):
        folder = tmp_path / "submissions" / "A1" / student
        folder.mkdir(parents=True)
        (folder / "main.py").write_text(f"def solve():\n    return '{student}'\n")

    submissions = server._read_files_from_dir(tmp_path)

    assert sorted(submissions) == ["alice.py", "bob.py", "submissions__rubric.py"]


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        # No loose files: the shared folder is a wrapper (old commonpath behaviour).
        (["A1/alice/a.py", "A1/bob/a.py"], ["alice.py", "bob.py"]),
        # A folder beside a loose file, with no subfolders, is one student.
        (["alice/a.py", "alice/b.py", "alice.py"], ["alice.py", "alice_2.py"]),
    ],
)
def test_student_folder_grouping_is_unchanged(tmp_path, layout, expected) -> None:
    """Layouts the wrapper fix must leave alone."""
    for index, rel in enumerate(layout):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"def solve():\n    return {index}\n")

    assert sorted(server._read_files_from_dir(tmp_path)) == expected


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        (
            ["alice/src/main.py", "alice/src/util.py", "bob.py", "carol.py"],
            ["alice.py", "bob.py", "carol.py"],
        ),
        (
            ["A1/alice/src/main.py", "A1/alice/src/util.py", "A1/bob.py"],
            ["A1__bob.py", "alice.py"],
        ),
    ],
)
def test_one_project_folder_beside_loose_students_is_one_student(
    tmp_path, layout, expected
) -> None:
    """A lone student folder with subfolders, beside classmates' loose files.

    The walk followed the only folder down past the loose files and found no
    students, so the project's files were split into separate submissions
    compared against each other.
    """
    for index, rel in enumerate(layout):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"def solve():\n    return {index}\n")

    assert sorted(server._read_files_from_dir(tmp_path)) == expected


def test_student_working_in_a_starter_folder_is_kept(tmp_path) -> None:
    """Only the job's top-level ``starter/`` is reserved for the handout."""
    (tmp_path / "starter").mkdir()
    (tmp_path / "starter" / "template.py").write_text(CODE)
    for student in ("alice", "bob"):
        folder = tmp_path / student / "starter"
        folder.mkdir(parents=True)
        (folder / "main.py").write_text(f"def solve():\n    return '{student}'\n")

    submissions = server._read_files_from_dir(tmp_path)

    assert sorted(submissions) == ["alice.py", "bob.py"]


def test_utf16_and_cp1252_files_keep_their_code(tmp_path) -> None:
    """UTF-16 (Visual Studio, PowerShell) and Windows-1252 files decode as text."""
    source = "def solve(values):\n    # café résumé\n    return sorted(values)\n"
    (tmp_path / "alice.py").write_bytes(source.encode("utf-16"))
    (tmp_path / "bob.py").write_bytes(source.encode("cp1252"))
    (tmp_path / "carol.py").write_text(source, encoding="utf-8")
    (tmp_path / "dan.py").write_text(source, encoding="utf-8-sig")

    submissions = server._read_files_from_dir(tmp_path)

    assert submissions == {
        "alice.py": source,
        "bob.py": source,
        "carol.py": source,
        "dan.py": source,
    }


def test_old_mac_line_endings_become_line_breaks(tmp_path) -> None:
    """A file saved with bare CR line endings reads as lines, not one long line.

    Nothing downstream treats a lone ``\r`` as a line break, so a copy saved
    that way that opened with a ``#`` comment was a single comment: it scored
    0.0 against the original it was copied from. CRLF files are left as they are.
    """
    from src.backend.application.services.batch_detection_service import (
        BatchDetectionService,
    )

    source = (
        "# Lab 2: merge two sorted lists\n"
        "def merge(left, right):\n"
        "    out = []\n"
        "    while left and right:\n"
        "        if left[0] <= right[0]:\n"
        "            out.append(left.pop(0))\n"
        "        else:\n"
        "            out.append(right.pop(0))\n"
        "    return out + left + right\n"
    )
    (tmp_path / "alice.py").write_bytes(source.encode("utf-8"))
    (tmp_path / "bob.py").write_bytes(source.replace("\n", "\r").encode("utf-8"))
    (tmp_path / "carol.py").write_bytes(source.replace("\n", "\r\n").encode("utf-8"))
    (tmp_path / "dan.py").write_text(
        "def total(values):\n    return sum(values)\n", encoding="utf-8"
    )

    submissions = server._read_files_from_dir(tmp_path)

    assert submissions["bob.py"] == source
    assert submissions["carol.py"] == source.replace("\n", "\r\n")
    results = BatchDetectionService().compare_all_pairs(
        {name: submissions[name] for name in ("alice.py", "bob.py", "dan.py")},
        use_parallel=False,
    )
    copy = next(r for r in results if {r.file_a, r.file_b} == {"alice.py", "bob.py"})
    assert copy.score > 0.9


def test_byte_order_mark_never_lands_inside_a_joined_submission(tmp_path) -> None:
    """A BOM on a student's second file must not survive the folder join."""
    (tmp_path / "alice").mkdir()
    (tmp_path / "alice" / "a.py").write_text(CODE, encoding="utf-8")
    (tmp_path / "alice" / "b.py").write_text(CODE, encoding="utf-8-sig")
    (tmp_path / "bob").mkdir()
    (tmp_path / "bob" / "main.py").write_text(CODE, encoding="utf-8")

    submissions = server._read_files_from_dir(tmp_path)

    assert "\ufeff" not in submissions["alice.py"]


def test_stored_source_fallback_decodes_like_the_upload(monkeypatch, tmp_path) -> None:
    """Sources read back by storage path keep UTF-16 and Windows-1252 text."""
    from types import SimpleNamespace

    monkeypatch.setattr(server, "UPLOADS_DIR", tmp_path / "uploads")
    source = "def solve(values):\n    # café\n    return sorted(values)\n"
    stored = tmp_path / "stored"
    stored.mkdir()
    (stored / "a.py").write_bytes(source.encode("utf-16"))
    (stored / "b.py").write_bytes(source.encode("cp1252"))
    subs = [
        SimpleNamespace(name=name, storage_path=str(stored / name), file_paths=[])
        for name in ("a.py", "b.py")
    ]

    sources = server._read_job_submission_sources("job-x", subs)

    assert sources == {"a.py": source, "b.py": source}


def test_backslash_zip_paths_keep_student_folders(tmp_path) -> None:
    """Windows PowerShell 5.1 ``Compress-Archive`` writes ``A1\\alice\\main.py``.

    On Linux those names were one file name each, so the student folders were
    lost: each student's files became separate submissions paired against each
    other, and dependency folders inside them were not skipped.
    """
    archive = tmp_path / "upload.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("A1\\alice\\main.py", CODE)
        zf.writestr("A1\\alice\\util.py", "def helper():\n    return 1\n")
        zf.writestr("A1\\bob\\main.py", "def solve():\n    return 'bob'\n")
        zf.writestr("A1\\bob\\venv\\Lib\\site-packages\\pkg\\m.py", CODE)
    out = tmp_path / "out"
    out.mkdir()

    extracted = server._extract_zip(archive, out)

    assert sorted(p.replace(str(out), "") for p in extracted) == [
        "/A1/alice/main.py",
        "/A1/alice/util.py",
        "/A1/bob/main.py",
    ]
    assert sorted(server._read_files_from_dir(out)) == ["alice.py", "bob.py"]


@pytest.mark.parametrize("hold", ["short_files", "shared_code"])
def test_job_reads_keep_the_review_hold(hold) -> None:
    """A held pair keeps its reason, so the results page can say why it is at 50%.

    Every job read normalises its results, and the hold was dropped there: the
    "Held at review" badge and its explanation never showed.
    """
    job = server._normalize_job(
        {
            "id": "job-hold",
            "results": [
                {"file_a": "a.py", "file_b": "b.py", "score": 0.5, "review_hold": hold}
            ],
        }
    )
    assert job["results"][0]["review_hold"] == hold


def test_job_reads_leave_out_an_unknown_review_hold() -> None:
    result = server._normalize_result(
        {"file_a": "a.py", "file_b": "b.py", "score": 0.5, "review_hold": "<b>x</b>"}
    )
    assert "review_hold" not in result


def test_student_folder_is_named_after_its_source_language(tmp_path) -> None:
    """Helper scripts must not rename a student's Java or C++ folder.

    The folder's name took its most common extension, so ``Main.java`` beside
    ``build.sh`` and ``run.sh`` became ``alice.sh``, and two headers beside one
    ``.cpp`` became ``.h``: the structural features then had no parser (Java)
    or the wrong one (C++) for the student's code.
    """
    java = tmp_path / "alice"
    java.mkdir()
    (java / "Main.java").write_text(
        "public class Main {\n    public static void main(String[] a) {\n"
        "        int total = 0;\n        for (int i = 0; i < 10; i++) total += i;\n"
        "        System.out.println(total);\n    }\n}\n"
    )
    (java / "build.sh").write_text("javac Main.java\n")
    (java / "run.sh").write_text("java Main input.txt\n")

    cpp = tmp_path / "bob"
    cpp.mkdir()
    (cpp / "a.h").write_text("#pragma once\nint area(int w);\n")
    (cpp / "b.h").write_text("#pragma once\nint perimeter(int w);\n")
    (cpp / "main.cpp").write_text(
        "#include <vector>\n#include \"a.h\"\n#include \"b.h\"\n"
        "class Shape {\npublic:\n    int w;\n    int area() const { return w * w; }\n};\n"
        "int main() {\n    std::vector<Shape> shapes(3);\n    return shapes[0].area();\n}\n"
    )

    assert sorted(server._read_files_from_dir(tmp_path)) == ["alice.java", "bob.cpp"]


def test_student_folder_without_source_keeps_its_common_extension(tmp_path) -> None:
    """A folder of only scripts is still named after its files."""
    folder = tmp_path / "carol"
    folder.mkdir()
    (folder / "setup.sh").write_text("echo installing the project\n")
    (folder / "query.sql").write_text("SELECT name FROM students;\n")
    (folder / "run.sh").write_text("echo running the project now\n")
    (tmp_path / "dave.py").write_text(CODE)

    assert sorted(server._read_files_from_dir(tmp_path)) == ["carol.sh", "dave.py"]
