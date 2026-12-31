"""Paged job results have a total order, so pages neither repeat nor skip a pair."""

from __future__ import annotations

from typing import Any

from src.backend.infrastructure.db import SimilarityResultService


class _RecordingQuery:
    """Stands in for a SQLAlchemy query and keeps the ORDER BY it was given."""

    def __init__(self) -> None:
        self.order: tuple[Any, ...] = ()

    def filter(self, *args: Any) -> _RecordingQuery:
        return self

    def order_by(self, *args: Any) -> _RecordingQuery:
        self.order = args
        return self

    def limit(self, n: int) -> _RecordingQuery:
        return self

    def offset(self, n: int) -> _RecordingQuery:
        return self

    def all(self) -> list[Any]:
        return []


def test_results_with_the_same_score_are_paged_in_id_order() -> None:
    """Many pairs share a score (held pairs all sit at the review cap, empty ones at 0).

    Ordered by score alone, Postgres may return tied rows in any order on each
    request, so reading ``/api/v1/jobs/{id}/results`` page by page with ``offset``
    could return a pair twice and never return another.
    """
    query = _RecordingQuery()

    class _Db:
        def query(self, model: Any) -> _RecordingQuery:
            return query

    SimilarityResultService.get_results_by_job(_Db(), "job", limit=10, offset=10)

    order = [str(term.expression if hasattr(term, "expression") else term) for term in query.order]
    assert order == ["similarity_results.similarity_score DESC", "similarity_results.id"]
