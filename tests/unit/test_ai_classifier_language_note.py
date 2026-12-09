"""A score made without the classifier says so.

The code LM scores Python only, so for Java, C++ or JS the ensemble drops the
classifier (``feature_mismatch``). Those scores rest on heuristics alone and no
measured accuracy figure covers them, so the result must carry a note.
"""

from typing import Any

import pytest

from src.backend.engines.ai.orchestrator import AIDetectionOrchestrator

NOTE = "Classifier not applied to this language"

JAVA = """\
public class Main {
    public static void main(String[] args) {
        int total = 0;
        for (int i = 0; i < 10; i++) {
            total += i;
        }
        System.out.println(total);
    }
}
"""


pytestmark = pytest.mark.usefixtures("ai_length_gate_off")


class _StubEnsemble:
    """Returns a heuristic-mode result with the given classifier status."""

    def __init__(self, status: str) -> None:
        self.status = status

    def score(self, code: str, **_: Any) -> dict[str, Any]:
        return {
            "ai_probability": 0.2,
            "mode": "heuristic",
            "signals": {"ast": 0.2, "perplexity": 0.2, "burstiness": 0.2},
            "classifier": None,
            "classifier_status": self.status,
        }


def _indicators(status: str) -> list[str]:
    orchestrator = AIDetectionOrchestrator()
    orchestrator._ensemble = _StubEnsemble(status)
    orchestrator._ensemble_attempted = True
    return orchestrator.analyze(JAVA, language="java")["indicators"]


def test_dropped_classifier_is_disclosed() -> None:
    """``feature_mismatch`` adds the reviewer-facing note."""
    assert any(NOTE in indicator for indicator in _indicators("feature_mismatch"))


def test_no_note_when_the_classifier_was_never_trained() -> None:
    """A deployment without a classifier is not a language limitation."""
    assert not any(NOTE in indicator for indicator in _indicators("missing"))
