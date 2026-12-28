"""Report headlines and score colours follow the product's review bands.

A top pair at 0.37 is in the review band (0.35 and up): the originality report's
own badges asked for instructor review, but its headline read "Low Risk" in green
because the headline and the pair bars started the medium band at 0.40. The
Integrity Assessment Report's pair table coloured scores at 0.7 / 0.5 / 0.3, so a
0.72 pair was red while the report's own risk level for it was "high" (orange).
"""

from __future__ import annotations

from src.backend.infrastructure.integrity_assessment_report import RISK_LEVELS
from src.backend.infrastructure.professional_report_generator import ReportGenerator

GREEN = "#16a34a"
AMBER = "#d97706"


def _originality_html(score: float) -> str:
    """The originality report for one pair at ``score``."""
    return ReportGenerator(institution_name="Test").generate_html_report(
        {
            "summary": {"total_files": 2, "total_pairs": 1, "suspicious_pairs": 1},
            "pairs": [
                {"file_a": "first.py", "file_b": "second.py", "similarity_score": score}
            ],
        }
    )


def test_review_band_score_is_not_headlined_low_risk() -> None:
    """A 0.37 top pair is in the review band, so it is not "Low Risk"."""
    html = _originality_html(0.37)
    assert "Low Risk" not in html
    assert "Medium Risk" in html


def test_review_band_pair_bar_is_not_green() -> None:
    """The pair's bar uses the review band's amber, not the clean green."""
    html = _originality_html(0.37)
    assert f"background:{AMBER}" in html
    assert f"background:{GREEN}" not in html


def test_score_below_review_band_stays_low_risk() -> None:
    """Under 0.35 the headline is unchanged."""
    html = _originality_html(0.34)
    assert "Low Risk" in html


def test_assessment_pair_table_uses_report_risk_colours() -> None:
    """Each pair's score is coloured by the report's own risk level for it."""
    from src.backend.infrastructure.integrity_assessment_report import (
        IntegrityAssessmentReport,
        PairResult,
    )
    from src.backend.infrastructure.integrity_assessment_report_html import (
        _build_similarity_analysis,
    )

    report = IntegrityAssessmentReport()
    report.pair_results = [
        PairResult(file_a="a.py", file_b="b.py", overall_score=0.72),
        PairResult(file_a="c.py", file_b="d.py", overall_score=0.32),
    ]
    html = _build_similarity_analysis(report)
    assert f'color:{RISK_LEVELS["high"]["color"]};font-weight:700">72.0%' in html
    assert f'color:{RISK_LEVELS["low"]["color"]};font-weight:700">32.0%' in html
