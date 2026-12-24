"""Dossier times are UTC and say so, whatever the server's or browser's time zone."""

from __future__ import annotations

from datetime import datetime, timezone

from src.backend.evaluation.evidence_dossier import EvidenceDossierService
from src.backend.infrastructure.reporting.dossier_pdf_exporter import DossierPdfExporter


def _dossier(**overrides: object) -> dict:
    dossier = {
        "job_id": "job-times",
        "generated_at": "2026-12-04T01:30:00+00:00",
        "coverage": {},
        "students": [
            {
                "student": "student_a.py",
                "band": "low",
                "evidence": [],
                "viva_questions": [],
                "viva_outcome": None,
            }
        ],
    }
    dossier.update(overrides)
    return dossier


def test_generated_at_carries_its_time_zone() -> None:
    """A naive server-local time was read by the browser as the viewer's local time."""
    generated = EvidenceDossierService().build({"id": "job-1", "results": []})[
        "generated_at"
    ]
    parsed = datetime.fromisoformat(generated)
    assert parsed.utcoffset() == timezone.utc.utcoffset(None)


def test_printed_generated_time_is_labelled_utc() -> None:
    html_content = DossierPdfExporter().render_html(_dossier())
    assert "generated\n2026-12-04 01:30 UTC" in html_content


def test_printed_viva_time_is_converted_to_utc_and_labelled() -> None:
    """An evening Toronto viva printed the UTC calendar date with no zone: the next day."""
    dossier = _dossier()
    dossier["students"][0]["viva_outcome"] = {
        "outcome": "inconclusive",
        "notes": None,
        "conducted_at": "2026-12-03T20:00:00-05:00",
    }
    html_content = DossierPdfExporter().render_html(dossier)
    assert "conducted 2026-12-04 01:00 UTC" in html_content


def test_unparseable_time_is_printed_as_given() -> None:
    html_content = DossierPdfExporter().render_html(_dossier(generated_at="soon"))
    assert "generated\nsoon" in html_content
