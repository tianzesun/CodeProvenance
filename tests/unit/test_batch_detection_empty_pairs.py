"""Pairs with no code on one side must not score as a match."""

from typing import Any

import pytest

from src.backend.application.services.batch_detection_service import (
    MIN_EVIDENCE_TOKENS,
    STARTER_REVIEW_CEILING,
    BatchDetectionService,
    _logic_flow_similarity,
)


class _ConfidentLearnedScorer:
    """Stands in for the learned model, which scores empty pairs ~0.97."""

    available = True

    def score(self, features: dict[str, Any]) -> float:
        return 0.97

    def contributions(self, features: dict[str, Any]) -> dict[str, float]:
        return {}


@pytest.fixture(scope="module")
def service() -> BatchDetectionService:
    svc = BatchDetectionService(min_evidence_tokens=MIN_EVIDENCE_TOKENS)
    svc.learned_scorer = _ConfidentLearnedScorer()
    return svc


def _score(service: BatchDetectionService, code_a: str, code_b: str) -> float:
    features = service.extractor.extract(
        code_a, code_b, filename_a="a.py", filename_b="b.py"
    )
    logic_flow = _logic_flow_similarity(code_a, code_b)
    fused = service.fusion.fuse(features, logic_flow=logic_flow)
    return service._primary_score(features, logic_flow, fused, code_a, code_b)


@pytest.mark.parametrize(
    ("code_a", "code_b"),
    [
        ("", ""),
        ("   \n\n", "\t\n"),
        ("# hello\n", "// other\n"),
        ('"""Assignment 1."""\n', '"""Lab 2."""\n'),
        ("", "def double(n):\n    return n * 2\n"),
    ],
)
def test_pair_without_code_scores_zero(
    service: BatchDetectionService, code_a: str, code_b: str
) -> None:
    assert _score(service, code_a, code_b) == 0.0


LONG_ENOUGH = (
    "def mean(values):\n"
    "    if not values:\n"
    "        return 0.0\n"
    "    total = 0.0\n"
    "    for value in values:\n"
    "        total += value\n"
    "    return total / len(values)\n"
)


def test_pair_with_code_still_uses_learned_score(
    service: BatchDetectionService,
) -> None:
    assert _score(service, LONG_ENOUGH, LONG_ENOUGH) > 0.9


@pytest.mark.parametrize(
    ("code_a", "code_b"),
    [
        ("x = 1\n", "y = 2\n"),
        ("print('hi')\n", "print('bye')\n"),
        ("def solve():\n    pass\n", "def main():\n    pass\n"),
        ("x = 1\n", LONG_ENOUGH),
    ],
)
def test_too_little_code_is_held_at_review(
    service: BatchDetectionService, code_a: str, code_b: str
) -> None:
    """A few tokens normalise to the same shape; that is not a critical match."""
    assert 0.0 < _score(service, code_a, code_b) <= 0.5


def test_upload_order_does_not_change_scores() -> None:
    """Pair features depend on argument order, so pairs use sorted names."""
    small = "def total(xs):\n    return sum(xs)\n"
    large = (
        small
        + "\n\ndef mean(xs):\n    if not xs:\n        return 0\n"
        + "    return total(xs) / len(xs)\n"
    )
    other = "class Stack:\n    def __init__(self):\n        self.items = []\n"
    service = BatchDetectionService()

    def scores(submissions: dict[str, str]) -> dict[frozenset[str], float]:
        results = service.compare_all_pairs(submissions, use_parallel=False)
        return {frozenset((r.file_a, r.file_b)): r.score for r in results}

    forward = scores({"a.py": small, "b.py": large, "c.py": other})
    backward = scores({"c.py": other, "b.py": large, "a.py": small})
    assert forward.keys() == backward.keys()
    for pair, score in forward.items():
        assert backward[pair] == pytest.approx(score, abs=1e-6)


def test_starter_code_overlap_is_not_escalated(
    service: BatchDetectionService,
) -> None:
    """Identical untouched starter files stay at REVIEW, not a critical match."""
    starter = (
        "def load(path):\n    with open(path) as handle:\n"
        "        return handle.read().splitlines()\n\n\n"
        "def main():\n    rows = load('data.txt')\n    print(len(rows))\n"
    )
    features = service.extractor.extract(
        starter, starter, filename_a="a.py", filename_b="b.py"
    )
    features.starter_code_overlap = 1.0
    logic_flow = _logic_flow_similarity(starter, starter)
    fused = service.fusion.fuse(features, logic_flow=logic_flow)

    score = service._primary_score(features, logic_flow, fused, starter, starter)

    assert score <= 0.5


def test_a_short_pair_says_why_it_was_held_at_review(service) -> None:
    code = "def add(a, b):\n    return a + b\n"

    (result,) = service.compare_all_pairs({"a.py": code, "b.py": code})

    assert result.score == STARTER_REVIEW_CEILING
    assert result.review_hold == "short_files"


def test_a_normal_pair_is_not_marked_as_held(service) -> None:
    code = "\n".join(
        f"def f{i}(values):\n    total = 0\n    for v in values:\n        total += v * {i}\n"
        f"    return total\n"
        for i in range(8)
    )

    (result,) = service.compare_all_pairs({"a.py": code, "b.py": code + "\n# x\n"})

    assert result.review_hold is None


def test_tied_scores_rank_in_a_stable_order() -> None:
    """Ties (every held pair is 0.5) are ordered by file names, not thread timing."""
    from src.backend.application.services.batch_detection_service import (
        ComparisonResult,
        _ranking_key,
    )

    results = [
        ComparisonResult("c.py", "d.py", 0.5, "MEDIUM"),
        ComparisonResult("a.py", "b.py", 0.5, "MEDIUM"),
        ComparisonResult("e.py", "f.py", 0.9, "CRITICAL"),
        ComparisonResult("a.py", "c.py", 0.5, "MEDIUM"),
    ]

    ranked = sorted(results, key=_ranking_key)

    assert [(r.file_a, r.file_b) for r in ranked] == [
        ("e.py", "f.py"),
        ("a.py", "b.py"),
        ("a.py", "c.py"),
        ("c.py", "d.py"),
    ]


@pytest.mark.parametrize(
    "code",
    [
        # Floor division: ``//`` is an operator in Python, not a comment.
        (
            "def middle(low, high):\n"
            "    if high > low:\n"
            "        return low + (high - low) // 2 + offset(low, high) * 3 - shift(high)\n"
            "    return high + (low - high) // 2 + offset(high, low) * 3 - shift(low)\n"
        ),
        # ``#`` inside a string is not a comment either.
        (
            "def label(count, total):\n"
            "    text = '#' + str(count) + ' of ' + str(total) + ' items, ' + str(total - count)\n"
            "    return text\n"
        ),
    ],
)
def test_python_operators_and_strings_count_as_evidence(service, code) -> None:
    """A Python file with enough code is not held as "short" because of ``//`` or ``'#'``.

    The token count cut everything after ``//`` or a ``#`` in a string as if it were
    a comment, so these files counted under the 30-token floor and a pair of them
    was capped at review with the reason "short files".
    """
    renamed = code.replace("low", "lo").replace("count", "n")

    (result,) = service.compare_all_pairs({"a.py": code, "b.py": renamed})

    assert result.review_hold is None
