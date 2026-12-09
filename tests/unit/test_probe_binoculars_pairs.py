"""Unit tests for the offline Binoculars pair probe (scripts/probe_binoculars_pairs.py)."""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "probe_binoculars_pairs.py"


@pytest.fixture(scope="module")
def probe():
    """Load the script as a module (it lives outside the package)."""
    spec = importlib.util.spec_from_file_location("probe_binoculars_pairs", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_roc_auc_perfect_inverted_and_ties(probe):
    assert probe.roc_auc([0.9, 0.8], [0.1, 0.2]) == 1.0
    assert probe.roc_auc([0.1, 0.2], [0.9, 0.8]) == 0.0
    assert probe.roc_auc([0.5, 0.5], [0.5, 0.5]) == 0.5
    assert math.isnan(probe.roc_auc([], [0.1]))


def test_roc_auc_matches_hand_count(probe):
    # 3 AI x 2 human = 6 pairs; AI wins 3, ties 1, loses 2 -> 3.5 / 6.
    assert probe.roc_auc([0.9, 0.5, 0.2], [0.5, 0.3]) == pytest.approx(3.5 / 6)


def test_paired_bootstrap_identical_scorers_is_zero(probe):
    ai = [(v, v) for v in (0.6, 0.7, 0.8, 0.4)]
    hu = [(v, v) for v in (0.3, 0.5, 0.2, 0.45)]
    gain, low, high = probe.paired_bootstrap_gain(ai, hu, rounds=200)
    assert gain == low == high == 0.0


def test_paired_bootstrap_better_candidate_has_positive_interval(probe):
    # Candidate separates perfectly; baseline is inverted.
    ai = [(0.1 + i * 0.01, 0.9 + i * 0.001) for i in range(30)]
    hu = [(0.8 + i * 0.01, 0.2 + i * 0.001) for i in range(30)]
    gain, low, high = probe.paired_bootstrap_gain(ai, hu, rounds=200)
    assert gain == pytest.approx(1.0)
    assert low > 0 and high >= low


def test_fit_thresholds_orders_cuts_and_bounds_human_fpr(probe):
    ai = [0.70 + 0.002 * i for i in range(100)]
    human = [0.95 + 0.002 * i for i in range(100)]
    fpr_t, acc_t = probe.fit_binoculars_thresholds(ai, human, target_fpr=0.01)
    assert fpr_t < acc_t
    assert sum(v <= fpr_t for v in human) <= 1
    # Fully separated classes: the accuracy cut sits between them.
    assert max(ai) <= acc_t < min(human)


def test_codet_source_and_length_band(probe):
    assert probe.codet_source("codet_cf_ai_012__001__00001.py") == "codeforces"
    assert probe.codet_source("codet_gh_human_3__001__00002.py") == "github"
    assert probe.codet_source("codet_lc_ai_0__001__00003.py") == "leetcode"
    assert probe.codet_source("other.py") == "unknown"
    assert probe.length_band(14) == "<15"
    assert probe.length_band(15) == "15-40"
    assert probe.length_band(40) == "40+"


def test_line_count_ignores_bom(probe):
    assert probe.line_count("﻿a = 1\nb = 2\n") == 2


def test_binoculars_from_logits_matches_manual_formula(probe):
    torch = pytest.importorskip("torch")
    torch.manual_seed(0)
    steps, vocab = 6, 11
    obs = torch.randn(steps, vocab)
    perf = torch.randn(steps, vocab)
    ids = torch.randint(0, vocab, (steps,))
    # Manual: mean over positions t < T-1 of -log p_perf(ids[t+1]) divided by
    # the mean over the same positions of -sum_v p_obs(v) log p_perf(v).
    log_p = torch.log_softmax(perf[:-1], dim=-1)
    nll = -log_p[torch.arange(steps - 1), ids[1:]].mean()
    cross = -(torch.softmax(obs[:-1], dim=-1) * log_p).sum(-1).mean()
    expected = float(nll / cross)
    assert probe.binoculars_from_logits(obs, perf, ids) == pytest.approx(
        expected, rel=1e-5
    )


def test_identical_models_give_ratio_of_nll_to_entropy(probe):
    torch = pytest.importorskip("torch")
    logits = torch.zeros(4, 5)
    ids = torch.tensor([0, 1, 2, 3])
    # Uniform distribution: NLL == entropy == log(5), so the score is 1.
    assert probe.binoculars_from_logits(logits, logits, ids) == pytest.approx(1.0)
