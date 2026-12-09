"""Files below ``min_scoring_lines`` are not scored.

Measured 2026-12-08 on CoDet-M4 Python: under 15 lines the shipped score ranks
AI below human (AUC 0.436), so a number there misleads. The detector abstains,
and every surface shows the file as "not scored", never as a low score.
"""

import pytest

from src.backend.api import server
from src.backend.engines.ai import orchestrator as orchestrator_module
from src.backend.engines.ai.orchestrator import (
    TOO_SHORT_ERROR,
    AIDetectionOrchestrator,
    blend_config,
)
from src.backend.engines.ai.transformer_detector import AIDetectionLayer
from src.backend.evaluation.evidence_dossier import EvidenceDossierService

MIN_LINES = int(
    blend_config(AIDetectionOrchestrator()._blend_config())["min_scoring_lines"]
)


def _code(lines: int) -> str:
    """Python source with exactly ``lines`` lines."""
    return "\n".join(
        f"value_{index} = compute_{index}(item_{index})" for index in range(lines)
    )


def test_shipped_minimum_is_fifteen_lines() -> None:
    assert MIN_LINES == 15


def test_file_below_the_minimum_abstains() -> None:
    result = AIDetectionOrchestrator().analyze(_code(MIN_LINES - 1))

    assert result["error"] == TOO_SHORT_ERROR
    assert result["method"] == "abstained"
    assert result["signals"] == {}
    assert any("Too short to assess" in indicator for indicator in result["indicators"])


def test_file_at_the_minimum_is_scored() -> None:
    result = AIDetectionOrchestrator().analyze(_code(MIN_LINES))

    assert "error" not in result
    assert result["method"] in ("binoculars", "heuristic", "ml")


def test_near_empty_file_abstains_as_too_short() -> None:
    assert AIDetectionOrchestrator().analyze("x = 1\n")["error"] == TOO_SHORT_ERROR


def test_gate_can_be_disabled(ai_length_gate_off) -> None:
    assert "error" not in AIDetectionOrchestrator().analyze(_code(5))


def test_short_file_is_not_scored_in_the_batch_summary() -> None:
    summary = server._build_ai_detection_summary(
        {"long.py": _code(30), "short.py": _code(5)}
    )

    short = next(e for e in summary["submissions"] if e["name"] == "short.py")
    assert short["error"] == TOO_SHORT_ERROR
    assert short["status"] == "Not scored"
    assert "Too short to assess" in short["indicators"][0]
    assert summary["too_short_files"] == 1
    assert summary["failed_files"] == 0
    assert sum(summary["distribution"].values()) == 1


def test_batch_of_only_short_files_is_finished_not_failed() -> None:
    summary = server._build_ai_detection_summary({"a.py": _code(3), "b.py": _code(8)})

    assert summary["too_short_files"] == 2
    assert summary["average_score"] == 0.0
    assert sum(summary["distribution"].values()) == 0


def test_failures_still_raise_when_mixed_with_nothing_scored(monkeypatch) -> None:
    def boom(self, code, language="python"):
        raise RuntimeError("down")

    monkeypatch.setattr(orchestrator_module.AIDetectionOrchestrator, "analyze", boom)
    with pytest.raises(ValueError, match="every submitted file"):
        server._build_ai_detection_summary({"a.py": _code(30)})


def test_layer_reports_not_scored_instead_of_likely_human() -> None:
    assert AIDetectionLayer().analyze(_code(5))["decision"] == "not_scored"


def test_dossier_says_too_short_not_failed() -> None:
    dossier = EvidenceDossierService()._build_student(
        "student",
        {"name": "a.py", "ai_probability": 0.0, "error": TOO_SHORT_ERROR},
        None,
        None,
        0.5,
    )

    titles = [item.title for item in dossier.evidence]
    assert "AI likelihood not scored (too short to assess)" in titles
    assert dossier.ai_probability is None
