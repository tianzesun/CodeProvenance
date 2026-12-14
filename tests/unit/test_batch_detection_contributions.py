"""Pair results explain the score with the model that produced it."""

import json
from pathlib import Path

from src.backend.application.services.batch_detection_service import (
    BatchDetectionService,
)
from src.backend.engines.scoring.learned_fusion import (
    ARTIFACT_VERSION,
    DEFAULT_FEATURE_NAMES,
    LearnedFusionScorer,
)

CODE_A = (
    "def mean(values):\n"
    "    if not values:\n"
    "        return 0.0\n"
    "    total = 0.0\n"
    "    for value in values:\n"
    "        total += value\n"
    "    return total / len(values)\n"
)
CODE_B = CODE_A.replace("values", "items").replace("value", "item")


def _scorer(tmp_path: Path) -> LearnedFusionScorer:
    path = tmp_path / "model.json"
    path.write_text(
        json.dumps(
            {
                "version": ARTIFACT_VERSION,
                "feature_names": list(DEFAULT_FEATURE_NAMES),
                "coefficients": [-1.0, 0.0, 0.5, 0.0, 3.0, 0.0, 1.0],
                "intercept": -2.0,
                "metadata": {"trained_at": "2026-01-01T00:00:00"},
            }
        ),
        encoding="utf-8",
    )
    return LearnedFusionScorer(artifact_path=path)


def test_results_carry_the_learned_models_terms(tmp_path: Path) -> None:
    service = BatchDetectionService()
    service.learned_scorer = _scorer(tmp_path)

    (result,) = service.compare_all_pairs({"a.py": CODE_A, "b.py": CODE_B})

    assert set(result.contributions) == set(DEFAULT_FEATURE_NAMES)
    assert result.contributions["winnowing"] == round(
        3.0 * result.features["winnowing"], 6
    )
    assert result.contributions["ast"] <= 0.0


def test_results_fall_back_to_rule_based_contributions(tmp_path: Path) -> None:
    service = BatchDetectionService()
    service.learned_scorer = LearnedFusionScorer(artifact_path=tmp_path / "none.json")

    (result,) = service.compare_all_pairs({"a.py": CODE_A, "b.py": CODE_B})

    assert "winnowing" not in result.contributions


def test_results_carry_structural_containment(tmp_path: Path) -> None:
    """The training runner reads ``result.features``, so the new input must be there."""
    service = BatchDetectionService()
    service.learned_scorer = _scorer(tmp_path)

    (result,) = service.compare_all_pairs({"a.py": CODE_A, "b.py": CODE_B})

    # CODE_B renames every identifier, which structure ignores.
    assert result.features["structural_containment"] == 1.0


def test_results_carry_function_alignment(tmp_path: Path) -> None:
    """The training runner reads ``result.features``, so the new input must be there."""
    service = BatchDetectionService()
    service.learned_scorer = _scorer(tmp_path)

    (result,) = service.compare_all_pairs({"a.py": CODE_A, "b.py": CODE_B})

    # CODE_B renames every identifier, which function alignment ignores.
    assert result.features["function_alignment"] == 1.0


def test_unparsed_languages_fall_back_to_structural_containment(tmp_path: Path) -> None:
    """No parser must not read as "no matching functions" (0.0)."""
    service = BatchDetectionService()
    service.learned_scorer = _scorer(tmp_path)

    (result,) = service.compare_all_pairs({"a.kt": CODE_A, "b.kt": CODE_B})

    assert (
        result.features["function_alignment"]
        == result.features["structural_containment"]
    )
    assert result.features["function_alignment"] > 0.5


def test_unparsed_languages_fall_back_to_lexical_structure(tmp_path: Path) -> None:
    """No parser must not read as "no shared structure" (0.0)."""
    service = BatchDetectionService()
    service.learned_scorer = _scorer(tmp_path)

    (result,) = service.compare_all_pairs({"a.kt": CODE_A, "b.kt": CODE_B})

    assert result.features["structural_containment"] > 0.5


def test_function_alignment_masks_class_shared_lines(tmp_path: Path) -> None:
    """Shared lines are deleted for every other feature but masked for function alignment.

    The class shares each function's header, so deleting those lines would leave the
    bodies outside any function and score the pair as a whole-file blur.
    """
    body = "    total = 0\n    for x in xs:\n        if x % {m} == 0:\n            total += x * {k}\n    return total\n"
    shared_header = "def compute(xs):\n"
    files = {
        f"s{i}.py": shared_header
        + body.format(m=i + 2, k=i + 3)
        + "\nprint(compute([1, 2, 3]))\n"
        for i in range(6)
    }
    service = BatchDetectionService(infer_common_code=True)
    service.learned_scorer = _scorer(tmp_path)
    service.compare_all_pairs(files, use_parallel=False)
    remover = service.starter_remover
    assert remover is not None

    a, b = files["s0.py"], files["s1.py"]
    stripped_a, _stripped_b, sources = service._without_shared_code(a, b)
    assert sources is not None
    assert sources.original_a == a and 1 in sources.removed_a
    assert "def compute" not in stripped_a
