"""Assignment-style AI solutions, paired with human solutions to the same problems.

Training data for the AI-authorship classifier. AIGCodeSet's AI side is
competitive-programming code written by a few commercial models; classroom
submissions look different. This builds a labelled set from PROGpedia
(introductory programming assignments, University of Porto, 2003-2020;
CC BY 4.0; Paiva, Leal and Figueira, Data in Brief 2023,
doi:10.1016/j.dib.2023.108887):

* **Human side:** each student's latest accepted Python 3 solution, as
  submitted (no reformatting). All predate public LLM assistants.
* **AI side:** solutions generated *locally* by open instruct models from the
  problem statement, with assignment-style prompts (some ask for a beginner's
  style), several temperatures and recorded seeds. Nothing is sent to an
  external service.
* **Edited AI subset:** the same AI solutions lightly edited (comments
  stripped, identifiers renamed, reformatted), kept as a separate, labelled
  variant so a retrain can include or exclude it.

Only Python files of ``MIN_LINES``+ lines that parse are kept (production does
not score shorter files). Each file records generator, prompt style,
temperature, seed and variant in ``samples.jsonl``; ``problem_id`` is the
PROGpedia problem, so ``train_classifier --grouped`` splits by problem.

Layout (what ``train_classifier`` and ``measure_ai_accuracy`` read)::

    <out>/data/ai/*.py  <out>/data/human/*.py  <out>/data/samples.jsonl
    <out>/metadata.json

Generation needs a GPU and the model weights in the local Hugging Face cache::

    python -m src.backend.benchmark.generators.ai_solutions \\
        --progpedia data/datasets/progpedia --out /path/to/artifacts/ai_solutions \\
        --models Qwen/Qwen2.5-Coder-1.5B-Instruct deepseek-ai/deepseek-coder-1.3b-instruct

A rerun appends to the existing output and skips (model, problem, prompt,
temperature, seed) combinations already generated.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import random
import re
import tokenize
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.backend.benchmark.generators.classroom_copies import (
    PoolRenamer,
    harvest_names,
    load_python_solutions,
)

SOURCE = (
    "PROGpedia (Paiva, Leal and Figueira, Data in Brief 2023, "
    "doi:10.1016/j.dib.2023.108887), CC BY 4.0"
)
MIN_LINES = 15
DEFAULT_TEMPERATURES = (0.2, 0.7, 1.0)
MAX_NEW_TOKENS = 768

#: Prompt styles: (system message, user template). ``{statement}`` is the problem.
PROMPTS: dict[str, tuple[str, str]] = {
    "plain": (
        "You are a helpful programming assistant.",
        (
            "Solve this programming problem in Python 3. Read the input from standard "
            "input and print the answer to standard output.\n\n{statement}"
        ),
    ),
    "student": (
        "You are a helpful programming assistant.",
        (
            "I'm taking an intro programming course and this is my assignment. Write a "
            "complete Python 3 program for it that reads from standard input and prints "
            "the result.\n\n{statement}"
        ),
    ),
    "beginner": (
        "You are a helpful programming assistant.",
        (
            "Write a Python 3 solution to the assignment below the way a first-year "
            "student would: simple loops and if-statements, plain variable names, no "
            "advanced libraries. Read from standard input and print the answer.\n\n"
            "{statement}"
        ),
    ),
    "code_only": (
        "You are an expert Python programmer. Reply with code only.",
        (
            "{statement}\n\nWrite the full Python 3 program (stdin to stdout). Output "
            "only the code."
        ),
    ),
}
VARIANTS = ("nocomments", "renamed", "reformatted")

_FENCE = re.compile(
    r"```[ \t]*(?:python3?|py)?[ \t]*\n(.*?)(?:```|\Z)", re.DOTALL | re.IGNORECASE
)


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def statement_text(path: Path, max_chars: int = 4000) -> str:
    """The problem statement, trimmed to fit a small model's context."""
    text = path.read_text(encoding="utf-8", errors="replace").strip()
    return text[:max_chars]


def build_messages(style: str, statement: str) -> list[dict[str, str]]:
    """Chat messages for one prompt style."""
    system, template = PROMPTS[style]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": template.format(statement=statement)},
    ]


def extract_code(response: str) -> str:
    """The longest fenced Python block of a reply, or the reply itself if unfenced."""
    blocks = [block.strip("\n") for block in _FENCE.findall(response)]
    blocks = [block for block in blocks if block.strip()]
    code = max(blocks, key=len) if blocks else response.strip("\n")
    return code.rstrip() + "\n"


def parses(code: str) -> bool:
    """Whether the code is valid Python 3."""
    try:
        ast.parse(code)
    except (SyntaxError, ValueError):
        return False
    return True


def line_count(code: str) -> int:
    """Same line count as the orchestrator's length gate."""
    return len(code.splitlines())


def keep(code: str) -> bool:
    """Files the dataset keeps: parseable Python of ``MIN_LINES``+ lines."""
    return line_count(code) >= MIN_LINES and parses(code)


def strip_comments(code: str) -> str:
    """Remove ``#`` comments (and lines left blank by it), keeping all else as is."""
    lines = code.splitlines(keepends=True)
    comment_spans: list[tuple[int, int]] = []
    for tok in tokenize.generate_tokens(io.StringIO(code).readline):
        if tok.type == tokenize.COMMENT:
            comment_spans.append(tok.start)
    emptied: set[int] = set()
    for row, col in reversed(comment_spans):
        line = lines[row - 1]
        newline = "\n" if line.endswith("\n") else ""
        kept = line[:col].rstrip()
        lines[row - 1] = kept + newline
        if not kept:
            emptied.add(row - 1)
    return "".join(line for i, line in enumerate(lines) if i not in emptied)


def make_variant(code: str, variant: str, pool: list[str], rng: random.Random) -> str:
    """One light edit of an AI solution."""
    if variant == "nocomments":
        return strip_comments(code)
    if variant == "reformatted":
        return ast.unparse(ast.parse(code)) + "\n"
    if variant == "renamed":
        tree = ast.parse(code)
        return ast.unparse(PoolRenamer(tree, pool, rng).visit(tree)) + "\n"
    raise ValueError(f"unknown variant {variant!r}")


@dataclass(frozen=True)
class Job:
    """One generation request; its key identifies it across reruns."""

    model: str
    problem: str
    style: str
    temperature: float
    seed: int

    @property
    def key(self) -> str:
        return (
            f"{self.model}|{self.problem}|{self.style}|{self.temperature}|{self.seed}"
        )


def plan_jobs(
    models: Iterable[str],
    problems: Iterable[str],
    styles: Iterable[str],
    temperatures: Iterable[float],
    seeds: Iterable[int],
) -> list[Job]:
    """Every (model, problem, style, temperature, seed) combination, in a stable order."""
    return [
        Job(model, problem, style, float(temperature), int(seed))
        for model in models
        for problem in sorted(problems)
        for style in styles
        for temperature in temperatures
        for seed in seeds
    ]


def short_model(model: str) -> str:
    """A filename-safe tag for a model id."""
    return re.sub(r"[^A-Za-z0-9.]+", "-", model.split("/")[-1]).strip("-").lower()


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
class Writer:
    """Appends files and their ``samples.jsonl`` records under ``<out>/data``."""

    def __init__(self, out: Path) -> None:
        self.data = out / "data"
        (self.data / "ai").mkdir(parents=True, exist_ok=True)
        (self.data / "human").mkdir(parents=True, exist_ok=True)
        self.index = self.data / "samples.jsonl"
        self.records = []
        if self.index.exists():
            self.records = [
                json.loads(line)
                for line in self.index.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        self.files = {record["file"] for record in self.records}
        # Every finished generation job, including those whose replies were all
        # rejected, so a rerun does not repeat them.
        self.jobs_log = out / "jobs.jsonl"
        self.done_jobs: set[str] = set()
        if self.jobs_log.exists():
            self.done_jobs = {
                json.loads(line)["job"]
                for line in self.jobs_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            }

    def finish_job(self, key: str, stats: dict[str, int]) -> None:
        """Record a finished job and its running totals."""
        self.done_jobs.add(key)
        with self.jobs_log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"job": key, **stats}) + "\n")

    def add(self, label: int, filename: str, code: str, record: dict[str, Any]) -> bool:
        """Write one file; returns False when that file name already exists."""
        if filename in self.files:
            return False
        (self.data / ("ai" if label else "human") / filename).write_text(
            code, encoding="utf-8"
        )
        full = {"file": filename, "label": label, "language": "python", **record}
        with self.index.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(full) + "\n")
        self.records.append(full)
        self.files.add(filename)
        return True


def write_human(
    writer: Writer,
    progpedia: Path,
    variants: Sequence[str] = (),
    pool: list[str] | None = None,
    seed: int = 0,
) -> int:
    """Copy each student's latest accepted Python solution of ``MIN_LINES``+ lines.

    ``variants`` applies the same light edits as the AI side to the human files, so
    an edit (for example, no comments) is not by itself a sign of AI. An edited copy
    is written only when it differs from the original and is still kept.
    """
    added = 0
    rng = random.Random(seed)
    for problem, solutions in load_python_solutions(progpedia).items():
        for index, (_student, code) in enumerate(solutions):
            if not keep(code):
                continue
            # Student ids are not carried into file names or records.
            stem = f"pp{problem}__human__{index:04d}"
            base = {"problem_id": problem, "llm": "HUMAN"}
            added += writer.add(0, f"{stem}.py", code, {**base, "variant": "original"})
            for variant in variants:
                try:
                    edited = make_variant(code, variant, pool or [], rng)
                except (SyntaxError, ValueError, tokenize.TokenError):
                    continue
                if edited == code or not keep(edited):
                    continue
                added += writer.add(
                    0,
                    f"{stem}__{variant}.py",
                    edited,
                    {**base, "variant": variant, "parent": f"{stem}.py"},
                )
    return added


Generate = Callable[[Job, list[dict[str, str]], int], list[str]]


def write_ai(
    writer: Writer,
    jobs: list[Job],
    statements: dict[str, str],
    generate: Generate,
    samples_per_job: int,
    pool: list[str],
    log: Callable[[str], None] = print,
) -> dict[str, int]:
    """Generate, filter and write AI solutions plus their edited variants."""
    stats = {
        "generated": 0,
        "kept": 0,
        "variants": 0,
        "rejected_short": 0,
        "rejected_parse": 0,
    }
    for number, job in enumerate(jobs, start=1):
        if job.key in writer.done_jobs:
            continue
        replies = generate(
            job, build_messages(job.style, statements[job.problem]), samples_per_job
        )
        for sample, reply in enumerate(replies):
            stats["generated"] += 1
            code = extract_code(reply)
            if not parses(code):
                stats["rejected_parse"] += 1
                continue
            if line_count(code) < MIN_LINES:
                stats["rejected_short"] += 1
                continue
            stem = (
                f"pp{job.problem}__{short_model(job.model)}__{job.style}"
                f"__t{job.temperature:g}__s{job.seed}_{sample}"
            )
            base = {
                "problem_id": job.problem,
                "llm": short_model(job.model),
                "generator": job.model,
                "prompt_style": job.style,
                "temperature": job.temperature,
                "seed": job.seed,
                "sample": sample,
            }
            if writer.add(1, f"{stem}.py", code, {**base, "variant": "original"}):
                stats["kept"] += 1
            rng = random.Random(f"{job.key}|{sample}")
            for variant in VARIANTS:
                try:
                    edited = make_variant(code, variant, pool, rng)
                except (SyntaxError, ValueError, tokenize.TokenError):
                    continue
                if keep(edited) and edited != code:
                    stats["variants"] += writer.add(
                        1,
                        f"{stem}__{variant}.py",
                        edited,
                        {**base, "variant": variant, "parent": f"{stem}.py"},
                    )
        writer.finish_job(job.key, stats)
        log(f"[{number}/{len(jobs)}] {job.key}: {len(replies)} replies, {stats}")
    return stats


# --------------------------------------------------------------------------- #
# Local generation (transformers)
# --------------------------------------------------------------------------- #
def _wait_for_gpu(
    need: int, headroom: int = 1024**3, poll_seconds: float = 20.0
) -> None:
    """Wait until the shared GPU has room for the weights plus generation headroom.

    Moving a model onto a GPU that other services have filled fails inside the
    CUDA allocator, so this waits instead.
    """
    import time

    import torch

    announced = False
    while torch.cuda.mem_get_info()[0] < need + headroom:
        if not announced:
            print(
                f"waiting for {(need + headroom) / 1024**3:.1f} GiB of GPU memory",
                flush=True,
            )
            announced = True
        time.sleep(poll_seconds)


def transformers_generator(max_new_tokens: int = MAX_NEW_TOKENS) -> Generate:
    """A ``Generate`` that runs instruct models from the local HF cache, one at a time."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    loaded: dict[str, Any] = {}

    def generate(job: Job, messages: list[dict[str, str]], n: int) -> list[str]:
        if job.model not in loaded:
            loaded.clear()
            torch.cuda.empty_cache()
            tokenizer = AutoTokenizer.from_pretrained(job.model)
            model = AutoModelForCausalLM.from_pretrained(
                job.model, torch_dtype=torch.float16
            )
            if torch.cuda.is_available():
                _wait_for_gpu(
                    sum(p.numel() * p.element_size() for p in model.parameters())
                )
            model.to("cuda" if torch.cuda.is_available() else "cpu").eval()
            loaded[job.model] = (tokenizer, model)
        tokenizer, model = loaded[job.model]
        try:
            prompt = tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
        except Exception:  # templates without a system role
            merged = [
                {
                    "role": "user",
                    "content": messages[0]["content"] + "\n\n" + messages[1]["content"],
                }
            ]
            prompt = tokenizer.apply_chat_template(
                merged, tokenize=False, add_generation_prompt=True
            )
        inputs = tokenizer(prompt, return_tensors="pt").to(model.device)
        torch.manual_seed(job.seed)
        with torch.inference_mode():
            output = model.generate(
                **inputs,
                do_sample=True,
                temperature=job.temperature,
                top_p=0.95,
                max_new_tokens=max_new_tokens,
                num_return_sequences=n,
                pad_token_id=tokenizer.pad_token_id or tokenizer.eos_token_id,
            )
        prompt_len = inputs["input_ids"].shape[1]
        return [
            tokenizer.decode(seq[prompt_len:], skip_special_tokens=True)
            for seq in output
        ]

    return generate


def load_statements(progpedia: Path) -> dict[str, str]:
    """Problem id -> statement, for every PROGpedia problem with a statement."""
    return {
        path.parent.name: statement_text(path)
        for path in sorted(progpedia.glob("*/statement.md"))
    }


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--progpedia", type=Path, default=Path("data/datasets/progpedia")
    )
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--styles", nargs="+", default=list(PROMPTS))
    parser.add_argument(
        "--temperatures", nargs="+", type=float, default=list(DEFAULT_TEMPERATURES)
    )
    parser.add_argument("--seeds", nargs="+", type=int, default=[1])
    parser.add_argument("--samples-per-job", type=int, default=2)
    parser.add_argument(
        "--problems", nargs="*", default=None, help="restrict to these problem ids"
    )
    parser.add_argument(
        "--human-variants",
        nargs="*",
        choices=list(VARIANTS),
        default=["nocomments"],
        help="light edits also applied to the human files (default: nocomments)",
    )
    parser.add_argument(
        "--human-only",
        action="store_true",
        help="write the human files (and their variants) without generating",
    )
    args = parser.parse_args()
    if str(args.out.resolve()).startswith(str(Path("data/datasets").resolve())):
        raise SystemExit("write generated data outside data/datasets (it is read-only)")

    writer = Writer(args.out)
    human_codes = [
        code
        for solutions in load_python_solutions(args.progpedia).values()
        for _, code in solutions
    ]
    pool = harvest_names(human_codes)
    humans = write_human(writer, args.progpedia, args.human_variants, pool)
    statements = load_statements(args.progpedia)
    problems = args.problems or list(statements)
    jobs = plan_jobs(args.models, problems, args.styles, args.temperatures, args.seeds)
    print(f"{humans} human files added; {len(jobs)} generation jobs", flush=True)
    if args.human_only:
        return
    stats = write_ai(
        writer,
        jobs,
        statements,
        transformers_generator(),
        args.samples_per_job,
        pool,
        log=lambda message: print(message, flush=True),
    )
    (args.out / "metadata.json").write_text(
        json.dumps(
            {
                "source": SOURCE,
                "min_lines": MIN_LINES,
                "models": args.models,
                "styles": args.styles,
                "temperatures": args.temperatures,
                "seeds": args.seeds,
                "variants": list(VARIANTS),
                "human_variants": args.human_variants,
                "last_run": stats,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(stats)


if __name__ == "__main__":
    main()
