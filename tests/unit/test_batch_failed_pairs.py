"""A pair that raises during a parallel comparison must be reported, not dropped."""

from src.backend.application.services.batch_detection_service import (
    BatchDetectionService,
)

#: Enough submissions for the parallel path (more than 10 pairs).
_NAMES = [f"student{i}.py" for i in range(6)]


def _submissions() -> dict[str, str]:
    """Six small, distinct submissions."""
    return {
        name: f"def solve(values):\n    total = {i}\n    for v in values:\n"
        f"        total += v * {i + 1}\n    return total\n"
        for i, name in enumerate(_NAMES)
    }


def _service_failing_on(bad_pair: tuple[str, str]) -> BatchDetectionService:
    """A service whose single-pair comparison raises for ``bad_pair`` only."""
    service = BatchDetectionService()
    original = service._compare_single_pair

    def compare(submissions, fa, fb, highlighter):
        """Raise for the chosen pair, otherwise compare as usual."""
        if (fa, fb) == bad_pair:
            raise RuntimeError("engine crashed")
        return original(submissions, fa, fb, highlighter)

    service._compare_single_pair = compare
    return service


def test_failed_parallel_pair_is_listed_in_the_report() -> None:
    """The report counts and names the pair that could not be scored."""
    bad_pair = ("student1.py", "student3.py")
    service = _service_failing_on(bad_pair)

    results = service.compare_all_pairs(_submissions(), use_parallel=True, max_workers=2)
    report = service.generate_report(results)

    assert len(results) == 14, "15 pairs, one failed"
    assert report["summary"]["total_pairs"] == 14
    assert report["summary"]["failed_pairs"] == 1
    [failed] = report["failed_pairs"]
    assert (failed["file_a"], failed["file_b"]) == bad_pair
    assert failed["reason"] == "This pair could not be compared."
    assert "engine crashed" not in str(failed), "the exception stays in the server log"
    assert len(failed["error_id"]) == 12


def test_failed_pairs_reset_between_runs() -> None:
    """A second run on the same service does not inherit the first run's failures."""
    bad_pair = ("student0.py", "student5.py")
    service = _service_failing_on(bad_pair)
    service.compare_all_pairs(_submissions(), use_parallel=True, max_workers=2)

    service._compare_single_pair = BatchDetectionService._compare_single_pair.__get__(service)
    results = service.compare_all_pairs(_submissions(), use_parallel=True, max_workers=2)

    assert len(results) == 15
    assert service.generate_report(results)["failed_pairs"] == []
