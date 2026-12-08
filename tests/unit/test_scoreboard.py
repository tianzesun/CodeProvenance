"""Accuracy scoreboard: metrics, intervals and run loading."""

import json

import numpy as np
import pytest
from sklearn.metrics import roc_auc_score

from src.backend.benchmark import scoreboard


def _write_run(directory, run_id, pairs, classes):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{run_id}.json").write_text(
        json.dumps({"run_id": run_id, "classes": classes}), encoding="utf-8"
    )
    (directory / f"{run_id}_labelled_pairs.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in pairs), encoding="utf-8"
    )


def _pairs(classes=8, per_class=10, shift=0.0, seed=0):
    rng = np.random.default_rng(seed)
    rows = []
    for c in range(classes):
        for i in range(per_class):
            label = i % 2
            score = float(
                np.clip(rng.normal(0.6 if label else 0.3, 0.15) + shift, 0, 1)
            )
            rows.append(
                {
                    "class": f"conplag/{c}",
                    "file_a": f"a{i}",
                    "file_b": f"b{i}",
                    "label": label,
                    "score": score,
                }
            )
    return rows


def _class_rows(pairs):
    by_class = {}
    for row in pairs:
        by_class.setdefault(row["class"], []).append(row)
    out = []
    for name, rows in by_class.items():
        flagged = {
            f"{cut:.2f}": {"flagged": sum(r["score"] >= cut for r in rows)}
            for cut in (scoreboard.REVIEW_MIN, scoreboard.HIGH_MIN)
        }
        out.append({"name": name, "pairs": len(rows), "at_threshold": flagged})
    return out


def test_auc_matches_scikit_learn_including_ties():
    labels = np.array([0, 0, 1, 1, 0, 1, 1, 0])
    scores = np.array([0.1, 0.4, 0.4, 0.8, 0.5, 0.5, 0.9, 0.2])
    assert scoreboard.auc(labels, scores) == pytest.approx(
        roc_auc_score(labels, scores)
    )
    assert scoreboard.auc(np.array([1, 1]), np.array([0.2, 0.3])) is None


def test_wilson_interval_matches_the_published_false_positive_figure():
    """5 of 174 is the 2.9% the product publishes; its interval is roughly 1.2-6.5%."""
    low, high = scoreboard.wilson_interval(5, 174)
    assert low == pytest.approx(0.0123, abs=5e-4)
    assert high == pytest.approx(0.0654, abs=5e-4)


def test_a_many_class_corpus_is_bootstrapped_by_class(tmp_path):
    pairs = _pairs(classes=8)
    _write_run(tmp_path, "CLASS_EVAL_1", pairs, _class_rows(pairs))
    (row,) = scoreboard.score_runs(scoreboard.load_class_eval(tmp_path))
    assert row.interval == "class"
    low, high = row.ci["auc"]
    assert low <= row.metrics["auc"] <= high


def test_a_one_class_corpus_falls_back_to_pairs_and_says_so(tmp_path):
    pairs = [
        dict(r, **{"class": "kaggle_student_code"})
        for r in _pairs(classes=1, per_class=60)
    ]
    _write_run(tmp_path, "CLASS_EVAL_1", pairs, _class_rows(pairs))
    run = scoreboard.load_class_eval(tmp_path)
    (row,) = scoreboard.score_runs(run)
    assert row.interval == "pairs"
    assert "*" in scoreboard.render_markdown(run, [row])


def test_a_run_against_itself_differs_by_exactly_zero(tmp_path):
    pairs = _pairs()
    _write_run(tmp_path / "a", "CLASS_EVAL_1", pairs, _class_rows(pairs))
    run = scoreboard.load_class_eval(tmp_path / "a")
    (row,) = scoreboard.score_runs(run, run)
    assert row.delta["auc"] == 0.0
    assert row.delta_ci["auc"] == (0.0, 0.0)


def test_a_better_run_shows_a_positive_paired_difference(tmp_path):
    base = _pairs(seed=1)
    better = [
        dict(r, score=min(1.0, r["score"] + 0.3)) if r["label"] else r for r in base
    ]
    _write_run(tmp_path / "base", "CLASS_EVAL_1", base, _class_rows(base))
    _write_run(tmp_path / "new", "CLASS_EVAL_2", better, _class_rows(better))
    (row,) = scoreboard.score_runs(
        scoreboard.load_class_eval(tmp_path / "new"),
        scoreboard.load_class_eval(tmp_path / "base"),
    )
    assert row.delta["auc"] > 0
    assert row.delta_ci["auc"][0] > 0


def test_a_corpus_missing_from_the_baseline_is_scored_alone(tmp_path):
    base = _pairs(seed=1)
    extra = [
        dict(r, **{"class": r["class"].replace("conplag", "newset")}) for r in base
    ]
    _write_run(tmp_path / "base", "CLASS_EVAL_1", base, _class_rows(base))
    run_pairs = base + extra
    _write_run(tmp_path / "new", "CLASS_EVAL_2", run_pairs, _class_rows(run_pairs))
    rows = scoreboard.score_runs(
        scoreboard.load_class_eval(tmp_path / "new"),
        scoreboard.load_class_eval(tmp_path / "base"),
    )
    by_corpus = {row.corpus: row for row in rows}
    assert by_corpus["newset"].labelled == len(extra)
    assert by_corpus["newset"].metrics["auc"] is not None
    assert not by_corpus["newset"].delta
    assert by_corpus["conplag"].delta["auc"] == 0.0


def test_shown_share_counts_every_pair_not_only_labelled_ones(tmp_path):
    pairs = _pairs(classes=5)
    classes = _class_rows(pairs)
    for c in classes:  # 10 labelled pairs per class, but 100 pairs in the class
        c["pairs"] = 100
    _write_run(tmp_path, "CLASS_EVAL_1", pairs, classes)
    (row,) = scoreboard.score_runs(scoreboard.load_class_eval(tmp_path))
    flagged = sum(r["score"] >= scoreboard.REVIEW_MIN for r in pairs)
    assert row.shown["review"] == pytest.approx(flagged / 500)


def test_human_fp_rows_recover_counts_from_rates():
    artifact = {"corpora": {"kaggle": {"count": 174, "fp_at_0.70": 0.029, "mean": 0.3}}}
    (row,) = scoreboard.human_fp_rows(artifact)
    assert (row["flagged"], row["files"], row["threshold"]) == (5, 174, "0.70")
