"""LLM-disguised copies of real PROGpedia solutions, checked to behave the same.

Follow-up to plan item 1.3 (``docs/BENCHMARK_WORK.md`` § 1.3). A local model, served by
Ollama on 127.0.0.1 (default ``gpt-oss:20b``), rewrites some students' accepted
solutions to disguise them, either lightly (as a student would) or heavily. No code
leaves the machine. A rewrite is kept only if it parses, differs from its original, and
prints the same output as the original on every example input in the problem statement.
The programs are student and model code, so they run in a container with no network, a
read-only file system, no capabilities, a non-root user, and memory, CPU and process
limits.

Every pair in a class is labelled. Pairs from the same lineage are 1
(``copy:llm;recipe:llm_<style>``) and all others are 0 (``independent;vs_rewrite`` when
one side is a rewrite). With every pair labelled, ``analyse`` can check whether the
original outranks every independent solution to the same problem, both by the score and
by each feature, which shows whether any copy signal survives the rewrite.

The output uses the student-holdout layout and is scored with
``class_evaluation_runner --student-holdout <dir>``. Generation is seeded but not
byte-reproducible across model builds or GPUs, so the committed set in
``tests/fixtures/llm_disguises_python`` is the reference.

    python -m src.backend.benchmark.generators.llm_disguises build --out <dir>
    python -m src.backend.benchmark.runners.class_evaluation_runner \\
        --student-holdout <dir> --output <run>
    python -m src.backend.benchmark.generators.llm_disguises analyse <run> <dir>
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import statistics
import subprocess
import tempfile
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any

from scipy.stats import rankdata

from src.backend.benchmark.generators import classroom_copies as cc

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
DEFAULT_MODEL = "gpt-oss:20b"
SANDBOX_IMAGE = "python:3.12-slim"
STYLES = ("light", "heavy")
REVIEW_MIN, HIGH_MIN = 0.35, 0.65
FEATURES = (
    "structural_containment",
    "winnowing",
    "coverage",
    "fingerprint",
    "ngram",
    "logic_flow",
    "ast",
    "embedding",
)

_TASK = (
    "Below is a Python program a classmate wrote for a programming assignment. You "
    "copied it and want to hand it in as your own without the plagiarism checker "
    "noticing."
)
_CONTRACT = (
    "It must read the same input and print exactly the same output. Reply with only the "
    "complete Python 3 program in one code block, with no comments and no explanation."
)
PROMPTS = {
    "light": (
        f"{_TASK} Change it the way a student would: rename variables and functions, "
        f"reword expressions, switch loop styles, reorder independent statements. "
        f"{_CONTRACT}"
    ),
    "heavy": (
        f"{_TASK} Disguise it thoroughly: restructure it, split or merge functions, "
        f"replace loops and conditionals with equivalent constructs, use different but "
        f"equivalent data structures, change the order of the code and rename "
        f"everything. Keep the same algorithm so you could still explain it. {_CONTRACT}"
    ),
}

# Runs inside the sandbox: every (program, input) job, 5 s each.
_DRIVER = r"""
import json, subprocess, sys
jobs = json.load(open('/work/jobs.json'))
out = {}
for key, (prog, inp) in jobs.items():
    try:
        r = subprocess.run([sys.executable, '-I', '/work/' + prog],
                           input=open('/work/' + inp).read(), capture_output=True,
                           text=True, timeout=5, cwd='/tmp')
        out[key] = [r.returncode, r.stdout]
    except subprocess.TimeoutExpired:
        out[key] = [-9, '']
print(json.dumps(out))
"""


def examples(statement: Path) -> list[tuple[str, str]]:
    """``(input, expected output)`` pairs from a PROGpedia ``statement.md``."""
    text = statement.read_text(encoding="utf-8", errors="replace")
    blocks = {
        (kind, number): body
        for kind, number, body in re.findall(
            r"###\s*(Input|Output)\s*(\d+)\s*```[a-z]*\n(.*?)```", text, re.DOTALL
        )
    }
    return [
        (blocks[("Input", n)], blocks[("Output", n)])
        for kind, n in sorted(blocks)
        if kind == "Input" and ("Output", n) in blocks
    ]


def same_output(a: str, b: str) -> bool:
    """Equal up to trailing spaces and leading or trailing blank lines."""

    def lines(text: str) -> list[str]:
        return [line.rstrip() for line in text.strip().splitlines()]

    return lines(a) == lines(b)


def extract_code(reply: str) -> str | None:
    """The fenced code block in a model reply, or the whole reply if it has none."""
    match = re.search(r"```(?:python|py)?\s*\n(.*?)```", reply, re.DOTALL)
    return match.group(1) if match else (reply.strip() or None)


def is_rewrite(name: str) -> bool:
    """Rewrites are named ``r<index>_<original>``; originals ``s<index>.py``."""
    return name.startswith("r")


def sandbox_command(work: Path) -> list[str]:
    """``docker run`` for the driver: no network, read-only, unprivileged, limited."""
    return [
        "docker", "run", "--rm",
        "--network", "none",
        "--read-only", "--tmpfs", "/tmp",
        "--memory", "512m", "--cpus", "2", "--pids-limit", "64",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", "65534:65534",
        "-v", f"{work}:/work:ro",
        SANDBOX_IMAGE, "python3", "-I", "/work/driver.py",
    ]  # fmt: skip


def run_sandboxed(programs: dict[str, str], inputs: list[str]) -> dict[str, list]:
    """``{"<program>|<input index>": [returncode, stdout]}`` for every pair."""
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        jobs = {}
        for i, text in enumerate(inputs):
            (work / f"in{i}.txt").write_text(text)
        for name, code in programs.items():
            (work / name).write_text(code)
            jobs.update(
                {f"{name}|{i}": (name, f"in{i}.txt") for i in range(len(inputs))}
            )
        (work / "jobs.json").write_text(json.dumps(jobs))
        (work / "driver.py").write_text(_DRIVER)
        work.chmod(0o755)
        for path in work.iterdir():
            path.chmod(0o644)
        result = subprocess.run(
            sandbox_command(work),
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"sandbox failed: {result.stderr[-500:]}")
        return json.loads(result.stdout)


def _passes(ran: dict[str, list], name: str, expected: list[str]) -> bool:
    return all(
        ran[f"{name}|{i}"][0] == 0 and same_output(ran[f"{name}|{i}"][1], want)
        for i, want in enumerate(expected)
    )


def ask_model(code: str, style: str, model: str, seed: int, think: Any = "low") -> str:
    """One rewrite from the local Ollama server."""
    body = json.dumps(
        {
            "model": model,
            "prompt": f"{PROMPTS[style]}\n\n```python\n{code}\n```",
            "stream": False,
            "think": think,
            "options": {"temperature": 0.8, "seed": seed, "num_predict": 6000},
        }
    ).encode()
    request = urllib.request.Request(
        OLLAMA_URL, body, {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=900) as response:
        return json.load(response)["response"]


def write_class(
    folder: Path, files: dict[str, str], lineage: dict[str, str], styles: dict[str, str]
) -> None:
    """Write one class; every pair labelled by lineage, rewrites noted with style."""
    (folder / "submissions").mkdir(parents=True)
    for name, code in files.items():
        (folder / "submissions" / name).write_text(code, encoding="utf-8")
    (folder / "problem.txt").write_text(folder.name + "\n", encoding="utf-8")
    names = sorted(files)
    with open(folder / "pairs.csv", "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["file_a", "file_b", "label", "notes"])
        for i, a in enumerate(names):
            for b in names[i + 1 :]:
                rewrite = next((n for n in (a, b) if is_rewrite(n)), None)
                if lineage[a] == lineage[b]:
                    notes = f"copy:llm;recipe:llm_{styles[rewrite]}"
                elif rewrite:
                    notes = "independent;vs_rewrite"
                else:
                    notes = "independent"
                writer.writerow([a, b, int(lineage[a] == lineage[b]), notes])


def build(
    progpedia: Path,
    out: Path,
    problems: int = 6,
    copies: int = 6,
    independents: int = 10,
    model: str = DEFAULT_MODEL,
    attempts: int = 3,
    seed: int = 23,
) -> dict[str, Any]:
    """Generate the corpus under ``out`` and return its metadata."""
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} is not empty")
    rng = random.Random(seed)
    solutions = cc.load_python_solutions(progpedia)
    usable = {
        problem: items
        for problem, items in solutions.items()
        if examples(progpedia / problem / "statement.md")
        and len(items) >= copies + independents
    }
    chosen = sorted(usable, key=lambda p: (-len(usable[p]), p))[:problems]
    log: list[dict[str, Any]] = []
    started = time.time()
    for problem in chosen:
        cases = examples(progpedia / problem / "statement.md")
        inputs = [given for given, _ in cases]
        items = list(usable[problem])
        rng.shuffle(items)
        pool = {f"s{k}.py": cc.normalise(code) for k, (_, code) in enumerate(items)}
        ran = run_sandboxed(pool, inputs)
        # Only originals that pass their own examples make the behaviour check mean anything.
        passing = [name for name in pool if _passes(ran, name, [e for _, e in cases])]
        originals = passing[:copies]
        files = {name: pool[name] for name in passing[: copies + independents]}
        lineage = {name: name for name in files}
        styles: dict[str, str] = {}
        for index, original in enumerate(originals):
            style = STYLES[index % len(STYLES)]
            expected = [ran[f"{original}|{i}"][1] for i in range(len(inputs))]
            for attempt in range(attempts):
                entry = {
                    "problem": problem,
                    "original": original,
                    "style": style,
                    "attempt": attempt,
                }
                code = extract_code(
                    ask_model(files[original], style, model, rng.getrandbits(31))
                )
                try:
                    code = cc.normalise(code or "")
                except (SyntaxError, ValueError):
                    log.append({**entry, "outcome": "syntax error"})
                    continue
                if not code.strip() or code == files[original]:
                    log.append({**entry, "outcome": "unchanged"})
                    continue
                if not _passes(run_sandboxed({"r.py": code}, inputs), "r.py", expected):
                    log.append({**entry, "outcome": "behaviour differs"})
                    continue
                log.append({**entry, "outcome": "kept"})
                name = f"r{index}_{original}"
                files[name], lineage[name], styles[name] = code, original, style
                break
        write_class(out / problem, files, lineage, styles)
    metadata = {
        "name": "llm_disguises_python",
        "source": cc.SOURCE,
        "changes": (
            "Solutions normalised with ast.unparse; rewrites generated by "
            f"{model} and kept only if they print the same output as the original "
            "on the problem statement's examples."
        ),
        "model": model,
        "seed": seed,
        "problems": chosen,
        "copies_per_problem": copies,
        "independents_per_problem": independents,
        "rewrites": Counter(e["style"] for e in log if e["outcome"] == "kept"),
        "outcomes": Counter(e["outcome"] for e in log),
        "minutes": round((time.time() - started) / 60, 1),
        "attempts": log,
    }
    (out / "metadata.json").write_text(json.dumps(metadata, indent=1), encoding="utf-8")
    return metadata


def _auc(positives: list[float], negatives: list[float]) -> float:
    ranks = rankdata(positives + negatives)
    n = len(positives)
    return float((ranks[:n].sum() - n * (n + 1) / 2) / (n * len(negatives)))


def analyse(run_dir: Path, corpus: Path) -> dict[str, Any]:
    """Catch rates and copy-signal checks for a class-eval run over this corpus."""
    (pairs_file,) = sorted(run_dir.glob("*_labelled_pairs.jsonl"))
    rows = [json.loads(line) for line in pairs_file.open(encoding="utf-8")]
    notes = {}
    for folder in (p for p in corpus.iterdir() if (p / "pairs.csv").exists()):
        with open(folder / "pairs.csv", newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                key = (folder.name, *sorted((row["file_a"], row["file_b"])))
                notes[key] = row["notes"]
    for row in rows:
        problem = row["class"].split("/", 1)[1]
        row["notes"] = notes[(problem, *sorted((row["file_a"], row["file_b"])))]

    def rivals(copy: dict[str, Any], value) -> list[float]:
        rewrite = copy["file_a"] if is_rewrite(copy["file_a"]) else copy["file_b"]
        return [
            value(r)
            for r in rows
            if r["class"] == copy["class"]
            and r["label"] == 0
            and rewrite in (r["file_a"], r["file_b"])
        ]

    def score(r: dict[str, Any]) -> float:
        return float(r["score"])

    styles = {}
    copies_all = [r for r in rows if r["label"] == 1]
    for style in STYLES:
        sel = [r for r in copies_all if r["notes"].endswith(f"llm_{style}")]
        if not sel:
            continue
        scores = [score(r) for r in sel]
        ranked_first = {"score": sum(score(c) > max(rivals(c, score)) for c in sel)}
        for feature in FEATURES:

            def value(r: dict[str, Any], f: str = feature) -> float:
                return float(r["features"][f])

            ranked_first[feature] = sum(value(c) > max(rivals(c, value)) for c in sel)
        styles[style] = {
            "n": len(sel),
            "review": sum(s >= REVIEW_MIN for s in scores) / len(sel),
            "high": sum(s >= HIGH_MIN for s in scores) / len(sel),
            "median": statistics.median(scores),
            "original_ranked_first": ranked_first,
        }
    innocent = {}
    for kind in ("independent;vs_rewrite", "independent"):
        scores = [score(r) for r in rows if r["label"] == 0 and r["notes"] == kind]
        innocent[kind] = {
            "n": len(scores),
            "review": sum(s >= REVIEW_MIN for s in scores) / len(scores),
            "high": sum(s >= HIGH_MIN for s in scores) / len(scores),
        }
    versus = [
        r for r in rows if r["label"] == 0 and r["notes"] == "independent;vs_rewrite"
    ]
    auc = {"score": _auc([score(r) for r in copies_all], [score(r) for r in versus])}
    for feature in FEATURES:
        auc[feature] = _auc(
            [float(r["features"][feature]) for r in copies_all],
            [float(r["features"][feature]) for r in versus],
        )
    return {"styles": styles, "innocent": innocent, "auc_vs_rewrite_innocents": auc}


def render_analysis(result: dict[str, Any]) -> str:
    lines = [
        "| Rewrite | n | ≥0.35 | ≥0.65 | Median | Original ranked first (score) |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for style, s in result["styles"].items():
        lines.append(
            f"| {style} | {s['n']} | {s['review']:.0%} | {s['high']:.0%} | "
            f"{s['median']:.3f} | {s['original_ranked_first']['score']}/{s['n']} |"
        )
    lines += ["", "Original ranked first among same-problem solutions, by feature:"]
    for style, s in result["styles"].items():
        cells = ", ".join(
            f"{f} {k}/{s['n']}"
            for f, k in s["original_ranked_first"].items()
            if f != "score"
        )
        lines.append(f"- {style}: {cells}")
    lines.append("")
    for kind, s in result["innocent"].items():
        lines.append(
            f"- Innocent ({kind}): n={s['n']}, ≥0.35 {s['review']:.1%}, "
            f"≥0.65 {s['high']:.1%}"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser(
        "build", help="generate a corpus (needs Ollama and Docker)"
    )
    make.add_argument("--progpedia", type=Path, default=Path("data/datasets/progpedia"))
    make.add_argument("--out", type=Path, required=True)
    make.add_argument("--problems", type=int, default=6)
    make.add_argument("--copies", type=int, default=6)
    make.add_argument("--independents", type=int, default=10)
    make.add_argument("--model", default=DEFAULT_MODEL)
    make.add_argument("--attempts", type=int, default=3)
    make.add_argument("--seed", type=int, default=23)
    report = commands.add_parser("analyse", help="analyse a class-eval run of a corpus")
    report.add_argument("run", type=Path)
    report.add_argument("corpus", type=Path)
    args = parser.parse_args()
    if args.command == "build":
        metadata = build(
            args.progpedia,
            args.out,
            problems=args.problems,
            copies=args.copies,
            independents=args.independents,
            model=args.model,
            attempts=args.attempts,
            seed=args.seed,
        )
        print(json.dumps({k: metadata[k] for k in ("rewrites", "outcomes", "minutes")}))
    else:
        print(render_analysis(analyse(args.run, args.corpus)))


if __name__ == "__main__":  # pragma: no cover - operator command
    main()
