"""The similarity bands and their measured false-flag rates have one source.

The results page kept three cut-off schemes of its own (0.9/0.75/0.5 for the
label, 0.75/0.45 for the score colour, 0.75 for the high-risk count) while every
pair's ``risk_level`` came from 0.35/0.65/0.85. The job payload now carries the
live cut-offs and, when they were measured at those cut-offs, the share of
innocent pairs that reach each band.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.backend.application.services.batch_detection_service import _risk_level
from src.backend.engines.similarity import fp_baseline
from src.backend.engines.similarity.fp_baseline import (
    CRITICAL_BAND_CUTOFF,
    HIGH_BAND_CUTOFF,
    REVIEW_BAND_CUTOFF,
    similarity_bands_payload,
)


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Each test reads the baseline file it expects, not a cached copy."""
    fp_baseline.reload_similarity_fp_baseline()
    yield
    fp_baseline.reload_similarity_fp_baseline()


@pytest.mark.parametrize(
    ("score", "level"),
    [
        (0.0, "LOW"),
        (REVIEW_BAND_CUTOFF - 0.001, "LOW"),
        (REVIEW_BAND_CUTOFF, "MEDIUM"),
        (HIGH_BAND_CUTOFF - 0.001, "MEDIUM"),
        (HIGH_BAND_CUTOFF, "HIGH"),
        (CRITICAL_BAND_CUTOFF, "CRITICAL"),
        (1.0, "CRITICAL"),
    ],
)
def test_pair_risk_level_uses_the_shared_cutoffs(score: float, level: str) -> None:
    assert _risk_level(score) == level


def test_payload_carries_live_cutoffs_and_tracked_rates() -> None:
    payload = similarity_bands_payload()
    assert payload["cutoffs"] == {
        "review": REVIEW_BAND_CUTOFF,
        "high": HIGH_BAND_CUTOFF,
        "critical": CRITICAL_BAND_CUTOFF,
    }
    measured = payload["measured"]
    assert measured is not None
    assert set(measured["bands"]) == {"review", "high"}
    for rates in measured["bands"].values():
        assert 0.0 <= rates["innocent_rate"] <= 1.0
        assert 0.0 <= rates["copies_rate"] <= 1.0
    assert measured["measured_at"]
    assert measured["caveats"], "the missed-copy limit must travel with the rates"


def test_rates_measured_at_another_cutoff_are_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = {
        "measured_at": "2026-01-01",
        "corpus": {"name": "conplag", "innocent": 660, "copies": 251},
        "bands": {
            "high": {"cutoff": 0.75, "innocent_rate": 0.008, "copies_rate": 0.406},
            "review": {
                "cutoff": REVIEW_BAND_CUTOFF,
                "innocent_rate": 0.1,
                "copies_rate": 0.6,
            },
        },
    }
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(stale), encoding="utf-8")
    monkeypatch.setattr(fp_baseline, "_BASELINE_PATH", path)

    measured = similarity_bands_payload()["measured"]
    assert measured is not None
    assert set(measured["bands"]) == {"review"}


def test_missing_baseline_still_sends_cutoffs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fp_baseline, "_BASELINE_PATH", tmp_path / "absent.json")
    payload = similarity_bands_payload()
    assert payload["cutoffs"]["high"] == HIGH_BAND_CUTOFF
    assert payload["measured"] is None


def test_payload_is_a_copy() -> None:
    similarity_bands_payload()["measured"]["caveats"].clear()
    assert similarity_bands_payload()["measured"]["caveats"]


def test_job_endpoint_attaches_the_bands(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every load path (cache, disk, database) reaches the page with the live bands."""
    import asyncio

    from src.backend.api import server

    job = {"id": "bands-job", "threshold": 0.5, "results": []}
    monkeypatch.setattr(server, "_require_job_access", lambda job_id, request: job)

    response = asyncio.run(server.get_job_status("bands-job", request=None))
    body = json.loads(response.body)
    assert body["similarity_bands"] == similarity_bands_payload()
    assert "similarity_bands" not in job, "the stored job is left untouched"
