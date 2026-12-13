"""The pair-review endpoints resolve an assignment mode like the rest of scoring."""

from src.backend.api.routes import reviews
from src.backend.engines.scoring.review_policy import compute_band, get_thresholds


def test_catalog_mode_ids_use_their_band_thresholds(monkeypatch) -> None:
    """``intro_programming`` reads the introductory bands, not the default ones.

    The route looked catalog ids up in the band table directly, so every one
    fell back to the default bands: a 0.67 pair in an introductory course was
    recorded as "high" here and "review" everywhere else.
    """
    looked_up: list[str] = []

    def no_db_row(_db, mode):
        looked_up.append(mode)

    monkeypatch.setattr(reviews.BandThresholdService, "get_by_mode", no_db_row)

    cfg, source = reviews._get_threshold_config(object(), "intro_programming")

    assert source == "default"
    assert cfg == get_thresholds("intro_programming")
    assert cfg != get_thresholds(None)
    assert compute_band(0.67, threshold_override=cfg).band == compute_band(
        0.67, "intro_programming"
    ).band
    # An administrator's row saved under the band key is found too.
    assert "introductory" in looked_up


def test_band_keys_and_unknown_modes_are_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(
        reviews.BandThresholdService, "get_by_mode", lambda _db, _mode: None
    )
    for mode in ("introductory", "Exam", None, "no_such_mode"):
        cfg, _ = reviews._get_threshold_config(object(), mode)
        assert cfg == get_thresholds(mode)
