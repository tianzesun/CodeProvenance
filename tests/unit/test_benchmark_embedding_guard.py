"""A benchmark that turns embeddings off must not turn them off for anyone else."""

import contextvars
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from src.backend.api.routes import benchmark as benchmark_router
from src.backend.config.settings import settings
from src.backend.engines.features import feature_extractor


@pytest.fixture
def cpu_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """No GPU, local UniXcoder configured, nothing in the process environment."""
    torch_stub = SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: False))
    monkeypatch.setitem(sys.modules, "torch", torch_stub)
    monkeypatch.delenv("EMBEDDING_RUNTIME", raising=False)
    monkeypatch.setattr(settings, "EMBEDDING_RUNTIME", "local_unixcoder")


def _runtime_in_another_thread() -> str:
    """The runtime a concurrent live analysis (its own thread and context) sees."""
    seen: list[str] = []
    thread = threading.Thread(
        target=lambda: seen.append(feature_extractor._embedding_runtime_name())
    )
    thread.start()
    thread.join()
    return seen[0]


@pytest.mark.usefixtures("cpu_host")
def test_guard_disables_embeddings_only_for_the_benchmark() -> None:
    """The benchmark and its pool workers see ``none``; other threads keep the real runtime."""
    with benchmark_router._embedding_runtime_guard("local_unixcoder"):
        assert feature_extractor._embedding_runtime_name() == "none"
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(
                contextvars.copy_context().run, feature_extractor._embedding_runtime_name
            )
            assert worker.result() == "none", "comparison workers copy the context"
        assert "EMBEDDING_RUNTIME" not in os.environ
        assert _runtime_in_another_thread() == "local_unixcoder"

    assert feature_extractor._embedding_runtime_name() == "local_unixcoder"


@pytest.mark.usefixtures("cpu_host")
def test_guard_restores_the_runtime_when_the_benchmark_fails() -> None:
    """A failing run leaves nothing switched off."""
    with (
        pytest.raises(RuntimeError),
        benchmark_router._embedding_runtime_guard("local_unixcoder"),
    ):
        raise RuntimeError("benchmark failed")

    assert feature_extractor._embedding_runtime_name() == "local_unixcoder"
    assert "EMBEDDING_RUNTIME" not in os.environ
