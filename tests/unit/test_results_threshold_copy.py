"""The results page's pair summary must agree with the backend about the threshold.

The summary compared the *rounded* percentages, so a pair at 49.6% with a 50%
threshold read "at or above the 50% flag threshold" although the backend (which
compares the raw score) never flagged it; a spot check from just under the
threshold then said both "at or above" and "IntegrityDesk did not flag it".
"""

from __future__ import annotations

import re
from pathlib import Path

RESULTS_PAGE = (
    Path(__file__).resolve().parents[2] / "src" / "frontend" / "app" / "results" / "[id]" / "page.tsx"
)


def _summary_source() -> str:
    """The source of the pair summary's threshold sentence."""
    source = RESULTS_PAGE.read_text(encoding="utf-8")
    start = source.index("const plainSummary = ")
    return source[start : source.index("];", start)]


def test_summary_compares_the_raw_score_with_the_raw_threshold() -> None:
    summary = _summary_source()
    comparison = re.search(r"\$\{([^}]*)\?\s*'at or above'", summary)
    assert comparison, "threshold sentence not found"
    condition = comparison.group(1)
    assert "similarityDisplay" not in condition and "cutoff" not in condition, (
        "rounded percentages decide 'at or above': a 49.6% pair reads as flagged at 50%"
    )
    definition = re.search(rf"const {re.escape(condition.strip())} = ([^;]*);", summary)
    decided_by = definition.group(1) if definition else condition
    assert "safeScore" in decided_by and "similarityDisplay" not in decided_by
