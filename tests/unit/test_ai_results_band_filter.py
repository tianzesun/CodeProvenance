"""The AI results page's band filters must not list unscored files as "Low".

A file the detector abstained on (under 15 lines) or failed to score carries a
placeholder probability of 0. The distribution bar counts only scored files, but
the "Low" filter banded the placeholder, so a professor filtering for low-likelihood
files saw unchecked files listed as if they had been cleared.
"""

from __future__ import annotations

from pathlib import Path

AI_RESULTS_PAGE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "frontend"
    / "app"
    / "ai-detector"
    / "results"
    / "[id]"
    / "page.tsx"
)


def _band_filter_source() -> str:
    source = AI_RESULTS_PAGE.read_text(encoding="utf-8")
    start = source.index("const shownSubmissions = useMemo(")
    end = source.index("return true;", start)
    return source[start:end]


def test_a_band_filter_leaves_out_unscored_files() -> None:
    lines = [
        line.strip()
        for line in _band_filter_source().splitlines()
        if "bandFilter !== 'all'" in line
    ]
    assert lines, "band filter not found on the AI results page"
    assert all("s.error" in line for line in lines), lines
