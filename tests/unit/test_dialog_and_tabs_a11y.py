"""Keyboard access to the shared dialog and the results page's detail tabs.

The audit of ``results/[id]`` found that the shared ``Modal`` ignored Escape, never
moved focus into the dialog or back to its opener, and let Tab walk the page behind
the overlay; and that the pair's detail tabs were toggle buttons with no link to
the content they switch. There is no frontend test runner, so like
``test_results_threshold_copy`` these checks read the source.
"""

from __future__ import annotations

import re
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[2] / "src" / "frontend"
PRIMITIVES = FRONTEND / "components" / "saas" / "SaaSPrimitives.tsx"
RESULTS_PAGE = FRONTEND / "app" / "results" / "[id]" / "page.tsx"


def _modal_source() -> str:
    """The Modal component's source."""
    source = PRIMITIVES.read_text(encoding="utf-8")
    start = source.index("export function Modal(")
    return source[start : source.index("\n}\n", start)]


def test_modal_closes_on_escape_without_reaching_the_page() -> None:
    modal = _modal_source()
    assert "event.key === 'Escape'" in modal
    escape = modal[modal.index("event.key === 'Escape'") :]
    escape = escape[: escape.index("return;")]
    assert "stopPropagation()" in escape and "onCloseRef.current()" in escape


def test_modal_moves_focus_in_traps_tab_and_restores_it() -> None:
    modal = _modal_source()
    assert "initial?.focus()" in modal, "focus must move into the dialog when it opens"
    assert (
        "event.key !== 'Tab'" in modal
        and "first.focus()" in modal
        and "last.focus()" in modal
    )
    assert re.search(r"opener\.focus\(\)", modal), "focus must return to the opener"
    assert (
        "lastOutsideFocus" in modal
    ), "an autoFocus field must not be mistaken for the opener"


def test_modal_is_named_by_its_title() -> None:
    modal = _modal_source()
    assert 'role="dialog"' in modal and 'aria-modal="true"' in modal
    assert "aria-labelledby={titleId}" in modal and "id={titleId}" in modal


def test_page_keys_stand_down_while_a_dialog_is_open() -> None:
    source = RESULTS_PAGE.read_text(encoding="utf-8")
    assert "if (pendingConfirm || shareOpen) return;" in source


def test_detail_tabs_are_a_tablist() -> None:
    source = RESULTS_PAGE.read_text(encoding="utf-8")
    assert (
        'role="tablist"' in source
        and 'role="tab"' in source
        and 'role="tabpanel"' in source
    )
    assert (
        "aria-selected={isActive}" in source
        and 'aria-controls="pair-tabpanel"' in source
    )
    assert "tabIndex={isActive ? 0 : -1}" in source
    assert "aria-pressed={detailTab" not in source
    for key in ("ArrowRight", "ArrowLeft", "Home", "End"):
        assert f"{key}:" in source[source.index("const onTabKeyDown") :]
