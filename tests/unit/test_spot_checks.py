"""Spot checks: a stable random sample from just below the flag threshold."""

from scripts.export_review_holdout import build_class
from src.backend.engines.scoring.spot_checks import SPOT_CHECK_COUNT, spot_checks


def _results(scores: dict[tuple[str, str], float]) -> list[dict]:
    return [{"file_a": a, "file_b": b, "score": s} for (a, b), s in scores.items()]


def _many(n: int, score: float) -> dict[tuple[str, str], float]:
    return {(f"s{i:03d}.py", f"t{i:03d}.py"): score for i in range(n)}


def test_only_pairs_just_below_the_threshold_are_drawn() -> None:
    """At the threshold is already flagged; below the window is out of scope."""
    scores = {
        ("a.py", "b.py"): 0.50,  # flagged
        ("a.py", "c.py"): 0.49,
        ("a.py", "d.py"): 0.30,  # the window's lower edge is included
        ("a.py", "e.py"): 0.29,
        ("a.py", "f.py"): 0.05,
    }
    chosen = spot_checks("job-1", _results(scores), threshold=0.5)
    assert set(chosen) == {("a.py", "c.py"), ("a.py", "d.py")}
    assert set(chosen.values()) == {1.0}


def test_the_lower_edge_is_included_whatever_the_threshold() -> None:
    """0.65 - 0.2 is 0.45000000000000007 in floating point, and stored scores are
    rounded to three decimals, so a pair at exactly 0.450 was left out of the
    window (and every other pair's inclusion probability was overstated)."""
    for threshold, edge in ((0.65, 0.45), (0.8, 0.6), (0.55, 0.35)):
        scores = {("a.py", "b.py"): edge, ("a.py", "c.py"): threshold - 0.01}
        chosen = spot_checks("job-1", _results(scores), threshold=threshold)
        assert set(chosen) == {("a.py", "b.py"), ("a.py", "c.py")}, threshold


def test_the_draw_is_stable_and_ignores_result_order() -> None:
    """The results page and the export must pick the same pairs for a job."""
    results = _results(_many(40, 0.4))
    first = spot_checks("job-1", results, 0.5)
    assert first == spot_checks("job-1", list(reversed(results)), 0.5)
    assert len(first) == SPOT_CHECK_COUNT
    assert set(first.values()) == {SPOT_CHECK_COUNT / 40}
    others = [set(spot_checks(f"job-{k}", results, 0.5)) for k in range(2, 8)]
    assert any(picked != set(first) for picked in others)


def test_pairs_are_keyed_the_same_whichever_way_round() -> None:
    """(b, a) in the results is the pair (a, b)."""
    assert spot_checks(
        "j", [{"file_a": "z.py", "file_b": "a.py", "score": 0.4}], 0.5
    ) == {("a.py", "z.py"): 1.0}


def test_bad_rows_and_empty_windows_choose_nothing() -> None:
    """Unscored, self or malformed rows are skipped; an empty window is empty."""
    junk = [
        {"file_a": "a.py", "file_b": "a.py", "score": 0.4},
        {"file_a": "a.py", "file_b": "b.py", "score": "n/a"},
        {"file_a": "a.py", "file_b": "c.py", "score": float("nan")},
        {"file_a": "a.py", "score": 0.4},
        "not a dict",
    ]
    assert spot_checks("j", junk, 0.5) == {}
    assert spot_checks("j", _results({("a.py", "b.py"): 0.9}), 0.5) == {}
    assert spot_checks("j", _results({("a.py", "b.py"): 0.4}), 0.5, count=0) == {}


def test_the_job_response_marks_spot_checks_without_touching_the_job() -> None:
    """Only the sampled pairs gain ``spot_check``; the stored job is left alone."""
    from src.backend.api.server import _with_spot_checks

    job = {"id": "job-1", "threshold": 0.5, "results": _results(_many(12, 0.4))}
    job["results"].append({"file_a": "x.py", "file_b": "y.py", "score": 0.9})
    marked = _with_spot_checks(job)
    flagged = [r for r in marked["results"] if r.get("spot_check")]
    assert len(flagged) == SPOT_CHECK_COUNT
    assert all(r["score"] < 0.5 for r in flagged)
    assert not any("spot_check" in r for r in job["results"])
    assert _with_spot_checks({"id": "job-2", "results": []}) == {
        "id": "job-2",
        "results": [],
    }


def test_the_export_tags_reviewed_spot_checks_with_their_probability() -> None:
    """A reviewed spot check says so in its notes; unreviewed ones are counted."""
    sources = {"ann.py": "print(1)\n", "bob.py": "print(2)\n", "cy.py": "print(3)\n"}
    exported = build_class(
        "job-1",
        sources,
        [],
        {},
        statuses={("ann.py", "bob.py"): "dismissed", ("ann.py", "cy.py"): "confirmed"},
        sampled={("ann.py", "bob.py"): 0.125, ("bob.py", "cy.py"): 0.125},
    )
    assert exported.rows == [
        (
            "submission001.py",
            "submission002.py",
            0,
            "status:dismissed;sample:spot_check;p=0.125000",
        ),
        ("submission001.py", "submission003.py", 1, "status:confirmed"),
    ]
    assert (exported.spot_checks, exported.spot_checks_labelled) == (2, 1)
