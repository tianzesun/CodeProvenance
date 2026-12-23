"""Report "Generated" times labelled UTC must be UTC, whatever the server's time zone."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from src.backend.infrastructure import ai_report_generator, professional_report_generator

#: 17:30 UTC is 12:30 on a Toronto clock in January.
_INSTANT = datetime(2026, 1, 15, 17, 30, tzinfo=timezone.utc)


class _TorontoClock(datetime):
    """``datetime`` whose naive ``now()`` reads a Toronto server's local clock."""

    @classmethod
    def now(cls, tz=None):  # type: ignore[override]
        if tz is not None:
            return _INSTANT.astimezone(tz)
        return _INSTANT.astimezone(ZoneInfo("America/Toronto")).replace(tzinfo=None)


@pytest.mark.parametrize("module", [ai_report_generator, professional_report_generator])
def test_generated_time_is_utc_on_a_toronto_server(monkeypatch, module) -> None:
    monkeypatch.setattr(module, "datetime", _TorontoClock)
    if module is ai_report_generator:
        html = module.build_ai_originality_report_html(
            {"id": "job-1", "ai_detection": {"total_files": 0, "submissions": []}}
        )
    else:
        html = module.ReportGenerator().generate_html_report({})
    assert "January 15, 2026 at 17:30 UTC" in html
    assert "12:30 UTC" not in html
