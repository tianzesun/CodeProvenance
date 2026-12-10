"""Unit tests for the assignment-style AI solutions generator (no models loaded)."""

from __future__ import annotations

import ast
import json
import random
from pathlib import Path

from src.backend.benchmark.generators import ai_solutions as gen

# Written from scratch for these tests; not taken from any dataset.
LONG_SOLUTION = """\
# read the numbers
import sys


def total_of(values):
    # add them up
    result = 0
    for value in values:
        result += value  # running sum
    return result


def main():
    count = int(sys.stdin.readline())
    values = []
    for _ in range(count):
        values.append(int(sys.stdin.readline()))
    print(total_of(values))


main()
"""


def test_extract_code_prefers_longest_fenced_block():
    reply = (
        "Here is an example:\n```python\nx = 1\n```\nAnd the full program:\n"
        "```python\nimport sys\nprint(sum(map(int, sys.stdin)))\n```\nDone."
    )
    assert gen.extract_code(reply) == "import sys\nprint(sum(map(int, sys.stdin)))\n"


def test_extract_code_handles_unclosed_fence_and_plain_reply():
    assert gen.extract_code("```py\nprint(1)\n") == "print(1)\n"
    assert gen.extract_code("print(2)") == "print(2)\n"


def test_keep_requires_min_lines_and_valid_python():
    assert gen.keep(LONG_SOLUTION)
    assert not gen.keep("print(1)\n")
    assert not gen.keep(LONG_SOLUTION + "def broken(:\n")


def test_strip_comments_removes_full_and_inline_comments_only():
    stripped = gen.strip_comments(LONG_SOLUTION)
    assert "#" not in stripped
    assert "        result += value\n" in stripped
    assert ast.dump(ast.parse(stripped)) == ast.dump(ast.parse(LONG_SOLUTION))
    # Hash signs inside strings are code, not comments.
    assert gen.strip_comments('s = "#not a comment"\n') == 's = "#not a comment"\n'


def test_variants_keep_behaviour_and_change_text():
    rng = random.Random(3)
    pool = ["numbers", "acc", "item", "n_items", "answer"]
    for variant in gen.VARIANTS:
        edited = gen.make_variant(LONG_SOLUTION, variant, pool, rng)
        assert edited != LONG_SOLUTION
        assert gen.parses(edited)
    renamed = gen.make_variant(LONG_SOLUTION, "renamed", pool, random.Random(3))
    assert "total_of" not in renamed
    assert "sys.stdin.readline" in renamed  # library names are untouched


def test_plan_jobs_is_stable_and_complete():
    jobs = gen.plan_jobs(
        ["m/a", "m/b"], ["2", "1"], ["plain", "beginner"], [0.2, 1.0], [1]
    )
    assert len(jobs) == 2 * 2 * 2 * 2
    assert jobs[0] == gen.Job("m/a", "1", "plain", 0.2, 1)
    assert len({job.key for job in jobs}) == len(jobs)


def test_build_messages_includes_statement_for_every_style():
    for style in gen.PROMPTS:
        messages = gen.build_messages(style, "Sum the numbers.")
        assert messages[0]["role"] == "system"
        assert "Sum the numbers." in messages[1]["content"]


def test_write_ai_filters_records_metadata_and_resumes(tmp_path: Path):
    calls: list[str] = []

    def fake_generate(job, messages, n):
        calls.append(job.key)
        return [
            f"```python\n{LONG_SOLUTION}```",
            "print('too short')",
            "def bad(:\n" * 20,
        ]

    jobs = gen.plan_jobs(["org/Tiny-Coder"], ["p1"], ["beginner"], [0.7], [5])
    writer = gen.Writer(tmp_path)
    stats = gen.write_ai(
        writer, jobs, {"p1": "Sum."}, fake_generate, 3, ["acc"], log=lambda m: None
    )
    assert stats["generated"] == 3
    assert stats["kept"] == 1
    assert stats["rejected_short"] == 1
    assert stats["rejected_parse"] == 1
    assert stats["variants"] == len(gen.VARIANTS)

    records = [
        json.loads(line)
        for line in (tmp_path / "data" / "samples.jsonl").read_text().splitlines()
    ]
    original = next(r for r in records if r["variant"] == "original")
    assert original["label"] == 1
    assert original["problem_id"] == "p1"
    assert original["generator"] == "org/Tiny-Coder"
    assert original["prompt_style"] == "beginner"
    assert original["temperature"] == 0.7 and original["seed"] == 5
    assert {r["variant"] for r in records} == {"original", *gen.VARIANTS}
    assert all((tmp_path / "data" / "ai" / r["file"]).exists() for r in records)

    # A rerun skips the finished job instead of generating again.
    gen.write_ai(
        gen.Writer(tmp_path),
        jobs,
        {"p1": "Sum."},
        fake_generate,
        3,
        [],
        log=lambda m: None,
    )
    assert len(calls) == 1


def test_write_human_drops_short_files_and_student_ids(tmp_path: Path):
    progpedia = tmp_path / "progpedia"
    for student, code in (
        ("90001_00001", LONG_SOLUTION),
        ("90002_00001", "print(1)\n"),
    ):
        target = progpedia / "00000099" / "ACCEPTED" / student / "solution.py"
        target.parent.mkdir(parents=True)
        target.write_text(code)
    writer = gen.Writer(tmp_path / "out")
    assert gen.write_human(writer, progpedia) == 1
    record = writer.records[0]
    assert record["label"] == 0 and record["problem_id"] == "00000099"
    assert "90001" not in record["file"]


def test_write_human_variants_are_labelled_human_and_skip_no_ops(tmp_path: Path):
    progpedia = tmp_path / "progpedia"
    no_comments = gen.strip_comments(LONG_SOLUTION)
    for student, code in (("90001_00001", LONG_SOLUTION), ("90002_00001", no_comments)):
        target = progpedia / "00000099" / "ACCEPTED" / student / "solution.py"
        target.parent.mkdir(parents=True)
        target.write_text(code)
    writer = gen.Writer(tmp_path / "out")
    # Two originals plus one edited copy: the second file has no comments to strip.
    assert gen.write_human(writer, progpedia, variants=("nocomments",)) == 3
    edited = [r for r in writer.records if r["variant"] == "nocomments"]
    assert len(edited) == 1
    assert edited[0]["label"] == 0 and edited[0]["parent"].endswith(".py")
    text = (writer.data / "human" / edited[0]["file"]).read_text()
    assert "#" not in text and gen.keep(text)


def test_short_model_tag():
    assert (
        gen.short_model("Qwen/Qwen2.5-Coder-1.5B-Instruct")
        == "qwen2.5-coder-1.5b-instruct"
    )
