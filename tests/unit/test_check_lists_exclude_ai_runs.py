"""Plagiarism-check lists leave out AI authorship runs.

``GET /api/jobs`` returns both kinds of job; AI detector runs carry
``job_type: "ai_detector"``. The history page, the home dashboard and the
assignments page listed them as plagiarism checks with no pairs, counted them as
awaiting review, and linked them to the pair results page instead of the AI
report. The AI detector page already keeps only its own runs. These checks read
the page sources, like ``test_results_page_bands``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "src" / "frontend" / "app"
EXCLUDES_AI_RUNS = re.compile(r"job_type\s*!==\s*'ai_detector'")


def _code(page: Path) -> str:
    """The page source with line comments removed."""
    source = page.read_text(encoding="utf-8")
    return "\n".join(re.sub(r"//.*$", "", line) for line in source.splitlines())


@pytest.mark.parametrize(
    "page",
    [APP / "history" / "page.tsx", APP / "page.tsx", APP / "assignments" / "page.tsx"],
    ids=["history", "home", "assignments"],
)
def test_check_list_filters_out_ai_detector_jobs(page: Path) -> None:
    code = _code(page)
    assert "'/api/jobs'" in code, "the page no longer loads /api/jobs; update this test"
    assert EXCLUDES_AI_RUNS.search(code), f"{page.name} lists AI detector runs as checks"


def test_ai_detector_page_still_keeps_only_its_runs() -> None:
    code = _code(APP / "ai-detector" / "page.tsx")
    assert re.search(r"job_type\s*===\s*'ai_detector'", code)
