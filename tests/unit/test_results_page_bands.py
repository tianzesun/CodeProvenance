"""The results page takes its bands from the backend and states only measured numbers.

It used to keep three cut-off schemes of its own (0.9/0.75/0.5 for the label,
0.75/0.45 for the score colour, 0.75 for the high-risk count) and printed a
block with no recorded similarity as a "75% match". These checks read the page
source, like ``test_results_threshold_copy``.
"""

from __future__ import annotations

import re
from pathlib import Path

RESULTS_PAGE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "frontend"
    / "app"
    / "results"
    / "[id]"
    / "page.tsx"
)


def _code() -> str:
    """The page source with line comments removed (they cite the old cut-offs)."""
    source = RESULTS_PAGE.read_text(encoding="utf-8")
    return "\n".join(re.sub(r"//.*$", "", line) for line in source.splitlines())


def test_no_score_cutoffs_of_its_own() -> None:
    code = _code()
    hard_coded = re.findall(
        r"(?:score|_score|similarityDisplay|sc)\s*>=\s*0?\.\d+", code
    )
    assert not hard_coded, f"score compared with a literal cut-off: {hard_coded}"
    assert (
        "similarityDisplay >= 75" not in code and "similarityDisplay >= 45" not in code
    )


def test_bands_come_from_risk_level_and_the_job_payload() -> None:
    code = _code()
    assert "row?.risk_level" in code
    assert "job?.similarity_bands?.cutoffs" in code


def test_block_similarity_is_never_invented() -> None:
    code = _code()
    assert "|| 0.75" not in code and ": 0.75" not in code
    assert "Similarity not recorded" in code


def test_opening_a_case_takes_a_second_click() -> None:
    code = _code()
    first_click = re.search(
        r"onClick=\{\(\) => setCaseConfirmKey\(activeResult\._key\)\}", code
    )
    assert first_click, "the first click must only ask for confirmation"
    assert code.count("openCaseForPair(activeResult)") == 1


def test_review_response_keeps_the_bands() -> None:
    """Only GET /api/jobs/{id} attaches the bands; the review PATCH response must not drop them."""
    code = _code()
    assert (
        "similarity_bands: res.data?.similarity_bands ?? prev?.similarity_bands" in code
    )


def test_false_flag_rate_comes_from_the_payload() -> None:
    """The measured rate is read from the job, never typed into the page."""
    code = _code()
    assert "job?.similarity_bands?.measured" in code
    for rate in ("1.5%", "11.1%", "2.3%", "0.015", "0.111"):
        assert rate not in code, f"measured rate {rate} hard-coded in the page"


def test_page_says_when_the_ai_check_did_not_run() -> None:
    code = _code()
    assert "!job.ai_detection.enabled" in code
    assert "AI-authorship check: not run" in code
