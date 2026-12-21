"""The case list finds the caller's cases however many newer ones the organization has."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from src.backend.api.routes import cases as cases_router


def _install(monkeypatch, org_cases: list[SimpleNamespace], user_id: str) -> list[int]:
    """Serve ``org_cases`` newest first in pages; return the offsets requested."""
    offsets: list[int] = []

    def get_cases_by_organization(self, organization_id, status=None, limit=100, offset=0):
        offsets.append(offset)
        return org_cases[offset : offset + limit]

    monkeypatch.setattr(
        cases_router.CaseService, "get_cases_by_organization", get_cases_by_organization
    )
    monkeypatch.setattr(cases_router.sharing, "access_scope", lambda db, user: None)
    monkeypatch.setattr(cases_router.sharing, "assignment_course_map", lambda db, batch: {})
    monkeypatch.setattr(
        cases_router.sharing,
        "case_in_scope",
        lambda db, case, user, scope, courses: case.created_by_id == user_id,
    )
    monkeypatch.setattr(cases_router, "_preload_case_relations", lambda db, rows: None)
    monkeypatch.setattr(cases_router, "_serialize_case", lambda case: {"id": case.id})
    return offsets


def _list(limit: int, user_id: str) -> list[dict]:
    return asyncio.run(
        cases_router.list_cases(
            status=None, limit=limit, user={"id": user_id}, tenant={"id": "org"}, db=None
        )
    )


def test_an_older_case_behind_a_thousand_colleagues_cases_is_listed(monkeypatch) -> None:
    """1,200 newer colleague cases used to push the professor's own case out of the list."""
    org_cases = [SimpleNamespace(id=f"c{i}", created_by_id="colleague") for i in range(1200)]
    org_cases.append(SimpleNamespace(id="mine", created_by_id="prof"))
    offsets = _install(monkeypatch, org_cases, "prof")

    assert _list(100, "prof") == [{"id": "mine"}]
    assert offsets == [0, 1000]


def test_paging_stops_once_the_limit_is_reached(monkeypatch) -> None:
    """An admin-like caller who sees everything needs only the first page."""
    org_cases = [SimpleNamespace(id=f"c{i}", created_by_id="prof") for i in range(2500)]
    offsets = _install(monkeypatch, org_cases, "prof")

    listed = _list(50, "prof")

    assert [row["id"] for row in listed] == [f"c{i}" for i in range(50)]
    assert offsets == [0]
