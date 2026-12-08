"""Train the production learned-fusion scoring model on combined datasets.

Fits a logistic classifier over the seven production similarity features
(ast, fingerprint, embedding, ngram, winnowing, logic_flow, coverage) on the
combined labelled pairs, evaluates it with grouped cross-validation that never
puts the same code on both sides of a split, and writes the version-1 JSON
artifact consumed by :class:`LearnedFusionScorer` in ``BatchDetectionService``.

The rule-based production score is measured on the same pairs as the baseline,
so the report shows the uplift the learned model provides before the artifact
replaces the rule-based path.

Datasets differ in what a label means, and the difference matters:

* ``IR-Plag-Dataset``, ``conplag`` and ``kaggle_student_code`` describe pairs of
  *same-assignment* submissions. Their negatives are the hard, product-relevant
  ones: two independent solutions of the same problem.
* ``poolc_600k_python`` labels every pair of accepted solutions to the same
  competitive-programming problem as ``similar`` and every cross-problem pair as
  ``different``. Its positives add Python and short-file diversity, but its
  negatives are trivial; ``poolc_negative_ratio`` (default 0) decides how many
  of them are admitted at all.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import logging
import random
import re
import subprocess
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from src.backend.benchmark.runners.engine_evaluation_runner import LabeledPair
from src.backend.engines.scoring.learned_fusion import (
    ARTIFACT_NAME,
    ARTIFACT_VERSION,
    DEFAULT_FEATURE_NAMES,
    LEARNED_INPUT_NAMES,
    MODELS_DIR,
)

logger = logging.getLogger(__name__)

SUPPORTED_DATASETS: tuple[str, ...] = (
    "IR-Plag-Dataset",
    "conplag",
    "kaggle_student_code",
    "poolc_600k_python",
    "progpedia_copies_python",
)

#: Corpora in the classroom layout (``<problem>/submissions`` + ``pairs.csv``) built by
#: ``benchmark.generators.classroom_copies``; each problem folder is one CV group.
CLASSROOM_LAYOUT_DATASETS: dict[str, str] = {"progpedia_copies_python": "python"}
MODEL_DESCRIPTION = "LogisticRegression(class_weight=balanced)"
NON_NEGATIVE_MODEL_DESCRIPTION = "LogisticRegression(class_weight=balanced, coef>=0)"


class NonNegativeLogisticRegression:
    """Logistic regression whose feature weights cannot go below zero.

    Same objective as scikit-learn's ``LogisticRegression(C=1, penalty="l2")``
    (balanced class weights plus optional sample weights), minimised with the
    weights bounded at zero and the intercept free. A similarity feature can then
    only raise a score, never lower it, so a near-copy cannot be pulled down by
    two correlated features cancelling each other out, and every contribution the
    results page shows is non-negative.
    """

    def __init__(self, class_weight: str | None = "balanced", c: float = 1.0) -> None:
        """Configure the fit (``class_weight`` is ``"balanced"`` or None)."""
        self.class_weight = class_weight
        self.c = c
        self.coef_: Any = None
        self.intercept_: Any = None

    def fit(
        self,
        matrix: Sequence[Sequence[float]],
        labels: Sequence[int],
        sample_weight=None,
    ) -> NonNegativeLogisticRegression:
        """Fit by L-BFGS-B with every weight bounded at zero."""
        import numpy as np
        from scipy.optimize import minimize

        x = np.asarray(matrix, dtype=float)
        y = np.asarray(labels, dtype=float)
        weights = (
            np.ones(len(y))
            if sample_weight is None
            else np.asarray(sample_weight, float)
        )
        if self.class_weight == "balanced":
            positives = max(1.0, float(y.sum()))
            negatives = max(1.0, float(len(y) - y.sum()))
            weights = weights * np.where(
                y == 1, len(y) / (2 * positives), len(y) / (2 * negatives)
            )
        width = x.shape[1]

        def objective(theta):
            coef, intercept = theta[:width], theta[width]
            z = np.clip(x @ coef + intercept, -30.0, 30.0)
            p = 1.0 / (1.0 + np.exp(-z))
            loss = -(
                weights * (y * np.log(p + 1e-12) + (1 - y) * np.log(1 - p + 1e-12))
            ).sum()
            residual = weights * (p - y)
            gradient = np.concatenate(
                [self.c * (x.T @ residual) + coef, [self.c * residual.sum()]]
            )
            return self.c * loss + 0.5 * coef @ coef, gradient

        result = minimize(
            objective,
            np.zeros(width + 1),
            jac=True,
            method="L-BFGS-B",
            bounds=[(0.0, None)] * width + [(None, None)],
        )
        self.coef_ = np.asarray([result.x[:width]])
        self.intercept_ = np.asarray([result.x[width]])
        return self

    def decision_function(self, matrix: Sequence[Sequence[float]]):
        """Log-odds for each row."""
        import numpy as np

        return np.asarray(matrix, dtype=float) @ self.coef_[0] + self.intercept_[0]

    def predict_proba(self, matrix: Sequence[Sequence[float]]):
        """``[[P(innocent), P(copy)], ...]`` like scikit-learn."""
        import numpy as np

        p = 1.0 / (1.0 + np.exp(-np.clip(self.decision_function(matrix), -30.0, 30.0)))
        return np.column_stack([1.0 - p, p])


#: PoolC holds ~600k pairs; extraction costs seconds per pair, so an unbounded
#: PoolC run is never useful. Used when the operator gives no explicit cap.
DEFAULT_POOLC_MAX_PAIRS = 20_000

#: Bump when the extracted feature values change meaning; it invalidates caches.
FEATURE_CACHE_VERSION = 1

#: File extension per corpus language, so the file-type classifier and the
#: language-specific engines see the right language.
LANGUAGE_EXTENSIONS: dict[str, str] = {
    "java": ".java",
    "python": ".py",
    "py": ".py",
    "c": ".c",
    "cpp": ".cpp",
    "c++": ".cpp",
    "javascript": ".js",
    "js": ".js",
}


@dataclass
class FeatureCacheCheckReport:
    """Result of re-extracting a sample of cached rows and comparing them.

    A feature cache is only valid while the code that produced it produces the
    same numbers. The cache key covers the code and ``FEATURE_CACHE_VERSION``
    but not the embedding model, so a cache built before a model swap can keep
    serving old rows. This report makes that visible without discarding the
    cache: it re-extracts a handful of pairs and reports the disagreement.
    """

    cache_path: str
    recipe: str
    cached_entries: int
    sampled_pairs: int
    compared_values: int
    max_abs_diff: float
    per_feature_max: dict[str, float] = field(default_factory=dict)
    mismatched_pairs: list[str] = field(default_factory=list)
    tolerance: float = 1e-6

    @property
    def stale(self) -> bool:
        """True when any compared value exceeded the tolerance."""
        return self.max_abs_diff > self.tolerance

    def to_json_dict(self) -> dict[str, Any]:
        """Convert to a JSON-safe dictionary."""
        payload = asdict(self)
        payload["stale"] = self.stale
        return payload


@dataclass
class LearnedFusionReport:
    """Serializable report for the learned fusion training workflow."""

    generated_at: str
    train_datasets: list[str]
    pair_count: int
    positive_pairs: int
    negative_pairs: int
    feature_names: list[str]
    production_fused_auc: float
    production_fused_f1_best: float
    production_fused_threshold: float
    cv_mode: str
    cv_auc: float
    cv_f1_best: float
    cv_threshold: float
    cv_fold_count: int
    coefficient_weights: dict[str, float]
    intercept: float
    artifact_path: str
    per_dataset_auc: dict[str, float] = field(default_factory=dict)
    per_dataset_production_auc: dict[str, float] = field(default_factory=dict)
    pairs_per_dataset: dict[str, int] = field(default_factory=dict)
    cv_notes: str = ""
    runtime_seconds: float = 0.0

    def to_json_dict(self) -> dict[str, Any]:
        """Convert to a JSON-safe dictionary."""
        return asdict(self)

    def save_json(self, path: Path) -> Path:
        """Write JSON report to disk."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_json_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def save_markdown(self, path: Path) -> Path:
        """Write Markdown report to disk."""
        path.parent.mkdir(parents=True, exist_ok=True)
        lines: list[str] = [
            "# Learned Fusion Training Report",
            "",
            f"- Generated: `{self.generated_at}`",
            f"- Train datasets: `{', '.join(self.train_datasets)}`",
            (
                f"- Pairs: `{self.pair_count}` "
                f"({self.positive_pairs} positive, {self.negative_pairs} negative)"
            ),
            f"- Features: `{', '.join(self.feature_names)}`",
            "",
            f"## Cross-Validation ({self.cv_mode})",
            "",
            "| Scorer | AUC-ROC | Best F1 | Threshold |",
            "| --- | ---: | ---: | ---: |",
            (
                f"| Production fused (rule) | {self.production_fused_auc:.4f} | "
                f"{self.production_fused_f1_best:.4f} | "
                f"{self.production_fused_threshold:.2f} |"
            ),
            (
                f"| Learned fusion (out-of-fold) | {self.cv_auc:.4f} | "
                f"{self.cv_f1_best:.4f} | {self.cv_threshold:.2f} |"
            ),
            "",
            f"- Folds that could be trained: `{self.cv_fold_count}`",
            f"- Notes: {self.cv_notes}",
        ]
        if self.per_dataset_auc or self.pairs_per_dataset:
            lines.extend(
                [
                    "",
                    "### Per-Dataset Breakdown",
                    "",
                    "| Dataset | Pairs | Rule AUC | Out-of-fold AUC |",
                    "| --- | ---: | ---: | ---: |",
                ]
            )
            dataset_names = sorted(
                set(self.per_dataset_auc) | set(self.pairs_per_dataset)
            )
            for dataset_name in dataset_names:
                rule_auc = self.per_dataset_production_auc.get(dataset_name)
                cv_auc = self.per_dataset_auc.get(dataset_name)
                rule_text = "-" if rule_auc is None else f"{rule_auc:.4f}"
                cv_text = "-" if cv_auc is None else f"{cv_auc:.4f}"
                lines.append(
                    f"| {dataset_name} | {self.pairs_per_dataset.get(dataset_name, 0)} "
                    f"| {rule_text} | {cv_text} |"
                )
        lines.extend(
            [
                "",
                "## Learned Coefficients",
                "",
                "| Feature | Weight |",
                "| --- | ---: |",
            ]
        )
        for feature_name in self.feature_names:
            lines.append(
                f"| {feature_name} | "
                f"{self.coefficient_weights.get(feature_name, 0.0):.4f} |"
            )
        lines.extend(
            [
                f"| _intercept_ | {self.intercept:.4f} |",
                "",
                f"- Artifact: `{self.artifact_path}`",
                "",
                (
                    "Removing the artifact reverts production scoring to the "
                    "rule-based path."
                ),
            ]
        )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


class LearnedFusionTrainingRunner:
    """Train the learned fusion scorer on combined labeled datasets."""

    def __init__(
        self,
        output_dir: Path,
        dataset_roots: list[Path] | None = None,
        threshold_step: float = 0.02,
        seed: int = 42,
        max_pairs_per_dataset: int | None = None,
        cv_folds: int = 0,
        poolc_negative_ratio: float = 0.0,
        cache_path: Path | None = None,
        dataset_weighting: str = "proportional",
        prewarm_embeddings: bool = True,
        feature_names: Sequence[str] | None = None,
        fold_artifact_dir: Path | None = None,
        non_negative: bool = False,
    ) -> None:
        """Initialize the training runner.

        Args:
            output_dir: Directory for JSON/Markdown training reports.
            dataset_roots: Roots to search for labeled datasets; defaults to
                ``data/datasets`` and ``data/bigger_datasets``.
            threshold_step: Step size for the best-F1 threshold sweep.
            seed: Random seed for the logistic classifier, the sampling and the
                fold assignment.
            max_pairs_per_dataset: Optional per-dataset cap. PoolC alone holds
                ~600k pairs, so a cap keeps a run's feature extraction bounded;
                sampling stays balanced between classes when both are present.
            cv_folds: Number of grouped folds for cross-validation. ``0`` keeps
                the original leave-one-group-out scheme; any value >= 2 uses a
                grouped k-fold, which is the only affordable option once a
                corpus contributes hundreds of groups.
            poolc_negative_ratio: Admit at most ``ratio * positives`` PoolC
                cross-problem pairs (its negatives are different problems, not
                independent solutions of the same one). ``0`` uses positives
                only.
            cache_path: Optional JSONL feature cache. Extraction is the
                expensive step (the embedding feature dominates), so a cache
                lets a long run resume and lets alternative training mixes be
                scored without re-extracting.
            dataset_weighting: ``"proportional"`` lets every pair count once, so
                a large corpus dominates the fit. ``"equal"`` gives each corpus
                the same total weight, which keeps the small, product-realistic
                corpora relevant when PoolC is in the mix.
            prewarm_embeddings: Encode each distinct submission once before
                pairwise scoring. Pairwise calls hand the model two texts at a
                time, so a GPU pass runs at two sequences; warming up front at
                ``EMBEDDING_BATCH_SIZE`` fills it. The cached vectors are the
                same files the per-pair path reads, so scores are unchanged.
            feature_names: Inputs the model is fitted on, a subset of
                ``LEARNED_INPUT_NAMES``; defaults to the shipped feature set.
            fold_artifact_dir: When set, every cross-validation fold's model is
                written here as an artifact, with ``folds.json`` mapping each
                held-out group to its file. Class evaluation uses them to score
                a training corpus out of fold.
            non_negative: Keep every feature weight at or above zero
                (:class:`NonNegativeLogisticRegression`).
        """
        if dataset_weighting not in {"proportional", "equal"}:
            raise ValueError(
                "dataset_weighting must be 'proportional' or 'equal', got "
                f"{dataset_weighting!r}"
            )
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.dataset_roots = dataset_roots or self._default_dataset_roots()
        self.threshold_step = threshold_step
        self.seed = seed
        self.max_pairs_per_dataset = max_pairs_per_dataset
        self.cv_folds = cv_folds
        self.poolc_negative_ratio = poolc_negative_ratio
        self.cache_path = Path(cache_path) if cache_path else None
        self.dataset_weighting = dataset_weighting
        self.prewarm_embeddings = prewarm_embeddings
        self.feature_names: list[str] = list(feature_names or DEFAULT_FEATURE_NAMES)
        unknown = [
            name for name in self.feature_names if name not in LEARNED_INPUT_NAMES
        ]
        if unknown or len(set(self.feature_names)) != len(self.feature_names):
            raise ValueError(
                f"feature_names must be distinct names from {LEARNED_INPUT_NAMES}, "
                f"got {self.feature_names}"
            )
        self.fold_artifact_dir = Path(fold_artifact_dir) if fold_artifact_dir else None
        self.non_negative = non_negative
        self._fold_models: dict[str, tuple[dict[str, float], float]] = {}

    def run(
        self,
        enabled_datasets: list[str] | None = None,
        artifact_path: Path | None = None,
    ) -> LearnedFusionReport:
        """Execute the training workflow and write the model artifact.

        Args:
            enabled_datasets: Datasets to train on; defaults to all supported.
            artifact_path: Where to write the JSON artifact; defaults to the
                production models directory consumed at scoring time.

        Returns:
            The populated training report.

        Raises:
            FileNotFoundError: When no requested dataset is present locally.
        """
        started = time.time()
        datasets = list(enabled_datasets or SUPPORTED_DATASETS)
        unsupported = [name for name in datasets if name not in SUPPORTED_DATASETS]
        if unsupported:
            raise ValueError(f"Unsupported training datasets: {', '.join(unsupported)}")

        pairs = self._load_pairs(datasets)
        if not pairs:
            raise FileNotFoundError(
                "No labeled pairs found; checked roots: "
                + ", ".join(str(root) for root in self.dataset_roots)
            )

        rows = self._extract_feature_rows(pairs)
        labels = [pair.label for pair in pairs]
        groups = [self._group_key(pair) for pair in pairs]
        sample_weights = self._sample_weights(pairs)

        production_scores = [row["raw_score"] for row in rows]
        production_auc = self._auc(production_scores, labels)
        production_best = self._best_threshold(production_scores, labels)

        if self.cv_folds and self.cv_folds >= 2:
            oof_by_index, fold_count = self._group_kfold_cross_validate(
                rows, labels, groups, self.cv_folds, sample_weights
            )
            cv_mode = f"grouped {self.cv_folds}-fold"
        else:
            oof_by_index, fold_count = self._logo_cross_validate(
                rows, labels, groups, sample_weights
            )
            cv_mode = "leave-one-group-out"

        oof_indices = sorted(oof_by_index)
        cv_scores = [oof_by_index[index] for index in oof_indices]
        cv_labels = [labels[index] for index in oof_indices]
        cv_auc = self._auc(cv_scores, cv_labels)
        cv_best = self._best_threshold(cv_scores, cv_labels)
        per_dataset_auc = self._auc_per_dataset(oof_by_index, labels, pairs)
        per_dataset_production_auc = self._auc_per_dataset(
            {index: score for index, score in enumerate(production_scores)},
            labels,
            pairs,
        )
        pairs_per_dataset = self._count_per_dataset(pairs)

        fold_models = dict(self._fold_models)
        coefficient_weights, intercept = self._fit_final_model(
            rows, labels, sample_weights
        )
        provenance = self._provenance(pairs, rows)

        target_path = (
            Path(artifact_path) if artifact_path else MODELS_DIR / ARTIFACT_NAME
        )
        self._write_artifact(
            target_path,
            datasets,
            pairs,
            coefficient_weights,
            intercept,
            production_auc,
            cv_auc,
            cv_best,
            cv_mode=cv_mode,
            pairs_per_dataset=pairs_per_dataset,
            extra_metadata=provenance,
        )
        if self.fold_artifact_dir is not None:
            self._write_fold_artifacts(
                fold_models,
                datasets,
                pairs,
                groups,
                production_auc,
                cv_auc,
                cv_best,
                cv_mode,
                pairs_per_dataset,
                provenance,
            )

        report = LearnedFusionReport(
            generated_at=datetime.now().isoformat(timespec="seconds"),
            train_datasets=datasets,
            pair_count=len(pairs),
            positive_pairs=sum(labels),
            negative_pairs=sum(1 for label in labels if label == 0),
            feature_names=list(self.feature_names),
            production_fused_auc=round(production_auc, 4),
            production_fused_f1_best=round(production_best["f1"], 4),
            production_fused_threshold=round(production_best["threshold"], 4),
            cv_mode=cv_mode,
            cv_auc=round(cv_auc, 4),
            cv_f1_best=round(cv_best["f1"], 4),
            cv_threshold=round(cv_best["threshold"], 4),
            cv_fold_count=fold_count,
            coefficient_weights=coefficient_weights,
            intercept=intercept,
            artifact_path=str(target_path),
            per_dataset_auc={
                name: round(value, 4) for name, value in per_dataset_auc.items()
            },
            per_dataset_production_auc={
                name: round(value, 4)
                for name, value in per_dataset_production_auc.items()
            },
            pairs_per_dataset=pairs_per_dataset,
            cv_notes=self._cv_notes(cv_mode, datasets),
            runtime_seconds=round(time.time() - started, 2),
        )

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        report.save_json(self.output_dir / f"learned_fusion_report_{stamp}.json")
        report.save_markdown(self.output_dir / f"learned_fusion_report_{stamp}.md")
        return report

    # ------------------------------------------------------------------
    # Dataset loading
    # ------------------------------------------------------------------

    @staticmethod
    def _default_dataset_roots() -> list[Path]:
        """Return the default dataset search roots."""
        repo_root = Path(__file__).resolve().parents[4]
        return [
            repo_root / "data" / "datasets",
            repo_root / "data" / "bigger_datasets",
        ]

    def _find_dataset_dir(self, dataset_name: str) -> Path:
        """Locate one dataset directory across the configured roots."""
        for root in self.dataset_roots:
            candidate = root / dataset_name
            if candidate.exists():
                return candidate
        raise FileNotFoundError(
            f"Dataset {dataset_name} not found under: "
            + ", ".join(str(root) for root in self.dataset_roots)
        )

    def load_pairs(self, dataset_names: list[str]) -> list[LabeledPair]:
        """Load labeled pairs from every requested corpus.

        Public entry point shared with the engine-evaluation harness so that a
        comparison run scores exactly the pairs (and labels) a training run
        would use, instead of maintaining a second, drifting pair builder.
        """
        return self._load_pairs(dataset_names)

    def _load_pairs(self, dataset_names: list[str]) -> list[LabeledPair]:
        """Load labeled pairs from every requested dataset."""
        all_pairs: list[LabeledPair] = []
        for dataset_name in dataset_names:
            if dataset_name == "IR-Plag-Dataset":
                pairs = self._load_ir_plag_pairs()
            elif dataset_name == "conplag":
                pairs = self._load_conplag_pairs()
            elif dataset_name == "kaggle_student_code":
                pairs = self._load_kaggle_pairs()
            elif dataset_name == "poolc_600k_python":
                pairs = self._load_poolc_pairs()
            elif dataset_name in CLASSROOM_LAYOUT_DATASETS:
                pairs = self._load_classroom_layout_pairs(dataset_name)
            else:  # pragma: no cover - guarded by run()
                raise ValueError(f"Unsupported training dataset: {dataset_name}")
            pairs = self._limit_pairs(pairs)
            logger.info(
                "Loaded %s pairs for %s (%s positive)",
                len(pairs),
                dataset_name,
                sum(pair.label for pair in pairs),
            )
            all_pairs.extend(pairs)
        return all_pairs

    def _load_ir_plag_pairs(self) -> list[LabeledPair]:
        """Load every IR-Plag case as original-vs-other labeled pairs."""
        root = self._find_dataset_dir("IR-Plag-Dataset")
        pairs: list[LabeledPair] = []
        for case_dir in sorted(root.glob("case-*")):
            original_files = sorted((case_dir / "original").glob("*.java"))
            if not original_files:
                logger.warning("No original file for %s", case_dir.name)
                continue
            original_code = self._read_code(original_files[0])
            for role, sub_dir, label in (
                ("plag", "plagiarized", 1),
                ("non", "non-plagiarized", 0),
            ):
                for other_path in sorted((case_dir / sub_dir).rglob("*.java")):
                    pairs.append(
                        LabeledPair(
                            pair_id=(
                                f"{case_dir.name}:{role}:"
                                f"{other_path.parent.name}:{other_path.name}"
                            ),
                            code_a=original_code,
                            code_b=self._read_code(other_path),
                            label=label,
                            metadata={
                                "dataset": "IR-Plag-Dataset",
                                "case": case_dir.name,
                                "role": role,
                            },
                        )
                    )
        return pairs

    def _load_conplag_pairs(self) -> list[LabeledPair]:
        """Load ConPlag pairs from the train and test pair lists."""
        root = self._find_dataset_dir("conplag")
        pair_ids: list[str] = []
        for split_file in ("train_pairs.csv", "test_pairs.csv"):
            split_path = root / "versions" / split_file
            if not split_path.exists():
                logger.warning("Missing ConPlag split file %s", split_path)
                continue
            with split_path.open("r", encoding="utf-8") as handle:
                pair_ids.extend(
                    row[0].strip()
                    for row in csv.reader(handle)
                    if row and row[0].strip()
                )

        label_lookup: dict[str, dict[str, str]] = {}
        labels_path = root / "versions" / "labels.csv"
        with labels_path.open("r", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                label_lookup[f"{row['sub1']}_{row['sub2']}"] = row
                label_lookup[f"{row['sub2']}_{row['sub1']}"] = row

        pairs: list[LabeledPair] = []
        version_dir = root / "versions" / "version_1"
        for pair_id in pair_ids:
            pair_dir = version_dir / pair_id
            code_files = sorted(pair_dir.glob("*.java"))
            if len(code_files) != 2:
                logger.warning("Skipping malformed ConPlag pair %s", pair_id)
                continue
            label_row = label_lookup.get(pair_id)
            if label_row is None:
                logger.warning("Missing label for ConPlag pair %s", pair_id)
                continue
            pairs.append(
                LabeledPair(
                    pair_id=pair_id,
                    code_a=self._read_code(code_files[0]),
                    code_b=self._read_code(code_files[1]),
                    label=int(label_row["verdict"]),
                    metadata={
                        "dataset": "conplag",
                        "problem": label_row["problem"],
                    },
                )
            )
        return pairs

    def _load_kaggle_pairs(self) -> list[LabeledPair]:
        """Load the labelled same-classroom student pairs.

        These are Python submissions from one class, so every pair is two
        solutions of the same assignment: the negatives are the hard
        false-positive case the product actually faces.
        """
        root = self._find_dataset_dir("kaggle_student_code")
        csv_path = root / "cheating_dataset.csv"
        if not csv_path.exists():
            raise FileNotFoundError(f"Missing Kaggle pair list: {csv_path}")
        pairs: list[LabeledPair] = []
        with csv_path.open("r", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                file_a = (row.get("File_1") or "").strip()
                file_b = (row.get("File_2") or "").strip()
                path_a, path_b = root / file_a, root / file_b
                if (
                    not file_a
                    or not file_b
                    or not path_a.exists()
                    or not path_b.exists()
                ):
                    logger.warning(
                        "Skipping Kaggle pair with missing files: %s / %s",
                        file_a,
                        file_b,
                    )
                    continue
                pairs.append(
                    LabeledPair(
                        pair_id=f"{file_a}::{file_b}",
                        code_a=self._read_code(path_a),
                        code_b=self._read_code(path_b),
                        label=int(row.get("Label") or 0),
                        language="python",
                        metadata={
                            "dataset": "kaggle_student_code",
                            "group": "classroom",
                        },
                    )
                )
        return pairs

    def _load_classroom_layout_pairs(self, dataset_name: str) -> list[LabeledPair]:
        """Labelled pairs of a generated classroom corpus, minus its held-out recipes.

        Copies made with a recipe listed in the corpus's ``metadata.json`` under
        ``held_out_recipes`` are left out of training and kept for evaluation, so a
        class evaluation can show whether the model caught a disguise it never saw.
        """
        from src.backend.benchmark.generators.classroom_copies import (
            held_out_recipes,
            recipe_of,
        )

        root = self._find_dataset_dir(dataset_name)
        held_out = held_out_recipes(root)
        language = CLASSROOM_LAYOUT_DATASETS[dataset_name]
        pairs: list[LabeledPair] = []
        skipped = 0
        for folder in sorted(p for p in root.iterdir() if p.is_dir()):
            submissions = folder / "submissions"
            pairs_csv = folder / "pairs.csv"
            if not (submissions.is_dir() and pairs_csv.exists()):
                continue
            with open(pairs_csv, newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle):
                    notes = row.get("notes", "")
                    if recipe_of(notes) in held_out:
                        skipped += 1
                        continue
                    path_a = submissions / row["file_a"].strip()
                    path_b = submissions / row["file_b"].strip()
                    if not (path_a.exists() and path_b.exists()):
                        continue
                    pairs.append(
                        LabeledPair(
                            pair_id=f"{folder.name}:{path_a.name}:{path_b.name}",
                            code_a=self._read_code(path_a),
                            code_b=self._read_code(path_b),
                            label=int(row["label"]),
                            language=language,
                            metadata={
                                "dataset": dataset_name,
                                "problem": folder.name,
                                "notes": notes,
                            },
                        )
                    )
        if skipped:
            logger.info(
                "%s: %s held-out copies (%s) kept out of training",
                dataset_name,
                skipped,
                ", ".join(sorted(held_out)),
            )
        return pairs

    def _load_poolc_pairs(self) -> list[LabeledPair]:
        """Load a balanced PoolC sample of Python competitive-programming pairs.

        PoolC marks every pair of solutions to the same problem ``similar`` and
        every cross-problem pair ``different``. Only the positives describe the
        clone shape the product scores; the negatives are admitted up to
        ``poolc_negative_ratio`` because they are far easier than a pair of
        independent submissions of the same assignment.
        """
        root = self._find_dataset_dir("poolc_600k_python")
        shards = sorted((root / "data").glob("*.parquet"))
        if not shards:
            raise FileNotFoundError(f"No PoolC parquet shards under {root / 'data'}")

        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            if importlib.util.find_spec("pyarrow") is None:
                raise ImportError(
                    "Reading the PoolC parquet shards requires pyarrow. "
                    "Run: ./venv/bin/pip install 'pyarrow<26' (or drop "
                    "poolc_600k_python from --datasets)"
                ) from exc
            # Installed but unimportable: report the real cause instead of
            # telling the operator to install what is already there. The common
            # case is the numpy conflict below (this repo pins numpy==1.26.3).
            raise ImportError(
                f"pyarrow is installed but cannot be imported: {exc}. "
                "This repo pins numpy==1.26.3, and pyarrow 26+ requires "
                "numpy>=2, so install a compatible build: "
                "./venv/bin/pip install 'pyarrow<26'"
            ) from exc

        cap = self.max_pairs_per_dataset
        if cap is None:
            cap = DEFAULT_POOLC_MAX_PAIRS
            logger.info(
                "No --max-pairs given; capping PoolC at %s pairs",
                DEFAULT_POOLC_MAX_PAIRS,
            )
        positive_cap = max(1, cap // 2)
        negative_cap = int(positive_cap * max(0.0, self.poolc_negative_ratio))

        rng = random.Random(self.seed)
        pairs: list[LabeledPair] = []
        positives_taken = 0
        negatives_taken = 0

        for shard in shards:
            meta_rows = pq.read_table(
                shard, columns=["similar", "code1_group", "code2_group"]
            ).to_pylist()
            positive_rows = [
                index for index, row in enumerate(meta_rows) if row["similar"]
            ]
            negative_rows = [
                index for index, row in enumerate(meta_rows) if not row["similar"]
            ]
            wanted_positive = min(len(positive_rows), positive_cap - positives_taken)
            wanted_negative = min(len(negative_rows), negative_cap - negatives_taken)
            chosen = sorted(
                rng.sample(positive_rows, max(0, wanted_positive))
                + rng.sample(negative_rows, max(0, wanted_negative))
            )
            if not chosen:
                continue
            code_rows = (
                pq.read_table(shard, columns=["code1", "code2"])
                .take(chosen)
                .to_pylist()
            )
            for position, row_index in enumerate(chosen):
                meta = meta_rows[row_index]
                label = 1 if meta["similar"] else 0
                pairs.append(
                    LabeledPair(
                        pair_id=f"{shard.stem}:{row_index}",
                        code_a=str(code_rows[position].get("code1") or ""),
                        code_b=str(code_rows[position].get("code2") or ""),
                        label=label,
                        language="python",
                        metadata={
                            "dataset": "poolc_600k_python",
                            "group": self._poolc_group_key(meta),
                        },
                    )
                )
                if label:
                    positives_taken += 1
                else:
                    negatives_taken += 1
            if positives_taken >= positive_cap and negatives_taken >= negative_cap:
                break
        return pairs

    def _limit_pairs(self, pairs: list[LabeledPair]) -> list[LabeledPair]:
        """Cap one dataset at ``max_pairs_per_dataset`` pairs, keeping both classes.

        PoolC is capped inside its own loader because its class mix is
        controlled by ``poolc_negative_ratio`` instead.
        """
        cap = self.max_pairs_per_dataset
        if not cap or len(pairs) <= cap:
            return pairs
        positives = [pair for pair in pairs if pair.label == 1]
        negatives = [pair for pair in pairs if pair.label == 0]
        if not positives or not negatives:
            return pairs[:cap]
        rng = random.Random(self.seed)
        chosen_positives = rng.sample(positives, min(len(positives), max(1, cap // 2)))
        remaining = max(0, cap - len(chosen_positives))
        chosen_negatives = rng.sample(negatives, min(len(negatives), remaining))
        chosen = chosen_positives + chosen_negatives
        return sorted(chosen, key=lambda pair: pair.pair_id)

    @staticmethod
    def _read_code(path: Path) -> str:
        """Read one source file."""
        return path.read_text(encoding="utf-8", errors="replace")

    @staticmethod
    def _poolc_group_key(meta: dict[str, Any]) -> str:
        """PoolC group as an unordered endpoint-group pair (``small-large``).

        PoolC positives sit inside one group and negatives across two, so the
        unordered endpoint pair keeps related rows in the same CV fold.
        """
        first = int(meta.get("code1_group") or 0)
        second = int(meta.get("code2_group") or 0)
        return f"{min(first, second)}-{max(first, second)}"

    @staticmethod
    def _group_key(pair: LabeledPair) -> str:
        """Return the CV fold key, namespaced by dataset.

        The dataset prefix matters as soon as more than one corpus is loaded: a
        PoolC group ``12`` and a ConPlag problem ``12`` are unrelated and must
        not share a fold.
        """
        metadata = pair.metadata or {}
        dataset = str(metadata.get("dataset", "unknown"))
        group = (
            metadata.get("group")
            or metadata.get("case")
            or metadata.get("problem")
            or pair.pair_id
        )
        return f"{dataset}::{group}"

    # ------------------------------------------------------------------
    # Feature extraction and training
    # ------------------------------------------------------------------

    def _extract_feature_rows(
        self,
        pairs: list[LabeledPair],
        force_indices: set | None = None,
        write_cache: bool = True,
    ) -> list[dict[str, float]]:
        """Score every pair through the production path and collect features.

        The currently deployed learned artifact is neutralized so features and
        the rule-based baseline are measured without the outgoing model's
        influence on the primary score. Extracted rows are cached when
        ``cache_path`` is set: extraction is the expensive step, so a cache
        lets a long run resume and lets alternative training mixes be measured
        for the price of a logistic fit.

        Args:
            pairs: Pairs to score.
            force_indices: Pair indices to re-extract even when cached; used by
                :meth:`verify_feature_cache` to compare a cache against live
                extraction.
            write_cache: Append newly extracted rows to the cache. Verification
                passes ``False`` so a stale cache stays visible instead of
                being overwritten by the check that found it.
        """
        from src.backend.application.services.batch_detection_service import (
            BatchDetectionService,
        )

        cached = self._load_feature_cache()
        forced = set(force_indices or ())
        rows: list[dict[str, float] | None] = [None] * len(pairs)
        missing: list[int] = []
        for index, pair in enumerate(pairs):
            cache_key = self._cache_key(pair)
            if index not in forced and cache_key in cached:
                rows[index] = cached[cache_key]
            else:
                missing.append(index)
        logger.info(
            "Feature cache: %s/%s rows reused, %s to extract",
            len(pairs) - len(missing),
            len(pairs),
            len(missing),
        )

        if missing:
            service = BatchDetectionService()
            service.learned_scorer = None

            submissions: dict[str, str] = {}
            specs: list[dict[str, Any]] = []
            file_names: dict[int, tuple[str, str]] = {}
            for index in missing:
                pair = pairs[index]
                extension = self._extension_for(pair.language)
                file_a = f"pair_{index:05d}_a{extension}"
                file_b = f"pair_{index:05d}_b{extension}"
                submissions[file_a] = pair.code_a
                submissions[file_b] = pair.code_b
                specs.append({"file_a": file_a, "file_b": file_b, "label": pair.label})
                file_names[index] = (file_a, file_b)

            started = time.time()
            log_every = 25 if len(missing) <= 1000 else 100

            if self.prewarm_embeddings:
                from src.backend.engines.features.feature_extractor import (
                    prewarm_local_embeddings,
                )

                summary = prewarm_local_embeddings(
                    [
                        text
                        for index in missing
                        for text in (pairs[index].code_a, pairs[index].code_b)
                    ]
                )
                if summary["error"]:
                    logger.warning("Embedding prewarm skipped: %s", summary["error"])
                elif summary["enabled"]:
                    logger.info(
                        "Embedding prewarm on %s: %s distinct texts, %s computed "
                        "in %.1fs",
                        summary["device"],
                        summary["requested"],
                        summary["computed"],
                        summary["seconds"],
                    )
                else:
                    logger.info(
                        "Embedding prewarm skipped (runtime=%s)", summary["runtime"]
                    )

            def _report_progress(
                completed: int, total: int, _file_a: str, _file_b: str
            ) -> None:
                """Emit real progress while the blocking extraction runs."""
                if completed % log_every == 0 or completed == total:
                    logger.info(
                        "Extracted %s/%s pair feature rows in %.1fs",
                        completed,
                        total,
                        time.time() - started,
                    )

            results = service.compare_pairs(
                submissions=submissions,
                pairs=specs,
                progress_callback=_report_progress,
            )
            result_by_key: dict[tuple[str, str], dict[str, float]] = {}
            for result in results:
                result_by_key[self._normalize_pair(result.file_a, result.file_b)] = (
                    dict(result.features or {})
                )

            extracted: list[tuple[str, dict[str, float]]] = []
            for index in missing:
                feature_row = result_by_key.get(
                    self._normalize_pair(*file_names[index]), {}
                )
                # Every learned input is stored, not only the fitted ones, so a
                # cache serves any feature subset.
                row = {
                    name: float(feature_row.get(name, 0.0) or 0.0)
                    for name in LEARNED_INPUT_NAMES
                }
                row["raw_score"] = float(feature_row.get("raw_score", 0.0) or 0.0)
                rows[index] = row
                extracted.append((self._cache_key(pairs[index]), row))
            if write_cache:
                self._append_feature_cache(extracted)

        final_rows: list[dict[str, float]] = []
        for index, row in enumerate(rows):
            if row is None:  # pragma: no cover - defensive
                raise RuntimeError(
                    f"Missing feature row for pair {pairs[index].pair_id}"
                )
            final_rows.append(row)
        return final_rows

    def _cache_recipe(self) -> str:
        """Identity of the code that produced a cached feature row.

        The cache key hashes the pair's source code, so editing a corpus file
        invalidates that row. This recipe covers the other half: a change to
        ``FEATURE_CACHE_VERSION``, to the embedding model or to the feature
        list changes the meaning of every stored number. Rows written under a
        different recipe are dropped instead of silently reused.
        """
        from src.backend.config.settings import settings

        server = (
            settings.EMBEDDING_SERVER_URL or settings.EMBEDDING_SERVER_HOST or "local"
        )
        features = ",".join(sorted(LEARNED_INPUT_NAMES))
        return (
            f"v{FEATURE_CACHE_VERSION}|{settings.EMBEDDING_MODEL}|{server}|{features}"
        )

    def verify_feature_cache(
        self,
        dataset_names: Sequence[str],
        sample: int = 5,
        seed: int = 0,
        tolerance: float = 1e-6,
    ) -> FeatureCacheCheckReport:
        """Re-extract a sample of cached rows and compare them to the cache.

        Extraction is deterministic for a given code path, so any difference
        means the cache was produced by something else: an older extractor, a
        different embedding model, or a changed feature definition. A stale
        cache silently changes what a retrain learns, which is the kind of
        difference that shows up as "the same recipe scores differently on
        another machine".

        Args:
            dataset_names: Datasets whose cached rows should be sampled.
            sample: How many cached rows to re-extract.
            seed: Sampling seed, so a check is reproducible.
            tolerance: Largest per-value difference still considered equal.

        Returns:
            The comparison report; ``stale`` is True when any value differs.
        """
        if not self.cache_path:
            raise ValueError("verify_feature_cache needs a cache_path")
        pairs = self._load_pairs(list(dataset_names))
        cached = self._load_feature_cache()
        cached_indices = [
            index for index, pair in enumerate(pairs) if self._cache_key(pair) in cached
        ]
        report = FeatureCacheCheckReport(
            cache_path=str(self.cache_path),
            recipe=self._cache_recipe(),
            cached_entries=len(cached),
            sampled_pairs=0,
            compared_values=0,
            max_abs_diff=0.0,
            tolerance=tolerance,
        )
        if not cached_indices:
            return report

        chosen = random.Random(seed).sample(
            cached_indices, min(sample, len(cached_indices))
        )
        sampled_pairs = [pairs[index] for index in chosen]
        logger.info(
            "Re-extracting %s sampled pairs to compare against the cache",
            len(sampled_pairs),
        )
        fresh_rows = self._extract_feature_rows(
            sampled_pairs,
            force_indices=set(range(len(sampled_pairs))),
            write_cache=False,
        )

        for index, fresh_row in zip(chosen, fresh_rows):
            pair = pairs[index]
            cached_row = cached[self._cache_key(pair)]
            report.sampled_pairs += 1
            row_diff = 0.0
            for name in self.feature_names:
                old_value = float(cached_row.get(name, 0.0))
                new_value = float(fresh_row.get(name, 0.0))
                diff = abs(old_value - new_value)
                report.compared_values += 1
                report.per_feature_max[name] = max(
                    report.per_feature_max.get(name, 0.0), diff
                )
                row_diff = max(row_diff, diff)
            report.max_abs_diff = max(report.max_abs_diff, row_diff)
            if row_diff > tolerance:
                report.mismatched_pairs.append(pair.pair_id)
        return report

    def _load_feature_cache(self) -> dict[str, dict[str, float]]:
        """Read the JSONL feature cache, if one is configured.

        Entries written by a different recipe are ignored (and counted in the
        log) so a stale cache cannot silently feed the fit. Entries without a
        recipe predate it; they are accepted because the only way to learn
        whether they are stale is :meth:`verify_feature_cache`.
        """
        if not self.cache_path or not self.cache_path.exists():
            return {}
        recipe = self._cache_recipe()
        cache: dict[str, dict[str, float]] = {}
        legacy = 0
        skipped = 0
        with self.cache_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    logger.warning("Skipping a corrupt feature cache line")
                    continue
                key = entry.get("key")
                row = entry.get("row")
                entry_recipe = entry.get("recipe")
                if entry_recipe is None:
                    legacy += 1
                elif entry_recipe != recipe:
                    skipped += 1
                    continue
                if key and isinstance(row, dict):
                    cache[str(key)] = {
                        str(name): float(value) for name, value in row.items()
                    }
        if legacy:
            logger.info(
                "Feature cache has %s rows written before recipes were recorded; "
                "run the cache check before trusting them",
                legacy,
            )
        if skipped:
            logger.warning(
                "Ignored %s cached rows written by a different feature recipe " "(%s)",
                skipped,
                recipe,
            )
        return cache

    def _append_feature_cache(
        self, entries: Sequence[tuple[str, dict[str, float]]]
    ) -> None:
        """Append freshly extracted rows to the JSONL feature cache."""
        if not self.cache_path or not entries:
            return
        recipe = self._cache_recipe()
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        with self.cache_path.open("a", encoding="utf-8") as handle:
            for key, row in entries:
                handle.write(
                    json.dumps(
                        {"key": key, "row": row, "recipe": recipe},
                        ensure_ascii=False,
                    )
                    + "\n"
                )

    @staticmethod
    def _cache_key(pair: LabeledPair) -> str:
        """Stable key for one pair's feature row.

        The code itself is hashed, so editing a corpus file invalidates its
        entry instead of silently training on stale features.
        """
        digest = hashlib.sha256()
        metadata = pair.metadata or {}
        for chunk in (
            str(FEATURE_CACHE_VERSION),
            str(metadata.get("dataset", "")),
            pair.pair_id,
            pair.code_a,
            pair.code_b,
        ):
            digest.update(chunk.encode("utf-8", errors="replace"))
            digest.update(b"|")
        return digest.hexdigest()

    @staticmethod
    def _extension_for(language: str) -> str:
        """File extension for a corpus language, defaulting to a neutral one."""
        return LANGUAGE_EXTENSIONS.get((language or "").strip().lower(), ".txt")

    def _fit_final_model(
        self,
        rows: list[dict[str, float]],
        labels: list[int],
        sample_weights: list[float] | None = None,
    ) -> tuple[dict[str, float], float]:
        """Fit the production logistic model on all pairs."""
        classifier = self._fit_logistic(rows, labels, sample_weights)
        coefficient_weights = {
            name: float(weight)
            for name, weight in zip(self.feature_names, classifier.coef_[0])
        }
        return coefficient_weights, float(classifier.intercept_[0])

    def _fit_logistic(
        self,
        rows: list[dict[str, float]],
        labels: list[int],
        sample_weights: list[float] | None = None,
    ) -> Any:
        """Fit a balanced logistic classifier over the feature rows."""
        try:
            from sklearn.linear_model import LogisticRegression
        except ImportError as exc:  # pragma: no cover - environment specific
            raise RuntimeError(
                "scikit-learn is required for learned fusion training"
            ) from exc

        matrix = [[row[name] for name in self.feature_names] for row in rows]
        if self.non_negative:
            return NonNegativeLogisticRegression(class_weight="balanced").fit(
                matrix, labels, sample_weight=sample_weights
            )
        classifier = LogisticRegression(
            class_weight="balanced", max_iter=1000, random_state=self.seed
        )
        classifier.fit(matrix, labels, sample_weight=sample_weights)
        return classifier

    def _logo_cross_validate(
        self,
        rows: list[dict[str, float]],
        labels: list[int],
        groups: list[str],
        sample_weights: list[float] | None = None,
    ) -> tuple[dict[int, float], int]:
        """Run leave-one-group-out cross-validation.

        Returns the out-of-fold probability for each scored pair keyed by its
        pair index, and the number of folds that could be trained.
        """
        held_out_sets = {
            group: [index for index, value in enumerate(groups) if value == group]
            for group in sorted(set(groups))
        }
        return self._score_held_out_sets(
            rows, labels, held_out_sets, "LOGO fold", sample_weights
        )

    def _group_kfold_cross_validate(
        self,
        rows: list[dict[str, float]],
        labels: list[int],
        groups: list[str],
        folds: int,
        sample_weights: list[float] | None = None,
    ) -> tuple[dict[int, float], int]:
        """Run grouped k-fold cross-validation.

        Every pair of one group lands in the same fold, so no code is scored by
        a model that already saw it. The assignment is seeded and therefore
        reproducible. With hundreds of groups (PoolC), k-fold is the only
        affordable protocol; leave-one-group-out would fit hundreds of models.
        """
        if folds < 2:
            raise ValueError("Grouped k-fold requires at least two folds")
        unique_groups = sorted(set(groups))
        shuffled = list(unique_groups)
        random.Random(self.seed).shuffle(shuffled)
        fold_of = {group: index % folds for index, group in enumerate(shuffled)}
        self._kfold_assignment = dict(fold_of)

        held_out_sets: dict[str, list[int]] = {}
        for index, group in enumerate(groups):
            held_out_sets.setdefault(f"fold-{fold_of[group]}", []).append(index)
        return self._score_held_out_sets(
            rows, labels, held_out_sets, "Fold", sample_weights
        )

    def _score_held_out_sets(
        self,
        rows: list[dict[str, float]],
        labels: list[int],
        held_out_sets: dict[str, list[int]],
        fold_label: str,
        sample_weights: list[float] | None = None,
    ) -> tuple[dict[int, float], int]:
        """Fit one model per held-out index set and collect out-of-fold scores.

        Folds whose training split lacks a class are skipped with a warning, so
        the returned mapping may cover fewer pairs than were passed in.
        """
        oof_by_index: dict[int, float] = {}
        fold_count = 0
        total = len(held_out_sets)
        self._fold_models = {}
        for name in sorted(held_out_sets):
            held_out = set(held_out_sets[name])
            if not held_out:
                continue
            train_rows = [
                row for index, row in enumerate(rows) if index not in held_out
            ]
            train_labels = [
                label for index, label in enumerate(labels) if index not in held_out
            ]
            if len(set(train_labels)) < 2:
                logger.warning(
                    "Skipping %s %s: training split has one class", fold_label, name
                )
                continue
            train_weights = (
                None
                if sample_weights is None
                else [
                    weight
                    for index, weight in enumerate(sample_weights)
                    if index not in held_out
                ]
            )
            classifier = self._fit_logistic(train_rows, train_labels, train_weights)
            self._fold_models[name] = (
                {
                    feature: float(weight)
                    for feature, weight in zip(self.feature_names, classifier.coef_[0])
                },
                float(classifier.intercept_[0]),
            )
            held_out_indices = sorted(held_out)
            matrix = [
                [rows[index][feature] for feature in self.feature_names]
                for index in held_out_indices
            ]
            probabilities = classifier.predict_proba(matrix)[:, 1]
            for index, probability in zip(held_out_indices, probabilities):
                oof_by_index[index] = float(probability)
            fold_count += 1
            logger.info("%s %s done (%s/%s)", fold_label, name, fold_count, total)
        return oof_by_index, fold_count

    def _auc_per_dataset(
        self,
        scores_by_index: dict[int, float],
        labels: list[int],
        pairs: list[LabeledPair],
    ) -> dict[str, float]:
        """Compute per-dataset AUC over any aligned index→score mapping."""
        per_dataset_scores: dict[str, list[float]] = {}
        per_dataset_labels: dict[str, list[int]] = {}
        for index, score in scores_by_index.items():
            dataset_name = str((pairs[index].metadata or {}).get("dataset", "unknown"))
            per_dataset_scores.setdefault(dataset_name, []).append(score)
            per_dataset_labels.setdefault(dataset_name, []).append(labels[index])
        return {
            name: self._auc(per_dataset_scores[name], per_dataset_labels[name])
            for name in per_dataset_scores
            if len(set(per_dataset_labels[name])) == 2
        }

    @staticmethod
    def _count_per_dataset(pairs: list[LabeledPair]) -> dict[str, int]:
        """Count loaded pairs per dataset."""
        counts: dict[str, int] = {}
        for pair in pairs:
            name = str((pair.metadata or {}).get("dataset", "unknown"))
            counts[name] = counts.get(name, 0) + 1
        return dict(sorted(counts.items()))

    def _sample_weights(self, pairs: list[LabeledPair]) -> list[float] | None:
        """Per-pair fit weights, or ``None`` when every pair counts once.

        ``dataset_weighting="equal"`` gives each corpus the same total weight, so
        a 20000-pair PoolC sample cannot drown the 293-pair classroom corpus
        whose distribution the product actually faces. Weights are normalised to
        mean 1 so the regularisation strength does not silently change.
        """
        if self.dataset_weighting != "equal" or not pairs:
            return None
        counts = self._count_per_dataset(pairs)
        raw = [
            1.0 / counts[str((pair.metadata or {}).get("dataset", "unknown"))]
            for pair in pairs
        ]
        mean = sum(raw) / len(raw)
        if mean <= 0:
            return None
        return [value / mean for value in raw]

    def _cv_notes(self, cv_mode: str, datasets: list[str]) -> str:
        """Describe the evaluation protocol in one line."""
        notes = f"{cv_mode}; a fold never splits one group across train and test."
        if "poolc_600k_python" in datasets and self.poolc_negative_ratio <= 0:
            notes += (
                " PoolC cross-problem negatives excluded: they are different"
                " problems, not independent solutions of the same assignment."
            )
        return notes

    def _provenance(
        self, pairs: list[LabeledPair], rows: list[dict[str, float]]
    ) -> dict[str, Any]:
        """What a later run needs to rebuild this artifact and check it got the same inputs.

        ``training_rows_sha256`` hashes every pair's cache key with its fitted
        feature values, so two runs that fit on identical inputs report the same
        digest, and a mismatch shows the features moved rather than the recipe.
        """
        digest = hashlib.sha256()
        for pair, row in sorted(
            zip(pairs, rows), key=lambda item: self._cache_key(item[0])
        ):
            digest.update(self._cache_key(pair).encode("utf-8"))
            digest.update(str(pair.label).encode("utf-8"))
            for name in self.feature_names:
                digest.update(f"|{row[name]:.10f}".encode())
            digest.update(b"\n")
        commit = None
        try:
            completed = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
                cwd=Path(__file__).resolve().parent,
            )
            commit = completed.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - no git
            commit = None
        return {
            "git_commit": commit,
            "feature_cache_recipe": self._cache_recipe(),
            "training_rows_sha256": digest.hexdigest(),
            "seed": self.seed,
        }

    @staticmethod
    def fold_artifact_name(group: str) -> str:
        """File name for one held-out group's fold model."""
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", group.replace("::", "__"))
        return f"fold_{safe}.json"

    def _write_fold_artifacts(
        self,
        fold_models: dict[str, tuple[dict[str, float], float]],
        datasets: list[str],
        pairs: list[LabeledPair],
        groups: list[str],
        production_auc: float,
        cv_auc: float,
        cv_best: dict[str, float],
        cv_mode: str,
        pairs_per_dataset: dict[str, int],
        provenance: dict[str, Any],
    ) -> None:
        """Write each fold's model and ``folds.json`` (held-out group -> artifact file).

        Only leave-one-group-out folds map to a single group; a grouped k-fold
        fold holds several, and every one of them is listed against that fold.
        """
        assert self.fold_artifact_dir is not None
        self.fold_artifact_dir.mkdir(parents=True, exist_ok=True)
        index: dict[str, str] = {}
        for fold_name, (coefficients, intercept) in sorted(fold_models.items()):
            held_out = sorted(
                {
                    group
                    for group in groups
                    if group == fold_name
                    or (
                        fold_name.startswith("fold-")
                        and self._fold_of_group(group) == fold_name
                    )
                }
            )
            file_name = self.fold_artifact_name(fold_name)
            self._write_artifact(
                self.fold_artifact_dir / file_name,
                datasets,
                pairs,
                coefficients,
                intercept,
                production_auc,
                cv_auc,
                cv_best,
                cv_mode=cv_mode,
                pairs_per_dataset=pairs_per_dataset,
                extra_metadata={**provenance, "held_out_groups": held_out},
            )
            for group in held_out:
                index[group] = file_name
        (self.fold_artifact_dir / "folds.json").write_text(
            json.dumps(index, indent=2, sort_keys=True), encoding="utf-8"
        )
        logger.info(
            "Wrote %s fold artifacts to %s", len(fold_models), self.fold_artifact_dir
        )

    def _fold_of_group(self, group: str) -> str | None:
        """The grouped k-fold fold a group was assigned to (same seeded shuffle)."""
        if not self.cv_folds or self.cv_folds < 2:
            return None
        assignment = getattr(self, "_kfold_assignment", {})
        fold = assignment.get(group)
        return None if fold is None else f"fold-{fold}"

    def _write_artifact(
        self,
        path: Path,
        datasets: list[str],
        pairs: list[LabeledPair],
        coefficient_weights: dict[str, float],
        intercept: float,
        production_auc: float,
        cv_auc: float,
        cv_best: dict[str, float],
        cv_mode: str,
        pairs_per_dataset: dict[str, int],
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Write the version-1 JSON artifact consumed at scoring time."""
        labels = [pair.label for pair in pairs]
        payload = {
            "version": ARTIFACT_VERSION,
            "feature_names": list(self.feature_names),
            "coefficients": [
                float(coefficient_weights.get(name, 0.0)) for name in self.feature_names
            ],
            "intercept": float(intercept),
            "metadata": {
                "trained_at": datetime.now().isoformat(timespec="seconds"),
                "datasets": list(datasets),
                "pairs_per_dataset": dict(pairs_per_dataset),
                "pair_count": len(pairs),
                "positive_pairs": sum(labels),
                "negative_pairs": sum(1 for label in labels if label == 0),
                "cv_auc_roc": round(cv_auc, 4),
                "cv_mode": cv_mode,
                "production_fused_auc_roc": round(production_auc, 4),
                "model": (
                    NON_NEGATIVE_MODEL_DESCRIPTION
                    if self.non_negative
                    else MODEL_DESCRIPTION
                ),
                "cv_best_f1": round(cv_best["f1"], 4),
                "cv_best_threshold": round(cv_best["threshold"], 4),
                "cv_notes": self._cv_notes(cv_mode, datasets),
                "dataset_weighting": self.dataset_weighting,
                "feature_count": len(self.feature_names),
                **(extra_metadata or {}),
            },
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        logger.info("Wrote learned fusion artifact to %s", path)

    # ------------------------------------------------------------------
    # Metric helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_pair(file_a: str, file_b: str) -> tuple[str, str]:
        """Build a stable unordered pair key."""
        return tuple(sorted((file_a, file_b)))  # type: ignore[return-value]

    @staticmethod
    def _auc(scores: list[float], labels: list[int]) -> float:
        """Compute ROC-AUC using the Mann-Whitney concordance estimator."""
        positives = [score for score, label in zip(scores, labels) if label == 1]
        negatives = [score for score, label in zip(scores, labels) if label == 0]
        if not positives or not negatives:
            return 0.0

        concordant = 0
        ties = 0
        for positive_score in positives:
            for negative_score in negatives:
                if positive_score > negative_score:
                    concordant += 1
                elif positive_score == negative_score:
                    ties += 1

        total = len(positives) * len(negatives)
        return max(0.0, min(1.0, (concordant + 0.5 * ties) / total))

    def _best_threshold(
        self, scores: list[float], labels: list[int]
    ) -> dict[str, float]:
        """Sweep thresholds and return the best-F1 operating point."""
        best: dict[str, float] = {
            "threshold": 0.5,
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
        }
        step_count = max(1, int(round(1.0 / max(self.threshold_step, 1e-4))))
        for step_index in range(step_count + 1):
            threshold = step_index * self.threshold_step
            metrics = self._metrics_at_threshold(scores, labels, threshold)
            if metrics["f1"] > best["f1"]:
                best = {"threshold": threshold, **metrics}
        return best

    @staticmethod
    def _metrics_at_threshold(
        scores: list[float], labels: list[int], threshold: float
    ) -> dict[str, float]:
        """Compute binary metrics for a single threshold."""
        tp = fp = tn = fn = 0
        for score, label in zip(scores, labels):
            predicted = 1 if score >= threshold else 0
            if predicted == 1 and label == 1:
                tp += 1
            elif predicted == 0 and label == 0:
                tn += 1
            elif predicted == 1 and label == 0:
                fp += 1
            else:
                fn += 1
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (
            2.0 * precision * recall / (precision + recall)
            if (precision + recall)
            else 0.0
        )
        return {
            "tp": tp,
            "fp": fp,
            "tn": tn,
            "fn": fn,
            "precision": precision,
            "recall": recall,
            "f1": f1,
        }


def run_learned_fusion_training(
    output_dir: Path,
    artifact_path: Path | None = None,
    threshold_step: float = 0.02,
    seed: int = 42,
    enabled_datasets: list[str] | None = None,
    dataset_roots: list[Path] | None = None,
    max_pairs_per_dataset: int | None = None,
    cv_folds: int = 0,
    poolc_negative_ratio: float = 0.0,
    cache_path: Path | None = None,
    dataset_weighting: str = "proportional",
    prewarm_embeddings: bool = True,
    feature_names: Sequence[str] | None = None,
    fold_artifact_dir: Path | None = None,
    non_negative: bool = False,
) -> LearnedFusionReport:
    """Convenience wrapper used by the CLI."""
    runner = LearnedFusionTrainingRunner(
        output_dir=output_dir,
        dataset_roots=dataset_roots,
        threshold_step=threshold_step,
        seed=seed,
        max_pairs_per_dataset=max_pairs_per_dataset,
        cv_folds=cv_folds,
        poolc_negative_ratio=poolc_negative_ratio,
        cache_path=cache_path,
        dataset_weighting=dataset_weighting,
        prewarm_embeddings=prewarm_embeddings,
        feature_names=feature_names,
        fold_artifact_dir=fold_artifact_dir,
        non_negative=non_negative,
    )
    return runner.run(enabled_datasets=enabled_datasets, artifact_path=artifact_path)
