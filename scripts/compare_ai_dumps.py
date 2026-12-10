"""Compare two ``measure_ai_accuracy.py --dump-scores`` files, file by file.

Used to judge a retrained AI classifier against production on the same corpus.
Only files both runs scored (not "too short") are compared. Prints AUC per
slice (all, CoDet-M4 source, 15-40 / 40+ lines) with the paired bootstrap gain
and its 95% interval, plus Kaggle student false-positive rates at the product's
bands (abstained student files count as not flagged, as in the product).

Usage:
    python scripts/compare_ai_dumps.py baseline.json candidate.json --label cand
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

SCRIPTS = Path(__file__).resolve().parent
LONG_LINES = 40
FP_THRESHOLDS = (0.40, 0.50, 0.70)


def _probe() -> Any:
    """The AUC and bootstrap helpers of ``probe_binoculars_pairs.py``."""
    spec = importlib.util.spec_from_file_location(
        "probe_binoculars_pairs", SCRIPTS / "probe_binoculars_pairs.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def paired_rows(
    base: dict[str, Any], cand: dict[str, Any]
) -> list[tuple[str, int, int, float, float]]:
    """(name, label, lines, baseline score, candidate score) for files both scored."""
    rows = []
    for key, label in (("ai", 1), ("human", 0)):
        cand_by_name = {r["name"]: r for r in cand.get(key, [])}
        for b in base.get(key, []):
            c = cand_by_name.get(b["name"])
            if c is None or b.get("abstained") or c.get("abstained"):
                continue
            rows.append(
                (b["name"], label, b["lines"], b["ai_probability"], c["ai_probability"])
            )
    return rows


def fp_rates(scores: Sequence[float]) -> list[float]:
    """Share of scores at or above each product band."""
    if not scores:
        return [float("nan")] * len(FP_THRESHOLDS)
    return [sum(s >= t for s in scores) / len(scores) for t in FP_THRESHOLDS]


def compare(base: dict[str, Any], cand: dict[str, Any], label: str) -> list[str]:
    """The report lines."""
    probe = _probe()
    rows = paired_rows(base, cand)
    slices: list[tuple[str, Callable[[tuple], bool]]] = [("all", lambda r: True)]
    slices += [
        (src, lambda r, src=src: probe.codet_source(r[0]) == src)
        for src in probe.CODET_SOURCES.values()
    ]
    slices += [
        (f"15-{LONG_LINES}", lambda r: r[2] < LONG_LINES),
        (f"{LONG_LINES}+", lambda r: r[2] >= LONG_LINES),
    ]
    out = [
        f"{'slice':10s} {'n_ai':>5s} {'n_hu':>5s} {'base':>6s} {label:>8s}  gain [95% CI]"
    ]
    for name, keep in slices:
        chosen = [r for r in rows if keep(r)]
        ai = [(r[3], r[4]) for r in chosen if r[1] == 1]
        hu = [(r[3], r[4]) for r in chosen if r[1] == 0]
        if not ai or not hu:
            continue
        gain, low, high = probe.paired_bootstrap_gain(ai, hu)
        base_auc = probe.roc_auc([b for b, _ in ai], [b for b, _ in hu])
        cand_auc = probe.roc_auc([c for _, c in ai], [c for _, c in hu])
        out.append(
            f"{name:10s} {len(ai):5d} {len(hu):5d} {base_auc:6.3f} {cand_auc:8.3f}"
            f"  {gain:+.3f} [{low:+.3f},{high:+.3f}]"
        )
    for name, dump in (("base", base), (label, cand)):
        students = [r["ai_probability"] for r in dump.get("students", [])]
        if students:
            rates = " ".join(
                f"@{t:.2f}:{rate:.1%}"
                for t, rate in zip(FP_THRESHOLDS, fp_rates(students))
            )
            out.append(f"Kaggle FP {name:10s} n={len(students)} {rates}")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--label", default="cand")
    args = parser.parse_args(argv)
    base, cand = (
        json.loads(p.read_text(encoding="utf-8"))
        for p in (args.baseline, args.candidate)
    )
    print("\n".join(compare(base, cand, args.label)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
