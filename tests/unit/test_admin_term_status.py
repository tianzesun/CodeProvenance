"""The admin term card counts a term's last day as in session.

The page's own ``termStatus`` is run with Node (which strips TypeScript types),
so the check exercises the shipped code rather than a copy of it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ADMIN_PAGE = (
    Path(__file__).resolve().parents[2] / "src" / "frontend" / "app" / "admin" / "page.tsx"
)


def _function_source(source: str, name: str) -> str:
    """The text of ``function name(...) {...}``, found by brace matching.

    The body is the first brace that ends a line; an inline return type
    (``{ start: Date; end: Date }``) never does.
    """
    start = source.index(f"function {name}(")
    depth = 0
    for index in range(source.index("{\n", start), len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start : index + 1]
    raise AssertionError(f"unbalanced braces in {name}")


def _statuses(term: dict, nows: list[list[int]]) -> list[dict]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = ADMIN_PAGE.read_text(encoding="utf-8")
    functions = "\n".join(
        _function_source(source, name)
        for name in ("parseTermDate", "approximateTermWindow", "dayAfter", "termStatus")
    )
    # The return-type annotations name interfaces defined elsewhere in the page.
    functions = re.sub(r"\):\s*[A-Za-z][^{\n]*\{\n", ") {\n", functions)
    script = (
        "const SEASON_WINDOWS = {winter: [[0, 5], [3, 30]]};\n"
        + functions
        + f"\nconst term = {json.dumps(term)};\n"
        + f"const nows = {json.dumps(nows)};\n"
        + "console.log(JSON.stringify(nows.map(([y, m, d, h]) => {\n"
        + "  const s = termStatus(term, new Date(y, m, d, h));\n"
        + "  return {label: s.label, progress: s.progress};\n"
        + "})));\n"
    )
    out = subprocess.run(
        [node, "--input-type=module-typescript", "-e", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(out.stdout)


def test_the_last_day_of_a_term_is_in_session() -> None:
    term = {"name": "Winter", "year": 2027, "start_date": "2027-01-05", "end_date": "2027-04-30"}
    last_day, day_after = _statuses(term, [[2027, 3, 30, 9], [2027, 4, 1, 0]])
    assert last_day["label"] == "In session"
    assert last_day["progress"] < 100
    assert day_after["label"] == "Completed"


def test_an_estimated_window_also_counts_its_last_day() -> None:
    term = {"name": "Winter", "year": 2027, "start_date": None, "end_date": None}
    (last_day,) = _statuses(term, [[2027, 3, 30, 15]])
    assert last_day["label"] == "In session"
