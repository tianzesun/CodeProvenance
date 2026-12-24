"""Earlier-offering submissions are partners in the dossier, not students of this class."""

from __future__ import annotations

from src.backend.evaluation.evidence_dossier import EvidenceDossierService

_ARCHIVED = "[Intro Programming F2025, A1] student_z.py"


def _job(submissions: dict[str, str] | None) -> dict:
    job = {
        "id": "job-prev",
        "threshold": 0.5,
        "results": [
            {"file_a": "student_a.py", "file_b": _ARCHIVED, "score": 0.92},
            {"file_a": "student_a.py", "file_b": "student_b.py", "score": 0.10},
        ],
    }
    if submissions is not None:
        job["submissions"] = submissions
    return job


def test_archived_submission_gets_no_dossier_of_its_own() -> None:
    """Previous-term matching put an earlier student in the class's dossier, with viva questions."""
    dossier = EvidenceDossierService().build(
        _job({"student_a.py": "print(1)", "student_b.py": "print(2)"})
    )
    students = [entry["student"] for entry in dossier["students"]]
    assert students == ["student_a.py", "student_b.py"]
    flagged = dossier["students"][0]
    assert flagged["peer_partner"] == _ARCHIVED
    assert flagged["band"] == "high"


def test_job_without_submission_names_keeps_every_result_name() -> None:
    dossier = EvidenceDossierService().build(_job(None))
    assert {entry["student"] for entry in dossier["students"]} == {
        "student_a.py",
        "student_b.py",
        _ARCHIVED,
    }
