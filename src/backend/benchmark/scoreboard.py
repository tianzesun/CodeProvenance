"""Accuracy scoreboard: every measured number in one table, each with a 95% interval.

Reads class-evaluation runs (``class_evaluation_runner`` output: the run JSON and its
``*_labelled_pairs.jsonl``) and, optionally, the human false-positive artifact
(``engines/ai/human_fp_baseline.json``). For each corpus it reports AUC over the
labelled pairs, recall and innocent-flag rate at the review and high bands, and the
share of all pairs a professor would see. With ``--baseline`` it also reports the
paired difference against another run on the same labelled pairs.

Intervals:

* A corpus with at least ``MIN_CLUSTERS`` classes is bootstrapped by class (every pair
  of a resampled class comes along), because pairs of one class share files and are
  not independent.
* A corpus with fewer classes (Kaggle is one class) falls back to resampling labelled
  pairs. Those pairs still share files, so that interval is too narrow, and the table
  says so.
* False-positive rates get a Wilson score interval (independent files).

Run it on a finished evaluation:

    python -m src.backend.benchmark scoreboard \\
        --class-eval reports/class_evaluation/<run> [--baseline <run>] \\
        --human-fp src/backend/engines/ai/human_fp_baseline.json
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from src.backend.engines.scoring.review_policy import BAND_THRESHOLDS

REVIEW_MIN = float(BAND_THRESHOLDS["default"]["review_min"])
HIGH_MIN = float(BAND_THRESHOLDS["default"]["high_min"])
#: Below this many classes a cluster bootstrap is too coarse to mean anything.
MIN_CLUSTERS = 5
BOOTSTRAP_RESAMPLES = 2000
BOOTSTRAP_SEED = 17
Z_95 = 1.959964


@dataclass
class ClassEvalRun:
    """One class-evaluation run: its report and labelled pairs."""

    run_id: str
    report: dict[str, Any]
    pairs: list[dict[str, Any]]


@dataclass
class CorpusScore:
    """Scoreboard row for one corpus in one run."""

    corpus: str
    classes: int
    labelled: int
    copies: int
    interval: str  # "class" or "pairs"
    metrics: dict[str, float | None] = field(default_factory=dict)
    ci: dict[str, tuple[float, float] | None] = field(default_factory=dict)
    shown: dict[str, float] = field(default_factory=dict)
    scored_with: list[str] = field(default_factory=list)
    delta: dict[str, float | None] = field(default_factory=dict)
    delta_ci: dict[str, tuple[float, float] | None] = field(default_factory=dict)


def corpus_of(class_name: str) -> str:
    """``conplag/12`` -> ``conplag``; a one-class corpus keeps its own name."""
    return class_name.split("/", 1)[0]


def load_class_eval(path: Path) -> ClassEvalRun:
    """Load a run from its JSON file or a directory holding exactly one newest run."""
    path = Path(path)
    if path.is_dir():
        reports = sorted(
            (p for p in path.glob("CLASS_EVAL_*.json")), key=lambda p: p.name
        )
        if not reports:
            raise FileNotFoundError(f"no CLASS_EVAL_*.json under {path}")
        path = reports[-1]
    report = json.loads(path.read_text(encoding="utf-8"))
    pairs_path = path.with_name(f"{report['run_id']}_labelled_pairs.jsonl")
    pairs = [
        json.loads(line)
        for line in pairs_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return ClassEvalRun(run_id=report["run_id"], report=report, pairs=pairs)


def auc(labels: np.ndarray, scores: np.ndarray) -> float | None:
    """Mann-Whitney AUC with ties counted half; None without both classes."""
    from scipy.stats import rankdata

    n_pos = int((labels == 1).sum())
    n_neg = int((labels == 0).sum())
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = rankdata(scores)  # ties get their average rank
    positive_ranks = float(ranks[labels == 1].sum())
    return (positive_ranks - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def _rate(mask: np.ndarray, condition: np.ndarray) -> float | None:
    """Share of ``mask`` rows where ``condition`` holds; None for an empty mask."""
    total = int(mask.sum())
    return None if total == 0 else float((condition & mask).sum() / total)


def pair_metrics(labels: np.ndarray, scores: np.ndarray) -> dict[str, float | None]:
    """AUC plus recall and innocent-flag rate at the review and high bands."""
    copies, innocent = labels == 1, labels == 0
    metrics: dict[str, float | None] = {"auc": auc(labels, scores)}
    for name, cut in (("review", REVIEW_MIN), ("high", HIGH_MIN)):
        flagged = scores >= cut
        metrics[f"recall_{name}"] = _rate(copies, flagged)
        metrics[f"innocent_{name}"] = _rate(innocent, flagged)
    return metrics


def _resample_indices(
    clusters: np.ndarray, use_clusters: bool, rng: np.random.Generator
) -> np.ndarray:
    """One bootstrap draw of row indices, by cluster or by row."""
    if not use_clusters:
        return rng.integers(0, len(clusters), size=len(clusters))
    unique = np.unique(clusters)
    picked = rng.choice(unique, size=len(unique), replace=True)
    return np.concatenate([np.flatnonzero(clusters == value) for value in picked])


def _percentile_ci(values: list[float]) -> tuple[float, float] | None:
    if len(values) < 20:
        return None
    low, high = np.percentile(values, [2.5, 97.5])
    return float(low), float(high)


def bootstrap(
    labels: np.ndarray,
    scores: np.ndarray,
    clusters: np.ndarray,
    baseline_scores: np.ndarray | None = None,
    resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[
    dict[str, tuple[float, float] | None], dict[str, tuple[float, float] | None], str
]:
    """95% intervals for each metric and, with a baseline, for the paired difference."""
    use_clusters = len(np.unique(clusters)) >= MIN_CLUSTERS
    rng = np.random.default_rng(seed)
    draws: dict[str, list[float]] = {}
    delta_draws: dict[str, list[float]] = {}
    for _ in range(resamples):
        idx = _resample_indices(clusters, use_clusters, rng)
        current = pair_metrics(labels[idx], scores[idx])
        base = (
            pair_metrics(labels[idx], baseline_scores[idx])
            if baseline_scores is not None
            else None
        )
        for name, value in current.items():
            if value is None:
                continue
            draws.setdefault(name, []).append(value)
            if base is not None and base.get(name) is not None:
                delta_draws.setdefault(name, []).append(value - base[name])
    ci = {name: _percentile_ci(values) for name, values in draws.items()}
    delta_ci = {name: _percentile_ci(values) for name, values in delta_draws.items()}
    return ci, delta_ci, "class" if use_clusters else "pairs"


def _pair_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (row["class"], *sorted((row["file_a"], row["file_b"])))


def score_runs(
    run: ClassEvalRun, baseline: ClassEvalRun | None = None
) -> list[CorpusScore]:
    """Scoreboard rows for every corpus in ``run`` (paired with ``baseline`` if given)."""
    baseline_scores = (
        {_pair_key(row): float(row["score"]) for row in baseline.pairs}
        if baseline
        else {}
    )
    by_corpus: dict[str, list[dict[str, Any]]] = {}
    for row in run.pairs:
        by_corpus.setdefault(corpus_of(row["class"]), []).append(row)

    results: list[CorpusScore] = []
    for corpus, rows in sorted(by_corpus.items()):
        paired = [row for row in rows if _pair_key(row) in baseline_scores]
        # A corpus the baseline never scored is reported on its own, without a
        # difference, rather than filtered down to nothing.
        compare = bool(paired)
        if compare:
            rows = paired
        labels = np.array([int(row["label"]) for row in rows])
        scores = np.array([float(row["score"]) for row in rows])
        clusters = np.array([row["class"] for row in rows])
        base = (
            np.array([baseline_scores[_pair_key(row)] for row in rows])
            if compare
            else None
        )
        ci, delta_ci, interval = bootstrap(labels, scores, clusters, base)
        metrics = pair_metrics(labels, scores)
        entry = CorpusScore(
            corpus=corpus,
            classes=len(np.unique(clusters)),
            labelled=len(rows),
            copies=int(labels.sum()),
            interval=interval,
            metrics=metrics,
            ci=ci,
            shown=_shown_share(run.report, corpus),
            scored_with=sorted(
                {
                    str(c.get("scored_with", "shipped"))
                    for c in run.report.get("classes", [])
                    if corpus_of(c["name"]) == corpus
                }
            ),
        )
        if base is not None:
            base_metrics = pair_metrics(labels, base)
            entry.delta = {
                name: (
                    None
                    if value is None or base_metrics.get(name) is None
                    else value - base_metrics[name]
                )
                for name, value in metrics.items()
            }
            entry.delta_ci = delta_ci
        results.append(entry)
    return results


def _shown_share(report: dict[str, Any], corpus: str) -> dict[str, float]:
    """Share of all pairs (labelled or not) at or above each band, pooled over classes."""
    classes = [c for c in report.get("classes", []) if corpus_of(c["name"]) == corpus]
    total = sum(int(c["pairs"]) for c in classes)
    shown: dict[str, float] = {}
    for name, cut in (("review", REVIEW_MIN), ("high", HIGH_MIN)):
        key = f"{cut:.2f}"
        flagged = sum(
            int(c["at_threshold"].get(key, {}).get("flagged", 0)) for c in classes
        )
        shown[name] = flagged / total if total else 0.0
    return shown


def wilson_interval(successes: int, total: int) -> tuple[float, float]:
    """95% Wilson score interval for a proportion."""
    if total == 0:
        return 0.0, 0.0
    p = successes / total
    denominator = 1 + Z_95**2 / total
    centre = (p + Z_95**2 / (2 * total)) / denominator
    margin = (
        Z_95 * math.sqrt(p * (1 - p) / total + Z_95**2 / (4 * total**2)) / denominator
    )
    return max(0.0, centre - margin), min(1.0, centre + margin)


def human_fp_rows(artifact: dict[str, Any]) -> list[dict[str, Any]]:
    """Per corpus and threshold: files flagged, rate and Wilson interval."""
    rows = []
    for corpus, values in sorted(artifact.get("corpora", {}).items()):
        count = int(values.get("count", 0) or 0)
        for key, rate in sorted(values.items()):
            if not key.startswith("fp_at_") or rate is None:
                continue
            flagged = round(float(rate) * count)
            low, high = wilson_interval(flagged, count)
            rows.append(
                {
                    "corpus": corpus,
                    "threshold": key.removeprefix("fp_at_"),
                    "files": count,
                    "flagged": flagged,
                    "rate": flagged / count if count else 0.0,
                    "ci": (low, high),
                }
            )
    return rows


def _fmt(value: float | None, ci: tuple[float, float] | None, percent: bool) -> str:
    if value is None:
        return "n/a"
    scale, unit, digits = (100.0, "%", 1) if percent else (1.0, "", 3)
    text = f"{value * scale:.{digits}f}{unit}"
    if ci is not None:
        text += f" ({ci[0] * scale:.{digits}f}–{ci[1] * scale:.{digits}f})"
    return text


def _fmt_delta(
    value: float | None, ci: tuple[float, float] | None, percent: bool
) -> str:
    if value is None:
        return "n/a"
    scale, unit, digits = (100.0, " pts", 1) if percent else (1.0, "", 3)
    text = f"{value * scale:+.{digits}f}{unit}"
    if ci is not None:
        text += f" ({ci[0] * scale:+.{digits}f} to {ci[1] * scale:+.{digits}f})"
    return text


_COLUMNS = (
    ("auc", "AUC", False),
    ("recall_review", f"Recall ≥{REVIEW_MIN:.2f}", True),
    ("innocent_review", f"Innocent ≥{REVIEW_MIN:.2f}", True),
    ("recall_high", f"Recall ≥{HIGH_MIN:.2f}", True),
    ("innocent_high", f"Innocent ≥{HIGH_MIN:.2f}", True),
)


def render_markdown(
    run: ClassEvalRun,
    rows: Sequence[CorpusScore],
    baseline: ClassEvalRun | None = None,
    fp_rows: Sequence[dict[str, Any]] = (),
) -> str:
    """The scoreboard as Markdown."""
    lines = [
        "# Accuracy scoreboard",
        "",
        f"- Run: `{run.run_id}`"
        + (f", compared with `{baseline.run_id}`" if baseline else ""),
        (
            "- 95% intervals in brackets. Interval by class where a corpus has "
            f"≥{MIN_CLUSTERS} classes; otherwise by labelled pair (marked *), which is "
            "too narrow because pairs share files."
        ),
        (
            "- Innocent: labelled innocent pairs in the band. Shown: share of all pairs "
            "in the band, labelled or not."
        ),
        "",
        "| Corpus | Classes | Labelled (copies) | "
        + " | ".join(title for _, title, _ in _COLUMNS)
        + f" | Shown ≥{REVIEW_MIN:.2f} | Shown ≥{HIGH_MIN:.2f} | Model |",
        "| --- | ---: | ---: | "
        + " | ".join("---:" for _ in _COLUMNS)
        + " | ---: | ---: | --- |",
    ]
    for row in rows:
        mark = "" if row.interval == "class" else "*"
        cells = [
            _fmt(row.metrics.get(key), row.ci.get(key), percent) + mark
            for key, _, percent in _COLUMNS
        ]
        model = ", ".join(Path(name).name for name in row.scored_with[:2])
        if len(row.scored_with) > 2:
            model = f"{len(row.scored_with)} fold models"
        lines.append(
            f"| {row.corpus} | {row.classes} | {row.labelled} ({row.copies}) | "
            + " | ".join(cells)
            + f" | {row.shown['review']:.1%} | {row.shown['high']:.1%} | {model} |"
        )
    if baseline is not None:
        lines += [
            "",
            f"## Difference against `{baseline.run_id}` (same labelled pairs)",
            "",
            "| Corpus | " + " | ".join(title for _, title, _ in _COLUMNS) + " |",
            "| --- | " + " | ".join("---:" for _ in _COLUMNS) + " |",
        ]
        for row in rows:
            cells = [
                _fmt_delta(row.delta.get(key), row.delta_ci.get(key), percent)
                for key, _, percent in _COLUMNS
            ]
            lines.append(f"| {row.corpus} | " + " | ".join(cells) + " |")
    if fp_rows:
        lines += [
            "",
            "## AI detection: human-written files flagged",
            "",
            "| Corpus | Threshold | Files | Flagged | Rate (95% Wilson) |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
        for fp in fp_rows:
            lines.append(
                f"| {fp['corpus']} | ≥{fp['threshold']} | {fp['files']} | {fp['flagged']} "
                f"| {_fmt(fp['rate'], fp['ci'], True)} |"
            )
    return "\n".join(lines) + "\n"


def to_json(
    run: ClassEvalRun,
    rows: Sequence[CorpusScore],
    baseline: ClassEvalRun | None = None,
    fp_rows: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    """The scoreboard as JSON-safe data."""
    return {
        "run_id": run.run_id,
        "baseline_run_id": baseline.run_id if baseline else None,
        "bands": {"review": REVIEW_MIN, "high": HIGH_MIN},
        "corpora": [
            {
                "corpus": row.corpus,
                "classes": row.classes,
                "labelled": row.labelled,
                "copies": row.copies,
                "interval": row.interval,
                "metrics": row.metrics,
                "ci": row.ci,
                "shown": row.shown,
                "scored_with": row.scored_with,
                "delta": row.delta,
                "delta_ci": row.delta_ci,
            }
            for row in rows
        ],
        "human_fp": list(fp_rows),
    }
