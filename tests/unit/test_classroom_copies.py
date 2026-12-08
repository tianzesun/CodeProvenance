"""Generated classroom copies: valid, reproducible, honestly labelled."""

import ast
import csv
import json
import random
from pathlib import Path

import pytest

from src.backend.benchmark.generators import classroom_copies as cc

SOLUTIONS = [
    (
        "def total(values):\n    acc = 0\n    for v in values:\n        acc += v\n    return acc\n"
        "n = int(input())\nprint(total([int(input()) for _ in range(n)]))\n"
    ),
    (
        "x = input()\nseen = []\nwhile x != '0':\n    if x not in seen:\n        seen.append(x)\n"
        "    x = input()\nprint(len(seen))\n"
    ),
    "import math\ndef area(r):\n    return math.pi * r * r\nprint(area(float(input())))\n",
    (
        "class Node(object):\n    def __init__(self, value):\n        self.value = value\n"
        "    def show(self):\n        print(self.value)\nNode(int(input())).show()\n"
    ),
    "TIME = 0\ndef tick():\n    global TIME\n    TIME += 1\n    return TIME\nprint(tick())\n",
    "def fact(k):\n    if k <= 1:\n        return 1\n    return k * fact(k - 1)\nprint(fact(5))\n",
    "a, b = map(int, input().split())\nprint(a + b if a > b else a - b)\n",
    (
        "def mx(xs):\n    best = xs[0]\n    for x in xs:\n        if x > best:\n            best = x\n"
        "    return best\nprint(mx([3, 1, 2]))\n"
    ),
]
POOL = [
    "contador",
    "lista",
    "resposta",
    "aux",
    "valor",
    "soma",
    "idx",
    "temp",
    "res",
    "n2",
] * 3


def _fake_progpedia(root: Path, problems: int = 2) -> Path:
    for p in range(problems):
        for i, code in enumerate(SOLUTIONS):
            folder = root / f"0000000{p}" / "ACCEPTED" / f"{i:05d}_00001"
            folder.mkdir(parents=True)
            (folder / "sol.py").write_text(code)
        py2 = root / f"0000000{p}" / "ACCEPTED" / "09999_00001"
        py2.mkdir(parents=True)
        (py2 / "old.py").write_text('print "python 2"\n')
    return root


@pytest.mark.parametrize("recipe", list(cc.RECIPES))
def test_every_recipe_yields_valid_python(recipe):
    rng = random.Random(1)
    for code in SOLUTIONS:
        copied, applied = cc.make_copy(code, recipe, POOL, rng)
        ast.parse(copied)
        assert set(applied) <= set(cc.RECIPES[recipe][0])


def test_renaming_leaves_builtins_imports_methods_and_dunders_alone():
    source = SOLUTIONS[2] + SOLUTIONS[3]
    renamed = cc._rename(cc.normalise(source), POOL, random.Random(3))
    for kept in ("math.pi", "__init__", "def show", ".show()", "print(", "input()"):
        assert kept in renamed
    assert "def area" not in renamed


def test_global_declarations_follow_the_renamed_variable():
    renamed = cc._rename(cc.normalise(SOLUTIONS[4]), POOL, random.Random(5))
    tree = ast.parse(renamed)
    (declared,) = [n.names[0] for n in ast.walk(tree) if isinstance(n, ast.Global)]
    assigned = {t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets}
    assert declared in assigned and declared != "TIME"


def test_a_no_op_recipe_is_recorded_as_verbatim():
    copied, applied = cc.make_copy(SOLUTIONS[6], "verbatim", POOL, random.Random(0))
    assert applied == [] and copied == cc.normalise(SOLUTIONS[6])


def test_build_is_reproducible_labelled_and_skips_python_2(tmp_path):
    source = _fake_progpedia(tmp_path / "progpedia")
    first = cc.build(source, tmp_path / "a", per_problem=3, seed=7)
    cc.build(source, tmp_path / "b", per_problem=3, seed=7)

    assert first.classes == 2 and first.copies == 6
    for folder in sorted((tmp_path / "a").iterdir()):
        if not folder.is_dir():
            continue
        twin = tmp_path / "b" / folder.name
        assert (folder / "pairs.csv").read_text() == (twin / "pairs.csv").read_text()
        files = {p.name: p.read_text() for p in (folder / "submissions").iterdir()}
        assert not any('print "' in code for code in files.values())
        with open(folder / "pairs.csv") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            assert row["file_a"] in files and row["file_b"] in files
            if row["label"] == "0":
                assert files[row["file_a"]] != files[row["file_b"]]
            else:
                assert row["notes"].startswith("copy:") and cc.recipe_of(row["notes"])
    metadata = json.loads((tmp_path / "a" / "metadata.json").read_text())
    assert metadata["held_out_recipes"] == list(cc.DEFAULT_HELD_OUT)
    assert "CC BY 4.0" in metadata["source"]


def test_build_refuses_to_mix_into_an_existing_corpus(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "old.txt").write_text("x")
    with pytest.raises(FileExistsError):
        cc.build(_fake_progpedia(tmp_path / "progpedia"), out)


def test_training_leaves_out_the_held_out_recipe(tmp_path, monkeypatch):
    from src.backend.benchmark.runners.learned_fusion_training_runner import (
        LearnedFusionTrainingRunner,
    )

    corpus = tmp_path / "datasets" / cc.DATASET_NAME
    cc.build(_fake_progpedia(tmp_path / "progpedia"), corpus, per_problem=4, seed=3)
    runner = LearnedFusionTrainingRunner(
        output_dir=tmp_path / "out", dataset_roots=[tmp_path / "datasets"]
    )
    pairs = runner._load_pairs([cc.DATASET_NAME])

    assert pairs and all(p.metadata["dataset"] == cc.DATASET_NAME for p in pairs)
    assert not any(cc.recipe_of(p.metadata["notes"]) == "template" for p in pairs)
    groups = {runner._group_key(p) for p in pairs}
    assert groups == {f"{cc.DATASET_NAME}::00000000", f"{cc.DATASET_NAME}::00000001"}


def test_build_does_not_depend_on_the_hash_seed(tmp_path):
    """Two processes with different PYTHONHASHSEED must write the same corpus."""
    import os
    import subprocess
    import sys

    source = _fake_progpedia(tmp_path / "progpedia")
    outputs = []
    for seed in ("1", "2"):
        out = tmp_path / f"out{seed}"
        subprocess.run(
            [
                sys.executable,
                "-m",
                "src.backend.benchmark.generators.classroom_copies",
                "--progpedia",
                str(source),
                "--out",
                str(out),
                "--per-problem",
                "3",
                "--seed",
                "7",
            ],
            check=True,
            capture_output=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
            cwd=Path(__file__).resolve().parents[2],
        )
        outputs.append(
            {
                str(p.relative_to(out)): p.read_text()
                for p in sorted(out.rglob("*"))
                if p.is_file()
            }
        )
    assert outputs[0] == outputs[1]
