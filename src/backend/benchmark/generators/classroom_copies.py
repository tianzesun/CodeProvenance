"""Labelled classroom pairs built from real student solutions, with known copies.

Real labelled Python and C plagiarism data is scarce, so this builds it: each class is
one programming problem from PROGpedia (accepted submissions to introductory
programming assignments, University of Porto, 2003-2020; CC BY 4.0; Paiva, Leal and
Figueira, Data in Brief 2023, doi:10.1016/j.dib.2023.108887). Some students'
solutions are copied with a recorded set of disguises; the rest are independent
solutions to the same problem, which makes the innocent pairs realistic same-task
look-alikes rather than unrelated programs.

Design choices that keep the generator's habits from becoming the signal:

* Every file in a class, copy or not, goes through the same normaliser
  (``ast.unparse``), so tidy formatting or missing comments never mark a copy.
* Renaming draws from identifiers that other students in the corpus really used,
  not ``var_0_abcd``, and only renames names the file itself defines.
* Each copy records the disguises that actually changed it; a recipe that turns
  out to be a no-op is recorded as ``verbatim``.
* One disguise (``template`` by default) can be held out of training and kept for
  evaluation, to check the model learned copying rather than these transforms.

Output is the student-holdout layout ``class_evaluation_runner`` already reads:
``<out>/<problem>/submissions/*.py``, ``pairs.csv`` (``file_a,file_b,label,notes``)
and ``problem.txt``, plus ``metadata.json`` at the root.

    python -m src.backend.benchmark.generators.classroom_copies \\
        --progpedia data/datasets/progpedia --out data/datasets/progpedia_copies_python
"""

from __future__ import annotations

import argparse
import ast
import builtins
import csv
import json
import keyword
import random
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from src.backend.benchmark.generators.utils.transform_utils import (
    convert_loops,
    reorder_statements,
)

DATASET_NAME = "progpedia_copies_python"
SOURCE = (
    "PROGpedia (Paiva, Leal and Figueira, Data in Brief 2023, "
    "doi:10.1016/j.dib.2023.108887), CC BY 4.0"
)

#: Disguise recipes and their relative frequency.
RECIPES: dict[str, tuple[tuple[str, ...], int]] = {
    "verbatim": ((), 1),
    "rename": (("rename",), 3),
    "rename+reorder": (("rename", "reorder"), 2),
    "rename+dead_code": (("rename", "dead_code"), 2),
    "rename+loops": (("rename", "loops"), 2),
    "template": (("rename", "template"), 2),
    "heavy": (("rename", "reorder", "dead_code", "loops"), 2),
}
DEFAULT_HELD_OUT = ("template",)

_PROTECTED = frozenset(keyword.kwlist) | frozenset(dir(builtins)) | {"self", "main"}

#: Helpers a student might keep in a personal template; none is used by the copied code.
_TEMPLATE_HELPERS = (
    "import sys",
    "def read_int():\n    return int(sys.stdin.readline())",
    "def read_ints():\n    return list(map(int, sys.stdin.readline().split()))",
    "def debug(*args):\n    print(*args, file=sys.stderr)",
    "def gcd(a, b):\n    while b:\n        a, b = (b, a % b)\n    return a",
    (
        "def is_prime(n):\n    if n < 2:\n        return False\n    d = 2\n    while d * d <= n:\n"
        "        if n % d == 0:\n            return False\n        d += 1\n    return True"
    ),
    "def clamp(value, low, high):\n    return max(low, min(high, value))",
    "MOD = 1000000007",
)
_DEAD_CODE = (
    "{name} = 0",
    "{name} = []",
    "{name} = False",
    "if False:\n    print({name})",
    "{name} = None",
)


def normalise(code: str) -> str:
    """The one formatting every file in a class gets."""
    return ast.unparse(ast.parse(code)) + "\n"


def defined_names(tree: ast.AST) -> set[str]:
    """Names the file itself binds: assignments, loop targets, functions, parameters."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.arg):
            names.add(node.arg)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    # Methods are called as attributes (``obj.method()``), which renaming does not
    # reach, so renaming their definitions would break the copy.
    methods = {
        item.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
        for item in node.body
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    names -= methods
    return {
        name
        for name in names
        if name not in _PROTECTED
        and not (name.startswith("__") and name.endswith("__"))
    }


def harvest_names(codes: list[str]) -> list[str]:
    """Identifiers students really used, most common first, ties alphabetical.

    Ties are broken by name, not by ``Counter`` insertion order, because that order
    comes from set iteration and so changes with ``PYTHONHASHSEED`` between runs.
    """
    counts: Counter[str] = Counter()
    for code in codes:
        try:
            counts.update(defined_names(ast.parse(code)))
        except SyntaxError:
            continue
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [name for name, _ in ranked if name.isidentifier() and name.isascii()]


class PoolRenamer(ast.NodeTransformer):
    """Rename every name the file defines to an unused name from the student pool."""

    def __init__(self, tree: ast.AST, pool: list[str], rng: random.Random) -> None:
        own = defined_names(tree)
        taken = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | own
        candidates = [name for name in pool if name not in taken]
        rng.shuffle(candidates)
        self.mapping: dict[str, str] = {}
        for index, name in enumerate(sorted(own)):
            self.mapping[name] = (
                candidates[index] if index < len(candidates) else f"{name}_{index}"
            )

    def visit_Name(self, node: ast.Name) -> ast.Name:
        node.id = self.mapping.get(node.id, node.id)
        return node

    def visit_arg(self, node: ast.arg) -> ast.arg:
        node.arg = self.mapping.get(node.arg, node.arg)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        node.name = self.mapping.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        node.name = self.mapping.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_Global(self, node: ast.Global) -> ast.Global:
        node.names = [self.mapping.get(name, name) for name in node.names]
        return node

    def visit_Nonlocal(self, node: ast.Nonlocal) -> ast.Nonlocal:
        node.names = [self.mapping.get(name, name) for name in node.names]
        return node


def _rename(code: str, pool: list[str], rng: random.Random) -> str:
    tree = ast.parse(code)
    return ast.unparse(PoolRenamer(tree, pool, rng).visit(tree))


def _dead_code(code: str, pool: list[str], rng: random.Random) -> str:
    """Insert 1-3 unused statements, inside function bodies when there are any."""
    tree = ast.parse(code)
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | defined_names(
        tree
    )
    fresh = [name for name in pool if name not in used] or ["unused"]
    bodies = [n.body for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)] or [
        tree.body
    ]
    for _ in range(rng.randint(1, 3)):
        body = rng.choice(bodies)
        snippet = rng.choice(_DEAD_CODE).format(name=rng.choice(fresh))
        body.insert(rng.randint(0, len(body)), ast.parse(snippet).body[0])
    return ast.unparse(tree)


def _template(code: str, rng: random.Random) -> str:
    """Wrap the program in a personal template: helpers on top, a ``main()`` guard."""
    tree = ast.parse(code)
    helpers = rng.sample(_TEMPLATE_HELPERS[1:], rng.randint(2, 4))
    if any("sys." in helper for helper in helpers):
        helpers.insert(0, _TEMPLATE_HELPERS[0])
    header = [stmt for helper in helpers for stmt in ast.parse(helper).body]
    defs = [
        s
        for s in tree.body
        if isinstance(s, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))
    ]
    script = [s for s in tree.body if s not in defs]
    globals_used = {
        n.id
        for d in defs
        if isinstance(d, ast.FunctionDef)
        for n in ast.walk(d)
        if isinstance(n, ast.Name)
    }
    script_binds = {
        n.id
        for s in script
        for n in ast.walk(s)
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
    }
    if script and not (globals_used & script_binds):
        main = ast.parse("def main():\n    pass").body[0]
        main.body = script
        guard = ast.parse("if __name__ == '__main__':\n    main()").body[0]
        tree.body = header + defs + [main, guard]
    else:
        tree.body = header + tree.body
    return ast.unparse(ast.fix_missing_locations(tree))


def make_copy(
    code: str, recipe: str, pool: list[str], rng: random.Random
) -> tuple[str, list[str]]:
    """A disguised copy of ``code`` and the disguises that actually changed it."""
    steps, _ = RECIPES[recipe]
    current = normalise(code)
    applied: list[str] = []
    for step in steps:
        before = current
        if step == "rename":
            current = _rename(current, pool, rng)
        elif step == "reorder":
            current = reorder_statements(current, seed=rng.randrange(1 << 30))
        elif step == "dead_code":
            current = _dead_code(current, pool, rng)
        elif step == "loops":
            current = convert_loops(current, seed=rng.randrange(1 << 30))
        elif step == "template":
            current = _template(current, rng)
        current = normalise(current)
        if current != before:
            applied.append(step)
    return current, applied


def load_python_solutions(progpedia: Path) -> dict[str, list[tuple[str, str]]]:
    """Per problem: one accepted Python 3 solution per student (their latest)."""
    latest: dict[str, dict[str, tuple[str, Path]]] = {}
    for path in sorted(progpedia.glob("*/ACCEPTED/*/*.py")):
        problem, submission = path.parts[-4], path.parts[-2]
        student = submission.split("_")[0]
        latest.setdefault(problem, {})[student] = (submission, path)
    solutions: dict[str, list[tuple[str, str]]] = {}
    for problem, students in sorted(latest.items()):
        for student, (_, path) in sorted(students.items()):
            code = path.read_text(encoding="utf-8", errors="replace")
            try:
                normalise(code)
            except (SyntaxError, ValueError):  # Python 2 or broken source
                continue
            solutions.setdefault(problem, []).append((student, code))
    return solutions


@dataclass
class BuildReport:
    """What a build produced."""

    classes: int = 0
    files: int = 0
    copies: int = 0
    innocent_pairs: int = 0
    recipes: Counter = field(default_factory=Counter)
    applied: Counter = field(default_factory=Counter)


def _fresh_name(rng: random.Random, taken: dict[str, str]) -> str:
    """A random submission filename not yet used in this class."""
    while True:
        name = f"{rng.getrandbits(32):08x}.py"
        if name not in taken:
            return name


def build(
    progpedia: Path,
    out: Path,
    per_problem: int = 12,
    negative_ratio: float = 1.5,
    seed: int = 17,
    held_out: tuple[str, ...] = DEFAULT_HELD_OUT,
    min_students: int = 6,
) -> BuildReport:
    """Write the classroom layout to ``out`` and return what it contains."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty; refusing to mix two builds")
    rng = random.Random(seed)
    solutions = load_python_solutions(progpedia)
    pool = harvest_names([code for items in solutions.values() for _, code in items])
    recipe_names = list(RECIPES)
    weights = [RECIPES[name][1] for name in recipe_names]
    report = BuildReport()

    for problem, items in solutions.items():
        if len(items) < min_students:
            continue
        items = list(items)
        rng.shuffle(items)
        n_copied = min(per_problem, len(items) // 2)
        independents = items[n_copied : n_copied + per_problem]
        files: dict[str, str] = {}
        lineage: dict[str, str] = {}
        positives: list[tuple[str, str, str]] = []

        for student, code in items[:n_copied] + independents:
            name = _fresh_name(rng, files)
            files[name] = normalise(code)
            lineage[name] = student
        for student, code in items[:n_copied]:
            original = next(n for n, s in lineage.items() if s == student)
            recipe = rng.choices(recipe_names, weights)[0]
            copied, applied = make_copy(code, recipe, pool, rng)
            name = _fresh_name(rng, files)
            files[name] = copied
            lineage[name] = student
            label = "+".join(applied) or "verbatim"
            positives.append((original, name, f"copy:{label};recipe:{recipe}"))
            report.recipes[recipe] += 1
            report.applied[label] += 1

        candidates = [
            (a, b)
            for i, a in enumerate(sorted(files))
            for b in sorted(files)[i + 1 :]
            if lineage[a] != lineage[b] and files[a] != files[b]
        ]
        rng.shuffle(candidates)
        negatives = candidates[: round(negative_ratio * len(positives))]

        folder = out / problem
        (folder / "submissions").mkdir(parents=True)
        for name, code in files.items():
            (folder / "submissions" / name).write_text(code, encoding="utf-8")
        (folder / "problem.txt").write_text(problem + "\n", encoding="utf-8")
        with open(folder / "pairs.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["file_a", "file_b", "label", "notes"])
            for a, b, notes in positives:
                writer.writerow([a, b, 1, notes])
            for a, b in negatives:
                writer.writerow([a, b, 0, "independent"])
        report.classes += 1
        report.files += len(files)
        report.copies += len(positives)
        report.innocent_pairs += len(negatives)

    (out / "metadata.json").write_text(
        json.dumps(
            {
                "name": DATASET_NAME,
                "source": SOURCE,
                "language": "python",
                "seed": seed,
                "per_problem": per_problem,
                "negative_ratio": negative_ratio,
                "held_out_recipes": list(held_out),
                "classes": report.classes,
                "files": report.files,
                "copies": report.copies,
                "innocent_pairs": report.innocent_pairs,
                "recipes": dict(report.recipes),
                "applied": dict(report.applied),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return report


def held_out_recipes(dataset_dir: Path) -> set[str]:
    """Recipes a dataset keeps out of training (from its ``metadata.json``)."""
    try:
        metadata = json.loads(
            (dataset_dir / "metadata.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return set()
    return set(metadata.get("held_out_recipes") or [])


def recipe_of(notes: str) -> str | None:
    """The recipe recorded in a ``pairs.csv`` notes field, if any."""
    for part in (notes or "").split(";"):
        if part.startswith("recipe:"):
            return part.removeprefix("recipe:")
    return None


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--progpedia", type=Path, default=Path("data/datasets/progpedia")
    )
    parser.add_argument(
        "--out", type=Path, default=Path(f"data/datasets/{DATASET_NAME}")
    )
    parser.add_argument("--per-problem", type=int, default=12)
    parser.add_argument("--negative-ratio", type=float, default=1.5)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    report = build(
        args.progpedia, args.out, args.per_problem, args.negative_ratio, args.seed
    )
    print(
        f"{report.classes} classes, {report.files} files, {report.copies} copies, "
        f"{report.innocent_pairs} innocent pairs"
    )
    print("recipes:", dict(report.recipes))
    print("applied:", dict(report.applied))


if __name__ == "__main__":
    main()
