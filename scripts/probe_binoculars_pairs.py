#!/usr/bin/env python3
"""Offline probe: does a stronger *code* model pair make Binoculars useful?

``scripts/probe-binoculars.py`` judges the pair the production detector loads,
on 25 AIGCodeSet files per class. This script compares candidate pairs on the
three corpora the AI-detection gate uses, with no production code changed:

1. ``corpora``  builds a manifest of the files to score: the CoDet-M4 Python
   test sample, the Kaggle student corpus (human only), the AIGCodeSet grouped
   holdout (the same ``GroupShuffleSplit(test_size=0.2, random_state=42)`` fold
   as ``benchmark_classifier``) and a stratified sample of its training fold.
   It also writes ``data/{ai,human}`` symlink trees so
   ``measure_ai_accuracy.py --datasets <out> --corpus aigc_holdout`` can run
   the production baseline on exactly the same files.
2. ``score``    computes raw Binoculars scores for one observer/performer pair
   and appends them to a JSONL cache (a killed run resumes where it stopped).
   It implements the reference formula directly with ``transformers``:
   ``log-perplexity(performer) / cross-perplexity(observer -> performer)``,
   lower meaning more machine-like. When both models do not fit on the GPU,
   it runs them one after the other per chunk of files.
3. ``report``   prints AUCs with paired bootstrap intervals against the
   production baseline (``measure_ai_accuracy.py --dump-scores``), per source
   and length band, plus offline replays of two fusions. Anything fitted
   (Binoculars thresholds, the stacked blend) is fitted on the AIGCodeSet
   *training* fold only, never on the files reported.

Usage (artifacts stay outside the repo)::

    A=/path/to/artifacts
    python scripts/probe_binoculars_pairs.py corpora --out $A/corpora
    python scripts/probe_binoculars_pairs.py score --manifest $A/corpora/manifest.jsonl \\
        --observer Qwen/Qwen2.5-Coder-1.5B --performer Qwen/Qwen2.5-Coder-1.5B-Instruct \\
        --cache $A/bino/qwen-coder-1.5b.jsonl
    python scripts/probe_binoculars_pairs.py report --manifest $A/corpora/manifest.jsonl \\
        --bino $A/bino/qwen-coder-1.5b.jsonl --baseline-dir $A/baseline
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import os
import random
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

DATASETS = REPO_ROOT / "data" / "datasets"
#: Files shorter than this are not scored in production (``min_scoring_lines``).
MIN_LINES = 15
#: Length band boundary used in the docs (15-40 vs 40+ lines).
LONG_LINES = 40
MAX_TOKENS = 512
AIGC_MIN_CODE_CHARS = 20
CODET_SOURCES = {"cf": "codeforces", "gh": "github", "lc": "leetcode"}
BOOTSTRAP_ROUNDS = 2000
FP_THRESHOLDS = (0.40, 0.50, 0.70)


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------- #
def line_count(code: str) -> int:
    """Same count as the orchestrator's length gate."""
    return len(code.removeprefix("﻿").splitlines())


def codet_source(name: str) -> str:
    """``codet_cf_ai_012__...`` -> ``codeforces``."""
    parts = name.split("_")
    return CODET_SOURCES.get(parts[1], "unknown") if len(parts) > 1 else "unknown"


def length_band(lines: int) -> str:
    """Length band label used in the report."""
    if lines < MIN_LINES:
        return "<15"
    return "15-40" if lines < LONG_LINES else "40+"


def _parses(code: str) -> bool:
    """Whether ``code`` is valid Python 3."""
    try:
        ast.parse(code)
    except (SyntaxError, ValueError):
        return False
    return True


def roc_auc(positives: Sequence[float], negatives: Sequence[float]) -> float:
    """ROC-AUC via the Mann-Whitney identity, ties counted as half."""
    if not positives or not negatives:
        return float("nan")
    combined = sorted([(v, 1) for v in positives] + [(v, 0) for v in negatives])
    rank_sum = 0.0
    i = 0
    while i < len(combined):
        j = i
        while j + 1 < len(combined) and combined[j + 1][0] == combined[i][0]:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        rank_sum += avg_rank * sum(label for _, label in combined[i : j + 1])
        i = j + 1
    n_pos, n_neg = len(positives), len(negatives)
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def paired_bootstrap_gain(
    ai_pairs: Sequence[tuple[float, float]],
    human_pairs: Sequence[tuple[float, float]],
    rounds: int = BOOTSTRAP_ROUNDS,
    seed: int = 17,
) -> tuple[float, float, float]:
    """AUC(candidate) - AUC(baseline) with a 95% paired bootstrap interval.

    Each pair is ``(baseline_score, candidate_score)`` for one file. Files are
    resampled within each class, and both scores travel together, so the
    interval reflects only the difference between the two scorers.
    """
    if not ai_pairs or not human_pairs:
        return float("nan"), float("nan"), float("nan")

    def gain(
        ai: Sequence[tuple[float, float]], hu: Sequence[tuple[float, float]]
    ) -> float:
        return roc_auc([c for _, c in ai], [c for _, c in hu]) - roc_auc(
            [b for b, _ in ai], [b for b, _ in hu]
        )

    point = gain(ai_pairs, human_pairs)
    rng = random.Random(seed)
    gains = sorted(
        gain(
            [ai_pairs[rng.randrange(len(ai_pairs))] for _ in ai_pairs],
            [human_pairs[rng.randrange(len(human_pairs))] for _ in human_pairs],
        )
        for _ in range(rounds)
    )
    low = gains[int(0.025 * (rounds - 1))]
    high = gains[math.ceil(0.975 * (rounds - 1))]
    return point, low, high


def bootstrap_auc_interval(
    positives: Sequence[float],
    negatives: Sequence[float],
    rounds: int = BOOTSTRAP_ROUNDS,
    seed: int = 17,
) -> tuple[float, float]:
    """95% bootstrap interval of a single AUC (resampling within class)."""
    if not positives or not negatives:
        return float("nan"), float("nan")
    rng = random.Random(seed)
    values = sorted(
        roc_auc(
            [positives[rng.randrange(len(positives))] for _ in positives],
            [negatives[rng.randrange(len(negatives))] for _ in negatives],
        )
        for _ in range(rounds)
    )
    return values[int(0.025 * (rounds - 1))], values[math.ceil(0.975 * (rounds - 1))]


def fit_binoculars_thresholds(
    ai_raw: Sequence[float], human_raw: Sequence[float], target_fpr: float = 0.01
) -> tuple[float, float]:
    """Fit ``(fpr_threshold, accuracy_threshold)`` for a pair from labelled scores.

    Lower raw means more AI-like. ``fpr_threshold`` is the largest cut at which
    at most ``target_fpr`` of human files fall at or below it; the accuracy
    threshold is the balanced-accuracy-maximising cut. The production mapping
    needs ``fpr < accuracy``: the FPR cut is capped at the accuracy cut, and the
    accuracy cut is then pushed just above it when the two coincide.
    """
    human_sorted = sorted(human_raw)
    allowed = math.floor(target_fpr * len(human_sorted))
    fpr_threshold = human_sorted[allowed] - 1e-6 if human_sorted else 0.0
    best_cut, best_acc = fpr_threshold, -1.0
    for cut in sorted(set(ai_raw) | set(human_raw)):
        tpr = sum(v <= cut for v in ai_raw) / len(ai_raw)
        tnr = sum(v > cut for v in human_raw) / len(human_raw)
        if (tpr + tnr) / 2 > best_acc:
            best_cut, best_acc = cut, (tpr + tnr) / 2
    # The low-FPR cut must not sit above the accuracy cut (separable data).
    fpr_threshold = min(fpr_threshold, best_cut)
    accuracy_threshold = max(best_cut, fpr_threshold + 1e-3)
    return fpr_threshold, accuracy_threshold


def binoculars_from_logits(
    observer_logits: Any, performer_logits: Any, input_ids: Any
) -> float:
    """Reference Binoculars score for one unpadded sequence.

    ``observer_logits`` and ``performer_logits`` are ``[T, V]`` tensors from the
    same tokenisation; ``input_ids`` is ``[T]``. Returns
    ``mean CE(performer, next token) / mean CE(softmax(observer), performer)``,
    matching ``binoculars.detector`` (perplexity uses the performer, the
    cross term weights the performer's log-probabilities by the observer's
    distribution).
    """
    import torch
    import torch.nn.functional as F

    obs = observer_logits[:-1].float()
    perf = performer_logits[:-1].float()
    targets = input_ids[1:].to(perf.device)
    log_ppl = F.cross_entropy(perf, targets, reduction="mean")
    x_ent = -(
        torch.softmax(obs.to(perf.device), dim=-1) * torch.log_softmax(perf, dim=-1)
    ).sum(-1)
    return float(log_ppl / x_ent.mean())


# --------------------------------------------------------------------------- #
# corpora
# --------------------------------------------------------------------------- #
def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _codet_rows() -> list[dict[str, Any]]:
    root = DATASETS / "codet_m4" / "data"
    rows = []
    for label_dir, label in (("ai", 1), ("human", 0)):
        for path in sorted((root / label_dir).glob("*.py")):
            rows.append(
                {
                    "corpus": "codet_m4",
                    "name": f"{label_dir}/{path.name}",
                    "path": str(path),
                    "label": label,
                    "source": codet_source(path.name),
                }
            )
    return rows


def _kaggle_rows() -> list[dict[str, Any]]:
    root = DATASETS / "kaggle_student_code"
    return [
        {
            "corpus": "kaggle",
            "name": path.name,
            "path": str(path),
            "label": 0,
            "source": "kaggle",
        }
        for path in sorted(root.glob("*.py"))
    ]


def _progpedia_rows() -> list[dict[str, Any]]:
    """Pre-LLM classroom Python (PROGpedia, 2003-2020): a second human-only control.

    Each student's latest accepted Python 3 solution of ``MIN_LINES``+ lines
    that parses, named ``pp<problem>__human__<index>.py`` (no student ids).
    """
    from src.backend.benchmark.generators.classroom_copies import load_python_solutions

    root = DATASETS / "progpedia"
    latest: dict[str, dict[str, Path]] = {}
    for path in sorted(root.glob("*/ACCEPTED/*/*.py")):
        latest.setdefault(path.parts[-4], {})[path.parts[-2].split("_")[0]] = path
    rows = []
    for problem, solutions in load_python_solutions(root).items():
        paths = [latest[problem][student] for student, _ in solutions]
        for index, ((_student, code), path) in enumerate(zip(solutions, paths)):
            if line_count(code) >= MIN_LINES and _parses(code):
                rows.append(
                    {
                        "corpus": "progpedia_human",
                        "name": f"pp{problem}__human__{index:04d}.py",
                        "path": str(path),
                        "label": 0,
                        "source": problem,
                    }
                )
    return rows


def _aigc_rows(train_per_class: int, seed: int) -> list[dict[str, Any]]:
    """AIGCodeSet grouped holdout plus a stratified sample of the training fold."""
    from sklearn.model_selection import GroupShuffleSplit

    data_dir = DATASETS / "aigcodeset" / "data"
    records = []
    for line in (data_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        path = data_dir / ("ai" if record["label"] == 1 else "human") / record["file"]
        # Same filter as benchmark_classifier.load_dataset_full, so the split
        # indices line up with the published grouped fold.
        if len(path.read_text(encoding="utf-8").strip()) < AIGC_MIN_CODE_CHARS:
            continue
        records.append((record, path))
    labels = [int(r["label"]) for r, _ in records]
    groups = [str(r["problem_id"]) for r, _ in records]
    split = GroupShuffleSplit(n_splits=1, test_size=0.2, random_state=42)
    train_idx, test_idx = next(iter(split.split(labels, labels, groups)))
    rng = random.Random(seed)
    picked_train: list[int] = []
    for label in (1, 0):
        pool = [i for i in train_idx if labels[i] == label]
        picked_train += rng.sample(pool, min(train_per_class, len(pool)))
    rows = []
    for corpus, indices in (
        ("aigc_holdout", test_idx),
        ("aigc_train", sorted(picked_train)),
    ):
        for i in indices:
            record, path = records[i]
            rows.append(
                {
                    "corpus": corpus,
                    "name": f"{'ai' if labels[i] else 'human'}/{path.name}",
                    "path": str(path),
                    "label": labels[i],
                    "source": str(record.get("llm") or "unknown"),
                    "problem": groups[i],
                }
            )
    return rows


def cmd_corpora(args: argparse.Namespace) -> None:
    """Write the manifest and the symlink trees for the baseline runs."""
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = (
        _codet_rows()
        + _kaggle_rows()
        + _progpedia_rows()
        + _aigc_rows(args.train_per_class, args.seed)
    )
    for row in rows:
        row["lines"] = line_count(_read(Path(row["path"])))
    with (out / "manifest.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row) + "\n")
    for corpus in ("aigc_holdout", "aigc_train"):
        for row in (r for r in rows if r["corpus"] == corpus):
            link = out / corpus / "data" / row["name"]
            link.parent.mkdir(parents=True, exist_ok=True)
            if not link.exists():
                link.symlink_to(row["path"])
    counts: dict[str, list[int]] = {}
    for row in rows:
        counts.setdefault(row["corpus"], [0, 0])[row["label"]] += 1
    for corpus, (human, ai) in counts.items():
        print(f"{corpus:13s} ai={ai:5d} human={human:5d}")


# --------------------------------------------------------------------------- #
# score
# --------------------------------------------------------------------------- #
def _load_manifest(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def _load_cache(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[(row["corpus"], row["name"])] = row
    return out


def _free_gpu_bytes() -> int:
    import torch

    if not torch.cuda.is_available():
        return 0
    free, _total = torch.cuda.mem_get_info()
    return int(free)


def _model_bytes(model: Any) -> int:
    return sum(p.numel() * p.element_size() for p in model.parameters())


def _wait_for_gpu(need: int, poll_seconds: float = 20.0) -> None:
    """Block until ``need`` bytes (plus headroom) are free on the shared GPU.

    The GPU is shared with other services; moving a model in while they hold
    the memory fails inside the CUDA allocator, so wait instead of crashing.
    """
    headroom = int(1.2 * 1024**3)
    waited = 0.0
    while _free_gpu_bytes() < need + headroom:
        if waited == 0.0:
            print(
                f"  waiting for {(need + headroom) / 1024**3:.1f} GiB of GPU memory",
                flush=True,
            )
        time.sleep(poll_seconds)
        waited += poll_seconds


def _forward_logits(model: Any, ids: Any) -> Any:
    import torch

    with torch.inference_mode():
        return model(input_ids=ids.unsqueeze(0).to(model.device)).logits[0]


def cmd_score(args: argparse.Namespace) -> None:
    """Score every manifest file of 15+ lines with one pair, resumably."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    rows = [r for r in _load_manifest(Path(args.manifest)) if r["lines"] >= MIN_LINES]
    if args.corpora:
        rows = [r for r in rows if r["corpus"] in set(args.corpora.split(","))]
    cache_path = Path(args.cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    done = _load_cache(cache_path)
    todo = [r for r in rows if (r["corpus"], r["name"]) not in done]
    if args.limit:
        todo = todo[: args.limit]
    print(
        f"{len(rows)} files of {MIN_LINES}+ lines, {len(todo)} still to score",
        flush=True,
    )
    if not todo:
        return

    tokenizer = AutoTokenizer.from_pretrained(args.observer)
    dtype = torch.float16 if torch.cuda.is_available() else torch.float32
    models = [
        AutoModelForCausalLM.from_pretrained(name, torch_dtype=dtype).eval()
        for name in (args.observer, args.performer)
    ]
    need = sum(_model_bytes(m) for m in models)
    # Leave room for activations and two [T, V] fp32 logit tensors.
    both_fit = torch.cuda.is_available() and _free_gpu_bytes() > need + 3 * 1024**3
    mode = "both-on-gpu" if both_fit else "swap"
    if both_fit:
        for m in models:
            m.to("cuda")
    print(f"mode={mode} weights={need / 1024**3:.1f} GiB", flush=True)

    encoded = []
    for row in todo:
        code = _read(Path(row["path"])).removeprefix("﻿")
        ids = tokenizer(
            code, return_tensors="pt", truncation=True, max_length=MAX_TOKENS
        )["input_ids"][0]
        encoded.append((row, ids))

    started = time.time()
    scored = 0
    with cache_path.open("a", encoding="utf-8") as handle:
        for start in range(0, len(encoded), args.chunk):
            chunk = encoded[start : start + args.chunk]
            chunk_start = time.time()
            if both_fit:
                results = []
                for row, ids in chunk:
                    obs = _forward_logits(models[0], ids)
                    perf = _forward_logits(models[1], ids)
                    results.append(binoculars_from_logits(obs, perf, ids))
            else:
                # Observer pass for the whole chunk, kept on the CPU in fp16,
                # then swap in the performer.
                device = "cuda" if torch.cuda.is_available() else "cpu"
                if device == "cuda":
                    _wait_for_gpu(_model_bytes(models[0]))
                models[0].to(device)
                observer_out = [
                    _forward_logits(models[0], ids).to("cpu") for _, ids in chunk
                ]
                models[0].to("cpu")
                torch.cuda.empty_cache()
                if device == "cuda":
                    _wait_for_gpu(_model_bytes(models[1]))
                models[1].to(device)
                results = []
                for (row, ids), obs in zip(chunk, observer_out):
                    perf = _forward_logits(models[1], ids)
                    results.append(
                        binoculars_from_logits(obs.to(perf.device), perf, ids)
                    )
                models[1].to("cpu")
                torch.cuda.empty_cache()
            per_file = (time.time() - chunk_start) / max(1, len(chunk))
            for (row, ids), raw in zip(chunk, results):
                handle.write(
                    json.dumps(
                        {
                            "corpus": row["corpus"],
                            "name": row["name"],
                            "raw": raw,
                            "tokens": int(ids.numel()),
                            "seconds": round(per_file, 4),
                            "observer": args.observer,
                            "performer": args.performer,
                            "mode": mode,
                        }
                    )
                    + "\n"
                )
            handle.flush()
            scored += len(chunk)
            rate = (time.time() - started) / scored
            print(f"  {scored}/{len(encoded)}  {rate:.3f} s/file", flush=True)


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
def _baseline_rows(baseline_dir: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Index measure_ai_accuracy dumps by (corpus, name)."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    for corpus, filename in (
        ("codet_m4", "codet_m4_baseline.json"),
        ("aigc_holdout", "aigc_holdout_baseline.json"),
        ("aigc_train", "aigc_train_baseline.json"),
    ):
        path = baseline_dir / filename
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for key, prefix in (("ai", "ai/"), ("human", "human/")):
            for row in payload.get(key, []):
                index[(corpus, prefix + row["name"])] = row
        if corpus == "codet_m4":
            for row in payload.get("students", []):
                index[("kaggle", row["name"])] = row
    return index


def _orchestrator_replay() -> Callable[[dict[str, Any], float, float], float]:
    """Return ``f(baseline_row, bino_probability, bino_confidence) -> final score``.

    Mirrors the orchestrator's ``bino_result["available"]`` branch: the
    Binoculars probability joins the signals, ``_weighted_fuse`` replaces the
    classifier blend, confidence is ``0.6 * bino + 0.4 * fused`` and the
    false-positive safeguards run last. No calibrator file is used (none is
    shipped).
    """
    from src.backend.engines.ai.orchestrator import (
        AIDetectionOrchestrator,
        apply_fp_safeguards,
    )

    orch = AIDetectionOrchestrator()
    safeguards = orch._safeguards_config()

    def replay(row: dict[str, Any], bino_prob: float, bino_conf: float) -> float:
        signals = {k: float(v) for k, v in (row.get("signals") or {}).items()}
        signals["binoculars"] = bino_prob
        fused = orch._weighted_fuse(signals)
        guard = {k: v for k, v in signals.items() if k != "pattern_repetition"}
        conf = 0.6 * bino_conf + 0.4 * orch.legacy_engine._confidence(guard, fused)
        final, _conf, _notes = apply_fp_safeguards(fused, conf, guard, safeguards)
        return float(final)

    return replay


def _bino_prob_conf(raw: float, fpr_t: float, acc_t: float) -> tuple[float, float]:
    from src.backend.engines.ai.binoculars_detector import (
        binoculars_score_to_probability,
    )

    prob = binoculars_score_to_probability(raw, fpr_t, acc_t)
    mid, half = (fpr_t + acc_t) / 2, (acc_t - fpr_t) / 2
    conf = min(0.9, 0.4 + 2.0 * (abs(raw - mid) / half)) if half else 0.5
    return prob, min(0.9, max(0.1, conf))


def _fit_stack(
    train: list[tuple[float, float, int]]
) -> Callable[[float, float], float]:
    """Logistic blend of (baseline final score, -raw Binoculars) on the training fold."""
    from sklearn.linear_model import LogisticRegression

    model = LogisticRegression()
    model.fit([[b, -r] for b, r, _ in train], [y for _, _, y in train])
    print(
        f"stacked blend (fit on aigc_train, n={len(train)}): "
        f"coef baseline={model.coef_[0][0]:.3f} bino={model.coef_[0][1]:.3f} "
        f"intercept={model.intercept_[0]:.3f}"
    )
    return lambda b, r: float(model.predict_proba([[b, -r]])[0][1])


def _fmt(value: float) -> str:
    return "  n/a" if math.isnan(value) else f"{value:.3f}"


def _fp_rates(scores: Iterable[float], total: int) -> list[float]:
    values = list(scores)
    return [sum(v >= t for v in values) / total for t in FP_THRESHOLDS]


def cmd_report(args: argparse.Namespace) -> None:
    """Print the gate table for one pair against the production baseline."""
    manifest = {
        (r["corpus"], r["name"]): r for r in _load_manifest(Path(args.manifest))
    }
    bino = _load_cache(Path(args.bino))
    base = _baseline_rows(Path(args.baseline_dir))
    pair = next(iter(bino.values()), {})
    print(
        f"pair: {pair.get('observer')} / {pair.get('performer')}  ({pair.get('mode')})"
    )
    secs = [r["seconds"] for r in bino.values()]
    if secs:
        print(
            f"seconds per file (T4, <= {MAX_TOKENS} tokens): median {sorted(secs)[len(secs) // 2]:.3f}"
        )

    def joined(corpus: str) -> list[dict[str, Any]]:
        out = []
        for key, row in manifest.items():
            if key[0] != corpus or row["lines"] < MIN_LINES or key not in bino:
                continue
            out.append({**row, "raw": bino[key]["raw"], "base": base.get(key)})
        return out

    train = joined("aigc_train")
    if not train:
        raise SystemExit("no aigc_train scores: thresholds and blends are fitted there")
    fpr_t, acc_t = fit_binoculars_thresholds(
        [r["raw"] for r in train if r["label"] == 1],
        [r["raw"] for r in train if r["label"] == 0],
    )
    print(f"thresholds fitted on aigc_train: fpr={fpr_t:.4f} accuracy={acc_t:.4f}")
    replay = _orchestrator_replay()
    stack_train = [
        (float(r["base"]["ai_probability"]), r["raw"], r["label"])
        for r in train
        if r["base"] is not None
    ]
    stack = _fit_stack(stack_train) if len({y for *_, y in stack_train}) == 2 else None

    def variants(r: dict[str, Any]) -> dict[str, float]:
        out = {"bino_alone": -r["raw"]}
        if r["base"] is not None:
            out["baseline"] = float(r["base"]["ai_probability"])
            prob, conf = _bino_prob_conf(r["raw"], fpr_t, acc_t)
            out["orchestrator_fuse"] = replay(r["base"], prob, conf)
            if stack is not None:
                out["stacked"] = stack(out["baseline"], r["raw"])
        return out

    names = ["bino_alone", "orchestrator_fuse", "stacked"]
    for corpus in ("aigc_train", "aigc_holdout", "codet_m4"):
        rows = joined(corpus)
        for r in rows:
            r["v"] = variants(r)
        print(f"\n=== {corpus} (files of {MIN_LINES}+ lines) ===")
        slices: list[tuple[str, Callable[[dict[str, Any]], bool]]] = [
            ("all", lambda r: True)
        ]
        if corpus == "codet_m4":
            slices += [
                (s, lambda r, s=s: r["source"] == s) for s in CODET_SOURCES.values()
            ]
        slices += [
            ("15-40 lines", lambda r: length_band(r["lines"]) == "15-40"),
            ("40+ lines", lambda r: length_band(r["lines"]) == "40+"),
        ]
        print(
            f"{'slice':14s} {'n_ai':>5s} {'n_hu':>5s} {'baseline':>9s}  "
            + "  ".join(f"{n:>30s}" for n in names)
        )
        for label, keep in slices:
            sel = [r for r in rows if keep(r) and "baseline" in r["v"]]
            ai = [r for r in sel if r["label"] == 1]
            hu = [r for r in sel if r["label"] == 0]
            base_auc = roc_auc(
                [r["v"]["baseline"] for r in ai], [r["v"]["baseline"] for r in hu]
            )
            cells = []
            for name in names:
                if not all(name in r["v"] for r in sel):
                    cells.append(f"{'n/a':>30s}")
                    continue
                auc = roc_auc([r["v"][name] for r in ai], [r["v"][name] for r in hu])
                gain, lo, hi = paired_bootstrap_gain(
                    [(r["v"]["baseline"], r["v"][name]) for r in ai],
                    [(r["v"]["baseline"], r["v"][name]) for r in hu],
                    rounds=args.rounds,
                )
                cells.append(
                    f"{_fmt(auc)} ({gain:+.3f} [{lo:+.3f},{hi:+.3f}])".rjust(30)
                )
            print(
                f"{label:14s} {len(ai):5d} {len(hu):5d} {_fmt(base_auc):>9s}  "
                + "  ".join(cells)
            )

    codet_ai = [-r["raw"] for r in joined("codet_m4") if r["label"] == 1]
    print(
        f"\n=== Human-only corpora under the cuts fitted on aigc_train ({MIN_LINES}+ lines) ==="
    )
    print(
        f"{'corpus':18s} {'n':>4s} {'median raw':>10s} {'<=fpr cut':>9s} {'<=acc cut':>9s} {'AUC vs CoDet AI':>15s}"
    )
    for corpus in ("aigc_train", "codet_m4", "kaggle", "progpedia_human"):
        raws = [r["raw"] for r in joined(corpus) if r["label"] == 0]
        if not raws:
            continue
        print(
            f"{corpus:18s} {len(raws):4d} {sorted(raws)[len(raws) // 2]:10.3f} "
            f"{sum(v <= fpr_t for v in raws) / len(raws):9.1%} "
            f"{sum(v <= acc_t for v in raws) / len(raws):9.1%} "
            f"{roc_auc(codet_ai, [-v for v in raws]):15.3f}"
        )

    students = [r for r in manifest.values() if r["corpus"] == "kaggle"]
    total = len(students)
    scored = joined("kaggle")
    for r in scored:
        r["v"] = variants(r)
    print(
        f"\n=== Kaggle student false positives (n={total}; short files count as not flagged) ==="
    )
    print(f"{'score':18s} " + " ".join(f"FP@{t:.2f}" for t in FP_THRESHOLDS))
    for name in ("baseline", "orchestrator_fuse", "stacked"):
        if not scored or not all(name in r["v"] for r in scored):
            continue
        rates = _fp_rates((r["v"][name] for r in scored), total)
        print(f"{name:18s} " + " ".join(f"{x:7.1%}" for x in rates))


def main() -> None:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("corpora", help="build the manifest and symlink trees")
    p.add_argument("--out", required=True)
    p.add_argument("--train-per-class", type=int, default=400)
    p.add_argument("--seed", type=int, default=17)
    p = sub.add_parser("score", help="score a pair into a resumable JSONL cache")
    p.add_argument("--manifest", required=True)
    p.add_argument("--observer", required=True)
    p.add_argument("--performer", required=True)
    p.add_argument("--cache", required=True)
    p.add_argument("--corpora", default="", help="comma-separated subset of corpora")
    p.add_argument("--chunk", type=int, default=16)
    p.add_argument(
        "--limit", type=int, default=0, help="score at most this many (smoke test)"
    )
    p = sub.add_parser("report", help="gate table against the production baseline")
    p.add_argument("--manifest", required=True)
    p.add_argument("--bino", required=True)
    p.add_argument("--baseline-dir", required=True)
    p.add_argument("--rounds", type=int, default=BOOTSTRAP_ROUNDS)
    args = parser.parse_args()
    os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
    {"corpora": cmd_corpora, "score": cmd_score, "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    main()
