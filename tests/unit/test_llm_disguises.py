"""LLM-disguised copies: behaviour-checked, sandboxed, honestly labelled."""

import ast
import csv
import json
from pathlib import Path

import pytest

from src.backend.benchmark.generators import llm_disguises as ld
from src.backend.benchmark.runners.class_evaluation_runner import load_student_holdout

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "llm_disguises_python"

STATEMENT = """Task
----
Add them.

### Input 1

```sh
1 2
```

### Output 1

```sh
3
```

### Input 2

```
5 5
```

### Output 2

```
10
```

### Input 3

```
no output given
```
"""


def test_examples_pairs_inputs_with_their_outputs(tmp_path):
    path = tmp_path / "statement.md"
    path.write_text(STATEMENT)
    assert ld.examples(path) == [("1 2\n", "3\n"), ("5 5\n", "10\n")]


def test_same_output_ignores_trailing_space_but_not_content():
    assert ld.same_output("1 \n2\n\n", "\n1\n2")
    assert not ld.same_output("1\n2\n", "1\n3\n")
    assert not ld.same_output("12\n", "1\n2\n")


def test_extract_code_takes_the_fence_or_the_bare_reply():
    assert ld.extract_code("Sure:\n```python\nprint(1)\n```\nDone") == "print(1)\n"
    assert ld.extract_code("print(2)\n") == "print(2)"
    assert ld.extract_code("   ") is None


def test_the_sandbox_has_no_network_and_no_privileges():
    command = ld.sandbox_command(Path("/w"))
    joined = " ".join(command)
    for flag in (
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "no-new-privileges",
        "--user 65534:65534",
        "--pids-limit",
        "--memory",
        "/w:/work:ro",
    ):
        assert flag in joined


def test_write_class_labels_every_pair_by_lineage(tmp_path):
    files = {
        "s0.py": "a",
        "s1.py": "b",
        "s2.py": "c",
        "r0_s0.py": "a2",
        "r1_s1.py": "b2",
    }
    lineage = {"s0.py": "s0.py", "s1.py": "s1.py", "s2.py": "s2.py"}
    lineage |= {"r0_s0.py": "s0.py", "r1_s1.py": "s1.py"}
    ld.write_class(
        tmp_path / "p", files, lineage, {"r0_s0.py": "light", "r1_s1.py": "heavy"}
    )
    with open(tmp_path / "p" / "pairs.csv") as handle:
        rows = {(r["file_a"], r["file_b"]): r for r in csv.DictReader(handle)}
    assert len(rows) == 10
    assert rows[("r0_s0.py", "s0.py")]["notes"] == "copy:llm;recipe:llm_light"
    assert rows[("r1_s1.py", "s1.py")]["notes"] == "copy:llm;recipe:llm_heavy"
    assert sum(r["label"] == "1" for r in rows.values()) == 2
    assert rows[("r0_s0.py", "s2.py")]["notes"] == "independent;vs_rewrite"
    assert rows[("s0.py", "s2.py")]["notes"] == "independent"


def _fake_progpedia(root: Path, students: int = 5) -> Path:
    problem = root / "00000001"
    for k in range(students):
        folder = problem / "ACCEPTED" / f"{k:05d}_00001"
        folder.mkdir(parents=True)
        (folder / "sol.py").write_text(f"x{k} = input()\nprint(3)\n")
    (problem / "statement.md").write_text(STATEMENT)
    return root


def test_build_keeps_only_rewrites_that_behave_like_the_original(tmp_path, monkeypatch):
    def fake_sandbox(programs, inputs):
        # "Running" a program: anything mentioning `wrong` prints the wrong answer.
        return {
            f"{name}|{i}": [0, "4\n" if "wrong" in code else ["3\n", "10\n"][i]]
            for name, code in programs.items()
            for i in range(len(inputs))
        }

    replies = iter(["print('wrong')", "not python (", "y = input()\nprint(3)\n"] * 3)
    monkeypatch.setattr(ld, "run_sandboxed", fake_sandbox)
    monkeypatch.setattr(ld, "ask_model", lambda *args, **kwargs: next(replies))
    source = _fake_progpedia(tmp_path / "progpedia")

    metadata = ld.build(source, tmp_path / "out", problems=1, copies=2, independents=2)

    assert metadata["outcomes"] == {
        "behaviour differs": 2,
        "syntax error": 2,
        "kept": 2,
    }
    folder = tmp_path / "out" / "00000001"
    rewrites = sorted(p.name for p in (folder / "submissions").glob("r*"))
    assert len(rewrites) == 2
    for name in rewrites:
        assert "wrong" not in (folder / "submissions" / name).read_text()
    with pytest.raises(FileExistsError):
        ld.build(source, tmp_path / "out")


def test_analyse_ranks_the_original_against_every_rival(tmp_path):
    files = {"s0.py": "a", "s1.py": "b", "s2.py": "c", "r0_s0.py": "a2"}
    lineage = {n: n for n in ("s0.py", "s1.py", "s2.py")} | {"r0_s0.py": "s0.py"}
    ld.write_class(
        tmp_path / "corpus" / "00000001", files, lineage, {"r0_s0.py": "light"}
    )
    scores = {("r0_s0.py", "s0.py"): 0.7, ("r0_s0.py", "s1.py"): 0.2}
    features = dict.fromkeys(ld.FEATURES, 0.5)
    rows = []
    names = sorted(files)
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            copy = lineage[a] == lineage[b]
            rows.append(
                {
                    "class": "student/00000001",
                    "file_a": a,
                    "file_b": b,
                    "label": int(copy),
                    "score": scores.get((a, b), 0.1),
                    "features": features | {"winnowing": 0.9 if copy else 0.1},
                }
            )
    run = tmp_path / "run"
    run.mkdir()
    (run / "CLASS_EVAL_1_labelled_pairs.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows)
    )

    result = ld.analyse(run, tmp_path / "corpus")

    light = result["styles"]["light"]
    assert light["n"] == 1 and light["review"] == 1.0 and light["high"] == 1.0
    assert light["original_ranked_first"]["score"] == 1
    assert light["original_ranked_first"]["winnowing"] == 1
    assert light["original_ranked_first"]["ngram"] == 0  # a tie is not a win
    assert result["innocent"]["independent;vs_rewrite"]["n"] == 2
    assert "light" in ld.render_analysis(result)


def test_the_committed_set_is_complete_and_labelled_as_documented():
    classes = list(load_student_holdout(FIXTURE))
    metadata = json.loads((FIXTURE / "metadata.json").read_text())
    assert [c.name.split("/")[1] for c in classes] == metadata["problems"]
    styles = {"light": 0, "heavy": 0}
    for folder in sorted(p for p in FIXTURE.iterdir() if p.is_dir()):
        names = [p.name for p in (folder / "submissions").iterdir()]
        for name in names:
            ast.parse((folder / "submissions" / name).read_text())
        with open(folder / "pairs.csv") as handle:
            rows = list(csv.DictReader(handle))
        assert len(rows) == len(names) * (len(names) - 1) // 2
        for name in filter(ld.is_rewrite, names):
            original = name.split("_", 1)[1]
            (copy,) = [
                r
                for r in rows
                if r["label"] == "1" and name in (r["file_a"], r["file_b"])
            ]
            assert original in (copy["file_a"], copy["file_b"])
            styles[copy["notes"].rsplit("llm_", 1)[1]] += 1
    assert styles == metadata["rewrites"] == {"light": 9, "heavy": 7}
    assert "CC BY 4.0" in metadata["source"]
