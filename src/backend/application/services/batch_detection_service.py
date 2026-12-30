"""Batch Detection Service - Process entire folders of student submissions.

Phase 1 features:
- File ingestion (read folder of student submissions)
- All-pairs comparison engine  
- Similarity matrix with ranked suspicious pairs
- Basic report (which pairs scored above threshold)
"""

import contextvars
import json
import logging
import re
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.backend.engines.features.feature_extractor import AlignmentSources

logger = logging.getLogger(__name__)

ITERATIVE_BLOCK_TOKEN = "ITERATIVE_BLOCK"
DECISION_BLOCK_TOKEN = "DECISION_BLOCK"
BRANCH_BLOCK_TOKEN = "BRANCH_BLOCK"

#: Ceiling on chunk comparisons performed for a single pair of submissions.
#: Each one is a full engine sweep, so an unbounded pair count turns a large
#: submission into an unbounded job.
MAX_CHUNK_COMPARISONS_PER_PAIR = 400


def _aligned_chunks(chunks_a: list[Any], chunks_b: list[Any]) -> list[tuple[Any, Any]]:
    """Pair chunks from two chunked files by position.

    Chunks are cut at the same target size from the same kind of source, so the
    chunk at index *i* of A corresponds to the chunk at index *i* of B. Comparing
    them positionally keeps the result meaningful and costs ``max(n, m)``
    comparisons instead of the ``n * m`` cross product. When one file yields more
    chunks than the other, the trailing chunks are compared against the last
    chunk of the shorter file so no part of the longer submission is skipped.

    Args:
        chunks_a: Chunks of the first file, ordered by start line.
        chunks_b: Chunks of the second file, ordered by start line.

    Returns:
        ``(chunk_a, chunk_b)`` pairs, at most ``max(len(a), len(b))`` of them.
    """
    if not chunks_a or not chunks_b:
        return []
    pairs = []
    for index in range(max(len(chunks_a), len(chunks_b))):
        chunk_a = chunks_a[index] if index < len(chunks_a) else chunks_a[-1]
        chunk_b = chunks_b[index] if index < len(chunks_b) else chunks_b[-1]
        pairs.append((chunk_a, chunk_b))
    return pairs


def _learned_inputs(features: Any, logic_flow: float) -> dict[str, float]:
    """The feature vector the learned fusion model scores.

    Every result payload builds its feature block from this, so the training runner
    (which reads ``result.features``) and the live scorer always see the same inputs.
    """
    return {
        "ast": features.ast,
        "fingerprint": features.fingerprint,
        "embedding": features.embedding,
        "ngram": features.ngram,
        "winnowing": features.winnowing,
        "logic_flow": logic_flow,
        "coverage": getattr(features, "coverage", 0.0) or 0.0,
        "structural_containment": getattr(features, "structural_containment", 0.0)
        or 0.0,
        "function_alignment": getattr(features, "function_alignment", 0.0) or 0.0,
    }


@dataclass
class ComparisonResult:
    file_a: str
    file_b: str
    score: float
    risk_level: str
    features: dict[str, float] = field(default_factory=dict)
    contributions: dict[str, float] = field(default_factory=dict)
    matching_blocks: list[dict[str, Any]] = field(default_factory=list)
    code_a: str | None = None
    code_b: str | None = None
    #: Why the score was held at the review level, when that lowered it:
    #: ``short_files`` (too little code to judge) or ``shared_code`` (the
    #: overlap is mostly starter or boilerplate code).
    review_hold: str | None = None


#: Highest score for a pair whose overlap is mostly starter/boilerplate code; the
#: rule engine's REVIEW score for that case (``FusionEngine._shared_region_result``).
STARTER_REVIEW_CEILING = 0.5
#: Default ``min_evidence_tokens`` for classroom jobs: the same floor the MVP
#: pipeline uses (``engines.mvp.pipeline.MIN_TOKENS``).
MIN_EVIDENCE_TOKENS = 30


def _risk_level(score: float) -> str:
    """Convert similarity score to review priority level.

    The cut-offs live in ``engines.similarity.fp_baseline`` so the job payload
    can send the same bands, with their measured false-flag rates, to the
    results page.
    """
    from src.backend.engines.similarity.fp_baseline import risk_level

    return risk_level(score)


def _ranking_key(result: ComparisonResult) -> tuple[float, str, str]:
    """Highest score first; ties broken by file names.

    Parallel results arrive in completion order, and ties are common (every
    held pair scores exactly 0.5), so sorting by score alone returned tied pairs
    in a different order on each run and the results page's top-N cut could
    show a different set of pairs for the same upload.
    """
    return (-result.score, result.file_a, result.file_b)


def _logic_flow_tokens(code: str) -> list[str]:
    """Extract identifier-insensitive control and operator tokens from source code."""
    code = _strip_comments(code)
    raw_tokens = re.findall(
        r"[A-Za-z_]\w*|\d+|==|!=|<=|>=|&&|\|\||\+=|-=|\*=|/=|%=|\+\+|--|\S",
        code,
    )
    control_keywords = {
        "if",
        "else",
        "for",
        "while",
        "switch",
        "case",
        "return",
        "break",
        "continue",
        "throw",
        "try",
        "catch",
        "finally",
        "do",
    }
    operator_pattern = re.compile(
        r"==|!=|<=|>=|&&|\|\||\+=|-=|\*=|/=|%=|\+\+|--|[+\-*/%=<>&|^~!?:;,.()\[\]{}]"
    )
    normalized_tokens = []
    for token in raw_tokens:
        if token in {"for", "while", "do"}:
            normalized_tokens.append(ITERATIVE_BLOCK_TOKEN)
        elif token in {"if", "switch"}:
            normalized_tokens.append(DECISION_BLOCK_TOKEN)
        elif token in {"else", "case", "default", "elif"}:
            normalized_tokens.append(BRANCH_BLOCK_TOKEN)
        elif (
            token in control_keywords
            or token.isdigit()
            or operator_pattern.fullmatch(token)
        ):
            normalized_tokens.append(token)
    return normalized_tokens


#: Upload extensions whose comments start with ``//`` or ``/*``, by the language name
#: ``CodeNormalizer`` takes. Anything else keeps the Python default (``#`` comments).
_SLASH_COMMENT_LANGUAGES = {
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".cs": "csharp",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".kt": "kotlin",
    ".swift": "swift",
    ".scala": "scala",
    ".php": "php",
    ".dart": "dart",
}


def _class_language(names: Iterable[str]) -> str:
    """The language starter-code removal should read a class in, from its file names.

    The remover parsed every class as Python, so in a Java or C class a starter
    line with a trailing ``// comment`` kept the comment as code, no longer
    matched the student's copy of the line, and the handout stayed in: two
    students who both built on it scored CRITICAL. The most common extension
    decides; a class with no C-family majority stays Python.
    """
    counts: dict[str, int] = {}
    for name in names:
        suffix = Path(str(name)).suffix.lower()
        counts[suffix] = counts.get(suffix, 0) + 1
    if not counts:
        return "python"
    suffix = max(sorted(counts), key=lambda key: counts[key])
    return _SLASH_COMMENT_LANGUAGES.get(suffix, "python")


def _strip_comments(code: str) -> str:
    """Remove comments before structural token comparison."""
    code = re.sub(r"#.*?$", "", code, flags=re.MULTILINE)
    code = re.sub(r"//.*?$", "", code, flags=re.MULTILINE)
    code = re.sub(r"/\*.*?\*/", "", code, flags=re.DOTALL)
    code = re.sub(r'""".*?"""', "", code, flags=re.DOTALL)
    code = re.sub(r"'''.*?'''", "", code, flags=re.DOTALL)
    return code


def _code_token_count(code: str) -> int:
    """Number of code tokens once comments and docstrings are stripped (any language).

    Comments are found by ``code_scan``, which tells the language from the source:
    ``_strip_comments`` cut everything after Python's ``//`` operator or a ``#`` in a
    string, so files with plenty of code were held at review as "short files".
    """
    from src.backend.engines.similarity.code_scan import strip_comments

    code = strip_comments(code)
    code = re.sub(r'""".*?"""', "", code, flags=re.DOTALL)
    code = re.sub(r"'''.*?'''", "", code, flags=re.DOTALL)
    return len(re.findall(r"\w+|[^\w\s]", code))


def _multiset_jaccard(tokens_a: list[str], tokens_b: list[str]) -> float:
    """Calculate multiset Jaccard similarity for two token streams."""
    if not tokens_a and not tokens_b:
        return 1.0
    if not tokens_a or not tokens_b:
        return 0.0

    from collections import Counter

    counts_a = Counter(tokens_a)
    counts_b = Counter(tokens_b)
    intersection = sum((counts_a & counts_b).values())
    union = sum((counts_a | counts_b).values())
    return intersection / union if union else 0.0


def _original_line_span(start: int, end: int, kept: tuple[int, ...]) -> str:
    """``"start-end"`` in the uploaded file's line numbers.

    ``kept`` holds the original number of each line left after starter code was
    removed; empty when nothing was removed, so the numbers are already original.
    """
    if not kept:
        return f"{start}-{end}"

    def original(line: int) -> int:
        return kept[min(max(line, 1), len(kept)) - 1]

    return f"{original(start)}-{original(end)}"


def _logic_flow_similarity(code_a: str, code_b: str) -> float:
    """Compare the logic-bearing token stream while ignoring names and imports."""
    return _multiset_jaccard(_logic_flow_tokens(code_a), _logic_flow_tokens(code_b))


def _clean_similarity_baseline(scores: list[float]) -> float:
    """Estimate normal similarity from labeled clean pairs."""
    if not scores:
        return 0.0
    return max(0.0, min(0.95, float(median(scores))))


def _subtract_clean_baseline(score: float, baseline: float) -> float:
    """Treat the clean-pair baseline as zero while preserving above-baseline signal."""
    if baseline <= 0.0:
        return max(0.0, min(1.0, score))
    adjusted = (score - baseline) / max(0.01, 1.0 - baseline)
    return max(0.0, min(1.0, adjusted))


def _apply_structure_sensitivity_floor(
    score: float,
    ast_score: float,
    fingerprint_score: float,
    logic_flow: float,
    ngram_score: float = 0.0,
    winnowing_score: float = 0.0,
) -> float:
    """Preserve control-flow/reorder sensitivity when concrete structure agrees."""
    strong_lexical = fingerprint_score >= 0.80 and (
        ngram_score >= 0.70 or winnowing_score >= 0.56
    )
    medium_lexical = fingerprint_score >= 0.65 and (
        ngram_score >= 0.58 or winnowing_score >= 0.48
    )
    if ast_score >= 0.75 and strong_lexical and logic_flow >= 0.90:
        return max(score, 0.88)
    if ast_score >= 0.65 and medium_lexical and logic_flow >= 0.78:
        return max(score, 0.82)
    return score


def _bom_free(source: str) -> str:
    """Drop a leading UTF-8 byte-order mark, an encoding artefact rather than code."""
    return source.removeprefix("\ufeff")


def _without_bom(submissions: dict[str, str]) -> dict[str, str]:
    """Return ``submissions`` with any leading byte-order mark removed.

    Uploads are decoded as plain "utf-8", so files saved by Windows editors keep
    U+FEFF on their first line. A BOM on one side of a pair moved an innocent
    pair's score by about 0.07; removing it shifts no line numbers.
    """
    return {name: _bom_free(source) for name, source in submissions.items()}


class BatchDetectionService:
    """Process entire folders of student submissions."""

    def __init__(
        self,
        threshold: float = 0.5,
        weights: dict[str, float] | None = None,
        starter_sources: list[str] | None = None,
        infer_common_code: bool = False,
        min_evidence_tokens: int = 0,
    ):
        """
        Args:
            infer_common_code: Also strip code that most of the cohort shares
                (see ``StarterCodeRemover.from_cohort``) before comparing.
            min_evidence_tokens: Cap a pair at the REVIEW score when either
                side has fewer code tokens than this (0 = off).

        Both are classroom policies, off by default so benchmark and training
        runs keep raw pair scores.
        """
        from src.backend.domain.decision import DecisionEngine
        from src.backend.engines.features.feature_extractor import FeatureExtractor
        from src.backend.engines.scoring.fusion_engine import FusionEngine
        from src.backend.engines.scoring.learned_fusion import LearnedFusionScorer

        self.extractor = FeatureExtractor()
        self.fusion = FusionEngine(weights=weights)
        self.decision = DecisionEngine(threshold)
        self.threshold = threshold
        self.weights = weights
        self.learned_scorer = LearnedFusionScorer()
        # BOM-free like the submissions, or a starter file saved with a BOM keeps
        # its first line from being recognised in the students' copies.
        self.starter_sources = [_bom_free(source) for source in starter_sources or []]
        self.infer_common_code = infer_common_code
        self.min_evidence_tokens = min_evidence_tokens
        self.starter_remover = None
        # Pairs the last ``compare_all_pairs`` could not score; see ``_record_failed_pair``.
        self.last_failed_pairs: list[dict[str, str]] = []
        if self.starter_sources:
            from src.backend.engines.mvp.starter_code import StarterCodeRemover

            self.starter_remover = StarterCodeRemover(self.starter_sources)

    def _learned_available(self) -> bool:
        """True when a trained learned-fusion artifact is loaded."""
        learned_scorer = getattr(self, "learned_scorer", None)
        return learned_scorer is not None and learned_scorer.available

    def _contributions(
        self, features: Any, logic_flow: float, fused: Any
    ) -> dict[str, float]:
        """What moved the score: the learned model's per-engine terms when it
        scored the pair, else the rule-based fusion's contributions."""
        if self._learned_available():
            terms = self.learned_scorer.contributions(
                _learned_inputs(features, logic_flow)
            )
            return {name: round(value, 6) for name, value in terms.items()}
        return dict(fused.contributions)

    def _primary_score(
        self,
        features: Any,
        logic_flow: float,
        fused: Any,
        code_a: str | None = None,
        code_b: str | None = None,
    ) -> float:
        """Return the effective similarity score for a code pair."""
        return self._scored(features, logic_flow, fused, code_a, code_b)[0]

    def _scored(
        self,
        features: Any,
        logic_flow: float,
        fused: Any,
        code_a: str | None = None,
        code_b: str | None = None,
    ) -> tuple[float, str | None]:
        """The effective similarity score and, if it was held at review, why.

        Uses the learned fusion model's calibrated probability when a trained
        artifact is available; otherwise falls back to the rule-based
        ``FusedScore`` from ``FusionEngine`` unchanged.

        A pair where either side has no code once comments are stripped scores
        0.0: the token-overlap features all report 1.0 for two empty inputs,
        which the learned model turned into a ~0.97 "critical" match.
        """
        if (
            code_a is not None
            and code_b is not None
            and (
                not _strip_comments(code_a).strip()
                or not _strip_comments(code_b).strip()
            )
        ):
            return 0.0, None
        learned_scorer = getattr(self, "learned_scorer", None)
        if learned_scorer is not None and learned_scorer.available:
            learned = learned_scorer.score(_learned_inputs(features, logic_flow))
            base = (
                learned if fused.final_score < 0.999 else 1.0
            )  # keep exact-match override
        else:
            base = fused.final_score
        score = _apply_structure_sensitivity_floor(
            base,
            features.ast,
            features.fingerprint,
            logic_flow,
            features.ngram,
            features.winnowing,
        )
        from src.backend.engines.scoring.fusion_engine import (
            STARTER_OVERLAP_CAP,
            FusionEngine,
        )

        # The rule engine never auto-escalates overlap that is mostly starter or
        # boilerplate code (it returns REVIEW at 0.5), but the learned score and
        # the structure floor replaced that, so untouched starter files scored
        # as critical matches.
        hold = None
        if FusionEngine._shared_region_overlap(features) >= STARTER_OVERLAP_CAP:
            hold = "shared_code"
        # A few lines of code are too little evidence for a high-priority match:
        # ``x = 1`` and ``y = 2`` normalise to the same tokens and scored 1.0. Keep
        # such pairs visible for review, but never above it.
        min_tokens = getattr(self, "min_evidence_tokens", 0)
        if (
            min_tokens
            and code_a is not None
            and code_b is not None
            and min(_code_token_count(code_a), _code_token_count(code_b)) < min_tokens
        ):
            hold = "short_files"
        if hold and score > STARTER_REVIEW_CEILING:
            return STARTER_REVIEW_CEILING, hold
        return score, None

    def ingest_folder(self, folder: Path) -> dict[str, str]:
        """Read all code files from a folder.

        Returns: {"filename.py": "code content", ...}
        """
        submissions = {}
        ext_map = {
            ".py": "python",
            ".java": "java",
            ".c": "c",
            ".cpp": "cpp",
            ".js": "javascript",
            ".ts": "typescript",
            ".go": "go",
        }
        for ext in ext_map:
            for f in folder.rglob(f"*{ext}"):
                try:
                    content = f.read_text(encoding="utf-8")
                    if self.starter_remover:
                        content = self.starter_remover.remove(content).filtered_source
                    submissions[f.name] = content
                except UnicodeDecodeError as exc:
                    logger.warning("Skipping file %s: encoding error: %s", f.name, exc)
                except OSError as exc:
                    logger.warning("Skipping file %s: I/O error: %s", f.name, exc)
                except Exception as exc:
                    logger.warning(
                        "Skipping file %s: unexpected error: %s", f.name, exc
                    )
        return submissions

    def compare_all_pairs(
        self,
        submissions: dict[str, str],
        progress_callback: Callable[[int, int, str, str], None] | None = None,
        use_parallel: bool = True,
        max_workers: int | None = None,
        pairs: Iterable[tuple[str, str]] | None = None,
        cohort: Iterable[str] | None = None,
    ) -> list[ComparisonResult]:
        """Compare all pairs of submissions and return ranked results.

        Args:
            submissions: Mapping of submission name to source code.
            progress_callback: Optional ``callback(completed, total, file_a,
                file_b)`` invoked after every pair finishes so callers can
                report real progress during long class-wide comparisons.
            use_parallel: Enable parallel execution (3-5x speedup). Default True.
            max_workers: Max thread pool workers. Default: min(8, CPU count).
            pairs: Compare only these pairs (default: every pair).
            cohort: Sources to infer shared class code from (default: all
                ``submissions``), e.g. only the current class when
                ``submissions`` also holds earlier terms' work.

        Performance:
            - Sequential: ~2-5s per pair
            - Parallel (8 workers): ~0.4-1s per pair (3-5x faster)
            - Recommended for >10 submissions (>45 pairs)
        """
        submissions = _without_bom(submissions)
        self.last_failed_pairs = []
        if cohort is not None:
            cohort = [_bom_free(source) for source in cohort]

        language = _class_language(submissions)
        if self.infer_common_code:
            from src.backend.engines.mvp.starter_code import StarterCodeRemover

            self.starter_remover = StarterCodeRemover.from_cohort(
                submissions.values() if cohort is None else cohort,
                self.starter_sources,
                language,
            )
        elif self.starter_sources and language != "python":
            from src.backend.engines.mvp.starter_code import StarterCodeRemover

            self.starter_remover = StarterCodeRemover(self.starter_sources, language)
        # Sorted, not upload order: a few features (coverage, ast) depend on which
        # file comes first, so the same pair could score differently on re-upload.
        if pairs is None:
            files = sorted(submissions)
            pairs_to_compare = [
                (fa, fb) for i, fa in enumerate(files) for fb in files[i + 1 :]
            ]
        else:
            pairs_to_compare = sorted({tuple(sorted(pair)) for pair in pairs})
        total_pairs = len(pairs_to_compare)

        # Use parallel execution for larger jobs (>10 pairs)
        if use_parallel and total_pairs > 10:
            return self._compare_pairs_parallel(
                submissions, pairs_to_compare, progress_callback, max_workers
            )
        else:
            # Sequential for small jobs (lower overhead)
            return self._compare_pairs_sequential(
                submissions, pairs_to_compare, progress_callback
            )

    def _compare_pairs_sequential(
        self,
        submissions: dict[str, str],
        pairs: list[tuple[str, str]],
        progress_callback: Callable[[int, int, str, str], None] | None = None,
    ) -> list[ComparisonResult]:
        """Sequential pair comparison (original logic)."""
        from src.backend.engines.similarity.code_matching import CodeHighlighter

        results = []
        highlighter = CodeHighlighter(min_match_length=4)
        total_pairs = len(pairs)
        completed_pairs = 0

        for fa, fb in pairs:
            result = self._compare_single_pair(submissions, fa, fb, highlighter)
            results.append(result)
            completed_pairs += 1

            if progress_callback is not None:
                try:
                    progress_callback(completed_pairs, total_pairs, fa, fb)
                except Exception:
                    logger.warning(
                        "Progress callback failed for pair %s / %s",
                        fa,
                        fb,
                        exc_info=True,
                    )

        results.sort(key=_ranking_key)
        return results

    def _compare_pairs_parallel(
        self,
        submissions: dict[str, str],
        pairs: list[tuple[str, str]],
        progress_callback: Callable[[int, int, str, str], None] | None = None,
        max_workers: int | None = None,
    ) -> list[ComparisonResult]:
        """Parallel pair comparison using ThreadPoolExecutor.

        Achieves 3-5x speedup by comparing multiple pairs concurrently.
        Thread-safe: each pair gets its own CodeHighlighter instance.
        """
        import os
        import threading
        from concurrent.futures import ThreadPoolExecutor, as_completed

        from src.backend.engines.similarity.code_matching import CodeHighlighter

        # Auto-configure workers: min(8, CPU count) for balanced throughput
        if max_workers is None:
            cpu_count = os.cpu_count() or 4
            max_workers = min(8, cpu_count)

        total_pairs = len(pairs)
        completed_pairs = 0
        progress_lock = threading.Lock()
        results = []

        def compare_with_progress(pair_tuple):
            nonlocal completed_pairs
            fa, fb = pair_tuple
            # Each thread gets its own highlighter (thread-safe)
            highlighter = CodeHighlighter(min_match_length=4)
            result = self._compare_single_pair(submissions, fa, fb, highlighter)

            # Thread-safe progress tracking
            with progress_lock:
                completed_pairs += 1
                current = completed_pairs

            if progress_callback is not None:
                try:
                    progress_callback(current, total_pairs, fa, fb)
                except Exception:
                    logger.warning(
                        "Progress callback failed for pair %s / %s",
                        fa,
                        fb,
                        exc_info=True,
                    )

            return result

        logger.info(
            f"Parallel comparison: {total_pairs} pairs with {max_workers} workers"
        )

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Submit all pairs
            # Each worker runs in a copy of this context, so it reads the job's
            # workspace settings (embedding runtime, keys), not the server's.
            futures = {
                executor.submit(
                    contextvars.copy_context().run, compare_with_progress, pair
                ): pair
                for pair in pairs
            }

            # Collect results as they complete
            for future in as_completed(futures):
                try:
                    result = future.result()
                    results.append(result)
                except Exception:
                    self._record_failed_pair(*futures[future])

        # Sort by score descending
        results.sort(key=_ranking_key)
        logger.info(f"Parallel comparison complete: {len(results)} results")
        return results

    def _record_failed_pair(self, file_a: str, file_b: str) -> None:
        """Log a pair that raised, and keep it for the report instead of dropping it.

        The parallel path logged the error and went on, so the pair vanished from
        the results and the summary said "14 pairs" for a 15-pair class with no
        sign that one was never scored. The professor-facing entry carries only a
        generic reason and an ID that matches the server log line.

        Args:
            file_a: First submission of the pair.
            file_b: Second submission of the pair.
        """
        error_id = uuid.uuid4().hex[:12]
        logger.error(
            "Pair comparison failed for %s / %s (error_id=%s)",
            file_a,
            file_b,
            error_id,
            exc_info=True,
        )
        self.last_failed_pairs.append(
            {
                "file_a": file_a,
                "file_b": file_b,
                "reason": "This pair could not be compared.",
                "error_id": error_id,
            }
        )

    def _without_shared_code(
        self, code_a: str, code_b: str
    ) -> tuple[str, str, "AlignmentSources | None"]:
        """Delete starter and class-shared lines, keeping what function alignment needs.

        Returns both files with those lines deleted, plus the originals and the deleted
        line numbers (None when nothing was removed), so function alignment can mask the
        lines instead of losing the functions a deleted header opened.
        """
        from src.backend.engines.features.feature_extractor import AlignmentSources

        starter_remover = getattr(self, "starter_remover", None)
        if not starter_remover:
            return code_a, code_b, None
        removed_a = starter_remover.remove(code_a)
        removed_b = starter_remover.remove(code_b)
        sources = None
        if removed_a.removed_lines or removed_b.removed_lines:
            sources = AlignmentSources(
                original_a=code_a,
                original_b=code_b,
                removed_a=frozenset(removed_a.removed_lines),
                removed_b=frozenset(removed_b.removed_lines),
                kept_a=removed_a.kept_lines,
                kept_b=removed_b.kept_lines,
            )
        return removed_a.filtered_source, removed_b.filtered_source, sources

    def _compare_single_pair(
        self,
        submissions: dict[str, str],
        fa: str,
        fb: str,
        highlighter,
    ) -> ComparisonResult:
        """Compare a single pair of submissions.

        Handles large files via chunking when necessary.
        Extracted for reuse in both sequential and parallel modes.
        """
        from src.backend.infrastructure.code_chunker import should_chunk

        ca, cb, alignment_sources = self._without_shared_code(
            submissions[fa], submissions[fb]
        )

        # Check if either file needs chunking (>10k lines)
        needs_chunking = should_chunk(ca, threshold=10000) or should_chunk(
            cb, threshold=10000
        )

        if needs_chunking:
            logger.info(f"Large files in pair {fa}/{fb}, using chunking strategy")
            return self._compare_chunked_pair(ca, cb, fa, fb, highlighter)

        # Standard comparison for normal-sized files
        features = self.extractor.extract(
            ca, cb, filename_a=fa, filename_b=fb, alignment_sources=alignment_sources
        )
        logic_flow = _logic_flow_similarity(ca, cb)
        fused = self.fusion.fuse(features, logic_flow=logic_flow)
        final_score, review_hold = self._scored(features, logic_flow, fused, ca, cb)

        # Compute matching blocks for highlighting. They are found on the files
        # without starter lines but reported on the files as uploaded: report.json
        # paired the original text with the shorter file's line numbers, so every
        # highlight below a removed handout block landed on the wrong lines.
        kept_a = alignment_sources.kept_a if alignment_sources else ()
        kept_b = alignment_sources.kept_b if alignment_sources else ()
        match_result = highlighter.find_matching_segments(ca, cb, fa, fb)
        matching_blocks = [
            {
                "file_a": fa,
                "file_b": fb,
                "lines_a": _original_line_span(seg.start_line_a, seg.end_line_a, kept_a),
                "lines_b": _original_line_span(seg.start_line_b, seg.end_line_b, kept_b),
                "similarity": seg.similarity,
                "clone_type": seg.clone_type.value if seg.clone_type else None,
            }
            for seg in match_result.segments
        ]
        if alignment_sources is not None:
            ca, cb = alignment_sources.original_a, alignment_sources.original_b

        feature_payload: dict[str, float] = {
            **_learned_inputs(features, logic_flow),
            "fused_score": fused.final_score,
            "raw_score": final_score,
        }
        if self._learned_available():
            feature_payload["learned_score"] = round(float(final_score), 6)

        return ComparisonResult(
            file_a=fa,
            file_b=fb,
            score=final_score,
            risk_level=_risk_level(final_score),
            features={k: v for k, v in feature_payload.items() if v is not None},
            contributions=self._contributions(features, logic_flow, fused),
            matching_blocks=matching_blocks,
            code_a=ca,
            code_b=cb,
            review_hold=review_hold,
        )

    def compare_pairs(
        self,
        submissions: dict[str, str],
        pairs: list[dict[str, Any]],
        progress_callback: Callable[[int, int, str, str], None] | None = None,
    ) -> list[ComparisonResult]:
        """Compare an explicit set of labeled benchmark pairs.

        Args:
            submissions: Mapping of submission name to source code.
            pairs: Benchmarked pairs, each with ``file_a``/``file_b`` and label.
            progress_callback: Optional ``callback(completed, total, file_a,
                file_b)`` invoked after every pair finishes. Extraction is a
                single blocking call, so without this a long benchmark run
                reports nothing until it is done.
        """
        from src.backend.engines.similarity.code_matching import CodeHighlighter

        highlighter = CodeHighlighter(min_match_length=4)
        submissions = _without_bom(submissions)
        scored_pairs = []
        total_pairs = len(pairs)
        completed_pairs = 0
        for pair in pairs:
            fa = str(pair.get("file_a", ""))
            fb = str(pair.get("file_b", ""))
            if fa not in submissions or fb not in submissions:
                logger.warning(
                    "Skipping benchmark pair with missing files: %s / %s", fa, fb
                )
                continue

            ca, cb, alignment_sources = self._without_shared_code(
                submissions[fa], submissions[fb]
            )
            features = self.extractor.extract(
                ca, cb, filename_a=fa, filename_b=fb, alignment_sources=alignment_sources
            )
            logic_flow = _logic_flow_similarity(ca, cb)
            fused = self.fusion.fuse(features, logic_flow=logic_flow)
            raw_score = self._primary_score(features, logic_flow, fused, ca, cb)

            # Compute matching blocks
            match_result = highlighter.find_matching_segments(ca, cb, fa, fb)
            matching_blocks = [
                {
                    "file_a": fa,
                    "file_b": fb,
                    "lines_a": f"{seg.start_line_a}-{seg.end_line_a}",
                    "lines_b": f"{seg.start_line_b}-{seg.end_line_b}",
                    "similarity": seg.similarity,
                    "clone_type": seg.clone_type.value if seg.clone_type else None,
                }
                for seg in match_result.segments
            ]

            scored_pairs.append(
                {
                    "file_a": fa,
                    "file_b": fb,
                    "label": int(
                        pair.get("label", pair.get("ground_truth_label", 0)) or 0
                    ),
                    "fused_score": fused.final_score,
                    "raw_score": raw_score,
                    "logic_flow": logic_flow,
                    "features": features,
                    "contributions": self._contributions(features, logic_flow, fused),
                    "matching_blocks": matching_blocks,
                    "code_a": ca,
                    "code_b": cb,
                }
            )
            completed_pairs += 1
            if progress_callback is not None:
                try:
                    progress_callback(completed_pairs, total_pairs, fa, fb)
                except Exception as exc:  # pragma: no cover - reporting only
                    logger.debug("Progress callback failed: %s", exc)

        clean_baseline = _clean_similarity_baseline(
            [item["raw_score"] for item in scored_pairs if item["label"] < 2]
        )
        results = []
        for item in scored_pairs:
            features = item["features"]
            fused_score = item["fused_score"]
            raw_score = item["raw_score"]
            baseline_adjusted_score = _subtract_clean_baseline(
                raw_score, clean_baseline
            )
            feature_payload = {
                **_learned_inputs(features, item["logic_flow"]),
                "fused_score": fused_score,
                "raw_score": raw_score,
                "clean_baseline": clean_baseline,
                "baseline_adjusted_score": baseline_adjusted_score,
            }
            if self._learned_available():
                feature_payload["learned_score"] = round(float(raw_score), 6)
            results.append(
                ComparisonResult(
                    file_a=item["file_a"],
                    file_b=item["file_b"],
                    score=raw_score,
                    risk_level=_risk_level(raw_score),
                    features={
                        k: v for k, v in feature_payload.items() if v is not None
                    },
                    contributions=item["contributions"],
                    matching_blocks=item.get("matching_blocks", []),
                    code_a=item.get("code_a"),
                    code_b=item.get("code_b"),
                )
            )

        results.sort(key=_ranking_key)
        return results

    def generate_report(self, results: list[ComparisonResult]) -> dict[str, Any]:
        """Generate basic report with suspicious pairs above threshold."""
        suspicious = [r for r in results if r.score >= self.threshold]
        total = len(results)
        failed = list(getattr(self, "last_failed_pairs", []))

        return {
            "summary": {
                "total_pairs": total,
                "suspicious_pairs": len(suspicious),
                # Pairs that raised and have no score; not counted in total_pairs.
                "failed_pairs": len(failed),
                "threshold": self.threshold,
                # Distinct lines treated as shared by most of the class and
                # left out of every comparison (0 when inference was off).
                "common_code_lines": getattr(
                    self.starter_remover, "inferred_common_lines", 0
                ),
            },
            "suspicious": [
                {
                    "file_a": r.file_a,
                    "file_b": r.file_b,
                    "score": r.score,
                    "risk": r.risk_level,
                    "features": dict(r.features),
                }
                for r in suspicious
            ],
            "all_results": [
                {"file_a": r.file_a, "file_b": r.file_b, "score": r.score}
                for r in results
            ],
            "failed_pairs": failed,
        }

    def run_analysis(self, folder: Path, save_to: Path | None = None) -> dict[str, Any]:
        """Full pipeline: ingest -> compare -> report."""
        submissions = self.ingest_folder(folder)
        results = self.compare_all_pairs(submissions)
        report = self.generate_report(results)

        if save_to:
            save_to.parent.mkdir(parents=True, exist_ok=True)
            with open(save_to, "w") as f:
                json.dump(report, f, indent=2)

        return report

    def _compare_chunked_pair(
        self,
        code_a: str,
        code_b: str,
        filename_a: str,
        filename_b: str,
        highlighter,
    ) -> ComparisonResult:
        """Compare two files using chunking strategy for large files.

        Strategy:
        1. Chunk both files at semantic boundaries
        2. Compare corresponding chunks pairwise
        3. Aggregate results with weighted averaging
        4. Adjust matching blocks for original line numbers
        """
        from src.backend.infrastructure.code_chunker import (
            chunk_large_file,
            should_chunk,
        )

        # Determine language from filename
        language = "python"  # Default
        if filename_a.endswith(".java"):
            language = "java"
        elif filename_a.endswith((".js", ".jsx", ".ts", ".tsx")):
            language = "javascript"

        # Chunk files if needed
        if should_chunk(code_a):
            chunking_a = chunk_large_file(code_a, language, filename_a)
            logger.info(
                f"Chunked {filename_a}: {chunking_a.chunk_count} chunks "
                f"({chunking_a.original_size} lines)"
            )
        else:
            chunking_a = None

        if should_chunk(code_b):
            chunking_b = chunk_large_file(code_b, language, filename_b)
            logger.info(
                f"Chunked {filename_b}: {chunking_b.chunk_count} chunks "
                f"({chunking_b.original_size} lines)"
            )
        else:
            chunking_b = None

        # Compare chunks or full files
        chunk_comparisons = []

        if chunking_a and chunking_b:
            # Both chunked: compare aligned chunks, not the full cross product.
            # Pairing every chunk of A against every chunk of B costs O(n*m) full
            # engine sweeps (206 * 206 for a million-line submission) and was the
            # reason a large upload never finished. Chunks come from the same
            # source layout, so matching them positionally keeps the comparison
            # meaningful while costing O(max(n, m)).
            for chunk_a, chunk_b in _aligned_chunks(
                chunking_a.chunks, chunking_b.chunks
            ):
                result = self._compare_chunk_pair(
                    chunk_a.content,
                    chunk_b.content,
                    filename_a,
                    filename_b,
                    highlighter,
                )
                result["chunk_a_id"] = chunk_a.chunk_id
                result["chunk_b_id"] = chunk_b.chunk_id
                result["line_offset_a"] = chunk_a.start_line - 1
                result["line_offset_b"] = chunk_b.start_line - 1
                chunk_comparisons.append(result)
                if len(chunk_comparisons) >= MAX_CHUNK_COMPARISONS_PER_PAIR:
                    logger.warning(
                        "Chunk comparison cap (%d) reached for pair %s/%s; "
                        "remaining chunks were not compared",
                        MAX_CHUNK_COMPARISONS_PER_PAIR,
                        filename_a,
                        filename_b,
                    )
                    break

        elif chunking_a:
            # Only A chunked: compare each chunk against full B
            for chunk_a in chunking_a.chunks:
                result = self._compare_chunk_pair(
                    chunk_a.content, code_b, filename_a, filename_b, highlighter
                )
                result["chunk_a_id"] = chunk_a.chunk_id
                result["line_offset_a"] = chunk_a.start_line - 1
                chunk_comparisons.append(result)

        elif chunking_b:
            # Only B chunked: compare full A against each chunk
            for chunk_b in chunking_b.chunks:
                result = self._compare_chunk_pair(
                    code_a, chunk_b.content, filename_a, filename_b, highlighter
                )
                result["chunk_b_id"] = chunk_b.chunk_id
                result["line_offset_b"] = chunk_b.start_line - 1
                chunk_comparisons.append(result)

        # Aggregate results: take maximum similarity (worst case for plagiarism)
        strongest = max(chunk_comparisons, key=lambda r: r["score"])
        max_similarity = strongest["score"]

        # Weight by chunk size for feature aggregation
        total_weight = sum(r.get("weight", 1.0) for r in chunk_comparisons)
        aggregated_features = {}

        feature_keys = [
            "ast",
            "fingerprint",
            "embedding",
            "ngram",
            "winnowing",
            "logic_flow",
            "coverage",
            "structural_containment",
            "function_alignment",
        ]
        for key in feature_keys:
            values = [r.get(key, 0) for r in chunk_comparisons if key in r]
            if values:
                weights = [r.get("weight", 1.0) for r in chunk_comparisons if key in r]
                aggregated_features[key] = sum(
                    v * w for v, w in zip(values, weights)
                ) / sum(weights)

        # Collect all matching blocks (adjust line numbers)
        all_matching_blocks = []
        for result in chunk_comparisons:
            offset_a = result.get("line_offset_a", 0)
            offset_b = result.get("line_offset_b", 0)
            for block in result.get("matching_blocks", []):
                # Adjust line numbers to original file coordinates
                adjusted_block = block.copy()
                if "-" in str(block.get("lines_a", "")):
                    start, end = map(int, str(block["lines_a"]).split("-"))
                    adjusted_block["lines_a"] = f"{start + offset_a}-{end + offset_a}"
                if "-" in str(block.get("lines_b", "")):
                    start, end = map(int, str(block["lines_b"]).split("-"))
                    adjusted_block["lines_b"] = f"{start + offset_b}-{end + offset_b}"
                all_matching_blocks.append(adjusted_block)

        return ComparisonResult(
            file_a=filename_a,
            file_b=filename_b,
            score=max_similarity,
            risk_level=_risk_level(max_similarity),
            features={
                **aggregated_features,
                "chunked": True,
                "chunk_count_a": chunking_a.chunk_count if chunking_a else 1,
                "chunk_count_b": chunking_b.chunk_count if chunking_b else 1,
            },
            # The score is the strongest chunk's, so its terms are what explain it.
            contributions=dict(strongest.get("contributions", {})),
            matching_blocks=all_matching_blocks[:100],  # Limit to top 100 blocks
            code_a=code_a,
            code_b=code_b,
        )

    def _compare_chunk_pair(
        self,
        chunk_a: str,
        chunk_b: str,
        filename_a: str,
        filename_b: str,
        highlighter,
    ) -> dict[str, Any]:
        """Compare two code chunks and return analysis dict."""
        features = self.extractor.extract(
            chunk_a, chunk_b, filename_a=filename_a, filename_b=filename_b
        )
        logic_flow = _logic_flow_similarity(chunk_a, chunk_b)
        fused = self.fusion.fuse(features, logic_flow=logic_flow)
        final_score = self._primary_score(features, logic_flow, fused, chunk_a, chunk_b)

        # Compute matching blocks
        match_result = highlighter.find_matching_segments(
            chunk_a, chunk_b, filename_a, filename_b
        )
        matching_blocks = [
            {
                "file_a": filename_a,
                "file_b": filename_b,
                "lines_a": f"{seg.start_line_a}-{seg.end_line_a}",
                "lines_b": f"{seg.start_line_b}-{seg.end_line_b}",
                "similarity": seg.similarity,
                "clone_type": seg.clone_type.value if seg.clone_type else None,
            }
            for seg in match_result.segments
        ]

        return {
            "score": final_score,
            **_learned_inputs(features, logic_flow),
            "contributions": self._contributions(features, logic_flow, fused),
            "matching_blocks": matching_blocks,
            "weight": len(chunk_a.split("\n")),  # Weight by chunk size
        }
