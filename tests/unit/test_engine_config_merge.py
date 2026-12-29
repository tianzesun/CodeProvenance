"""PUT /api/settings/engine-config changes only what it is sent."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from jose import jwt as jose_jwt

from src.backend.api import server
from src.backend.config.settings import settings as app_settings
from src.backend.engines.scoring import fusion_engine


def _admin_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    admin = {"id": "admin-1", "role": "admin"}
    monkeypatch.setattr(server, "_authenticate_request", lambda *a, **k: dict(admin))
    now = datetime.now(timezone.utc)
    token = jose_jwt.encode(
        {"sub": admin["id"], "exp": now + timedelta(minutes=30), "iat": now},
        app_settings.auth_jwt_secret or "unit-test-secret",
        algorithm="HS256",
    )
    client = TestClient(server.app)
    client.cookies.set(server.AUTH_COOKIE_NAME, token)
    return client


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict:
    """An in-memory engine config in place of engine_weights.yaml."""
    state = {
        "config": {
            "weights": {"ast": 0.5, "token": 0.5},
            "toggles": {"t1": True, "t2": True, "t3": False},
            "baseline_correction": {"enabled": True, "baselines": {"ast": 0.1}},
            "advanced": {},
        }
    }
    monkeypatch.setattr(
        fusion_engine, "load_engine_config", lambda: copy.deepcopy(state["config"])
    )

    def fake_save(config: dict) -> None:
        state["config"] = copy.deepcopy(config)

    monkeypatch.setattr(fusion_engine, "save_engine_config", fake_save)
    return state


def test_saving_one_toggle_keeps_the_others(monkeypatch, store) -> None:
    """A shallow merge replaced the whole section, erasing every other toggle."""
    response = _admin_client(monkeypatch).put(
        "/api/settings/engine-config", json={"toggles": {"t3": True}}
    )
    assert response.status_code == 200, response.text
    assert store["config"]["toggles"] == {"t1": True, "t2": True, "t3": True}


def test_baselines_in_the_get_shape_land_where_the_engine_reads_them(
    monkeypatch, store
) -> None:
    """GET returns ``baselines`` at the top; writing it back left the real ones unchanged."""
    response = _admin_client(monkeypatch).put(
        "/api/settings/engine-config", json={"baselines": {"ast": 0.2}}
    )
    assert response.status_code == 200, response.text
    assert store["config"]["baseline_correction"] == {
        "enabled": True,
        "baselines": {"ast": 0.2},
    }
    assert "baselines" not in store["config"]


def test_validation_counts_only_enabled_toggles(monkeypatch, store) -> None:
    """A non-boolean toggle value made the toggle sum raise and the page get a 500."""
    store["config"]["toggles"] = {"t1": True, "t2": False, "note": "x"}
    response = _admin_client(monkeypatch).get("/api/settings/validation")
    assert response.status_code == 200, response.text
    assert response.json()["config_summary"]["toggles_enabled"] == 1
