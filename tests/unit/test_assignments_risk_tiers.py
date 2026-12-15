"""The assignments list must tier checks at the same cut-offs as every pair's band.

The page kept its own tiers (High at 75%, Medium at 45%) while pairs are banded at
the cut-offs in ``engines/similarity/fp_baseline.py`` (High at 65%, Review at 35%).
A check whose top pair scored 70% was a High pair on its results page, and counted
as one high-risk pair in its own row, but the row's tier said Medium and the
"High Risk" filter and count left it out.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.backend.engines.similarity.fp_baseline import (
    HIGH_BAND_CUTOFF,
    REVIEW_BAND_CUTOFF,
)

ASSIGNMENTS_PAGE = (
    Path(__file__).resolve().parents[2] / "src" / "frontend" / "app" / "assignments" / "page.tsx"
)


def _constant(name: str) -> float:
    source = ASSIGNMENTS_PAGE.read_text(encoding="utf-8")
    match = re.search(rf"const {name} = ([0-9.]+);", source)
    assert match, f"{name} not found in the assignments page"
    return float(match.group(1))


def test_high_risk_tier_starts_at_the_high_band() -> None:
    assert _constant("HIGH_THRESHOLD") == HIGH_BAND_CUTOFF


def test_medium_tier_starts_at_the_review_band() -> None:
    assert _constant("MEDIUM_THRESHOLD") == REVIEW_BAND_CUTOFF


DASHBOARD_PAGE = ASSIGNMENTS_PAGE.parents[1] / "page.tsx"


def test_dashboard_preview_labels_pairs_by_their_band() -> None:
    """The home page's flagged-pair preview called a 70% pair (High band) only "Flagged"."""
    source = DASHBOARD_PAGE.read_text(encoding="utf-8")
    start = source.index("const FindingPreviewRow")
    row = source[start : source.index("return (", start)]
    assert "0.75" not in row and "0.9" not in row, "the preview keeps its own cut-offs"
    band = source[source.index("function previewBand") : start]
    assert "risk_level" in band
    assert f">= {HIGH_BAND_CUTOFF}" in band
