"""Export instructors' pair reviews as a labelled student holdout.

Writes the folder layout ``class_evaluation_runner --student-holdout`` reads
(``docs/STUDENT_DATA_REQUEST_PACK.md``), one assignment folder per analysis:

    <output>/<job id>/problem.txt
    <output>/<job id>/pairs.csv          file_a,file_b,label,notes
    <output>/<job id>/submissions/submission001.py ...

Then:

    python scripts/export_review_holdout.py --job <job id> [--job ...] --output <dir>
    python -m src.backend.benchmark.runners.class_evaluation_runner --student-holdout <dir>

Two sources say what an instructor decided about a pair:

* The **results-page status** (``similarity_results.review_status``), which is
  what instructors set in the product: *Confirmed* (asked for with "confirm only
  after you have reviewed the code"), *Dismissed* or *Escalated*.
* A **review disposition** (``pair_reviews``, ``POST /api/jobs/{id}/reviews``),
  which records what the instructor *did*, not what was true.

Only these become labels (``label_pair``):

* ``1`` (copy): the status is *Confirmed*, unless both students' vivas confirmed
  authorship; or the pair was escalated (status or disposition) and a viva on
  either student identified a breach.
* ``0`` (clean): the status is *Dismissed*, or the latest review is
  ``no_action``, and no viva on either student found a problem; or both
  students' vivas confirmed authorship.

When the status and the disposition point different ways (*Confirmed* or an
escalation against *Dismissed* or ``no_action``), the pair is left out.
Every other reviewed pair is left out and counted. Every submission of the
analysis is exported, labelled or not, because the runner scores the whole
class.

Spot checks: each analysis marks a few pairs just below the flag threshold, chosen
at random, for review (``engines/scoring/spot_checks.py``). A reviewed spot check is
labelled like any other pair, and its notes add ``sample:spot_check;p=<probability>``,
its chance of being chosen, so what reviewers found there can be weighted up to the
whole window below the threshold.

Limits:

* Apart from spot checks, only pairs the product flagged get reviewed, so copies
  it scored lower never appear. Recall measured on the other pairs is recall among
  flagged pairs only.
* File names are replaced by ``submissionNNN``, and the review rationale and
  viva notes are not exported. **The code itself is not scrubbed**: names,
  student numbers and emails in comments stay. Work through the anonymisation
  checklist in ``docs/STUDENT_DATA_REQUEST_PACK.md`` before the export leaves
  the server.

The export is student work. Run it only once the data steward has approved the
holdout, and keep the output off the repository: the script refuses an output
folder git would track, and one that already has files in it.

Read-only against the database: it only runs SELECTs.
"""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

#: Dispositions that say the instructor saw nothing to act on.
CLEAR_DISPOSITIONS = frozenset({"no_action"})
#: Dispositions that say the instructor took the pair further.
ESCALATED_DISPOSITIONS = frozenset({"step_up_verification", "formal_escalation"})
#: Viva outcomes that mean the interview found a problem.
CONCERN_OUTCOMES = frozenset({"breach_identified", "concerns_unresolved"})
BREACH_OUTCOME = "breach_identified"
CONFIRMED_OUTCOME = "authorship_confirmed"
#: Results-page statuses (``similarity_results.review_status``) that are decisions.
CONFIRMED_STATUS = "confirmed"
DISMISSED_STATUS = "dismissed"
ESCALATED_STATUS = "escalated"
DECISIVE_STATUSES = frozenset({CONFIRMED_STATUS, DISMISSED_STATUS, ESCALATED_STATUS})
#: Used when a submission name has no extension, so the file still gets one.
FALLBACK_SUFFIX = ".txt"
PAIRS_HEADER = ("file_a", "file_b", "label", "notes")


@dataclass
class PairReviewRow:
    """The latest review of one pair, as the export needs it."""

    submission_a: str
    submission_b: str
    disposition: str


@dataclass
class ExportedClass:
    """One analysis, ready to write: pseudonymised files and labelled pairs."""

    name: str
    files: dict[str, str]
    rows: list[tuple[str, str, int, str]]
    skipped: Counter[str] = field(default_factory=Counter)
    #: Spot-check pairs the analysis marked, and how many of them got a label.
    spot_checks: int = 0
    spot_checks_labelled: int = 0


#: Which way each results-page status points: 1 towards a copy, 0 towards clean.
_STATUS_LEANS = {CONFIRMED_STATUS: 1, ESCALATED_STATUS: 1, DISMISSED_STATUS: 0}


def _disposition_leans(disposition: str | None) -> int | None:
    """Which way a review disposition points, or ``None`` when it points nowhere."""
    if disposition in CLEAR_DISPOSITIONS:
        return 0
    if disposition in ESCALATED_DISPOSITIONS:
        return 1
    return None


def _from_disposition(
    disposition: str, viva_a: str | None, viva_b: str | None
) -> tuple[int | None, str]:
    """The label a review disposition and the vivas imply, or why there is none."""
    outcomes = {viva_a, viva_b} - {None}
    if disposition in ESCALATED_DISPOSITIONS and BREACH_OUTCOME in outcomes:
        return 1, ""
    if viva_a == CONFIRMED_OUTCOME and viva_b == CONFIRMED_OUTCOME:
        return 0, ""
    if disposition in CLEAR_DISPOSITIONS:
        if outcomes & CONCERN_OUTCOMES:
            return None, "review cleared it but a viva found a problem"
        return 0, ""
    if disposition in ESCALATED_DISPOSITIONS:
        return None, "escalated without a viva that identified a breach"
    return None, f"disposition {disposition} is not a verdict"


def _from_status(
    status: str, viva_a: str | None, viva_b: str | None
) -> tuple[int | None, str]:
    """The label a results-page status and the vivas imply, or why there is none."""
    outcomes = {viva_a, viva_b} - {None}
    both_confirmed = viva_a == CONFIRMED_OUTCOME and viva_b == CONFIRMED_OUTCOME
    if status == CONFIRMED_STATUS:
        if both_confirmed:
            return None, "confirmed, but both vivas confirmed authorship"
        return 1, ""
    if status == DISMISSED_STATUS:
        if outcomes & CONCERN_OUTCOMES:
            return None, "dismissed, but a viva found a problem"
        return 0, ""
    if BREACH_OUTCOME in outcomes:
        return 1, ""
    if both_confirmed:
        return 0, ""
    return None, "escalated without a viva that identified a breach"


def label_pair(
    disposition: str | None,
    viva_a: str | None,
    viva_b: str | None,
    status: str | None = None,
) -> tuple[int | None, str]:
    """Turn a pair's review decisions and the two students' vivas into a label.

    Args:
        disposition: The pair's latest review disposition, if it has one.
        viva_a: Viva outcome recorded for the first submission, if any.
        viva_b: Viva outcome recorded for the second submission, if any.
        status: The pair's results-page review status, if any. Statuses that
            are not decisions (``unreviewed``, ``needs_review``) are ignored.

    Returns:
        ``(label, reason)``: ``label`` is ``1``, ``0`` or ``None`` (left out),
        and ``reason`` names the evidence (written to ``notes``) or why the
        pair was left out.
    """
    status = status if status in DECISIVE_STATUSES else None
    outcomes = {viva_a, viva_b} - {None}
    evidence_parts = []
    if status:
        evidence_parts.append(f"status:{status}")
    if disposition:
        evidence_parts.append(f"review:{disposition}")
    if outcomes:
        evidence_parts.append("viva:" + ",".join(sorted(outcomes)))
    evidence = ";".join(evidence_parts)

    leanings = {_STATUS_LEANS.get(status), _disposition_leans(disposition)} - {None}
    if len(leanings) > 1:
        return None, "the results-page status and the review disagree"
    if status:
        label, reason = _from_status(status, viva_a, viva_b)
        # Confirmed and Dismissed are verdicts: they stand or fall with the vivas.
        # Escalated is not, so an undecided one defers to the review.
        if label is not None:
            return label, evidence
        if status != ESCALATED_STATUS or not disposition:
            return None, reason
    if disposition:
        label, reason = _from_disposition(disposition, viva_a, viva_b)
        return (label, evidence) if label is not None else (None, reason)
    return None, "no review decision"


def pseudonymise(names: list[str]) -> dict[str, str]:
    """Map each submission name to ``submissionNNN`` plus its extension.

    Args:
        names: Submission names as stored (often the student's name).

    Returns:
        Mapping of original name to pseudonymous file name, numbered in sorted
        name order so a rerun gives the same names.
    """
    width = max(3, len(str(len(names))))
    mapping: dict[str, str] = {}
    for index, name in enumerate(sorted(set(names)), start=1):
        suffix = PurePosixPath(name).suffix.lower() or FALLBACK_SUFFIX
        mapping[name] = f"submission{index:0{width}d}{suffix}"
    return mapping


def build_class(
    name: str,
    sources: dict[str, str],
    reviews: list[PairReviewRow],
    vivas: dict[str, str],
    statuses: dict[tuple[str, str], str] | None = None,
    sampled: dict[tuple[str, str], float] | None = None,
) -> ExportedClass:
    """Build one assignment folder's contents from an analysis.

    Args:
        name: Folder and ``problem.txt`` id (the job id).
        sources: Submission name to its code.
        reviews: The latest review of each reviewed pair.
        vivas: Submission name to its recorded viva outcome.
        statuses: Results-page review status by pair, keyed ``(min, max)`` of
            the two submission names (``pair_statuses``).
        sampled: Spot-check pairs, same keys, with each one's inclusion
            probability (``engines.scoring.spot_checks``).

    Returns:
        The pseudonymised files, the labelled ``pairs.csv`` rows, and counts of
        the pairs left out, by reason.
    """
    present = {sub: code for sub, code in sources.items() if code.strip()}
    mapping = pseudonymise(list(present))
    exported = ExportedClass(
        name=name, files={mapping[sub]: code for sub, code in present.items()}, rows=[]
    )
    dispositions = {
        (min(r.submission_a, r.submission_b), max(r.submission_a, r.submission_b)): (
            r.disposition
        )
        for r in reviews
    }
    sampled = sampled or {}
    exported.spot_checks = len(sampled)
    decided = {
        pair: status
        for pair, status in (statuses or {}).items()
        if status in DECISIVE_STATUSES
    }
    for a, b in sorted(set(dispositions) | set(decided)):
        if a not in present or b not in present:
            exported.skipped["submission code not found"] += 1
            continue
        label, reason = label_pair(
            dispositions.get((a, b)), vivas.get(a), vivas.get(b), decided.get((a, b))
        )
        if label is None:
            exported.skipped[reason] += 1
            continue
        if (a, b) in sampled:
            reason += f";sample:spot_check;p={sampled[(a, b)]:.6f}"
            exported.spot_checks_labelled += 1
        exported.rows.append((mapping[a], mapping[b], label, reason))
    exported.rows.sort()
    return exported


def latest_reviews(rows: list[tuple[str, str, str]]) -> list[PairReviewRow]:
    """Keep the newest review of each pair, whichever way round it was stored.

    Args:
        rows: ``(submission_a, submission_b, disposition)`` in ``reviewed_at``
            order, oldest first.

    Returns:
        One row per unordered pair: its latest review.
    """
    latest: dict[tuple[str, str], PairReviewRow] = {}
    for a, b, disposition in rows:
        latest[(min(a, b), max(a, b))] = PairReviewRow(a, b, disposition)
    return list(latest.values())


def pair_statuses(
    rows: list[tuple[str, str, str | None]]
) -> dict[tuple[str, str], str]:
    """Results-page statuses keyed by unordered pair, ``(min, max)`` of the names.

    Args:
        rows: ``(file_a, file_b, review_status)`` in either order; rows without a
            status are ignored.

    Returns:
        Status by pair.
    """
    return {(min(a, b), max(a, b)): status for a, b, status in rows if status}


def write_class(output: Path, exported: ExportedClass) -> None:
    """Write one assignment folder in the student-holdout layout.

    Args:
        output: The export root.
        exported: The analysis to write.
    """
    folder = output / exported.name
    submissions = folder / "submissions"
    submissions.mkdir(parents=True)
    (folder / "problem.txt").write_text(exported.name + "\n")
    for file_name, code in exported.files.items():
        (submissions / file_name).write_text(code, encoding="utf-8")
    with open(folder / "pairs.csv", "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(PAIRS_HEADER)
        writer.writerows(exported.rows)


def output_problem(output: Path) -> str | None:
    """Say why *output* must not be used, or ``None`` when it is safe.

    Args:
        output: The requested export folder.

    Returns:
        A reason to refuse, or ``None``.
    """
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        return f"{output} already exists and is not an empty folder"
    resolved = output.resolve()
    if resolved.is_relative_to(REPO_ROOT):
        probe = resolved / "pairs.csv"
        ignored = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(probe)],
            check=False,
        )
        if ignored.returncode != 0:
            return f"{output} is inside the repository and git would track it"
    return None


def load_class(db: object, job_id: str) -> ExportedClass | None:
    """Read one analysis's code, review decisions and vivas and build its folder.

    Args:
        db: Database session.
        job_id: The analysis (job) id.

    Returns:
        The class to write, or ``None`` when the analysis does not exist.
    """
    from src.backend.api.server import (
        _coerce_float,
        _get_job,
        _read_job_submission_sources,
    )
    from src.backend.engines.scoring.spot_checks import spot_checks
    from src.backend.models.database import (
        Job,
        PairReview,
        SimilarityResult,
        Submission,
        VivaOutcome,
    )

    if db.query(Job.id).filter(Job.id == job_id).first() is None:
        return None
    subs = db.query(Submission).filter(Submission.job_id == job_id).all()
    sources = _read_job_submission_sources(job_id, subs)
    review_rows = (
        db.query(
            PairReview.submission_a, PairReview.submission_b, PairReview.disposition
        )
        .filter(PairReview.job_id == job_id)
        .order_by(PairReview.reviewed_at, PairReview.created_at)
        .all()
    )
    vivas = dict(
        db.query(VivaOutcome.submission_name, VivaOutcome.outcome)
        .filter(VivaOutcome.job_id == job_id)
        .all()
    )
    # The results page saves each status to similarity_results and to the job's
    # stored results; the stored results cover pairs whose row was never written.
    job = _get_job(job_id) or {}
    stored = job.get("results") or []
    statuses = pair_statuses(
        [
            (r.get("file_a"), r.get("file_b"), r.get("review_status"))
            for r in stored
            if isinstance(r, dict) and r.get("file_a") and r.get("file_b")
        ]
    )
    status_rows = (
        db.query(
            SimilarityResult.submission_a_id,
            SimilarityResult.submission_b_id,
            SimilarityResult.review_status,
        )
        .filter(
            SimilarityResult.job_id == job_id,
            SimilarityResult.review_status.isnot(None),
        )
        .all()
    )
    statuses |= pair_statuses([tuple(r) for r in status_rows])
    return build_class(
        job_id,
        sources,
        latest_reviews([tuple(r) for r in review_rows]),
        vivas,
        statuses,
        spot_checks(job_id, stored, _coerce_float(job.get("threshold"), 0.5)),
    )


def main() -> int:
    """Export the given analyses; exit 1 if nothing could be written."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--job",
        action="append",
        required=True,
        help="analysis (job) id; repeat for more",
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="new or empty folder"
    )
    args = parser.parse_args()

    problem = output_problem(args.output)
    if problem:
        print(f"Refusing: {problem}.", file=sys.stderr)
        return 1

    from src.backend.config.database import SessionLocal

    exported: list[ExportedClass] = []
    with SessionLocal() as db:
        for job_id in dict.fromkeys(args.job):
            loaded = load_class(db, job_id)
            if loaded is None:
                print(f"{job_id}: not found, skipped")
            else:
                exported.append(loaded)

    written = 0
    for item in exported:
        labels = Counter(label for _, _, label, _ in item.rows)
        print(
            f"{item.name}: {len(item.files)} submissions, "
            f"{labels[1]} copies, {labels[0]} clean pairs"
        )
        if item.spot_checks:
            print(
                f"  spot checks: {item.spot_checks_labelled} of {item.spot_checks} labelled"
            )
        for reason, count in sorted(item.skipped.items()):
            print(f"  left out {count}: {reason}")
        if not item.rows:
            print("  no labelled pairs, folder not written")
            continue
        write_class(args.output, item)
        written += 1

    if not written:
        print("Nothing written.")
        return 1
    print(
        f"Wrote {written} assignment folder(s) to {args.output}. The code is not scrubbed: "
        "check it against the anonymisation checklist before it leaves this server."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
