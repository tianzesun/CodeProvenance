"""Unit tests for scripts/compare_ai_dumps.py (synthetic dumps only)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "compare_ai_dumps.py"


@pytest.fixture(scope="module")
def cmp():
    """Load the script as a module (it lives outside the package)."""
    spec = importlib.util.spec_from_file_location("compare_ai_dumps", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _row(name: str, score: float, lines: int = 20, abstained: bool = False) -> dict:
    return {
        "name": name,
        "ai_probability": score,
        "lines": lines,
        "abstained": abstained,
    }


def test_paired_rows_skip_files_either_run_abstained_on(cmp):
    base = {
        "ai": [_row("a1", 0.6), _row("a2", 0.0, abstained=True)],
        "human": [_row("h1", 0.2)],
    }
    cand = {
        "ai": [_row("a1", 0.7), _row("a2", 0.9)],
        "human": [_row("h1", 0.0, abstained=True)],
    }
    assert cmp.paired_rows(base, cand) == [("a1", 1, 20, 0.6, 0.7)]


def test_fp_rates_count_scores_at_or_above_each_band(cmp):
    assert cmp.fp_rates([0.1, 0.4, 0.5, 0.7]) == [0.75, 0.5, 0.25]


def test_compare_reports_gain_and_student_rates(cmp, tmp_path: Path, capsys):
    base = {
        "ai": [_row("codet_lc_ai_1", 0.4), _row("codet_lc_ai_2", 0.3, lines=50)],
        "human": [
            _row("codet_lc_human_1", 0.5),
            _row("codet_lc_human_2", 0.2, lines=50),
        ],
        "students": [_row("s1", 0.45), _row("s2", 0.1)],
    }
    cand = {
        "ai": [_row("codet_lc_ai_1", 0.8), _row("codet_lc_ai_2", 0.9, lines=50)],
        "human": [
            _row("codet_lc_human_1", 0.1),
            _row("codet_lc_human_2", 0.2, lines=50),
        ],
        "students": [_row("s1", 0.75), _row("s2", 0.1)],
    }
    paths = []
    for name, dump in (("b.json", base), ("c.json", cand)):
        paths.append(tmp_path / name)
        paths[-1].write_text(json.dumps(dump))
    assert cmp.main([str(paths[0]), str(paths[1]), "--label", "cand"]) == 0
    out = capsys.readouterr().out
    all_line = next(line for line in out.splitlines() if line.startswith("all"))
    assert "0.500" in all_line and "1.000" in all_line and "+0.500" in all_line
    assert any(line.startswith("leetcode") for line in out.splitlines())
    assert "Kaggle FP cand       n=2 @0.40:50.0% @0.50:50.0% @0.70:50.0%" in out
