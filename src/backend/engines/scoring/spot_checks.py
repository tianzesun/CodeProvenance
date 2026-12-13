"""Spot checks: a few pairs just below the flag threshold, chosen at random for review.

Instructors look at flagged pairs, so a copy the model scores under the threshold
never gets a decision, and the review export (``scripts/export_review_holdout.py``)
cannot count it. Each analysis therefore marks a small random sample of the pairs in
the window just below the threshold for review. That is where a missed copy is most
likely and what a threshold change would move. Far below it almost every pair is
unrelated code, and the copies there keep no signal a similarity tool can use
(``docs/BENCHMARK_WORK.md`` § 1.3), so sampling there would cost reviews and find
nothing.

The sample is a pure function of the job id and its scored pairs, so the results page
and the export agree on it without storing anything. Each chosen pair carries its
inclusion probability (sample size / pairs in the window), so what reviewers find can
be weighted back up to the whole window.
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any

#: Pairs chosen per analysis.
SPOT_CHECK_COUNT = 5
#: How far below the flag threshold the window reaches.
SPOT_CHECK_WINDOW = 0.20


def _score(result: dict[str, Any]) -> float | None:
    """A result's score as a finite float, or ``None``."""
    try:
        value = float(result.get("score"))
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def spot_checks(
    job_id: str,
    results: list[dict[str, Any]],
    threshold: float,
    count: int = SPOT_CHECK_COUNT,
    window: float = SPOT_CHECK_WINDOW,
) -> dict[tuple[str, str], float]:
    """The pairs chosen for a spot check, with each one's inclusion probability.

    Args:
        job_id: The analysis id; it seeds the draw, so a job always gets the same pairs.
        results: The job's scored pairs (``file_a``, ``file_b``, ``score``).
        threshold: The job's flag threshold; pairs at or above it are already flagged.
        count: How many pairs to choose.
        window: How far below the threshold to draw from.

    Returns:
        ``{(min(file_a, file_b), max(file_a, file_b)): probability}``; empty when no
        pair falls in the window.
    """
    # Rounded: 0.65 - 0.2 is 0.45000000000000007, which left a stored 0.450 out.
    lower = round(threshold - window, 9)
    zone = sorted(
        {
            (min(a, b), max(a, b))
            for r in results
            if isinstance(r, dict)
            and (a := r.get("file_a"))
            and (b := r.get("file_b"))
            and a != b
            and (score := _score(r)) is not None
            and lower <= score < threshold
        }
    )
    if not zone or count <= 0:
        return {}
    digest = hashlib.sha256(f"spot-check:{job_id}".encode()).digest()
    chosen = random.Random(int.from_bytes(digest[:8], "big")).sample(
        zone, min(count, len(zone))
    )
    probability = len(chosen) / len(zone)
    return {pair: probability for pair in chosen}
