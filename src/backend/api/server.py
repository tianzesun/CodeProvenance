"""IntegrityDesk Backend API Server"""

# LOAD ENVIRONMENT FIRST BEFORE ANY OTHER IMPORTS
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env.local")


import sys
from pathlib import Path

project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root))

import csv
import functools
import hashlib
import importlib.util
import json
import logging
import math
import os
import re
import secrets
import shutil
import subprocess
import time
import uuid
import zipfile
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path as PathLib
from typing import Any
from urllib.parse import urlparse

import numpy as np
from fastapi import (
    BackgroundTasks,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
)
from jose import JWTError, jwt
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from src.backend.api.middleware.auth import (
    AuthMiddleware,
    api_key_manager,
    setup_default_keys,
)
from src.backend.api.middleware.request_id import RequestIdMiddleware
from src.backend.api.routes import auth, cases, users
from src.backend.application.services import previous_term
from src.backend.application.services.batch_detection_service import (
    MIN_EVIDENCE_TOKENS,
    BatchDetectionService,
    ComparisonResult,
    _risk_level,
)
from src.backend.config.settings import (
    DEFAULT_ENGINE_WEIGHTS,
    settings,
    workspace_overrides,
)
from src.backend.infrastructure import secret_box
from src.backend.infrastructure.security import (
    hash_password as _hash_password,
)
from src.backend.infrastructure.security import (
    validate_password_strength as _validate_password_strength,
)
from src.backend.infrastructure.security import (
    verify_and_upgrade_password as _verify_and_upgrade_password,
)
from src.backend.infrastructure.security import (
    verify_password as _verify_password,
)

os.environ.setdefault("DATABASE_URL", settings.DATABASE_URL)
if settings.MOSS_USER_ID:
    os.environ.setdefault("MOSS_USER_ID", settings.MOSS_USER_ID)
from src.backend.application.services import academic_access, sharing
from src.backend.application.services.similarity_cohort import (
    COHORT_DISCLOSURE,
    CohortContext,
    annotate_results,
)
from src.backend.engines.similarity.fp_baseline import similarity_bands_payload
from src.backend.engines.similarity.structural_containment import language_for_filename
from src.backend.config.database import SessionLocal
from src.backend.infrastructure.institution_membership import (
    DEFAULT_INSTITUTION_NAME,
    email_domain,
    parse_domains,
)
from src.backend.infrastructure.professional_report_generator import ReportGenerator
from src.backend.infrastructure.reporting.evidence_pdf_exporter import (
    _minimal_pdf_bytes,
)
from src.backend.models.database import (
    AIDetectionResult,
    Assignment,
    Course,
    CourseInstructor,
    Enrollment,
    Job,
    Organization,
    Report,
    SimilarityResult,
    Submission,
    Tenant,
    User,
    VivaOutcome,
    WeightAudit,
)
from src.backend.workers.dispatch import dispatch_analysis

logging.basicConfig(level=logging.INFO)
# Font subsetting for PDF reports logged every font table it touched (hundreds
# of lines per report), burying real errors; keep its warnings only. The child
# loggers are set because WeasyPrint switches "fontTools" itself to DEBUG while
# it subsets, and those records still propagate to the root handler.
for _font_logger in ("fontTools.subset", "fontTools.ttLib"):
    logging.getLogger(_font_logger).setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="IntegrityDesk API",
    docs_url="/docs" if settings.EXPOSE_API_DOCS else None,
    redoc_url="/redoc" if settings.EXPOSE_API_DOCS else None,
    openapi_url="/openapi.json" if settings.EXPOSE_API_DOCS else None,
)

frontend_origin_candidates = {settings.FRONTEND_URL.rstrip("/")}
parsed_frontend_url = urlparse(settings.FRONTEND_URL)
if parsed_frontend_url.hostname == "localhost":
    frontend_origin_candidates.add(
        settings.FRONTEND_URL.replace("localhost", "127.0.0.1", 1).rstrip("/")
    )
elif parsed_frontend_url.hostname == "127.0.0.1":
    frontend_origin_candidates.add(
        settings.FRONTEND_URL.replace("127.0.0.1", "localhost", 1).rstrip("/")
    )

# NOTE: CORSMiddleware and RequestIdMiddleware are installed at the BOTTOM of this
# module (see _install_outer_middleware). Starlette puts the middleware added LAST
# outermost, and ``@app.middleware("http")`` below is registered while this module
# loads, so adding them here made the auth layers wrap CORS: every 401/403/429 they
# produced left without CORS headers (the browser reports a CORS failure instead of
# the real error) and without an X-Request-ID.

# Endpoints that are reachable without a session cookie or API key. Keep this
# list deliberately small: every entry is a public surface.
PUBLIC_PATHS = frozenset(
    {
        "/",
        "/health",
        "/api/auth/status",
        "/api/auth/login",
        "/api/auth/bootstrap-admin",
        "/api/auth/forgot-password",
        "/api/auth/reset-password",
        # Self-registration: no session exists yet when these run, and the
        # account only activates through the link emailed to the address.
        "/api/auth/register",
        "/api/auth/verify-email",
        # Guest demo login. The endpoint itself is public; everything a guest
        # then does still goes through the authenticated middleware with the
        # short-lived cookie it returns.
        "/api/auth/guest",
    }
)

# Writes a guest demo session may make: the two demo flows themselves (the
# similarity check and the AI code review), plus its own session lifecycle.
# Every other method is rejected for guests, so no review, setting, course or
# case can ever be persisted on their behalf. Exact paths only: /api/ai-detect
# is exempt, while its calibration/retraining siblings stay blocked.
GUEST_WRITE_EXEMPT_PATHS = frozenset(
    {
        "/api/upload",
        "/api/upload-zip",
        "/api/ai-detect",
        "/api/auth/guest",
        "/api/auth/refresh",
        "/api/auth/logout",
    }
)

#: Reply given to a guest session that tries to make a durable change. Shared
#: by the middleware write guard and the endpoint-level checks so the two can
#: never drift apart.
GUEST_WRITE_DENIED_DETAIL = "Guest sessions cannot save results. Sign in to continue."

# Compute-heavy endpoints (uploads, AI review, benchmarking). These require a
# dashboard session or an API key; deployments that intentionally want the old
# anonymous behaviour can re-enable it with ALLOW_ANONYMOUS_ANALYSIS.
ANALYSIS_PATHS = frozenset(
    {
        "/api/upload",
        "/api/upload-zip",
        "/api/ai-detect",
        "/api/benchmark",
        "/api/benchmark/stream",
        "/api/benchmark/start",
        "/api/benchmark/export-pdf",
        "/api/benchmark-tools",
        "/api/benchmark-datasets",
        "/api/error-analysis",
    }
)

AUTH_EXEMPT_PATHS = set(PUBLIC_PATHS)
if settings.EXPOSE_API_DOCS:
    AUTH_EXEMPT_PATHS.update({"/docs", "/redoc", "/openapi.json"})
if settings.ALLOW_ANONYMOUS_ANALYSIS:
    AUTH_EXEMPT_PATHS.update(ANALYSIS_PATHS)
# Setup default API keys for development. Only a digest of each key is stored, so a
# generated value cannot be shown again: set DEV_API_KEY to use a fixed dev key.
_dev_keys = setup_default_keys() or {}
for _key_name, _key_value in _dev_keys.items():
    logger.warning(
        "Development API key %r created (%s...). Set DEV_API_KEY to pin a known key.",
        _key_name,
        _key_value[:12],
    )

# Add auth middleware (after CORS so auth headers are available)
app.add_middleware(AuthMiddleware, excluded_paths=list(AUTH_EXEMPT_PATHS))

# Include cases and users routers
#
# NOTE: `academic.router` and `settings_router.router` already declare their own
# `prefix` ("/api" and "/api/settings"), so they are mounted WITHOUT an extra
# `prefix="/api"` below; doing that produced /api/api/... paths and those
# endpoints 404'd from the frontend (including /api/terms).
#
# They are mounted at the very bottom of this module (see _mount_secondary_
# routers) so that the canonical handlers defined in server.py keep precedence
# on the paths both definitions share.
app.include_router(auth.router, prefix="/api/auth")
app.include_router(cases.router, prefix="/api")
app.include_router(users.router, prefix="/api")

# Cache administration routes
from src.backend.api.routes import cache_admin

app.include_router(cache_admin.router)
# Public REST API (documented in docs/product/API_REFERENCE.md). Submissions
# are processed by the same background pipeline as the upload flow.
from src.backend.api.routes import analyze as analyze_router

app.include_router(analyze_router.router, prefix="/api")
from src.backend.api.routes import benchmark as benchmark_router

app.include_router(benchmark_router.router)
from src.backend.api.routes import reviews as reviews_router

app.include_router(reviews_router.router)

# Re-export benchmark route handlers so existing unit tests that import them
# directly from `server` (e.g. `server.get_benchmark_datasets()`) keep working.
from src.backend.api.routes.benchmark import (  # noqa: F401
    apply_benchmark_optimization,
    compute_real_fpr_on_clean_corpus,
    create_demo_dataset,
    delete_fpr_validation_run,
    download_benchmark_csv,
    download_benchmark_pdf,
    export_benchmark_pdf,
    get_benchmark_audit,
    get_benchmark_datasets,
    get_benchmark_history,
    get_benchmark_job_status,
    get_benchmark_presets,
    get_benchmark_tools,
    get_error_analysis,
    get_fpr_validation_run,
    get_tool_radar_data,
    list_fpr_validation_runs,
    run_benchmark,
    save_fpr_validation_run,
    start_benchmark_job,
    stream_benchmark,
)

REPORTS_DIR = project_root / "reports"
REPORTS_DIR.mkdir(parents=True, exist_ok=True)
BENCHMARK_RUNS_DIR = REPORTS_DIR / "benchmark_runs"
BENCHMARK_RUNS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR = project_root / "uploads"
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
TOOLS_DIR = project_root.parent / "tools"
ENV_SETTINGS_PATH = project_root / "backend" / ".env.local"
AUTH_COOKIE_NAME = "integritydesk_session"
AUTH_COOKIE_MAX_AGE_SECONDS = max(300, int(settings.AUTH_TOKEN_EXPIRE_MINUTES) * 60)
# "/dossier/" was missing: that route is outside the other prefixes, so the session
# middleware never authenticated it, request.state.user stayed empty and the owner of
# a job got a 404 for their own dossier PDF.
AUTH_PROTECTED_PREFIXES = ("/api/", "/report/", "/benchmark/", "/dossier/")

# In-memory progress tracking for benchmark jobs
import threading

# Short-lived cache for /api/jobs listings (keyed by user id) so repeated
# dashboard polls don't re-read every job report from disk.
_JOB_LIST_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_JOB_LIST_CACHE_TTL = 10.0  # seconds

BENCHMARK_PROGRESS: dict[str, list[str]] = {}

# Rate limiting for login attempts
LOGIN_ATTEMPTS: dict[str, list[datetime]] = defaultdict(list)
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SECONDS = 300  # 5 minutes
LOGIN_ATTEMPTS_LOCK = threading.Lock()
BENCHMARK_RESULTS: dict[str, Any] = {}
BENCHMARK_LOCK = threading.Lock()


def _append_progress(job_id: str, line: str) -> None:
    with BENCHMARK_LOCK:
        BENCHMARK_PROGRESS.setdefault(job_id, []).append(line)


REAL_BENCHMARK_TOOL_IDS = {
    "integritydesk",
    "dolos",
    "jplag",
    "moss",
    "nicad",
    "pmd",
    "sherlock",
}

TOOL_DIRECTORY_ALIASES = {
    "bplag": "bplag",
    "jplag": "jplag",
    "nicad": "nicad",
    "strange": "strange",
    "sherlock": "sherlock",
    "dolos": "dolos",
    "evalforge": "evalforge",
    "gptzero": "gptzero",
    "grammarly": "grammarly",
    "moss": "moss",
    "pmd": "pmd",
    "sim": "sim",
    "vendetect": "vendetect",
}

TOOL_DISPLAY_ORDER = [
    "integritydesk",
    "moss",
    "jplag",
    "dolos",
    "nicad",
    "pmd",
    "sherlock",
    "sim",
    "bplag",
    "strange",
    "vendetect",
    "gptzero",
    "grammarly",
    "evalforge",
]

BENCHMARK_TOOL_METADATA: dict[str, dict[str, Any]] = {
    "integritydesk": {
        "name": "IntegrityDesk",
        "desc": "Learned fusion of winnowing, token fingerprint, n-gram, AST, logic-flow, embedding and coverage signals, with optional web-source and AI-detection checks.",
        "color": "#0066cc",
        "gradient": "from-blue-500 to-blue-600",
        "bgLight": "bg-blue-50",
        "ring": "ring-blue-500",
        "engines": [
            "Winnowing",
            "Token",
            "AST",
            "Logic flow",
            "Embedding",
            "Web",
            "AI Detection",
        ],
        "source_type": "built-in",
    },
    "moss": {
        "name": "MOSS",
        "desc": "Tokenized code comparison with document fingerprinting via the winnowing algorithm.",
        "color": "#7c3aed",
        "gradient": "from-violet-500 to-violet-600",
        "bgLight": "bg-violet-50",
        "ring": "ring-violet-500",
        "engines": ["Token", "Winnowing"],
    },
    "jplag": {
        "name": "JPlag",
        "desc": "Syntax-aware token comparison over normalized language-specific token streams.",
        "color": "#059669",
        "gradient": "from-emerald-500 to-emerald-600",
        "bgLight": "bg-emerald-50",
        "ring": "ring-emerald-500",
        "engines": ["Token", "Syntax-Aware"],
    },
    "dolos": {
        "name": "Dolos",
        "desc": "Dodona Dolos CLI using real fingerprint-based plagiarism analysis.",
        "color": "#d97706",
        "gradient": "from-amber-500 to-amber-600",
        "bgLight": "bg-amber-50",
        "ring": "ring-amber-500",
        "engines": ["Token", "Winnowing", "Syntax-Aware"],
    },
    "nicad": {
        "name": "NiCad",
        "desc": "Near-miss clone detector using normalization and blind identifier renaming.",
        "color": "#e11d48",
        "gradient": "from-rose-500 to-rose-600",
        "bgLight": "bg-rose-50",
        "ring": "ring-rose-500",
        "engines": ["Normalization", "Near-Miss"],
    },
    "pmd": {
        "name": "PMD CPD",
        "desc": "PMD Copy/Paste Detector executed from the bundled CLI distribution.",
        "color": "#0f766e",
        "gradient": "from-teal-500 to-teal-600",
        "bgLight": "bg-teal-50",
        "ring": "ring-teal-500",
        "engines": ["Token"],
    },
    "sherlock": {
        "name": "Sherlock",
        "desc": "Text-signature style detector based on textual signatures and attribute-style comparisons.",
        "color": "#4f46e5",
        "gradient": "from-indigo-500 to-indigo-600",
        "bgLight": "bg-indigo-50",
        "ring": "ring-indigo-500",
        "engines": ["Text-Signature Style", "Text Similarity"],
    },
    "sim": {
        "name": "SIM",
        "desc": "Dick Grune's software similarity tester for common token and text segments.",
        "color": "#0891b2",
        "gradient": "from-cyan-500 to-cyan-600",
        "bgLight": "bg-cyan-50",
        "ring": "ring-cyan-500",
        "engines": ["Token", "Text Similarity"],
    },
    "bplag": {
        "name": "BPlag",
        "desc": "Installed under tools/ as an additional plagiarism detector, but not benchmark-wired yet.",
        "color": "#a21caf",
        "gradient": "from-fuchsia-500 to-fuchsia-600",
        "bgLight": "bg-fuchsia-50",
        "ring": "ring-fuchsia-500",
        "engines": ["Installed"],
    },
    "strange": {
        "name": "STRANGE",
        "desc": "Installed research detector bundle present in tools/, currently inventory-only in the UI.",
        "color": "#db2777",
        "gradient": "from-pink-500 to-pink-600",
        "bgLight": "bg-pink-50",
        "ring": "ring-pink-500",
        "engines": ["Installed"],
    },
    "vendetect": {
        "name": "VenDetect",
        "desc": "Installed auxiliary detection utility that is not yet runnable from the benchmark page.",
        "color": "#78716c",
        "gradient": "from-stone-500 to-stone-600",
        "bgLight": "bg-stone-50",
        "ring": "ring-stone-500",
        "engines": ["Installed"],
    },
    "gptzero": {
        "name": "GPTZero",
        "desc": "AI-generated text detector present in tools/, listed for inventory completeness only.",
        "color": "#334155",
        "gradient": "from-slate-600 to-slate-700",
        "bgLight": "bg-slate-50",
        "ring": "ring-slate-500",
        "engines": ["Installed"],
    },
    "grammarly": {
        "name": "Grammarly API",
        "desc": "Grammar and writing-analysis tooling present in tools/, not part of benchmark execution.",
        "color": "#65a30d",
        "gradient": "from-lime-500 to-lime-600",
        "bgLight": "bg-lime-50",
        "ring": "ring-lime-500",
        "engines": ["Installed"],
    },
    "evalforge": {
        "name": "EvalForge",
        "desc": "Evaluation framework assets stored in tools/, surfaced here as inventory rather than a runner.",
        "color": "#0284c7",
        "gradient": "from-sky-500 to-sky-600",
        "bgLight": "bg-sky-50",
        "ring": "ring-sky-500",
        "engines": ["Evaluation"],
    },
}

ENGINE_WEIGHT_LEGACY_MAP: dict[str, str] = {
    "fingerprint": "token",
    "semantic": "embedding",
    "unixcoder": "embedding",
    "structural": "gst",
    "string_tiling": "gst",
    "execution": "graph",
    "llm": "embedding",
}


def _normalize_engine_weights(raw: Any) -> dict[str, float]:
    normalized = {key: 0.0 for key in DEFAULT_ENGINE_WEIGHTS}
    seen = set()
    if not isinstance(raw, dict):
        return dict(DEFAULT_ENGINE_WEIGHTS)

    for key, value in raw.items():
        target = ENGINE_WEIGHT_LEGACY_MAP.get(str(key), str(key))
        if target not in normalized:
            continue
        try:
            normalized[target] += float(value)
            seen.add(target)
        except (TypeError, ValueError):
            continue

    if not seen:
        return dict(DEFAULT_ENGINE_WEIGHTS)

    for key, value in DEFAULT_ENGINE_WEIGHTS.items():
        if key not in seen:
            normalized[key] = value

    return normalized


_jobs: dict[str, dict[str, Any]] = {}
JOB_METADATA_FILENAME = "job.json"
REVIEW_STATUSES = {"unreviewed", "needs_review", "confirmed", "dismissed", "escalated"}
#: Why a pair is held at the review score (BatchDetectionService._scored).
REVIEW_HOLDS = {"short_files", "shared_code"}
VIVA_OUTCOMES = {
    "authorship_confirmed",
    "concerns_unresolved",
    "breach_identified",
    "inconclusive",
}
TRUTHY_VALUES = {"1", "true", "yes", "on"}
AI_MEDIUM_RISK_THRESHOLD = 0.4
AI_HIGH_RISK_THRESHOLD = 0.7

ALLOWED_EXTENSIONS = {
    ".py",
    ".java",
    ".c",
    ".cpp",
    ".cc",
    ".cxx",
    ".h",
    ".hpp",
    ".hh",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".go",
    ".rs",
    ".rb",
    ".php",
    ".cs",
    ".kt",
    ".swift",
    ".scala",
    ".r",
    ".m",
    ".sql",
    ".sh",
    ".bash",
    ".zsh",
    ".ps1",
    ".lua",
    ".pl",
    ".pm",
    ".ex",
    ".exs",
    ".dart",
    ".clj",
    ".hs",
    ".ml",
    ".fs",
    ".erl",
    ".vue",
    ".svelte",
}


def _is_code_file(filename: str) -> bool:
    return PathLib(filename).suffix.lower() in ALLOWED_EXTENSIONS


#: Archive suffixes inside an upload. They are not opened (a Canvas export can nest
#: each student's own zip), so the job names them instead of dropping them silently.
NESTED_ARCHIVE_EXTENSIONS = {".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar"}
#: How many skipped file names a job keeps; the count stays exact beyond it.
MAX_SKIPPED_FILES_LISTED = 100
#: Folder metadata macOS Finder and Windows Explorer write (lowercase). It is not
#: student work, so it is not named among the files that were not compared.
OS_METADATA_FILE_NAMES = {".ds_store", "thumbs.db", "desktop.ini"}


def _note_skipped_file(skipped: list[dict[str, str]] | None, name: str) -> None:
    """Record an uploaded file that will not be compared, and why.

    Args:
        skipped: The list to append to; None when the caller does not track them.
        name: The file's path inside the upload, as the professor named it.
    """
    if skipped is None:
        return
    # Backslashes too: PowerShell's Compress-Archive stores ``alice\.DS_Store``.
    if PathLib(name.replace("\\", "/")).name.lower() in OS_METADATA_FILE_NAMES:
        return
    display = "/".join(part for part in PathLib(name).parts if part not in {"", ".", "..", "/"})
    suffix = PathLib(name).suffix.lower()
    reason = "nested_archive" if suffix in NESTED_ARCHIVE_EXTENSIONS else "unsupported_type"
    skipped.append({"path": display or name, "reason": reason})


def _skipped_files_summary(skipped: list[dict[str, str]]) -> dict[str, Any] | None:
    """The job's record of skipped upload files: exact count, first names; None if none.

    Args:
        skipped: Entries from ``_note_skipped_file``.

    Returns:
        ``{"count": n, "files": [...]}`` with at most ``MAX_SKIPPED_FILES_LISTED``
        entries, or None when nothing was skipped.
    """
    if not skipped:
        return None
    return {"count": len(skipped), "files": skipped[:MAX_SKIPPED_FILES_LISTED]}


def _merge_skipped_files(
    summary: dict[str, Any] | None, skipped: list[dict[str, str]]
) -> dict[str, Any] | None:
    """Add entries to a job's skipped-file summary, keeping the count exact.

    Args:
        summary: The job's existing ``skipped_files`` value, or None.
        skipped: New entries from ``_note_skipped_file`` or ``_read_files_from_dir``.

    Returns:
        The combined summary, or None when there is still nothing skipped.
    """
    if not skipped:
        return summary
    listed = list((summary or {}).get("files") or [])
    count = int((summary or {}).get("count") or len(listed)) + len(skipped)
    return {"count": count, "files": (listed + skipped)[:MAX_SKIPPED_FILES_LISTED]}


def _check_submission_size(filename: str, content: bytes) -> str | None:
    """Validate one submission against the per-file upload limits.

    Enforces the limits that ``MAX_FILE_SIZE_MB`` / ``MAX_FILE_LINES`` describe.
    They were previously defined but never read on the upload path: only a
    hard-coded 10 MB byte check ran, which bounded *bytes* but not *work* — a
    million-line file of short statements fits in 9.4 MB and still drove the
    analysis pipeline for hours.

    Args:
        filename: Original client filename, used in the error message.
        content: Raw bytes of the uploaded file.

    Returns:
        An error message describing the violation, or ``None`` when the file
        is within both limits.
    """
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        return (
            f"File '{filename}' is {len(content) / 1024 / 1024:.1f} MB, which "
            f"exceeds the {settings.MAX_FILE_SIZE_MB} MB per-file limit."
        )

    # Lone carriage returns (old Mac line endings) are line breaks too, as
    # _decode_submission reads them; counting only "\n" let such a file of any
    # length through as one line.
    line_count = (
        content.count(b"\n")
        + content.count(b"\r")
        - content.count(b"\r\n")
        + (0 if content.endswith((b"\n", b"\r")) else 1)
    )
    if line_count > settings.MAX_FILE_LINES:
        return (
            f"File '{filename}' has {line_count:,} lines, which exceeds the "
            f"{settings.MAX_FILE_LINES:,} line per-file limit."
        )
    return None


def _check_submission_count(count: int) -> str | None:
    """Validate how many submissions a single upload carries.

    Args:
        count: Number of code files found in the upload.

    Returns:
        An error message when the upload exceeds ``MAX_FILES_PER_JOB``, else
        ``None``.
    """
    if count > settings.MAX_FILES_PER_JOB:
        return (
            f"Upload contains {count} code files, which exceeds the "
            f"{settings.MAX_FILES_PER_JOB} file per-upload limit."
        )
    return None


def _language_file_extension(language: str) -> str:
    return {
        "python": ".py",
        "java": ".java",
        "javascript": ".js",
        "cpp": ".cpp",
    }.get(language, f".{language}")


def _normalize_demo_filename(
    filename: str, language: str, plagiarized: bool = False
) -> str:
    path = PathLib(filename)
    suffix = path.suffix.lower()
    normalized_suffix = {
        ".python": ".py",
        ".javascript": ".js",
    }.get(suffix, suffix or _language_file_extension(language))
    base_name = path.stem or path.name
    if plagiarized:
        return f"{base_name}_plagiarized{normalized_suffix}"
    return f"{base_name}{normalized_suffix}"


def _infer_language_from_filename(filename: str) -> str:
    suffix = PathLib(filename).suffix.lower()
    language_map = {
        ".py": "python",
        ".js": "javascript",
        ".jsx": "javascript",
        ".ts": "typescript",
        ".tsx": "typescript",
        ".java": "java",
        ".c": "c",
        ".cpp": "cpp",
        ".cc": "cpp",
        ".cxx": "cpp",
        ".hpp": "cpp",
        ".hh": "cpp",
        ".h": "c",
        ".go": "go",
        ".rs": "rust",
        ".rb": "ruby",
        ".php": "php",
        ".cs": "csharp",
        ".kt": "kotlin",
        ".swift": "swift",
        ".scala": "scala",
        ".r": "r",
        ".sql": "sql",
        ".sh": "shell",
        ".bash": "shell",
        ".zsh": "shell",
        ".ps1": "powershell",
        ".lua": "lua",
        ".pl": "perl",
        ".pm": "perl",
        ".ex": "elixir",
        ".exs": "elixir",
        ".dart": "dart",
        ".clj": "clojure",
        ".hs": "haskell",
        ".ml": "ocaml",
        ".fs": "fsharp",
        ".erl": "erlang",
        ".vue": "vue",
        ".svelte": "svelte",
    }
    # Unmapped (e.g. ".m": MATLAB or Objective-C) is "unknown", not "python":
    # Python-only analysis was applied to it and the web scan searched only
    # Python repositories for its source.
    return language_map.get(suffix, "unknown")


def _infer_pmd_language_from_filename(filename: str) -> str:
    language = _infer_language_from_filename(filename)
    pmd_language_map = {
        "javascript": "ecmascript",
        "typescript": "typescript",
        "csharp": "cs",
    }
    return pmd_language_map.get(language, language)


def _read_json_file(path: PathLib) -> dict[str, Any]:
    """Read a JSON file and return a dictionary."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning(f"Error reading JSON file {path}: {exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _load_dataset_metadata(dataset_root: PathLib) -> dict[str, Any]:
    """Load optional dataset metadata from a dataset root."""
    if dataset_root.name in BUILTIN_PAIR_DATASET_IDS:
        metadata = _load_builtin_pair_dataset_metadata(dataset_root.name)
        if metadata:
            return metadata
    metadata_path = dataset_root / "metadata.json"
    if not metadata_path.exists():
        return _load_builtin_pair_dataset_metadata(dataset_root.name)
    return _read_json_file(metadata_path)


def _builtin_pair_dataset_path(dataset_id: str) -> PathLib:
    """Return the tracked fixture path for a built-in pair-labeled dataset."""
    return BUILTIN_PAIR_DATASET_DIR / f"{dataset_id}.json"


def _load_builtin_pair_dataset_payload(dataset_id: str) -> dict[str, Any]:
    """Load a tracked pair-labeled benchmark fixture."""
    if dataset_id not in BUILTIN_PAIR_DATASET_IDS:
        return {}
    fixture_path = _builtin_pair_dataset_path(dataset_id)
    if not fixture_path.exists():
        return {}
    return _read_json_file(fixture_path)


def _load_builtin_pair_dataset_metadata(dataset_id: str) -> dict[str, Any]:
    """Load display metadata from a tracked pair-labeled benchmark fixture."""
    payload = _load_builtin_pair_dataset_payload(dataset_id)
    metadata = payload.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _normalize_submission_name(path: PathLib, root_dir: PathLib) -> str:
    """Create a stable, collision-resistant submission name within a dataset root."""
    try:
        relative_path = path.relative_to(root_dir)
    except ValueError:
        relative_path = PathLib(path.name)
    return "__".join(relative_path.parts)


def _infer_language_from_code(code: str, fallback: str = "python") -> str:
    """Infer a likely language from code content when metadata is missing."""
    sample = code[:2000]
    if not sample.strip():
        return fallback

    if (
        "import java." in sample
        or "System.out." in sample
        or re.search(r"\b(public|private|protected)\s+(class|static|void)\b", sample)
    ):
        return "java"
    if (
        "#include" in sample
        or re.search(r"\bprintf\s*\(", sample)
        or re.search(r"\bscanf\s*\(", sample)
    ):
        return "c"
    if re.search(r"^\s*def\s+\w+\s*\(", sample, re.MULTILINE):
        return "python"
    if "console.log" in sample or re.search(r"\bfunction\b|\=\>", sample):
        return "javascript"

    return fallback


def _dataset_default_language(dataset_id: str) -> str:
    """Return the default language for a known benchmark dataset."""
    return {
        "poj104": "mixed",
        "poolc_600k_python": "python",
        "codesearchnet": "mixed",
        "codexglue_clone": "java",
        "codexglue_defect": "c",
        "CodeSimilarityDataset": "python",
        "bigclonebench": "java",
        "conplag": "java",
        "conplag_classroom_java": "java",
        "google_codejam": "python",
        "human_eval": "python",
        "mbpp": "python",
        "kaggle_student_code": "python",
        "synthetic": "python",
        "xiangtan": "java",
        "clough_stevenson_style": "python",
    }.get(dataset_id, "mixed")


def _resolve_benchmark_dataset_dir(dataset_id: str) -> PathLib | None:
    """Resolve the on-disk directory for a benchmark dataset."""
    dataset_root = _resolve_benchmark_dataset_root(dataset_id)
    if not dataset_root.exists():
        return None

    for candidate in (
        dataset_root / "huggingface" / "train",
        dataset_root / "huggingface" / "test",
        dataset_root / "huggingface" / "validation",
        dataset_root / "submissions",
        dataset_root,
    ):
        if candidate.exists():
            return candidate

    return dataset_root


def _dataset_snippets_per_row(dataset_info: dict[str, Any]) -> int:
    """Estimate how many code files one dataset row can yield."""
    features = dataset_info.get("features") or {}
    if not isinstance(features, dict):
        return 1
    if "func1" in features and "func2" in features:
        return 2
    return 1


def _infer_dataset_language(
    dataset_id: str,
    metadata: dict[str, Any],
    dataset_info: dict[str, Any],
    dataset_dir: PathLib | None = None,
) -> str:
    """Infer a dataset language from metadata or dataset schema."""
    language = metadata.get("language") or metadata.get("lang")
    if isinstance(language, str) and language.strip():
        return language.strip().lower()

    default_language = _dataset_default_language(dataset_id)
    features = dataset_info.get("features") or {}
    if (
        isinstance(features, dict)
        and "language" in features
        and default_language == "mixed"
    ):
        return "mixed"

    return default_language


def _infer_dataset_size_label(
    dataset_dir: PathLib,
    metadata: dict[str, Any],
    dataset_info: dict[str, Any],
    is_demo: bool,
) -> str:
    """Build the display size label for a dataset card."""
    explicit_size = metadata.get("size")
    if isinstance(explicit_size, str) and explicit_size.strip():
        return explicit_size

    if is_demo:
        demo_files = metadata.get("files_created")
        if isinstance(demo_files, int) and demo_files > 0:
            return f"{demo_files} files"

    generated_pairs = dataset_dir / "generated_pairs.jsonl"
    if generated_pairs.exists():
        try:
            payload = json.loads(generated_pairs.read_text(encoding="utf-8"))
            pair_count = len(payload.get("pairs", []))
            if pair_count > 0:
                return f"{pair_count:,} labeled pairs"
        except (OSError, json.JSONDecodeError):
            pass

    cheating_csv = dataset_dir / "cheating_dataset.csv"
    if cheating_csv.exists():
        try:
            with cheating_csv.open("r", encoding="utf-8", newline="") as csv_file:
                pair_count = max(0, sum(1 for _ in csv_file) - 1)
            if pair_count > 0:
                return f"{pair_count:,} labeled pairs"
        except OSError:
            pass

    pairs_csv = dataset_dir / "pairs.csv"
    if pairs_csv.exists():
        try:
            with pairs_csv.open("r", encoding="utf-8", newline="") as csv_file:
                pair_count = max(0, sum(1 for _ in csv_file) - 1)
            if pair_count > 0:
                return f"{pair_count:,} labeled pairs"
        except OSError:
            pass

    conplag_labels = dataset_dir / "versions" / "labels.csv"
    if conplag_labels.exists():
        try:
            with conplag_labels.open("r", encoding="utf-8", newline="") as csv_file:
                pair_count = max(0, sum(1 for _ in csv_file) - 1)
            if pair_count > 0:
                return f"{pair_count:,} labeled pairs"
        except OSError:
            pass

    full_metadata_csv = dataset_dir / "full_metadata.csv"
    if full_metadata_csv.exists():
        try:
            with full_metadata_csv.open("r", encoding="utf-8", newline="") as csv_file:
                snippet_count = max(0, sum(1 for _ in csv_file) - 1)
            if snippet_count > 0:
                return f"{snippet_count:,} snippets"
        except OSError:
            pass

    reduced_bcb = dataset_dir / "bcb_reduced"
    if reduced_bcb.exists():
        java_count = sum(1 for _ in reduced_bcb.rglob("*.java"))
        if java_count > 0:
            return f"{java_count:,} Java files"

    parquet_files = sorted((dataset_dir / "data").glob("*.parquet"))
    if parquet_files:
        return f"{len(parquet_files):,} parquet shard{'s' if len(parquet_files) != 1 else ''}"

    splits = dataset_info.get("splits") or {}
    if isinstance(splits, dict):
        train_info = splits.get("train") or next(iter(splits.values()), {})
        if isinstance(train_info, dict):
            num_examples = train_info.get("num_examples")
            if isinstance(num_examples, int) and num_examples > 0:
                total_files = num_examples * _dataset_snippets_per_row(dataset_info)
                return f"{total_files:,} files"

    unique_files = _count_unique_code_files(dataset_dir)
    if unique_files > 0:
        return f"{unique_files:,} files"

    return "Dataset files"


def _read_generated_pair_items(dataset_root: PathLib) -> list[dict[str, Any]]:
    """Read explicit benchmark pairs from a generated pair dataset."""
    pairs_path = dataset_root / "generated_pairs.jsonl"
    payload = _load_builtin_pair_dataset_payload(dataset_root.name)
    if pairs_path.exists():
        try:
            loaded_payload = json.loads(pairs_path.read_text(encoding="utf-8"))
            if isinstance(loaded_payload, dict) and not payload:
                payload = loaded_payload
        except (OSError, json.JSONDecodeError):
            pass

    raw_pairs = payload.get("pairs", []) if isinstance(payload, dict) else []
    return [item for item in raw_pairs if isinstance(item, dict)]


def _count_csv_binary_labels(
    csv_path: PathLib, label_column: str = "Label"
) -> tuple[int, int, int]:
    """Count total, positive, and negative labels in a CSV pair manifest."""
    if not csv_path.exists():
        return 0, 0, 0

    total = 0
    positives = 0
    negatives = 0
    try:
        with csv_path.open("r", encoding="utf-8", newline="") as csv_file:
            reader = csv.DictReader(csv_file)
            for row in reader:
                total += 1
                if _label_to_clone_grade(row.get(label_column, 0)) >= 2:
                    positives += 1
                else:
                    negatives += 1
    except OSError:
        return 0, 0, 0

    return total, positives, negatives


def _count_generated_pair_labels(dataset_root: PathLib) -> tuple[int, int, int]:
    """Count total, positive, and negative labels in a generated pair dataset."""
    raw_pairs = _read_generated_pair_items(dataset_root)
    positives = sum(
        1
        for pair in raw_pairs
        if _label_to_clone_grade(pair.get("label", 0), pair.get("clone_type")) >= 2
    )
    return len(raw_pairs), positives, len(raw_pairs) - positives


def _count_conplag_labels(dataset_root: PathLib) -> tuple[int, int, int]:
    """Count total, positive, and negative CONPLAG labels."""
    return _count_csv_binary_labels(dataset_root / "versions" / "labels.csv", "verdict")


def _count_code_similarity_pairs(dataset_root: PathLib) -> tuple[int, int, int]:
    """Estimate balanced pair counts for CodeSimilarityDataset."""
    grouped = _code_similarity_snippet_groups(dataset_root)
    positive_pairs = sum(
        max(0, len(files) * (len(files) - 1) // 2) for files in grouped.values()
    )
    group_sizes = [len(files) for files in grouped.values()]
    negative_pairs = 0
    for left_index, left_size in enumerate(group_sizes):
        for right_size in group_sizes[left_index + 1 :]:
            negative_pairs += left_size * right_size
    cap_each = PAIR_BENCHMARK_MAX_PAIRS // 2
    positives = min(positive_pairs, cap_each)
    negatives = min(negative_pairs, cap_each)
    return positives + negatives, positives, negatives


def _count_bigclonebench_reduced_pairs(dataset_root: PathLib) -> tuple[int, int, int]:
    """Estimate balanced pair counts from BigCloneBench reduced functionality folders."""
    groups = _bigclonebench_reduced_groups(dataset_root)
    positive_pairs = sum(
        max(0, len(files) * (len(files) - 1) // 2) for files in groups.values()
    )
    group_sizes = [len(files) for files in groups.values()]
    negative_pairs = 0
    for left_index, left_size in enumerate(group_sizes):
        for right_size in group_sizes[left_index + 1 :]:
            negative_pairs += left_size * right_size
    cap_each = PAIR_BENCHMARK_MAX_PAIRS // 2
    positives = min(positive_pairs, cap_each)
    negatives = min(negative_pairs, cap_each)
    return positives + negatives, positives, negatives


def _has_loadable_huggingface_dataset(dataset_root: PathLib) -> bool:
    """Return whether a HuggingFace dataset directory can be loaded locally."""
    hf_path = dataset_root / "huggingface"
    if not hf_path.exists():
        return False

    dataset_dict = _read_json_file(hf_path / "dataset_dict.json")
    splits = dataset_dict.get("splits")
    if isinstance(splits, list) and splits:
        for split_name in splits:
            split_dir = hf_path / str(split_name)
            if not split_dir.exists():
                return False
            if not (split_dir / "state.json").exists():
                return False
            if not any(split_dir.glob("*.arrow")):
                return False
        return True

    return (hf_path / "state.json").exists() and any(hf_path.glob("*.arrow"))


def _build_benchmark_dataset_readiness(
    dataset_id: str, dataset_root: PathLib
) -> dict[str, Any]:
    """Describe whether a dataset should be visible as runnable in the dashboard."""
    if dataset_id.startswith("demo_"):
        original_dir = dataset_root / "original"
        plagiarized_dir = dataset_root / "plagiarized"
        runnable = original_dir.exists() and plagiarized_dir.exists()
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_demo_pairs",
            "reason": (
                "Demo dataset has original and plagiarized folders."
                if runnable
                else "Demo dataset is missing original or plagiarized files."
            ),
        }

    if dataset_id in BUILTIN_PAIR_DATASET_IDS:
        runnable = _builtin_pair_dataset_path(dataset_id).exists()
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_fixture",
            "reason": (
                "Built-in labeled fixture is available."
                if runnable
                else "Built-in labeled fixture is missing."
            ),
        }

    if (dataset_root / "generated_pairs.jsonl").exists():
        total, positives, negatives = _count_generated_pair_labels(dataset_root)
        runnable = positives > 0 and negatives > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "needs_positive_and_negative_pairs",
            "reason": f"{positives} positive and {negatives} negative labeled pairs.",
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    if dataset_id == "kaggle_student_code":
        total, positives, negatives = _count_csv_binary_labels(
            dataset_root / "cheating_dataset.csv"
        )
        runnable = positives > 0 and negatives > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_labeled_csv",
            "reason": f"Found {positives} positive and {negatives} negative pairs in CSV.",
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    if dataset_id == "CodeSimilarityDataset":
        total, positives, negatives = _count_code_similarity_pairs(dataset_root)
        runnable = positives > 0 and negatives > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_snippet_groups",
            "reason": (
                f"CodeSimilarityDataset can create {positives} same-task positives and {negatives} cross-task negatives."
                if runnable
                else "CodeSimilarityDataset needs full_metadata.csv and snippet files."
            ),
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    if dataset_id == "google_codejam":
        gt_path = dataset_root / "ground_truth.json"
        runnable = gt_path.exists()
        total = positives = negatives = 0
        if runnable:
            try:
                gt = json.loads(gt_path.read_text())
                if isinstance(gt, dict) and isinstance(gt.get("pairs"), list):
                    pairs = gt["pairs"]
                    total = len(pairs)
                    positives = sum(
                        1
                        for pair in pairs
                        if isinstance(pair, dict)
                        and (
                            pair.get("plagiarism", False)
                            or int(pair.get("label", 0) or 0) >= 1
                        )
                    )
                    negatives = total - positives
                else:
                    total = len(gt)
                    positives = sum(
                        1
                        for v in gt.values()
                        if isinstance(v, dict) and v.get("plagiarism", False)
                    )
                    negatives = total - positives
                runnable = total > 0
            except Exception:
                runnable = False
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_ground_truth",
            "reason": (
                "Google Code Jam dataset with ground truth labels."
                if runnable
                else "Missing ground_truth.json file."
            ),
            "pair_count": total if runnable else 0,
            "positive_pairs": positives if runnable else 0,
            "negative_pairs": negatives if runnable else 0,
        }

    if dataset_id == "xiangtan":
        pairs_csv = dataset_root / "pairs.csv"
        source_dir = dataset_root / "source"
        positive_pairs = (
            max(0, sum(1 for _ in pairs_csv.open()) - 1) if pairs_csv.exists() else 0
        )
        source_files = list(source_dir.rglob("*.java")) if source_dir.exists() else []
        negative_pairs = min(positive_pairs, max(0, len(source_files) - 1))
        runnable = positive_pairs > 0 and negative_pairs > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_xiangtan_sources",
            "reason": (
                f"{positive_pairs} positive pairs plus {negative_pairs} generated negative pairs."
                if runnable
                else "Xiangtan needs pairs.csv and Java source files."
            ),
            "pair_count": positive_pairs + negative_pairs,
            "positive_pairs": positive_pairs,
            "negative_pairs": negative_pairs,
        }

    if dataset_id == "bigclonebench":
        total, positives, negatives = _count_bigclonebench_reduced_pairs(dataset_root)
        runnable = positives > 0 and negatives > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_reduced_bcb_sources",
            "reason": (
                f"BigCloneBench reduced sample can create {positives} same-functionality positives and {negatives} cross-functionality negatives."
                if runnable
                else "BigCloneBench needs bcb_reduced functionality folders with Java files."
            ),
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    if dataset_id == "poj104":
        runnable = _has_loadable_huggingface_dataset(dataset_root)
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "incomplete_huggingface_dataset",
            "reason": (
                "POJ-104 HuggingFace dataset is loadable."
                if runnable
                else "POJ-104 HuggingFace dataset is incomplete or missing."
            ),
        }

    if dataset_id in {"human_eval", "mbpp"}:
        runnable = _has_loadable_huggingface_dataset(dataset_root)
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "incomplete_huggingface_dataset",
            "reason": (
                f"{dataset_id} HuggingFace dataset is loadable."
                if runnable
                else f"{dataset_id} HuggingFace dataset is incomplete."
            ),
        }

    if dataset_id == "poolc_600k_python":
        parquet_files = sorted((dataset_root / "data").glob("*.parquet"))
        runnable = bool(parquet_files)
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_parquet_shards",
            "reason": (
                f"{len(parquet_files)} local parquet shard(s) available."
                if runnable
                else "PoolC needs at least one local parquet shard."
            ),
        }

    if dataset_id == "codexglue_clone":
        runnable = _has_loadable_huggingface_dataset(dataset_root)
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "incomplete_huggingface_dataset",
            "reason": (
                "CodeXGLUE clone dataset is loadable."
                if runnable
                else "CodeXGLUE clone dataset is incomplete; download all splits first."
            ),
        }

    if dataset_id in {"codesearchnet", "codexglue_defect"}:
        runnable = _has_loadable_huggingface_dataset(dataset_root)
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "incomplete_huggingface_dataset",
            "reason": (
                f"{dataset_id} HuggingFace dataset is loadable."
                if runnable
                else f"{dataset_id} HuggingFace dataset is incomplete."
            ),
        }

    if dataset_id == "IR-Plag-Dataset":
        # Check for case-* directories with required subdirs
        case_dirs = [
            d
            for d in dataset_root.iterdir()
            if d.is_dir() and d.name.startswith("case-")
        ]
        if not case_dirs:
            return {
                "runnable": False,
                "status": "missing_case_dirs",
                "reason": "IR-Plag dataset needs case-* directories.",
            }
        total_pairs = 0
        for case_dir in case_dirs:
            original_dir = case_dir / "original"
            plagiarized_dir = case_dir / "plagiarized"
            non_plagiarized_dir = case_dir / "non-plagiarized"
            if not (
                original_dir.exists()
                and plagiarized_dir.exists()
                and non_plagiarized_dir.exists()
            ):
                return {
                    "runnable": False,
                    "status": "incomplete_case_structure",
                    "reason": f"Case {case_dir.name} missing required subdirectories.",
                }
            # Count potential pairs: original files vs plagiarized/non-plagiarized
            original_files = list(original_dir.glob("*.java"))
            plagiarized_files = sum(1 for _ in plagiarized_dir.rglob("*.java"))
            non_plagiarized_files = sum(1 for _ in non_plagiarized_dir.rglob("*.java"))
            total_pairs += len(original_files) * (
                plagiarized_files + non_plagiarized_files
            )
        runnable = total_pairs > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "no_java_files",
            "reason": (
                f"IR-Plag dataset with {total_pairs} labeled pairs across {len(case_dirs)} cases."
                if runnable
                else "No Java files found in IR-Plag dataset structure."
            ),
            "pair_count": total_pairs,
            "positive_pairs": total_pairs // 2,  # Approximate: assuming balanced
            "negative_pairs": total_pairs // 2,
        }

    if dataset_id == "conplag":
        total, positives, negatives = _count_conplag_labels(dataset_root)
        version_dir = dataset_root / "versions" / "version_1"
        runnable = (
            total > 0 and positives > 0 and negatives > 0 and version_dir.exists()
        )
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "missing_conplag_files",
            "reason": (
                f"CONPLAG dataset with {total} labeled Java contest pairs ({positives} positive, {negatives} negative)."
                if runnable
                else "CONPLAG needs versions/labels.csv and versions/version_1 Java pair folders."
            ),
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    if dataset_id == "conplag_classroom_java":
        # Map to conplag directory
        conplag_root = BENCHMARK_DATA_DIR / "conplag"
        if not conplag_root.exists():
            return {
                "runnable": False,
                "status": "missing_conplag_dir",
                "reason": "CONPLAG dataset directory not found.",
            }
        labels_csv = conplag_root / "versions" / "labels.csv"
        version_1_dir = conplag_root / "versions" / "version_1"
        if not (labels_csv.exists() and version_1_dir.exists()):
            return {
                "runnable": False,
                "status": "missing_conplag_files",
                "reason": "CONPLAG dataset missing labels.csv or version_1 directory.",
            }
        try:
            import csv

            with open(labels_csv, "r") as f:
                reader = csv.DictReader(f)
                total = sum(1 for row in reader)
            with open(labels_csv, "r") as f2:
                positives = sum(
                    1 for row in csv.DictReader(f2) if row.get("verdict") == "1"
                )
            negatives = total - positives
        except Exception:
            return {
                "runnable": False,
                "status": "invalid_labels_csv",
                "reason": "Could not parse CONPLAG labels.csv.",
            }
        runnable = total > 0
        return {
            "runnable": runnable,
            "status": "ready" if runnable else "no_pairs",
            "reason": (
                f"CONPLAG dataset with {total} labeled pairs ({positives} positive, {negatives} negative)."
                if runnable
                else "No pairs found in CONPLAG labels.csv."
            ),
            "pair_count": total,
            "positive_pairs": positives,
            "negative_pairs": negatives,
        }

    return {
        "runnable": False,
        "status": "unsupported_dataset_layout",
        "reason": "No labeled pair loader is available for this dataset layout.",
    }


def _build_benchmark_quality_certificate(
    dataset_root: PathLib,
) -> dict[str, Any] | None:
    """Build a reproducible quality certificate for explicit pair benchmarks."""
    raw_pairs = _read_generated_pair_items(dataset_root)
    if not raw_pairs:
        return None

    metadata = _load_dataset_metadata(dataset_root)
    positive_pairs = [
        pair
        for pair in raw_pairs
        if _label_to_clone_grade(pair.get("label", 0), pair.get("clone_type")) >= 2
    ]
    negative_pairs = [pair for pair in raw_pairs if pair not in positive_pairs]
    clone_types = Counter(
        str(pair.get("clone_type", "unknown")) for pair in positive_pairs
    )
    transformations = Counter(
        str(pair.get("obfuscation", "unspecified")) for pair in raw_pairs
    )
    case_categories = Counter(_pair_case_category(pair) for pair in raw_pairs)
    split_counts = Counter(_pair_split(pair) for pair in raw_pairs)
    pair_ids = [str(pair.get("id", "")).strip() for pair in raw_pairs]
    hard_negative_pairs = [
        pair
        for pair in negative_pairs
        if _pair_case_category(pair) == "hard_negative"
        or str(pair.get("obfuscation", "")).startswith("hard_negative")
        or str(pair.get("obfuscation", ""))
        in {
            "same_domain_different_task",
            "shared_boilerplate_only",
            "same_algorithm_family_different_behavior",
        }
    ]
    generated_by_tools = metadata.get("generated_by_tools", [])
    if not isinstance(generated_by_tools, list):
        generated_by_tools = []
    lower_generated_by_tools = {
        str(tool).strip().lower() for tool in generated_by_tools if str(tool).strip()
    }
    evaluated_tool_ids = REAL_BENCHMARK_TOOL_IDS - {"integritydesk"}
    leaked_tools = sorted(lower_generated_by_tools.intersection(evaluated_tool_ids))
    has_cross_language = any(
        str(pair.get("obfuscation", "")) == "cross_language_translation"
        or (
            pair.get("language_a")
            and pair.get("language_b")
            and pair.get("language_a") != pair.get("language_b")
        )
        for pair in positive_pairs
    )
    has_obfuscation = any(
        "obfuscat" in str(pair.get("obfuscation", "")).lower()
        or "dead_code" in str(pair.get("obfuscation", "")).lower()
        for pair in positive_pairs
    )
    required_case_categories = {
        "true_positive",
        "true_negative",
        "hard_negative",
        "edge_case",
    }
    required_splits = {"train", "validation", "test"}
    duplicate_pair_ids = sorted(
        pair_id for pair_id, count in Counter(pair_ids).items() if pair_id and count > 1
    )
    split_protocol = metadata.get("split_protocol", {})
    labeling_process = metadata.get("labeling_process", {})
    if not isinstance(split_protocol, dict):
        split_protocol = {}
    if not isinstance(labeling_process, dict):
        labeling_process = {}
    external_validation = metadata.get("external_validation", {})
    inter_rater_agreement = metadata.get("inter_rater_agreement", {})
    if not isinstance(external_validation, dict):
        external_validation = {}
    if not isinstance(inter_rater_agreement, dict):
        inter_rater_agreement = {}
    minimum_kappa = float(labeling_process.get("minimum_cohens_kappa", 0.7))
    cohens_kappa = inter_rater_agreement.get("cohens_kappa")
    has_trustworthy_kappa = (
        isinstance(cohens_kappa, (int, float)) and float(cohens_kappa) >= minimum_kappa
    )
    has_pan_external_results = external_validation.get(
        "pan_source_code_corpora"
    ) == "included" and bool(external_validation.get("results"))
    pair_count = len(raw_pairs)
    positive_ratio = len(positive_pairs) / pair_count if pair_count else 0.0

    gates = [
        {
            "id": "label_leakage",
            "label": "No tool-derived labels",
            "passed": len(leaked_tools) == 0,
            "value": (
                "No evaluated tools used as label source"
                if not leaked_tools
                else ", ".join(leaked_tools)
            ),
            "target": "Ground truth independent of MOSS, JPlag, Dolos, Sherlock, NiCad, and PMD",
        },
        {
            "id": "explicit_labels",
            "label": "Explicit pair labels",
            "passed": all("label" in pair for pair in raw_pairs),
            "value": f"{pair_count} labeled pairs",
            "target": "Every pair has a ground-truth label",
        },
        {
            "id": "minimum_size",
            "label": "Minimum controlled corpus size",
            "passed": pair_count >= 12,
            "value": pair_count,
            "target": "At least 12 curated pairs",
        },
        {
            "id": "class_balance",
            "label": "Positive/negative balance",
            "passed": 0.55 <= positive_ratio <= 0.75 and len(negative_pairs) >= 4,
            "value": f"{len(positive_pairs)} positive / {len(negative_pairs)} negative",
            "target": "55-75% positives with at least 4 negatives",
        },
        {
            "id": "clone_coverage",
            "label": "Clone-type coverage",
            "passed": {"1", "2", "3"}.issubset(set(clone_types)),
            "value": ", ".join(
                f"type {key}: {value}" for key, value in sorted(clone_types.items())
            ),
            "target": "Type 1, Type 2, Type 3, and optional Type 4 positives",
        },
        {
            "id": "obfuscation_coverage",
            "label": "Transformation coverage",
            "passed": len(transformations) >= 8,
            "value": len(transformations),
            "target": "At least 8 distinct transformations",
        },
        {
            "id": "hard_negatives",
            "label": "Hard-negative coverage",
            "passed": len(hard_negative_pairs) >= 3,
            "value": len(hard_negative_pairs),
            "target": "At least 3 same-domain or boilerplate negatives",
        },
        {
            "id": "case_category_coverage",
            "label": "Four case categories",
            "passed": required_case_categories.issubset(set(case_categories)),
            "value": ", ".join(
                f"{key}: {value}" for key, value in sorted(case_categories.items())
            ),
            "target": "true positives, true negatives, hard negatives, and edge cases",
        },
        {
            "id": "three_way_split",
            "label": "Train/validation/test separation",
            "passed": required_splits.issubset(set(split_counts))
            and not duplicate_pair_ids
            and bool(split_protocol),
            "value": ", ".join(
                f"{key}: {value}" for key, value in sorted(split_counts.items())
            ),
            "target": "Non-overlapping train, validation, and locked test sets",
        },
        {
            "id": "cross_language_coverage",
            "label": "Cross-language coverage",
            "passed": has_cross_language,
            "value": "present" if has_cross_language else "missing",
            "target": "At least one translated-language clone pair",
        },
        {
            "id": "obfuscated_code_coverage",
            "label": "Obfuscated-code coverage",
            "passed": has_obfuscation,
            "value": "present" if has_obfuscation else "missing",
            "target": "At least one deliberately obfuscated clone pair",
        },
        {
            "id": "reviewer_protocol",
            "label": "Independent reviewer protocol",
            "passed": int(labeling_process.get("required_reviewers_per_pair", 0)) >= 2
            and bool(labeling_process.get("adjudicator_required"))
            and float(labeling_process.get("minimum_cohens_kappa", 0.0)) >= 0.7,
            "value": labeling_process.get("status", "missing"),
            "target": "Two independent reviewers, third-person adjudication, Kappa >= 0.7",
        },
        {
            "id": "inter_rater_agreement",
            "label": "Cohen's Kappa",
            "passed": has_trustworthy_kappa,
            "value": (
                "pending" if cohens_kappa is None else round(float(cohens_kappa), 3)
            ),
            "target": f"Kappa >= {minimum_kappa:.1f} before final claims",
        },
        {
            "id": "pan_external_validation",
            "label": "PAN external validation",
            "passed": has_pan_external_results,
            "value": external_validation.get("pan_source_code_corpora", "missing"),
            "target": "Published PAN source-code corpus results are recorded",
        },
    ]
    passed_gates = sum(1 for gate in gates if gate["passed"])
    score = passed_gates / max(1, len(gates))
    final_claim_gate_ids = {"inter_rater_agreement", "pan_external_validation"}
    internal_gates_passed = all(
        gate["passed"] for gate in gates if gate["id"] not in final_claim_gate_ids
    )
    if passed_gates == len(gates):
        certification_level = "gold_standard_external"
    elif internal_gates_passed:
        certification_level = "controlled_internal_ready"
    else:
        certification_level = "labeled"
    warnings = []
    if not has_pan_external_results:
        warnings.append(
            "External PAN source-code corpora are not bundled; run PAN 2011-2014 separately for published-baseline validity."
        )
    if not has_trustworthy_kappa:
        warnings.append(
            "Cohen's Kappa is not yet >= 0.7; use this benchmark for internal engineering, not final published claims."
        )

    return {
        "certification_level": certification_level,
        "score": round(score, 4),
        "score_percent": round(score * 100, 1),
        "pair_count": pair_count,
        "positive_pairs": len(positive_pairs),
        "negative_pairs": len(negative_pairs),
        "positive_ratio": round(positive_ratio, 4),
        "clone_types": dict(sorted(clone_types.items())),
        "transformations": dict(sorted(transformations.items())),
        "case_categories": dict(sorted(case_categories.items())),
        "splits": dict(sorted(split_counts.items())),
        "duplicate_pair_ids": duplicate_pair_ids,
        "split_protocol": split_protocol,
        "labeling_process": labeling_process,
        "hard_negative_pairs": len(hard_negative_pairs),
        "ground_truth_source": metadata.get("ground_truth_source", "unknown"),
        "generated_by_tools": sorted(lower_generated_by_tools),
        "leaked_tools": leaked_tools,
        "external_validation": external_validation,
        "inter_rater_agreement": inter_rater_agreement,
        "validation_warnings": warnings,
        "metric_basis": "pair_level_pan_plagdet_with_single_detection_granularity",
        "gates": gates,
    }


def _audit_benchmark_pairs(raw_pairs: list[dict[str, Any]]) -> dict[str, Any]:
    """Audit pair labels, case categories, and train/validation/test separation."""
    case_categories = Counter(_pair_case_category(pair) for pair in raw_pairs)
    split_counts = Counter(_pair_split(pair) for pair in raw_pairs)
    labels = [
        _label_to_clone_grade(pair.get("label", 0), pair.get("clone_type"))
        for pair in raw_pairs
    ]
    positives = sum(1 for label in labels if label >= 2)
    negatives = len(labels) - positives
    missing_case_categories = sorted(
        {"true_positive", "true_negative", "hard_negative", "edge_case"}
        - set(case_categories)
    )
    missing_splits = sorted({"train", "validation", "test"} - set(split_counts))

    return {
        "pair_count": len(raw_pairs),
        "positive_pairs": positives,
        "negative_pairs": negatives,
        "case_categories": dict(sorted(case_categories.items())),
        "splits": dict(sorted(split_counts.items())),
        "missing_case_categories": missing_case_categories,
        "missing_splits": missing_splits,
        "hard_negative_count": case_categories.get("hard_negative", 0),
        "ready_for_weight_tuning": not missing_case_categories
        and not missing_splits
        and case_categories.get("hard_negative", 0) >= 3,
    }


def _benchmark_split_guard(split: str, purpose: str) -> dict[str, Any]:
    """Enforce that locked test data is not used for iterative tuning."""
    normalized_split = str(split or "").strip().lower()
    normalized_purpose = str(purpose or "").strip().lower()
    allowed = not (
        normalized_split == "test"
        and normalized_purpose
        in {"tune", "tuning", "train", "optimize", "optimization"}
    )
    return {
        "allowed": allowed,
        "split": normalized_split,
        "purpose": normalized_purpose,
        "locked_test": normalized_split == "test",
        "message": (
            "Locked test split cannot be used for iterative weight tuning."
            if not allowed
            else "Split use is allowed."
        ),
    }


def _pair_case_category(pair: dict[str, Any]) -> str:
    """Return the benchmark case category for a labeled pair."""
    category = str(pair.get("case_category", "")).strip().lower()
    if category:
        return category

    label = _label_to_clone_grade(pair.get("label", 0), pair.get("clone_type"))
    obfuscation = str(pair.get("obfuscation", "")).lower()
    pair_id = str(pair.get("id", "")).lower()
    if label >= 2 and (
        "cross_language" in obfuscation
        or "obfuscat" in obfuscation
        or "semantic" in obfuscation
        or "reorder" in obfuscation
        or "rewrite" in obfuscation
    ):
        return "edge_case"
    if label >= 2:
        return "true_positive"
    if "hard_negative" in pair_id or obfuscation in {
        "same_domain_different_task",
        "shared_boilerplate_only",
        "same_algorithm_family_different_behavior",
    }:
        return "hard_negative"
    return "true_negative"


def _pair_split(pair: dict[str, Any]) -> str:
    """Return the benchmark split for a labeled pair."""
    split = str(pair.get("split", "")).strip().lower()
    return split if split else "unspecified"


def _count_unique_code_files(root_dir: PathLib) -> int:
    """Count unique code files using the same naming rules as the loader."""
    unique_names = {
        _normalize_submission_name(file_path, root_dir)
        for file_path in root_dir.rglob("*")
        if file_path.is_file() and _is_code_file(file_path.name)
    }
    return len(unique_names)


def _infer_language_from_directory(root_dir: PathLib) -> str | None:
    """Infer the dominant language from code file extensions in a raw dataset folder."""
    counts: dict[str, int] = {}
    for file_path in root_dir.rglob("*"):
        if not file_path.is_file() or not _is_code_file(file_path.name):
            continue
        language = _infer_language_from_filename(file_path.name)
        counts[language] = counts.get(language, 0) + 1

    if not counts:
        return None

    top_language, top_count = max(counts.items(), key=lambda item: item[1])
    total = sum(counts.values())
    if total == 0:
        return None
    if top_count / total >= 0.8:
        return top_language
    return "mixed"


def _extract_code_entries_from_row(
    item: dict[str, Any],
    dataset_id: str,
    index: int,
) -> list[dict[str, str]]:
    """Extract one or more source files from a Hugging Face dataset row."""
    if not isinstance(item, dict):
        return []

    code_entries: list[dict[str, str]] = []
    per_row_fields = ("func1", "func2")
    default_language = _dataset_default_language(dataset_id)
    item_language = str(item.get("language") or default_language).lower()

    for position, field_name in enumerate(per_row_fields):
        code = item.get(field_name)
        if not isinstance(code, str) or len(code.strip()) <= 10:
            continue
        inferred_language = _infer_language_from_code(code, fallback=item_language)
        code_entries.append(
            {
                "filename": (
                    f"{dataset_id}_{index:04d}_{position}"
                    f"{_language_file_extension(inferred_language)}"
                ),
                "code": code,
            }
        )

    if code_entries:
        return code_entries

    for field_name in (
        "code",
        "func_code_string",
        "func",
        "whole_func_string",
        "canonical_solution",
        "prompt",
    ):
        code = item.get(field_name)
        if not isinstance(code, str) or len(code.strip()) <= 10:
            continue
        inferred_language = _infer_language_from_code(code, fallback=item_language)
        return [
            {
                "filename": (
                    f"{dataset_id}_{index:04d}"
                    f"{_language_file_extension(inferred_language)}"
                ),
                "code": code,
            }
        ]

    return []


def _write_submissions_to_directory(
    target_dir: PathLib, submissions: dict[str, str]
) -> dict[str, str]:
    written_paths: dict[str, str] = {}
    for filename, content in submissions.items():
        file_path = target_dir / PathLib(filename).name
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8")
        written_paths[filename] = str(file_path)
    return written_paths


def _write_submissions_as_submission_dirs(
    target_dir: PathLib, submissions: dict[str, str]
) -> dict[str, dict[str, str]]:
    written: dict[str, dict[str, str]] = {}
    for index, (filename, content) in enumerate(submissions.items()):
        submission_id = f"sub{index:03d}"
        submission_dir = target_dir / submission_id
        submission_dir.mkdir(parents=True, exist_ok=True)
        file_path = submission_dir / PathLib(filename).name
        file_path.write_text(content, encoding="utf-8")
        written[submission_id] = {"filename": filename, "path": str(file_path)}
    return written


def _ai_bucket(score: float) -> str:
    if score >= AI_HIGH_RISK_THRESHOLD:
        return "high"
    if score >= AI_MEDIUM_RISK_THRESHOLD:
        return "medium"
    return "low"


def _ai_status_label(score: float) -> str:
    """Describe a review priority, not a verdict about the student.

    Measured grouped-holdout AUC is ~0.53, so this detector both misses assisted
    code and flags honest submissions. "High Risk" / "Low Risk" therefore reads
    as a finding the evidence does not support: the high band asserts fault, and
    "Low Risk" clears a file that was merely not flagged. Every band here names
    the next action, and the bottom band reports missing evidence rather than
    evidence of absence.

    The numeric bands are unchanged from the previous labels.
    """
    if score >= AI_HIGH_RISK_THRESHOLD:
        return "Review first"
    if score >= AI_MEDIUM_RISK_THRESHOLD:
        return "Worth a look"
    if score >= _ai_refactor_threshold():
        # Heavily edited / paraphrased AI code may sit below the medium cutoff
        # but above the refactor floor — call it out rather than calling it low.
        return "Possible AI assistance"
    return "No clear signal"


_ai_refactor_cache: dict[str, float] = {}


def _ai_refactor_threshold() -> float:
    """Read the refactor-selection threshold from the ensemble config."""
    if "value" not in _ai_refactor_cache:
        try:
            from src.backend.engines.ai.ensemble import AIEnsembleConfig

            _ai_refactor_cache["value"] = AIEnsembleConfig().threshold(
                "refactor_selection", 0.35
            )
        except Exception:
            _ai_refactor_cache["value"] = AI_MEDIUM_RISK_THRESHOLD
    return _ai_refactor_cache["value"]


def _pair_key(file_a: str, file_b: str) -> str:
    return "::".join(sorted([file_a, file_b]))


def _canonical_tool_id(directory_name: str) -> str:
    slug = directory_name.lower()
    for prefix, tool_id in TOOL_DIRECTORY_ALIASES.items():
        if slug == prefix or slug.startswith(f"{prefix}-"):
            return tool_id
    return re.sub(r"[^a-z0-9]+", "-", slug).strip("-")


def _external_tools_dir() -> PathLib:
    """Return the canonical directory for standalone external tools."""
    return TOOLS_DIR / "external"


def _relative_tool_path(path: PathLib) -> str:
    """Return a stable repository-relative path for a tool directory."""
    try:
        return str(Path("tools") / path.relative_to(TOOLS_DIR))
    except ValueError:
        pass
    try:
        return str(path.relative_to(project_root.parent))
    except ValueError:
        return str(path)


def _iter_tool_inventory_dirs() -> list[PathLib]:
    """List installed tool directories from the canonical and legacy locations."""
    ignored_top_level = {
        "__pycache__",
        "configs",
        "external",
        "libs",
        "outputs",
        "registry",
        "runs",
        "sandbox",
    }
    dirs: list[PathLib] = []

    for root in (_external_tools_dir(), TOOLS_DIR):
        if not root.exists():
            continue
        for entry in sorted(root.iterdir(), key=lambda item: item.name.lower()):
            if not entry.is_dir():
                continue
            if root == TOOLS_DIR and entry.name in ignored_top_level:
                continue
            dirs.append(entry)

    return dirs


def _first_existing_path(candidates: list[PathLib]) -> PathLib | None:
    """Return the first path that exists."""
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _find_tool_dir(tool_id: str) -> PathLib | None:
    """Resolve a benchmark tool directory from tools/external with legacy fallback."""
    external_tools_dir = _external_tools_dir()
    candidates: dict[str, list[PathLib]] = {
        "moss": [external_tools_dir / "moss", TOOLS_DIR / "moss"],
        "jplag": [
            external_tools_dir / "JPlag",
            external_tools_dir / "jplag",
            TOOLS_DIR / "JPlag",
        ],
        "dolos": [
            external_tools_dir / "dolos-cli",
            external_tools_dir / "dolos",
            TOOLS_DIR / "dolos",
            TOOLS_DIR / "dolos-cli",
        ],
        "nicad": [
            external_tools_dir / "nicad",
            external_tools_dir / "NiCad-6.2",
            TOOLS_DIR / "NiCad-6.2",
            TOOLS_DIR / "nicad",
        ],
        "pmd": [
            external_tools_dir / "pmd",
            *sorted(external_tools_dir.glob("pmd-bin-*")),
            TOOLS_DIR / "pmd",
        ],
        "sherlock": [external_tools_dir / "sherlock", TOOLS_DIR / "sherlock"],
    }
    return _first_existing_path(candidates.get(tool_id, []))


def _is_tool_dir_available(tool_id: str) -> bool:
    """Return true when a tool directory is present in the inventory."""
    if tool_id == "integritydesk":
        return True
    return _find_tool_dir(tool_id) is not None


def _get_setting_secret(key: str) -> str:
    """Read a secret-like setting from runtime settings or the process env."""
    attr = SETTINGS_ATTR_MAP.get(key)
    if attr:
        value = getattr(settings, attr, None)
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        if value:
            return str(value)
        return os.environ.get(attr, "")
    return ""


def _find_jplag_jar() -> PathLib | None:
    jplag_dir = _find_tool_dir("jplag")
    if not jplag_dir:
        return None
    candidates = [jplag_dir / "jplag.jar"]
    candidates.extend(sorted(jplag_dir.glob("*jar-with-dependencies.jar")))
    candidates.extend(sorted(jplag_dir.glob("*.jar")))
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _find_dolos_cli() -> PathLib | None:
    dolos_dir = _find_tool_dir("dolos")
    candidates = []
    if dolos_dir:
        candidates.extend(
            [
                dolos_dir / "node_modules" / ".bin" / "dolos",
                dolos_dir / "cli" / "node_modules" / ".bin" / "dolos",
                dolos_dir / "cli" / "dist" / "cli.js",
                dolos_dir / "dolos",
            ]
        )
    candidates.append(TOOLS_DIR / "dolos-cli" / "node_modules" / ".bin" / "dolos")
    for candidate in candidates:
        if candidate.exists() and _is_dolos_plagiarism_cli(candidate):
            return candidate
    return None


def _is_dolos_plagiarism_cli(candidate: PathLib) -> bool:
    """Return true when a dolos binary is the code-similarity CLI."""
    command = (
        ["node", str(candidate)] if candidate.suffix == ".js" else [str(candidate)]
    )
    try:
        result = subprocess.run(
            [*command, "--help"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return False
    help_text = f"{result.stdout}\n{result.stderr}".lower()
    return (
        "code similarity" in help_text
        or "plagiarism" in help_text
        or "--output-format" in help_text
    )


def _find_moss_script() -> PathLib | None:
    """Find the MOSS Perl script in the configured tool location."""
    from src.backend.benchmark.adapters.moss_adapter import MossAdapter

    return MossAdapter.SCRIPT_PATH if MossAdapter.SCRIPT_PATH.exists() else None


def _find_nicad_executable() -> PathLib | None:
    """Find a NiCad executable in the configured tool location."""
    nicad_dir = _find_tool_dir("nicad")
    if not nicad_dir:
        return None
    return _first_existing_path(
        [
            nicad_dir / "nicad6",
            nicad_dir / "bin" / "nicad",
        ]
    )


def _find_txl_executable() -> PathLib | None:
    """Find a TXL executable if the local NiCad install provides one."""
    nicad_dir = _find_tool_dir("nicad")
    candidates = []
    if nicad_dir:
        candidates.extend(
            [
                nicad_dir / "txl",
                nicad_dir / "bin" / "txl",
                nicad_dir / "lib" / "nicad" / "txl",
                nicad_dir / "tools" / "txl",
            ]
        )
    candidates.extend(
        [
            TOOLS_DIR / "freetxl" / "current" / "bin" / "txl",
            _external_tools_dir() / "freetxl" / "current" / "bin" / "txl",
        ]
    )
    return _first_existing_path(candidates)


def _find_pmd_executable() -> PathLib | None:
    """Find the PMD CLI executable in the configured tool location."""
    pmd_dir = _find_tool_dir("pmd")
    if not pmd_dir:
        return None
    return _first_existing_path([pmd_dir / "bin" / "pmd", pmd_dir / "pmd"])


def _find_sherlock_executable() -> PathLib | None:
    """Find an executable Sherlock binary in the configured tool location."""
    sherlock_dir = _find_tool_dir("sherlock")
    if not sherlock_dir:
        return None

    for candidate in [sherlock_dir / "sherlock"]:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _unavailable_tool_reason(tool_id: str) -> str:
    if tool_id == "moss":
        missing = []
        if not _find_moss_script():
            missing.append("tools/external/moss/moss.pl")
        if not _get_setting_secret("moss_user_id"):
            missing.append("MOSS_USER_ID")
        return f"Needs {', '.join(missing)}" if missing else "Not ready"
    if tool_id == "jplag":
        return (
            "Needs a JPlag jar in tools/external/JPlag"
            if not _find_jplag_jar()
            else "Not ready"
        )
    if tool_id == "dolos":
        return (
            "Needs Dolos npm dependencies and CLI build"
            if not _find_dolos_cli()
            else "Not ready"
        )

    if tool_id == "nicad":
        return "Needs NiCad and TXL binaries"
    if tool_id == "pmd":
        return "Needs the PMD CLI"
    if tool_id == "sherlock":
        return "Needs an executable Sherlock binary at tools/external/sherlock/sherlock"
    return "Not ready"


def _build_tool_record(tool_id: str, source_type: str = "repo") -> dict[str, Any]:
    metadata = BENCHMARK_TOOL_METADATA.get(tool_id, {})
    runnable = _is_real_benchmark_tool_available(tool_id)
    return {
        "id": tool_id,
        "name": metadata.get("name", tool_id.replace("-", " ").title()),
        "desc": metadata.get(
            "desc", "Tool discovered from the local tools/ inventory."
        ),
        "color": metadata.get("color", "#64748b"),
        "gradient": metadata.get("gradient", "from-slate-500 to-slate-600"),
        "bgLight": metadata.get("bgLight", "bg-slate-50"),
        "ring": metadata.get("ring", "ring-slate-400"),
        "engines": list(metadata.get("engines", [])),
        "runnable": runnable,
        "installed": False,
        "source_type": metadata.get("source_type", source_type),
        "paths": [],
        "status": "Ready to run" if runnable else _unavailable_tool_reason(tool_id),
    }


def _is_real_benchmark_tool_available(tool_id: str) -> bool:
    if tool_id not in REAL_BENCHMARK_TOOL_IDS:
        return False
    if tool_id == "integritydesk":
        return True
    if tool_id == "moss":
        return (
            bool(_get_setting_secret("moss_user_id"))
            and _find_moss_script() is not None
        )

    if tool_id == "dolos":
        return _find_dolos_cli() is not None
    if tool_id == "jplag":
        return _find_jplag_jar() is not None
    if tool_id == "nicad":
        return (
            _find_nicad_executable() is not None and _find_txl_executable() is not None
        )
    if tool_id == "pmd":
        return _find_pmd_executable() is not None
    if tool_id == "sherlock":
        return _find_sherlock_executable() is not None
    return False


def _tool_sort_key(record: dict[str, Any]) -> Any:
    try:
        order = TOOL_DISPLAY_ORDER.index(record["id"])
    except ValueError:
        order = len(TOOL_DISPLAY_ORDER)
    return (order, 0 if record.get("runnable") else 1, record.get("name", "").lower())


def _list_benchmark_tools() -> list[dict[str, Any]]:
    tools: dict[str, dict[str, Any]] = {
        tool_id: _build_tool_record(
            tool_id,
            source_type="built-in" if tool_id == "integritydesk" else "repo",
        )
        for tool_id in REAL_BENCHMARK_TOOL_IDS
    }

    for entry in _iter_tool_inventory_dirs():
        tool_id = _canonical_tool_id(entry.name)
        if tool_id not in BENCHMARK_TOOL_METADATA:
            continue
        record = tools.setdefault(tool_id, _build_tool_record(tool_id))
        record["installed"] = True
        record["paths"].append(_relative_tool_path(entry))

    for record in tools.values():
        record["paths"].sort()
        if record["source_type"] == "built-in":
            record["status"] = "Built in"
        elif record["runnable"] and record["installed"]:
            record["status"] = "Installed and ready"
        elif record["runnable"]:
            record["status"] = "Ready to run"
        elif record["installed"]:
            record["status"] = _unavailable_tool_reason(record["id"])
        else:
            record["status"] = _unavailable_tool_reason(record["id"])

    return sorted(tools.values(), key=_tool_sort_key)


def _parse_selected_tool_ids(raw: str = "") -> list[str]:
    """Parse upload-selected detector tools, defaulting to IntegrityDesk."""
    if not raw:
        return ["integritydesk"]

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = []

    if isinstance(parsed, str):
        candidates = [parsed]
    elif isinstance(parsed, list):
        candidates = parsed
    else:
        candidates = []

    selected: list[str] = []
    for candidate in candidates:
        tool_id = str(candidate).strip().lower()
        if tool_id not in REAL_BENCHMARK_TOOL_IDS or tool_id in selected:
            continue
        selected.append(tool_id)

    return selected or ["integritydesk"]


def _build_all_submission_pairs(submissions: dict[str, str]) -> list[tuple]:
    """Build stable all-pairs comparison tuples for uploaded submissions."""
    file_list = list(submissions.keys())
    return [
        (file_list[i], file_list[j])
        for i in range(len(file_list))
        for j in range(i + 1, len(file_list))
    ]


def _external_tool_pair_lookup(
    tool_id: str, tool_data: dict[str, Any]
) -> dict[str, float]:
    """Map external tool pair output to pair-keyed similarity scores."""
    lookup: dict[str, float] = {}
    for pair in tool_data.get("pairs", []):
        file_a = str(pair.get("file_a", ""))
        file_b = str(pair.get("file_b", ""))
        if not file_a or not file_b:
            continue
        try:
            lookup[_pair_key(file_a, file_b)] = float(pair.get("score"))
        except (TypeError, ValueError):
            continue
    return lookup


def _build_external_comparison_results(
    tool_results: dict[str, dict[str, Any]], pairs: list[tuple]
) -> list[ComparisonResult]:
    """Create report-ready comparison results from selected external tools.

    For strict behavioral parity, external tools are treated as independent engines.
    When multiple tools are selected, the first successful tool provides the primary
    score, while others are included as additional features for comparison.
    """
    successful_tools = [
        tool_id for tool_id, data in tool_results.items() if "pairs" in data
    ]
    if not successful_tools:
        return []

    lookups = {
        tool_id: _external_tool_pair_lookup(tool_id, tool_results[tool_id])
        for tool_id in successful_tools
    }

    # Use the first successful tool as the primary score provider
    # This ensures behavioral parity - one tool = one result
    primary_tool = successful_tools[0]

    results: list[ComparisonResult] = []

    for file_a, file_b in pairs:
        pair_key = _pair_key(file_a, file_b)
        features = {
            tool_id: lookup.get(pair_key, 0.0) for tool_id, lookup in lookups.items()
        }

        # Use primary tool's score directly (no averaging/aggregation)
        score = features.get(primary_tool, 0.0)

        results.append(
            ComparisonResult(
                file_a=file_a,
                file_b=file_b,
                score=score,
                risk_level=_risk_level(score),
                features=features,
                contributions={
                    primary_tool: score
                },  # Only primary tool contributes to score
            )
        )

    return results


def _merge_external_features_into_results(
    results: list[ComparisonResult],
    tool_results: dict[str, dict[str, Any]],
) -> None:
    """Attach successful external tool scores to existing comparison features."""
    lookups = {
        tool_id: _external_tool_pair_lookup(tool_id, data)
        for tool_id, data in tool_results.items()
        if "pairs" in data
    }
    if not lookups:
        return

    for result in results:
        pair_key = _pair_key(result.file_a, result.file_b)
        for tool_id, lookup in lookups.items():
            result.features[tool_id] = lookup.get(pair_key, 0.0)


def _external_evidence_for_pair(
    file_a: str,
    file_b: str,
    tool_results: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return external-tool evidence rows for one comparison pair."""
    pair_key = _pair_key(file_a, file_b)
    evidence: list[dict[str, Any]] = []
    for tool_id, data in tool_results.items():
        if "pairs" not in data:
            continue
        for pair in data.get("pairs", []):
            pair_file_a = str(pair.get("file_a") or "")
            pair_file_b = str(pair.get("file_b") or "")
            if _pair_key(pair_file_a, pair_file_b) != pair_key:
                continue
            evidence.append(
                {
                    "tool": tool_id,
                    "score": _coerce_float(pair.get("score")),
                    "file_a_percent": pair.get("file_a_percent"),
                    "file_b_percent": pair.get("file_b_percent"),
                    "report_url": pair.get("report_url") or data.get("report_url"),
                }
            )
            break
    return evidence


def _run_selected_external_tools(
    selected_tool_ids: list[str],
    submissions: dict[str, str],
    pairs: list[tuple],
) -> dict[str, dict[str, Any]]:
    """Run selected non-IntegrityDesk tools and preserve per-tool failures."""
    from src.backend.benchmark.runners.external_tool_runner import ExternalToolRunner

    runner = ExternalToolRunner(moss_user_id=_get_setting_secret("moss_user_id"))
    return runner.run_selected_tools(selected_tool_ids, submissions, pairs)


class UploadTooLargeError(Exception):
    """Raised when an upload violates the per-file size or line limits."""


def _extract_zip(
    zip_path: PathLib,
    target_dir: PathLib,
    skipped: list[dict[str, str]] | None = None,
) -> list[str]:
    """Extract the code files of an upload archive into ``target_dir``.

    Args:
        zip_path: The uploaded archive.
        target_dir: The job directory to extract into.
        skipped: When given, collects members that are not extracted (nested
            archives, unsupported file types). Folders and macOS metadata are
            not listed. They used to be dropped without a word, so a Canvas
            export of ``.cc`` files or per-student zips lost students silently.

    Returns:
        Paths of the extracted files.
    """
    extracted = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.namelist():
            # Windows PowerShell 5.1 ``Compress-Archive`` stores ``A1\alice\main.py``.
            # Read as one file name on Linux, it lost the student folders (one
            # student's files were paired against each other) and dependency folders.
            member_name = member.replace("\\", "/")
            if member_name.endswith("/"):
                continue
            member_path = PathLib(member_name)
            if _is_archive_junk(member_path):
                continue
            if _is_code_file(member_path.name):
                # Reject on the declared size and on the file count BEFORE
                # decompressing: the per-file limit used to be checked only after
                # ``src.read()`` had already inflated the whole member into memory.
                max_member_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
                declared = zf.getinfo(member).file_size
                if declared > max_member_bytes:
                    raise UploadTooLargeError(
                        f"File '{member_path.name}' is {declared / 1024 / 1024:.1f} MB, "
                        f"which exceeds the {settings.MAX_FILE_SIZE_MB} MB per-file limit."
                    )
                count_error = _check_submission_count(len(extracted) + 1)
                if count_error:
                    raise UploadTooLargeError(count_error)
                safe_parts = [
                    part
                    for part in member_path.parts
                    if part not in {"", ".", ".."} and not PathLib(part).is_absolute()
                ]
                relative_path = (
                    PathLib(*safe_parts) if safe_parts else PathLib(member_path.name)
                )
                target = _unique_child_path(target_dir, relative_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src:
                    payload = src.read(max_member_bytes + 1)
                # The 200 MB cap bounds the *compressed* archive only, so a tiny
                # zip can still expand into arbitrarily large submissions. Every
                # member therefore carries the same per-file limits a direct
                # upload does.
                error = _check_submission_size(member_path.name, payload)
                if error:
                    raise UploadTooLargeError(error)
                target.write_bytes(payload)
                extracted.append(str(target))
            else:
                _note_skipped_file(skipped, member)
    return extracted


#: Folders a student's project carries that are not their work: installed
#: packages (a virtualenv, ``node_modules``) and version-control internals.
#: Matched case-insensitively against the folders of an archive member.
_ARCHIVE_DEPENDENCY_DIRS = frozenset(
    {
        "node_modules",
        "bower_components",
        "site-packages",
        "venv",
        ".venv",
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
    }
)


def _is_archive_junk(member_path: PathLib) -> bool:
    """macOS Finder metadata, installed dependencies and version-control folders.

    ``__MACOSX/`` copies and ``._name`` resource forks carry code extensions, so
    they used to become extra binary "submissions" paired against every student.
    A student who zipped a whole project folder brought a virtualenv or
    ``node_modules``: thousands of library files that went over the per-upload
    file limit, rejecting the whole class, or joined that student's submission
    as code identical to any classmate who did the same.
    """
    if "__MACOSX" in member_path.parts or member_path.name.startswith("._"):
        return True
    return any(
        part.lower() in _ARCHIVE_DEPENDENCY_DIRS for part in member_path.parts[:-1]
    )


def _unique_child_path(root_dir: PathLib, relative_path: PathLib) -> PathLib:
    """Return a child path under root_dir without overwriting existing uploads."""
    target = root_dir / relative_path
    if not target.exists():
        return target

    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    counter = 2
    while True:
        candidate = parent / f"{stem}_{counter}{suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


_LONE_CARRIAGE_RETURN = re.compile(r"\r(?!\n)")


def _decode_submission(raw: bytes) -> str:
    """Decode an uploaded source file without silently losing its text.

    Files were read as UTF-8 with ``errors="ignore"``. A UTF-16 file (Visual
    Studio, PowerShell ``>``) became NUL-interleaved noise, so a student's exact
    copy saved as UTF-16 scored 0.08 against the original. UTF-16 is detected by
    its byte-order mark; non-UTF-8 bytes fall back to Windows-1252 rather than
    being dropped. A UTF-8 byte-order mark is removed here too: scoring strips one
    only at the start of a submission, so a BOM on the second file of a student
    folder survived the join and moved the AI score (0.176 to 0.136 in a probe).
    A lone carriage return (old Mac line endings) becomes a line break: nothing
    downstream splits on it, so such a file was one line, and a copy that opened
    with a ``#`` comment scored 0.0 against its original. CRLF is left alone.
    """
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
    return _LONE_CARRIAGE_RETURN.sub("\n", text)


def _student_folder_depth(paths: list[PathLib]) -> int:
    """How many wrapper folders sit above the student folders.

    The wrapper is the folder every file in a folder shares (``A1`` in
    ``A1/alice/main.py``). It used to be taken over all files, so one loose file
    at the top (``solution.py`` beside ``A1/alice/``) made it "" and the whole
    ``A1`` folder, every student, was joined into one submission. Loose files
    now count only when the shared folder holds files directly and no student
    subfolders (``alice/a.py`` beside ``alice.py``): that folder is then one
    student, as before.

    The wrapper is found one level at a time, so a loose file at any wrapper
    level is handled. Only the top level used to be: ``rubric.py`` beside
    ``submissions/A1/<student>/`` still joined the class into one ``A1.py``.

    A single folder beside loose files can still be one student's project with
    subfolders (``alice/src/main.py`` beside ``bob.py``). When the walk runs out
    of folders without finding students, it goes back to the first level that
    had loose files. It used to stop at ``alice/src``, splitting that project's
    files into separate submissions compared against each other.
    """
    depth = 0
    loose_depth: int | None = None  # first level with loose files
    inside = list(paths)  # files under the wrapper found so far
    while True:
        nested = [path for path in inside if len(path.parts) > depth + 1]
        folder_names = {path.parts[depth] for path in nested}
        if not folder_names and loose_depth is not None:
            return loose_depth
        if len(folder_names) != 1:
            return depth
        has_loose_files = len(nested) < len(inside)
        if has_loose_files and loose_depth is None:
            loose_depth = depth
        if has_loose_files and not any(len(path.parts) > depth + 2 for path in nested):
            return depth
        inside = nested
        depth += 1


def _student_folder_suffix(paths: list[PathLib], files: dict[PathLib, str]) -> str:
    """Extension for a student folder's joined submission: its main source language.

    It was the folder's most common extension, so ``Main.java`` beside ``build.sh``
    and ``run.sh`` became ``alice.sh`` and two headers beside one ``.cpp`` became
    ``.h``. The name picks the parser for the structural features, so the Java
    copy lost them and the C++ one was parsed as C. Files with a parser win, and
    among them the extension holding the most code; ties go to the first file.
    """
    parseable = [path for path in paths if language_for_filename(path.name)]
    weights: Counter[str] = Counter()
    for path in parseable or paths:
        weights[path.suffix.lower()] += len(files[path])
    return weights.most_common(1)[0][0]


def _read_files_from_dir(
    directory: PathLib,
    *,
    group_folders: bool = True,
    skipped: list[dict[str, str]] | None = None,
) -> dict[str, str]:
    """Read submissions; each student folder is one submission.

    Class ZIPs put each student in a folder (``alice/main.py``, ``alice/util.py``).
    Comparing file by file split one student into many submissions and paired a
    student's own files against each other, so, as MOSS and JPlag do, the files of
    a folder are joined into one submission named after it (``alice.py``). A
    wrapper folder shared by every file (``A1/alice/...``) is not a student, and
    files at the top level keep their file names.

    Files with no code (empty, or 10 characters or fewer) are not compared. When
    ``skipped`` is given, each such file that was a whole submission on its own
    is recorded there (reason ``"empty"``): that student used to vanish from the
    results without a word, while an empty file beside a student's other files
    is just left out of their submission.
    """
    files: dict[PathLib, str] = {}
    empty: list[PathLib] = []
    # One walk filtered by _is_code_file: globbing "*{ext}" per extension was
    # case-sensitive, so "Alice.PY" passed the upload check and was then dropped.
    for f in sorted(directory.rglob("*")):
        if not f.is_file() or not _is_code_file(f.name):
            continue
        # Reserved "starter" subdirectory holds instructor-provided templates;
        # those files must never be read back as student submissions (they
        # would inflate pair results). Only the job's own top-level folder is
        # reserved: a student who worked inside ``alice/starter/`` used to be
        # dropped from the analysis without a warning.
        relative = f.relative_to(directory)
        if relative.parts[0] == "starter":
            continue
        try:
            content = _decode_submission(f.read_bytes())
        except Exception as e:
            logger.warning(f"Skipping {f.name}: {e}")
            continue
        if len(content.strip()) > 10:
            files[relative] = content
        else:
            empty.append(relative)

    folders: dict[tuple[str, ...], list[PathLib]] = defaultdict(list)
    depth = 0
    if group_folders and files:
        depth = _student_folder_depth(list(files))
        for path in files:
            if len(path.parts) > depth + 1:
                folders[path.parts[: depth + 1]].append(path)
    if skipped is not None:
        for path in empty:
            in_student_folder = group_folders and len(path.parts) > depth + 1
            if in_student_folder and path.parts[: depth + 1] in folders:
                continue  # the student's other files are still compared
            skipped.append({"path": path.as_posix(), "reason": "empty"})

    submissions = {}
    grouped = {path for paths in folders.values() for path in paths}
    for path, content in files.items():
        if path not in grouped:
            submissions[_normalize_submission_name(directory / path, directory)] = (
                content
            )
    for folder, paths in folders.items():
        suffix = _student_folder_suffix(paths, files)
        base = "__".join(folder[depth:])
        name, counter = f"{base}{suffix}", 2
        while name in submissions:
            name, counter = f"{base}_{counter}{suffix}", counter + 1
        submissions[name] = "\n\n".join(files[path] for path in sorted(paths))
    return submissions


async def _store_benchmark_uploads(
    files: list[UploadFile], target_dir: PathLib
) -> dict[str, str]:
    """Store uploaded benchmark inputs, accepting either source files or zip archives."""
    for upload in files:
        if not upload.filename:
            continue

        filename = PathLib(upload.filename).name
        if not filename:
            continue

        destination = target_dir / filename
        destination.write_bytes(await upload.read())

        if filename.lower().endswith(".zip"):
            _extract_zip(destination, target_dir)

    # Benchmark datasets label individual files, so their folders stay apart.
    return _read_files_from_dir(target_dir, group_folders=False)


# Dataset location: All datasets are stored in data/datasets/
# Note: benchmark/data is a symlink to data/datasets/ for backward compatibility
DEFAULT_BENCHMARK_DATA_DIR = project_root.parent / "data" / "datasets"
BENCHMARK_DATA_DIR = DEFAULT_BENCHMARK_DATA_DIR
BENCHMARK_ARCHIVE_DATA_DIR = project_root.parent / "archive" / "unused_datasets"
BUILTIN_PAIR_DATASET_DIR = (
    project_root / "backend" / "benchmark" / "datasets" / "fixtures"
)
BUILTIN_PAIR_DATASET_IDS = {"clough_stevenson_style"}
PAIR_BENCHMARK_MAX_PAIRS = 400


def _benchmark_archive_enabled() -> bool:
    """Return true when local archived datasets should supplement the main data dir."""
    return BENCHMARK_DATA_DIR == DEFAULT_BENCHMARK_DATA_DIR


def _iter_benchmark_dataset_roots() -> list[PathLib]:
    """Return benchmark dataset roots in precedence order without duplicate ids."""
    roots: list[PathLib] = []
    seen: set[str] = set()
    for parent in (BENCHMARK_DATA_DIR, BENCHMARK_ARCHIVE_DATA_DIR):
        if parent == BENCHMARK_ARCHIVE_DATA_DIR and not _benchmark_archive_enabled():
            continue
        if not parent.exists():
            continue
        for item in sorted(parent.iterdir()):
            if item.is_dir() and item.name not in seen:
                roots.append(item)
                seen.add(item.name)
    return roots


def _resolve_benchmark_dataset_root(dataset_id: str) -> PathLib:
    """Resolve a dataset id to its preferred local root."""
    primary_root = BENCHMARK_DATA_DIR / dataset_id
    if primary_root.exists() or not _benchmark_archive_enabled():
        return primary_root

    archived_root = BENCHMARK_ARCHIVE_DATA_DIR / dataset_id
    if archived_root.exists():
        return archived_root
    return primary_root


def _label_to_clone_grade(label: Any, clone_type: Any = None) -> int:
    """Convert dataset labels into the benchmark's 0/2/3 clone scale."""
    try:
        numeric_label = int(label)
    except (TypeError, ValueError):
        numeric_label = 1 if str(label).strip().lower() in {"true", "yes"} else 0

    if numeric_label <= 0:
        return 0

    try:
        numeric_clone_type = int(clone_type)
    except (TypeError, ValueError):
        numeric_clone_type = 3

    if numeric_clone_type <= 1:
        return 3
    return max(2, min(3, numeric_clone_type))


def _write_pair_submission(
    submissions: dict[str, str], target_dir: PathLib, filename: str, code: str
) -> str:
    """Store one pair-based benchmark snippet and return its stable filename."""
    safe_name = PathLib(filename).name
    submissions[safe_name] = code
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / safe_name).write_text(code, encoding="utf-8")
    return safe_name


def _pair_label_value(pair: dict[str, Any]) -> int:
    """Return the normalized benchmark label for a pair record."""
    return _label_to_clone_grade(pair.get("label", 0), pair.get("clone_type"))


def _stable_pair_sort_key(dataset_id: str, pair: dict[str, Any]) -> str:
    """Return a deterministic pseudo-random sort key for benchmark pairs."""
    key = "|".join(
        [
            str(dataset_id or "custom"),
            str(pair.get("file_a", "")),
            str(pair.get("file_b", "")),
            str(pair.get("label", "")),
            str(pair.get("case_category", "")),
        ]
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _build_pair_sampling_audit(
    dataset_id: str,
    original_pairs: list[dict[str, Any]],
    selected_pairs: list[dict[str, Any]],
    *,
    balanced: bool,
) -> dict[str, Any]:
    """Describe how labeled benchmark pairs were selected for this run."""

    def counts_for(pairs: list[dict[str, Any]]) -> dict[str, Any]:
        positive = sum(1 for pair in pairs if _pair_label_value(pair) >= 2)
        negative = len(pairs) - positive
        categories = Counter(
            str(pair.get("case_category") or "unspecified") for pair in pairs
        )
        splits = Counter(str(pair.get("split") or "unspecified") for pair in pairs)
        return {
            "total_pairs": len(pairs),
            "positive_pairs": positive,
            "negative_pairs": negative,
            "class_balance_ratio": round(
                min(positive, negative) / max(positive, negative, 1), 4
            ),
            "case_categories": dict(sorted(categories.items())),
            "splits": dict(sorted(splits.items())),
        }

    original_counts = counts_for(original_pairs)
    selected_counts = counts_for(selected_pairs)
    warnings: list[str] = []
    blockers: list[str] = []
    if selected_counts["positive_pairs"] == 0 or selected_counts["negative_pairs"] == 0:
        blockers.append(
            "Selected benchmark sample lacks both positive and negative pairs."
        )
    if selected_counts["class_balance_ratio"] < 0.5:
        warnings.append("Selected benchmark sample is class-imbalanced.")
    if original_counts["class_balance_ratio"] < 0.5:
        warnings.append("Original dataset pair list is class-imbalanced.")

    synthetic_negative_datasets = {
        "CodeSimilarityDataset",
        "bigclonebench",
        "poolc_600k_python",
        "poj104",
        "xiangtan",
    }
    if dataset_id in synthetic_negative_datasets:
        warnings.append(
            "Negative pairs are generated by the loader; validate them before certification."
        )

    return {
        "dataset": dataset_id or "custom",
        "sampling_policy": (
            "deterministic_balanced_shuffle"
            if balanced
            else "deterministic_shuffle_unbalanced"
        ),
        "random_seed_source": "sha256(dataset,file_a,file_b,label,case_category)",
        "original": original_counts,
        "selected": selected_counts,
        "dropped_pairs": max(0, len(original_pairs) - len(selected_pairs)),
        "warnings": warnings,
        "blockers": blockers,
    }


def _select_reliable_explicit_pairs(
    dataset_id: str, explicit_pairs: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select a deterministic balanced labeled sample for benchmark scoring."""
    if not explicit_pairs:
        return [], _build_pair_sampling_audit(dataset_id, [], [], balanced=False)

    positives = [pair for pair in explicit_pairs if _pair_label_value(pair) >= 2]
    negatives = [pair for pair in explicit_pairs if _pair_label_value(pair) < 2]
    positives = sorted(
        positives, key=lambda pair: _stable_pair_sort_key(dataset_id, pair)
    )
    negatives = sorted(
        negatives, key=lambda pair: _stable_pair_sort_key(dataset_id, pair)
    )

    if positives and negatives:
        per_class = min(
            len(positives),
            len(negatives),
            max(1, PAIR_BENCHMARK_MAX_PAIRS // 2),
        )
        selected = positives[:per_class] + negatives[:per_class]
        balanced = True
    else:
        selected = sorted(
            explicit_pairs, key=lambda pair: _stable_pair_sort_key(dataset_id, pair)
        )[:PAIR_BENCHMARK_MAX_PAIRS]
        balanced = False

    selected = sorted(
        selected, key=lambda pair: _stable_pair_sort_key(f"{dataset_id}:eval", pair)
    )
    audit = _build_pair_sampling_audit(
        dataset_id, explicit_pairs, selected, balanced=balanced
    )
    return selected, audit


def _pair_language_extension(language: Any) -> str:
    """Return a source-code filename extension for a pair fixture language."""
    language_key = str(language or "python").strip().lower()
    return {
        "c": ".c",
        "c++": ".cpp",
        "cpp": ".cpp",
        "csharp": ".cs",
        "go": ".go",
        "java": ".java",
        "javascript": ".js",
        "python": ".py",
        "ruby": ".rb",
        "rust": ".rs",
        "typescript": ".ts",
    }.get(language_key, ".py")


def _load_pair_labeled_benchmark_dataset(
    dataset_id: str, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load datasets that already define explicit labeled comparison pairs."""
    dataset_root = _resolve_benchmark_dataset_root(dataset_id)
    if (dataset_root / "generated_pairs.jsonl").exists() or (
        dataset_id in BUILTIN_PAIR_DATASET_IDS
    ):
        return _load_synthetic_pair_dataset(dataset_root, target_dir)
    if dataset_id == "kaggle_student_code":
        return _load_kaggle_pair_dataset(dataset_root, target_dir)
    if dataset_id == "CodeSimilarityDataset":
        return _load_code_similarity_pair_dataset(dataset_root, target_dir)
    if dataset_id == "xiangtan":
        return _load_xiangtan_pair_dataset(dataset_root, target_dir)
    if dataset_id == "bigclonebench":
        return _load_bigclonebench_reduced_pair_dataset(dataset_root, target_dir)
    if dataset_id == "codexglue_clone":
        return _load_codexglue_pair_dataset(dataset_root, target_dir)
    if dataset_id == "poj104":
        return _load_poj104_pair_dataset(dataset_root, target_dir)
    if dataset_id == "poolc_600k_python":
        return _load_poolc_pair_dataset(dataset_root, target_dir)
    if dataset_id == "google_codejam":
        return _load_google_codejam_pair_dataset(dataset_root, target_dir)
    if dataset_id == "IR-Plag-Dataset":
        return _load_ir_plag_pair_dataset(dataset_root, target_dir)
    if dataset_id == "conplag":
        return _load_conplag_pair_dataset(dataset_root, target_dir)
    if dataset_id == "conplag_classroom_java":
        return _load_conplag_pair_dataset(dataset_root, target_dir)
    return {}, []


def _load_synthetic_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load generated synthetic clone/non-clone pairs from JSON."""
    raw_pairs = _read_generated_pair_items(dataset_root)
    if not raw_pairs:
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []

    for idx, item in enumerate(raw_pairs[:PAIR_BENCHMARK_MAX_PAIRS]):
        pair_id = str(item.get("id") or f"synthetic_{idx:05d}")
        extension_a = _pair_language_extension(item.get("language_a"))
        extension_b = _pair_language_extension(item.get("language_b"))
        file_a = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_a{extension_a}",
            str(item.get("code_a", "")),
        )
        file_b = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_b{extension_b}",
            str(item.get("code_b", "")),
        )
        explicit_pairs.append(
            {
                "file_a": file_a,
                "file_b": file_b,
                "label": _label_to_clone_grade(
                    item.get("label", 0), item.get("clone_type")
                ),
                "case_category": _pair_case_category(item),
                "split": _pair_split(item),
            }
        )

    return submissions, explicit_pairs


def _load_kaggle_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load Kaggle student plagiarism pairs from the labeled CSV."""
    csv_path = dataset_root / "cheating_dataset.csv"
    if not csv_path.exists():
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        for idx, row in enumerate(reader):
            if idx >= PAIR_BENCHMARK_MAX_PAIRS:
                break
            source_a = dataset_root / str(row.get("File_1", ""))
            source_b = dataset_root / str(row.get("File_2", ""))
            if not source_a.exists() or not source_b.exists():
                continue
            file_a = _write_pair_submission(
                submissions,
                target_dir,
                source_a.name,
                source_a.read_text(encoding="utf-8", errors="ignore"),
            )
            file_b = _write_pair_submission(
                submissions,
                target_dir,
                source_b.name,
                source_b.read_text(encoding="utf-8", errors="ignore"),
            )
            explicit_pairs.append(
                {
                    "file_a": file_a,
                    "file_b": file_b,
                    "label": _label_to_clone_grade(row.get("Label", 0)),
                }
            )

    return submissions, explicit_pairs


def _code_similarity_snippet_groups(dataset_root: PathLib) -> dict[str, list[PathLib]]:
    """Group CodeSimilarityDataset snippets by programming task."""
    metadata_csv = dataset_root / "full_metadata.csv"
    if not metadata_csv.exists():
        return {}

    groups: dict[str, list[PathLib]] = {}
    with metadata_csv.open("r", encoding="utf-8", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        for row in reader:
            problem_type = str(row.get("problem_type", "")).strip()
            filename = str(row.get("filename", "")).strip()
            if not problem_type or not filename:
                continue
            source = dataset_root / problem_type / "snippets" / filename
            if source.exists():
                groups.setdefault(problem_type, []).append(source)

    return {key: sorted(value) for key, value in groups.items() if len(value) >= 2}


def _load_code_similarity_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load CodeSimilarityDataset as same-task positives and cross-task negatives."""
    grouped = _code_similarity_snippet_groups(dataset_root)
    if not grouped:
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    max_each = PAIR_BENCHMARK_MAX_PAIRS // 2

    positive_count = 0
    for problem_type, files in grouped.items():
        if positive_count >= max_each:
            break
        for left_index, source_a in enumerate(files):
            if positive_count >= max_each:
                break
            for source_b in files[left_index + 1 :]:
                if positive_count >= max_each:
                    break
                pair_id = f"codesim_pos_{positive_count:05d}_{problem_type}"
                file_a = _write_pair_submission(
                    submissions,
                    target_dir,
                    f"{pair_id}_a.py",
                    source_a.read_text(encoding="utf-8", errors="ignore"),
                )
                file_b = _write_pair_submission(
                    submissions,
                    target_dir,
                    f"{pair_id}_b.py",
                    source_b.read_text(encoding="utf-8", errors="ignore"),
                )
                explicit_pairs.append(
                    {
                        "file_a": file_a,
                        "file_b": file_b,
                        "label": _label_to_clone_grade(1, 4),
                        "case_category": "true_positive",
                        "split": "test",
                    }
                )
                positive_count += 1

    group_items = list(grouped.items())
    negative_count = 0
    for left_index, (left_problem, left_files) in enumerate(group_items):
        if negative_count >= max_each:
            break
        for right_problem, right_files in group_items[left_index + 1 :]:
            if negative_count >= max_each:
                break
            for source_a in left_files:
                if negative_count >= max_each:
                    break
                for source_b in right_files:
                    if negative_count >= max_each:
                        break
                    pair_id = f"codesim_neg_{negative_count:05d}_{left_problem}_{right_problem}"
                    file_a = _write_pair_submission(
                        submissions,
                        target_dir,
                        f"{pair_id}_a.py",
                        source_a.read_text(encoding="utf-8", errors="ignore"),
                    )
                    file_b = _write_pair_submission(
                        submissions,
                        target_dir,
                        f"{pair_id}_b.py",
                        source_b.read_text(encoding="utf-8", errors="ignore"),
                    )
                    explicit_pairs.append(
                        {
                            "file_a": file_a,
                            "file_b": file_b,
                            "label": 0,
                            "case_category": "true_negative",
                            "split": "test",
                        }
                    )
                    negative_count += 1

    return submissions, explicit_pairs


def _load_google_codejam_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load Google Code Jam pairs from ground_truth.json."""
    gt_path = dataset_root / "ground_truth.json"
    submissions_dir = dataset_root / "submissions"
    if not gt_path.exists() or not submissions_dir.exists():
        return {}, []

    try:
        gt_data = json.loads(gt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []

    for pair_key, info in gt_data.items():
        if len(explicit_pairs) >= PAIR_BENCHMARK_MAX_PAIRS:
            break
        # Parse pair_key like "A_0_1" -> problem A, solutions 0 and 1
        parts = pair_key.split("_")
        if len(parts) != 3:
            continue
        problem, sol_a, sol_b = parts
        problem_dir = submissions_dir / f"problem_{problem}" / "python"
        source_a = problem_dir / f"solution_{sol_a}.py"
        source_b = problem_dir / f"solution_{sol_b}.py"
        if not source_a.exists() or not source_b.exists():
            continue

        plagiarism = info.get("plagiarism", False)
        pair_id = f"codejam_{problem}_{sol_a}_{sol_b}"
        source_a_code = source_a.read_text(encoding="utf-8", errors="ignore")
        source_b_code = source_b.read_text(encoding="utf-8", errors="ignore")
        file_a = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_a.py",
            source_a_code,
        )
        file_b = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_b.py",
            source_b_code,
        )
        explicit_pairs.append(
            {
                "file_a": file_a,
                "file_b": file_b,
                "label": _label_to_clone_grade(1 if plagiarism else 0),
                "case_category": "true_positive" if plagiarism else "true_negative",
            }
        )

    return submissions, explicit_pairs


def _load_ir_plag_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load IR-Plag dataset pairs: original vs plagiarized (positive), original vs non-plagiarized (negative)."""
    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []

    case_dirs = sorted(
        [d for d in dataset_root.iterdir() if d.is_dir() and d.name.startswith("case-")]
    )
    for case_dir in case_dirs:
        original_dir = case_dir / "original"
        plagiarized_dir = case_dir / "plagiarized"
        non_plagiarized_dir = case_dir / "non-plagiarized"

        if not (
            original_dir.exists()
            and plagiarized_dir.exists()
            and non_plagiarized_dir.exists()
        ):
            continue

        # Get original file (should be one per case)
        original_files = list(original_dir.glob("*.java"))
        if not original_files:
            continue
        original_file = original_files[0]  # Take first one
        original_code = original_file.read_text(encoding="utf-8", errors="ignore")
        original_submission = _write_pair_submission(
            submissions,
            target_dir,
            f"ir_plag_{case_dir.name}_original.java",
            original_code,
        )

        # Generate positive pairs: original vs each plagiarized variant
        for level_dir in sorted(plagiarized_dir.iterdir()):
            if not level_dir.is_dir():
                continue
            for variant_dir in sorted(level_dir.iterdir()):
                if not variant_dir.is_dir():
                    continue
                plag_files = list(variant_dir.glob("*.java"))
                for plag_file in plag_files:
                    if len(explicit_pairs) >= PAIR_BENCHMARK_MAX_PAIRS:
                        return submissions, explicit_pairs
                    plag_code = plag_file.read_text(encoding="utf-8", errors="ignore")

                    pair_id = f"ir_plag_{case_dir.name}_{level_dir.name}_{variant_dir.name}_{plag_file.stem}"
                    file_b = _write_pair_submission(
                        submissions,
                        target_dir,
                        f"{pair_id}_plagiarized.java",
                        plag_code,
                    )
                    explicit_pairs.append(
                        {
                            "file_a": original_submission,
                            "file_b": file_b,
                            "label": _label_to_clone_grade(1),  # Positive
                            "case_category": "true_positive",
                        }
                    )

        # Generate negative pairs: original vs each non-plagiarized
        for non_plag_dir in sorted(non_plagiarized_dir.iterdir()):
            if not non_plag_dir.is_dir():
                continue
            non_plag_files = list(non_plag_dir.glob("*.java"))
            for non_plag_file in non_plag_files:
                if len(explicit_pairs) >= PAIR_BENCHMARK_MAX_PAIRS:
                    return submissions, explicit_pairs
                non_plag_code = non_plag_file.read_text(
                    encoding="utf-8", errors="ignore"
                )

                pair_id = f"ir_plag_{case_dir.name}_nonplag_{non_plag_dir.name}_{non_plag_file.stem}"
                file_b = _write_pair_submission(
                    submissions,
                    target_dir,
                    f"{pair_id}_nonplagiarized.java",
                    non_plag_code,
                )
                explicit_pairs.append(
                    {
                        "file_a": original_submission,
                        "file_b": file_b,
                        "label": _label_to_clone_grade(0),  # Negative
                        "case_category": "true_negative",
                    }
                )

    return submissions, explicit_pairs


def _bigclonebench_reduced_groups(
    dataset_root: PathLib, max_files_per_group: int = 8
) -> dict[str, list[PathLib]]:
    """Group a bounded BigCloneBench reduced sample by functionality id."""
    reduced_root = dataset_root / "bcb_reduced"
    if not reduced_root.exists():
        return {}

    groups: dict[str, list[PathLib]] = {}
    for function_dir in sorted(
        path for path in reduced_root.iterdir() if path.is_dir()
    ):
        files: list[PathLib] = []
        for subdir_name in ("sample", "selected", "default"):
            subdir = function_dir / subdir_name
            if subdir.exists():
                for source_file in sorted(subdir.glob("*.java")):
                    files.append(source_file)
                    if len(files) >= max_files_per_group:
                        break
            if len(files) >= max_files_per_group:
                break
        if len(files) >= 2:
            groups[function_dir.name] = files

    return groups


def _load_bigclonebench_reduced_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load a balanced pair sample from BigCloneBench reduced functionality folders."""
    grouped = _bigclonebench_reduced_groups(dataset_root)
    if not grouped:
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    max_each = PAIR_BENCHMARK_MAX_PAIRS // 2

    positive_count = 0
    for function_id, files in grouped.items():
        if positive_count >= max_each:
            break
        for left_index, source_a in enumerate(files):
            if positive_count >= max_each:
                break
            for source_b in files[left_index + 1 :]:
                if positive_count >= max_each:
                    break
                pair_id = f"bcb_pos_{positive_count:05d}_{function_id}"
                file_a = _write_pair_submission(
                    submissions,
                    target_dir,
                    f"{pair_id}_a.java",
                    source_a.read_text(encoding="utf-8", errors="ignore"),
                )
                file_b = _write_pair_submission(
                    submissions,
                    target_dir,
                    f"{pair_id}_b.java",
                    source_b.read_text(encoding="utf-8", errors="ignore"),
                )
                explicit_pairs.append(
                    {
                        "file_a": file_a,
                        "file_b": file_b,
                        "label": _label_to_clone_grade(1, 4),
                        "case_category": "true_positive",
                        "split": "test",
                    }
                )
                positive_count += 1

    group_items = list(grouped.items())
    negative_count = 0
    for left_index, (left_function, left_files) in enumerate(group_items):
        if negative_count >= max_each:
            break
        for right_function, right_files in group_items[left_index + 1 :]:
            if negative_count >= max_each:
                break
            for source_a in left_files[:3]:
                if negative_count >= max_each:
                    break
                for source_b in right_files[:3]:
                    if negative_count >= max_each:
                        break
                    pair_id = (
                        f"bcb_neg_{negative_count:05d}_{left_function}_{right_function}"
                    )
                    file_a = _write_pair_submission(
                        submissions,
                        target_dir,
                        f"{pair_id}_a.java",
                        source_a.read_text(encoding="utf-8", errors="ignore"),
                    )
                    file_b = _write_pair_submission(
                        submissions,
                        target_dir,
                        f"{pair_id}_b.java",
                        source_b.read_text(encoding="utf-8", errors="ignore"),
                    )
                    explicit_pairs.append(
                        {
                            "file_a": file_a,
                            "file_b": file_b,
                            "label": 0,
                            "case_category": "true_negative",
                            "split": "test",
                        }
                    )
                    negative_count += 1

    return submissions, explicit_pairs


def _load_conplag_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load a balanced CONPLAG sample from labels.csv and version_1 directories."""
    if dataset_root.name == "conplag_classroom_java":
        dataset_root = BENCHMARK_DATA_DIR / "conplag"
    labels_csv = dataset_root / "versions" / "labels.csv"
    version_1_dir = dataset_root / "versions" / "version_1"

    if not (labels_csv.exists() and version_1_dir.exists()):
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    max_each = PAIR_BENCHMARK_MAX_PAIRS // 2

    try:
        with labels_csv.open("r", encoding="utf-8", newline="") as csv_file:
            rows = list(csv.DictReader(csv_file))
    except OSError:
        return {}, []

    positives = [row for row in rows if str(row.get("verdict", "")).strip() == "1"]
    negatives = [row for row in rows if str(row.get("verdict", "")).strip() != "1"]
    selected_rows = positives[:max_each] + negatives[:max_each]

    for idx, row in enumerate(selected_rows):
        sub1 = str(row.get("sub1", "")).strip()
        sub2 = str(row.get("sub2", "")).strip()
        problem = str(row.get("problem", "")).strip()
        verdict = str(row.get("verdict", "")).strip()
        if not sub1 or not sub2:
            continue

        pair_dir = version_1_dir / f"{sub1}_{sub2}"
        java_files = sorted(pair_dir.glob("*.java")) if pair_dir.exists() else []
        if len(java_files) != 2:
            continue

        source_a, source_b = java_files
        pair_id = f"conplag_{idx:05d}_{sub1}_{sub2}"
        file_a = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_a.java",
            source_a.read_text(encoding="utf-8", errors="ignore"),
        )
        file_b = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_b.java",
            source_b.read_text(encoding="utf-8", errors="ignore"),
        )
        explicit_pairs.append(
            {
                "file_a": file_a,
                "file_b": file_b,
                "label": _label_to_clone_grade(1 if verdict == "1" else 0),
                "case_category": "true_positive" if verdict == "1" else "true_negative",
                "problem": problem,
                "split": "test",
            }
        )

    return submissions, explicit_pairs


def _load_xiangtan_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load Xiangtan-style Java clone pairs and generate matched negatives."""
    pairs_csv = dataset_root / "pairs.csv"
    source_dir = dataset_root / "source"
    if not pairs_csv.exists() or not source_dir.exists():
        return {}, []

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    positive_originals: list[PathLib] = []
    behavior_signatures: dict[PathLib, str] = {}

    with pairs_csv.open("r", encoding="utf-8", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        for idx, row in enumerate(reader):
            if idx >= PAIR_BENCHMARK_MAX_PAIRS // 2:
                break

            clone_type = str(row.get("clone_type", "")).strip()
            type_dir = source_dir / clone_type if clone_type else source_dir
            source_a = type_dir / str(row.get("file1", ""))
            source_b = type_dir / str(row.get("file2", ""))
            if not source_a.exists() or not source_b.exists():
                continue

            pair_id = f"xiangtan_pos_{idx:05d}"
            source_a_code = source_a.read_text(encoding="utf-8", errors="ignore")
            source_b_code = source_b.read_text(encoding="utf-8", errors="ignore")
            behavior_signatures[source_a] = _java_behavior_signature(source_a_code)
            file_a = _write_pair_submission(
                submissions,
                target_dir,
                f"{pair_id}_a.java",
                source_a_code,
            )
            file_b = _write_pair_submission(
                submissions,
                target_dir,
                f"{pair_id}_b.java",
                source_b_code,
            )
            positive_originals.append(source_a)
            explicit_pairs.append(
                {
                    "file_a": file_a,
                    "file_b": file_b,
                    "label": _label_to_clone_grade(1, clone_type.replace("T", "")),
                    "case_category": "true_positive",
                    "split": "test",
                }
            )

    unique_originals = list(dict.fromkeys(positive_originals))
    target_negative_count = min(len(explicit_pairs), PAIR_BENCHMARK_MAX_PAIRS // 2)
    negative_count = 0
    for left_index, source_a in enumerate(unique_originals):
        if negative_count >= target_negative_count:
            break
        for source_b in unique_originals[left_index + 1 :]:
            if negative_count >= target_negative_count:
                break
            if source_a.stem.replace("_original", "") == source_b.stem.replace(
                "_original", ""
            ):
                continue
            if behavior_signatures.get(source_a) == behavior_signatures.get(source_b):
                continue

            pair_id = f"xiangtan_neg_{negative_count:05d}"
            file_a = _write_pair_submission(
                submissions,
                target_dir,
                f"{pair_id}_a.java",
                source_a.read_text(encoding="utf-8", errors="ignore"),
            )
            file_b = _write_pair_submission(
                submissions,
                target_dir,
                f"{pair_id}_b.java",
                source_b.read_text(encoding="utf-8", errors="ignore"),
            )
            explicit_pairs.append(
                {
                    "file_a": file_a,
                    "file_b": file_b,
                    "label": 0,
                    "case_category": "true_negative",
                    "split": "test",
                }
            )
            negative_count += 1

    return submissions, explicit_pairs


def _java_behavior_signature(code: str) -> str:
    """Return a name-insensitive Java signature for avoiding mislabeled negatives."""
    without_comments = re.sub(
        r"/\*.*?\*/|//.*?$", "", code, flags=re.DOTALL | re.MULTILINE
    )
    tokens = re.findall(r"[A-Za-z_]\w*|\d+|==|!=|<=|>=|&&|\|\||\S", without_comments)
    java_keywords = {
        "abstract",
        "assert",
        "boolean",
        "break",
        "byte",
        "case",
        "catch",
        "char",
        "class",
        "const",
        "continue",
        "default",
        "do",
        "double",
        "else",
        "enum",
        "extends",
        "final",
        "finally",
        "float",
        "for",
        "goto",
        "if",
        "implements",
        "import",
        "instanceof",
        "int",
        "interface",
        "long",
        "native",
        "new",
        "package",
        "private",
        "protected",
        "public",
        "return",
        "short",
        "static",
        "strictfp",
        "super",
        "switch",
        "synchronized",
        "this",
        "throw",
        "throws",
        "transient",
        "try",
        "void",
        "volatile",
        "while",
    }
    normalized = []
    for token in tokens:
        if re.fullmatch(r"\d+", token):
            normalized.append("NUM")
        elif token in {"for", "while", "do"}:
            normalized.append("ITERATIVE_BLOCK")
        elif re.fullmatch(r"[A-Za-z_]\w*", token) and token not in java_keywords:
            normalized.append("ID")
        else:
            normalized.append(token)
    return hashlib.sha256(" ".join(normalized).encode("utf-8")).hexdigest()


def _load_codexglue_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load a balanced sample from CodeXGLUE clone detection pairs."""
    hf_path = dataset_root / "huggingface"
    if not hf_path.exists():
        return {}, []

    from datasets import load_from_disk

    dataset = load_from_disk(str(hf_path))
    split = dataset["test"] if "test" in dataset else next(iter(dataset.values()))
    return _load_hf_binary_pair_rows(
        split,
        target_dir,
        prefix="codexglue",
        code_a_key="func1",
        code_b_key="func2",
        label_key="label",
        extension="java",
    )


def _load_poolc_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load a balanced sample from local PoolC Python clone-detection shards."""
    parquet_files = sorted((dataset_root / "data").glob("*.parquet"))
    if not parquet_files:
        return {}, []

    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        if importlib.util.find_spec("pyarrow") is None:
            raise ImportError(
                "PoolC parquet loading requires pyarrow. "
                "Run: ./venv/bin/pip install 'pyarrow<26'"
            ) from exc
        raise ImportError(
            f"pyarrow is installed but cannot be imported: {exc}. "
            "This repo pins numpy==1.26.3, and pyarrow 26+ requires numpy>=2, "
            "so install a compatible build: ./venv/bin/pip install 'pyarrow<26'"
        ) from exc

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    target_per_class = max(1, PAIR_BENCHMARK_MAX_PAIRS // 2)
    counts = {0: 0, 1: 0}

    for parquet_file in parquet_files:
        table = pq.ParquetFile(parquet_file)
        for batch in table.iter_batches(
            batch_size=1024, columns=["code1", "code2", "similar"]
        ):
            rows = batch.to_pylist()
            for item in rows:
                binary_label = 1 if bool(item.get("similar")) else 0
                if counts[binary_label] >= target_per_class:
                    if all(value >= target_per_class for value in counts.values()):
                        return submissions, explicit_pairs
                    continue

                code_a = str(item.get("code1", ""))
                code_b = str(item.get("code2", ""))
                if not code_a.strip() or not code_b.strip():
                    continue

                pair_id = f"poolc_{len(explicit_pairs):06d}"
                file_a = _write_pair_submission(
                    submissions, target_dir, f"{pair_id}_a.py", code_a
                )
                file_b = _write_pair_submission(
                    submissions, target_dir, f"{pair_id}_b.py", code_b
                )
                explicit_pairs.append(
                    {
                        "file_a": file_a,
                        "file_b": file_b,
                        "label": 3 if binary_label else 0,
                    }
                )
                counts[binary_label] += 1

    return submissions, explicit_pairs


def _load_hf_binary_pair_rows(
    rows: Any,
    target_dir: PathLib,
    prefix: str,
    code_a_key: str,
    code_b_key: str,
    label_key: str,
    extension: str,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Load a balanced positive/negative sample from pair-based HF rows."""
    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    target_per_class = max(1, PAIR_BENCHMARK_MAX_PAIRS // 2)
    counts = {0: 0, 1: 0}

    for idx, item in enumerate(rows):
        binary_label = 1 if bool(item.get(label_key)) else 0
        if counts[binary_label] >= target_per_class:
            if all(value >= target_per_class for value in counts.values()):
                break
            continue

        code_a = str(item.get(code_a_key, ""))
        code_b = str(item.get(code_b_key, ""))
        if not code_a.strip() or not code_b.strip():
            continue

        pair_id = f"{prefix}_{idx:06d}"
        file_a = _write_pair_submission(
            submissions, target_dir, f"{pair_id}_a.{extension}", code_a
        )
        file_b = _write_pair_submission(
            submissions, target_dir, f"{pair_id}_b.{extension}", code_b
        )
        explicit_pairs.append(
            {"file_a": file_a, "file_b": file_b, "label": 3 if binary_label else 0}
        )
        counts[binary_label] += 1

    return submissions, explicit_pairs


def _load_poj104_pair_dataset(
    dataset_root: PathLib, target_dir: PathLib
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Create balanced same-problem and different-problem POJ-104 pairs."""
    hf_path = dataset_root / "huggingface"
    if not hf_path.exists():
        return {}, []

    from datasets import load_from_disk

    dataset = load_from_disk(str(hf_path))
    by_label: dict[str, list[dict[str, Any]]] = {}
    preferred_splits = [
        name for name in ("test", "validation", "train") if name in dataset
    ]
    for split_name in preferred_splits or list(dataset.keys()):
        for item in dataset[split_name]:
            by_label.setdefault(str(item.get("label")), []).append(item)

    submissions: dict[str, str] = {}
    explicit_pairs: list[dict[str, Any]] = []
    labels = sorted(label for label, items in by_label.items() if len(items) >= 2)
    target_per_class = max(1, PAIR_BENCHMARK_MAX_PAIRS // 2)

    positive_count = 0
    while positive_count < target_per_class:
        made_progress = False
        for label in labels:
            if positive_count >= target_per_class:
                break
            items = by_label[label]
            pair_offset = positive_count // max(1, len(labels))
            left_index = (pair_offset * 2) % len(items)
            right_index = (left_index + 1) % len(items)
            if left_index == right_index:
                continue

            a, b = items[left_index], items[right_index]
            pair_id = f"poj104_pos_{positive_count:05d}"
            file_a = _write_pair_submission(
                submissions, target_dir, f"{pair_id}_a.c", str(a.get("code", ""))
            )
            file_b = _write_pair_submission(
                submissions, target_dir, f"{pair_id}_b.c", str(b.get("code", ""))
            )
            explicit_pairs.append({"file_a": file_a, "file_b": file_b, "label": 3})
            positive_count += 1
            made_progress = True
        if not made_progress:
            break

    for negative_count in range(target_per_class if len(labels) >= 2 else 0):
        left_label = labels[negative_count % len(labels)]
        right_label = labels[(negative_count + 1) % len(labels)]
        left_items = by_label[left_label]
        right_items = by_label[right_label]
        left_item = left_items[negative_count % len(left_items)]
        right_item = right_items[negative_count % len(right_items)]
        pair_id = f"poj104_neg_{negative_count:05d}"
        file_a = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_a.c",
            str(left_item.get("code", "")),
        )
        file_b = _write_pair_submission(
            submissions,
            target_dir,
            f"{pair_id}_b.c",
            str(right_item.get("code", "")),
        )
        explicit_pairs.append({"file_a": file_a, "file_b": file_b, "label": 0})

    return submissions, explicit_pairs


def _load_benchmark_dataset(dataset_id: str, target_dir: PathLib) -> dict[str, str]:
    """Load benchmark dataset and extract to target directory for comparison."""
    submissions = {}

    # Handle demo datasets
    if dataset_id.startswith("demo_"):
        dataset_dir = BENCHMARK_DATA_DIR / dataset_id
        if not dataset_dir.exists():
            logger.warning(f"Demo dataset not found: {dataset_dir}")
            return submissions

        metadata = {}
        metadata_file = dataset_dir / "metadata.json"
        if metadata_file.exists():
            try:
                metadata = json.loads(metadata_file.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning(
                    f"Error reading demo dataset metadata {metadata_file}: {exc}"
                )
        demo_language = metadata.get("language", "python")

        # For demo datasets, combine original and plagiarized files
        submissions = {}

        # Load original files
        original_dir = dataset_dir / "original"
        if original_dir.exists():
            for file_path in original_dir.glob("*"):
                normalized_name = _normalize_demo_filename(
                    file_path.name, demo_language, plagiarized=False
                )
                if file_path.is_file() and (
                    _is_code_file(file_path.name) or _is_code_file(normalized_name)
                ):
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="ignore")
                        submissions[normalized_name] = content
                    except Exception as e:
                        logger.warning(f"Error reading file {file_path}: {e}")

        # Load plagiarized files with modified names to distinguish them
        plagiarized_dir = dataset_dir / "plagiarized"
        if plagiarized_dir.exists():
            for file_path in plagiarized_dir.glob("*"):
                normalized_name = _normalize_demo_filename(
                    file_path.name, demo_language, plagiarized=True
                )
                if file_path.is_file() and (
                    _is_code_file(file_path.name) or _is_code_file(normalized_name)
                ):
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="ignore")
                        submissions[normalized_name] = content
                    except Exception as e:
                        logger.warning(f"Error reading file {file_path}: {e}")

        return submissions

    dataset_root = BENCHMARK_DATA_DIR / dataset_id
    metadata = _load_dataset_metadata(dataset_root)
    if metadata.get("exclude_from_benchmark"):
        logger.warning(f"Dataset {dataset_id} is marked as not benchmark-ready")
        return submissions

    dataset_dir = _resolve_benchmark_dataset_dir(dataset_id)
    if dataset_dir is None:
        logger.warning(f"Unknown dataset: {dataset_id}")
        return submissions

    try:
        from datasets import load_from_disk

        if dataset_dir.name in ["train", "test", "validation"]:
            ds = load_from_disk(str(dataset_dir))
            target_dir.mkdir(parents=True, exist_ok=True)

            max_samples = min(100, len(ds))
            for i, item in enumerate(ds):
                if i >= max_samples:
                    break

                for entry in _extract_code_entries_from_row(item, dataset_id, i):
                    filename = entry["filename"]
                    code = entry["code"]
                    (target_dir / filename).write_text(code, encoding="utf-8")
                    submissions[filename] = code
    except Exception as e:
        logger.error(f"Failed to load dataset {dataset_id}: {e}")

    if not submissions:
        for f in dataset_dir.rglob("*"):
            if not f.is_file() or not _is_code_file(f.name):
                continue
            try:
                content = f.read_text(encoding="utf-8", errors="ignore")
                if len(content.strip()) > 10:
                    storage_name = _normalize_submission_name(f, dataset_dir)
                    submissions[storage_name] = content
                    target_dir.mkdir(parents=True, exist_ok=True)
                    destination = target_dir / storage_name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy(f, destination)
            except Exception as e:
                logger.warning(f"Skipping {f.name}: {e}")

    return submissions


def _coerce_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _source_digests(submissions: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Full-text hash, line count and size per submission, for the report's provenance."""
    from src.backend.infrastructure.integrity_assessment_report import source_digest

    return {name: source_digest(text) for name, text in submissions.items()}


def _job_report_dir(job_id: str) -> PathLib:
    return REPORTS_DIR / job_id


def _job_metadata_path(job_id: str) -> PathLib:
    return _job_report_dir(job_id) / JOB_METADATA_FILENAME


def _build_job_summary(
    results: list[dict[str, Any]], threshold: float
) -> dict[str, Any]:
    suspicious_pairs = sum(
        1 for result in results if _coerce_float(result.get("score")) >= threshold
    )
    return {
        "total_pairs": len(results),
        "suspicious_pairs": suspicious_pairs,
    }


def _normalize_result(result: dict[str, Any]) -> dict[str, Any]:
    features = {}
    for name, value in (result.get("features") or {}).items():
        features[name] = round(_coerce_float(value), 3)
    contributions = {}
    for name, value in (result.get("contributions") or {}).items():
        contributions[name] = round(_coerce_float(value), 3)

    normalized = {
        "file_a": result.get("file_a", ""),
        "file_b": result.get("file_b", ""),
        "score": round(_coerce_float(result.get("score")), 3),
        "risk_level": result.get("risk_level") or result.get("risk") or "",
        "cohort_percentile": result.get("cohort_percentile"),
        "features": features,
        "contributions": contributions,
        "fusion_debug": result.get("fusion_debug") or {},
        "matching_blocks": result.get("matching_blocks") or [],
        "code_a": result.get("code_a"),
        "code_b": result.get("code_b"),
    }
    # Pair review decisions. They were dropped here, and every read and write
    # of a job passes through this function, so a decision vanished from the
    # job (and job.json) as soon as it was saved; the results page then showed
    # the job-level status on every pair.
    if result.get("review_status") in REVIEW_STATUSES:
        normalized["review_status"] = result["review_status"]
    if isinstance(result.get("review_notes"), str):
        normalized["review_notes"] = result["review_notes"]
    # Why a pair is held at the review score. Dropped here too, so the results
    # page never showed the "Held at review" badge or its reason.
    if result.get("review_hold") in REVIEW_HOLDS:
        normalized["review_hold"] = result["review_hold"]
    return normalized


def _normalize_submission_ai_result(entry: dict[str, Any]) -> dict[str, Any]:
    """Normalise a single per-submission AI detection result.

    Preserves the richer fields added by the new engine (signal_labels,
    flagged_lines, annotated_snippet) so the results page can display them.
    """
    signals = {
        name: round(_coerce_float(value), 3)
        for name, value in (entry.get("signals") or {}).items()
    }
    indicators = [
        str(indicator) for indicator in (entry.get("indicators") or []) if indicator
    ]
    signal_labels = {
        str(k): str(v) for k, v in (entry.get("signal_labels") or {}).items()
    }
    flagged_lines = [int(ln) for ln in (entry.get("flagged_lines") or []) if ln]
    # annotated_snippet: list of {line, text, flagged} — pass through as-is
    annotated_snippet = [
        {
            "line": int(item.get("line", 0)),
            "text": str(item.get("text", "")),
            "flagged": bool(item.get("flagged", False)),
        }
        for item in (entry.get("annotated_snippet") or [])
        if isinstance(item, dict)
    ]
    # code_metrics / evidence_patterns / signal_interpretations are produced
    # by the engine but were dropped here, leaving the results page's metrics
    # and evidence-pattern sections permanently empty. Pass them through so
    # professors can see the concrete lines and numbers behind a verdict.
    code_metrics = {
        str(k): (round(float(v), 3) if isinstance(v, (int, float)) else v)
        for k, v in (entry.get("code_metrics") or {}).items()
    }
    evidence_patterns = {
        str(k): [
            {
                "line": int(item.get("line", 0)) if isinstance(item, dict) else 0,
                "text": (
                    str(item.get("text", "")) if isinstance(item, dict) else str(item)
                ),
            }
            for item in (value or [])
        ]
        for k, value in (entry.get("evidence_patterns") or {}).items()
    }
    signal_interpretations = {
        str(k): str(v) for k, v in (entry.get("signal_interpretations") or {}).items()
    }

    return {
        "name": str(entry.get("name") or ""),
        "language": str(entry.get("language") or "python"),
        "ai_probability": round(_coerce_float(entry.get("ai_probability")), 3),
        "confidence": round(_coerce_float(entry.get("confidence")), 3),
        "method": str(entry.get("method") or "heuristic"),
        "model": str(entry.get("model") or ""),
        "status": str(entry.get("status") or "No clear signal"),
        "signals": signals,
        "signal_labels": signal_labels,
        "indicators": indicators[:6],
        "flagged_lines": flagged_lines[:30],
        "flagged_regions": (entry.get("flagged_regions") or [])[:10],
        "classifier": entry.get("classifier"),
        "annotated_snippet": annotated_snippet,
        "code_metrics": code_metrics,
        "evidence_patterns": evidence_patterns,
        "signal_interpretations": signal_interpretations,
        "error": str(entry.get("error") or ""),
    }


def _normalize_ai_detection(ai_detection: Any) -> dict[str, Any]:
    if not isinstance(ai_detection, dict):
        return {}

    submissions = [
        _normalize_submission_ai_result(entry)
        for entry in ai_detection.get("submissions", [])
        if isinstance(entry, dict)
    ]
    signal_summary = {}
    for name, data in (ai_detection.get("signal_summary") or {}).items():
        if not isinstance(data, dict):
            continue
        signal_summary[str(name)] = {
            "average": round(_coerce_float(data.get("average")), 3),
            "peak": round(_coerce_float(data.get("peak")), 3),
        }

    distribution = (
        ai_detection.get("distribution")
        if isinstance(ai_detection.get("distribution"), dict)
        else {}
    )

    return {
        "enabled": bool(ai_detection.get("enabled")),
        "threshold": round(
            _coerce_float(ai_detection.get("threshold"), AI_MEDIUM_RISK_THRESHOLD), 3
        ),
        "method": str(ai_detection.get("method") or "heuristic"),
        "status_message": str(ai_detection.get("status_message") or ""),
        "flagged_count": int(ai_detection.get("flagged_count") or 0),
        "total_files": int(ai_detection.get("total_files") or len(submissions)),
        "average_score": round(_coerce_float(ai_detection.get("average_score")), 3),
        "highest_score": round(_coerce_float(ai_detection.get("highest_score")), 3),
        "distribution": {
            "low": int(distribution.get("low") or 0),
            "medium": int(distribution.get("medium") or 0),
            "high": int(distribution.get("high") or 0),
        },
        "signal_summary": signal_summary,
        "highest_signal": str(ai_detection.get("highest_signal") or ""),
        "highest_signal_value": round(
            _coerce_float(ai_detection.get("highest_signal_value")), 3
        ),
        "calibration_confidence": (
            round(_coerce_float(ai_detection.get("calibration_confidence")), 3)
            if ai_detection.get("calibration_confidence") is not None
            else None
        ),
        "submissions": submissions,
    }


def _normalize_web_analysis(web_analysis: Any) -> dict[str, Any]:
    if not isinstance(web_analysis, dict):
        return {}

    submissions = []
    for entry in web_analysis.get("submissions", []):
        if not isinstance(entry, dict):
            continue
        sources = []
        for source in entry.get("sources", []):
            if not isinstance(source, dict):
                continue
            sources.append(
                {
                    "name": str(source.get("name") or ""),
                    "url": str(source.get("url") or ""),
                    "source": str(source.get("source") or ""),
                    "similarity": round(_coerce_float(source.get("similarity")), 3),
                }
            )
        source_counts = (
            entry.get("source_counts")
            if isinstance(entry.get("source_counts"), dict)
            else {}
        )
        submissions.append(
            {
                "name": str(entry.get("name") or ""),
                "max_similarity": round(_coerce_float(entry.get("max_similarity")), 3),
                "match_count": int(entry.get("match_count") or 0),
                "top_source": sources[0] if sources else None,
                "sources": sources,
                "source_counts": {
                    str(k): int(v or 0) for k, v in source_counts.items()
                },
            }
        )

    return {
        "enabled": bool(web_analysis.get("enabled")),
        "configured": bool(web_analysis.get("configured")),
        "status_message": str(web_analysis.get("status_message") or ""),
        "matched_submissions": int(web_analysis.get("matched_submissions") or 0),
        "highest_similarity": round(
            _coerce_float(web_analysis.get("highest_similarity")), 3
        ),
        "average_similarity": round(
            _coerce_float(web_analysis.get("average_similarity")), 3
        ),
        "source_totals": {
            str(k): int(v or 0)
            for k, v in (web_analysis.get("source_totals") or {}).items()
        },
        "submissions": submissions,
    }


def _normalize_job(job: dict[str, Any], from_disk: bool = False) -> dict[str, Any]:
    normalized = dict(job)
    job_id = normalized.get("id", "")
    threshold = _coerce_float(normalized.get("threshold"), 0.5)
    results = [_normalize_result(result) for result in normalized.get("results", [])]
    submissions = (
        normalized.get("submissions")
        if isinstance(normalized.get("submissions"), dict)
        else {}
    )
    file_count = normalized.get("file_count")
    try:
        file_count = int(file_count)
    except (TypeError, ValueError):
        file_count = 0

    normalized["threshold"] = threshold
    normalized["results"] = results
    # A similarity score is a ranking signal, not a probability of plagiarism
    # (see application/services/similarity_cohort). Attach the distribution the
    # pairs were ranked in so a reader can tell "0.88 in a class whose median is
    # 0.86" from "0.88 in a class whose median is 0.20". Scores are never
    # rescaled here. Rows loaded from the database already carry a context
    # computed against the full cohort, which a truncated page must not replace.
    if results and not isinstance(normalized.get("similarity_context"), dict):
        normalized["similarity_context"] = annotate_results(results)
    normalized["summary"] = (
        normalized.get("summary") if isinstance(normalized.get("summary"), dict) else {}
    )
    if not normalized["summary"]:
        normalized["summary"] = _build_job_summary(results, threshold)

    normalized["course_name"] = normalized.get("course_name") or "Unnamed Course"
    normalized["assignment_id"] = normalized.get("assignment_id")
    normalized["course_id"] = normalized.get("course_id")
    normalized["assignment_name"] = (
        normalized.get("assignment_name")
        or normalized["course_name"]
        or "Unnamed Assignment"
    )
    normalized["created_at"] = (
        normalized.get("created_at") or datetime.now().isoformat()
    )
    normalized["submissions"] = submissions
    normalized["file_count"] = (
        file_count
        or len(submissions)
        or len(
            {
                name
                for result in results
                for name in (result["file_a"], result["file_b"])
            }
        )
    )
    # Aliases the history table reads. The job dict carries ``file_count`` and
    # ``summary.suspicious_pairs``; the frontend's RawJob type expects
    # ``total_submissions`` / ``high_similarity_count``. Without these the
    # Submissions column always showed 0 and High Risk always showed "—".
    normalized["total_submissions"] = normalized["file_count"]
    normalized["high_similarity_count"] = int(
        normalized["summary"].get("suspicious_pairs") or 0
    )
    normalized["review_status"] = (
        normalized.get("review_status")
        if normalized.get("review_status") in REVIEW_STATUSES
        else "unreviewed"
    )
    normalized["review_notes"] = str(normalized.get("review_notes") or "")
    normalized["review_updated_at"] = normalized.get("review_updated_at")
    normalized["tenant_id"] = normalized.get("tenant_id")
    normalized["owner_user_id"] = normalized.get("owner_user_id")
    normalized["owner_user_email"] = normalized.get("owner_user_email")
    normalized["calibration_report"] = (
        normalized.get("calibration_report")
        if isinstance(normalized.get("calibration_report"), dict)
        else {}
    )
    normalized["reproducibility"] = (
        normalized.get("reproducibility")
        if isinstance(normalized.get("reproducibility"), dict)
        else {}
    )
    normalized["ai_text_trust"] = (
        normalized.get("ai_text_trust")
        if isinstance(normalized.get("ai_text_trust"), dict)
        else {}
    )
    normalized["ai_detection"] = _normalize_ai_detection(normalized.get("ai_detection"))
    normalized["web_analysis"] = _normalize_web_analysis(normalized.get("web_analysis"))

    report_dir = _job_report_dir(job_id)
    normalized["report_path"] = normalized.get("report_path") or str(
        report_dir / "report.html"
    )
    normalized["report_json_path"] = normalized.get("report_json_path") or str(
        report_dir / "report.json"
    )
    normalized["committee_report_path"] = normalized.get(
        "committee_report_path"
    ) or str(report_dir / "committee_report.html")

    if from_disk and normalized.get("status") in {"processing", "analyzing"}:
        normalized["status"] = "failed"
        normalized["error"] = (
            normalized.get("error")
            or "Analysis did not complete because the backend restarted before the check finished."
        )

    return normalized


def _persist_job(job_id: str) -> None:
    job = _jobs.get(job_id)
    if not job:
        return

    normalized = _normalize_job(job)
    _jobs[job_id] = normalized

    # New/updated jobs must appear in /api/jobs immediately, so drop any
    # cached per-user listings.
    _JOB_LIST_CACHE.clear()

    if normalized.get("guest"):
        # Guest jobs are deliberately ephemeral: skipping the metadata write
        # keeps them out of job recovery on restart, so a demo run can never
        # resurface in a workspace listing or be read back from disk.
        return

    metadata_path = _job_metadata_path(job_id)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    # Write then rename, so a concurrent poll never reads a half-written file.
    temp_path = metadata_path.with_name(f".{metadata_path.name}.{uuid.uuid4().hex}")
    temp_path.write_text(json.dumps(normalized, indent=2), encoding="utf-8")
    os.replace(temp_path, metadata_path)


def _persist_ai_detection_results(job_id: str, ai_detection: dict[str, Any]) -> None:
    """Persist AI detection results to the database.

    Writes one ``AIDetectionResult`` row per submission. Raises on failure
    so the caller can handle the error appropriately.
    """
    if not ai_detection or not job_id:
        return
    if _jobs.get(job_id, {}).get("guest"):
        # Guest demo results are report-only by design (no Job row exists for
        # them to satisfy the FK), so there is nothing to catalogue.
        return
    with SessionLocal() as db:
        existing = (
            db.query(AIDetectionResult)
            .filter(AIDetectionResult.job_id == job_id)
            .first()
        )
        if existing:
            return
        for entry in ai_detection.get("submissions", []):
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            db.add(
                AIDetectionResult(
                    job_id=job_id,
                    submission_name=str(entry.get("name") or "")[:500],
                    language=str(entry.get("language") or "python"),
                    ai_probability=_coerce_float(entry.get("ai_probability")),
                    confidence=_coerce_float(entry.get("confidence")),
                    method=str(entry.get("method") or "heuristic"),
                    model_name=str(entry.get("model") or "")[:500],
                    status=str(entry.get("status") or ""),
                    indicators=entry.get("indicators") or [],
                    signals=entry.get("signals") or {},
                    signal_labels=entry.get("signal_labels") or {},
                    flagged_lines=entry.get("flagged_lines") or [],
                    flagged_regions=entry.get("flagged_regions") or [],
                    classifier_details=entry.get("classifier"),
                )
            )
        db.commit()


def _update_job_status_in_db(
    job_id: str, status: str, error_message: str | None = None
) -> None:
    """Sync job status and timestamps to the database. Raises on failure."""
    db_status = _db_job_status(status)
    with SessionLocal() as db:
        db_job = db.query(Job).filter(Job.id == job_id).first()
        if not db_job:
            return
        db_job.status = db_status
        now = datetime.now(timezone.utc)
        if status == "analyzing" and not db_job.started_at:
            db_job.started_at = now
        if status == "completed":
            db_job.completed_at = now
        if status == "failed":
            db_job.failed_at = now
            if error_message:
                db_job.error_message = error_message[:2000]
        db.commit()


def _db_job_status(app_status: str) -> str:
    """Map in-app job status to the statuses allowed by the DB check constraint."""
    return {
        "analyzing": "processing",
        "queued": "queued",
        "processing": "processing",
        "completed": "completed",
        "failed": "failed",
        "cancelled": "cancelled",
    }.get(app_status, app_status)


# Ordered analysis stages surfaced to the upload page so professors can see
# exactly what the pipeline is doing while a job runs.
ANALYSIS_STAGE_LABELS: dict[str, str] = {
    "queued": "Queued for analysis",
    "reading_submissions": "Reading submissions",
    "building_pairs": "Building comparison plan",
    "external_tools": "Running external tools",
    "comparing_submissions": "Comparing submissions",
    "previous_terms": "Comparing with earlier offerings",
    "ai_detection": "Detecting AI-generated code",
    "external_scan": "Scanning external sources",
    "generating_reports": "Generating reports",
    "completed": "Analysis complete",
    "failed": "Analysis failed",
}

# Overall progress-bar percentage at which each stage starts.
ANALYSIS_STAGE_PERCENT: dict[str, float] = {
    "queued": 0.02,
    "reading_submissions": 0.06,
    "building_pairs": 0.12,
    "external_tools": 0.18,
    "comparing_submissions": 0.20,
    "previous_terms": 0.73,
    "ai_detection": 0.78,
    "external_scan": 0.86,
    "generating_reports": 0.94,
    "completed": 1.0,
}

# Pair comparison owns the widest slice of the bar: it is the only stage whose
# duration grows with the number of submissions.
COMPARISON_PERCENT_FLOOR = 0.20
COMPARISON_PERCENT_CEILING = 0.72
#: Same-stage progress (per-pair ticks) is written to job.json at most this
#: often. A Celery worker's progress only reaches the API through job.json, and
#: it used to be written on stage changes only, so the bar sat at the start of
#: "comparing submissions" for the whole comparison of a large class.
PROGRESS_PERSIST_INTERVAL_SECONDS = 2.0
_progress_persisted_at: dict[str, float] = {}


def _new_job_progress() -> dict[str, Any]:
    """Return the initial progress payload for a freshly accepted upload."""
    return {
        "stage": "queued",
        "label": ANALYSIS_STAGE_LABELS["queued"],
        "detail": "Upload received — waiting for the analysis worker",
        "percent": ANALYSIS_STAGE_PERCENT["queued"],
        "completed_units": None,
        "total_units": None,
        "unit": "",
        "current_pair": None,
        "plan": [],
        "updated_at": datetime.now().isoformat(),
    }


def _analysis_progress_plan(
    include_external_tools: bool, include_external_scan: bool
) -> list[dict[str, str]]:
    """Return the ordered stages a job will run, for the upload checklist.

    Args:
        include_external_tools: True when non-IntegrityDesk tools were selected.
        include_external_scan: True when external source scanning is enabled.

    Returns:
        List of ``{"stage": ..., "label": ...}`` dicts in execution order.
    """
    stage_keys = ["reading_submissions", "building_pairs"]
    if include_external_tools:
        stage_keys.append("external_tools")
    stage_keys.append("comparing_submissions")
    stage_keys.append("ai_detection")
    if include_external_scan:
        stage_keys.append("external_scan")
    stage_keys.append("generating_reports")
    return [{"stage": key, "label": ANALYSIS_STAGE_LABELS[key]} for key in stage_keys]


class _JobCancelled(Exception):
    """Raised when an admin cancelled the job mid-pipeline.

    Caught at the pipeline boundaries and translated into a clean
    ``cancelled`` exit — never into ``failed``, and never with an error
    stack. Doubles as the cooperative kill switch for Celery workers,
    where broker revoke cannot stop threads-pool tasks mid-flight.
    """

    def __init__(self, job_id: str) -> None:
        super().__init__(f"Job {job_id} was cancelled")
        self.job_id = job_id


def _job_cancelled(job_id: str) -> bool:
    """Return whether an admin cancelled *job_id*.

    Checks the database row first, then the job.json metadata file, so the
    flag works across API/worker processes and for jobs without a DB row.
    Never raises: cancellation is best-effort and must not break analysis
    on a database or disk hiccup.
    """
    try:
        with SessionLocal() as db:
            status = db.query(Job.status).filter(Job.id == job_id).scalar()
            if status is not None:
                return str(status) == "cancelled"
    except Exception:
        logger.debug(
            "Could not read cancel flag from DB for job %s", job_id, exc_info=True
        )
    try:
        metadata_path = _job_metadata_path(job_id)
        if metadata_path.exists():
            stored = json.loads(metadata_path.read_text(encoding="utf-8"))
            if (
                isinstance(stored, dict)
                and str(stored.get("status") or "") == "cancelled"
            ):
                return True
    except Exception:
        logger.debug(
            "Could not read cancel flag from disk for job %s", job_id, exc_info=True
        )
    return False


def _set_job_progress(
    job_id: str,
    stage: str,
    *,
    percent: float | None = None,
    detail: str = "",
    completed_units: int | None = None,
    total_units: int | None = None,
    unit: str = "",
    current_pair: dict[str, str] | None = None,
    plan: list[dict[str, str]] | None = None,
) -> None:
    """Publish live analysis progress for *job_id*.

    The upload page polls ``GET /api/jobs/{job_id}`` and renders whatever is
    stored under the job's ``progress`` key. In-memory state is always updated
    so the next poll sees the change immediately; job.json is rewritten when
    the stage changes and otherwise at most every
    ``PROGRESS_PERSIST_INTERVAL_SECONDS``, because pair-level ticks would
    write to disk on every comparison.

    Args:
        job_id: Job identifier whose progress should be updated.
        stage: Stage key from ``ANALYSIS_STAGE_LABELS``.
        percent: Overall completion in the 0.0-1.0 range. Defaults to the
            stage's entry percentage, or the previously reported value.
        detail: Human-readable description of the current work item.
        completed_units: Units finished inside the current stage.
        total_units: Total units expected in the current stage.
        unit: Unit name for the counters (for example ``"pairs"``).
        current_pair: Submission names currently being compared, if any.
        plan: Stage plan override; defaults to the plan already on the job.
    """
    job = _jobs.get(job_id)
    if not job:
        return

    previous = job.get("progress") if isinstance(job.get("progress"), dict) else {}
    if previous.get("stage") != stage and _job_cancelled(job_id):
        # Cooperative cancellation: an admin kill lands as a DB/job.json
        # flag (cross-process by design). Checked here — before recording
        # anything — so an aborted stage leaves no polluted progress behind.
        # Per-pair ticks reuse the stage and skip the lookup, so a long
        # comparison phase costs no extra queries.
        raise _JobCancelled(job_id)
    if percent is None:
        stage_floor = ANALYSIS_STAGE_PERCENT.get(stage, 0.0)
        if previous.get("stage") == stage:
            # Same stage: keep whatever real progress it has already reported.
            percent = _coerce_float(previous.get("percent"), stage_floor)
        else:
            # A stage change must advance the bar to that stage's own floor,
            # otherwise the label flips while the number stays on the previous
            # stage's value and the run looks frozen. max() keeps it monotonic.
            percent = max(_coerce_float(previous.get("percent"), 0.0), stage_floor)
    if plan is None:
        existing_plan = previous.get("plan")
        plan = existing_plan if isinstance(existing_plan, list) else []

    job["progress"] = {
        "stage": stage,
        "label": ANALYSIS_STAGE_LABELS.get(stage, stage.replace("_", " ").title()),
        "detail": detail,
        "percent": round(max(0.0, min(1.0, _coerce_float(percent))), 4),
        "completed_units": completed_units,
        "total_units": total_units,
        "unit": unit,
        "current_pair": current_pair,
        "plan": plan,
        "updated_at": datetime.now().isoformat(),
    }

    now = time.monotonic()
    if (
        previous.get("stage") != stage
        or now - _progress_persisted_at.get(job_id, 0.0) >= PROGRESS_PERSIST_INTERVAL_SECONDS
    ):
        _progress_persisted_at[job_id] = now
        try:
            _persist_job(job_id)
        except Exception:
            logger.warning("Could not persist progress for job %s", job_id)


def _tool_display_name(tool_id: str) -> str:
    """Return the human-readable label for a benchmark tool identifier."""
    return BENCHMARK_TOOL_METADATA.get(tool_id, {}).get(
        "name", tool_id.replace("-", " ").title()
    )


def _pair_progress_callback(job_id: str) -> Callable[[int, int, str, str], None]:
    """Build a callback that maps per-pair comparison ticks onto job progress.

    Args:
        job_id: Job the comparison belongs to.

    Returns:
        Callable accepting ``(completed, total, file_a, file_b)``.
    """

    def report(completed: int, total: int, file_a: str, file_b: str) -> None:
        """Record one finished pair on the job's progress payload."""
        ratio = max(0.0, min(1.0, (completed / total) if total else 1.0))
        _set_job_progress(
            job_id,
            "comparing_submissions",
            percent=COMPARISON_PERCENT_FLOOR
            + (COMPARISON_PERCENT_CEILING - COMPARISON_PERCENT_FLOOR) * ratio,
            detail=f"{file_a} vs {file_b}",
            completed_units=completed,
            total_units=total,
            unit="pairs",
            current_pair={"file_a": file_a, "file_b": file_b},
        )

    return report


def _resolve_default_tenant_id(db) -> str | None:
    """Return the first existing tenant ID, or None if no tenants exist."""
    fallback = db.query(Tenant).first()
    return fallback.id if fallback else None


def _persist_report_record(
    job_id: str,
    report_type: str,
    format: str,
    file_path: str,
    tenant_id: str | None = None,
) -> None:
    """Create a Report row in the database for a generated report file."""
    from pathlib import Path as PathLib

    if _jobs.get(job_id, {}).get("guest"):
        # Guest demo reports exist as files only, for the download buttons
        # during the session; they are swept with it and never catalogued.
        return

    p = PathLib(file_path)
    file_size = p.stat().st_size if p.exists() else None
    with SessionLocal() as db:
        if not tenant_id:
            tenant_id = _resolve_default_tenant_id(db)
        if not tenant_id:
            logger.warning("Report record skipped for %s — no tenant", job_id)
            return
        db.add(
            Report(
                tenant_id=tenant_id,
                job_id=job_id,
                report_type=report_type,
                format=format,
                version="1.0",
                status="completed",
                file_path=str(file_path),
                file_size_bytes=file_size,
                generated_at=datetime.now(timezone.utc),
            )
        )
        db.commit()


def _atomic_write(target: Path, data: bytes) -> None:
    """Write data to target atomically via a temp file + rename.

    Prevents partial writes and concurrent corruption.
    """
    import tempfile

    tmp = tempfile.NamedTemporaryFile(
        dir=str(target.parent), delete=False, suffix=".tmp"
    )
    try:
        tmp.write(data)
        tmp.flush()
        import os

        os.fsync(tmp.fileno())
        tmp.close()
        os.replace(tmp.name, str(target))
    except Exception:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise


def _resolve_cached_report(job_id: str, report_type: str, fmt: str) -> Path | None:
    """Return the file path if a completed report of this type/format exists, else None."""
    from pathlib import Path as PathLib

    with SessionLocal() as db:
        record = (
            db.query(Report)
            .filter(
                Report.job_id == job_id,
                Report.report_type == report_type,
                Report.format == fmt,
                Report.status == "completed",
            )
            .order_by(Report.generated_at.desc())
            .first()
        )
        if record and record.file_path:
            p = PathLib(record.file_path)
            if p.exists():
                return p
    return None


def _recover_job_from_report(
    job_id: str, *, store: bool = True
) -> dict[str, Any] | None:
    report_json_path = _job_report_dir(job_id) / "report.json"
    if not report_json_path.exists():
        return None

    try:
        report_data = json.loads(report_json_path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception(
            f"Failed to recover job metadata for {job_id} from report.json"
        )
        return None

    report_pairs = report_data.get("comparisons") or report_data.get("pairs") or []
    report_submissions = (
        report_data.get("submissions")
        if isinstance(report_data.get("submissions"), dict)
        else {}
    )
    results = [
        _normalize_result(
            {
                "file_a": comparison.get("file_a", ""),
                "file_b": comparison.get("file_b", ""),
                "score": comparison.get("score")
                or comparison.get("similarity_score", 0),
                "risk_level": comparison.get("risk")
                or comparison.get("risk_level")
                or "",
                "features": comparison.get("features")
                or comparison.get("engine_scores")
                or {},
                "contributions": comparison.get("contributions") or {},
                "matching_blocks": comparison.get("matching_blocks") or [],
                "fusion_debug": comparison.get("fusion_debug") or {},
                "code_a": comparison.get("code_a")
                or report_submissions.get(comparison.get("file_a", ""), ""),
                "code_b": comparison.get("code_b")
                or report_submissions.get(comparison.get("file_b", ""), ""),
            }
        )
        for comparison in report_pairs
    ]
    threshold = _coerce_float(report_data.get("threshold"), 0.5)
    title = (
        str(report_data.get("title") or "")
        .replace("IntegrityDesk Report -", "")
        .strip()
    )
    assignment_name = (
        str(report_data.get("assignment_name") or "").strip()
        or title
        or f"Recovered Assignment {job_id}"
    )
    course_name = str(report_data.get("course_name") or "").strip() or assignment_name
    file_names = {
        name
        for result in results
        for name in (result["file_a"], result["file_b"])
        if name
    }

    recovered_job = _normalize_job(
        {
            "id": job_id,
            "course_name": course_name,
            "assignment_name": assignment_name,
            "threshold": threshold,
            "status": "completed",
            "created_at": report_data.get("generated") or datetime.now().isoformat(),
            "file_count": len(file_names),
            "results": results,
            "summary": _build_job_summary(results, threshold),
            "report_path": str(_job_report_dir(job_id) / "report.html"),
            "report_json_path": str(report_json_path),
            "committee_report_path": str(
                _job_report_dir(job_id) / "committee_report.html"
            ),
            "submissions": {},
            "ai_detection": report_data.get("ai_detection", {}),
            "web_analysis": report_data.get("web_analysis", {}),
            "review_status": "unreviewed",
            "review_notes": "",
            "review_updated_at": None,
        }
    )
    if store:
        _jobs[job_id] = recovered_job
        _persist_job(job_id)
    return recovered_job


def _load_persisted_job(
    job_id: str, *, mark_interrupted: bool = True, store: bool = True
) -> dict[str, Any] | None:
    """Load job.json into the cache.

    ``mark_interrupted`` turns a stored "processing" status into "failed": right
    for a cold load after a restart, wrong for the poll-time refresh of a job
    that is still running here or in a worker, which it used to fail mid-run.
    ``store=False`` only reads: the poll-time refresh must not write a copy it
    read back into the cache or job.json while the analysis is updating them.
    """
    metadata_path = _job_metadata_path(job_id)
    if metadata_path.exists():
        try:
            stored_job = json.loads(metadata_path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception(f"Failed to read persisted job metadata for {job_id}")
        else:
            stored_job["id"] = job_id
            normalized = _normalize_job(stored_job, from_disk=mark_interrupted)
            if store:
                _jobs[job_id] = normalized
                _persist_job(job_id)
            return normalized

    return _recover_job_from_report(job_id, store=store)


#: Lifecycle order of job statuses. The poll-time refresh in ``_get_job``
#: adopts a re-read copy only when it has moved further along than the cached
#: one (unknown statuses count as earliest).
_JOB_STATUS_RANK: dict[str, int] = {
    "queued": 0,
    "processing": 1,
    "analyzing": 1,
    "completed": 2,
    "failed": 2,
    "cancelled": 2,
}


def _job_status_rank(status: Any) -> int:
    """Return the lifecycle position of a job status (unknown = earliest)."""
    return _JOB_STATUS_RANK.get(str(status or "").strip().lower(), 0)


def _progress_updated_at(job: dict[str, Any]) -> str:
    """Return the progress timestamp that breaks same-rank refresh ties."""
    progress = job.get("progress")
    return str(progress.get("updated_at") or "") if isinstance(progress, dict) else ""


def _read_job_status_from_db(job_id: str) -> str | None:
    """Read only a job's status column — the cheap poll-time probe.

    Guest jobs deliberately skip the job.json metadata write, so the
    database row is their only cross-process channel. Probing the single
    column keeps a once-per-second poll from paying for a full job
    reconstruction while nothing has changed.

    Args:
        job_id: Job identifier whose status should be read.

    Returns:
        The stored status, or None when the row is unreadable.
    """
    try:
        with SessionLocal() as db:
            return db.query(Job.status).filter(Job.id == job_id).scalar()
    except Exception:
        logger.warning("Could not read status for job %s", job_id, exc_info=True)
        return None


def _get_job(job_id: str) -> dict[str, Any] | None:
    """Return a job's dict, refreshing the in-memory copy from disk/DB.

    The analysis usually belongs to a Celery worker — another process that
    advances job.json (non-guest jobs) and the jobs row but can never mutate
    this process's ``_jobs`` cache. A poll against a cached job that is
    still open therefore has to re-read, or ``GET /api/jobs/{id}`` reports
    "queued" forever and the upload page never leaves "Queued for
    analysis" after the worker has finished. Equal-rank progress is adopted
    only when it is newer: an inline run in this process owns the fresher
    dict and must not be clobbered by an older on-disk snapshot.

    Args:
        job_id: Job identifier to look up.

    Returns:
        The job dict, or None when no copy of the job exists anywhere.
    """
    if job_id in _jobs:
        cached = _normalize_job(_jobs[job_id])
        if _job_status_rank(cached.get("status")) < _JOB_STATUS_RANK["completed"]:
            refreshed = _load_persisted_job(
                job_id, mark_interrupted=False, store=False
            )
            if refreshed is None and _job_status_rank(
                _read_job_status_from_db(job_id)
            ) > _job_status_rank(cached.get("status")):
                # No job.json (guest jobs skip it by design): only pay for
                # the full database reconstruction once the row advanced.
                refreshed = _load_job_from_db(job_id)
            if refreshed is not None and (
                _job_status_rank(refreshed.get("status"))
                > _job_status_rank(cached.get("status"))
                or (
                    _job_status_rank(refreshed.get("status"))
                    == _job_status_rank(cached.get("status"))
                    and _progress_updated_at(refreshed) > _progress_updated_at(cached)
                )
            ):
                # Merge, not replace: the re-read copy is a status/results
                # refresh, not an identity. The guest flag and owner id live
                # only in memory — no database column holds them — and
                # _normalize_job stamps an explicit None onto re-read copies,
                # so an empty owner must never erase the one the cache holds
                # or _job_is_accessible denies the polling session and its
                # completion poll turns into a 404.
                merged = {**cached, **refreshed}
                if not merged.get("owner_user_id"):
                    merged["owner_user_id"] = cached.get("owner_user_id")
                _jobs[job_id] = merged
                return merged
        # Nothing newer was adopted, so the cache is left alone: an in-process
        # analysis may have finished while this poll was reading, and writing
        # the snapshot back lost its completed result (the job then polled as
        # "processing" forever).
        return cached
    loaded = _load_persisted_job(job_id)
    if loaded:
        return loaded
    # DB fallback so results/[id] page can load jobs persisted via ORM (B1)
    return _load_job_from_db(job_id)


def _read_job_submission_sources(job_id: str, subs: list[Any]) -> dict[str, str]:
    """Read stored source code for a job's submissions from disk.

    Attempts to locate the uploaded files under the job's upload directory,
    matching by stored name (a normalized relative path). Falls back to
    ``storage_path``/``file_paths`` columns when the file is not under the
    default upload directory, so the results/[id] page can always render
    source code even after a full reload from the database.

    Args:
        job_id: The job identifier used to locate its upload directory.
        subs: Submission ORM rows for the job.

    Returns:
        Mapping of submission name to concatenated source content.
    """
    sources: dict[str, str] = {}
    job_dir = UPLOADS_DIR / job_id
    on_disk: dict[str, str] = {}
    if job_dir.exists():
        try:
            # Jobs analysed before student folders were grouped stored one
            # submission per file; their names still resolve here.
            on_disk = {
                **_read_files_from_dir(job_dir, group_folders=False),
                **_read_files_from_dir(job_dir),
            }
        except Exception:
            logger.warning(f"Failed to read sources for job {job_id} from disk")

    for sub in subs:
        sub_name = sub.name
        if sub_name in on_disk:
            sources[sub_name] = on_disk[sub_name]
            continue

        content_parts: list[str] = []
        for path in [sub.storage_path, *list(sub.file_paths or [])]:
            if not path:
                continue
            p = PathLib(path)
            if not p.exists():
                p = job_dir / str(path).lstrip("/")
            if p.is_file():
                try:
                    content_parts.append(_decode_submission(p.read_bytes()))
                except Exception:
                    logger.warning(f"Failed to read submission source {path}")
            elif p.is_dir():
                content_parts.extend(_read_files_from_dir(p).values())
        sources[sub_name] = "\n".join(content_parts)

    return sources


def _load_job_from_db(job_id: str) -> dict[str, Any] | None:
    """Minimal loader for jobs persisted to the database via the ORM wiring.

    Reconstructs a dict shape compatible with the in-memory job format
    so the results/[id] frontend page and existing endpoints can render it.
    """
    try:
        with SessionLocal() as db:
            db_job = db.query(Job).filter(Job.id == job_id).first()
            if not db_job:
                return None

            subs = (
                db.query(Submission)
                .filter(Submission.job_id == job_id)
                .order_by(Submission.created_at)
                .all()
            )
            sim_results = (
                db.query(SimilarityResult)
                .filter(SimilarityResult.job_id == job_id)
                .order_by(SimilarityResult.similarity_score.desc())
                .limit(200)
                .all()
            )

            submissions = _read_job_submission_sources(job_id, subs)

            job_dict: dict[str, Any] = {
                "id": job_id,
                "status": db_job.status or "completed",
                "assignment_id": (
                    str(db_job.assignment_id) if db_job.assignment_id else None
                ),
                "assignment_name": db_job.name or f"Job {job_id}",
                "threshold": (
                    float(db_job.threshold) if db_job.threshold is not None else 0.5
                ),
                "file_count": db_job.total_submissions or len(subs),
                "created_at": (
                    db_job.created_at.isoformat() if db_job.created_at else None
                ),
                "tenant_id": db_job.tenant_id,
                "results": [
                    {
                        "file_a": r.submission_a_id,
                        "file_b": r.submission_b_id,
                        "score": (
                            float(r.similarity_score)
                            if r.similarity_score is not None
                            else 0.0
                        ),
                        # The live bands (_risk_level); hard-coded 0.70/0.50
                        # here relabelled pairs once a job was reloaded.
                        "risk_level": _risk_level(float(r.similarity_score or 0)),
                        "confidence": (
                            float(r.confidence_level)
                            if r.confidence_level is not None
                            else None
                        ),
                        "verdict": r.verdict,
                        "matching_blocks": r.matching_blocks or [],
                        "features": r.algorithm_scores or {},
                        "external_evidence": (r.algorithm_scores or {}).get(
                            "external_evidence", {}
                        ),
                        "review_status": r.review_status or "unreviewed",
                        "review_notes": r.review_notes or "",
                        "code_a": submissions.get(r.submission_a_id, ""),
                        "code_b": submissions.get(r.submission_b_id, ""),
                    }
                    for r in sim_results
                ],
                "submissions": submissions,
                "summary": {
                    "total_pairs": len(sim_results),
                    "suspicious_pairs": sum(
                        1
                        for r in sim_results
                        if float(r.similarity_score or 0)
                        >= (
                            float(db_job.threshold)
                            if db_job.threshold is not None
                            else 0.5
                        )
                    ),
                },
                # Aliases the history table reads (see _normalize_job).
                "total_submissions": db_job.total_submissions or len(subs),
                "high_similarity_count": sum(
                    1
                    for r in sim_results
                    if float(r.similarity_score or 0)
                    >= (
                        float(db_job.threshold) if db_job.threshold is not None else 0.5
                    )
                ),
                "review_status": "unreviewed",
                "review_notes": "",
                "submission_count": len(subs),
                "review_summary": (
                    {(s.review_status or "unreviewed"): 0 for s in sim_results}
                    if sim_results
                    else {}
                ),
            }

            # Percentiles must be computed against the whole cohort: the results
            # above are capped at 200 rows, so ranking a pair inside that page
            # would compare it with the top slice only.
            cohort_scores = [
                float(row[0])
                for row in db.query(SimilarityResult.similarity_score)
                .filter(SimilarityResult.job_id == job_id)
                .all()
                if row[0] is not None
            ]
            if cohort_scores:
                job_dict["similarity_context"] = annotate_results(
                    job_dict["results"], scores=cohort_scores
                )
                # Counts come from the whole cohort, not the 200-row page.
                threshold = job_dict["threshold"]
                flagged = sum(1 for score in cohort_scores if score >= threshold)
                job_dict["summary"]["total_pairs"] = len(cohort_scores)
                job_dict["summary"]["suspicious_pairs"] = flagged
                job_dict["high_similarity_count"] = flagged
            # Derived from the pairs' decisions; it was reset to "unreviewed".
            job_dict["review_status"] = _derive_job_review_status(
                job_dict["results"], job_dict["threshold"]
            )

            # Compute actual review counts from DB
            if sim_results:
                review_summary = {}
                for s in sim_results:
                    st = s.review_status or "unreviewed"
                    review_summary[st] = review_summary.get(st, 0) + 1
                job_dict["review_summary"] = review_summary

            job_dict = _enrich_job_from_report(job_dict, job_id)
            _jobs[job_id] = job_dict
            return job_dict
    except Exception:
        logger.exception(f"_load_job_from_db failed for {job_id}")
        return None


def _enrich_job_from_report(job_dict: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Merge richer data from the on-disk report.json into a DB-loaded job (for C)."""
    try:
        report_path = REPORTS_DIR / job_id / "report.json"
        if report_path.exists():
            data = json.loads(report_path.read_text(encoding="utf-8"))
            # Merge common rich fields the results page expects
            for key in (
                "summary",
                "calibration_report",
                "reproducibility",
                "ai_detection",
                "web_analysis",
                "ai_text_trust",
                "assignment_mode",
                "assignment_mode_name",
            ):
                if key in data and key not in job_dict:
                    job_dict[key] = data[key]
            if "external_tool_results" in data:
                job_dict["external_tool_results"] = data["external_tool_results"]
            if "pairs" in data:
                # Prefer the full rich pairs from the generated report (best for Results page)
                job_dict["results"] = data["pairs"]
    except Exception:
        logger.debug("Report pairs unavailable", exc_info=True)
    return job_dict


def _extract_ai_evidence_patterns(code: str, language: str) -> dict[str, Any]:
    """Extract AI-specific code patterns that indicate AI generation.

    Returns evidence patterns found in the code.
    """
    import re

    patterns_found = {
        "docstring_patterns": [],
        "comment_patterns": [],
        "type_hint_patterns": [],
        "exception_handling": [],
        "logging_statements": [],
        "import_patterns": [],
    }

    lines = code.splitlines()

    # Docstring patterns (AI often adds docstrings to every function)
    docstring_pattern = r'^\s*("""[\s\S]*?"""|\'\'\'[\s\S]*?\'\'\')'
    for i, line in enumerate(lines):
        if re.search(docstring_pattern, line):
            patterns_found["docstring_patterns"].append(
                {"line": i + 1, "text": line.strip()[:80]}
            )

    # Comment patterns (AI uses formal, generic comments)
    comment_patterns = [
        r"#\s*(Let's|Let us|We can|We will|We need to)",
        r"#\s*(Here we|Here is|Here's|This function|This method|This class)",
        r"#\s*(Initialize|Create|Define|Set up|Configure)",
    ]
    for i, line in enumerate(lines):
        for pattern in comment_patterns:
            if re.search(pattern, line):
                patterns_found["comment_patterns"].append(
                    {"line": i + 1, "text": line.strip()[:80]}
                )
                break

    # Type hints (AI heavily uses type hints)
    type_hint_pattern = r":\s*(Optional|Union|Dict|List|Tuple|Set|Any)\[|->.*:"
    for i, line in enumerate(lines):
        if re.search(type_hint_pattern, line):
            patterns_found["type_hint_patterns"].append(
                {"line": i + 1, "text": line.strip()[:80]}
            )

    # Exception handling (AI uses explicit exception handling)
    exception_pattern = (
        r"raise\s+(ValueError|TypeError|Exception|RuntimeError|KeyError)\s*\("
    )
    for i, line in enumerate(lines):
        if re.search(exception_pattern, line):
            patterns_found["exception_handling"].append(
                {"line": i + 1, "text": line.strip()[:80]}
            )

    # Logging statements
    logging_pattern = r"logging\.(debug|info|warning|error|critical)\s*\("
    for i, line in enumerate(lines):
        if re.search(logging_pattern, line):
            patterns_found["logging_statements"].append(
                {"line": i + 1, "text": line.strip()[:80]}
            )

    # Import patterns (AI uses many standard imports)
    import_pattern = r"^import\s+|^from\s+\S+\s+import"
    for i, line in enumerate(lines):
        if re.search(import_pattern, line):
            patterns_found["import_patterns"].append(
                {"line": i + 1, "text": line.strip()[:80]}
            )

    # Filter out empty patterns
    return {k: v for k, v in patterns_found.items() if v}


def _generate_signal_interpretations(signals: dict[str, float]) -> dict[str, str]:
    """Generate human-readable interpretations of signal scores.

    Returns dictionary mapping signal names to interpretations.
    """
    interpretations = {}

    signal_descriptions = {
        "perplexity": (
            "Token entropy - measures code predictability. "
            "Low entropy (high score) suggests AI generation."
        ),
        "burstiness": (
            "Code complexity variation - human code has irregular bursts. "
            "Low burstiness (high score) suggests AI uniformity."
        ),
        "stylometry": (
            "Code style profile - examines comments, naming, type hints. "
            "Formal style (high score) suggests AI generation."
        ),
        "pattern_library": (
            "LLM fingerprints - detects 40+ patterns from GPT-4, Claude, Copilot. "
            "High score indicates AI-specific patterns."
        ),
        "structural_entropy": (
            "AST uniformity - LLMs produce very uniform syntax trees. "
            "High score suggests AI generation."
        ),
        "vocabulary_richness": (
            "Token diversity - LLMs reuse a smaller vocabulary. "
            "Low richness (high score) suggests AI generation."
        ),
        "whitespace_rhythm": (
            "Blank-line spacing - LLMs produce very regular spacing. "
            "High score suggests AI generation."
        ),
        "docstring_density": (
            "Documentation prevalence - LLMs add docstrings to almost every function. "
            "High score suggests AI generation."
        ),
        "binoculars": (
            "Binoculars detector - state-of-the-art zero-shot detector (ICML 2024). "
            "Very low false-positive rate."
        ),
    }

    for signal_name, score in signals.items():
        description = signal_descriptions.get(signal_name, "Signal analysis")
        if score >= 0.7:
            interpretation = f"🔴 STRONG: {description} Score: {score:.1%}"
        elif score >= 0.5:
            interpretation = f"🟡 MODERATE: {description} Score: {score:.1%}"
        elif score >= 0.3:
            interpretation = f"🟢 WEAK: {description} Score: {score:.1%}"
        else:
            interpretation = f"⚪ MINIMAL: {description} Score: {score:.1%}"

        interpretations[signal_name] = interpretation

    return interpretations


def _compute_code_metrics(code: str) -> dict[str, Any]:
    """Compute basic code metrics for evidence display.

    Returns dictionary with code statistics.
    """
    lines = code.splitlines()
    non_empty_lines = [line for line in lines if line.strip()]
    comment_lines = [line for line in lines if line.strip().startswith("#")]
    docstring_lines = len([line for line in lines if '"""' in line or "'''" in line])

    # Count functions and classes
    import re

    functions = len(re.findall(r"^\s*def\s+\w+", code, re.MULTILINE))
    classes = len(re.findall(r"^\s*class\s+\w+", code, re.MULTILINE))

    # Count type hints
    type_hints = len(
        re.findall(r":\s*(Optional|Union|Dict|List|Tuple|Set|Any)\[|->", code)
    )

    # Average line length
    avg_line_length = (
        sum(len(line) for line in non_empty_lines) / len(non_empty_lines)
        if non_empty_lines
        else 0
    )

    return {
        "total_lines": len(lines),
        "non_empty_lines": len(non_empty_lines),
        "comment_lines": len(comment_lines),
        "docstring_lines": docstring_lines,
        "functions": functions,
        "classes": classes,
        "type_hints": type_hints,
        "average_line_length": round(avg_line_length, 1),
        "comment_ratio": round(len(comment_lines) / max(1, len(non_empty_lines)), 2),
        "docstring_ratio": round(docstring_lines / max(1, functions + classes), 2),
    }


def _ai_failed_entry(
    name: str,
    language: str,
    code: str,
    *,
    error: str = "analysis_failed",
    indicator: str = "AI analysis failed for this file; it was not scored.",
) -> dict[str, Any]:
    """Per-file entry for a file the detector could not score.

    ``error`` is ``analysis_failed`` for a failure (details are logged
    server-side; the entry carries a generic message) or ``too_short`` when the
    detector abstained on a file too short to assess.
    """
    return {
        "name": name,
        "language": language,
        "ai_probability": 0.0,
        "confidence": 0.0,
        "method": "",
        "model": "",
        "status": "Not scored",
        "signals": {},
        "signal_labels": {},
        "signal_interpretations": {},
        "indicators": [indicator],
        "flagged_lines": [],
        "flagged_regions": [],
        "classifier": None,
        "layers": {},
        "annotated_snippet": [],
        "evidence_patterns": {},
        "code_metrics": _compute_code_metrics(code),
        "error": error,
    }


def _build_ai_detection_summary(submissions: dict[str, str]) -> dict[str, Any]:
    """Run AI detection on all submissions and aggregate results.

    Returns a rich summary including per-file signals, flagged lines,
    annotated code snippets, and batch-level statistics.
    """
    if not submissions:
        return {}

    from src.backend.engines.ai.orchestrator import (
        TOO_SHORT_ERROR as AI_TOO_SHORT_ERROR,
    )
    from src.backend.engines.ai.orchestrator import (
        AIDetectionOrchestrator,
    )

    try:
        detector = AIDetectionOrchestrator()
    except Exception:
        logger.exception("Failed to construct AI detection orchestrator")
        entries = [
            _ai_failed_entry(name, _infer_language_from_filename(name), code)
            for name, code in submissions.items()
        ]
        return _finalise_ai_detection_summary(
            entries, {}, {}, {}, {"available": False, "samples": 0}
        )

    entries: list[dict[str, Any]] = []
    signal_totals: dict[str, float] = {}
    signal_peaks: dict[str, float] = {}
    signal_counts: dict[str, int] = {}
    calibration_info: dict[str, Any] = {"available": False, "samples": 0}

    for name, code in submissions.items():
        language = _infer_language_from_filename(name)
        try:
            result = detector.analyze(code, language=language)
        except Exception:
            logger.exception("AI detection failed for %s", name)
            entries.append(_ai_failed_entry(name, language, code))
            continue
        if result.get("error") == AI_TOO_SHORT_ERROR:
            # The detector abstained: below its minimum length the score is
            # worse than chance, so the file is shown as not scored.
            indicators = result.get("indicators") or []
            entries.append(
                _ai_failed_entry(
                    name,
                    language,
                    code,
                    error=AI_TOO_SHORT_ERROR,
                    indicator=str(indicators[0]) if indicators else "Too short to assess.",
                )
            )
            continue
        if result.get("error"):
            # The engine caught its own exception and returned a placeholder 0.0;
            # recording that as a real score would read as "not flagged".
            logger.error("AI detection failed for %s: %s", name, result["error"])
            entries.append(_ai_failed_entry(name, language, code))
            continue
        calibration_info = {
            "available": bool(result.get("calibration", {}).get("available")),
            "samples": int(result.get("calibration", {}).get("samples") or 0),
        }
        ai_probability = round(_coerce_float(result.get("ai_probability")), 3)
        confidence = round(_coerce_float(result.get("confidence")), 3)
        signals = {
            signal_name: round(_coerce_float(signal_value), 3)
            for signal_name, signal_value in (result.get("signals") or {}).items()
        }
        signal_labels = result.get("signal_labels") or {}

        for signal_name, signal_value in signals.items():
            signal_totals[signal_name] = (
                signal_totals.get(signal_name, 0.0) + signal_value
            )
            signal_peaks[signal_name] = max(
                signal_peaks.get(signal_name, 0.0), signal_value
            )
            signal_counts[signal_name] = signal_counts.get(signal_name, 0) + 1

        # Build annotated code snippet (first 60 lines, flagged lines marked)
        flagged_lines = result.get("flagged_lines") or []
        flagged_set = set(flagged_lines)
        code_lines = code.splitlines()[:60]
        annotated_snippet = [
            {"line": i + 1, "text": ln, "flagged": (i + 1) in flagged_set}
            for i, ln in enumerate(code_lines)
        ]

        # Extract evidence patterns from code
        evidence_patterns = _extract_ai_evidence_patterns(code, language)

        # Generate signal interpretations
        signal_interpretations = _generate_signal_interpretations(signals)

        entries.append(
            {
                "name": name,
                "language": language,
                "ai_probability": ai_probability,
                "confidence": confidence,
                "method": str(result.get("method") or "heuristic"),
                "model": str(result.get("model") or ""),
                "status": _ai_status_label(ai_probability),
                "signals": signals,
                "signal_labels": signal_labels,
                "signal_interpretations": signal_interpretations,
                "indicators": [
                    str(indicator) for indicator in (result.get("indicators") or [])
                ][:6],
                "flagged_lines": flagged_lines[:30],
                "flagged_regions": (result.get("flagged_regions") or [])[:10],
                "classifier": result.get("classifier"),
                "layers": result.get("layers") or {},
                "annotated_snippet": annotated_snippet,
                "evidence_patterns": evidence_patterns,
                "code_metrics": _compute_code_metrics(code),
                "error": str(result.get("error") or ""),
            }
        )

    return _finalise_ai_detection_summary(
        entries, signal_totals, signal_peaks, signal_counts, calibration_info
    )


def _finalise_ai_detection_summary(
    entries: list[dict[str, Any]],
    signal_totals: dict[str, float],
    signal_peaks: dict[str, float],
    signal_counts: dict[str, int],
    calibration_info: dict[str, Any],
) -> dict[str, Any]:
    """Aggregate per-file detection entries into a batch summary.

    Raises when no file was scored and none was abstained on as too short
    (every file failed), which causes the background job to be marked as
    failed upstream.
    """
    entries.sort(key=lambda entry: (-entry["ai_probability"], entry["name"]))

    # Failed files carry a placeholder 0.0; counting them would dilute the
    # average and report them as "low" rather than unscored.
    from src.backend.engines.ai.orchestrator import TOO_SHORT_ERROR

    scored = [entry for entry in entries if not entry.get("error")]
    # Too-short files were abstained on, not failed: a batch of only short
    # files is a finished check, not a failed job.
    too_short = [entry for entry in entries if entry.get("error") == TOO_SHORT_ERROR]
    if not scored and not too_short:
        raise ValueError("AI detection failed for every submitted file")

    detection_methods = {entry["method"] for entry in scored if entry["method"]}
    using_binoculars = "binoculars" in detection_methods
    using_ml = not using_binoculars and "ml" in detection_methods

    distribution = {"low": 0, "medium": 0, "high": 0}
    for entry in scored:
        distribution[_ai_bucket(entry["ai_probability"])] += 1

    average_score = (
        sum(entry["ai_probability"] for entry in scored) / len(scored) if scored else 0.0
    )
    highest_score = max((entry["ai_probability"] for entry in scored), default=0.0)
    signal_summary = {
        name: {
            "average": round(
                signal_totals[name] / max(signal_counts.get(name, 1), 1), 3
            ),
            "peak": round(signal_peaks.get(name, 0.0), 3),
        }
        for name in sorted(signal_totals)
    }

    # Most indicative signal: the one with the highest average across files.
    highest_signal_name = (
        max(signal_summary, key=lambda name: signal_summary[name]["average"])
        if signal_summary
        else ""
    )
    _SIGNAL_LABELS = {
        "perplexity": "Token Entropy",
        "burstiness": "Code Burstiness",
        "stylometry": "Style Profile",
        "pattern_library": "LLM Fingerprints",
        "structural_entropy": "AST Uniformity",
        "vocabulary_richness": "Vocabulary Diversity",
        "whitespace_rhythm": "Whitespace Rhythm",
        "docstring_density": "Docstring Density",
        "binoculars": "Binoculars Detection",
        "ast": "AST Structure",
    }
    highest_signal = (
        entries[0].get("signal_labels", {}).get(highest_signal_name)
        if highest_signal_name and entries
        else None
    ) or _SIGNAL_LABELS.get(highest_signal_name)
    highest_signal_value = (
        round(signal_summary[highest_signal_name]["average"], 3)
        if highest_signal_name
        else 0.0
    )

    return {
        "enabled": True,
        "threshold": AI_MEDIUM_RISK_THRESHOLD,
        "method": (
            "binoculars" if using_binoculars else "ml" if using_ml else "heuristic"
        ),
        "status_message": (
            "Per-submission AI scoring is available for this assignment."
            if using_binoculars
            else (
                "ML-assisted AI-likelihood estimate — trained classifier blended "
                "with statistical signals. Use as a screening signal, not as "
                "proof of AI authorship."
                if using_ml
                else "Heuristic AI-likelihood estimate — statistical fingerprint "
                "analysis only, not a trained model. Use as a screening signal, "
                "not as proof of AI authorship."
            )
        ),
        "flagged_count": sum(
            1
            for entry in entries
            if entry["ai_probability"] >= AI_MEDIUM_RISK_THRESHOLD
        ),
        "total_files": len(entries),
        "failed_files": len(entries) - len(scored) - len(too_short),
        "too_short_files": len(too_short),
        "average_score": round(average_score, 3),
        "highest_score": round(highest_score, 3),
        "distribution": distribution,
        "signal_summary": signal_summary,
        "highest_signal": highest_signal,
        "highest_signal_value": highest_signal_value,
        "calibration_confidence": (
            round(min(1.0, calibration_info["samples"] / 20.0), 3)
            if calibration_info.get("available")
            else None
        ),
        "submissions": entries,
    }


def _build_pair_ai_details(
    results: list[Any],
    ai_detection: dict[str, Any],
) -> dict[str, dict[str, Any]]:
    ai_by_submission = {
        entry.get("name"): entry
        for entry in ai_detection.get("submissions", [])
        if isinstance(entry, dict) and entry.get("name")
    }
    pair_ai_details: dict[str, dict[str, Any]] = {}

    for result in results:
        file_a = getattr(result, "file_a", "")
        file_b = getattr(result, "file_b", "")
        if not file_a or not file_b:
            continue

        ai_a = ai_by_submission.get(file_a, {})
        ai_b = ai_by_submission.get(file_b, {})
        indicators = []
        for indicator in [
            *(ai_a.get("indicators") or []),
            *(ai_b.get("indicators") or []),
        ]:
            if indicator and indicator not in indicators:
                indicators.append(indicator)

        pair_ai_details[_pair_key(file_a, file_b)] = {
            "ai_probability": round(
                max(
                    _coerce_float(ai_a.get("ai_probability")),
                    _coerce_float(ai_b.get("ai_probability")),
                ),
                3,
            ),
            "confidence": round(
                (
                    _coerce_float(ai_a.get("confidence"))
                    + _coerce_float(ai_b.get("confidence"))
                )
                / 2,
                3,
            ),
            "indicators": indicators[:5],
        }

    return pair_ai_details


def _build_fusion_debug(result: Any, threshold: float) -> dict[str, Any]:
    """Build a professor-readable breakdown of which engines fired."""
    features = getattr(result, "features", {}) or {}
    contributions = getattr(result, "contributions", {}) or {}
    active = []
    for engine, score in sorted(
        features.items(), key=lambda item: -_coerce_float(item[1])
    ):
        normalized_score = round(_coerce_float(score), 3)
        contribution = round(_coerce_float(contributions.get(engine)), 3)
        active.append(
            {
                "engine": str(engine),
                "score": normalized_score,
                "contribution": contribution,
                "fired": normalized_score >= threshold,
            }
        )

    return {
        "threshold": round(threshold, 3),
        "engines_fired": [item["engine"] for item in active if item["fired"]],
        "engine_count": len(active),
        "active_evidence": active,
        "debug_note": (
            "Scores are normalized to a common 0-1 scale before fusion; contribution "
            "shows each engine's influence after weighting/arbitration when available."
        ),
    }


def _build_calibration_report(threshold: float, mode_id: str) -> dict[str, Any]:
    """Return threshold/FPR guidance for professor-facing calibration reporting."""
    confidence_zones = [
        {
            "label": "clean",
            "min_score": 0.0,
            "max_score": 0.5,
            "description": "Low-signal region. Keep for archive unless other evidence is strong.",
        },
        {
            "label": "uncertain",
            "min_score": 0.5,
            "max_score": 0.78,
            "description": "Manual review zone. Evidence should be inspected before escalation.",
        },
        {
            "label": "flag",
            "min_score": 0.78,
            "max_score": 1.0,
            "description": "High-certainty review zone. Suitable for formal evidence review.",
        },
    ]
    points = [
        {"threshold": 0.5, "estimated_fpr": 0.08, "label": "broad review"},
        {"threshold": 0.65, "estimated_fpr": 0.04, "label": "balanced"},
        {"threshold": 0.78, "estimated_fpr": 0.02, "label": "high certainty"},
        {"threshold": 0.9, "estimated_fpr": 0.01, "label": "panel-ready"},
    ]
    nearest = min(points, key=lambda point: abs(point["threshold"] - threshold))
    return {
        "threshold": round(threshold, 3),
        "mode_id": mode_id,
        "estimated_false_positive_rate": nearest["estimated_fpr"],
        "confidence_mode": nearest["label"],
        "confidence_zones": confidence_zones,
        "curve": points,
        "methodology": (
            "FPR values are benchmark estimates for calibration guidance. Institutions "
            "should replace them with local validation data when enough professor feedback exists."
        ),
        "overfit_guard": (
            "Default weights must be tuned on train/validation data only; locked test "
            "sets are reserved for final reporting."
        ),
    }


def _build_reproducibility_report(
    submissions: dict[str, str],
    selected_tool_ids: list[str],
    mode: Any,
) -> dict[str, Any]:
    """Build deterministic run metadata for reproducible reports."""
    digest = hashlib.sha256()
    for name in sorted(submissions):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(submissions[name].encode("utf-8", errors="replace"))
        digest.update(b"\0")

    return {
        "submission_set_hash": digest.hexdigest(),
        "selected_tool_ids": list(selected_tool_ids),
        "assignment_mode": getattr(mode, "mode_id", ""),
        "assignment_mode_version": getattr(mode, "version", ""),
        "deterministic_caching": True,
        "cache_note": (
            "Tokenization and embeddings use content-hash caches where available; "
            "reports store mode/tool versions and submission-set hash for reruns."
        ),
    }


def _build_ai_text_trust_report(ai_detection: dict[str, Any]) -> dict[str, Any]:
    """Summarize AI-text limitations and high-certainty operating mode."""
    threshold = _coerce_float(ai_detection.get("threshold"), AI_MEDIUM_RISK_THRESHOLD)
    return {
        "high_certainty_threshold": AI_HIGH_RISK_THRESHOLD,
        "review_threshold": threshold,
        "humanizer_benchmark_required": True,
        "humanizer_tools": ["Undetectable.ai", "QuillBot"],
        "model_attribution_policy": (
            "Model attribution is supplementary and must use a separate recent held-out evaluation."
        ),
        "false_positive_policy": (
            "AI results are never binary accusations. Borderline results should stay in manual review."
        ),
        "calibration_cadence": "quarterly against recent model and humanizer outputs",
    }


def _build_web_analysis_summary(
    submissions: dict[str, str], settings_payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Build public-source match evidence from administrator-configured sources."""
    if not submissions:
        return {}

    settings_payload = settings_payload or {}
    source_sites = _normalize_source_scan_sites(
        settings_payload.get("source_scan_sites")
    )
    github_token = os.getenv("GITHUB_TOKEN") or os.getenv("GITHUB_API_TOKEN")
    stackoverflow_api_key = os.getenv("STACKEXCHANGE_API_KEY")
    web_enabled = bool(settings_payload.get("source_scan_enabled"))

    if not web_enabled:
        return {
            "enabled": False,
            "configured": bool(source_sites),
            "status_message": "External source scanning is disabled in admin settings.",
            "matched_submissions": 0,
            "highest_similarity": 0.0,
            "average_similarity": 0.0,
            "source_totals": {},
            "configured_sources": source_sites,
            "submissions": [],
        }

    scanned_sources = ["Stack Overflow"]
    skipped_note = ""
    if github_token:
        scanned_sources.insert(0, "GitHub code search")
    else:
        skipped_note = (
            " GITHUB_TOKEN is not configured, so GitHub code search was skipped."
        )
    if source_sites:
        scanned_sources.append(f"{len(source_sites)} configured source(s)")

    from src.backend.infrastructure.indexing.web_search import WebSearchService

    service = WebSearchService(
        github_token=github_token,
        stackoverflow_api_key=stackoverflow_api_key,
    )
    entries: list[dict[str, Any]] = []
    source_totals: dict[str, int] = {}

    for name, code in submissions.items():
        result = service.scan_public_sources(
            code, _infer_language_from_filename(name), source_sites
        )
        sources = []
        for source in result.get("web_results", [])[:5]:
            sources.append(
                {
                    "name": str(source.get("name") or ""),
                    "url": str(source.get("url") or ""),
                    "source": str(source.get("source") or ""),
                    "similarity": round(_coerce_float(source.get("similarity")), 3),
                }
            )

        source_counts = (
            result.get("source_counts")
            if isinstance(result.get("source_counts"), dict)
            else {}
        )
        for source_name, count in source_counts.items():
            source_totals[source_name] = source_totals.get(source_name, 0) + int(
                count or 0
            )

        entries.append(
            {
                "name": name,
                "max_similarity": round(
                    _coerce_float(result.get("max_web_similarity")), 3
                ),
                "match_count": len(result.get("web_results") or []),
                "sources": sources,
                "source_counts": {
                    str(key): int(value or 0) for key, value in source_counts.items()
                },
            }
        )

    entries.sort(key=lambda entry: (-entry["max_similarity"], entry["name"]))
    average_similarity = (
        sum(entry["max_similarity"] for entry in entries) / len(entries)
        if entries
        else 0.0
    )

    return {
        "enabled": True,
        "configured": bool(source_sites),
        "status_message": (
            "External source checks scanned: "
            + ", ".join(scanned_sources)
            + "."
            + skipped_note
        ),
        "matched_submissions": sum(1 for entry in entries if entry["match_count"] > 0),
        "highest_similarity": round(
            max((entry["max_similarity"] for entry in entries), default=0.0), 3
        ),
        "average_similarity": round(average_similarity, 3),
        "source_totals": source_totals,
        "configured_sources": source_sites,
        "submissions": entries,
    }


def _list_all_jobs(current_user: dict[str, Any]) -> list[dict[str, Any]]:
    """List all jobs visible to the current user.

    Strategy: DB is primary, in-memory补充, filesystem as fallback for legacy jobs.
    Results are cached briefly per user because building the list re-reads every
    job's report data from disk, which can exceed the dashboard's API timeout.
    """
    cache_key = str(current_user.get("id") or "") if current_user else ""
    now = time.time()
    cached = _JOB_LIST_CACHE.get(cache_key)
    if cached and now - cached[0] < _JOB_LIST_CACHE_TTL:
        return cached[1]

    jobs_by_id: dict[str, dict[str, Any]] = {}
    scope = sharing.AccessScope(None, None, None, False)

    # 1. DB-backed listing (primary source)
    try:
        with SessionLocal() as db:
            scope = sharing.access_scope(db, current_user)
            tenant_id = current_user.get("tenant_id") if current_user else None
            q = db.query(Job)
            if not scope.is_platform_admin:
                # Candidates only; _job_is_accessible decides. Shared jobs and
                # jobs under a reachable course can sit in another tenant.
                reachable = [Job.id.in_(scope.shared_job_ids)]
                if tenant_id:
                    reachable.append(Job.tenant_id == tenant_id)
                if scope.course_ids:
                    reachable.append(
                        Job.assignment_id.in_(
                            db.query(Assignment.id).filter(
                                Assignment.course_id.in_(scope.course_ids)
                            )
                        )
                    )
                q = q.filter(or_(*reachable))
            db_jobs = q.order_by(Job.created_at.desc()).limit(500).all()
            assignment_ids = [row.assignment_id for row in db_jobs if row.assignment_id]
            assignment_courses = {}
            if assignment_ids:
                assignment_courses = {
                    str(row.id): str(row.course_id)
                    for row in db.query(Assignment)
                    .filter(Assignment.id.in_(assignment_ids))
                    .all()
                }
            for db_job in db_jobs:
                loaded = _get_job(db_job.id)
                if loaded and _job_is_accessible(loaded, current_user, scope):
                    loaded["assignment_id"] = (
                        str(db_job.assignment_id) if db_job.assignment_id else None
                    )
                    loaded["course_id"] = assignment_courses.get(
                        str(db_job.assignment_id)
                    )
                    jobs_by_id[db_job.id] = loaded
    except Exception:
        logger.warning("DB job listing failed, falling back to filesystem")

    # 2. In-memory补充 (active jobs not yet persisted)
    for job_id, job in _jobs.items():
        if job_id not in jobs_by_id:
            normalized = _normalize_job(job)
            if _job_is_accessible(normalized, current_user, scope):
                jobs_by_id[job_id] = normalized

    # 3. Filesystem fallback (legacy jobs without DB rows)
    if REPORTS_DIR.exists():
        for report_dir in REPORTS_DIR.iterdir():
            if not report_dir.is_dir():
                continue
            if report_dir.name not in jobs_by_id:
                job = _get_job(report_dir.name)
                if job and _job_is_accessible(job, current_user, scope):
                    jobs_by_id[report_dir.name] = job

    result = sorted(
        jobs_by_id.values(), key=lambda entry: entry.get("created_at", ""), reverse=True
    )
    _JOB_LIST_CACHE[cache_key] = (now, result)
    return result


async def _read_json_object(request: Request) -> dict[str, Any]:
    """Parse the body as a JSON object; anything else is a 400, not a 500.

    ``await request.json()`` raised on malformed input, and a valid non-object
    (a list, a string) crashed the handler's ``payload.get(...)`` with AttributeError.
    """
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(
            status_code=400, detail="Request body must be valid JSON"
        ) from None
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400, detail="Request body must be a JSON object"
        )
    return payload


@app.get("/api/auth/status")
async def auth_status():
    user_count = await run_in_threadpool(_get_user_count)
    _ensure_auth_secret()
    return JSONResponse(
        content={"bootstrapped": user_count > 0, "user_count": user_count}
    )


def _get_user_count():
    with SessionLocal() as db:
        return int(db.scalar(select(func.count()).select_from(User)) or 0)


@app.post("/api/auth/bootstrap-admin")
async def bootstrap_admin(request: Request):
    payload = await _read_json_object(request)
    email = _normalize_email(str(payload.get("email") or ""))
    full_name = str(payload.get("full_name") or payload.get("name") or "").strip()
    password = str(payload.get("password") or "")
    tenant_name = str(payload.get("tenant_name") or "").strip()

    if not email or not full_name:
        raise HTTPException(status_code=400, detail="Email and full name are required")
    _validate_password_input(password)

    user_data = await run_in_threadpool(
        _bootstrap_admin_sync, email, full_name, password, tenant_name
    )
    _ensure_auth_secret()
    response = JSONResponse(
        content={"user": user_data, "message": "Admin account created"}
    )
    # Issue a session cookie so the newly created admin can use the dashboard
    # immediately without logging in again.
    user = await run_in_threadpool(_get_user_for_cookie, email)
    if user is not None:
        _issue_auth_cookie(response, user)
    return response


def _bootstrap_admin_sync(email, full_name, password, tenant_name):
    db = SessionLocal()

    try:
        existing_users = int(db.scalar(select(func.count()).select_from(User)) or 0)
        if existing_users > 0:
            raise HTTPException(
                status_code=400, detail="Bootstrap has already been completed"
            )

        tenant = _create_tenant(
            db, tenant_name or _generate_tenant_name(full_name, email)
        )
        user = User(
            tenant_id=tenant.id,
            organization_id=_institution_organization_id(db, create=True),
            email=email,
            full_name=full_name,
            password_hash=_hash_password(password),
            role="admin",
            is_active=True,
        )
        db.add(user)
        db.commit()

        user_data = _serialize_user(user)
        return user_data

    finally:
        db.close()


def _login_sync(email, password):
    _check_login_rate_limit(email)

    db = SessionLocal()

    try:
        user = (
            db.query(User)
            .options(joinedload(User.tenant))
            .filter(User.email == email)
            .first()
        )

        upgraded_hash = None
        if user is None:
            # Spend the same hashing time as a real check so response time does not
            # reveal which email addresses have an account.
            _verify_password(password, _dummy_password_hash())
            password_ok = False
        else:
            password_ok, upgraded_hash = _verify_and_upgrade_password(
                password, user.password_hash
            )
        if not password_ok:
            _record_login_failure(email)
            raise HTTPException(status_code=401, detail="Invalid email or password")
        if not user.is_active:
            # A row still carrying a verification token was registered but
            # never redeemed its link — whatever the token's age, the remedy
            # is the same and "disabled" would blame the wrong thing. (The
            # expiry only decides whether the emailed link still works.)
            if user.verify_token:
                # The password was correct; the account only waits on its
                # inbox. That is not an auth failure, so no attempt is
                # recorded and no lockout can shadow a verification.
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Your email address hasn't been verified yet. Check your "
                        "inbox for the verification link, or register again to "
                        "have it resent."
                    ),
                )
            _record_login_failure(email)
            raise HTTPException(status_code=403, detail="Your account is disabled")

        _clear_login_attempts(email)
        if user is not None and upgraded_hash:
            # A legacy PBKDF2 hash becomes Argon2id on the first good sign-in. The
            # session cookie is built after this commit, so it fingerprints the
            # new hash.
            user.password_hash = upgraded_hash
        if user.verify_token is not None:
            # First successful sign-in consumes the verification token.
            user.verify_token = None
            user.verify_token_expires = None
        user.last_login_at = datetime.utcnow()
        db.add(user)
        db.commit()

        user_data = _serialize_user(user)
        return user_data

    finally:
        db.close()


def _check_login_rate_limit(email: str) -> None:
    """Reject login when too many recent failures exist for an email."""
    now = datetime.now(timezone.utc)
    with LOGIN_ATTEMPTS_LOCK:
        attempts = [
            ts
            for ts in LOGIN_ATTEMPTS.get(email, [])
            if now - ts < timedelta(seconds=LOGIN_WINDOW_SECONDS)
        ]
        if attempts:
            LOGIN_ATTEMPTS[email] = attempts
        else:
            LOGIN_ATTEMPTS.pop(email, None)
    if len(attempts) >= MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Try again later.",
        )


def _record_login_failure(email: str) -> None:
    """Record a failed login attempt for rate limiting."""
    now = datetime.now(timezone.utc)
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS[email].append(now)
        # Every failed login for ANY string (including addresses that do not exist)
        # adds a key, and keys were only removed on a later success: unbounded memory.
        if len(LOGIN_ATTEMPTS) > _MAX_TRACKED_LOGIN_EMAILS:
            window = timedelta(seconds=LOGIN_WINDOW_SECONDS)
            for stale in [
                k for k, v in LOGIN_ATTEMPTS.items() if not v or now - v[-1] >= window
            ]:
                del LOGIN_ATTEMPTS[stale]


def _clear_login_attempts(email: str) -> None:
    """Reset the attempt counter after a successful login."""
    with LOGIN_ATTEMPTS_LOCK:
        LOGIN_ATTEMPTS.pop(email, None)


_MAX_TRACKED_LOGIN_EMAILS = 10_000
_DUMMY_PASSWORD_HASH: str | None = None


def _dummy_password_hash() -> str:
    """A throwaway hash used to equalise login timing for unknown emails."""
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        _DUMMY_PASSWORD_HASH = _hash_password(secrets.token_urlsafe(16))
    return _DUMMY_PASSWORD_HASH


def _get_user_for_cookie(email):
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        return user


def _get_user_by_id(user_id: str):
    """Get a user by their ID for cookie operations."""
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.id == user_id))
        return user


@app.post("/api/auth/login")
async def login(request: Request):
    payload = await _read_json_object(request)
    email = _normalize_email(str(payload.get("email") or ""))
    password = str(payload.get("password") or "")

    if not email or not password:
        raise HTTPException(status_code=400, detail="Email and password are required")
    # Password strength is enforced where passwords are *set* (bootstrap-admin,
    # create-user, reset-password). Checking it here would lock out any account
    # whose password predates a policy change: the hash comparison below is the
    # only check that matters for an existing credential.

    user_data = await run_in_threadpool(_login_sync, email, password)
    # Need to fetch user again for cookie issuance since we now return serialized data
    user = await run_in_threadpool(_get_user_for_cookie, email)
    if user is None:  # deleted between the credential check and now
        raise HTTPException(status_code=401, detail="Invalid email or password")
    response = JSONResponse(content={"user": user_data})
    _issue_auth_cookie(response, user)
    return response


# Rate limiting for self-registration: email -> last request timestamp. One
# verification mail per address per cooldown keeps the public endpoint from
# being used to bombard an inbox.
_REGISTER_RATE_LIMIT: dict[str, float] = {}
_REGISTER_COOLDOWN_SECONDS = 60

#: Answer for every accepted registration. It neither confirms nor denies
#: whether a pending address is already registered, so retrying after a lost
#: email and probing for existing accounts look identical from outside.
_REGISTER_MAIL_SENT_MESSAGE = (
    "Check your inbox for a verification link to finish creating your account."
)

# Deliberately loose: shape only. Deliverability is what actually proves the
# address, so this gate just rejects obvious typos before any work happens.
_REGISTER_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@app.post("/api/auth/register")
async def register(request: Request):
    """Self-service registration for a new professor account.

    The account is created inactive with its own workspace; only the link
    emailed to the address flips ``is_active``. An address that already has
    an active account answers 409 (behind the cooldown), while a pending one
    simply gets a fresh link — so registering again is the natural recovery
    after a lost or expired email. Role is never taken from the payload: a
    self-registered account is a professor, and admins promote from the
    admin UI.
    """
    payload = await _read_json_object(request)
    email = _normalize_email(str(payload.get("email") or ""))
    full_name = str(payload.get("full_name") or "").strip()
    password = str(payload.get("password") or "")

    if not _REGISTER_EMAIL_PATTERN.match(email):
        raise HTTPException(status_code=400, detail="A valid email address is required")
    if not full_name:
        raise HTTPException(status_code=400, detail="Full name is required")
    _validate_password_input(password)

    now = time.time()
    last_request = _REGISTER_RATE_LIMIT.get(email)
    if last_request and (now - last_request) < _REGISTER_COOLDOWN_SECONDS:
        return JSONResponse(
            status_code=200, content={"message": _REGISTER_MAIL_SENT_MESSAGE}
        )
    _REGISTER_RATE_LIMIT[email] = now
    if len(_REGISTER_RATE_LIMIT) > 10_000:  # was never pruned: unbounded memory
        for stale in [
            k
            for k, v in _REGISTER_RATE_LIMIT.items()
            if now - v >= _REGISTER_COOLDOWN_SECONDS
        ]:
            _REGISTER_RATE_LIMIT.pop(stale, None)

    token = secrets.token_urlsafe(32)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=24)

    with SessionLocal() as db:
        existing = db.query(User).filter(User.email == email).first()
        if existing and existing.is_active:
            raise HTTPException(
                status_code=409,
                detail="An account with this email already exists. Sign in instead.",
            )
        if existing:
            # Pending from an earlier attempt: refresh the link and let the
            # latest typed password win — access still needs the inbox.
            existing.password_hash = _hash_password(password)
            existing.verify_token = _hash_token(token)
            existing.verify_token_expires = expires_at
            if not existing.organization_id:
                existing.organization_id = _registration_organization_id(db, email)
            db.add(existing)
        else:
            tenant = _create_tenant(db, _generate_tenant_name(full_name, email))
            db.add(
                User(
                    tenant_id=tenant.id,
                    organization_id=_registration_organization_id(db, email),
                    email=email,
                    full_name=full_name,
                    password_hash=_hash_password(password),
                    role="professor",
                    is_active=False,
                    verify_token=_hash_token(token),
                    verify_token_expires=expires_at,
                )
            )
        db.commit()

    from src.backend.infrastructure.email_service import EmailService

    verify_url = f"{settings.FRONTEND_URL.rstrip('/')}/verify-email?token={token}"
    await EmailService.send_verification_email(email, verify_url)

    return JSONResponse(
        status_code=200, content={"message": _REGISTER_MAIL_SENT_MESSAGE}
    )


@app.post("/api/auth/verify-email")
async def verify_email(request: Request):
    """Redeem the emailed verification link and activate the account.

    An already-active account answers success too, so a mail scanner that
    pre-fetches the link cannot burn it: the token is not consumed until the
    first successful login clears it.
    """
    payload = await _read_json_object(request)
    token = str(payload.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Verification token is required")

    with SessionLocal() as db:
        user = (
            db.query(User)
            .filter(
                User.verify_token == _hash_token(token),
                User.verify_token_expires > datetime.now(timezone.utc),
            )
            .first()
        )
        if not user:
            raise HTTPException(
                status_code=400, detail="Invalid or expired verification link"
            )
        if not user.is_active:
            user.is_active = True
            db.add(user)
            db.commit()

    return JSONResponse(
        status_code=200, content={"message": "Email verified. You can sign in now."}
    )


@app.post("/api/auth/guest")
async def login_guest():
    """Issue a short-lived guest demo session.

    The guest gets a real session cookie so the whole check flow (upload, poll,
    results, report) authorizes normally, but the principal it authenticates as
    owns no workspace: its jobs are flagged in memory only, are never written
    to the database, and are swept together with the session.

    Returns:
        The synthetic guest user payload plus the session cookie.

    Raises:
        HTTPException: 403 when guest login is disabled by configuration.
    """
    if not settings.GUEST_LOGIN_ENABLED:
        raise HTTPException(status_code=403, detail="Guest login is disabled")

    subject = f"guest-{uuid.uuid4().hex}"
    response = JSONResponse(content={"user": _guest_principal(subject)})
    _issue_guest_cookie(response, subject)
    # Start the expiry sweeper only once somebody actually opens a guest
    # session, so importing this module never spawns a thread.
    _ensure_guest_sweeper()
    return response


@app.post("/api/auth/logout")
async def logout():
    response = JSONResponse(content={"status": "ok"})
    _clear_auth_cookie(response)
    return response


@app.get("/api/auth/me")
async def auth_me(request: Request):
    return JSONResponse(content={"user": _require_current_user(request)})


@app.post("/api/auth/refresh")
async def refresh_session(request: Request):
    """Refresh the session by extending the cookie expiration."""
    user = _authenticate_request(request)
    if _is_guest_principal(user):
        # Guests have no ``User`` row to reload: re-issue the short-lived demo
        # cookie instead, which re-arms the same TTL.
        response = JSONResponse(content={"user": user})
        _issue_guest_cookie(response, user["id"])
        return response
    claims = _session_claims(request)
    signed_in_at = claims.get("auth_time")
    if not isinstance(signed_in_at, (int, float)) or claims.get("pwd") is None:
        # Issued before sessions had a sign-in time and password fingerprint:
        # refreshing it would make it unending, so sign in again once instead.
        raise HTTPException(status_code=401, detail="Please sign in again.")
    auth_time = datetime.fromtimestamp(signed_in_at, tz=timezone.utc)
    if datetime.now(timezone.utc) - auth_time >= timedelta(
        hours=settings.AUTH_SESSION_MAX_HOURS
    ):
        raise HTTPException(
            status_code=401,
            detail="Your session has reached its maximum length. Sign in again.",
        )
    user_obj = await run_in_threadpool(_get_user_by_id, user["id"])
    if not user_obj:
        raise HTTPException(status_code=401, detail="User not found")
    response = JSONResponse(content={"user": user})
    _issue_auth_cookie(response, user_obj, auth_time)
    return response


@app.get("/api/admin/users")
async def list_users(request: Request):
    """List every user account in the deployment (admin only).

    Deployment-wide on purpose, like export and update: a deployment serves one
    institution, and admins must see non-members (``organization_id`` NULL) to add
    them. Per-organization admins are a multi-institution non-goal; see
    docs/ORGANIZATION_MEMBERSHIP_DESIGN.md § 3.
    """
    _require_current_user(request, admin_only=True)
    with SessionLocal() as db:
        users = db.scalars(
            select(User)
            .options(joinedload(User.tenant))
            .order_by(User.created_at.desc())
        ).all()
        return JSONResponse(
            content={"users": [_serialize_user(user) for user in users]}
        )


@app.post("/api/admin/users")
async def create_user(request: Request):
    current_user = _require_current_user(request, admin_only=True)
    payload = await _read_json_object(request)

    email = _normalize_email(str(payload.get("email") or ""))
    full_name = str(payload.get("full_name") or payload.get("name") or "").strip()
    password = str(payload.get("password") or "")
    role = str(payload.get("role") or "professor").strip().lower()
    tenant_name = str(payload.get("tenant_name") or "").strip()

    if role not in {"admin", "professor"}:
        raise HTTPException(status_code=400, detail="Role must be admin or professor")
    if not email or not full_name:
        raise HTTPException(status_code=400, detail="Email and full name are required")
    _validate_password_input(password)

    with SessionLocal() as db:
        if db.scalar(select(User).where(User.email == email)):
            raise HTTPException(
                status_code=409, detail="A user with that email already exists"
            )

        tenant = _create_tenant(
            db, tenant_name or _generate_tenant_name(full_name, email)
        )
        user = User(
            tenant_id=tenant.id,
            organization_id=_member_organization_id(db, current_user),
            email=email,
            full_name=full_name,
            password_hash=_hash_password(password),
            role=role,
            is_active=True,
        )
        db.add(user)
        db.commit()
        # Refresh with tenant loaded
        user = db.scalar(
            select(User).options(joinedload(User.tenant)).where(User.id == user.id)
        )

        return JSONResponse(
            status_code=201,
            content={
                "user": _serialize_user(user),  # Still works since we're in session
                "created_by": current_user["email"],
            },
        )


@app.patch("/api/admin/users/{user_id}")
async def update_user(request: Request, user_id: str):
    """Update a user (admin only)."""
    current_user = _require_current_user(request, admin_only=True)
    payload = await _read_json_object(request)

    suspension = payload.get("suspended")
    # bool("false") is True, so a JSON string "false" used to SUSPEND the user.
    if suspension is not None and not isinstance(suspension, bool):
        raise HTTPException(status_code=400, detail="suspended must be true or false")
    membership = payload.get("member")
    if membership is not None and not isinstance(membership, bool):
        raise HTTPException(status_code=400, detail="member must be true or false")
    is_active = (not suspension) if suspension is not None else None
    # A malformed id reached the UUID column and Postgres answered with a 500.
    try:
        uuid.UUID(user_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="User not found") from None

    with SessionLocal() as db:
        result = db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")

        if suspension is True:
            if str(user.id) == str(current_user.get("id")):
                raise HTTPException(
                    status_code=400, detail="You cannot suspend your own account"
                )
            if user.role == "admin":
                other_admins = db.scalar(
                    select(func.count())
                    .select_from(User)
                    .where(
                        User.role == "admin",
                        User.is_active.is_(True),
                        User.id != user.id,
                    )
                )
                if not other_admins:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot suspend the last active administrator",
                    )

        if suspension is not None:
            user.is_active = is_active
        # Membership grants sharing, the colleague list and creating terms and
        # courses (docs/ORGANIZATION_MEMBERSHIP_DESIGN.md). Removing someone keeps
        # what they shared shared; they only stop seeing organization-wide shares.
        if membership is True and not user.organization_id:
            organization_id = _member_organization_id(db, current_user)
            if not organization_id:
                raise HTTPException(
                    status_code=409,
                    detail="There is no organization to add them to yet",
                )
            user.organization_id = organization_id
        elif membership is False and user.organization_id:
            if str(user.id) == str(current_user.get("id")):
                raise HTTPException(
                    status_code=400,
                    detail="You cannot remove yourself from the organization",
                )
            user.organization_id = None
        db.add(user)
        db.commit()
        db.refresh(user)
        user = db.scalar(
            select(User).options(joinedload(User.tenant)).where(User.id == user.id)
        )
        return JSONResponse(status_code=200, content={"user": _serialize_user(user)})


# ============================================================
# Admin - Bulk user import / export
# ============================================================

#: Columns accepted when importing users. Extra columns are ignored so a file
#: exported from this endpoint can be edited and re-imported safely even though
#: the export carries read-only audit fields.
MAX_USER_IMPORT_ROWS = 500

USER_IMPORT_COLUMNS = (
    "email",
    "full_name",
    "name",
    "role",
    "password",
    "tenant_name",
    "is_active",
)

#: Columns emitted when exporting users. Credential material (password hashes,
#: reset tokens) is deliberately absent.
USER_EXPORT_COLUMNS = (
    "email",
    "full_name",
    "role",
    "is_active",
    "tenant_name",
    "created_at",
    "last_login_at",
)


def _coerce_import_bool(value: Any, default: bool = True) -> bool:
    """Interpret a spreadsheet-style boolean (true/false, 1/0, yes/no)."""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "active", "enabled"}


def _parse_user_import_content(
    content: str, file_format: str = "auto"
) -> tuple[list[dict[str, Any]], list[str]]:
    """Parse an uploaded user file into normalized row dicts.

    Accepts JSON (a list of objects, or an object with a ``users`` list) or CSV
    with a header row. Returns the rows plus file-level errors; per-row
    validation happens in the endpoint so admins receive a full report instead
    of failing on the first bad row.
    """
    text = (content or "").strip()
    if not text:
        return [], ["The file is empty."]

    normalized_format = (file_format or "auto").strip().lower()
    if normalized_format == "auto":
        normalized_format = "json" if text[0] in "[{" else "csv"

    if normalized_format == "json":
        try:
            parsed: Any = json.loads(text)
        except json.JSONDecodeError as exc:
            return [], [f"Invalid JSON: {exc.msg} (line {exc.lineno})."]
        if isinstance(parsed, dict):
            parsed = parsed.get("users")
        if not isinstance(parsed, list):
            return [], [
                "JSON must be a list of users or an object with a 'users' list."
            ]
        raw_rows: list[Any] = parsed
    else:
        reader = csv.DictReader(StringIO(text))
        if not reader.fieldnames:
            return [], ["CSV must include a header row."]
        # Undo the formula escape the CSV export adds (see ``_users_to_csv``).
        raw_rows = [
            {
                key: (
                    value[1:]
                    if isinstance(value, str)
                    and value.startswith("'")
                    and value[1:].startswith(_CSV_FORMULA_PREFIXES)
                    else value
                )
                for key, value in row.items()
            }
            for row in reader
        ]

    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, raw in enumerate(raw_rows, start=1):
        if not isinstance(raw, dict):
            errors.append(f"Row {index}: expected an object, got {type(raw).__name__}.")
            continue
        row = {
            str(key)
            .strip()
            .lower()
            .replace(" ", "_"): (value.strip() if isinstance(value, str) else value)
            for key, value in raw.items()
            if key is not None
        }
        rows.append({"__row__": index, **row})

    if not rows and not errors:
        errors.append("No user rows were found in the file.")
    return rows, errors


def _serialize_user_export(users: list[User]) -> list[dict[str, Any]]:
    """Build export rows for users, never including credential material."""
    rows: list[dict[str, Any]] = []
    for entry in users:
        tenant = getattr(entry, "tenant", None)
        rows.append(
            {
                "email": entry.email,
                "full_name": entry.full_name,
                "role": entry.role,
                "is_active": bool(entry.is_active),
                "tenant_name": tenant.name if tenant is not None else "",
                "created_at": (
                    entry.created_at.isoformat() if entry.created_at else ""
                ),
                "last_login_at": (
                    entry.last_login_at.isoformat() if entry.last_login_at else ""
                ),
            }
        )
    return rows


def _users_to_csv(rows: list[dict[str, Any]]) -> str:
    """Render export rows as CSV text with a stable column order.

    Names and workspace names are typed in by users (self-registration
    included), so a name such as ``=HYPERLINK(...)`` ran as a formula when an
    admin opened the export. Text cells are escaped like the report CSV;
    :func:`_parse_user_import_content` undoes it so a re-import round-trips.
    """
    buffer = StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=list(USER_EXPORT_COLUMNS), extrasaction="ignore"
    )
    writer.writeheader()
    writer.writerows(
        {
            key: _csv_text_cell(value) if isinstance(value, str) else value
            for key, value in row.items()
        }
        for row in rows
    )
    return buffer.getvalue()


@app.get("/api/admin/users/export")
async def export_users(
    request: Request, file_format: str = Query("csv", alias="format")
):
    """Export every user account as CSV (default) or JSON (admin only).

    Password hashes and reset tokens are never included: only the fields needed
    to audit accounts or round-trip a re-import are returned.
    """
    _require_current_user(request, admin_only=True)
    with SessionLocal() as db:
        users = list(
            db.scalars(
                select(User)
                .options(joinedload(User.tenant))
                .order_by(User.created_at.asc())
            ).all()
        )
    rows = _serialize_user_export(users)

    if (file_format or "csv").strip().lower() == "json":
        return JSONResponse(
            content={"users": rows},
            headers={"Content-Disposition": 'attachment; filename="users.json"'},
        )

    return Response(
        content=_users_to_csv(rows),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="users.csv"'},
    )


@app.post("/api/admin/users/import")
async def import_users(request: Request) -> dict[str, Any]:
    """Bulk-create user accounts from a CSV or JSON payload (admin only).

    Supports a ``dry_run`` preview so an administrator can review exactly which
    rows would be created before committing. Rows whose email already exists are
    skipped, and rows without a password receive a generated temporary one that
    is returned once in the per-row report.
    """
    current_user = _require_current_user(request, admin_only=True)
    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid import payload")

    content = payload.get("content")
    if isinstance(content, (list, dict)):
        content = json.dumps(content)

    rows, parse_errors = _parse_user_import_content(
        str(content or ""), str(payload.get("format") or "auto")
    )
    if parse_errors:
        raise HTTPException(status_code=400, detail=" ".join(parse_errors))
    if len(rows) > MAX_USER_IMPORT_ROWS:
        # Every row costs a password hash, done synchronously: an unbounded file
        # froze the event loop for minutes.
        raise HTTPException(
            status_code=400,
            detail=f"At most {MAX_USER_IMPORT_ROWS} users can be imported at once",
        )

    dry_run = bool(payload.get("dry_run"))
    default_password = str(payload.get("default_password") or "")
    default_tenant_name = str(payload.get("default_tenant_name") or "").strip()
    default_role = str(payload.get("default_role") or "professor").strip().lower()

    results: list[dict[str, Any]] = []

    with SessionLocal() as db:
        # Every imported account joins the importing admin's organization.
        member_organization_id = _member_organization_id(db, current_user)
        # A shared tenant is only materialised when the import actually writes.
        shared_tenant = None
        if default_tenant_name and not dry_run:
            shared_tenant = _create_tenant(db, default_tenant_name)

        existing_emails = {
            str(email).lower() for (email,) in db.execute(select(User.email)).all()
        }

        for row in rows:
            index = int(row.get("__row__", 0))
            email = _normalize_email(str(row.get("email") or ""))
            full_name = str(row.get("full_name") or row.get("name") or "").strip()
            role = str(row.get("role") or default_role).strip().lower()

            if "@" not in email:
                results.append(
                    {
                        "row": index,
                        "email": email,
                        "status": "error",
                        "detail": "A valid email address is required.",
                    }
                )
                continue
            if not full_name:
                results.append(
                    {
                        "row": index,
                        "email": email,
                        "status": "error",
                        "detail": "Full name is required.",
                    }
                )
                continue
            if role not in {"admin", "professor"}:
                results.append(
                    {
                        "row": index,
                        "email": email,
                        "status": "error",
                        "detail": "Role must be admin or professor.",
                    }
                )
                continue
            if email in existing_emails:
                results.append(
                    {
                        "row": index,
                        "email": email,
                        "status": "skipped",
                        "detail": "A user with that email already exists.",
                    }
                )
                continue

            password = str(row.get("password") or "") or default_password
            temporary_password = ""
            if not password:
                temporary_password = f"Tmp-{secrets.token_urlsafe(9)}"
                password = temporary_password
            try:
                _validate_password_input(password)
            except HTTPException as exc:
                results.append(
                    {
                        "row": index,
                        "email": email,
                        "status": "error",
                        "detail": str(exc.detail),
                    }
                )
                continue

            entry: dict[str, Any] = {
                "row": index,
                "email": email,
                "status": "preview" if dry_run else "created",
                "detail": "Would be created." if dry_run else "User created.",
            }
            if temporary_password:
                entry["temporary_password"] = temporary_password

            # Counted in a dry run too, or the preview promised to create every
            # repeat of an email that the real import then skips.
            existing_emails.add(email)
            if not dry_run:
                tenant_name = str(row.get("tenant_name") or "").strip()
                tenant = shared_tenant or _create_tenant(
                    db, tenant_name or _generate_tenant_name(full_name, email)
                )
                db.add(
                    User(
                        tenant_id=tenant.id,
                        organization_id=member_organization_id,
                        email=email,
                        full_name=full_name,
                        password_hash=_hash_password(password),
                        role=role,
                        is_active=_coerce_import_bool(
                            row.get("is_active"), default=True
                        ),
                    )
                )

            results.append(entry)

        if not dry_run:
            db.commit()

    summary = Counter(item["status"] for item in results)
    return {
        "dry_run": dry_run,
        "imported_by": current_user["email"],
        "created": summary.get("created", 0),
        "previewed": summary.get("preview", 0),
        "skipped": summary.get("skipped", 0),
        "failed": summary.get("error", 0),
        "results": results,
    }


# ============================================================
# Admin - Course Instructor Management (new many-to-many)
# ============================================================


@app.get("/api/admin/courses-with-instructors")
async def admin_list_courses_with_instructors(request: Request) -> dict[str, Any]:
    """Admin view: all courses with their assigned instructors."""
    _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.assignment_modes import (
        recommend_mode_for_assignment_type,
    )

    try:
        with SessionLocal() as db:
            courses = (
                db.query(Course)
                .options(joinedload(Course.organization))
                .order_by(Course.name)
                .all()
            )

            result = []
            for course in courses:
                instructors = (
                    db.query(User)
                    .join(CourseInstructor)
                    .filter(CourseInstructor.course_id == course.id)
                    .all()
                )
                assignments = (
                    db.query(Assignment)
                    .filter(Assignment.course_id == course.id)
                    .order_by(Assignment.created_at.desc())
                    .all()
                )

                result.append(
                    {
                        "id": course.id,
                        "name": course.name,
                        "code": course.code,
                        "term": course.term,
                        "year": course.year,
                        "term_id": str(course.term_id) if course.term_id else None,
                        "department": course.department,
                        "description": course.description,
                        "organization_id": course.organization_id,
                        "organization_name": (
                            course.organization.name if course.organization else None
                        ),
                        "instructors": [
                            {
                                "id": u.id,
                                "email": u.email,
                                "full_name": u.full_name,
                                "role": u.role,
                            }
                            for u in instructors
                        ],
                        "assignment_count": len(assignments),
                        "assignments": [
                            {
                                "id": a.id,
                                "name": a.name,
                                "term": a.term,
                                "version": a.version,
                                "assignment_type": a.assignment_type,
                                "recommended_mode": recommend_mode_for_assignment_type(
                                    a.assignment_type
                                ),
                                "due_at": (a.due_at.isoformat() if a.due_at else None),
                            }
                            for a in assignments
                        ],
                    }
                )

            return {"courses": result}
    except Exception:
        logger.exception("Failed to load courses with instructors for admin")
        return {"courses": []}


@app.post("/api/admin/course-instructors")
async def admin_assign_instructor_to_course(request: Request):
    """Assign a user as instructor to a course."""
    _require_current_user(request, admin_only=True)
    data = await _read_json_object(request)

    course_id = data.get("course_id")
    user_id = data.get("user_id")
    role = data.get("role", "instructor")

    if not course_id or not user_id:
        return JSONResponse(
            status_code=400, content={"error": "course_id and user_id are required"}
        )

    try:
        with SessionLocal() as db:
            # Check if already exists
            existing = (
                db.query(CourseInstructor)
                .filter(
                    CourseInstructor.course_id == course_id,
                    CourseInstructor.user_id == user_id,
                )
                .first()
            )

            if existing:
                existing.role = role
                db.commit()
                return {"success": True, "message": "Role updated"}

            assignment = CourseInstructor(
                course_id=course_id, user_id=user_id, role=role
            )
            db.add(assignment)
            db.commit()

            return {"success": True, "message": "Instructor assigned"}
    except Exception:
        logger.exception("Failed to assign instructor")
        return JSONResponse(
            status_code=500, content={"error": "Failed to assign instructor"}
        )


@app.delete("/api/admin/course-instructors")
async def admin_remove_instructor_from_course(request: Request):
    """Remove an instructor assignment from a course."""
    _require_current_user(request, admin_only=True)
    data = await _read_json_object(request)

    course_id = data.get("course_id")
    user_id = data.get("user_id")

    if not course_id or not user_id:
        return JSONResponse(
            status_code=400, content={"error": "course_id and user_id are required"}
        )

    try:
        with SessionLocal() as db:
            deleted = (
                db.query(CourseInstructor)
                .filter(
                    CourseInstructor.course_id == course_id,
                    CourseInstructor.user_id == user_id,
                )
                .delete()
            )
            db.commit()

            return {"success": True, "removed": deleted > 0}
    except Exception:
        logger.exception("Failed to remove instructor")
        return JSONResponse(
            status_code=500, content={"error": "Failed to remove instructor"}
        )


@app.get("/api/admin/retention")
async def get_retention_settings(request: Request):
    """Get the retention settings for the current tenant."""
    current_user = _require_current_user(request, admin_only=True)
    tenant_id = current_user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated with user")
    with SessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found")
        return JSONResponse(
            content={
                "retention_days": tenant.retention_days,
                "tenant_id": tenant_id,
            }
        )


@app.put("/api/admin/retention")
async def update_retention_settings(request: Request):
    """Update the retention settings for the current tenant."""
    current_user = _require_current_user(request, admin_only=True)
    tenant_id = current_user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status_code=400, detail="No tenant associated with user")
    payload = await _read_json_object(request)
    retention_days = payload.get("retention_days")
    if retention_days is not None and (
        isinstance(retention_days, bool)  # True/False are ints in Python
        or not isinstance(retention_days, int)
        or retention_days < 0
        or retention_days > 3650
    ):
        raise HTTPException(
            status_code=400,
            detail="retention_days must be an integer between 0 and 3650, or null",
        )
    with SessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
        if not tenant:
            raise HTTPException(status_code=404, detail="Tenant not found")
        tenant.retention_days = retention_days
        db.commit()
        return JSONResponse(
            content={
                "retention_days": tenant.retention_days,
                "tenant_id": tenant_id,
            }
        )


def generate_synthetic_code(index: int, language: str, similarity_type: str) -> str:
    """Generate synthetic code for testing different similarity types."""

    if language == "python":
        if similarity_type == "type1_exact":
            # Generate base code for exact copying
            return f'''"""
Basic mathematical utilities - Sample {index}
"""

def fibonacci_iterative(n):
    """Calculate nth Fibonacci number iteratively."""
    if n <= 1:
        return n
    a, b = 0, 1
    for _ in range(2, n + 1):
        a, b = b, a + b
    return b

def check_prime(num):
    """Check if number is prime."""
    if num <= 1:
        return False
    if num <= 3:
        return True
    if num % 2 == 0 or num % 3 == 0:
        return False
    i = 5
    while i * i <= num:
        if num % i == 0 or num % (i + 2) == 0:
            return False
        i += 6
    return True

def sort_bubble(arr):
    """Bubble sort implementation."""
    n = len(arr)
    for i in range(n):
        for j in range(0, n - i - 1):
            if arr[j] > arr[j + 1]:
                arr[j], arr[j + 1] = arr[j + 1], arr[j]
    return arr

# Test the functions
result_fib = fibonacci_iterative({index})
result_prime = check_prime({index})
test_data = [{index}, {index+1}, {index+2}]
result_sort = sort_bubble(test_data)

print(f"Fibonacci({index}) = {{result_fib}}")
print(f"Prime check for {index}: {{result_prime}}")
print(f"Sorted data: {{result_sort}}")
'''

        elif similarity_type == "type2_renamed":
            # Generate code with renamed identifiers for Type 2 testing
            return f'''"""
Mathematics computation module - Sample {index}
"""

def compute_fibonacci_number(target):
    """Compute fibonacci sequence value."""
    if target <= 1:
        return target
    previous, current = 0, 1
    for _ in range(2, target + 1):
        previous, current = current, previous + current
    return current

def validate_prime(candidate):
    """Validate if candidate is prime number."""
    if candidate <= 1:
        return False
    if candidate <= 3:
        return True
    if candidate % 2 == 0 or candidate % 3 == 0:
        return False
    divisor = 5
    while divisor * divisor <= candidate:
        if candidate % divisor == 0 or candidate % (divisor + 2) == 0:
            return False
        divisor += 6
    return True

def arrange_elements_bubble(input_list):
    """Arrange list elements using bubble technique."""
    list_length = len(input_list)
    for pass_num in range(list_length):
        for element_idx in range(0, list_length - pass_num - 1):
            if input_list[element_idx] > input_list[element_idx + 1]:
                input_list[element_idx], input_list[element_idx + 1] = input_list[element_idx + 1], input_list[element_idx]
    return input_list

# Execute test cases
fibonacci_value = compute_fibonacci_number({index})
prime_status = validate_prime({index})
sample_values = [{index}, {index+1}, {index+2}]
organized_values = arrange_elements_bubble(sample_values)

print(f"Fibonacci number {index}: {{fibonacci_value}}")
print(f"Is {index} prime: {{prime_status}}")
print(f"Organized values: {{organized_values}}")
'''

        elif similarity_type == "type3_modified":
            # Generate code with modified structure (added comments, different organization)
            return f'''"""
Advanced mathematical utilities with detailed documentation - Sample {index}
Created for comprehensive testing of similarity detection algorithms
"""

# Import necessary modules for mathematical operations
import math

def calculate_fibonacci(n):
    """
    Calculate the nth Fibonacci number using an iterative approach.

    This function implements the classic Fibonacci sequence calculation
    using a bottom-up dynamic programming approach for efficiency.

    Args:
        n (int): The position in the Fibonacci sequence

    Returns:
        int: The nth Fibonacci number
    """
    # Handle base cases
    if n <= 1:
        return n

    # Initialize variables for iterative calculation
    a, b = 0, 1

    # Iterate through the sequence
    for iteration in range(2, n + 1):
        # Update values for next iteration
        a, b = b, a + b

    return b

def is_prime(number):
    """
    Determine whether a given number is prime.

    Uses an optimized trial division algorithm with 6k±1 optimization.

    Args:
        number (int): The number to check for primality

    Returns:
        bool: True if prime, False otherwise
    """
    # Handle edge cases first
    if number <= 1:
        return False
    if number <= 3:
        return True

    # Check divisibility by 2 and 3
    if number % 2 == 0 or number % 3 == 0:
        return False

    # Check divisibility by numbers of form 6k±1
    i = 5
    while i * i <= number:
        if number % i == 0 or number % (i + 2) == 0:
            return False
        i += 6

    return True

def bubble_sort(arr):
    """
    Sort an array using the bubble sort algorithm.

    This is a simple comparison-based sorting algorithm that repeatedly
    steps through the list, compares adjacent elements and swaps them
    if they are in the wrong order.

    Args:
        arr (list): The array to sort

    Returns:
        list: The sorted array
    """
    n = len(arr)

    # Outer loop for each pass
    for i in range(n):
        # Inner loop for comparisons in this pass
        for j in range(0, n - i - 1):
            # Swap if elements are in wrong order
            if arr[j] > arr[j + 1]:
                arr[j], arr[j + 1] = arr[j + 1], arr[j]

    return arr

# Main execution block
if __name__ == "__main__":
    # Test fibonacci calculation
    fib_result = calculate_fibonacci({index})

    # Test prime checking
    prime_result = is_prime({index})

    # Test sorting functionality
    sample_array = [{index}, {index+1}, {index+2}, {index+3}, {index+4}]
    sorted_array = bubble_sort(sample_array)

    # Display results
    print(f"Fibonacci({index}) = {{fib_result}}")
    print(f"Is {index} prime? {{prime_result}}")
    print(f"Sorted array: {{sorted_array}}")
'''

        elif similarity_type == "type4_semantic":
            # Generate semantically equivalent code with different algorithms
            return f'''"""
Alternative mathematical implementations - Sample {index}
Demonstrating different approaches to achieve same results
"""

def fibonacci_recursive(n):
    """Calculate Fibonacci using recursive approach."""
    if n <= 1:
        return n
    return fibonacci_recursive(n-1) + fibonacci_recursive(n-2)

def prime_trial_division(num):
    """Check primality using trial division up to square root."""
    if num < 2:
        return False
    for i in range(2, int(num ** 0.5) + 1):
        if num % i == 0:
            return False
    return True

def selection_sort(items):
    """Sort using selection sort algorithm."""
    for i in range(len(items)):
        min_idx = i
        for j in range(i+1, len(items)):
            if items[j] < items[min_idx]:
                min_idx = j
        items[i], items[min_idx] = items[min_idx], items[i]
    return items

# Alternative implementations for same functionality
def fibonacci_matrix(n):
    """Calculate Fibonacci using matrix exponentiation concept."""
    if n == 0:
        return 0
    # Simplified iterative matrix approach
    a, b = 1, 1
    for _ in range(2, n):
        a, b = b, a + b
    return b if n > 1 else 1

# Test different algorithmic approaches
recursive_fib = fibonacci_recursive(min({index}, 10))  # Limit recursion depth
matrix_fib = fibonacci_matrix({index})
trial_prime = prime_trial_division({index})

test_list = [{index}, {index+2}, {index+1}]
selection_sorted = selection_sort(test_list.copy())

print(f"Recursive Fibonacci: {{recursive_fib}}")
print(f"Matrix Fibonacci: {{matrix_fib}}")
print(f"Trial division prime check: {{trial_prime}}")
print(f"Selection sorted: {{selection_sorted}}")
'''

        elif similarity_type == "token_similarity":
            # Focus on token patterns and programming style
            return f'''
"""
Programming style demonstration - Sample {index}
Showcasing common programming patterns and token usage
"""

def process_data(data_list):
    """Process a list of data elements."""
    result = []
    for item in data_list:
        if item % 2 == 0:
            result.append(item * 2)
        else:
            result.append(item + 1)
    return result

def validate_input(value):
    """Validate input value with multiple checks."""
    if value is None:
        return False
    if not isinstance(value, int):
        return False
    if value < 0:
        return False
    if value > 1000:
        return False
    return True

def calculate_average(numbers):
    """Calculate average of number list."""
    if not numbers:
        return 0
    total = sum(numbers)
    count = len(numbers)
    return total / count

def find_maximum(items):
    """Find maximum value in collection."""
    if not items:
        return None
    max_val = items[0]
    for item in items:
        if item > max_val:
            max_val = item
    return max_val

# Demonstrate common programming patterns
sample_data = [{index}, {index+1}, {index+2}, {index+3}]
processed = process_data(sample_data)
is_valid = validate_input({index})
average = calculate_average(sample_data)
maximum = find_maximum(sample_data)

print("Processed data:", processed)
print("Input validation:", is_valid)
print("Average value:", average)
print("Maximum value:", maximum)
'''

        elif similarity_type == "structural_similarity":
            # Focus on code structure and organization
            return f'''"""
Well-structured code with clear organization - Sample {index}
Demonstrating good software engineering practices
"""

class MathUtils:
    """Utility class for mathematical operations."""

    @staticmethod
    def fibonacci(n):
        """Calculate nth Fibonacci number."""
        if n <= 1:
            return n
        a, b = 0, 1
        for _ in range(2, n + 1):
            a, b = b, a + b
        return b

    @staticmethod
    def is_prime(num):
        """Check if number is prime."""
        if num <= 1:
            return False
        if num <= 3:
            return True
        if num % 2 == 0 or num % 3 == 0:
            return False
        i = 5
        while i * i <= num:
            if num % i == 0 or num % (i + 2) == 0:
                return False
            i += 6
        return True

class SortingUtils:
    """Utility class for sorting operations."""

    @staticmethod
    def bubble_sort(arr):
        """Sort array using bubble sort."""
        n = len(arr)
        for i in range(n):
            for j in range(0, n - i - 1):
                if arr[j] > arr[j + 1]:
                    arr[j], arr[j + 1] = arr[j + 1], arr[j]
        return arr

class DataProcessor:
    """Class for processing data collections."""

    def __init__(self, data):
        self.data = data
        self.processed = False

    def process(self):
        """Process the data."""
        if self.processed:
            return self.data

        # Apply mathematical operations
        self.data = [MathUtils.fibonacci(x) if MathUtils.is_prime(x) else x for x in self.data]

        # Sort the results
        self.data = SortingUtils.bubble_sort(self.data)

        self.processed = True
        return self.data

    def get_statistics(self):
        """Get statistics about the data."""
        if not self.processed:
            self.process()

        return {{
            "count": len(self.data),
            "sum": sum(self.data),
            "average": sum(self.data) / len(self.data) if self.data else 0,
            "is_sorted": all(self.data[i] <= self.data[i+1] for i in range(len(self.data)-1))
        }}

# Usage example
processor = DataProcessor([{index}, {index+1}, {index+2}])
result = processor.process()
stats = processor.get_statistics()

print(f"Processed data: {{result}}")
print(f"Statistics: {{stats}}")
'''

        else:  # semantic_similarity or default
            # Generate conceptually similar but different implementations
            return f'''"""
Creative problem-solving approaches - Sample {index}
Demonstrating different thinking patterns for same problems
"""

# Approach 1: Functional programming style
def compute_sequence_value(position):
    """Compute value at given position using functional approach."""
    def fib_generator():
        a, b = 0, 1
        while True:
            yield a
            a, b = b, a + b

    gen = fib_generator()
    for _ in range(position + 1):
        result = next(gen)
    return result

# Approach 2: Using memoization
def get_sequence_value(n, cache=None):
    """Get sequence value with caching for efficiency."""
    if cache is None:
        cache = {{}}

    if n in cache:
        return cache[n]

    if n <= 1:
        cache[n] = n
    else:
        cache[n] = get_sequence_value(n-1, cache) + get_sequence_value(n-2, cache)

    return cache[n]

# Approach 3: Mathematical formula approximation
def approximate_sequence(n):
    """Approximate sequence value using mathematical formula."""
    if n <= 1:
        return n

    # Using Binet's formula approximation
    phi = (1 + 5**0.5) / 2
    return round(phi**n / 5**0.5)

# Different primality testing approaches
def primality_test_traditional(n):
    """Traditional primality test."""
    if n < 2:
        return False
    for i in range(2, int(n**0.5) + 1):
        if n % i == 0:
            return False
    return True

def primality_test_optimized(n):
    """Optimized primality test with early exits."""
    if n <= 1:
        return False
    if n <= 3:
        return True
    if n % 2 == 0 or n % 3 == 0:
        return False

    i = 5
    while i * i <= n:
        if n % i == 0 or n % (i + 2) == 0:
            return False
        i += 6
    return True

# Test different approaches
fib1 = compute_sequence_value({index})
fib2 = get_sequence_value({index})
fib3 = approximate_sequence({index})

prime1 = primality_test_traditional({index})
prime2 = primality_test_optimized({index})

print(f"Functional approach: {{fib1}}")
print(f"Memoized approach: {{fib2}}")
print(f"Formula approach: {{fib3}}")
print(f"Traditional prime check: {{prime1}}")
print(f"Optimized prime check: {{prime2}}")
'''
    elif language == "java":
        base_code = f"""/**
 * Synthetic Java code sample {index}
 * Generated for testing purposes
 */
public class SampleProgram{index} {{
    /**
     * Calculate the nth Fibonacci number
     */
    public static int calculateFibonacci(int n) {{
        if (n <= 1) {{
            return n;
        }}

        int a = 0, b = 1;
        for (int i = 2; i <= n; i++) {{
            int temp = a + b;
            a = b;
            b = temp;
        }}
        return b;
    }}

    /**
     * Check if a number is prime
     */
    public static boolean isPrime(int number) {{
        if (number <= 1) {{
            return false;
        }}
        if (number <= 3) {{
            return true;
        }}
        if (number % 2 == 0 || number % 3 == 0) {{
            return false;
        }}

        for (int i = 5; i * i <= number; i += 6) {{
            if (number % i == 0 || number % (i + 2) == 0) {{
                return false;
            }}
        }}
        return true;
    }}

    public static void main(String[] args) {{
        int fibResult = calculateFibonacci({index});
        boolean primeResult = isPrime({index});

        System.out.println("Fibonacci({index}) = " + fibResult);
        System.out.println("Is {index} prime? " + primeResult);
    }}
}}
"""
    elif language == "javascript":
        base_code = f"""/**
 * Synthetic JavaScript code sample {index}
 * Generated for testing purposes
 */

/**
 * Calculate the nth Fibonacci number using iteration
 * @param {{number}} n - The index of the Fibonacci number to calculate
 * @returns {{number}} The nth Fibonacci number
 */
function calculateFibonacci(n) {{
    if (n <= 1) {{
        return n;
    }}

    let a = 0, b = 1;
    for (let i = 2; i <= n; i++) {{
        [a, b] = [b, a + b];
    }}
    return b;
}}

/**
 * Check if a number is prime
 * @param {{number}} number - The number to check
 * @returns {{boolean}} True if the number is prime, false otherwise
 */
function isPrime(number) {{
    if (number <= 1) {{
        return false;
    }}
    if (number <= 3) {{
        return true;
    }}
    if (number % 2 === 0 || number % 3 === 0) {{
        return false;
    }}

    for (let i = 5; i * i <= number; i += 6) {{
        if (number % i === 0 || number % (i + 2) === 0) {{
            return false;
        }}
    }}
    return true;
}}

// Main execution
const fibResult = calculateFibonacci({index});
const primeResult = isPrime({index});

console.log(`Fibonacci({index}) = ${{fibResult}}`);
console.log(`Is {index} prime? ${{primeResult}}`);
"""
    else:  # cpp
        base_code = f"""/**
 * Synthetic C++ code sample {index}
 * Generated for testing purposes
 */

#include <iostream>
#include <vector>
#include <algorithm>

/**
 * Calculate the nth Fibonacci number using iteration
 */
int calculateFibonacci(int n) {{
    if (n <= 1) {{
        return n;
    }}

    int a = 0, b = 1;
    for (int i = 2; i <= n; ++i) {{
        int temp = a + b;
        a = b;
        b = temp;
    }}
    return b;
}}

/**
 * Check if a number is prime
 */
bool isPrime(int number) {{
    if (number <= 1) {{
        return false;
    }}
    if (number <= 3) {{
        return true;
    }}
    if (number % 2 == 0 || number % 3 == 0) {{
        return false;
    }}

    for (int i = 5; i * i <= number; i += 6) {{
        if (number % i == 0 || number % (i + 2) == 0) {{
            return false;
        }}
    }}
    return true;
}}

/**
 * Sort an array using bubble sort
 */
void bubbleSort(std::vector<int>& arr) {{
    int n = arr.size();
    for (int i = 0; i < n; ++i) {{
        for (int j = 0; j < n - i - 1; ++j) {{
            if (arr[j] > arr[j + 1]) {{
                std::swap(arr[j], arr[j + 1]);
            }}
        }}
    }}
}}

int main() {{
    int fibResult = calculateFibonacci({index});
    bool primeResult = isPrime({index});

    std::cout << "Fibonacci({index}) = " << fibResult << std::endl;
    std::cout << "Is {index} prime? " << (primeResult ? "true" : "false") << std::endl;

    return 0;
}}
"""

    return base_code


def apply_plagiarism_transforms(code: str, language: str) -> str:
    """Apply transformations that simulate plagiarism."""
    import re

    # Remove comments
    if language == "python":
        code = re.sub(r'""".*?"""', "", code, flags=re.DOTALL)
        code = re.sub(r"#.*$", "", code, flags=re.MULTILINE)
    elif language == "java" or language == "javascript" or language == "cpp":
        code = re.sub(r"/\*.*?\*/", "", code, flags=re.DOTALL)
        code = re.sub(r"//.*$", "", code, flags=re.MULTILINE)

    # Variable renaming
    code = re.sub(r"\bfib_result\b", "fib_num", code)
    code = re.sub(r"\bprime_result\b", "is_prime_result", code)
    code = re.sub(r"\bsample_array\b", "numbers", code)
    code = re.sub(r"\bsorted_array\b", "sorted_numbers", code)

    # Change spacing
    code = re.sub(r"    ", "  ", code)  # Reduce indentation
    code = re.sub(r"\n\s*\n", "\n", code)  # Remove extra blank lines

    return code


def apply_clone_transforms(code: str, language: str) -> str:
    """Apply transformations that create Type 1 clones."""
    import re

    # Minor changes like renaming variables
    code = re.sub(r"\bcalculateFibonacci\b", "computeFibonacci", code)
    code = re.sub(r"\bisPrime\b", "checkPrime", code)
    code = re.sub(r"\bbubbleSort\b", "sortArray", code)

    # Change string literals slightly
    code = re.sub(r'"', "'", code)
    code = re.sub(r"'", '"', code)

    return code


def apply_mixed_transforms(code: str, language: str) -> str:
    """Apply mixed transformations."""
    code = apply_plagiarism_transforms(code, language)
    code = apply_clone_transforms(code, language)
    return code


def apply_renaming_transforms(code: str, language: str) -> str:
    """Apply identifier renaming transformations for Type 2 clones."""
    import re

    # Rename common variable and function names
    renames = {
        r"\bfibonacci_iterative\b": "compute_fibonacci",
        r"\bcalculate_fibonacci\b": "get_fibonacci_value",
        r"\bcheck_prime\b": "validate_primality",
        r"\bis_prime\b": "test_prime_number",
        r"\bbubble_sort\b": "perform_bubble_sort",
        r"\bsort_bubble\b": "execute_sorting",
        r"\bfib_result\b": "fibonacci_result",
        r"\bprime_result\b": "primality_result",
        r"\bsample_array\b": "input_data",
        r"\btest_data\b": "sample_values",
        r"\bsorted_array\b": "ordered_data",
        r"\ba\b": "first_value",
        r"\bb\b": "second_value",
        r"\bi\b": "counter",
        r"\bj\b": "inner_counter",
        r"\bn\b": "size",
        r"\barr\b": "array_data",
        r"\bnum\b": "number",
        r"\bvalue\b": "current_value",
        r"\bitem\b": "element",
    }

    for pattern, replacement in renames.items():
        code = re.sub(pattern, replacement, code)

    return code


def apply_structural_transforms(code: str, language: str) -> str:
    """Apply structural modifications for Type 3 clones."""
    import re

    # Add comments and restructure code
    if language == "python":
        # Add inline comments
        code = re.sub(r"(\s+)(for.*:)", r"\1\2  # Loop through elements", code)
        code = re.sub(r"(\s+)(if.*:)", r"\1\2  # Conditional check", code)
        code = re.sub(r"(\s+)(return.*)", r"\1\2  # Return result", code)

        # Add extra blank lines and reorganize
        lines = code.split("\n")
        new_lines = []
        for i, line in enumerate(lines):
            new_lines.append(line)
            # Add blank lines before function definitions and major blocks
            if re.match(r"\s*def\s+", line) and i > 0:
                new_lines.append("")
        code = "\n".join(new_lines)

    return code


def apply_token_transforms(code: str, language: str) -> str:
    """Apply token-level transformations for token similarity."""
    import re

    # Change coding style patterns while keeping similar token usage
    # Change single quotes to double quotes and vice versa
    code = re.sub(r"'([^']*)'", r'"\1"', code)
    code = re.sub(r'"([^"]*)"', r"'\1'", code)

    # Change operator spacing
    code = re.sub(r"(\w)\s*([+\-*/=<>!&|]+)\s*(\w)", r"\1 \2 \3", code)

    # Change comment style slightly
    if language == "python":
        code = re.sub(r"# (.*)", r"# \1 - comment", code)

    return code


def apply_organization_transforms(code: str, language: str) -> str:
    """Apply organizational changes for structural similarity."""
    import re

    if language == "python":
        # Reorganize imports and function definitions
        lines = code.split("\n")
        imports = []
        functions = []
        other_lines = []

        for line in lines:
            if re.match(r"^(import|from)", line):
                imports.append(line)
            elif re.match(r"^\s*def\s+", line):
                functions.append(line)
            else:
                other_lines.append(line)

        # Reorganize with functions first, then other code
        code = "\n".join(functions + [""] + other_lines + [""] + imports)

    return code


def apply_semantic_transforms(code: str, language: str) -> str:
    """Apply semantic-level transformations."""
    import re

    # Change algorithmic approaches while maintaining similar functionality
    # For example, change iterative to recursive approaches (simplified)
    code = re.sub(
        r"for.*range.*:",
        r"# Iterative approach changed to different logic",
        code,
        count=1,
    )

    # Add semantic comments
    code = re.sub(r"(def\s+\w+)", r"# Function implements core algorithm\n\1", code)

    return code


#: Per-upload choices that outrank workspace settings for one job.
UPLOAD_CHOICE_KEYS = ("source_scan_enabled_override", "previous_term_override")
#: Upload facts the analysis keeps on the job: the files it did not read.
UPLOAD_CARRIED_KEYS = (*UPLOAD_CHOICE_KEYS, "skipped_files")


def _upload_choices(job_id: str) -> dict[str, Any]:
    """What the upload endpoint recorded that the analysis (maybe a worker) needs."""
    job = _jobs.get(job_id) or {}
    return {key: job[key] for key in UPLOAD_CARRIED_KEYS if key in job}


def _previous_term_override(value: str | None) -> str | JSONResponse | None:
    """Validate an upload's previous-term choice (None = workspace setting)."""
    if value in (None, ""):
        return None
    choice = str(value).strip().lower()
    if choice not in ("off", *previous_term.MODES):
        return JSONResponse(
            status_code=400,
            content={
                "error": "previous_term_matching must be off, same_course_only "
                "or all_historical_courses"
            },
        )
    return choice


def _discard_upload(job_id: str, job_dir: PathLib) -> None:
    """Drop a rejected upload's directory AND its in-memory job entry.

    Rejected uploads removed (at best) the directory and always left a
    "processing" entry in ``_jobs`` that nothing ever completed or swept.
    """
    shutil.rmtree(job_dir, ignore_errors=True)
    _jobs.pop(job_id, None)


def _assignment_access_error(
    current_user: dict[str, Any] | None, assignment_id: str | None
) -> JSONResponse | None:
    """403/400 response when the uploader may not file a job under ``assignment_id``.

    The id was used unchecked, so an upload could be attached to another
    workspace's assignment: its settings applied, its roster used to link
    submissions to students, and the job counted in its course analytics.
    """
    if not assignment_id:
        return None
    try:
        with SessionLocal() as db:
            course_id = academic_access.course_id_for_assignment(db, assignment_id)
            if not course_id or not academic_access.can_read_course(
                db, current_user, course_id
            ):
                return JSONResponse(
                    status_code=403,
                    content={"error": "The selected assignment is not available."},
                )
    except SQLAlchemyError:
        logger.warning("Could not verify assignment %s", assignment_id, exc_info=True)
        return JSONResponse(
            status_code=400,
            content={"error": "The selected assignment could not be loaded."},
        )
    return None


async def _save_starter_files(
    starter_files: list[UploadFile], job_dir: PathLib
) -> tuple[list[str], str | None]:
    """Save instructor starter files under ``job_dir/starter``.

    Starter files get the same per-file limits as submissions; they used to be
    read whole and unchecked, so one oversized "starter" bypassed the upload
    limits and was then matched line by line against every submission.

    Returns:
        (decoded starter sources, error message or ``None``).
    """
    starter_sources: list[str] = []
    if not starter_files:
        return starter_sources, None
    starter_dir = job_dir / "starter"
    starter_dir.mkdir(exist_ok=True)
    max_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    for f in starter_files:
        if not (f.filename and _is_code_file(f.filename)):
            continue
        # One byte past the limit is enough to reject without buffering the rest.
        content = await f.read(max_bytes + 1)
        size_error = _check_submission_size(f.filename, content)
        if size_error:
            return [], f"Starter code: {size_error}"
        safe_name = PathLib(f.filename).name
        target = _unique_child_path(starter_dir, PathLib(safe_name))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        # Decoded like a submission, so a UTF-16 or Windows-1252 starter file
        # matches the students' copies instead of losing its non-ASCII text.
        starter_sources.append(_decode_submission(content))
    return starter_sources, None


@app.post("/api/upload")
async def upload_files(
    request: Request,
    files: list[UploadFile] = File(...),
    starter_files: list[UploadFile] = File(default=[]),
    course_name: str = Form(default=""),
    assignment_name: str = Form(default=""),
    assignment_id: str | None = Form(default=None),
    assignment_mode: str = Form(default=""),
    threshold: float = Form(default=0.5, ge=0.0, le=1.0),
    engine_keys: str = Form(default=""),
    tool_ids: str = Form(default=""),
    # None = not sent: the workspace/assignment setting decides (a True default
    # here switched the scan on for API clients whose workspace turned it off).
    source_scan_enabled: bool | None = Form(default=None),
    # None = the workspace's Previous Term Matching setting decides.
    previous_term_matching: str | None = Form(default=None),
):
    # Anonymous callers only reach this when ALLOW_ANONYMOUS_ANALYSIS is set.
    current_user = getattr(request.state, "user", None)
    if _is_guest_principal(current_user):
        # A guest demo session must not spend the deployment's GitHub / Stack
        # Overflow quota on anonymous requests. This override outranks the
        # tenant and assignment settings, so forcing it here sticks.
        source_scan_enabled = False
    access_error = _assignment_access_error(current_user, assignment_id)
    if access_error:
        return access_error
    previous_term_override = _previous_term_override(previous_term_matching)
    if isinstance(previous_term_override, JSONResponse):
        return previous_term_override
    job_id = str(uuid.uuid4())
    _jobs[job_id] = {
        **(
            {"source_scan_enabled_override": source_scan_enabled}
            if source_scan_enabled is not None
            else {}
        ),
        **(
            {"previous_term_override": previous_term_override}
            if previous_term_override
            else {}
        ),
        "status": "processing",
        "progress": _new_job_progress(),
        # Ownership is stamped at creation, not only when the background
        # analysis rebuilds this dict: the UI polls the job the instant the
        # upload returns, and that first poll must already pass the access
        # check instead of racing a job that is not yet attributable to anyone.
        "owner_user_id": current_user.get("id") if current_user else None,
        "tenant_id": current_user.get("tenant_id") if current_user else None,
        **_guest_job_flags(current_user),
    }
    job_dir = UPLOADS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    saved_files = []
    oversized: list[str] = []
    skipped: list[dict[str, str]] = []
    max_file_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    for f in files:
        if f.filename and not _is_code_file(f.filename):
            _note_skipped_file(skipped, PathLib(f.filename).name)
        if f.filename and _is_code_file(f.filename):
            # One byte past the limit is enough to reject without buffering the rest.
            content = await f.read(max_file_bytes + 1)
            size_error = _check_submission_size(f.filename, content)
            if size_error:
                oversized.append(size_error)
                continue
            safe_name = PathLib(f.filename).name
            target = _unique_child_path(job_dir, PathLib(safe_name))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            saved_files.append(str(target.relative_to(job_dir)))

    size_error = oversized[0] if oversized else None
    size_error = size_error or _check_submission_count(len(saved_files))
    if size_error:
        _discard_upload(job_id, job_dir)
        return JSONResponse(status_code=400, content={"error": size_error})

    starter_sources, starter_error = await _save_starter_files(starter_files, job_dir)
    if starter_error:
        _discard_upload(job_id, job_dir)
        return JSONResponse(status_code=400, content={"error": starter_error})

    if len(saved_files) < 2:
        _discard_upload(job_id, job_dir)
        return JSONResponse(
            status_code=400, content={"error": "At least 2 code files are required"}
        )
    if skipped:
        _jobs[job_id]["skipped_files"] = _skipped_files_summary(skipped)

    dispatch_analysis(
        job_id=job_id,
        job_dir=job_dir,
        course_name=course_name,
        assignment_name=assignment_name,
        assignment_id=assignment_id,
        assignment_mode=assignment_mode,
        threshold=threshold,
        current_user=current_user,
        engine_keys_raw=engine_keys,
        tool_ids_raw=tool_ids,
        starter_sources=starter_sources,
        job_overrides=_upload_choices(job_id),
    )
    return JSONResponse(content={"job_id": job_id, "status": "processing"})


@app.post("/api/upload-zip")
async def upload_zip(
    request: Request,
    file: UploadFile = File(...),
    starter_files: list[UploadFile] = File(default=[]),
    course_name: str = Form(default=""),
    assignment_name: str = Form(default=""),
    assignment_id: str | None = Form(default=None),
    assignment_mode: str = Form(default=""),
    threshold: float = Form(default=0.5, ge=0.0, le=1.0),
    engine_keys: str = Form(default=""),
    tool_ids: str = Form(default=""),
    # None = not sent: the workspace/assignment setting decides (a True default
    # here switched the scan on for API clients whose workspace turned it off).
    source_scan_enabled: bool | None = Form(default=None),
    # None = the workspace's Previous Term Matching setting decides.
    previous_term_matching: str | None = Form(default=None),
):
    # Anonymous callers only reach this when ALLOW_ANONYMOUS_ANALYSIS is set.
    current_user = getattr(request.state, "user", None)
    if _is_guest_principal(current_user):
        # See upload_files: a demo session never spends external API quota.
        source_scan_enabled = False
    access_error = _assignment_access_error(current_user, assignment_id)
    if access_error:
        return access_error
    if not file.filename or not file.filename.lower().endswith(".zip"):
        return JSONResponse(
            status_code=400, content={"error": "Please upload a .zip file"}
        )

    previous_term_override = _previous_term_override(previous_term_matching)
    if isinstance(previous_term_override, JSONResponse):
        return previous_term_override
    job_id = str(uuid.uuid4())
    _jobs[job_id] = {
        **(
            {"source_scan_enabled_override": source_scan_enabled}
            if source_scan_enabled is not None
            else {}
        ),
        **(
            {"previous_term_override": previous_term_override}
            if previous_term_override
            else {}
        ),
        "status": "processing",
        "progress": _new_job_progress(),
        # Ownership is stamped at creation, not only when the background
        # analysis rebuilds this dict: the UI polls the job the instant the
        # upload returns, and that first poll must already pass the access
        # check instead of racing a job that is not yet attributable to anyone.
        "owner_user_id": current_user.get("id") if current_user else None,
        "tenant_id": current_user.get("tenant_id") if current_user else None,
        **_guest_job_flags(current_user),
    }
    job_dir = UPLOADS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # The client-supplied filename is never used as a path: "../../x.zip" or an
    # absolute name made ``job_dir / file.filename`` write outside the job directory.
    zip_path = job_dir / "upload.zip"
    max_zip_bytes = 200 * 1024 * 1024  # 200 MB ZIP limit
    # Read at most one byte past the limit rather than buffering an arbitrary body.
    content = await file.read(max_zip_bytes + 1)
    if len(content) > max_zip_bytes:
        _discard_upload(job_id, job_dir)
        return JSONResponse(
            status_code=400,
            content={"error": "ZIP file exceeds the 200 MB size limit."},
        )
    zip_path.write_bytes(content)

    skipped: list[dict[str, str]] = []
    try:
        extracted = _extract_zip(zip_path, job_dir, skipped=skipped)
    except UploadTooLargeError as exc:
        _discard_upload(job_id, job_dir)
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
        # A corrupt, encrypted or unsupported archive was an unhandled 500.
        _discard_upload(job_id, job_dir)
        return JSONResponse(
            status_code=400,
            content={"error": "The file is not a valid, readable .zip archive."},
        )

    count_error = _check_submission_count(len(extracted))
    if count_error:
        _discard_upload(job_id, job_dir)
        return JSONResponse(status_code=400, content={"error": count_error})

    if len(extracted) < 2:
        _discard_upload(job_id, job_dir)
        return JSONResponse(
            status_code=400, content={"error": "Zip must contain at least 2 code files"}
        )
    if skipped:
        _jobs[job_id]["skipped_files"] = _skipped_files_summary(skipped)

    starter_sources, starter_error = await _save_starter_files(starter_files, job_dir)
    if starter_error:
        _discard_upload(job_id, job_dir)
        return JSONResponse(status_code=400, content={"error": starter_error})

    dispatch_analysis(
        job_id=job_id,
        job_dir=job_dir,
        course_name=course_name,
        assignment_name=assignment_name,
        assignment_id=assignment_id,
        assignment_mode=assignment_mode,
        threshold=threshold,
        current_user=current_user,
        engine_keys_raw=engine_keys,
        tool_ids_raw=tool_ids,
        starter_sources=starter_sources,
        job_overrides=_upload_choices(job_id),
    )
    return JSONResponse(content={"job_id": job_id, "status": "processing"})


def _ensure_job_row_for_ai_detector(
    job_id: str, job: dict[str, Any], total_submissions: int
) -> None:
    """Create the DB Job row for an AI-detector job so result rows satisfy the FK.

    Guest jobs (no tenant) skip DB persistence entirely: ``jobs.tenant_id`` is
    NOT NULL, so no row can exist for them and ``AIDetectionResult`` rows are
    in-memory/report-only by design.
    """
    tenant_id = job.get("tenant_id")
    if not tenant_id:
        return
    try:
        with SessionLocal() as db:
            if db.query(Job).filter(Job.id == job_id).first():
                return
            db.add(
                Job(
                    id=job_id,
                    tenant_id=tenant_id,
                    assignment_id=job.get("assignment_id"),
                    name=job.get("assignment_name") or f"AI Detector {job_id}",
                    status="completed",
                    threshold=0.5,
                    created_at=datetime.now(timezone.utc),
                    total_submissions=total_submissions,
                )
            )
            db.commit()
    except Exception:
        logger.warning(
            "Could not create job row for ai-detector job %s", job_id, exc_info=True
        )


def _finalize_ai_detection_job(job_id: str, submissions: dict[str, str]) -> None:
    """Score AI detection for a job in the background worker pool.

    Runs as a FastAPI background task (sync functions run off the event
    loop): /api/ai-detect returns immediately with a processing job and the
    results page polls /api/job/{id} until this completes.
    """
    try:
        ai_detection = _build_ai_detection_summary(submissions)
        job = _jobs[job_id]
        job["status"] = "completed"
        job["ai_detection"] = ai_detection
        job["summary"] = {
            "total_files": len(submissions),
            "flagged_files": ai_detection.get("flagged_count", 0),
            "highest_ai_probability": ai_detection.get("highest_score", 0.0),
            "average_ai_probability": ai_detection.get("average_score", 0.0),
        }
        _persist_job(job_id)
        _ensure_job_row_for_ai_detector(job_id, job, len(submissions))
        # A run filed under an assignment already has a "processing" row, which
        # the call above leaves alone; it stayed "processing" for good, so the
        # retention sweep never purged it and the queue counted it as active.
        _mark_ai_detection_row(job_id, "completed")
        try:
            _persist_ai_detection_results(job_id, ai_detection)
        except Exception:
            # Persistence failure must not fail an analysis that succeeded.
            logger.warning(
                "AI detection result persistence skipped for %s",
                job_id,
                exc_info=True,
            )
    except Exception:
        logger.exception("AI detection job %s failed", job_id)
        _jobs[job_id]["status"] = "failed"
        _persist_job(job_id)
        _mark_ai_detection_row(job_id, "failed", "AI detection failed.")


def _mark_ai_detection_row(
    job_id: str, status: str, error_message: str | None = None
) -> None:
    """Best-effort status write to an AI-detector job's ``jobs`` row, if it has one.

    Guest jobs (no tenant) never have a row and must not open a database session.
    """
    job = _jobs.get(job_id) or {}
    if not job.get("tenant_id") or job.get("guest"):
        return
    try:
        _update_job_status_in_db(job_id, status, error_message)
    except SQLAlchemyError:
        logger.warning("Could not mark ai-detector job %s %s in DB", job_id, status)


@app.post("/api/ai-detect")
async def detect_ai_generated_code(
    request: Request,
    background_tasks: BackgroundTasks,
    files: list[UploadFile] = File(default=[]),
    course_name: str = Form(default=""),
    assignment_name: str = Form(default=""),
    assignment_id: str = Form(default=""),
):
    """Run AI-generated code detection for one or more uploaded submissions.

    Accessible to both authenticated users and guests. Returns a job id
    immediately; scoring (which may load a local code LM) runs in the
    background so the HTTP call never blocks on model work.
    """
    current_user = getattr(request.state, "user", None)
    job_id = str(uuid.uuid4())
    resolved_course_name = course_name or "AI Detector"
    resolved_assignment_name = assignment_name or "AI Generated Code Review"
    resolved_course_id = None
    if assignment_id:
        try:
            with SessionLocal() as db:
                assignment = (
                    db.query(Assignment).filter(Assignment.id == assignment_id).first()
                )
                if assignment is None:
                    return JSONResponse(
                        status_code=400,
                        content={"error": "The selected assignment no longer exists."},
                    )
                course = (
                    db.query(Course).filter(Course.id == assignment.course_id).first()
                )
                # Same rule as the Plagiarism Checker upload: the caller must be
                # able to read the course. Only an organization mismatch was
                # checked, so a user without an organization passed for any
                # assignment and a professor for any course in their org.
                if course is None or not academic_access.can_read_course(
                    db, current_user, str(course.id)
                ):
                    return JSONResponse(
                        status_code=403,
                        content={"error": "The selected assignment is not available."},
                    )
                resolved_assignment_name = assignment.name
                resolved_course_id = str(assignment.course_id)
                resolved_course_name = course.name if course else ""
        except Exception:
            logger.warning("Could not resolve AI review assignment", exc_info=True)
            return JSONResponse(
                status_code=400,
                content={"error": "The selected assignment could not be loaded."},
            )
    job_dir = UPLOADS_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    uploads = list(files or [])
    skipped: list[dict[str, str]] = []
    max_file_bytes = settings.MAX_FILE_SIZE_MB * 1024 * 1024
    max_zip_bytes = 200 * 1024 * 1024  # same cap as /api/upload-zip

    def _reject(message: str) -> JSONResponse:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse(status_code=400, content={"error": message})

    for upload in uploads:
        if not upload.filename:
            continue
        filename = PathLib(upload.filename).name
        is_zip = filename.lower().endswith(".zip")
        if not is_zip and not _is_code_file(filename):
            _note_skipped_file(skipped, filename)
            continue
        # Same limits as the Plagiarism Checker upload; this route read any size.
        limit = max_zip_bytes if is_zip else max_file_bytes
        content = await upload.read(limit + 1)
        if is_zip and len(content) > max_zip_bytes:
            return _reject("ZIP file exceeds the 200 MB size limit.")
        size_error = None if is_zip else _check_submission_size(filename, content)
        if size_error:
            return _reject(size_error)
        # Two students' ``main.py`` dropped together overwrote each other, so one
        # was never scored and the job showed one file fewer.
        target = _unique_child_path(job_dir, PathLib(filename))
        target.write_bytes(content)
        if is_zip:
            try:
                _extract_zip(target, job_dir, skipped=skipped)
            except UploadTooLargeError as exc:
                return _reject(str(exc))
            except (zipfile.BadZipFile, RuntimeError, NotImplementedError):
                # A corrupt, encrypted or unsupported archive was an unhandled 500.
                return _reject("The file is not a valid, readable .zip archive.")

    submissions = _read_files_from_dir(job_dir)
    count_error = _check_submission_count(len(submissions))
    if count_error:
        return _reject(count_error)
    if not submissions:
        shutil.rmtree(job_dir, ignore_errors=True)
        return JSONResponse(
            status_code=400,
            content={"error": "Upload at least one valid code file or ZIP archive."},
        )

    # Written only once the files are accepted: a row written before this
    # check outlived a rejected upload and stayed "processing" forever.
    if assignment_id and current_user and current_user.get("tenant_id"):
        try:
            with SessionLocal() as db:
                db.add(
                    Job(
                        id=job_id,
                        tenant_id=current_user["tenant_id"],
                        name=resolved_assignment_name,
                        assignment_id=assignment_id,
                        status="processing",
                    )
                )
                db.commit()
        except Exception:
            logger.warning("Could not record AI review job row", exc_info=True)
            shutil.rmtree(job_dir, ignore_errors=True)
            return JSONResponse(
                status_code=400,
                content={"error": "The selected assignment could not be loaded."},
            )

    _job_report_dir(job_id).mkdir(parents=True, exist_ok=True)
    _jobs[job_id] = {
        "id": job_id,
        **_guest_job_flags(current_user),
        "job_type": "ai_detector",
        "course_name": resolved_course_name,
        "course_id": resolved_course_id,
        "assignment_name": resolved_assignment_name,
        "assignment_id": assignment_id or None,
        "status": "processing",
        "created_at": datetime.now().isoformat(),
        "file_count": len(submissions),
        "results": [],
        "summary": {
            "total_files": len(submissions),
            "flagged_files": 0,
            "highest_ai_probability": 0.0,
            "average_ai_probability": 0.0,
        },
        "review_status": "unreviewed",
        "review_notes": "",
        "review_updated_at": None,
        "tenant_id": current_user.get("tenant_id") if current_user else None,
        "owner_user_id": current_user.get("id") if current_user else None,
        "owner_user_email": current_user.get("email") if current_user else None,
        "selected_tool_ids": ["ai_detector"],
        "selected_tools": ["AI Detector"],
        "skipped_files": _skipped_files_summary(skipped),
        # Store first 4 KB of each file for the report code preview
        "submissions": {k: v[:4096] for k, v in submissions.items()},
        "source_digests": _source_digests(submissions),
    }
    _persist_job(job_id)
    background_tasks.add_task(_finalize_ai_detection_job, job_id, submissions)
    return JSONResponse(content={"job_id": job_id, "status": "processing"})


# AI Detection Calibration Training
_calibration_data: list[dict[str, Any]] = []
_CALIBRATION_LOCK = threading.Lock()


@app.post("/api/ai-detect/calibrate")
async def calibrate_ai_detector(
    request: Request,
    raw_score: float = Form(...),
    is_ai_generated: bool = Form(...),
    code_sample: str = Form(default=""),
):
    """
    Calibrate AI detection scores using labeled examples.

    Use this endpoint to provide feedback on detection accuracy.
    - raw_score: The original uncalibrated score (0.0-1.0)
    - is_ai_generated: True if the code was AI-generated, False if human-written
    - code_sample: Optional code snippet for context

    Administrators only: the samples retrain a calibrator that adjusts every AI score in
    the deployment, so any signed-in user could otherwise move everyone's scores.
    """
    _require_current_user(request, admin_only=True)
    with _CALIBRATION_LOCK:
        _calibration_data.append(
            {
                "raw_score": raw_score,
                "label": 1.0 if is_ai_generated else 0.0,
                "code_sample": code_sample[:500] if code_sample else "",
                "timestamp": datetime.now().isoformat(),
            }
        )

    return JSONResponse(
        content={
            "status": "accepted",
            "total_samples": len(_calibration_data),
            "message": "Calibration sample recorded. Use /api/ai-detect/retrain to update the model.",
        }
    )


@app.post("/api/ai-detect/retrain")
async def retrain_ai_detector(request: Request):
    """
    Retrain the AI detection calibration model with collected feedback.

    This endpoint should be called periodically to improve detection reliability.
    Administrators only (see ``calibrate_ai_detector``).
    """
    _require_current_user(request, admin_only=True)

    if len(_calibration_data) < 10:
        return JSONResponse(
            status_code=400, content={"error": "Need at least 10 calibration samples"}
        )

    try:
        from src.backend.engines.score_calibration import ScoreCalibrator

        raw_scores = [_d["raw_score"] for _d in _calibration_data]
        labels = [_d["label"] for _d in _calibration_data]

        calibrator = ScoreCalibrator()
        calibrator.fit(raw_scores, labels)

        # Save the calibrated model
        model_path = project_root / "backend" / ".calibrator.pkl"
        calibrator.save(str(model_path))

        return JSONResponse(
            content={
                "status": "success",
                "samples_used": len(_calibration_data),
                "model_path": str(model_path),
                "message": "Calibration model retrained successfully",
            }
        )
    except Exception as e:
        logger.error(f"Retraining failed: {e}")
        return JSONResponse(
            status_code=500,
            content={"error": "Retraining failed. See server logs for details."},
        )


AIGCODESET_REPORT_DIR = project_root.parent / "data" / "datasets" / "aigcodeset"


def _read_ai_benchmark_report(filename: str) -> dict[str, Any] | None:
    """Return the parsed AIGCodeSet benchmark report JSON if it exists."""
    path = AIGCODESET_REPORT_DIR / filename
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception(f"Failed to parse AI benchmark report {filename}")
        return None


@app.get("/api/ai-detect/accuracy")
async def get_ai_detection_accuracy():
    """
    Return the AI detector's measured accuracy on AIGCodeSet (grouped holdout).

    Surfaces the real, reproducible numbers the detector achieves on unseen
    problems — grouped-holdout metrics, per-generator sensitivity, and a
    heuristic-vs-ML comparison — so reviewers can judge the engine on data
    rather than on UI polish. Numbers come from
    ``data/datasets/aigcodeset/benchmark_report*.json``; empty when the dataset
    has not been built/benchmarked.

    The ``taxonomy`` block maps the response onto the canonical benchmark
    structure in ``docs/CODEPROVENANCE_BENCHMARK.md`` (§1 Detection Performance,
    §2 False Positive Validation including Real-World FPR Validation, §3
    Robustness, §4 Generalization) and reports per-item coverage status, so the
    UI can show measured fields and honest gaps side by side.
    """
    from src.backend.benchmark.taxonomy import (
        build_taxonomy_status,
        taxonomy_summary,
    )
    from src.backend.engines.ai.ensemble import AIEnsembleConfig
    from src.backend.engines.ai.fp_baseline import load_human_fp_baseline

    config = AIEnsembleConfig()
    reports = {
        "main": _read_ai_benchmark_report("benchmark_report.json"),
        "statistical": _read_ai_benchmark_report("benchmark_report.statistical.json"),
        "codelm": _read_ai_benchmark_report("benchmark_report.codelm.json"),
    }
    human_fp_baseline = load_human_fp_baseline()
    components = build_taxonomy_status(reports, human_fp_baseline)
    return JSONResponse(
        content={
            "dataset": "AIGCodeSet (Demirok & Kutlu, IEEE SIU 2025, arXiv:2412.16594)",
            "methodology": (
                "Grouped holdout by problem_id: the same programming problem "
                "never appears in both train and test, preventing style-memorisation "
                "leakage. AI = positive class. TPR/FPR, ROC-AUC and PR-AUC are "
                "reported at 0.50 plus the server thresholds 0.40/0.70."
            ),
            "runtime": {
                "ml_classifier_enabled": config.classification_enabled,
                "perplexity_model": (
                    config.perplexity_config().get("huggingface_model")
                    or "statistical-bigram"
                ),
                "default_engine": "heuristic (ML disabled unless classification.enabled)",
            },
            "human_fp_baseline": human_fp_baseline,
            "taxonomy": {
                "reference": "docs/CODEPROVENANCE_BENCHMARK.md",
                "components": [component.to_dict() for component in components],
                "summary": taxonomy_summary(components),
            },
            "reports": reports,
            "available": any(reports.values()),
        }
    )


def course_term_label_for_analytics(course: Any) -> str:
    """Render a course's own term label, e.g. ``"Fall 2026"``.

    Returns "—" when the course carries no term metadata, so callers can skip
    the suffix instead of printing a dangling separator.
    """
    parts = [course.term, course.year] if course is not None else []
    label = " ".join(str(p) for p in parts if p).strip()
    return label or "—"


def _empty_analytics_overview() -> dict[str, Any]:
    """Return a fully zeroed analytics payload.

    Used when the caller has no organization and no instructor assignments, so
    a user with nothing to see gets honest zeros rather than global figures.
    """
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total_cases": 0,
            "open_cases": 0,
            "courses_affected": 0,
            "high_priority": 0,
            "repeats": 0,
            "trend_change": None,
        },
        "cases_by_course": [],
        "semester_risk": [],
        "repeat_offenders": [],
        "suspicion_trend": [],
        "insights": [
            {
                "kind": "hotspot",
                "text": "No courses are visible to this account yet.",
            },
            {
                "kind": "trend",
                "text": "No recorded terms; a second term is needed to measure the high-priority trend.",
            },
            {
                "kind": "repeat",
                "text": "No case links more than one flagged pair yet.",
            },
        ],
    }


#: How many flagged pairs a case links. These describe one case only; nothing
#: here looks at a student's earlier cases, so the labels must not suggest a
#: "prior warning" or "repeat pattern" (they did, for any case with 2+ pairs).
_LINKED_PAIR_BUCKETS = ("0–1 linked pairs", "2–3 linked pairs", "4+ linked pairs")


def _linked_pair_bucket(link_count: int) -> str:
    """Return the ``_LINKED_PAIR_BUCKETS`` label for a case's linked-pair count."""
    if link_count <= 1:
        return _LINKED_PAIR_BUCKETS[0]
    if link_count <= 3:
        return _LINKED_PAIR_BUCKETS[1]
    return _LINKED_PAIR_BUCKETS[2]


def _analytics_term_label(value: datetime | None) -> str:
    """Return an academic term label (e.g. ``"Spring 2026"``) for a timestamp.

    Calendar months map onto the four seasons the rest of the product supports
    (see the term registry, ``courses.department`` selectors and
    ``lib/terms.ts``): Jan-Mar = Winter, Apr-Jun = Spring, Jul-Aug = Summer,
    Sep-Dec = Fall. Unknown timestamps fall back to "—".

    This previously emitted only Winter/Summer/Fall, which mislabelled every
    spring/summer course's cases as the adjacent term.
    """
    if value is None:
        return "—"
    if value.month <= 3:
        return f"Winter {value.year}"
    if value.month <= 6:
        return f"Spring {value.year}"
    if value.month <= 8:
        return f"Summer {value.year}"
    return f"Fall {value.year}"


def _analytics_term_sort_key(label: str) -> tuple[int, int]:
    """Chronological sort key for a term label produced by ``_analytics_term_label``.

    The calendar mapping is Winter(1) -> Spring(2) -> Summer(3) -> Fall(4),
    matching the frontend's seasonal ordering in ``lib/terms.ts``. Returns
    ``(0, 0)`` for the "—" placeholder so it sorts first and can be filtered.
    """
    if label == "—":
        return (0, 0)
    parts = label.split(" ")
    if len(parts) != 2:
        return (0, 0)
    year_part, season = parts[-1], " ".join(parts[:-1])
    if not year_part.isdigit():
        return (0, 0)
    season_rank = {"winter": 1, "spring": 2, "summer": 3, "fall": 4}.get(
        season.lower(), 5
    )
    return (int(year_part), season_rank)


def _analytics_month_sort_key(label: str) -> tuple[int, int]:
    """Chronological sort key for a "Mon YYYY" month label."""
    try:
        parsed = datetime.strptime(label, "%b %Y")
    except (TypeError, ValueError):
        return (0, 0)
    return (parsed.year, parsed.month)


def _analytics_month_label(value: datetime | None) -> str:
    """Return a short month label (e.g. \"Jun 2026\") for a timestamp."""
    if value is None:
        return "—"
    return value.strftime("%b %Y")


def _analytics_trend_change(terms: list[dict[str, Any]]) -> int | None:
    """Percent change in high-priority cases from the second-last term to the last.

    None with fewer than two terms, or when the earlier term had no high-priority
    cases: a change from zero has no percentage. The earlier term's medium count (or
    1) used to stand in, so 0 -> 3 high-priority cases read "+300%".
    """
    if len(terms) < 2:
        return None
    prev, curr = terms[-2], terms[-1]
    if not prev["high"]:
        return None
    return round(((curr["high"] - prev["high"]) / prev["high"]) * 100)


@app.get("/api/analytics/overview")
async def get_analytics_overview(request: Request) -> dict[str, Any]:
    """
    Return department integrity analytics aggregated from live database records.

    Each figure is computed from the current ``cases``, ``courses``,
    ``assignments`` and linked-similarity-result rows; nothing is synthesized.
    Empty datasets degrade gracefully to zero-valued series so the dashboard
    charts render honest empties instead of fabricated numbers.

    Scoping: every query is restricted to the caller's organization (plus any
    course they are an instructor for), matching ``/api/cases``. Without this
    the dashboard would leak another institution's case counts and course names.
    """
    current_user = _require_current_user(request)

    from src.backend.models.database import Case, CaseResultLink

    with SessionLocal() as db:
        # Visibility filter shared with /api/courses and /api/assignments:
        # an admin sees their whole organization, a professor only the courses
        # a course_instructors row ties them to. One policy, one implementation.
        visible_ids = academic_access.visible_course_id_query(db, current_user)
        courses = db.query(Course).filter(Course.id.in_(visible_ids)).all()
        org_id = current_user.get("organization_id") or current_user.get("tenant_id")
        if not courses and not org_id:
            # Nothing visible → honest empty series rather than fabricated data.
            return _empty_analytics_overview()

        course_by_id = {c.id: c for c in courses}
        assignments = (
            db.query(Assignment)
            .filter(Assignment.course_id.in_(list(course_by_id)))
            .all()
            if course_by_id
            else []
        )
        # Candidates are the visible courses' cases plus the organization's own
        # (as GET /api/cases lists them), then only those the caller may open.
        # Returning zeros whenever no course was visible hid a professor's own
        # unassigned cases, and a case shared without its course was dropped.
        scope = Case.assignment_id.in_([a.id for a in assignments])
        if org_id:
            scope = scope | (Case.organization_id == org_id)
        cases = db.query(Case).filter(scope).all()
        # Keep only cases the caller may open, as GET /api/cases does;
        # otherwise colleagues' private cases were counted.
        access = sharing.access_scope(db, current_user)
        case_courses = sharing.assignment_course_map(db, cases)
        cases = [
            c
            for c in cases
            if sharing.case_in_scope(db, c, current_user, access, case_courses)
        ]
        # A case shared on its own can sit under a course the caller cannot
        # list; label it by that course, as the cases list does.
        known = {a.id for a in assignments}
        extra_ids = {c.assignment_id for c in cases if c.assignment_id} - known
        if extra_ids:
            extra = db.query(Assignment).filter(Assignment.id.in_(extra_ids)).all()
            assignments.extend(extra)
            missing_courses = {a.course_id for a in extra} - set(course_by_id)
            if missing_courses:
                for course in db.query(Course).filter(
                    Course.id.in_(missing_courses)
                ):
                    course_by_id[course.id] = course

        case_ids = [str(c.id) for c in cases]
        links = (
            db.query(CaseResultLink).filter(CaseResultLink.case_id.in_(case_ids)).all()
            if case_ids
            else []
        )
        assignment_by_id = {a.id: a for a in assignments}

        # ── Cases by course (via assignment → course) ──────────────────────
        # Course codes are NOT unique across terms (the same course is offered
        # each term), so they are disambiguated with the term label. Keying on
        # the bare code merged separate offerings into one misleading bar.
        by_course: dict[str, int] = {}
        for case in cases:
            assignment = assignment_by_id.get(case.assignment_id)
            course = course_by_id.get(assignment.course_id) if assignment else None
            if course is None:
                label = "Unassigned"
            else:
                base = course.code or course.name
                term = course_term_label_for_analytics(course)
                label = f"{base} · {term}" if term != "—" else base
            by_course[label] = by_course.get(label, 0) + 1
        cases_by_course = [
            {"course": code, "cases": count}
            for code, count in sorted(by_course.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        # ── Term risk (high vs medium by case priority) ────────────────────
        term_risk: dict[str, dict[str, int]] = {}
        for case in cases:
            term = _analytics_term_label(case.created_at)
            bucket = term_risk.setdefault(term, {"high": 0, "medium": 0})
            if case.priority in ("HIGH", "URGENT"):
                bucket["high"] += 1
            elif case.priority != "LOW":
                # The chart has no low series; a LOW case is not a medium-risk one.
                bucket["medium"] += 1
        semester_risk = [
            {"semester": term, "high": b["high"], "medium": b["medium"]}
            # Sort chronologically: dict insertion order follows case creation
            # order, so the previous/next comparison below would otherwise be
            # between arbitrary terms rather than consecutive ones.
            for term, b in sorted(
                term_risk.items(), key=lambda kv: _analytics_term_sort_key(kv[0])
            )
        ]

        # ── Linked pairs per case (the payload keys keep their old names) ──
        # Each pair once: the links table has no unique constraint and holds
        # duplicates, which made a one-pair case count as "two or more".
        linked_results: dict[str, set[str]] = {}
        for link in links:
            linked_results.setdefault(str(link.case_id), set()).add(
                str(link.similarity_result_id)
            )
        link_counts = {key: len(ids) for key, ids in linked_results.items()}
        repeat_buckets = {label: 0 for label in _LINKED_PAIR_BUCKETS}
        for case in cases:
            repeat_buckets[_linked_pair_bucket(link_counts.get(str(case.id), 0))] += 1
        repeat_offenders = [
            {"label": label, "value": value} for label, value in repeat_buckets.items()
        ]

        # ── Suspicion trend (review cases per month, high-priority split) ──
        month_counts: dict[str, dict[str, int]] = {}
        for case in cases:
            month = _analytics_month_label(case.created_at)
            bucket = month_counts.setdefault(month, {"cases": 0, "high": 0})
            bucket["cases"] += 1
            if case.priority in ("HIGH", "URGENT"):
                bucket["high"] += 1
        suspicion_trend = [
            {"week": month, "cases": b["cases"], "high": b["high"]}
            # Chronological, for the same reason as semester_risk above.
            for month, b in sorted(
                month_counts.items(), key=lambda kv: _analytics_month_sort_key(kv[0])
            )
        ]

        # ── Derived KPI / insight values ───────────────────────────────────
        total_cases = len(cases)
        high_priority = sum(1 for c in cases if c.priority in ("HIGH", "URGENT"))
        # "Unassigned" groups orphaned cases; it is a bucket, not a course.
        courses_affected = len([label for label in by_course if label != "Unassigned"])
        # Cases that link two or more flagged pairs.
        repeat_cases = total_cases - repeat_buckets[_LINKED_PAIR_BUCKETS[0]]

        hotspot = cases_by_course[0] if cases_by_course else None
        hotspot_share = (
            round((hotspot["cases"] / total_cases) * 100)
            if hotspot and total_cases
            else 0
        )

        sorted_terms = [b for b in semester_risk if b["semester"] != "—"]
        trend_change = _analytics_trend_change(sorted_terms)

        insights = [
            {
                "kind": "hotspot",
                "text": (
                    f"{hotspot['course']} accounts for {hotspot_share}% of flagged cases."
                    if hotspot
                    else "No cases recorded yet in the current dataset."
                ),
            },
            {
                "kind": "trend",
                "text": (
                    f"High-priority activity is {'rising' if (trend_change or 0) > 0 else 'holding or falling'} "
                    f"with {trend_change}% change vs the prior term and {len(sorted_terms)} recorded term(s)."
                    if trend_change is not None
                    else (
                        "The prior term had no high-priority cases, so there is no "
                        "percentage change to report."
                        if len(sorted_terms) >= 2
                        else f"Currently {len(sorted_terms) or 0} recorded term(s); "
                        "a second term is needed to measure the high-priority trend."
                    )
                ),
            },
            {
                "kind": "repeat",
                "text": (
                    f"{repeat_cases} case(s) link two or more flagged pairs."
                    if repeat_cases
                    else "No case links more than one flagged pair yet."
                ),
            },
        ]

        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "summary": {
                "total_cases": total_cases,
                "open_cases": sum(1 for c in cases if c.status == "OPEN"),
                "courses_affected": courses_affected,
                "high_priority": high_priority,
                "repeats": repeat_cases,
                "trend_change": trend_change,
            },
            "cases_by_course": cases_by_course,
            "semester_risk": semester_risk,
            "repeat_offenders": repeat_offenders,
            "suspicion_trend": suspicion_trend,
            "insights": insights,
        }


#: Ceiling on the worker pool sized by the admin-facing *Processing Batch Size*.
#: The Detection Settings form accepts up to 10000, and the saved value reaches
#: the frozen settings object through ``object.__setattr__`` (which skips pydantic
#: validation), so the number must be sanity-checked before it sizes a thread pool.
_MAX_PROCESSING_BATCH_WORKERS = 128


def _processing_batch_workers() -> int:
    """Resolve the saved *Processing Batch Size* into a pair-comparison pool size.

    ``settings.BATCH_SIZE`` is written by the Detection Settings tab and stored on
    the tenant record, but nothing ever read it back, so the control was a no-op.
    It now sizes the thread pool that compares submission pairs — the lever behind
    the UI's "increase batch size to 50-100 for faster processing" hint.

    Returns:
        A worker count clamped to ``[1, _MAX_PROCESSING_BATCH_WORKERS]``, or 8
        (the pool ``BatchDetectionService`` builds itself) when the stored value
        cannot be interpreted as an integer.
    """
    try:
        workers = int(settings.BATCH_SIZE)
    except (TypeError, ValueError):
        return 8
    return max(1, min(workers, _MAX_PROCESSING_BATCH_WORKERS))


def _profile_result_limit(profile: dict[str, Any]) -> int | None:
    """How many pairs the results page lists by default (None = all)."""
    from src.backend.engines.scoring.professor_profiles import (
        professor_profile_catalog,
    )

    choice = profile.get("result_volume", "top_25")
    for option in professor_profile_catalog().get("result_volume", []):
        if option.get("id") == choice:
            return option.get("limit")
    return 25


def _run_analysis_engines(
    selected_tool_ids,
    submissions,
    all_pairs,
    external_tool_results,
    threshold,
    fusion_weights,
    starter_sources,
    progress_callback: Callable[[int, int, str, str], None] | None = None,
    infer_common_code: bool = True,
):
    """Run the selected comparison engines and build the report.

    Runs in a worker thread via ``run_in_threadpool`` because the engine work
    is CPU-bound and synchronous; keeping it inline in the async handler blocks
    the event loop for the whole analysis.

    Args:
        selected_tool_ids: Tools the user enabled for this job.
        submissions: Mapping of submission name to source code.
        all_pairs: Every comparison pair for the job.
        external_tool_results: Per-tool scores gathered before the engines run.
        threshold: Similarity threshold used for risk classification.
        fusion_weights: Engine weights for the fusion scorer.
        starter_sources: Optional instructor starter code to strip first.
        infer_common_code: Also strip code most of the class shares
            (the workspace's starter-code handling setting).
        progress_callback: Optional ``callback(completed, total, file_a, file_b)``
            forwarded to the batch service so the upload page can show which
            pair is being compared right now.
    """
    if "integritydesk" in selected_tool_ids:
        service = BatchDetectionService(
            threshold=threshold,
            weights=fusion_weights or None,
            starter_sources=starter_sources,
            infer_common_code=infer_common_code,
            min_evidence_tokens=MIN_EVIDENCE_TOKENS,
        )
        results = service.compare_all_pairs(
            submissions,
            progress_callback=progress_callback,
            # Sized by the Detection Settings "Processing Batch Size" so raising
            # it for a large class actually widens the comparison pool.
            max_workers=_processing_batch_workers(),
        )
        _merge_external_features_into_results(results, external_tool_results)
        report = service.generate_report(results)
    else:
        service = BatchDetectionService(threshold=threshold)
        results = _build_external_comparison_results(external_tool_results, all_pairs)
        report = service.generate_report(results)
    return results, report


def _ai_checks_enabled(profile: dict[str, Any]) -> bool:
    """Whether a check also scores AI authorship: only when the workspace turned it on.

    Off by default until the detector is validated on real student code. A
    profile saved before the setting existed, or with no value, gets the default
    instead of running it.
    """
    return profile.get("ai_rewrite_detection") in ("balanced", "aggressive")


async def _run_analysis(
    job_id,
    job_dir,
    course_name,
    assignment_name,
    assignment_id: str | None = None,
    assignment_mode: str = "",
    threshold: float = 0.5,
    current_user: dict[str, Any] | None = None,
    engine_keys_raw: str = "",
    tool_ids_raw: str = "",
    starter_sources: list[str] | None = None,
):
    """Run one analysis job with its uploader's workspace settings in force.

    Jobs run on a worker thread or a Celery worker, outside the request that
    queued them, so the workspace's settings are looked up again here.
    """
    tenant_id = (current_user or {}).get("tenant_id")
    with await run_in_threadpool(_workspace_settings_scope, tenant_id):
        response = await _run_analysis_in_workspace(
            job_id,
            job_dir,
            course_name,
            assignment_name,
            assignment_id,
            assignment_mode,
            threshold,
            current_user,
            engine_keys_raw,
            tool_ids_raw,
            starter_sources,
        )
        await run_in_threadpool(_notify_job_finished, job_id, tenant_id)
        return response


def _compare_with_previous_terms(
    job_id: str,
    mode: str,
    current_user: dict[str, Any] | None,
    submissions: dict[str, str],
    starter_sources: list[str] | None,
    threshold: float,
    fusion_weights: dict[str, float],
    infer_common_code: bool,
) -> tuple[list[Any], dict[str, str]]:
    """Compare a class with earlier offerings; returns (results, archived sources used).

    Records what was compared in ``_jobs[job_id]["previous_term"]`` for the
    results page. Never fails the job: problems are logged and skipped.
    """

    def read_job_files(other_job_id: str) -> dict[str, str]:
        directory = UPLOADS_DIR / other_job_id
        return _read_files_from_dir(directory) if directory.is_dir() else {}

    info: dict[str, Any] = {"mode": mode, "offerings": [], "compared_pairs": 0}
    _jobs[job_id]["previous_term"] = info
    try:
        _set_job_progress(
            job_id,
            "previous_terms",
            detail="Looking for earlier offerings to compare with",
        )
        with SessionLocal() as db:
            archive = previous_term.load_archive(
                db,
                mode=mode,
                user=current_user,
                assignment_id=_jobs[job_id].get("assignment_id"),
                exclude_job_id=job_id,
                read_job_files=read_job_files,
            )
        pairs = previous_term.candidate_pairs(
            submissions, archive.sources, starter_sources=starter_sources or ()
        )
        info.update(
            offerings=archive.offerings,
            archived_submissions=len(archive.sources),
            compared_pairs=len(pairs),
            note=archive.note,
        )
        if not pairs:
            return [], {}
        used = {name: archive.sources[name] for _, name in pairs}
        _set_job_progress(
            job_id,
            "previous_terms",
            detail=(
                f"Comparing with {len(used)} submissions from "
                f"{len(archive.offerings)} earlier offering(s)"
            ),
            completed_units=0,
            total_units=len(pairs),
            unit="pairs",
        )
        service = BatchDetectionService(
            threshold=threshold,
            weights=fusion_weights or None,
            starter_sources=starter_sources,
            infer_common_code=infer_common_code,
            min_evidence_tokens=MIN_EVIDENCE_TOKENS,
        )
        results = service.compare_all_pairs(
            {**submissions, **used},
            pairs=pairs,
            cohort=submissions.values(),
            max_workers=_processing_batch_workers(),
        )
        info["matches"] = sum(1 for r in results if r.score >= threshold)
        return results, used
    except Exception:
        logger.warning(
            "Previous-term comparison skipped for job %s", job_id, exc_info=True
        )
        info["note"] = "Earlier offerings could not be compared this time."
        return [], {}


def _notify_job_finished(job_id: str, tenant_id: str | None) -> None:
    """Webhook and (if the workspace asked) owner email for a finished job."""
    from src.backend.application.services.job_notifications import (
        notify_job_finished,
    )

    job = _jobs.get(job_id)
    if not job:
        return
    try:
        record = _load_tenant_settings_record(tenant_id)
        notify_job_finished(
            dict(job, id=job_id),
            email_owner=bool(record.get("notify_email_on_finish")),
        )
    except Exception:
        logger.warning("Finish notifications failed for job %s", job_id, exc_info=True)


async def _run_analysis_in_workspace(
    job_id,
    job_dir,
    course_name,
    assignment_name,
    assignment_id: str | None = None,
    assignment_mode: str = "",
    threshold: float = 0.5,
    current_user: dict[str, Any] | None = None,
    engine_keys_raw: str = "",
    tool_ids_raw: str = "",
    starter_sources: list[str] | None = None,
):
    from src.backend.engines.scoring.assignment_modes import get_assignment_mode
    from src.backend.engines.scoring.uts_course_mapping import get_mode_for_course

    # Determine assignment mode: if user selected "auto_detect" or left empty, try to infer from course code.
    effective_mode = assignment_mode
    if effective_mode in ("", "auto_detect") and assignment_id:
        try:
            with SessionLocal() as db:
                assignment = (
                    db.query(Assignment)
                    .options(joinedload(Assignment.course))
                    .filter(Assignment.id == assignment_id)
                    .first()
                )
                if assignment and getattr(assignment, "course", None):
                    course_code = getattr(assignment.course, "code", None)
                    if course_code:
                        mapped_mode = get_mode_for_course(course_code)
                        if mapped_mode:
                            effective_mode = mapped_mode
        except Exception:
            logger.warning(
                f"Failed to resolve assignment_id={assignment_id} for mode inference"
            )
    if effective_mode == "auto_detect":
        # Nothing inferred: the default mode, without an "unknown mode" warning.
        effective_mode = ""

    mode = get_assignment_mode(effective_mode)

    # Resolve authoritative course/assignment names from DB when assignment_id is provided.
    # This wires the new Organization → Course → Assignment hierarchy into the upload flow
    # (DB link takes precedence even if free-text fields were left blank).
    if assignment_id:
        try:
            with SessionLocal() as db:
                assignment = (
                    db.query(Assignment)
                    .options(joinedload(Assignment.course))
                    .filter(Assignment.id == assignment_id)
                    .first()
                )
                if assignment:
                    if getattr(assignment, "name", None):
                        assignment_name = assignment.name
                    if getattr(assignment, "course", None) and getattr(
                        assignment.course, "name", None
                    ):
                        course_name = assignment.course.name
        except Exception:
            logger.warning(
                f"Failed to resolve assignment_id={assignment_id} for name lookup"
            )

    selected_tool_ids = _parse_selected_tool_ids(tool_ids_raw)
    # IntegrityDesk is the built-in engine (reported by the
    # ``comparing_submissions`` stage), so only third-party tools get their own
    # progress stage.
    external_tool_ids = [
        tool_id for tool_id in selected_tool_ids if tool_id != "integritydesk"
    ]
    try:
        requested_engine_keys = json.loads(engine_keys_raw) if engine_keys_raw else []
        if not isinstance(requested_engine_keys, list):
            requested_engine_keys = []
    except json.JSONDecodeError:
        requested_engine_keys = []

    # Use mode-specific weights if available, otherwise fall back to global settings
    if mode.weights:
        engine_weights = dict(mode.weights)
    else:
        engine_weights = _get_upload_engine_weights(
            current_user.get("tenant_id") if current_user else None,
            [str(key) for key in requested_engine_keys],
        )

    # Honor the engines the user enabled on the form even when an assignment
    # mode ships its own preset weights. Without this, a mode with `weights`
    # silently overrides the on/off engine toggles on the upload page.
    if requested_engine_keys:
        engine_weights = _apply_upload_engine_selection(
            engine_weights, [str(key) for key in requested_engine_keys]
        )

    selected_engine_keys = [
        key for key, value in engine_weights.items() if _coerce_float(value) > 0
    ]
    fusion_weights = _build_fusion_weights(engine_weights)

    _job_report_dir(job_id).mkdir(parents=True, exist_ok=True)
    # Preserve the per-submission source-scan override set by the upload
    # endpoint. `_jobs[job_id]` is fully rebuilt below, so capture it first.
    _source_scan_override = _jobs.get(job_id, {}).get("source_scan_enabled_override")
    _previous_term_choice = _jobs.get(job_id, {}).get("previous_term_override")
    _skipped_files = _jobs.get(job_id, {}).get("skipped_files")
    # Guest flags are set by the upload endpoint and must survive this rebuild,
    # otherwise the job would quietly become a persisted, workspace-less job.
    _guest_flags = _guest_job_flags(current_user)
    _jobs[job_id] = {
        "id": job_id,
        **_guest_flags,
        "course_name": course_name or "Unnamed Course",
        "assignment_name": assignment_name or "Unnamed Assignment",
        "assignment_id": assignment_id,
        "assignment_mode": mode.mode_id,
        "assignment_mode_name": mode.name,
        "assignment_mode_version": mode.version,
        "assignment_mode_policy": {
            "pipelines": mode.pipelines,
            "warnings": mode.warnings,
            "evidence_surfaces": mode.evidence_surfaces,
            "calibration": mode.calibration,
        },
        "threshold": threshold,
        "starter_sources": starter_sources or [],
        "status": "processing",
        "created_at": datetime.now().isoformat(),
        "file_count": 0,
        "results": [],
        "summary": {},
        "review_status": "unreviewed",
        "review_notes": "",
        "review_updated_at": None,
        "tenant_id": current_user.get("tenant_id") if current_user else None,
        "owner_user_id": current_user.get("id") if current_user else None,
        "owner_user_email": current_user.get("email") if current_user else None,
        "selected_tool_ids": selected_tool_ids,
        "selected_tools": [
            _tool_display_name(tool_id) for tool_id in selected_tool_ids
        ],
        "external_tool_results": {},
        "active_engines": (
            # The learned model ignores the engine weights, so list what it
            # actually combined instead of the engines the form selected.
            _learned_scoring_status()["signals"]
            or [
                ENGINE_DISPLAY_LABELS.get(key, key.title())
                for key in selected_engine_keys
            ]
            if "integritydesk" in selected_tool_ids
            else []
        ),
    }
    if _source_scan_override is not None:
        _jobs[job_id]["source_scan_enabled_override"] = bool(_source_scan_override)
    if _previous_term_choice:
        _jobs[job_id]["previous_term_override"] = _previous_term_choice
    if _skipped_files:
        _jobs[job_id]["skipped_files"] = _skipped_files
    _persist_job(job_id)

    try:
        # External-source scan settings are resolved before any analysis runs
        # because they decide which stages this job executes (the progress plan
        # advertised to the upload page).
        settings_payload = _build_settings_payload(
            current_user.get("tenant_id") if current_user else None
        )

        # Per-assignment override for external source scanning (uses existing Assignment.settings JSONB)
        assignment_id = _jobs[job_id].get("assignment_id")
        if assignment_id:
            try:
                with SessionLocal() as db:
                    ass = (
                        db.query(Assignment)
                        .filter(Assignment.id == assignment_id)
                        .first()
                    )
                    if ass and ass.settings:
                        for key in ("source_scan_enabled", "source_scan_sites"):
                            if key in ass.settings:
                                settings_payload[key] = ass.settings[key]
            except Exception:
                logger.warning(
                    "Failed to load per-assignment external scan settings override"
                )

        # Per-submission override from upload form (highest priority)
        if job_id in _jobs and "source_scan_enabled_override" in _jobs[job_id]:
            settings_payload["source_scan_enabled"] = _jobs[job_id][
                "source_scan_enabled_override"
            ]

        _set_job_progress(
            job_id,
            "reading_submissions",
            detail="Loading uploaded submissions from disk",
            plan=_analysis_progress_plan(
                bool(external_tool_ids),
                bool(settings_payload.get("source_scan_enabled")),
            ),
        )
        empty_files: list[dict[str, str]] = []
        submissions = _read_files_from_dir(job_dir, skipped=empty_files)
        if empty_files:
            _jobs[job_id]["skipped_files"] = _merge_skipped_files(
                _jobs[job_id].get("skipped_files"), empty_files
            )
        if len(submissions) < 2:
            # Fail the job visibly. Deleting it from the cache left job.json at
            # "processing", which later read as "the backend restarted".
            message = (
                "At least 2 submissions with code are required (a student "
                "folder counts as one); "
                f"{len(submissions)} could be read from the upload."
            )
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = message
            _set_job_progress(job_id, "failed", detail=message)
            _persist_job(job_id)
            try:
                _update_job_status_in_db(job_id, "failed", message)
            except SQLAlchemyError:
                logger.warning("Could not mark job %s failed in DB", job_id)
            return JSONResponse(status_code=400, content={"error": message})

        _jobs[job_id]["file_count"] = len(submissions)
        # A cancel while the upload was read was overwritten by the write
        # below, and the job then ran to "completed".
        if _job_cancelled(job_id):
            raise _JobCancelled(job_id)
        _jobs[job_id]["status"] = "analyzing"
        _persist_job(job_id)
        _update_job_status_in_db(job_id, "analyzing")

        # Try to build a student lookup map from course enrollments if assignment_id provided
        student_lookup = {}
        assignment_id = _jobs[job_id].get("assignment_id")
        if assignment_id:
            try:
                with SessionLocal() as lookup_db:
                    assignment = (
                        lookup_db.query(Assignment)
                        .options(joinedload(Assignment.course))
                        .filter(Assignment.id == assignment_id)
                        .first()
                    )
                    if assignment and assignment.course:
                        enrollments = (
                            lookup_db.query(Enrollment)
                            .options(joinedload(Enrollment.student))
                            .filter(Enrollment.course_id == assignment.course.id)
                            .all()
                        )
                        for e in enrollments:
                            if e.student:
                                # Map by email prefix, student number, and full name variants
                                student = e.student
                                if student.email:
                                    student_lookup[
                                        student.email.split("@")[0].lower()
                                    ] = student.id
                                if student.student_number:
                                    student_lookup[student.student_number.lower()] = (
                                        student.id
                                    )
                                if student.full_name:
                                    # Simple name normalization
                                    name_key = "".join(
                                        student.full_name.lower().split()
                                    )
                                    student_lookup[name_key] = student.id
            except Exception as e:
                logger.warning(f"Could not build student lookup: {e}")

        # Minimal DB wiring for upload flow — persist Job + Submission rows
        # (non-fatal; file-based storage remains primary for now)
        try:
            with SessionLocal() as db:
                if _jobs[job_id].get("guest"):
                    # Guest demo jobs never touch the database: no Job row, no
                    # Submission rows, and no fallback into the default
                    # workspace — so a demo run cannot be saved anywhere.
                    logger.debug("Guest job %s kept ephemeral — no DB writes", job_id)
                elif not db.query(Job).filter(Job.id == job_id).first():
                    tenant_id = _jobs[job_id].get("tenant_id")
                    if not tenant_id:
                        fallback = db.query(Tenant).first()
                        if not fallback:
                            # Fresh deployment: no tenant exists yet, but jobs.tenant_id
                            # is NOT NULL — create the default workspace so the job
                            # (and the submissions below) can persist.
                            fallback = _create_tenant(db, "Default Workspace")
                        tenant_id = fallback.id
                        _jobs[job_id]["tenant_id"] = tenant_id

                    db_job = Job(
                        id=job_id,
                        tenant_id=tenant_id or None,
                        assignment_id=_jobs[job_id].get("assignment_id"),
                        name=_jobs[job_id].get("assignment_name") or f"Upload {job_id}",
                        status=_db_job_status(_jobs[job_id].get("status", "analyzing")),
                        threshold=_jobs[job_id].get("threshold", 0.5),
                        created_at=datetime.now(timezone.utc),
                        total_submissions=len(submissions),
                    )
                    db.add(db_job)
                    db.flush()
                    for sub_name in list(submissions.keys())[:100]:
                        # Try to match student from filename
                        student_id = None
                        if student_lookup:
                            base = sub_name.split(".")[0]
                            parts = base.replace("-", "_").replace(".", "_").split("_")
                            for part in parts:
                                part_lower = part.lower()
                                if part_lower in student_lookup:
                                    student_id = student_lookup[part_lower]
                                    break
                                if part_lower.startswith("student"):
                                    suffix = part_lower[7:]
                                    if suffix and suffix in student_lookup:
                                        student_id = student_lookup[suffix]
                                        break
                        try:
                            db.add(
                                Submission(
                                    id=str(uuid.uuid4()),
                                    job_id=job_id,
                                    name=sub_name,
                                    file_count=1,
                                    created_at=datetime.now(timezone.utc),
                                    student_id=student_id,
                                )
                            )
                            db.commit()
                        except SQLAlchemyError as sub_err:
                            db.rollback()
                            logger.warning(
                                "Submission DB insert skipped for %s/%s: %s",
                                job_id,
                                sub_name,
                                sub_err,
                            )
        except SQLAlchemyError as e:
            logger.warning(
                "Job/Submission DB setup skipped for %s (non-fatal): %s", job_id, e
            )

        all_pairs = _build_all_submission_pairs(submissions)
        _set_job_progress(
            job_id,
            "building_pairs",
            detail=f"{len(submissions)} submissions → {len(all_pairs)} pairs to compare",
            completed_units=0,
            total_units=len(all_pairs),
            unit="pairs",
        )
        if external_tool_ids:
            _set_job_progress(
                job_id,
                "external_tools",
                detail="Running "
                + ", ".join(
                    _tool_display_name(tool_id) for tool_id in external_tool_ids
                ),
                completed_units=0,
                total_units=len(external_tool_ids),
                unit="tools",
            )
        external_tool_results = _run_selected_external_tools(
            selected_tool_ids, submissions, all_pairs
        )

        _set_job_progress(
            job_id,
            "comparing_submissions",
            detail=f"Comparing {len(submissions)} submissions",
            completed_units=0,
            total_units=len(all_pairs),
            unit="pairs",
        )
        # The engine work is CPU-bound and synchronous; offload it so the event
        # loop stays responsive to other requests while a job analyzes.
        # The Review & Workflow profile used to be stored and never read.
        profile = settings_payload.get("professor_profile") or {}
        if _previous_term_choice:  # this upload's own choice wins
            profile = {**profile, "previous_term_matching": _previous_term_choice}
        starter_mode = profile.get("starter_code_handling", "student_written_only")
        results, report = await run_in_threadpool(
            _run_analysis_engines,
            selected_tool_ids,
            submissions,
            all_pairs,
            external_tool_results,
            threshold,
            fusion_weights,
            # "Compare everything" keeps uploaded starter code in the comparison.
            [] if starter_mode == "include_starter_code" else starter_sources,
            _pair_progress_callback(job_id),
            starter_mode == "student_written_only",
        )
        _jobs[job_id]["result_limit"] = _profile_result_limit(profile)

        # Previous-term matching: earlier offerings' submissions the uploader
        # can access, prefiltered to the closest few per submission.
        archive_sources: dict[str, str] = {}
        if (
            profile.get("previous_term_matching") in previous_term.MODES
            and "integritydesk" in selected_tool_ids
        ):
            previous_results, archive_sources = await run_in_threadpool(
                _compare_with_previous_terms,
                job_id,
                profile["previous_term_matching"],
                current_user,
                submissions,
                [] if starter_mode == "include_starter_code" else starter_sources,
                threshold,
                fusion_weights,
                starter_mode == "student_written_only",
            )
            results = sorted(
                [*results, *previous_results], key=lambda r: r.score, reverse=True
            )

        _jobs[job_id]["external_tool_results"] = external_tool_results
        _persist_job(job_id)
        # AI detection is CPU-bound (and may load a local code LM); offload it
        # like the engine work so the event loop stays responsive.
        if not _ai_checks_enabled(profile):
            ai_detection = {}
        else:
            _set_job_progress(
                job_id,
                "ai_detection",
                detail=f"Scoring {len(submissions)} submissions for AI authorship signals",
                completed_units=0,
                total_units=len(submissions),
                unit="submissions",
            )
            ai_detection = await run_in_threadpool(
                _build_ai_detection_summary, submissions
            )

        if settings_payload.get("source_scan_enabled"):
            _set_job_progress(
                job_id,
                "external_scan",
                detail=(
                    f"Checking {len(submissions)} submissions against GitHub, "
                    "Stack Overflow and configured sources"
                ),
                completed_units=0,
                total_units=len(submissions),
                unit="submissions",
            )
        web_analysis = _build_web_analysis_summary(submissions, settings_payload)
        pair_ai_details = _build_pair_ai_details(results, ai_detection)
        calibration_report = _build_calibration_report(threshold, mode.mode_id)
        reproducibility_report = _build_reproducibility_report(
            submissions, selected_tool_ids, mode
        )
        ai_text_trust = _build_ai_text_trust_report(ai_detection)
        _set_job_progress(
            job_id,
            "generating_reports",
            detail="Writing HTML, JSON and committee reports",
        )

        all_sources = {**submissions, **archive_sources}
        comparison_details = []
        for r in results:
            detail = type(
                "ComparisonDetail",
                (object,),
                {
                    "file_a": r.file_a,
                    "file_b": r.file_b,
                    "score": r.score,
                    "risk": r.risk_level,
                    "features": r.features,
                    "code_a": all_sources.get(r.file_a, ""),
                    "code_b": all_sources.get(r.file_b, ""),
                },
            )()
            comparison_details.append(detail)

        rg = ReportGenerator(
            institution_name=course_name or "Course",
            branding_color="#2563eb",
        )
        report_summary = {
            "total_files": len(submissions),
            "total_pairs": len(results),
            "suspicious_pairs": report.get("summary", {}).get("suspicious_pairs", 0),
            # Pairs the engines could not score: total_pairs leaves them out.
            "failed_pairs": report.get("summary", {}).get("failed_pairs", 0),
            "average_similarity": (
                sum(r.score for r in results) / len(results) if results else 0.0
            ),
            "risk_distribution": {
                "critical": sum(1 for r in results if r.risk_level == "CRITICAL"),
                "high": sum(1 for r in results if r.risk_level == "HIGH"),
                "medium": sum(1 for r in results if r.risk_level == "MEDIUM"),
                "low": sum(1 for r in results if r.risk_level == "LOW"),
            },
        }
        report_pairs = [
            {
                "file_a": r.file_a,
                "file_b": r.file_b,
                "similarity_score": r.score,
                "risk_level": r.risk_level,
                "engine_scores": r.features,
                # Jobs run by the analysis worker are read back from this file,
                # so the score's per-engine terms must survive the round trip.
                "contributions": dict(r.contributions),
                "matching_blocks": r.matching_blocks or [],
                "fusion_debug": _build_fusion_debug(r, threshold),
                "ai_detection": pair_ai_details.get(_pair_key(r.file_a, r.file_b), {}),
                "code_a": all_sources.get(r.file_a, ""),
                "code_b": all_sources.get(r.file_b, ""),
                "external_evidence": _external_evidence_for_pair(
                    r.file_a, r.file_b, external_tool_results
                ),
            }
            for r in results
        ]
        report_payload = {
            "report_id": job_id,
            # Recovery names the job from these when only report.json survives
            # (guest jobs, and any job the API reads back from the worker).
            "course_name": course_name,
            "assignment_name": assignment_name,
            "summary": report_summary,
            # The report is the artefact an integrity committee reads, so it
            # carries the same cohort context as the job payload: a similarity
            # score ranks a pair, it is not a plagiarism probability.
            "similarity_context": CohortContext.from_scores(
                r.score for r in results
            ).to_dict(),
            "pairs": report_pairs,
            "failed_pairs": report.get("failed_pairs", []),
            # Uploaded files that were not compared (unsupported type, nested archive).
            "skipped_files": _jobs[job_id].get("skipped_files"),
            "selected_tools": _jobs[job_id].get("selected_tools", []),
            "external_tool_results": external_tool_results,
            "assignment_mode": _jobs[job_id].get("assignment_mode"),
            "assignment_mode_name": _jobs[job_id].get("assignment_mode_name"),
            "assignment_mode_version": _jobs[job_id].get("assignment_mode_version"),
            "assignment_mode_policy": _jobs[job_id].get("assignment_mode_policy", {}),
            "calibration_report": calibration_report,
            "reproducibility": reproducibility_report,
            "ai_text_trust": ai_text_trust,
            "ai_detection": ai_detection,
            "web_analysis": web_analysis,
        }
        html_report = rg.generate_html_report(report_payload)
        html_report_path = REPORTS_DIR / job_id / "report.html"
        html_report_path.write_text(html_report)
        json_report = rg.generate_json_report(report_payload)
        json_report_path = REPORTS_DIR / job_id / "report.json"
        json_report_path.write_text(json_report)
        committee_report_path = REPORTS_DIR / job_id / "committee_report.html"
        _generate_committee_report(
            job_id,
            course_name,
            assignment_name,
            threshold,
            report,
            comparison_details,
            submissions,
            committee_report_path,
            _jobs[job_id].get("selected_tools", []),
            {
                "id": _jobs[job_id].get("assignment_mode"),
                "name": _jobs[job_id].get("assignment_mode_name"),
                "version": _jobs[job_id].get("assignment_mode_version"),
                # What kind of assignment this is. Its preprocessing and evidence
                # lists stay out: no analysis step acts on them yet, so printing
                # them would tell a committee about checks that never ran.
                "context": mode.context,
                "policy": _jobs[job_id].get("assignment_mode_policy", {}),
            },
            calibration_report,
            reproducibility_report,
            ai_text_trust,
        )

        # Track generated reports in the database
        tenant_id = _jobs[job_id].get("tenant_id")
        try:
            _persist_report_record(
                job_id, "originality", "html", str(html_report_path), tenant_id
            )
            _persist_report_record(
                job_id, "originality", "json", str(json_report_path), tenant_id
            )
            _persist_report_record(
                job_id, "committee", "html", str(committee_report_path), tenant_id
            )
        except SQLAlchemyError:
            logger.warning("Failed to persist report records for job %s", job_id)

        _jobs[job_id].update(
            {
                "status": "completed",
                "results": [
                    {
                        "file_a": r.file_a,
                        "file_b": r.file_b,
                        "score": r.score,
                        "risk_level": r.risk_level,
                        "features": dict(r.features),
                        "contributions": dict(r.contributions),
                        "fusion_debug": _build_fusion_debug(r, threshold),
                        "matching_blocks": r.matching_blocks or [],
                        "code_a": r.code_a,
                        "code_b": r.code_b,
                        "review_hold": getattr(r, "review_hold", None),
                    }
                    for r in results
                ],
                "summary": report.get("summary", {}),
                # Pairs that raised during comparison, so the page can say which
                # were never scored instead of silently showing fewer pairs.
                "failed_pairs": report.get("failed_pairs", []),
                "selected_tool_ids": selected_tool_ids,
                "selected_tools": _jobs[job_id].get("selected_tools", []),
                "external_tool_results": external_tool_results,
                "calibration_report": calibration_report,
                "reproducibility": reproducibility_report,
                "ai_text_trust": ai_text_trust,
                "ai_detection": ai_detection,
                "web_analysis": web_analysis,
                "report_path": str(html_report_path),
                "report_json_path": str(json_report_path),
                "committee_report_path": str(committee_report_path),
                "submissions": {k: v[:3000] for k, v in submissions.items()},
                # Hash, lines and size of the full text: the report's Source
                # Provenance section printed them for the 3000-character preview.
                "source_digests": _source_digests(submissions),
            }
        )
        # `_set_job_progress` rewrites job.json because the stage changed, so it
        # replaces the explicit `_persist_job` call that used to live here.
        _set_job_progress(
            job_id,
            "completed",
            percent=1.0,
            detail=(
                f"Compared {len(all_pairs)} pairs across {len(submissions)} submissions"
            ),
            completed_units=len(all_pairs),
            total_units=len(all_pairs),
            unit="pairs",
            current_pair=None,
        )
        _update_job_status_in_db(job_id, "completed")

        # Persist SimilarityResult rows to DB (non-fatal; file-based storage is primary)
        if _jobs[job_id].get("guest"):
            # A guest run owns no `jobs` row for these rows to reference — and
            # results must not be saved at all — so skip before the insert is
            # attempted instead of failing the foreign key on every demo run.
            logger.debug(
                "Guest job %s kept ephemeral — no SimilarityResult rows", job_id
            )
        else:
            try:
                with SessionLocal() as db:
                    for r in results:
                        external_ev = _external_evidence_for_pair(
                            r.file_a, r.file_b, external_tool_results
                        )
                        mb = getattr(r, "matching_blocks", None) or getattr(
                            r, "features", {}
                        ).get("matching_blocks", [])
                        conf = getattr(r, "confidence", None) or getattr(
                            r, "confidence_level", None
                        )

                        a_name, b_name = sorted([r.file_a, r.file_b])

                        db.add(
                            SimilarityResult(
                                id=str(uuid.uuid4()),
                                job_id=job_id,
                                submission_a_id=a_name,
                                submission_b_id=b_name,
                                similarity_score=r.score,
                                confidence_level=conf,
                                confidence_lower=getattr(r, "confidence_lower", None),
                                confidence_upper=getattr(r, "confidence_upper", None),
                                matching_blocks=(
                                    mb if isinstance(mb, (list, dict)) else []
                                ),
                                excluded_matches=getattr(r, "excluded_matches", None)
                                or {},
                                algorithm_scores={
                                    **dict(getattr(r, "features", {})),
                                    "external_evidence": external_ev or {},
                                    "contributions": dict(
                                        getattr(r, "contributions", {})
                                    ),
                                },
                                created_at=datetime.now(timezone.utc),
                            )
                        )
                    db.commit()
            except SQLAlchemyError as e:
                logger.warning(
                    "SimilarityResult DB persistence skipped for %s (non-fatal): %s",
                    job_id,
                    e,
                )

        try:
            _update_job_status_in_db(job_id, "completed")
        except SQLAlchemyError:
            logger.warning(
                "Could not update job status to completed in DB for %s", job_id
            )

        return JSONResponse(content={"job_id": job_id, "status": "completed"})
    except _JobCancelled:
        # Admin cancellation: the DB row already reads "cancelled" (set by the
        # cancel endpoint). The run rebuilt this process's copy as
        # "processing" (or set "completed" just before the last stage check),
        # and job.json is read before the DB, so a cancelled job showed as
        # running forever unless the copy says "cancelled" too.
        logger.info("Analysis cancelled for job %s", job_id)
        if job_id in _jobs:
            _jobs[job_id]["status"] = "cancelled"
            _persist_job(job_id)
        return JSONResponse(content={"job_id": job_id, "status": "cancelled"})
    except SQLAlchemyError:
        # The exception text (SQL and parameters) stays in the log; the job
        # payload served to the browser gets a generic warning.
        logger.exception(f"DB persistence failed for job {job_id}")
        if job_id in _jobs and _jobs[job_id].get("status") != "completed":
            # The error came before the results were ready (the "analyzing" write
            # is the first database call), so there is nothing to warn about: the
            # job stayed "analyzing" and the upload page spun forever.
            message = (
                "Analysis failed. The server has logged the details "
                f"(reference {job_id})."
            )
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = message
            _set_job_progress(job_id, "failed", detail=message)
            _persist_job(job_id)
            try:
                _update_job_status_in_db(job_id, "failed", "Database error during analysis")
            except SQLAlchemyError:
                logger.warning("Could not mark job %s failed in DB", job_id)
            return JSONResponse(
                status_code=500,
                content={"error": "Analysis failed. The server has logged the details."},
            )
        warning = (
            "Results may not be saved to the database. "
            f"The server has logged the details (reference {job_id})."
        )
        if job_id in _jobs:
            _jobs[job_id]["persistence_warning"] = warning
            _persist_job(job_id)
        return JSONResponse(
            status_code=200,
            content={
                "job_id": job_id,
                "status": "completed",
                "persistence_warning": warning,
            },
        )
    except Exception as e:
        logger.exception(f"Analysis failed for job {job_id}")
        if job_id in _jobs:
            # /api/jobs/{id} returns error and progress.detail, so they carry a
            # generic message; the exception itself is in the log.
            message = (
                "Analysis failed. The server has logged the details "
                f"(reference {job_id})."
            )
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = message
            _set_job_progress(job_id, "failed", detail=message)
            _persist_job(job_id)
            try:
                _update_job_status_in_db(job_id, "failed", str(e))
            except SQLAlchemyError:
                logger.warning(
                    "Could not update job status in DB after analysis failure"
                )
        return JSONResponse(
            status_code=500,
            content={"error": "Analysis failed. The server has logged the details."},
        )


def _run_analysis_background(
    job_id: str,
    job_dir: Any,
    course_name: str = "",
    assignment_name: str = "",
    assignment_id: str | None = None,
    assignment_mode: str = "",
    threshold: float = 0.5,
    current_user: dict[str, Any] | None = None,
    engine_keys_raw: str = "",
    tool_ids_raw: str = "",
    starter_sources: list[str] | None = None,
) -> None:
    """Synchronous wrapper around the async ``_run_analysis`` coroutine.

    FastAPI ``BackgroundTasks`` execute in a thread pool, not on the async
    event loop, so they must be ordinary synchronous functions.  This wrapper
    creates a fresh event loop, runs the coroutine to completion, and then
    cleans up the loop regardless of success or failure.

    Args:
        job_id: The short job identifier (8-char prefix) already inserted into
            ``_jobs`` by the calling endpoint.
        job_dir: Path to the directory containing the uploaded submission files.
        course_name: Human-readable course name (may be empty).
        assignment_name: Human-readable assignment name (may be empty).
        assignment_id: Optional FK to the ``assignments`` table row.
        assignment_mode: Mode identifier string for the scoring engine.
        threshold: Similarity score threshold (0.0–1.0).
        current_user: Authenticated user dict or ``None`` for guest uploads.
        engine_keys_raw: JSON-encoded list of engine keys to enable.
        tool_ids_raw: Comma-separated list of external tool IDs.
        starter_sources: Optional list of starter/template source strings.
    """
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _run_analysis(
                job_id,
                job_dir,
                course_name,
                assignment_name,
                assignment_id,
                assignment_mode,
                threshold,
                current_user,
                engine_keys_raw,
                tool_ids_raw,
                starter_sources,
            )
        )
    except _JobCancelled:
        logger.info("Background analysis cancelled for job %s", job_id)
    except Exception:
        logger.exception("Background analysis failed for job %s", job_id)
        if job_id in _jobs:
            _jobs[job_id]["status"] = "failed"
            try:
                _persist_job(job_id)
            except Exception:
                logger.warning("Could not persist failed job state for %s", job_id)
    finally:
        loop.close()


@app.get("/api/jobs")
async def list_jobs(request: Request):
    # Listing falls through to "no tenant filter" for a tenant-less principal,
    # which would hand a guest every workspace's jobs — and guest scope is the
    # check flow only, so history is out of reach by design anyway.
    current_user = _require_non_guest(request)
    return JSONResponse(content={"jobs": _list_all_jobs(current_user)})


@app.get("/api/jobs/queue")
async def get_job_queue(request: Request, limit: int = 20):
    """Queue overview for admins: DB counts, worker activity, active jobs.

    Args:
        request: Authenticated request (admin only).
        limit: Maximum active jobs to list (1-100).

    Returns:
        DB status counts, per-worker Celery activity (best-effort), and the
        newest active jobs with ages. Celery inspection never fails the
        request: broker trouble is reported as ``celery_error``.
    """
    user = _require_current_user(request, admin_only=True)
    limit = max(1, min(int(limit or 20), 100))

    counts: dict[str, int] = {}
    try:
        with SessionLocal() as db:
            scope = sharing.access_scope(db, user)
            # Counted over the jobs this admin reaches, like the list beside them:
            # a deployment-wide GROUP BY showed every organization's queue volume.
            rows = db.query(Job.id, Job.tenant_id, Job.assignment_id, Job.status).all()
            for row in rows:
                if _admin_reaches_job_row(row, user, scope):
                    key = str(row.status or "unknown")
                    counts[key] = counts.get(key, 0) + 1
    except Exception:
        logger.warning("Queue counts unavailable", exc_info=True)

    workers: list[dict[str, Any]] = []
    celery_error: str | None = None
    try:
        from src.backend.workers.celery_app import create_celery_app

        celery_app = create_celery_app()
        inspector = celery_app.control.inspect(timeout=3.0)
        if inspector is None:
            raise RuntimeError("inspect unavailable")
        active = await run_in_threadpool(inspector.active) or {}
        reserved = await run_in_threadpool(inspector.reserved) or {}
        for name in sorted(set(active) | set(reserved)):
            running = []
            for task in active.get(name) or []:
                kwargs = task.get("kwargs") or {}
                started = task.get("time_start")
                running.append(
                    {
                        "task_id": task.get("id"),
                        "job_id": kwargs.get("job_id"),
                        "task": str(task.get("name") or "").split(".")[-1],
                        "running_seconds": (
                            round(time.time() - float(started), 1) if started else None
                        ),
                    }
                )
            workers.append(
                {
                    "name": name,
                    "active": running,
                    "reserved": len(reserved.get(name) or []),
                }
            )
    except Exception as exc:
        celery_error = f"Worker inspect unavailable: {exc}"

    active_jobs: list[dict[str, Any]] = []
    active_total = 0
    try:
        with SessionLocal() as db:
            scope = sharing.access_scope(db, user)
            rows = (
                db.query(Job)
                .filter(Job.status.in_(["queued", "processing"]))
                .order_by(Job.created_at.desc())
                .all()
            )
            # Only jobs this admin may open, as everywhere else: the listing named
            # every organization's running analyses.
            rows = [r for r in rows if _admin_reaches_job_row(r, user, scope)]
            # Cancel-all stops every one of these, so its confirmation needs the
            # total, not the length of the capped list.
            active_total = len(rows)
            rows = rows[:limit]
            now = datetime.now(timezone.utc)
            for row in rows:
                created = getattr(row, "created_at", None)
                age_seconds: float | None = None
                if created is not None:
                    try:
                        started_at = created
                        if started_at.tzinfo is None:
                            started_at = started_at.replace(tzinfo=timezone.utc)
                        age_seconds = round((now - started_at).total_seconds(), 1)
                    except Exception:
                        age_seconds = None
                active_jobs.append(
                    {
                        "id": str(row.id),
                        "name": row.name,
                        "status": row.status,
                        "created_at": created.isoformat() if created else None,
                        "age_seconds": age_seconds,
                    }
                )
    except Exception:
        logger.warning("Active job listing unavailable", exc_info=True)

    return JSONResponse(
        content={
            "db_counts": counts,
            "workers": workers,
            "celery_error": celery_error,
            "active_jobs": active_jobs,
            "active_total": active_total,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    )


def _admin_reaches_job_row(
    row: Any, user: dict[str, Any], scope: sharing.AccessScope
) -> bool:
    """Whether ``user`` may open the job behind a ``jobs`` row (queue and cancel-all)."""
    job_id = str(row.id)
    cached = _jobs.get(job_id) or {}
    view = {
        "id": job_id,
        "tenant_id": str(row.tenant_id) if row.tenant_id else None,
        "assignment_id": str(row.assignment_id) if row.assignment_id else None,
        "owner_user_id": cached.get("owner_user_id"),
    }
    return _job_is_accessible(view, user, scope)


@app.get("/api/job/{job_id}")
@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: str, request: Request):
    job = _require_job_access(job_id, request)
    # The bands every pair's ``risk_level`` was assigned from, and the share of
    # innocent pairs measured in each. Attached here rather than stored, so a
    # job loaded from disk, the cache or the database always carries the live
    # values and the results page never needs cut-offs of its own.
    payload = {**_with_spot_checks(job), "similarity_bands": similarity_bands_payload()}
    return JSONResponse(content=payload)


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request):
    """Cancel a queued or running analysis job (admin only).

    Cooperative cancellation: the job is marked ``cancelled`` in the
    database (plus in-memory/job.json when present), which workers honor at
    task start and at every pipeline stage boundary. Queued jobs therefore
    die without ever running; a running job stops at its next stage. No
    broker revoke is used — none exists that works on the threads pool.
    """
    _require_current_user(request, admin_only=True)
    # An admin reaches only their own organization's jobs, as everywhere else;
    # the role check alone let one workspace's admin stop another's analysis.
    job = _require_job_access(job_id, request)
    status = str(job.get("status") or "")
    if status == "cancelled":
        return JSONResponse(
            content={
                "job_id": job_id,
                "status": "cancelled",
                "cancelled": True,
                "message": "Job was already cancelled",
            }
        )
    if status in ("completed", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Job already {status}; only queued or running jobs can be cancelled",
        )
    try:
        _update_job_status_in_db(job_id, "cancelled", "Cancelled by admin")
    except Exception:
        logger.warning("Could not mark job %s cancelled in DB", job_id)
    if job_id in _jobs:
        try:
            _jobs[job_id]["status"] = "cancelled"
            _persist_job(job_id)
        except Exception:
            logger.warning("Could not mark job %s cancelled locally", job_id)
    return JSONResponse(
        content={
            "job_id": job_id,
            "status": "cancelled",
            "cancelled": True,
            "message": "Cancellation requested — running stages stop at the next boundary",
        }
    )


@app.post("/api/jobs/cancel-all")
async def cancel_all_jobs(request: Request):
    """Cancel every queued or running analysis job (admin only).

    Same cooperative mechanism as the single-job endpoint: each active job
    is marked ``cancelled`` (DB plus in-memory/job.json when present) and
    workers honor the flag at task start and stage boundaries. Only
    queued/processing rows are selected, so terminal jobs are never
    touched. Never fails on a single bad row — per-job problems are
    collected in the response.
    """
    user = _require_current_user(request, admin_only=True)
    cancelled: list[str] = []
    skipped: list[dict[str, str]] = []
    try:
        with SessionLocal() as db:
            scope = sharing.access_scope(db, user)
            rows = (
                db.query(Job)
                .filter(Job.status.in_(["queued", "processing"]))
                .order_by(Job.created_at.desc())
                .all()
            )
            # Same reach as the single-job cancel: an admin used to stop every
            # organization's queued and running analyses with one click.
            targets = [
                (str(row.id), str(row.status))
                for row in rows
                if _admin_reaches_job_row(row, user, scope)
            ]
    except Exception:
        logger.warning("Could not list active jobs for cancel-all", exc_info=True)
        raise HTTPException(status_code=500, detail="Could not list active jobs")
    for target_id, target_status in targets:
        try:
            _update_job_status_in_db(target_id, "cancelled", "Cancelled by admin")
        except Exception:
            logger.warning("Could not mark job %s cancelled in DB", target_id)
            skipped.append({"id": target_id, "status": target_status})
            continue
        if target_id in _jobs:
            try:
                _jobs[target_id]["status"] = "cancelled"
                _persist_job(target_id)
            except Exception:
                logger.warning("Could not mark job %s cancelled locally", target_id)
        cancelled.append(target_id)
    return JSONResponse(
        content={
            "cancelled": cancelled,
            "skipped": skipped,
            "message": (
                f"Cancelled {len(cancelled)} job(s)"
                if cancelled
                else "No active jobs to cancel"
            ),
        }
    )


def _load_viva_outcomes(job_id: str) -> list[dict[str, Any]]:
    """Load recorded viva outcomes for a job as serialized dicts.

    Returns an empty list when the table has not been migrated yet so the
    dossier endpoints keep working on pre-migration deployments.
    """
    try:
        with SessionLocal() as db:
            rows = db.query(VivaOutcome).filter(VivaOutcome.job_id == job_id).all()
            return [
                {
                    "submission_name": row.submission_name,
                    "outcome": row.outcome,
                    "notes": row.notes,
                    "conducted_at": (
                        row.conducted_at.isoformat() if row.conducted_at else None
                    ),
                }
                for row in rows
            ]
    except SQLAlchemyError as exc:
        logger.info("Viva outcomes unavailable for %s (%s)", job_id, exc)
        return []


@app.get("/api/job/{job_id}/dossier")
async def get_job_evidence_dossier(job_id: str, request: Request):
    """Unified per-student evidence dossier with viva questions.

    Fuses the job's AI detection, pairwise similarity and public-web
    provenance evidence into one severity-banded dossier per student, with
    targeted viva questions for authorship verification and any recorded
    viva outcomes merged in.
    """
    _require_job_access(job_id, request)
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    from src.backend.evaluation.evidence_dossier import EvidenceDossierService

    return JSONResponse(
        content=EvidenceDossierService().build(
            job, viva_outcomes=_load_viva_outcomes(job_id)
        )
    )


def _job_submission_names(job: dict[str, Any]) -> set[str]:
    """Names of the students (submissions) in a job; empty when unknown."""
    names = (
        set(job.get("submissions") or {})
        if isinstance(job.get("submissions"), dict)
        else set()
    )
    for result in job.get("results") or []:
        if isinstance(result, dict):
            names.update(
                str(result[key]) for key in ("file_a", "file_b") if result.get(key)
            )
    return names


async def _read_sharing_request(request: Request) -> tuple[bool, list[str]]:
    """Parse ``{"workspace": bool, "user_ids": [str, ...]}``."""
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid sharing payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid sharing payload")
    workspace = payload.get("workspace", False)
    user_ids = payload.get("user_ids", [])
    if not isinstance(workspace, bool) or not (
        isinstance(user_ids, list) and all(isinstance(u, str) for u in user_ids)
    ):
        raise HTTPException(
            status_code=400,
            detail="workspace must be true/false and user_ids a list of ids",
        )
    return workspace, user_ids


def _apply_sharing(
    db: Any,
    resource_type: str,
    resource_id: str,
    user: dict[str, Any],
    workspace: bool,
    user_ids: list[str],
) -> dict[str, Any]:
    try:
        shares = sharing.set_sharing(
            db,
            resource_type,
            resource_id,
            sharer=user,
            workspace=workspace,
            user_ids=user_ids,
        )
    except sharing.SharingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {**shares, "can_manage": True}


def _can_manage_job_sharing(db: Any, job: dict[str, Any], user: dict[str, Any]) -> bool:
    """The uploader, or a primary instructor of the job's course."""
    if str(job.get("owner_user_id") or "") == str(user.get("id") or ""):
        return True
    course_id = _assignment_course_id(job.get("assignment_id"))
    return bool(course_id) and sharing.can_manage_course_sharing(db, user, course_id)


def _require_course_id_shape(course_id: str) -> None:
    """404 for a course id that is not a UUID.

    Course ids are UUIDs. Anything else reached the UUID column and Postgres
    refused it, so a mistyped or truncated course link answered 500.
    """
    try:
        uuid.UUID(str(course_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Course not found") from None


@app.get("/api/courses/{course_id}/sharing")
async def get_course_sharing(course_id: str, request: Request):
    """Who a course is shared with, for anyone who can see the course."""
    user = _require_non_guest(request)
    _require_course_id_shape(course_id)
    with SessionLocal() as db:
        if not academic_access.can_read_course(db, user, course_id):
            raise HTTPException(status_code=404, detail="Course not found")
        return {
            **sharing.get_sharing(db, "course", course_id),
            "can_manage": sharing.can_manage_course_sharing(db, user, course_id),
        }


@app.put("/api/courses/{course_id}/sharing")
async def set_course_sharing(course_id: str, request: Request):
    """Replace a course's shares (its primary instructors only)."""
    user = _require_non_guest(request)
    _require_course_id_shape(course_id)
    workspace, user_ids = await _read_sharing_request(request)
    with SessionLocal() as db:
        if not academic_access.can_read_course(db, user, course_id):
            raise HTTPException(status_code=404, detail="Course not found")
        if not sharing.can_manage_course_sharing(db, user, course_id):
            raise HTTPException(
                status_code=403,
                detail="Only the course's primary instructors can change sharing",
            )
        result = _apply_sharing(db, "course", course_id, user, workspace, user_ids)
    _JOB_LIST_CACHE.clear()  # the course's jobs move in or out of job lists
    return result


@app.get("/api/job/{job_id}/sharing")
async def get_job_sharing(job_id: str, request: Request):
    """Who an analysis is shared with (beyond its course's audience)."""
    user = _require_non_guest(request)
    job = _require_job_access(job_id, request)
    with SessionLocal() as db:
        return {
            **sharing.get_sharing(db, "job", job_id),
            "can_manage": _can_manage_job_sharing(db, job, user),
        }


@app.put("/api/job/{job_id}/sharing")
async def set_job_sharing(job_id: str, request: Request):
    """Replace an analysis's shares (its uploader or course instructors)."""
    user = _require_non_guest(request)
    job = _require_job_access(job_id, request)
    workspace, user_ids = await _read_sharing_request(request)
    with SessionLocal() as db:
        if not _can_manage_job_sharing(db, job, user):
            raise HTTPException(
                status_code=403,
                detail="Only the uploader or the course's primary instructors "
                "can change sharing",
            )
        result = _apply_sharing(db, "job", job_id, user, workspace, user_ids)
    _JOB_LIST_CACHE.clear()  # shared users' job lists change
    return result


@app.put("/api/job/{job_id}/viva")
async def record_viva_outcome(job_id: str, request: Request):
    """Record (upsert) the viva outcome for one student submission.

    Closes the dossier's case loop: after interviewing the student, the
    instructor records the conclusion. Re-recording overwrites the previous
    outcome for the same (job, submission).
    """
    job = _require_job_access(job_id, request)

    try:
        payload = await request.json()
    except ValueError:  # malformed JSON was a 500
        raise HTTPException(status_code=400, detail="Invalid viva payload")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid viva payload")

    submission_name = str(payload.get("submission_name") or "").strip()
    outcome = str(payload.get("outcome") or "").strip()
    if not submission_name:
        raise HTTPException(status_code=400, detail="submission_name is required")
    # An unknown student was stored as an orphan the dossier never shows (and a
    # name over the 500-character column was a 500).
    known_students = _job_submission_names(job)
    if known_students and submission_name not in known_students:
        raise HTTPException(
            status_code=400, detail="submission_name is not a student in this job"
        )
    if len(submission_name) > 500:
        raise HTTPException(status_code=400, detail="submission_name is too long")
    if outcome not in VIVA_OUTCOMES:
        raise HTTPException(
            status_code=400,
            detail=f"outcome must be one of: {', '.join(sorted(VIVA_OUTCOMES))}",
        )

    notes = payload.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise HTTPException(status_code=400, detail="notes must be a string")

    conducted_at = None
    raw_conducted = payload.get("conducted_at")
    if raw_conducted:
        try:
            conducted_at = datetime.fromisoformat(
                str(raw_conducted).replace("Z", "+00:00")
            )
        except ValueError:
            raise HTTPException(
                status_code=400, detail="conducted_at must be an ISO timestamp"
            )
        if conducted_at.tzinfo is None:
            # A naive time was stored as server-local time.
            raise HTTPException(
                status_code=400, detail="conducted_at must include a timezone"
            )

    saved_notes = (notes or "").strip() or None
    with SessionLocal() as db:
        record = (
            db.query(VivaOutcome)
            .filter(
                VivaOutcome.job_id == job_id,
                VivaOutcome.submission_name == submission_name,
            )
            .first()
        )
        if record is None:
            record = VivaOutcome(job_id=job_id, submission_name=submission_name)
            db.add(record)
        record.outcome = outcome
        record.notes = saved_notes
        record.conducted_at = conducted_at
        db.commit()

    return JSONResponse(
        content={
            "job_id": job_id,
            "submission_name": submission_name,
            "outcome": outcome,
            "notes": saved_notes,
            "conducted_at": conducted_at.isoformat() if conducted_at else None,
        }
    )


@app.get("/dossier/{job_id}/download-pdf")
async def download_dossier_pdf(job_id: str, request: Request):
    """Generate and return a PDF version of the evidence dossier.

    Always built from live job data: the dossier carries viva outcomes and
    review decisions recorded after any earlier download, and serving the
    first PDF from the reports table left every later outcome out of the
    document used at hearings. The file is overwritten and catalogued once.
    """
    _require_job_access(job_id, request)
    already_catalogued = _resolve_cached_report(job_id, "dossier", "pdf") is not None

    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    from src.backend.evaluation.evidence_dossier import EvidenceDossierService
    from src.backend.infrastructure.reporting.dossier_pdf_exporter import (
        DossierPdfExporter,
    )

    dossier = EvidenceDossierService().build(
        job, viva_outcomes=_load_viva_outcomes(job_id)
    )
    exporter = DossierPdfExporter()

    try:
        pdf_bytes = exporter.export_pdf(dossier)
    except ImportError:
        logger.warning(
            "weasyprint not available, returning print-ready dossier HTML for %s",
            job_id,
        )
        html_content = exporter.render_html(dossier)
        return Response(
            content=html_content,
            media_type="text/html",
            headers={
                "Content-Disposition": (
                    f'inline; filename="integritydesk_dossier_{job_id}.html"'
                ),
                "Cache-Control": "no-store",
            },
        )

    pdf_path = REPORTS_DIR / job_id / f"dossier_{job_id}.pdf"
    try:
        _atomic_write(pdf_path, pdf_bytes)
    except Exception as write_err:
        logger.warning(
            "Failed to write dossier PDF to disk for %s: %s", job_id, write_err
        )
    else:
        try:
            if not already_catalogued:
                _persist_report_record(
                    job_id, "dossier", "pdf", str(pdf_path), job.get("tenant_id")
                )
        except SQLAlchemyError:
            logger.warning(
                "Failed to cache dossier PDF report record for job %s", job_id
            )

    response = Response(content=pdf_bytes, media_type="application/pdf")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="integritydesk_dossier_{job_id}.pdf"'
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _validated_pair_reviews(raw: Any) -> dict[str, dict[str, str]]:
    """Normalise ``pair_reviews`` to ``{key: {"status"?, "notes"?}}``.

    Accepts the legacy ``review_status`` / ``review_notes`` keys. An unknown
    status or non-string note is a 400; it used to be stored as given, or to
    500 on ``.strip()``.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="pair_reviews must be an object")
    cleaned: dict[str, dict[str, str]] = {}
    for key, data in raw.items():
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Invalid pair review")
        entry: dict[str, str] = {}
        status_value = data.get("status", data.get("review_status"))
        if status_value is not None:
            if status_value not in REVIEW_STATUSES:
                raise HTTPException(status_code=400, detail="Invalid review status")
            entry["status"] = status_value
        notes_value = data.get("notes", data.get("review_notes"))
        if notes_value is not None:
            if not isinstance(notes_value, str):
                raise HTTPException(
                    status_code=400, detail="Review notes must be a string"
                )
            entry["notes"] = notes_value.strip()
        cleaned[str(key)] = entry
    return cleaned


def _derive_job_review_status(results: list[dict[str, Any]], threshold: float) -> str:
    """Job-level review status from its flagged pairs' decisions.

    The most serious decision wins (escalated, then confirmed). Otherwise the
    job needs review while any flagged pair is undecided or marked for review,
    and is dismissed only once every flagged pair has been dismissed. A copy
    confirmed or escalated below the threshold (a spot check) counts too.
    """
    decided = {r.get("review_status") for r in results if isinstance(r, dict)}
    if "escalated" in decided:
        return "escalated"
    if "confirmed" in decided:
        return "confirmed"
    flagged = [r for r in results if _coerce_float(r.get("score"), 0.0) >= threshold]
    statuses = [r.get("review_status") or "unreviewed" for r in flagged]
    if not statuses or all(status == "unreviewed" for status in statuses):
        return "unreviewed"
    if all(status == "dismissed" for status in statuses):
        return "dismissed"
    return "needs_review"


def _with_spot_checks(job: dict[str, Any]) -> dict[str, Any]:
    """The job with ``spot_check: true`` on the pairs sampled for a spot check.

    A few pairs just below the flag threshold are chosen at random for review, so
    what the threshold misses becomes measurable (``engines/scoring/spot_checks``).
    The choice depends only on the job id and its scores, so it is recomputed here
    rather than stored; only the marked pairs are copied.
    """
    results = job.get("results")
    if not isinstance(results, list) or not results:
        return job
    from src.backend.engines.scoring.spot_checks import spot_checks

    chosen = spot_checks(
        str(job.get("id") or job.get("job_id") or ""),
        results,
        _coerce_float(job.get("threshold"), 0.5),
    )
    if not chosen:
        return job
    marked = list(results)
    for index, r in enumerate(marked):
        if not isinstance(r, dict):
            continue
        a, b = r.get("file_a"), r.get("file_b")
        if a and b and (min(a, b), max(a, b)) in chosen:
            marked[index] = {**r, "spot_check": True}
    return {**job, "results": marked}


@app.patch("/api/job/{job_id}/review")
async def update_job_review(job_id: str, request: Request):
    # Review dispositions are durable decisions; a demo session records none.
    _require_non_guest(request)
    job = _require_job_access(job_id, request)

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid review payload")

    if (
        "review_status" not in payload
        and "review_notes" not in payload
        and "pair_reviews" not in payload
    ):
        raise HTTPException(status_code=400, detail="No review updates provided")

    pair_reviews = _validated_pair_reviews(payload.get("pair_reviews"))

    # With pair decisions the job status is derived from them (below). The
    # results page also sent the pair's status as ``review_status``, so the
    # last pair touched set the whole job: dismissing one harmless pair made
    # an assignment with confirmed pairs read "dismissed" on the dashboard.
    if "review_status" in payload and not pair_reviews:
        review_status = payload.get("review_status")
        if review_status not in REVIEW_STATUSES:
            raise HTTPException(status_code=400, detail="Invalid review status")
        job["review_status"] = review_status

    if "review_notes" in payload:
        review_notes = payload.get("review_notes", "")
        if not isinstance(review_notes, str):
            raise HTTPException(status_code=400, detail="Review notes must be a string")
        job["review_notes"] = review_notes.strip()

    # Per-pair review persistence to database (SimilarityResult rows)
    if pair_reviews:
        with SessionLocal() as db:
            for pair_key, review_data in pair_reviews.items():
                parts = (
                    str(pair_key).split("::")
                    if "::" in str(pair_key)
                    else str(pair_key).split(":")
                )
                if len(parts) >= 2:
                    a_id, b_id = sorted([parts[0], parts[1]])
                    sim = (
                        db.query(SimilarityResult)
                        .filter(
                            SimilarityResult.job_id == job_id,
                            SimilarityResult.submission_a_id == a_id,
                            SimilarityResult.submission_b_id == b_id,
                        )
                        .first()
                    )
                    if sim:
                        if "status" in review_data:
                            sim.review_status = review_data["status"]
                        if "notes" in review_data:
                            sim.review_notes = review_data["notes"] or None
            db.commit()

    # Also reflect in in-memory results if present
    if pair_reviews and isinstance(job.get("results"), list):
        for r in job["results"]:
            rd = pair_reviews.get(f"{r.get('file_a')}::{r.get('file_b')}")
            if rd is None:
                continue
            if "status" in rd:
                r["review_status"] = rd["status"]
            if "notes" in rd:
                r["review_notes"] = rd["notes"]
        job["review_status"] = _derive_job_review_status(
            job["results"], _coerce_float(job.get("threshold"), 0.5)
        )

    job["review_updated_at"] = datetime.now().isoformat()
    _jobs[job_id] = job
    _persist_job(job_id)
    return JSONResponse(content=_with_spot_checks(_jobs[job_id]))


@app.delete("/api/job/{job_id}")
async def delete_job(job_id: str, request: Request):
    _require_job_access(job_id, request)
    job = _jobs.pop(job_id, None)
    if (
        not job
        and not _job_metadata_path(job_id).exists()
        and not _job_report_dir(job_id).exists()
    ):
        raise HTTPException(status_code=404, detail="Job not found")
    job_dir = UPLOADS_DIR / job_id
    if job_dir.exists():
        shutil.rmtree(job_dir)
    report_dir = _job_report_dir(job_id)
    if report_dir.exists():
        shutil.rmtree(report_dir)
    return JSONResponse(content={"status": "deleted"})


# ============================================================
# FPR Validation Runs History (Database-backed)
# ============================================================


# ============================================================
# End of FPR Validation Runs History
# ============================================================


BENCHMARK_DATASETS = []

BENCHMARK_WORKFLOW_PRESETS: list[dict[str, Any]] = [
    {
        "id": "quick_precision_check",
        "name": "Quick Precision Check",
        "mode": "pan_optimization",
        "dataset": "synthetic",
        "tools": ["integritydesk", "jplag"],
        "cadence": "Run after every scoring or threshold change.",
        "goal": "Catch false positives quickly before spending time on larger datasets.",
        "success_criteria": {
            "precision": 0.9,
            "false_positive_rate": 0.05,
            "f1_score": 0.75,
        },
    },
    {
        "id": "student_code_regression",
        "name": "Student Code Regression",
        "mode": "pan_optimization",
        "dataset": "kaggle_student_code",
        "tools": ["integritydesk", "jplag"],
        "cadence": "Run before committing product scoring changes.",
        "goal": "Validate classroom-style behavior on real student-code pairs.",
        "success_criteria": {
            "precision": 0.9,
            "false_positive_rate": 0.08,
            "f1_score": 0.75,
        },
    },
    {
        "id": "main_clone_benchmark",
        "name": "Main Clone Benchmark",
        "mode": "pan_optimization",
        "dataset": "codexglue_clone",
        "tools": ["integritydesk", "jplag", "dolos", "moss"],
        "cadence": "Run when a smaller benchmark shows improvement.",
        "goal": "Stress-test IntegrityDesk against a large labeled clone-pair corpus.",
        "success_criteria": {
            "precision": 0.92,
            "false_positive_rate": 0.05,
            "plagdet": 0.85,
        },
    },
    {
        "id": "tool_comparison_full",
        "name": "Tool Comparison Full",
        "mode": "tool_comparison",
        "dataset": "codexglue_clone",
        "tools": ["integritydesk", "jplag", "dolos", "moss"],
        "cadence": "Run for competitive comparison screenshots and release notes.",
        "goal": "Compare IntegrityDesk with available external plagiarism detectors.",
        "success_criteria": {
            "plagdet": 0.85,
            "auc_pr": 0.9,
            "avg_runtime_seconds": 0.5,
        },
    },
]


def _benchmark_history_path() -> PathLib:
    """Return the JSON file used for lightweight benchmark run history."""
    return BENCHMARK_RUNS_DIR / "history.json"


def _read_benchmark_history() -> list[dict[str, Any]]:
    """Read recent benchmark run summaries from disk."""
    history_path = _benchmark_history_path()
    if not history_path.exists():
        return []
    try:
        payload = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.exception("Failed to read benchmark history")
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _write_benchmark_history(history: list[dict[str, Any]]) -> None:
    """Persist benchmark run history with a bounded number of recent entries."""
    history_path = _benchmark_history_path()
    history_path.write_text(
        json.dumps(history[:100], indent=2, sort_keys=True), encoding="utf-8"
    )


def _metric_from_benchmark_response(response: dict[str, Any], metric: str) -> float:
    """Extract an IntegrityDesk metric from a benchmark response."""
    integrity_metrics = (response.get("evaluation") or {}).get("integritydesk") or {}
    if metric in integrity_metrics:
        return float(integrity_metrics.get(metric) or 0.0)
    if metric == "runtime_seconds":
        return float(
            ((response.get("tool_scores") or {}).get("integritydesk") or {}).get(
                "runtime_seconds", 0.0
            )
        )
    if metric == "avg_runtime_seconds":
        return float(
            ((response.get("tool_scores") or {}).get("integritydesk") or {}).get(
                "avg_runtime_seconds", 0.0
            )
        )
    return 0.0


def _benchmark_run_summary(response: dict[str, Any]) -> dict[str, Any]:
    """Create a compact benchmark run summary for history and comparisons."""
    metrics = {
        "precision": _metric_from_benchmark_response(response, "precision"),
        "recall": _metric_from_benchmark_response(response, "recall"),
        "f1_score": _metric_from_benchmark_response(response, "f1_score"),
        "plagdet": _metric_from_benchmark_response(response, "plagdet"),
        "auc_pr": _metric_from_benchmark_response(response, "auc_pr"),
        "false_positive_rate": _metric_from_benchmark_response(
            response, "false_positive_rate"
        ),
        "avg_runtime_seconds": _metric_from_benchmark_response(
            response, "avg_runtime_seconds"
        ),
    }
    return {
        "job_id": response.get("job_id"),
        "preset_id": response.get("preset_id") or "",
        "preset_name": response.get("preset_name") or "",
        "dataset": (response.get("summary") or {}).get("dataset_name", ""),
        "benchmark_type": response.get("benchmark_type", ""),
        "tools": response.get("requested_tools", []),
        "run_at": response.get("runAt") or datetime.now(timezone.utc).isoformat(),
        "pairs_tested": (response.get("summary") or {}).get("pairs_tested", 0),
        "has_ground_truth": response.get("has_ground_truth", False),
        "metrics": {key: round(value, 6) for key, value in metrics.items()},
    }


def _find_previous_benchmark_run(
    history: list[dict[str, Any]], current: dict[str, Any]
) -> dict[str, Any] | None:
    """Find the latest comparable prior run for the same workflow and dataset."""
    for item in history:
        if item.get("job_id") == current.get("job_id"):
            continue
        same_preset = item.get("preset_id") and item.get("preset_id") == current.get(
            "preset_id"
        )
        same_dataset = item.get("dataset") == current.get("dataset")
        same_mode = item.get("benchmark_type") == current.get("benchmark_type")
        if same_dataset and same_mode and (same_preset or not current.get("preset_id")):
            return item
    return None


def _build_benchmark_delta(
    current: dict[str, Any], previous: dict[str, Any] | None
) -> dict[str, Any]:
    """Compute metric deltas against a previous comparable run."""
    if not previous:
        return {"has_previous": False, "metrics": {}}

    deltas = {}
    current_metrics = current.get("metrics", {})
    previous_metrics = previous.get("metrics", {})
    for metric, value in current_metrics.items():
        prior = float(previous_metrics.get(metric, 0.0) or 0.0)
        deltas[metric] = round(float(value or 0.0) - prior, 6)

    return {
        "has_previous": True,
        "previous_job_id": previous.get("job_id"),
        "previous_run_at": previous.get("run_at"),
        "metrics": deltas,
    }


def _persist_benchmark_response(response: dict[str, Any]) -> dict[str, Any]:
    """Save a full benchmark response and update the compact run history."""
    summary = _benchmark_run_summary(response)
    history = _read_benchmark_history()
    comparison = _build_benchmark_delta(
        summary, _find_previous_benchmark_run(history, summary)
    )
    summary["comparison"] = comparison

    run_path = BENCHMARK_RUNS_DIR / f"{summary['job_id']}.json"
    response["history_summary"] = summary
    response["comparison"] = comparison
    response["runAt"] = summary["run_at"]
    run_path.write_text(
        json.dumps(response, indent=2, sort_keys=True), encoding="utf-8"
    )

    history = [item for item in history if item.get("job_id") != summary["job_id"]]
    history.insert(0, summary)
    _write_benchmark_history(history)

    # Wire benchmark run metadata to DB (mandatory — raises on failure)
    with SessionLocal() as db:
        job_id = summary.get("job_id")
        if job_id:
            db_job = db.query(Job).filter(Job.id == job_id).first()
            benchmark_settings = {
                "type": "benchmark",
                "dataset": summary.get("dataset"),
                "tools": summary.get("tools"),
                "summary": summary,
            }
            if not db_job:
                run_at = summary.get("run_at")
                try:
                    created_at = (
                        datetime.fromisoformat(run_at) if run_at else datetime.now()
                    )
                except Exception:
                    created_at = datetime.now()

                tenant_id = _resolve_default_tenant_id(db)
                if not tenant_id:
                    logger.warning(
                        "Benchmark persist skipped for %s — no tenant available", job_id
                    )
                    return response

                db_job = Job(
                    id=job_id,
                    tenant_id=tenant_id,
                    name=f"Benchmark: {summary.get('dataset', 'unknown')}",
                    status="completed",
                    settings=benchmark_settings,
                    created_at=created_at,
                )
                db.add(db_job)
            else:
                db_job.settings = {**(db_job.settings or {}), **benchmark_settings}
                db_job.status = "completed"
            db.commit()

    return response


def _count_by(db: Any, model: Any, column: Any, ids: list[Any]) -> dict[Any, int]:
    """Return ``{foreign_key_value: count}`` grouped by ``column`` for ``ids``.

    Args:
        db: Database session.
        model: ORM model to count.
        column: Column to group by (usually a ``course_id``).
        ids: Values to filter ``column`` on.

    Returns:
        Mapping of each id to its row count (ids with no rows are present as 0).
    """
    result = {i: 0 for i in ids}
    if not ids:
        return result
    rows = db.query(column, func.count()).filter(column.in_(ids)).group_by(column).all()
    for key, count in rows:
        result[key] = int(count)
    return result


def _distinct_enrollment_counts(db: Any, course_ids: list[Any]) -> dict[Any, int]:
    """Return ``{course_id: distinct_student_count}`` for the given courses.

    Args:
        db: Database session.
        course_ids: Course ids to count enrollments for.

    Returns:
        Mapping of course id to number of distinct enrolled students.
    """
    if not course_ids:
        return {}
    rows = (
        db.query(Enrollment.course_id, func.count(func.distinct(Enrollment.student_id)))
        .filter(Enrollment.course_id.in_(course_ids))
        .group_by(Enrollment.course_id)
        .all()
    )
    return {str(key): int(count) for key, count in rows}


def _list_failure_response(what: str) -> JSONResponse:
    """A generic 500 for a list that could not be read, with the request's correlation ID."""
    from src.backend.api.middleware.request_id import get_current_request_id

    ref = get_current_request_id() or uuid.uuid4().hex[:12]
    return JSONResponse(
        status_code=500,
        content={"error": f"Could not load {what}. Reference: {ref}"},
    )


@app.get("/api/courses")
async def get_courses(request: Request) -> dict[str, Any]:
    """Return the courses visible to the current user.

    Visibility is tighter than authentication:

    * An **admin** owns the registry, so they see every course of their
      organization (all terms and years).
    * A **professor** sees only the courses a ``course_instructors`` row ties
      them to — the courses they teach or taught. Courses still waiting for an
      instructor are hidden until an admin performs that assignment.

    ``academic_access`` owns that policy so this endpoint, the academic router
    and the UI cannot drift apart.
    """
    try:
        try:
            current_user = _require_current_user(request, admin_only=False)
        except Exception:
            return {"courses": []}

        if _is_guest_principal(current_user):
            # A guest owns no workspace, and its id is not a UUID the shared
            # visibility policy could compare against — return before that
            # query reaches the database at all.
            return {"courses": []}

        with SessionLocal() as db:
            visible_ids = academic_access.visible_course_id_query(db, current_user)
            courses = (
                db.query(Course)
                .filter(Course.id.in_(visible_ids))
                .order_by(Course.name)
                .all()
            )
            course_ids = [c.id for c in courses]

            # Enrich with assignment/student counts in a single query per course.
            # For typical professor scale this is fine; a materialized analytics
            # table can replace these count queries at larger scale (Phase 8).
            # Both are optional enrichments: a failure here must degrade to a
            # missing count, never to an empty course list.
            try:
                assignment_counts = _count_by(
                    db, Assignment, Assignment.course_id, course_ids
                )
            except Exception:
                logger.warning("Failed to count assignments for courses", exc_info=True)
                assignment_counts = {}
            try:
                student_counts = _distinct_enrollment_counts(db, course_ids)
            except Exception:
                logger.warning("Failed to count enrolled students", exc_info=True)
                student_counts = {}

            return {
                "courses": [
                    {
                        "id": c.id,
                        "name": c.name,
                        "code": c.code,
                        "term": c.term,
                        "year": c.year,
                        "term_id": str(c.term_id) if c.term_id else None,
                        "department": c.department,
                        "description": c.description,
                        "organization_id": c.organization_id,
                        "assignment_count": assignment_counts.get(c.id, 0),
                        "student_count": student_counts.get(c.id, 0),
                    }
                    for c in courses
                ]
            }
    except Exception:
        logger.warning(
            "Failed to fetch courses (instructor + org scoped)", exc_info=True
        )
        # An empty list read as "No courses yet" when the database failed, which
        # could lead an admin to recreate courses that exist.
        return _list_failure_response("courses")


@app.get("/api/assignments")
async def get_assignments(
    course_id: str | None = None, request: Request = None
) -> dict[str, Any]:
    """Return the assignments visible to the current user.

    Same visibility policy as ``/api/courses``: an admin sees their
    organization's assignments, a professor sees only the assignments of the
    courses they are assigned to (any term, so past assignments stay
    manageable).
    """
    from src.backend.engines.scoring.assignment_modes import (
        recommend_mode_for_assignment_type,
    )

    try:
        try:
            current_user = _require_current_user(request, admin_only=False)
        except Exception:
            return {"assignments": []}

        if _is_guest_principal(current_user):
            # Same as /api/courses: no workspace, no UUID to match on — an
            # empty list is the correct answer, reached without a query.
            return {"assignments": []}

        with SessionLocal() as db:
            # Join to Course to apply the shared visibility policy: admins see
            # their organization's assignments, professors only those of the
            # courses they teach (every term, so past assignments remain
            # manageable).
            visible_ids = academic_access.visible_course_id_query(db, current_user)
            q = db.query(Assignment).join(Course).filter(Course.id.in_(visible_ids))

            if course_id:
                q = q.filter(Assignment.course_id == course_id)

            assignments = q.order_by(Assignment.name).all()
            assignment_ids = [a.id for a in assignments]
            # Submissions link to assignments through their job; count accordingly.
            submission_counts: dict[str, int] = {}
            if assignment_ids:
                rows = (
                    db.query(Job.assignment_id, func.count(Submission.id))
                    .join(Submission, Submission.job_id == Job.id)
                    .filter(Job.assignment_id.in_(assignment_ids))
                    .group_by(Job.assignment_id)
                    .all()
                )
                submission_counts = {str(k): int(c) for k, c in rows}
            return {
                "assignments": [
                    {
                        "id": a.id,
                        "name": a.name,
                        "course_id": a.course_id,
                        "term": a.term,
                        "version": a.version,
                        "due_at": a.due_at.isoformat() if a.due_at else None,
                        "assignment_type": a.assignment_type or "programming",
                        "description": a.description,
                        "max_score": a.max_score,
                        "team_mode": a.team_mode or "individual",
                        "open_book": a.open_book,
                        "time_limited": a.time_limited,
                        "allowed_resources": a.allowed_resources or [],
                        "settings": a.settings or {},
                        "submission_count": submission_counts.get(a.id, 0),
                        # Detection mode + engine weights implied by the stored
                        # assignment type, so the upload flow can recommend a
                        # scan engine as soon as an assignment is chosen.
                        "recommended_mode": recommend_mode_for_assignment_type(
                            a.assignment_type
                        ),
                    }
                    for a in assignments
                ]
            }
    except Exception:
        logger.warning(
            "Failed to fetch assignments (instructor + org scoped)", exc_info=True
        )
        # An empty list read as "No assignments yet" when the database failed, which
        # could lead an admin to recreate assignments that exist.
        return _list_failure_response("assignments")


def _course_analytics_payload(
    db: Any, assignment_ids: list[Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Compute per-assignment and course integrity analytics for assignments.

    Args:
        db: Database session.
        assignment_ids: Course's assignment ids.

    Returns:
        ``(assignment_rows, all_pair_rows, summary)`` where each assignment row
        carries the assignment summary, its stats and its similarity pairs.
    """
    from src.backend.application.services.course_analytics import (
        assignment_integrity_stats,
        course_integrity_summary,
    )

    job_lookup: dict[str, str] = {}
    if assignment_ids:
        jobs = db.query(Job).filter(Job.assignment_id.in_(assignment_ids)).all()
        job_lookup = {j.id: j.assignment_id for j in jobs}

    grouped: dict[str, list[dict[str, Any]]] = {aid: [] for aid in assignment_ids}
    if job_lookup:
        # Newest analysis first: a pair an assignment's re-run compared again
        # counts once, with its newest score. Every analysis used to count, so
        # re-running a check doubled the course's pair and flagged-pair counts.
        rows = (
            db.query(SimilarityResult)
            .join(Job, Job.id == SimilarityResult.job_id)
            .filter(SimilarityResult.job_id.in_(list(job_lookup)))
            .order_by(Job.created_at.desc(), Job.id)
            .all()
        )
        seen_pairs: set[tuple[str, str, str]] = set()
        for row in rows:
            assignment_id = job_lookup.get(row.job_id)
            if assignment_id is None:
                continue
            first, second = sorted(
                (str(row.submission_a_id), str(row.submission_b_id))
            )
            pair_key = (assignment_id, first, second)
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            # ``similarity_results`` stores no risk level (reading one raised
            # AttributeError, a 500); the band is derived from the score.
            grouped[assignment_id].append({"similarity_score": row.similarity_score})

    assignment_rows: list[dict[str, Any]] = []
    all_pair_rows: list[dict[str, Any]] = []
    # Looked up by id: matching ``course_id`` against assignment ids found
    # nothing, so a course's detail listed no assignments and zero pairs.
    assignments = db.query(Assignment).filter(Assignment.id.in_(assignment_ids)).all()
    assignments_by_id = {a.id: a for a in assignments}
    for assignment_id in assignment_ids:
        a = assignments_by_id.get(assignment_id)
        if a is None:
            continue
        rows = grouped.get(assignment_id, [])
        stats = assignment_integrity_stats(rows)
        stats["all_pairs"] = rows
        assignment_rows.append(
            {
                "assignment": {
                    "id": a.id,
                    "name": a.name,
                    "term": a.term,
                    "due_at": a.due_at.isoformat() if a.due_at else None,
                    "assignment_type": a.assignment_type or "programming",
                    "description": a.description,
                },
                "stats": stats,
            }
        )
        all_pair_rows.extend(rows)

    summary = course_integrity_summary(assignment_rows, all_pair_rows)
    return assignment_rows, all_pair_rows, summary


@app.get("/api/courses/{course_id}")
async def get_course_detail(course_id: str, request: Request) -> dict[str, Any]:
    """Return one course with assignments and derived integrity analytics."""
    try:
        current_user = _require_current_user(request, admin_only=False)
    except Exception:
        raise HTTPException(status_code=401, detail="Authentication required")

    with SessionLocal() as db:
        _require_course_id_shape(course_id)
        course = db.query(Course).filter(Course.id == course_id).first()
        if not course:
            raise HTTPException(status_code=404, detail="Course not found")

        # Same row-level policy as the list endpoint: an admin reaches any
        # course of their organization, a professor only a course they teach.
        if not academic_access.can_read_course(db, current_user, course_id):
            raise HTTPException(
                status_code=403, detail="Not authorized for this course"
            )

        assignments = (
            db.query(Assignment)
            .filter(Assignment.course_id == course_id)
            .order_by(Assignment.term, Assignment.name)
            .all()
        )
        assignment_ids = [a.id for a in assignments]
        student_count = (
            db.query(func.count(func.distinct(Enrollment.student_id)))
            .filter(Enrollment.course_id == course_id)
            .scalar()
            or 0
        )

        assignment_rows, _, summary = _course_analytics_payload(db, assignment_ids)

        return {
            "course": {
                "id": course.id,
                "name": course.name,
                "code": course.code,
                "term": course.term,
                "year": course.year,
                "term_id": str(course.term_id) if course.term_id else None,
                "department": course.department,
                "description": course.description,
                "organization_id": course.organization_id,
                "student_count": int(student_count),
                "assignment_count": len(assignments),
            },
            "assignments": [
                {
                    "id": row["assignment"]["id"],
                    "name": row["assignment"]["name"],
                    "assignment_type": row["assignment"]["assignment_type"],
                    "due_at": row["assignment"]["due_at"],
                    "stats": row["stats"],
                }
                for row in assignment_rows
            ],
            "summary": summary,
        }


def _build_error_analysis_from_benchmark(run: dict[str, Any]) -> dict[str, Any]:
    """Build full error analysis from a benchmark run that has ground-truth labels."""
    pair_results = run.get("pair_results", [])
    tool_scores = run.get("tool_scores", {})
    evaluation = run.get("evaluation", {})
    dataset_name = run.get("summary", {}).get("dataset_name") or run.get(
        "dataset", "benchmark"
    )

    # Determine primary tool (integritydesk preferred)
    primary_tool = (
        "integritydesk"
        if "integritydesk" in tool_scores
        else (next(iter(tool_scores), None))
    )

    # Get threshold from evaluation or default
    threshold = 0.5
    if primary_tool and evaluation.get(primary_tool):
        t = evaluation[primary_tool].get("best_threshold") or evaluation[
            primary_tool
        ].get("fixed_threshold")
        if t is not None:
            threshold = float(t)

    tp = fp = fn = tn = 0
    false_positive_cases: list[dict[str, Any]] = []
    false_negative_cases: list[dict[str, Any]] = []
    engine_fp_counts: dict[str, int] = {}
    engine_fn_counts: dict[str, int] = {}

    for pair in pair_results:
        gt = pair.get("ground_truth_label")
        if gt is None:
            continue
        is_plagiarism = int(gt) >= 2  # PAN convention: label >= 2 means plagiarism

        # Get score for primary tool
        score = None
        features: dict[str, Any] = {}
        contributions: dict[str, Any] = {}
        for tr in pair.get("tool_results", []):
            if tr.get("tool") == primary_tool:
                score = float(tr.get("score", 0))
                features = tr.get("features", {})
                contributions = tr.get("contributions", {})
                break
        if score is None:
            continue

        predicted = score >= threshold

        if is_plagiarism and predicted:
            tp += 1
        elif not is_plagiarism and predicted:
            fp += 1
            # Track which engines drove this FP
            dominant = (
                max(contributions, key=lambda k: contributions[k], default=None)
                if contributions
                else None
            )
            if dominant:
                engine_fp_counts[dominant] = engine_fp_counts.get(dominant, 0) + 1
            if len(false_positive_cases) < 10:
                false_positive_cases.append(
                    _make_error_case(
                        pair, score, "false_positive", features, contributions
                    )
                )
        elif is_plagiarism and not predicted:
            fn += 1
            dominant = (
                max(contributions, key=lambda k: contributions[k], default=None)
                if contributions
                else None
            )
            if dominant:
                engine_fn_counts[dominant] = engine_fn_counts.get(dominant, 0) + 1
            if len(false_negative_cases) < 10:
                false_negative_cases.append(
                    _make_error_case(
                        pair, score, "false_negative", features, contributions
                    )
                )
        else:
            tn += 1

    total = tp + fp + fn + tn
    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    f1 = 2 * precision * recall / max(precision + recall, 1e-9)
    accuracy = (tp + tn) / max(total, 1)

    # Engine contribution percentages
    fp_total = sum(engine_fp_counts.values()) or 1
    fn_total = sum(engine_fn_counts.values()) or 1

    # Pull engine contributions from evaluation if available
    eval_data = evaluation.get(primary_tool, {})
    engine_contrib = eval_data.get("engine_contribution", {})

    def _engine_pct_from_counts(
        counts: dict[str, int], total_count: int
    ) -> dict[str, int]:
        return {
            k: round(v / total_count * 100)
            for k, v in sorted(counts.items(), key=lambda x: -x[1])[:6]
        }

    fp_engine_pct = (
        _engine_pct_from_counts(engine_fp_counts, fp_total)
        if engine_fp_counts
        else _invert_engine_contrib(engine_contrib)
    )
    fn_engine_pct = (
        _engine_pct_from_counts(engine_fn_counts, fn_total)
        if engine_fn_counts
        else engine_contrib
    )

    return {
        "source": "benchmark",
        "dataset": dataset_name,
        "job_id": run.get("job_id"),
        "has_ground_truth": True,
        "threshold": threshold,
        "summary": {
            "totalPairs": total,
            "truePositives": tp,
            "trueNegatives": tn,
            "falsePositives": fp,
            "falseNegatives": fn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "accuracy": round(accuracy, 4),
        },
        "falsePositives": false_positive_cases,
        "falseNegatives": false_negative_cases,
        "engineContributions": {
            "falsePositives": fp_engine_pct,
            "falseNegatives": fn_engine_pct,
        },
        "recommendations": _generate_recommendations(
            fp, fn, precision, recall, engine_contrib
        ),
    }


def _build_error_analysis_from_jobs() -> dict[str, Any]:
    """Build error analysis from stored plagiarism job results (no ground truth)."""
    all_results: list[dict[str, Any]] = []
    job_count = 0

    for job_path in sorted(
        REPORTS_DIR.glob("*/job.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )[:50]:
        try:
            job = json.loads(job_path.read_text(encoding="utf-8"))
            if job.get("status") != "done":
                continue
            threshold = float(job.get("threshold", 0.5))
            for r in job.get("results", []):
                score = float(r.get("score", 0))
                features = r.get("features", {})
                all_results.append(
                    {
                        "file_a": r.get("file_a", ""),
                        "file_b": r.get("file_b", ""),
                        "score": score,
                        "features": features,
                        "threshold": threshold,
                        "flagged": score >= threshold,
                        "risk_level": r.get("risk_level", ""),
                    }
                )
            job_count += 1
        except Exception:
            logger.debug("Failed to compute job result", exc_info=True)
            continue

    if not all_results:
        return _empty_error_analysis()

    total = len(all_results)
    flagged = [r for r in all_results if r["flagged"]]
    not_flagged = [r for r in all_results if not r["flagged"]]

    # Without ground truth we can't compute real TP/FP/FN/TN.
    # Use heuristics: very high scores (>0.85) are likely true positives,
    # borderline flagged (0.5-0.65) are likely false positives,
    # high-feature-but-low-score are likely false negatives.
    likely_tp = [r for r in flagged if r["score"] >= 0.75]
    likely_fp = [r for r in flagged if r["score"] < 0.65]
    likely_fn = _find_likely_false_negatives(not_flagged)
    likely_tn = [r for r in not_flagged if r not in likely_fn]

    tp = len(likely_tp)
    fp = len(likely_fp)
    fn = len(likely_fn)
    tn = len(likely_tn)

    precision = tp / max(tp + fp, 1)
    recall = tp / max(tp + fn, 1)
    f1 = 2 * precision * recall / max(precision + recall, 1e-9)
    accuracy = (tp + tn) / max(total, 1)

    # Build real error cases from actual data
    fp_cases = [
        _make_job_error_case(r, "false_positive")
        for r in sorted(likely_fp, key=lambda x: -x["score"])[:10]
    ]
    fn_cases = [
        _make_job_error_case(r, "false_negative")
        for r in sorted(likely_fn, key=lambda x: x["score"])[:10]
    ]

    # Engine contribution from features
    fp_engine = _aggregate_engine_contributions([r["features"] for r in likely_fp])
    fn_engine = _aggregate_engine_contributions([r["features"] for r in likely_fn])

    return {
        "source": "jobs",
        "dataset": f"{job_count} plagiarism check job(s)",
        "job_id": None,
        "has_ground_truth": False,
        "threshold": 0.5,
        "summary": {
            "totalPairs": total,
            "truePositives": tp,
            "trueNegatives": tn,
            "falsePositives": fp,
            "falseNegatives": fn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
            "accuracy": round(accuracy, 4),
        },
        "falsePositives": fp_cases,
        "falseNegatives": fn_cases,
        "engineContributions": {
            "falsePositives": fp_engine,
            "falseNegatives": fn_engine,
        },
        "recommendations": _generate_recommendations(fp, fn, precision, recall, {}),
    }


def _find_likely_false_negatives(
    not_flagged: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Identify pairs that were not flagged but show suspicious feature patterns."""
    candidates = []
    for r in not_flagged:
        features = r.get("features", {})
        if not features:
            continue
        # High token/winnowing but low overall score suggests obfuscation
        token_score = float(
            features.get("token", features.get("token_similarity", 0)) or 0
        )
        winnow_score = float(features.get("winnowing", features.get("winnow", 0)) or 0)
        ast_score = float(features.get("ast", features.get("ast_similarity", 0)) or 0)
        max_sub = max(token_score, winnow_score, ast_score)
        if max_sub >= 0.6 and r["score"] < r["threshold"]:
            candidates.append(r)
    return candidates


def _make_error_case(
    pair: dict[str, Any],
    score: float,
    error_type: str,
    features: dict[str, Any],
    contributions: dict[str, Any],
) -> dict[str, Any]:
    """Build an error case dict from a benchmark pair."""
    dominant_engine = (
        max(contributions, key=lambda k: contributions[k], default="token")
        if contributions
        else "token"
    )
    dominant_pct = (
        round(float(contributions.get(dominant_engine, 0)) * 100, 1)
        if contributions
        else 0
    )

    if error_type == "false_positive":
        reason = _classify_fp_reason(features, contributions)
        explanation = (
            f"Similarity score {score:.1%} exceeded the threshold but ground truth indicates "
            f"these are independent submissions. The {dominant_engine} engine contributed "
            f"{dominant_pct}% of the fused score. This may indicate shared boilerplate, "
            f"common algorithmic patterns, or assignment template code."
        )
        recommendation = _fp_recommendation(reason)
    else:
        reason = _classify_fn_reason(features, score)
        explanation = (
            f"Similarity score {score:.1%} fell below the threshold despite being labeled as "
            f"plagiarism. The {dominant_engine} engine was the strongest signal at {dominant_pct}%. "
            f"This suggests the plagiarism was obfuscated through renaming, restructuring, or "
            f"semantic transformation."
        )
        recommendation = _fn_recommendation(reason)

    top_features = sorted(
        features.items(), key=lambda x: float(x[1] or 0), reverse=True
    )[:3]
    snippet = (
        "\n".join(f"# {k}: {float(v):.3f}" for k, v in top_features)
        if top_features
        else "# No feature breakdown available"
    )

    return {
        "id": hash(f"{pair.get('file_a')}{pair.get('file_b')}") & 0xFFFFFF,
        "fileA": str(pair.get("file_a", "file_a")),
        "fileB": str(pair.get("file_b", "file_b")),
        "score": round(score, 4),
        "reason": reason,
        "explanation": explanation,
        "codeSnippet": snippet,
        "recommendation": recommendation,
        "features": {k: round(float(v or 0), 3) for k, v in features.items()},
        "contributions": {k: round(float(v or 0), 3) for k, v in contributions.items()},
    }


def _make_job_error_case(r: dict[str, Any], error_type: str) -> dict[str, Any]:
    """Build an error case dict from a job result."""
    features = r.get("features", {})
    score = r["score"]
    top_features = sorted(
        features.items(), key=lambda x: float(x[1] or 0), reverse=True
    )[:3]
    snippet = (
        "\n".join(f"# {k}: {float(v):.3f}" for k, v in top_features)
        if top_features
        else "# No feature breakdown available"
    )

    if error_type == "false_positive":
        reason = _classify_fp_reason(features, {})
        explanation = (
            f"Score {score:.1%} triggered a flag (threshold {r['threshold']:.0%}) but the "
            f"similarity may be driven by shared boilerplate or common patterns rather than "
            f"actual copying. No ground-truth label is available for this pair."
        )
        recommendation = _fp_recommendation(reason)
    else:
        reason = _classify_fn_reason(features, score)
        explanation = (
            f"Score {score:.1%} fell below the threshold ({r['threshold']:.0%}) but individual "
            f"engine signals suggest possible obfuscated similarity. "
            f"Manual review is recommended."
        )
        recommendation = _fn_recommendation(reason)

    return {
        "id": hash(f"{r['file_a']}{r['file_b']}") & 0xFFFFFF,
        "fileA": str(r.get("file_a", "file_a")),
        "fileB": str(r.get("file_b", "file_b")),
        "score": round(score, 4),
        "reason": reason,
        "explanation": explanation,
        "codeSnippet": snippet,
        "recommendation": recommendation,
        "features": {k: round(float(v or 0), 3) for k, v in features.items()},
    }


def _classify_fp_reason(features: dict[str, Any], contributions: dict[str, Any]) -> str:
    token = float(features.get("token", features.get("token_similarity", 0)) or 0)
    ast = float(features.get("ast", features.get("ast_similarity", 0)) or 0)
    embed = float(features.get("embedding", features.get("semantic", 0)) or 0)
    if token > 0.7:
        return "Shared boilerplate or template code"
    if ast > 0.6 and token < 0.5:
        return "Algorithmic coincidence (same structure, different tokens)"
    if embed > 0.6:
        return "Semantically similar independent solutions"
    return "Borderline similarity near threshold"


def _classify_fn_reason(features: dict[str, Any], score: float) -> str:
    token = float(features.get("token", features.get("token_similarity", 0)) or 0)
    ast = float(features.get("ast", features.get("ast_similarity", 0)) or 0)
    embed = float(features.get("embedding", features.get("semantic", 0)) or 0)
    if token < 0.3 and ast > 0.5:
        return "Variable renaming and structural obfuscation"
    if embed > 0.5 and token < 0.4:
        return "Semantic similarity hidden by surface changes"
    if score < 0.3:
        return "Heavy restructuring and logic reordering"
    return "Partial copying below detection threshold"


def _fp_recommendation(reason: str) -> str:
    if "boilerplate" in reason.lower() or "template" in reason.lower():
        return "Configure starter-code removal to exclude assignment templates from scoring."
    if "algorithmic" in reason.lower():
        return "Add algorithmic pattern recognition to distinguish independent correct solutions."
    if "semantic" in reason.lower():
        return "Increase the similarity threshold or require corroboration from multiple engines."
    return "Review manually and consider raising the detection threshold for this assignment type."


def _fn_recommendation(reason: str) -> str:
    if "renaming" in reason.lower() or "obfuscation" in reason.lower():
        return "Enable AST-based matching and identifier-normalisation to catch renamed variables."
    if "semantic" in reason.lower():
        return "Lower the embedding engine weight threshold to catch semantically equivalent code."
    if "restructuring" in reason.lower():
        return "Enable control-flow graph (CFG) comparison to detect reordered logic."
    return "Lower the detection threshold and enable all available detection engines."


def _aggregate_engine_contributions(
    feature_list: list[dict[str, Any]]
) -> dict[str, int]:
    """Compute average engine contribution percentages across a list of feature dicts."""
    totals: dict[str, float] = {}
    count = 0
    for features in feature_list:
        if not features:
            continue
        count += 1
        for k, v in features.items():
            totals[k] = totals.get(k, 0.0) + float(v or 0)
    if not count:
        return {}
    avgs = {k: v / count for k, v in totals.items()}
    total_avg = sum(avgs.values()) or 1
    return {
        k: round(v / total_avg * 100)
        for k, v in sorted(avgs.items(), key=lambda x: -x[1])[:6]
        if v > 0
    }


def _invert_engine_contrib(engine_contrib: dict[str, Any]) -> dict[str, int]:
    """Convert engine contribution floats to integer percentages."""
    total = sum(float(v or 0) for v in engine_contrib.values()) or 1
    return {
        k: round(float(v or 0) / total * 100)
        for k, v in sorted(engine_contrib.items(), key=lambda x: -float(x[1] or 0))[:6]
    }


def _generate_recommendations(
    fp: int, fn: int, precision: float, recall: float, engine_contrib: dict[str, Any]
) -> list[dict[str, Any]]:
    """Generate actionable recommendations based on error patterns."""
    recs = []

    if fp > fn and precision < 0.85:
        recs.append(
            {
                "category": "Reduce False Positives",
                "priority": "high",
                "items": [
                    {
                        "title": "Configure starter-code removal",
                        "detail": f"You have {fp} false positives. Upload assignment templates as starter code so the system excludes them from scoring.",
                    },
                    {
                        "title": "Raise detection threshold",
                        "detail": f"Current precision is {precision:.0%}. Increasing the threshold from 0.5 to 0.65 will reduce borderline false flags.",
                    },
                    {
                        "title": "Enable boilerplate filtering",
                        "detail": "Common imports, class headers, and standard library calls inflate token similarity scores.",
                    },
                ],
            }
        )

    if fn > fp and recall < 0.80:
        recs.append(
            {
                "category": "Catch More Plagiarism",
                "priority": "high",
                "items": [
                    {
                        "title": "Enable AST-based matching",
                        "detail": f"You have {fn} missed cases. AST comparison catches variable renaming and structural obfuscation.",
                    },
                    {
                        "title": "Lower detection threshold",
                        "detail": f"Current recall is {recall:.0%}. Lowering the threshold to 0.40 will surface more borderline cases for review.",
                    },
                    {
                        "title": "Enable semantic (embedding) engine",
                        "detail": "CodeBERT-style embeddings detect semantically equivalent code even after heavy rewriting.",
                    },
                ],
            }
        )

    recs.append(
        {
            "category": "Manual Review Guidelines",
            "priority": "medium",
            "items": [
                {
                    "title": "Score ≥ 75%: Investigate immediately",
                    "detail": "High-confidence flags are very likely real cases. Prioritise these in your review queue.",
                },
                {
                    "title": "Score 50–75%: Review code structure",
                    "detail": "Check for shared logic, renamed variables, and reordered functions before dismissing.",
                },
                {
                    "title": "Score < 50% with engine disagreement",
                    "detail": "If token and AST engines disagree significantly, manual inspection is warranted.",
                },
            ],
        }
    )

    recs.append(
        {
            "category": "Preventive Measures",
            "priority": "low",
            "items": [
                {
                    "title": "Design unique assignments",
                    "detail": "Problems with personalised inputs (student ID, unique constraints) reduce template sharing.",
                },
                {
                    "title": "Require intermediate submissions",
                    "detail": "Staged commits let you track code evolution and spot sudden large additions.",
                },
                {
                    "title": "Educate on academic integrity",
                    "detail": "Proactive communication about consequences reduces plagiarism attempts.",
                },
            ],
        }
    )

    return recs


def _empty_error_analysis() -> dict[str, Any]:
    """Return an empty analysis when no data is available."""
    return {
        "source": "none",
        "dataset": "No data available",
        "job_id": None,
        "has_ground_truth": False,
        "threshold": 0.5,
        "summary": {
            "totalPairs": 0,
            "truePositives": 0,
            "trueNegatives": 0,
            "falsePositives": 0,
            "falseNegatives": 0,
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "accuracy": 0.0,
        },
        "falsePositives": [],
        "falseNegatives": [],
        "engineContributions": {"falsePositives": {}, "falseNegatives": {}},
        "recommendations": [],
    }


def _dataset_has_pair_ground_truth(dataset_id: str, dataset_root: PathLib) -> bool:
    """Return true when a dataset can support pair-level benchmark metrics."""
    if dataset_id in BUILTIN_PAIR_DATASET_IDS:
        return _builtin_pair_dataset_path(dataset_id).exists()
    if (dataset_root / "generated_pairs.jsonl").exists():
        return True
    if dataset_id == "kaggle_student_code":
        return (dataset_root / "cheating_dataset.csv").exists()
    if dataset_id in {"CodeSimilarityDataset", "bigclonebench", "conplag"}:
        return _build_benchmark_dataset_readiness(dataset_id, dataset_root).get(
            "runnable", False
        )
    if dataset_id in {"xiangtan", "google_codejam"}:
        return (dataset_root / "pairs.csv").exists() or (
            dataset_root / "ground_truth.json"
        ).exists()
    if dataset_id in {"poj104", "codexglue_clone"}:
        return (dataset_root / "huggingface" / "dataset_dict.json").exists()
    if dataset_id == "poolc_600k_python":
        return _build_benchmark_dataset_readiness(dataset_id, dataset_root).get(
            "runnable", False
        )
    if dataset_id in {"IR-Plag-Dataset", "conplag_classroom_java"}:
        return _build_benchmark_dataset_readiness(dataset_id, dataset_root).get(
            "runnable", False
        )
    return False


# ── Background benchmark job store ────────────────────────────────────────
BENCHMARK_JOBS: dict[str, dict[str, Any]] = {}
BENCHMARK_JOBS_LOCK = threading.Lock()


def _benchmark_job_set(job_id: str, updates: dict[str, Any]) -> None:
    """Thread-safe update of a benchmark job record."""
    with BENCHMARK_JOBS_LOCK:
        BENCHMARK_JOBS.setdefault(job_id, {}).update(updates)


def _run_benchmark_background(
    job_id: str,
    tool_ids: list[str],
    dataset: str,
    benchmark_type: str,
    preset_id: str,
    file_bytes: list[tuple],  # list of (filename, bytes)
) -> None:
    """Run the full benchmark in a background thread and store the result."""

    def _progress(msg: str) -> None:
        _benchmark_job_set(job_id, {})
        with BENCHMARK_JOBS_LOCK:
            BENCHMARK_JOBS[job_id].setdefault("progress", []).append(msg)

    try:
        _benchmark_job_set(job_id, {"status": "running", "progress": []})
        _progress(f"Starting benchmark with tools: {', '.join(tool_ids)}")

        selected_tools: list[str] = []
        for tool in tool_ids:
            tool_id = str(tool).strip().lower()
            if tool_id in REAL_BENCHMARK_TOOL_IDS and tool_id not in selected_tools:
                selected_tools.append(tool_id)
        tools = selected_tools or ["integritydesk"]

        job_dir = UPLOADS_DIR / f"bench_{job_id}"
        job_dir.mkdir(parents=True, exist_ok=True)

        normalized_protocol = _normalize_benchmark_protocol(benchmark_type)
        btype = normalized_protocol["benchmark_type"]
        protocol = normalized_protocol["protocol"]
        threshold_policy = normalized_protocol["threshold_policy"]
        optimization_objective = normalized_protocol["optimization_objective"]
        report_type = normalized_protocol["report_type"]

        if btype in {"pan_optimization", "regression_test"}:
            dataset_root = BENCHMARK_DATA_DIR / dataset if dataset else None
            has_labeled = bool(
                dataset
                and dataset != "custom"
                and dataset_root
                and _dataset_has_pair_ground_truth(dataset, dataset_root)
            )
            if not has_labeled:
                shutil.rmtree(job_dir, ignore_errors=True)
                _benchmark_job_set(
                    job_id,
                    {
                        "status": "error",
                        "error": (
                            "PAN metrics require labeled ground truth. Select a labeled "
                            "demo/synthetic original-vs-plagiarized dataset."
                        ),
                    },
                )
                return

        submissions: dict[str, str] = {}
        explicit_pairs: list[dict[str, Any]] = []
        pair_sampling_audit: dict[str, Any] = {}

        if dataset and dataset != "custom":
            _progress(f"Loading dataset: {dataset}")
            submissions, explicit_pairs = _load_pair_labeled_benchmark_dataset(
                dataset, job_dir
            )
            if explicit_pairs:
                explicit_pairs, pair_sampling_audit = _select_reliable_explicit_pairs(
                    dataset, explicit_pairs
                )
                selected_files = {str(p.get("file_a", "")) for p in explicit_pairs} | {
                    str(p.get("file_b", "")) for p in explicit_pairs
                }
                submissions = {
                    fn: content
                    for fn, content in submissions.items()
                    if fn in selected_files
                }
            if not submissions:
                submissions = _load_benchmark_dataset(dataset, job_dir)
        else:
            _progress(f"Processing {len(file_bytes)} uploaded files")
            for fname, fbytes in file_bytes:
                safe = PathLib(fname).name
                target = job_dir / safe
                target.write_bytes(fbytes)
                try:
                    submissions[safe] = fbytes.decode("utf-8", errors="replace")
                except Exception:
                    logger.debug("Failed to decode submission", exc_info=True)

        _progress(f"Loaded {len(submissions)} submissions")

        if len(submissions) < 2:
            shutil.rmtree(job_dir, ignore_errors=True)
            _benchmark_job_set(
                job_id,
                {"status": "error", "error": "At least 2 code files required"},
            )
            return

        if explicit_pairs:
            all_pairs = [
                (str(p["file_a"]), str(p["file_b"]))
                for p in explicit_pairs
                if p.get("file_a") in submissions and p.get("file_b") in submissions
            ]
        else:
            file_list = list(submissions.keys())
            all_pairs = [
                (file_list[i], file_list[j])
                for i in range(len(file_list))
                for j in range(i + 1, len(file_list))
            ]
        _progress(f"Generated {len(all_pairs)} comparison pairs")

        tool_results: dict[str, Any] = {}
        tool_timings: dict[str, float] = {}

        if "integritydesk" in tools:
            _progress("Running IntegrityDesk engine…")
            t0 = time.perf_counter()
            try:
                # The shared guard restores EMBEDDING_RUNTIME even when the run
                # fails. This copy restored it only on success, so one failed
                # benchmark on a CPU host left embeddings off (embedding = 0.0)
                # for every later analysis until the server restarted.
                with benchmark_router._embedding_runtime_guard(settings.EMBEDDING_RUNTIME):
                    service = BatchDetectionService(threshold=0.3)
                    if explicit_pairs:
                        results = service.compare_pairs(submissions, explicit_pairs)
                    else:
                        results = service.compare_all_pairs(submissions)
                tool_results["integritydesk"] = {
                    "pairs": [
                        {
                            "file_a": r.file_a,
                            "file_b": r.file_b,
                            "score": round(r.score, 3),
                            "features": {k: round(v, 3) for k, v in r.features.items()},
                            "contributions": {
                                k: round(v, 3) for k, v in r.contributions.items()
                            },
                        }
                        for r in results
                    ]
                }
                _progress(f"IntegrityDesk: {len(results)} pairs analysed")
            except Exception as exc:
                logger.exception("IntegrityDesk benchmark failed in background job")
                tool_results["integritydesk"] = {"error": str(exc)}
                _progress(f"IntegrityDesk error: {exc}")
            finally:
                tool_timings["integritydesk"] = time.perf_counter() - t0

        from src.backend.benchmark.runners.external_tool_runner import (
            ExternalToolRunner,
        )

        ext_runner = ExternalToolRunner(
            moss_user_id=_get_setting_secret("moss_user_id")
        )
        for tool in tools:
            if tool == "integritydesk":
                continue
            _progress(f"Running {tool}…")
            t0 = time.perf_counter()
            try:
                score_data = ext_runner.run_tool(tool, submissions, all_pairs)
                tool_results[tool] = (
                    score_data if score_data else {"error": f"{tool} not available"}
                )
            except Exception as exc:
                logger.exception("%s benchmark failed in background job", tool)
                tool_results[tool] = {"error": str(exc)}
                _progress(f"{tool} error: {exc}")
            finally:
                tool_timings[tool] = time.perf_counter() - t0

        explicit_pair_labels = {
            frozenset((str(p.get("file_a", "")), str(p.get("file_b", "")))): int(
                p.get("label", 0)
            )
            for p in explicit_pairs
        }
        pair_results = []
        for fa, fb in all_pairs:
            entry: dict[str, Any] = {
                "file_a": fa,
                "file_b": fb,
                "label": f"{PathLib(fa).stem} vs {PathLib(fb).stem}",
                "tool_results": [],
            }
            lk = frozenset((fa, fb))
            if lk in explicit_pair_labels:
                entry["ground_truth_label"] = explicit_pair_labels[lk]
            for tn, td in tool_results.items():
                if "pairs" in td:
                    for p in td["pairs"]:
                        if (p["file_a"] == fa and p["file_b"] == fb) or (
                            p["file_a"] == fb and p["file_b"] == fa
                        ):
                            entry["tool_results"].append(
                                {
                                    "tool": tn,
                                    "score": p["score"],
                                    "features": p.get("features", {}),
                                    "contributions": p.get("contributions", {}),
                                }
                            )
            pair_results.append(entry)

        ground_truth_labels = _get_ground_truth_labels(dataset, pair_results)
        evaluation_results: dict[str, Any] = {}
        if ground_truth_labels:
            for tn, td in tool_results.items():
                if "pairs" not in td:
                    continue
                scores, labels = [], []
                for entry in pair_results:
                    fa, fb = entry["file_a"], entry["file_b"]
                    for tr in entry["tool_results"]:
                        if tr["tool"] == tn:
                            scores.append(tr["score"])
                            idx = next(
                                (
                                    i
                                    for i, p in enumerate(pair_results)
                                    if p["file_a"] == fa and p["file_b"] == fb
                                ),
                                -1,
                            )
                            if 0 <= idx < len(ground_truth_labels):
                                labels.append(ground_truth_labels[idx])
                            break
                if scores and labels:
                    metrics = _compute_evaluation_metrics(
                        scores,
                        labels,
                        tn,
                        dataset or "custom",
                        tool_timings.get(tn, 0.0),
                        _compute_engine_contribution(td.get("pairs", [])),
                        threshold_strategy=(
                            "fixed_threshold"
                            if btype == "regression_test"
                            else "calibration_holdout"
                        ),
                    )
                    evaluation_results[tn] = metrics

        id_avg = sum(
            p["score"] for p in tool_results.get("integritydesk", {}).get("pairs", [])
        ) / max(1, len(tool_results.get("integritydesk", {}).get("pairs", [])))
        comp_scores = [
            p["score"]
            for t, d in tool_results.items()
            if t != "integritydesk" and "pairs" in d
            for p in d["pairs"]
        ]
        comp_avg = sum(comp_scores) / len(comp_scores) if comp_scores else 0
        benchmark_quality = (
            _build_benchmark_quality_certificate(BENCHMARK_DATA_DIR / dataset)
            if dataset and dataset != "custom"
            else None
        )

        shutil.rmtree(job_dir, ignore_errors=True)

        response: dict[str, Any] = {
            "job_id": job_id,
            "preset_id": preset_id,
            "preset_name": next(
                (
                    preset["name"]
                    for preset in BENCHMARK_WORKFLOW_PRESETS
                    if preset["id"] == preset_id
                ),
                "",
            ),
            "requested_tools": tools,
            "tool_scores": {
                k: {
                    "pairs": len(v.get("pairs", [])),
                    "error": v.get("error"),
                    "score_source": (
                        "built_in_integritydesk"
                        if k == "integritydesk"
                        else ("real_cli" if "error" not in v else "unavailable")
                    ),
                    "runtime_seconds": round(tool_timings.get(k, 0.0), 4),
                    "avg_runtime_seconds": round(
                        tool_timings.get(k, 0.0) / max(1, len(v.get("pairs", []))), 6
                    ),
                }
                for k, v in tool_results.items()
            },
            "pair_results": pair_results,
            "summary": {
                "pairs_tested": len(pair_results),
                "tools_compared": len(
                    [t for t in tool_results if "error" not in tool_results[t]]
                ),
                "accuracy": {
                    "integritydesk": round(id_avg, 4),
                    "best_competitor": round(comp_avg, 4),
                },
                "accuracy_basis": "mean_similarity_score_not_classification_accuracy",
                "score_summary": {
                    "integritydesk_mean_similarity": round(id_avg, 4),
                    "competitor_mean_similarity": round(comp_avg, 4),
                },
                "dataset_name": dataset or "custom",
                "dataset_size": len(submissions),
                "positive_pairs": int(
                    sum(1 for label in ground_truth_labels if label >= 2)
                ),
                "negative_pairs": int(
                    sum(1 for label in ground_truth_labels if label < 2)
                ),
                "optimization_trials": 17,
                "cross_validation_folds": 1,
                "optimization_method": "Threshold sweep over 17 cutoffs, maximising F1",
            },
            "benchmark_type": btype,
            "protocol": protocol,
            "threshold_policy": threshold_policy,
            "optimization_objective": optimization_objective,
            "report_type": report_type,
            "benchmark_goal": (
                "admin_pan_optimization"
                if btype == "pan_optimization"
                else (
                    "locked_regression_test"
                    if btype == "regression_test"
                    else "professor_tool_comparison"
                )
            ),
            "has_ground_truth": bool(ground_truth_labels),
        }
        if pair_sampling_audit:
            response["pair_sampling_audit"] = pair_sampling_audit
        if benchmark_quality:
            response["benchmark_quality"] = benchmark_quality
        if evaluation_results:
            response["evaluation"] = evaluation_results
            response["ground_truth_basis"] = _get_ground_truth_basis(dataset)
            response["benchmark_trust"] = (
                evaluation_results.get("integritydesk")
                or next(iter(evaluation_results.values()), {})
            ).get("benchmark_trust", {})
            if btype == "regression_test":
                response["quality_gates"] = _build_regression_quality_gates(
                    evaluation_results.get("integritydesk") or {}
                )

        response = _persist_benchmark_response(response)
        _progress("✓ Benchmark complete")
        _benchmark_job_set(job_id, {"status": "done", "result": response})

    except Exception as exc:
        logger.exception("Background benchmark job %s failed", job_id)
        _benchmark_job_set(job_id, {"status": "error", "error": str(exc)})


def _get_ground_truth_labels(
    dataset: str, pair_results: list[dict[str, Any]]
) -> list[int]:
    """Get ground truth labels for built-in datasets.

    Labels: 0=unrelated, 1=weak, 2=semantic clone, 3=exact clone
    For binary classification: clone if label >= 2
    """
    if not pair_results:
        return []

    explicit_labels = [
        int(pair["ground_truth_label"])
        for pair in pair_results
        if "ground_truth_label" in pair
    ]
    if len(explicit_labels) == len(pair_results) and explicit_labels:
        return explicit_labels

    inferred = _infer_filename_ground_truth_labels(dataset, pair_results)
    if inferred:
        return inferred

    if dataset == "basic-clone":
        # 5 pairs: identical(3), renamed(3), reordered(2), similar(2), unrelated(0)
        return [3, 3, 2, 2, 0]
    elif dataset == "obfuscation":
        # 3 pairs: rename(2), reorder(2), comments(3)
        return [2, 2, 3]
    elif dataset == "multi-file":
        # 3 pairs: direct copy(3), similar(2), different(0)
        return [3, 2, 0]
    elif dataset == "java-clone":
        # 2 pairs: identical(3), renamed(2)
        return [3, 2]
    elif dataset == "poj104":
        # Would need actual labels from dataset
        return []
    elif dataset == "codesearchnet":
        return []
    return []


REGRESSION_QUALITY_GATE_THRESHOLDS: dict[str, dict[str, Any]] = {
    "precision": {
        "label": "Precision",
        "min": 0.90,
        "direction": "min",
        "reason": "Clean pairs should rarely be flagged.",
    },
    "recall": {
        "label": "Recall",
        "min": 0.75,
        "direction": "min",
        "reason": "Known plagiarism should remain discoverable.",
    },
    "f1_score": {
        "label": "F1 Score",
        "min": 0.80,
        "direction": "min",
        "reason": "Precision and recall should stay balanced.",
    },
    "false_positive_rate": {
        "label": "False Positive Rate",
        "max": 0.05,
        "direction": "max",
        "reason": "False accusations must stay rare.",
    },
}

BENCHMARK_TRUST_THRESHOLDS: dict[str, int] = {
    "strong_holdout_pairs": 40,
    "strong_holdout_pairs_per_class": 10,
    "moderate_holdout_pairs": 12,
    "moderate_holdout_pairs_per_class": 3,
    "strong_locked_pairs": 100,
    "strong_locked_pairs_per_class": 20,
    "moderate_locked_pairs": 30,
    "moderate_locked_pairs_per_class": 5,
}


def _normalize_benchmark_protocol(benchmark_type: str) -> dict[str, str]:
    """Normalize legacy benchmark types into clearer product protocol metadata."""
    benchmark_type_aliases = {
        "development": "pan_optimization",
        "development_evaluation": "pan_optimization",
        "calibration": "pan_optimization",
        "pan_optimization": "pan_optimization",
        "release": "regression_test",
        "release_check": "regression_test",
        "regression": "regression_test",
        "regression_test": "regression_test",
        "comparison": "tool_comparison",
        "tool_comparison": "tool_comparison",
    }
    normalized_benchmark_type = benchmark_type_aliases.get(
        benchmark_type, "tool_comparison"
    )

    if normalized_benchmark_type == "pan_optimization":
        return {
            "benchmark_type": normalized_benchmark_type,
            "protocol": "development_evaluation",
            "threshold_policy": "optimize_on_calibration",
            "optimization_objective": "f1",
            "report_type": "development_evaluation_report",
        }

    if normalized_benchmark_type == "regression_test":
        return {
            "benchmark_type": normalized_benchmark_type,
            "protocol": "release_check",
            "threshold_policy": "locked_threshold",
            "optimization_objective": "fixed_threshold_guard",
            "report_type": "release_check_report",
        }

    return {
        "benchmark_type": "tool_comparison",
        "protocol": "tool_comparison",
        "threshold_policy": "per_tool_scores",
        "optimization_objective": "comparative_analysis",
        "report_type": "tool_comparison_report",
    }


def _build_regression_quality_gates(metrics: dict[str, Any]) -> dict[str, Any]:
    """Build pass/fail gates for fixed-threshold benchmark regression runs."""
    if not metrics or metrics.get("error"):
        return {
            "passed": False,
            "gates": [],
            "summary": "No IntegrityDesk metrics available.",
        }

    gates = []
    for metric_key, config in REGRESSION_QUALITY_GATE_THRESHOLDS.items():
        value = _coerce_float(metrics.get(metric_key))
        direction = str(config["direction"])
        threshold = _coerce_float(
            config.get("min") if direction == "min" else config.get("max")
        )
        passed = value >= threshold if direction == "min" else value <= threshold
        gates.append(
            {
                "metric": metric_key,
                "label": config["label"],
                "value": round(value, 4),
                "threshold": round(threshold, 4),
                "direction": direction,
                "passed": passed,
                "reason": config["reason"],
            }
        )

    passed_count = sum(1 for gate in gates if gate["passed"])
    diagnosis = _diagnose_regression_gate_failure(metrics, gates)
    summary = f"{passed_count}/{len(gates)} quality gates passed."
    return {
        "passed": passed_count == len(gates),
        "passed_count": passed_count,
        "total_count": len(gates),
        "gates": gates,
        "summary": summary,
        "diagnosis": diagnosis,
    }


def _diagnose_regression_gate_failure(
    metrics: dict[str, Any], gates: list[dict[str, Any]]
) -> dict[str, Any]:
    """Explain the highest-impact reason a fixed-threshold release gate failed."""
    failed_metrics = {gate["metric"] for gate in gates if not gate.get("passed")}
    if not failed_metrics:
        return {}

    confusion = metrics.get("confusion_matrix") or {}
    diagnostics = metrics.get("score_diagnostics") or {}
    recall = _coerce_float(metrics.get("recall"))
    precision = _coerce_float(metrics.get("precision"))
    false_positive_rate = _coerce_float(metrics.get("false_positive_rate"))
    threshold = _coerce_float(metrics.get("fixed_threshold"))
    threshold_source = str(metrics.get("fixed_threshold_source") or "locked threshold")

    if (
        "recall" in failed_metrics
        and precision >= REGRESSION_QUALITY_GATE_THRESHOLDS["precision"]["min"]
        and false_positive_rate
        <= REGRESSION_QUALITY_GATE_THRESHOLDS["false_positive_rate"]["max"]
    ):
        return {
            "mode": "detector_recall_failure",
            "summary": (
                "IntegrityDesk is too conservative at the locked threshold; "
                "known plagiarism is not being surfaced."
            ),
            "detail": (
                f"At threshold {threshold:.2f} from {threshold_source}, the detector found "
                f"{int(confusion.get('tp', 0))} positive pairs and missed "
                f"{int(confusion.get('fn', 0))}. Precision is protected, but recall is "
                f"{recall:.1%}."
            ),
            "next_step": (
                "Fix score separation or candidate scoring before changing the release gate."
            ),
            "score_overlap_warning": bool(diagnostics.get("score_overlap_warning")),
        }

    if "precision" in failed_metrics or "false_positive_rate" in failed_metrics:
        return {
            "mode": "false_positive_failure",
            "summary": "IntegrityDesk is flagging too many clean pairs.",
            "detail": (
                f"False positive rate is {false_positive_rate:.1%}; inspect high-scoring "
                "negative pairs before lowering thresholds or increasing recall."
            ),
            "next_step": "Tighten guardrails or reduce over-dominant engine signals.",
            "score_overlap_warning": bool(diagnostics.get("score_overlap_warning")),
        }

    return {
        "mode": "balanced_quality_failure",
        "summary": "IntegrityDesk missed the fixed-threshold release target.",
        "detail": "Review failed gates and score diagnostics before changing thresholds.",
        "next_step": "Rerun after detector scoring changes, not after weakening gates.",
        "score_overlap_warning": bool(diagnostics.get("score_overlap_warning")),
    }


def _get_ground_truth_basis(dataset: str) -> str:
    """Describe how benchmark ground truth was derived."""
    if dataset and (
        dataset.startswith(("demo_", "synthetic"))
        or dataset == "clough_stevenson_style"
        or dataset in {"synthetic_small", "synthetic_medium", "synthetic_java"}
    ):
        if dataset == "clough_stevenson_style":
            return "controlled_original_plagiarized_and_hard_negative_pairs"
        return "filename_original_plagiarized_pairs"
    return "built_in_dataset_labels"


def _infer_filename_ground_truth_labels(
    dataset: str, pair_results: list[dict[str, Any]]
) -> list[int]:
    """Infer pair labels from original/plagiarized filename conventions."""
    if not dataset or not (
        dataset.startswith(("demo_", "synthetic"))
        or dataset in {"synthetic_small", "synthetic_medium", "synthetic_java"}
    ):
        return []

    labels = []
    saw_positive = False
    for pair in pair_results:
        label = (
            3
            if _is_original_plagiarized_match(
                pair.get("file_a", ""), pair.get("file_b", "")
            )
            else 0
        )
        saw_positive = saw_positive or label >= 2
        labels.append(label)

    return labels if saw_positive else []


def _is_original_plagiarized_match(file_a: str, file_b: str) -> bool:
    """Return true when filenames represent the same original/plagiarized item."""
    base_a, role_a = _ground_truth_filename_parts(file_a)
    base_b, role_b = _ground_truth_filename_parts(file_b)
    return bool(
        base_a and base_a == base_b and {role_a, role_b} == {"original", "plagiarized"}
    )


def _ground_truth_filename_parts(filename: str) -> tuple[str, str]:
    """Extract a stable pair id and role from known benchmark filename patterns."""
    stem = PathLib(filename).stem
    stem = stem.split("__")[-1]

    if stem.endswith("_plagiarized"):
        return stem.removesuffix("_plagiarized"), "plagiarized"
    if stem.startswith("plagiarized_"):
        return stem.removeprefix("plagiarized_"), "plagiarized"
    if stem.startswith("original_"):
        return stem.removeprefix("original_"), "original"
    return stem, "original"


def _benchmark_fixed_threshold() -> tuple[float, str]:
    """Return the locked IntegrityDesk threshold used by regression benchmarks."""
    try:
        from src.backend.engines.scoring.fusion_engine import load_engine_config

        config = load_engine_config()
        decision = config.get("decision", {}) if isinstance(config, dict) else {}
        if "default_threshold" in decision:
            return _coerce_float(decision.get("default_threshold"), 0.82), (
                "engine_weights.decision.default_threshold"
            )
    except Exception:
        logger.exception("Failed to read benchmark fixed threshold from engine config")

    return _coerce_float(settings.DEFAULT_THRESHOLD, 0.82), "settings.DEFAULT_THRESHOLD"


def _compute_evaluation_metrics(
    scores: list[float],
    labels: list[int],
    tool_name: str,
    dataset_name: str,
    runtime_seconds: float = 0.0,
    engine_contribution: dict[str, float] | None = None,
    threshold_strategy: str = "calibration_holdout",
) -> dict[str, Any]:
    """Compute PAN-aligned evaluation metrics for labeled benchmark pairs.

    The interactive benchmark endpoint currently receives pair-level labels
    rather than PAN character-span annotations. Precision, recall, and F1 use
    the same binary clone decision semantics; granularity is therefore fixed to
    one detection per detected true pair. Full fragment-level granularity is
    handled by src.backend.evaluation.pan_metrics when span annotations exist.
    """
    if len(scores) != len(labels) or len(scores) == 0:
        return {"error": "Invalid scores/labels"}

    # Binary labels: >= 2 is a clone
    binary_labels = [1 if label >= 2 else 0 for label in labels]
    scores_arr = np.array(scores)
    labels_arr = np.array(binary_labels)

    fixed_threshold, fixed_threshold_source = _benchmark_fixed_threshold()
    normalized_threshold_strategy = (
        "fixed_threshold"
        if threshold_strategy == "fixed_threshold"
        else "calibration_holdout"
    )
    best_threshold = fixed_threshold
    all_indices = list(range(len(binary_labels)))

    if normalized_threshold_strategy == "fixed_threshold":
        split_protocol = _build_locked_full_sample_protocol(binary_labels)
        threshold_indices = all_indices
        evaluation_indices = all_indices
    else:
        split_protocol = _build_stratified_calibration_holdout_split(binary_labels)
        threshold_indices = split_protocol["calibration_indices"]
        evaluation_indices = split_protocol["holdout_indices"]

    threshold_scores_arr = scores_arr[threshold_indices]
    threshold_labels_arr = labels_arr[threshold_indices]
    evaluation_scores_arr = scores_arr[evaluation_indices]
    evaluation_labels_arr = labels_arr[evaluation_indices]

    if normalized_threshold_strategy == "calibration_holdout":
        # Find the PAN/PlagDet operating point on the calibration slice only.
        # Held-out metrics below are the trustworthy headline when a holdout exists.
        best_candidate_key = None
        # Use unique observed scores as threshold candidates for more precise optimization
        unique_calibration_scores = sorted(np.unique(threshold_scores_arr))
        sweep_thresholds = sorted(
            {
                round(float(threshold), 6)
                for threshold in np.concatenate(
                    [
                        [0.0],  # boundary: predict all positive
                        unique_calibration_scores,  # unique observed scores
                        [1.0],  # boundary: predict all negative
                    ]
                )
            }
        )

        for threshold in sweep_thresholds:
            candidate = _binary_metrics_at_threshold(
                threshold_scores_arr, threshold_labels_arr, threshold
            )
            precision = float(candidate["precision"])
            fpr = float(candidate["false_positive_rate"])
            f1_score = float(candidate["f1_score"])

            # Apply constraints to prevent degenerate solutions:
            # - Minimum precision of 0.1 (not all-positive)
            # - Maximum FPR of 0.5 (not too noisy)
            # - F1 score must be reasonable (> 0)
            if precision >= 0.1 and fpr <= 0.5 and f1_score > 0.0:
                candidate_key = (
                    f1_score,
                    precision,
                    -fpr,
                    float(candidate["recall"]),
                    -float(threshold),
                )
                if best_candidate_key is None or candidate_key > best_candidate_key:
                    best_threshold = threshold
                    best_candidate_key = candidate_key

    # Compute ROC-AUC and PR-AUC
    try:
        from sklearn.metrics import (
            average_precision_score,
            confusion_matrix,  # noqa: F401
            f1_score,
            precision_score,  # noqa: F401
            recall_score,  # noqa: F401
            roc_auc_score,
        )

        if len(np.unique(labels_arr)) > 1:
            roc_auc = roc_auc_score(labels_arr, scores_arr)
            pr_auc = average_precision_score(labels_arr, scores_arr)
        else:
            roc_auc = 0.0
            pr_auc = 0.0
    except ImportError:
        # Fallback computation
        roc_auc = _compute_auc_fallback(scores_arr, labels_arr, "roc")
        pr_auc = _compute_auc_fallback(scores_arr, labels_arr, "pr")

    optimized_metrics = _binary_metrics_at_threshold(
        threshold_scores_arr, threshold_labels_arr, best_threshold
    )
    holdout_metrics = _binary_metrics_at_threshold(
        evaluation_scores_arr, evaluation_labels_arr, best_threshold
    )
    headline_scores_arr = evaluation_scores_arr
    headline_labels_arr = evaluation_labels_arr
    headline_basis = (
        "locked_full_sample_evaluation"
        if normalized_threshold_strategy == "fixed_threshold"
        else "held_out_evaluation"
    )
    headline_metrics = holdout_metrics
    precision = float(headline_metrics["precision"])
    recall = float(headline_metrics["recall"])
    f1_score = float(headline_metrics["f1_score"])
    best_cm = headline_metrics["confusion_matrix"]
    granularity = 1.0
    plagdet = f1_score / math.log2(1 + granularity)
    evaluation_scores = [float(score) for score in headline_scores_arr.tolist()]
    evaluation_binary_labels = [int(label) for label in headline_labels_arr.tolist()]
    top_10_retrieval = _compute_top_k_precision(
        evaluation_scores, evaluation_binary_labels, k=10
    )
    top_20_retrieval = _compute_top_k_precision(
        evaluation_scores, evaluation_binary_labels, k=20
    )
    top_10_recall = _compute_top_k_recall(
        evaluation_scores, evaluation_binary_labels, k=10
    )
    top_20_recall = _compute_top_k_recall(
        evaluation_scores, evaluation_binary_labels, k=20
    )
    avg_runtime_seconds = runtime_seconds / max(1, len(scores))
    false_positive_rate = float(headline_metrics["false_positive_rate"])
    fixed_threshold_metrics = _binary_metrics_at_threshold(
        evaluation_scores_arr, evaluation_labels_arr, fixed_threshold
    )
    confidence_intervals = _classification_confidence_intervals(
        evaluation_scores, evaluation_binary_labels, float(best_threshold)
    )
    score_diagnostics = _build_score_diagnostics(scores_arr, labels_arr)
    calibration_curve = _build_threshold_calibration_points(
        scores_arr, labels_arr, [fixed_threshold, float(best_threshold), 0.5, 0.75, 0.9]
    )
    metric_assumptions = {
        "span_level_scoring": False,
        "character_offsets": False,
        "line_number_conversion": "not_used_for_pair_level_benchmark",
        "granularity_handling": "pair_level_single_detection_per_true_pair",
        "weight_tuning_protocol": (
            "Regression uses a fixed threshold. Calibration selects a threshold on "
            "the calibration slice and reports headline metrics on the held-out slice."
        ),
        "ranking_objective": (
            "Use PR-AUC, PlagDet, precision@20, and top-k recall to tune ranking; "
            "do not optimize average similarity."
        ),
        "external_score_calibration": (
            "External tools are evaluated independently; normalize or calibrate "
            "scores before combining them into fusion weights."
        ),
    }
    benchmark_trust = _build_benchmark_trust_assessment(
        split_protocol=split_protocol,
        confidence_intervals=confidence_intervals,
        score_diagnostics=score_diagnostics,
        threshold_strategy=normalized_threshold_strategy,
        headline_basis=headline_basis,
        binary_labels=binary_labels,
    )
    metric_integrity = _build_metric_integrity_summary(
        scores=scores,
        labels=labels,
        binary_labels=binary_labels,
        best_threshold=float(best_threshold),
        fixed_threshold=fixed_threshold,
        optimized_metrics=optimized_metrics,
        heldout_metrics=holdout_metrics,
        fixed_threshold_metrics=fixed_threshold_metrics,
        split_protocol=split_protocol,
        confidence_intervals=confidence_intervals,
        score_diagnostics=score_diagnostics,
        benchmark_trust=benchmark_trust,
    )
    calibration_report = _build_calibration_report(float(best_threshold), "benchmark")
    tuning_recommendations = _build_engine_tuning_recommendations(
        tool_name=tool_name,
        precision=precision,
        recall=recall,
        f1_score=f1_score,
        false_positive_rate=false_positive_rate,
        auc_pr=float(pr_auc),
        best_threshold=float(best_threshold),
        fixed_threshold=fixed_threshold,
        engine_contribution=engine_contribution or {},
        confusion_matrix=best_cm,
        score_diagnostics=score_diagnostics,
    )

    return {
        "tool": tool_name,
        "dataset": dataset_name,
        "n_pairs": len(scores),
        "n_positives": int(sum(binary_labels)),
        "n_negatives": int(len(binary_labels) - sum(binary_labels)),
        "best_threshold": round(best_threshold, 2),
        "best_threshold_exact": round(float(best_threshold), 6),
        "threshold_strategy": normalized_threshold_strategy,
        "fixed_threshold": fixed_threshold,
        "fixed_threshold_source": fixed_threshold_source,
        "fixed_threshold_metrics": fixed_threshold_metrics,
        "calibration_metrics": optimized_metrics,
        "holdout_metrics": holdout_metrics,
        "headline_metric_basis": headline_basis,
        "benchmark_trust": benchmark_trust,
        "split_protocol": split_protocol,
        "confidence_intervals": confidence_intervals,
        "best_f1": round(f1_score, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1_score": round(f1_score, 4),
        "granularity": round(granularity, 4),
        "plagdet": round(plagdet, 4),
        "plagdet_percent": round(plagdet * 100, 2),
        "top_10_retrieval": round(top_10_retrieval, 4),
        "top_20_retrieval": round(top_20_retrieval, 4),
        "top_10_recall": round(top_10_recall, 4),
        "top_20_recall": round(top_20_recall, 4),
        "false_positive_rate": round(false_positive_rate, 4),
        "auc_pr": round(pr_auc, 4),
        "engine_contribution": engine_contribution or {},
        "ai_generated_recall": None,
        "runtime_seconds": round(runtime_seconds, 4),
        "avg_runtime_seconds": round(avg_runtime_seconds, 6),
        "roc_auc": round(roc_auc, 4),
        "pr_auc": round(pr_auc, 4),
        "confusion_matrix": best_cm,
        "score_diagnostics": score_diagnostics,
        "calibration_curve": calibration_curve,
        "calibration_report": calibration_report,
        "tuning_recommendations": tuning_recommendations,
        "metric_integrity": metric_integrity,
        "metric_assumptions": metric_assumptions,
        "pan_metrics": {
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1_score": round(f1_score, 4),
            "granularity": round(granularity, 4),
            "plagdet": round(plagdet, 4),
            "top_10_retrieval": round(top_10_retrieval, 4),
            "top_20_retrieval": round(top_20_retrieval, 4),
            "top_10_recall": round(top_10_recall, 4),
            "top_20_recall": round(top_20_recall, 4),
            "false_positive_rate": round(false_positive_rate, 4),
            "auc_pr": round(pr_auc, 4),
            "engine_contribution": engine_contribution or {},
            "ai_generated_recall": None,
            "avg_runtime_seconds": round(avg_runtime_seconds, 6),
            "score_diagnostics": score_diagnostics,
        },
        "granularity_basis": "pair_level_single_detection",
    }


def _binary_metrics_at_threshold(
    scores_arr: np.ndarray, labels_arr: np.ndarray, threshold: float
) -> dict[str, Any]:
    """Compute binary confusion metrics at a concrete decision threshold."""
    preds = (scores_arr >= threshold).astype(int)

    # Use sklearn for metrics computation
    try:
        from sklearn.metrics import (
            confusion_matrix,
            f1_score,
            precision_score,
            recall_score,
        )

        cm = confusion_matrix(labels_arr, preds)
        tn, fp, fn, tp = cm.ravel()
        precision = precision_score(labels_arr, preds, zero_division=0)
        recall = recall_score(labels_arr, preds, zero_division=0)
        f1_score_val = f1_score(labels_arr, preds, zero_division=0)
        false_positive_rate = fp / (fp + tn) if (fp + tn) > 0 else 0.0
    except ImportError:
        # Fallback to manual computation
        tp = int(np.sum((preds == 1) & (labels_arr == 1)))
        fp = int(np.sum((preds == 1) & (labels_arr == 0)))
        tn = int(np.sum((preds == 0) & (labels_arr == 0)))
        fn = int(np.sum((preds == 0) & (labels_arr == 1)))
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1_score_val = (
            2 * precision * recall / (precision + recall)
            if (precision + recall)
            else 0.0
        )
        false_positive_rate = fp / (fp + tn) if (fp + tn) > 0 else 0.0

    return {
        "threshold": round(float(threshold), 6),
        "precision": round(float(precision), 4),
        "recall": round(float(recall), 4),
        "f1_score": round(float(f1_score_val), 4),
        "false_positive_rate": round(float(false_positive_rate), 4),
        "confusion_matrix": {
            "tp": int(tp),
            "fp": int(fp),
            "tn": int(tn),
            "fn": int(fn),
        },
    }


def _build_stratified_calibration_holdout_split(
    binary_labels: list[int],
) -> dict[str, Any]:
    """Create deterministic calibration and held-out indices with class balance."""
    positive_indices = [
        index for index, label in enumerate(binary_labels) if label == 1
    ]
    negative_indices = [
        index for index, label in enumerate(binary_labels) if label == 0
    ]
    can_holdout = len(positive_indices) >= 2 and len(negative_indices) >= 2

    if not can_holdout:
        all_indices = list(range(len(binary_labels)))
        return {
            "protocol": "resubstitution_fallback",
            "calibration_indices": all_indices,
            "holdout_indices": all_indices,
            "calibration_size": len(all_indices),
            "holdout_size": len(all_indices),
            "calibration_positive_pairs": len(positive_indices),
            "calibration_negative_pairs": len(negative_indices),
            "holdout_positive_pairs": len(positive_indices),
            "holdout_negative_pairs": len(negative_indices),
            "warning": (
                "Need at least two positive and two negative pairs for a held-out split."
            ),
        }

    calibration_indices: list[int] = []
    holdout_indices: list[int] = []
    for class_indices in (positive_indices, negative_indices):
        split_at = max(1, len(class_indices) // 2)
        calibration_indices.extend(class_indices[:split_at])
        holdout_indices.extend(class_indices[split_at:])

    calibration_indices = sorted(calibration_indices)
    holdout_indices = sorted(holdout_indices)
    calibration_labels = [binary_labels[index] for index in calibration_indices]
    holdout_labels = [binary_labels[index] for index in holdout_indices]

    return {
        "protocol": "deterministic_stratified_calibration_holdout",
        "calibration_indices": calibration_indices,
        "holdout_indices": holdout_indices,
        "calibration_size": len(calibration_indices),
        "holdout_size": len(holdout_indices),
        "calibration_positive_pairs": int(sum(calibration_labels)),
        "calibration_negative_pairs": int(
            len(calibration_labels) - sum(calibration_labels)
        ),
        "holdout_positive_pairs": int(sum(holdout_labels)),
        "holdout_negative_pairs": int(len(holdout_labels) - sum(holdout_labels)),
        "warning": "",
    }


def _build_locked_full_sample_protocol(binary_labels: list[int]) -> dict[str, Any]:
    """Describe a fixed-threshold evaluation over all labeled pairs."""
    positive_count = int(sum(binary_labels))
    negative_count = int(len(binary_labels) - positive_count)
    all_indices = list(range(len(binary_labels)))
    return {
        "protocol": "locked_full_sample_evaluation",
        "calibration_indices": all_indices,
        "holdout_indices": all_indices,
        "calibration_size": 0,
        "holdout_size": len(all_indices),
        "calibration_positive_pairs": 0,
        "calibration_negative_pairs": 0,
        "holdout_positive_pairs": positive_count,
        "holdout_negative_pairs": negative_count,
        "warning": (
            "Fixed-threshold regression used every labeled pair. No threshold "
            "was selected from this run."
        ),
    }


def _classification_confidence_intervals(
    scores: list[float], binary_labels: list[int], threshold: float
) -> dict[str, Any]:
    """Return reproducible bootstrap confidence intervals for held-out metrics."""
    if len(scores) < 2 or len(set(binary_labels)) < 2:
        return {
            "available": False,
            "reason": "Need at least two held-out pairs spanning both classes.",
        }

    try:
        from src.backend.evaluation.significance import bootstrap_confidence_interval

        intervals = bootstrap_confidence_interval(
            scores,
            binary_labels,
            threshold=threshold,
            ci_level=0.95,
            n_bootstrap=500,
            seed=42,
        )
    except Exception as exc:
        return {"available": False, "reason": str(exc)}

    return {"available": True, "method": "bootstrap_percentile", **intervals}


def _build_benchmark_trust_assessment(
    split_protocol: dict[str, Any],
    confidence_intervals: dict[str, Any],
    score_diagnostics: dict[str, Any],
    threshold_strategy: str,
    headline_basis: str,
    binary_labels: list[int],
) -> dict[str, Any]:
    """Grade whether benchmark metrics are suitable for internal decisions."""
    protocol = str(split_protocol.get("protocol", "unknown"))
    holdout_size = int(split_protocol.get("holdout_size") or 0)
    holdout_positive = int(split_protocol.get("holdout_positive_pairs") or 0)
    holdout_negative = int(split_protocol.get("holdout_negative_pairs") or 0)
    positive_count = int(sum(binary_labels))
    negative_count = int(len(binary_labels) - positive_count)
    reasons: list[str] = []
    blockers: list[str] = []

    if positive_count == 0 or negative_count == 0:
        blockers.append("Benchmark needs both positive and negative labeled pairs.")
    if score_diagnostics.get("label_conflict"):
        blockers.append(
            "Labeled negatives score at or above positives; inspect labels or fixtures."
        )

    confidence_available = bool(confidence_intervals.get("available"))
    if not confidence_available:
        reasons.append(
            "Confidence intervals are unavailable or too unstable for certification."
        )

    if protocol == "deterministic_stratified_calibration_holdout":
        if (
            holdout_size >= BENCHMARK_TRUST_THRESHOLDS["strong_holdout_pairs"]
            and holdout_positive
            >= BENCHMARK_TRUST_THRESHOLDS["strong_holdout_pairs_per_class"]
            and holdout_negative
            >= BENCHMARK_TRUST_THRESHOLDS["strong_holdout_pairs_per_class"]
            and confidence_available
            and not blockers
        ):
            grade = "strong"
            score = 90
        elif (
            holdout_size >= BENCHMARK_TRUST_THRESHOLDS["moderate_holdout_pairs"]
            and holdout_positive
            >= BENCHMARK_TRUST_THRESHOLDS["moderate_holdout_pairs_per_class"]
            and holdout_negative
            >= BENCHMARK_TRUST_THRESHOLDS["moderate_holdout_pairs_per_class"]
            and not blockers
        ):
            grade = "moderate"
            score = 70
        else:
            grade = "limited"
            score = 45
            reasons.append(
                "Held-out slice is small; use this run for direction, not final gates."
            )
    elif protocol == "locked_full_sample_evaluation":
        if (
            holdout_size >= BENCHMARK_TRUST_THRESHOLDS["strong_locked_pairs"]
            and holdout_positive
            >= BENCHMARK_TRUST_THRESHOLDS["strong_locked_pairs_per_class"]
            and holdout_negative
            >= BENCHMARK_TRUST_THRESHOLDS["strong_locked_pairs_per_class"]
            and confidence_available
            and not blockers
        ):
            grade = "strong"
            score = 85
        elif (
            holdout_size >= BENCHMARK_TRUST_THRESHOLDS["moderate_locked_pairs"]
            and holdout_positive
            >= BENCHMARK_TRUST_THRESHOLDS["moderate_locked_pairs_per_class"]
            and holdout_negative
            >= BENCHMARK_TRUST_THRESHOLDS["moderate_locked_pairs_per_class"]
            and not blockers
        ):
            grade = "moderate"
            score = 65
        else:
            grade = "limited"
            score = 40
            reasons.append(
                "Locked regression sample is small; add more labeled pairs before "
                "treating it as a release gate."
            )
    else:
        grade = "limited"
        score = 25
        reasons.append("No independent evaluation protocol was available.")

    if blockers:
        grade = "invalid"
        score = 0

    can_gate = (
        grade in {"strong", "moderate"} and threshold_strategy == "fixed_threshold"
    )
    if threshold_strategy != "fixed_threshold":
        reasons.append(
            "Threshold was calibrated in this run; use fixed-threshold regression "
            "for pass/fail gates."
        )

    return {
        "grade": grade,
        "score": score,
        "can_gate_internal_regression": can_gate,
        "headline_basis": headline_basis,
        "protocol": protocol,
        "sample_size": holdout_size,
        "positive_pairs": holdout_positive,
        "negative_pairs": holdout_negative,
        "confidence_intervals_available": confidence_available,
        "blockers": blockers,
        "warnings": reasons,
        "minimums": BENCHMARK_TRUST_THRESHOLDS,
    }


def _build_metric_integrity_summary(
    scores: list[float],
    labels: list[int],
    binary_labels: list[int],
    best_threshold: float,
    fixed_threshold: float,
    optimized_metrics: dict[str, Any],
    heldout_metrics: dict[str, Any],
    fixed_threshold_metrics: dict[str, Any],
    split_protocol: dict[str, Any],
    confidence_intervals: dict[str, Any],
    score_diagnostics: dict[str, Any],
    benchmark_trust: dict[str, Any],
) -> dict[str, Any]:
    """Describe benchmark metric trust boundaries and validation checks."""
    positive_count = int(sum(binary_labels))
    negative_count = int(len(binary_labels) - positive_count)
    warnings = []
    if positive_count == 0 or negative_count == 0:
        warnings.append("Metrics need both positive and negative labeled pairs.")
    if split_protocol.get("protocol") == "resubstitution_fallback":
        warnings.append(
            str(split_protocol.get("warning") or "No held-out split available.")
        )
    if split_protocol.get("protocol") == "locked_full_sample_evaluation":
        warnings.append(str(split_protocol.get("warning", "")))
    if score_diagnostics.get("label_conflict"):
        warnings.append(
            str(score_diagnostics.get("message", "Label conflict detected."))
        )
    warnings.extend(benchmark_trust.get("warnings", []))
    warnings.extend(benchmark_trust.get("blockers", []))

    return {
        "label_count_matches_score_count": len(scores) == len(labels),
        "positive_pairs": positive_count,
        "negative_pairs": negative_count,
        "optimized_threshold": round(float(best_threshold), 6),
        "fixed_threshold": round(float(fixed_threshold), 6),
        "calibration_confusion_matrix": optimized_metrics.get("confusion_matrix", {}),
        "heldout_confusion_matrix": heldout_metrics.get("confusion_matrix", {}),
        "fixed_threshold_confusion_matrix": fixed_threshold_metrics.get(
            "confusion_matrix", {}
        ),
        "calibration_f1": round(float(optimized_metrics.get("f1_score", 0.0)), 4),
        "heldout_f1": round(float(heldout_metrics.get("f1_score", 0.0)), 4),
        "fixed_threshold_f1": fixed_threshold_metrics.get("f1_score", 0.0),
        "calibration_bias_warning": (
            abs(best_threshold - fixed_threshold) > 1e-6
            or split_protocol.get("protocol") == "resubstitution_fallback"
        ),
        "split_protocol": split_protocol,
        "confidence_intervals": confidence_intervals,
        "benchmark_trust": benchmark_trust,
        "warnings": warnings,
    }


def _clamp_config_value(value: float, lower: float = 0.0, upper: float = 1.0) -> float:
    """Clamp a numeric config recommendation into a safe range."""
    return max(lower, min(upper, float(value)))


def _round_config_value(value: float) -> float:
    """Round config recommendations consistently for YAML patches."""
    return round(float(value), 4)


def _canonical_weight_key(engine_name: str) -> str:
    """Map runtime feature names back to engine_weights.yaml weight keys."""
    return {
        "fingerprint": "token",
        "semantic": "embedding",
        "codebert": "embedding",
        "gst": "ngram",
        "execution_cfg": "execution",
        "cfg": "graph",
    }.get(str(engine_name).strip().lower(), str(engine_name).strip().lower())


def _normalized_weight_patch(
    current_weights: dict[str, Any],
    adjustments: dict[str, float],
) -> dict[str, float]:
    """Apply relative weight deltas and return a normalized weight map."""
    patched = {
        str(key): max(0.0, float(value))
        for key, value in current_weights.items()
        if isinstance(value, (int, float))
    }
    for key, delta in adjustments.items():
        if key not in patched:
            continue
        patched[key] = max(0.0, patched[key] + float(delta))

    total = sum(patched.values())
    if total <= 0:
        return patched
    return {key: _round_config_value(value / total) for key, value in patched.items()}


def _add_config_change(
    changes: list[dict[str, Any]],
    path: str,
    current: Any,
    proposed: Any,
    reason: str,
    risk: str = "medium",
) -> None:
    """Append a config change when the proposed value differs from current."""
    if current == proposed:
        return
    changes.append(
        {
            "path": path,
            "current": current,
            "proposed": proposed,
            "reason": reason,
            "risk": risk,
        }
    )


def _manual_engine_tuning_options(
    weights: dict[str, Any],
    decision: dict[str, Any],
    precision_guard: dict[str, Any],
    ast_boost: dict[str, Any],
    deep_verify: dict[str, Any],
    tuning_mode: str,
    dominant_engine: str,
) -> list[dict[str, Any]]:
    """Expose editable config controls even when no automatic edit is available."""
    options: list[dict[str, Any]] = []

    def add_option(
        path: str,
        current: Any,
        proposed: Any,
        reason: str,
        risk: str = "manual",
    ) -> None:
        if current is None:
            return
        rounded_current = (
            _round_config_value(current) if isinstance(current, float) else current
        )
        rounded_proposed = (
            _round_config_value(proposed) if isinstance(proposed, float) else proposed
        )
        if rounded_current == rounded_proposed:
            return
        options.append(
            {
                "path": path,
                "current": rounded_current,
                "proposed": rounded_proposed,
                "reason": reason,
                "risk": risk,
                "manual": True,
            }
        )

    threshold = _coerce_float(decision.get("default_threshold"), 0.82)
    min_agreement = int(decision.get("minimum_engine_agreement", 3) or 3)
    min_concrete = int(precision_guard.get("minimum_concrete_engines", 3) or 3)
    semantic_cap = _coerce_float(precision_guard.get("semantic_only_cap"), 0.38)
    penalty_multiplier = _coerce_float(precision_guard.get("penalty_multiplier"), 0.8)
    ast_threshold = _coerce_float(ast_boost.get("threshold"), 0.86)
    ast_floor = _coerce_float(ast_boost.get("minimum_guaranteed_score"), 0.68)
    deep_agreement = int(deep_verify.get("minimum_agreeing_engines", 3) or 3)

    if tuning_mode == "recall_first":
        threshold_proposed = _clamp_config_value(threshold - 0.02, 0.05, 0.95)
        agreement_proposed = max(1, min_agreement - 1)
        concrete_proposed = max(1, min_concrete - 1)
        semantic_cap_proposed = _clamp_config_value(semantic_cap + 0.03, 0.0, 1.0)
        penalty_proposed = _clamp_config_value(penalty_multiplier + 0.03, 0.0, 1.0)
        ast_threshold_proposed = _clamp_config_value(ast_threshold - 0.02, 0.0, 1.0)
        ast_floor_proposed = _clamp_config_value(ast_floor + 0.02, 0.0, 1.0)
        deep_agreement_proposed = max(1, deep_agreement - 1)
        weight_adjustments = {"embedding": 0.03, "execution": 0.02, "graph": 0.02}
    else:
        threshold_proposed = _clamp_config_value(threshold + 0.02, 0.05, 0.95)
        agreement_proposed = min(10, min_agreement + 1)
        concrete_proposed = min(10, min_concrete + 1)
        semantic_cap_proposed = _clamp_config_value(semantic_cap - 0.03, 0.0, 1.0)
        penalty_proposed = _clamp_config_value(penalty_multiplier - 0.03, 0.0, 1.0)
        ast_threshold_proposed = _clamp_config_value(ast_threshold + 0.02, 0.0, 1.0)
        ast_floor_proposed = _clamp_config_value(ast_floor - 0.02, 0.0, 1.0)
        deep_agreement_proposed = min(10, deep_agreement + 1)
        weight_adjustments = {"token": 0.015, "winnowing": 0.015, "execution": 0.015}
        if dominant_engine in weights:
            weight_adjustments[dominant_engine] = (
                weight_adjustments.get(dominant_engine, 0.0) - 0.025
            )
        if "embedding" in weights:
            weight_adjustments["embedding"] = (
                weight_adjustments.get("embedding", 0.0) - 0.02
            )

    add_option(
        "decision.default_threshold",
        threshold,
        threshold_proposed,
        "Manual control for the final positive cutoff. Raise for precision; lower for recall.",
    )
    add_option(
        "decision.minimum_engine_agreement",
        min_agreement,
        agreement_proposed,
        "Manual control for how many independent engines must agree.",
    )
    add_option(
        "precision_guard.minimum_concrete_engines",
        min_concrete,
        concrete_proposed,
        "Manual control for concrete evidence required before trusting broad matches.",
    )
    add_option(
        "precision_guard.semantic_only_cap",
        semantic_cap,
        semantic_cap_proposed,
        "Manual cap for semantic-only matches.",
    )
    add_option(
        "precision_guard.penalty_multiplier",
        penalty_multiplier,
        penalty_proposed,
        "Manual penalty for weak-evidence pairs.",
    )
    add_option(
        "ast_boost.threshold",
        ast_threshold,
        ast_threshold_proposed,
        "Manual AST boost activation threshold.",
    )
    add_option(
        "ast_boost.minimum_guaranteed_score",
        ast_floor,
        ast_floor_proposed,
        "Manual AST-only guaranteed score floor.",
    )
    add_option(
        "deep_verify.minimum_agreeing_engines",
        deep_agreement,
        deep_agreement_proposed,
        "Manual agreement requirement for deep verification.",
    )

    proposed_weights = _normalized_weight_patch(weights, weight_adjustments)
    for key in sorted(weights):
        value = weights.get(key)
        if isinstance(value, (int, float)):
            add_option(
                f"weights.{key}",
                float(value),
                float(proposed_weights.get(key, value)),
                f"Manual control for the {key} contribution in the fusion score.",
            )

    return options


def _engine_weight_change_reason(
    key: str,
    current: float,
    proposed: float,
    dominant_engine: str,
    dominant_value: float,
    mode: str,
) -> str:
    """Explain why a specific engine weight is being moved."""
    direction = "increase" if proposed > current else "decrease"
    percent = f"{dominant_value:.0%}"

    if mode == "precision_first":
        if key == dominant_engine:
            return (
                f"Decrease {key} because it is the dominant contributor "
                f"({percent}) while false positives are high."
            )
        if key == "embedding":
            return (
                "Decrease embedding because semantic-only similarity can match broad "
                "intent without enough concrete code evidence."
            )
        if key in {"token", "winnowing", "ngram"}:
            return (
                f"{direction.title()} {key} so high-risk decisions rely more on "
                "lexical overlap that is easier to audit against false positives."
            )
        if key == "execution":
            return (
                "Increase execution because behavior agreement is independent "
                "evidence and helps confirm suspicious pairs."
            )
        if key == "ast":
            return (
                "Reduce AST influence when structure is dominating negatives; "
                "keep AST as evidence but require corroboration."
            )
    elif mode == "recall_first":
        if key in {"embedding", "execution", "graph"}:
            return (
                f"{direction.title()} {key} to recover renamed, reordered, or "
                "semantic clones that lexical engines may miss."
            )
        if key in {"token", "ngram", "winnowing"}:
            return (
                f"{direction.title()} {key} so lexical mismatch does not block "
                "obfuscated true positives from ranking high enough."
            )
    elif mode == "ranking":
        return (
            f"{direction.title()} {key} to improve pair ranking before the final "
            "decision threshold is applied."
        )

    return (
        f"{direction.title()} {key} based on this run's contributor balance; "
        "validate the moved scores on the next labeled rerun."
    )


def _build_engine_tuning_recommendations(
    tool_name: str,
    precision: float,
    recall: float,
    f1_score: float,
    false_positive_rate: float,
    auc_pr: float,
    best_threshold: float,
    fixed_threshold: float,
    engine_contribution: dict[str, float],
    confusion_matrix: dict[str, Any],
    score_diagnostics: dict[str, Any],
) -> dict[str, Any]:
    """Build concrete candidate edits for engine_weights.yaml after a benchmark.

    These are deliberately conservative recommendations. They are meant to make
    the next tuning run easy to execute, not to silently overwrite production
    calibration from a single benchmark.
    """
    if tool_name != "integritydesk":
        return {
            "available": False,
            "reason": "Engine tuning recommendations only apply to IntegrityDesk.",
        }

    try:
        from src.backend.engines.scoring.fusion_engine import load_engine_config

        config = load_engine_config()
    except Exception as exc:
        return {"available": False, "reason": f"Could not load engine config: {exc}"}

    weights = config.get("weights") or {}
    decision = config.get("decision") or {}
    precision_guard = config.get("precision_guard") or {}
    ast_boost = config.get("ast_boost") or {}
    deep_verify = config.get("deep_verify") or {}
    advanced = config.get("advanced") or {}

    precision_problem = precision < 0.85
    recall_problem = recall < 0.85
    fpr_problem = false_positive_rate > 0.05
    ranking_problem = auc_pr < 0.85
    separation_problem = bool(
        score_diagnostics.get("score_overlap_warning")
        or score_diagnostics.get("label_conflict")
    )
    previous_candidate_pending = bool(advanced.get("weights_need_validation"))
    changes: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    current_threshold = _coerce_float(
        decision.get("default_threshold"), _coerce_float(fixed_threshold, 0.82)
    )
    if precision_problem or fpr_problem:
        proposed_threshold = _clamp_config_value(
            max(current_threshold + 0.03, best_threshold, 0.82), 0.05, 0.95
        )
        _add_config_change(
            changes,
            "decision.default_threshold",
            _round_config_value(current_threshold),
            _round_config_value(proposed_threshold),
            "False positives are high; raise the final production decision threshold.",
        )
    elif recall_problem and not separation_problem:
        proposed_threshold = _clamp_config_value(
            min(current_threshold - 0.03, best_threshold), 0.05, 0.95
        )
        _add_config_change(
            changes,
            "decision.default_threshold",
            _round_config_value(current_threshold),
            _round_config_value(proposed_threshold),
            "Recall is low without a precision/FPR problem; lower the final threshold modestly.",
        )
    elif (
        abs(best_threshold - current_threshold) > 0.02
        and f1_score < 0.90
        and not separation_problem
    ):
        _add_config_change(
            changes,
            "decision.default_threshold",
            _round_config_value(current_threshold),
            _round_config_value(best_threshold),
            "Use the benchmark-calibrated threshold as the next validation candidate.",
            risk="low",
        )

    if precision_problem or fpr_problem:
        current_min_agreement = int(decision.get("minimum_engine_agreement", 3) or 3)
        _add_config_change(
            changes,
            "decision.minimum_engine_agreement",
            current_min_agreement,
            min(5, max(3, current_min_agreement + 1)),
            "Require more independent evidence before a pair becomes a positive decision.",
        )
        current_concrete = int(precision_guard.get("minimum_concrete_engines", 3) or 3)
        _add_config_change(
            changes,
            "precision_guard.minimum_concrete_engines",
            current_concrete,
            min(5, max(3, current_concrete + 1)),
            "False positives need stronger token/AST/execution corroboration.",
        )
        current_semantic_cap = _coerce_float(
            precision_guard.get("semantic_only_cap"), 0.38
        )
        _add_config_change(
            changes,
            "precision_guard.semantic_only_cap",
            _round_config_value(current_semantic_cap),
            _round_config_value(max(0.25, current_semantic_cap - 0.05)),
            "Reduce broad semantic-only matches until negatives are cleaner.",
        )
        current_penalty = _coerce_float(precision_guard.get("penalty_multiplier"), 0.8)
        _add_config_change(
            changes,
            "precision_guard.penalty_multiplier",
            _round_config_value(current_penalty),
            _round_config_value(max(0.55, current_penalty - 0.05)),
            "Make weak-evidence pairs lose more score when guardrails fail.",
        )

    contributions = {
        _canonical_weight_key(key): float(value)
        for key, value in (engine_contribution or {}).items()
        if isinstance(value, (int, float))
    }
    dominant_engine = ""
    dominant_value = 0.0
    if contributions:
        dominant_engine, dominant_value = max(
            contributions.items(), key=lambda item: item[1]
        )

    weight_adjustments: dict[str, float] = {}
    if precision_problem or fpr_problem:
        if dominant_engine in weights and dominant_value >= 0.45:
            weight_adjustments[dominant_engine] = (
                weight_adjustments.get(dominant_engine, 0.0) - 0.04
            )
        if "embedding" in weights:
            weight_adjustments["embedding"] = (
                weight_adjustments.get("embedding", 0.0) - 0.03
            )
        for key, delta in (("token", 0.025), ("winnowing", 0.025), ("execution", 0.02)):
            if key in weights:
                weight_adjustments[key] = weight_adjustments.get(key, 0.0) + delta
    elif recall_problem and not separation_problem:
        for key, delta in (("embedding", 0.035), ("execution", 0.025), ("graph", 0.02)):
            if key in weights:
                weight_adjustments[key] = weight_adjustments.get(key, 0.0) + delta
        for key, delta in (("token", -0.02), ("ngram", -0.015)):
            if key in weights:
                weight_adjustments[key] = weight_adjustments.get(key, 0.0) + delta
    elif ranking_problem:
        for key, delta in (("token", 0.015), ("ast", 0.015), ("embedding", -0.015)):
            if key in weights:
                weight_adjustments[key] = weight_adjustments.get(key, 0.0) + delta

    tuning_mode = (
        "separation_first"
        if recall_problem
        and separation_problem
        and not (precision_problem or fpr_problem)
        else (
            "precision_first"
            if precision_problem or fpr_problem
            else (
                "recall_first"
                if recall_problem
                else ("ranking" if ranking_problem else "balanced")
            )
        )
    )

    if weight_adjustments and not previous_candidate_pending:
        proposed_weights = _normalized_weight_patch(weights, weight_adjustments)
        for key in sorted(proposed_weights):
            if key not in weights:
                continue
            current_weight = _round_config_value(float(weights[key]))
            proposed_weight = proposed_weights[key]
            _add_config_change(
                changes,
                f"weights.{key}",
                current_weight,
                proposed_weight,
                _engine_weight_change_reason(
                    key,
                    current_weight,
                    proposed_weight,
                    dominant_engine,
                    dominant_value,
                    tuning_mode,
                ),
                risk="medium",
            )
    elif weight_adjustments and previous_candidate_pending:
        actions.append(
            {
                "title": "Do not stack another weight candidate yet",
                "detail": (
                    "The current engine_weights.yaml already contains an applied "
                    "candidate marked for validation. If the rerun did not improve, "
                    "avoid another weight-only Apply and inspect the false positives "
                    "or missed positives directly."
                ),
            }
        )

    if (precision_problem or fpr_problem) and dominant_engine == "ast":
        current_ast_boost = _coerce_float(
            ast_boost.get("minimum_guaranteed_score"), 0.68
        )
        _add_config_change(
            changes,
            "ast_boost.minimum_guaranteed_score",
            _round_config_value(current_ast_boost),
            _round_config_value(max(0.55, current_ast_boost - 0.04)),
            "AST dominates current evidence; lower the AST-only guaranteed floor.",
        )
        current_ast_threshold = _coerce_float(ast_boost.get("threshold"), 0.86)
        _add_config_change(
            changes,
            "ast_boost.threshold",
            _round_config_value(current_ast_threshold),
            _round_config_value(min(0.95, current_ast_threshold + 0.03)),
            "Only apply AST boost on stronger AST matches.",
        )

    if precision_problem or fpr_problem:
        current_deep_agreement = int(
            deep_verify.get("minimum_agreeing_engines", 3) or 3
        )
        _add_config_change(
            changes,
            "deep_verify.minimum_agreeing_engines",
            current_deep_agreement,
            min(5, max(3, current_deep_agreement + 1)),
            "Deep verification should require more agreement before lifting scores.",
        )

    if precision_problem or fpr_problem:
        actions.append(
            {
                "title": "Apply a precision-first candidate config",
                "detail": (
                    "False positives are the blocking issue. Start with the proposed threshold, "
                    "agreement, semantic cap, and weight changes, then rerun the same benchmark."
                ),
            }
        )
    if recall_problem and separation_problem:
        actions.append(
            {
                "title": "Fix score separation before threshold changes",
                "detail": (
                    "Known positives and labeled negatives overlap in the same score band. "
                    "Do not lower the final threshold from this run alone; inspect the "
                    "highest-scoring negatives and missed positives, then adjust the engines "
                    "that collapse template, starter-code, or same-assignment pairs together."
                ),
            }
        )
    if recall_problem:
        actions.append(
            {
                "title": "Audit missed positives before lowering final threshold",
                "detail": (
                    "Recall is also low. If the missed positives are Type-3/Type-4 clones, "
                    "improve candidate retrieval or semantic/execution reranking before making "
                    "the final decision threshold too permissive."
                ),
            }
        )
    if dominant_engine:
        actions.append(
            {
                "title": f"Check {dominant_engine} false-positive dominance",
                "detail": (
                    f"{dominant_engine} contributes {dominant_value:.0%} of current evidence. "
                    "Inspect high-scoring negatives; if they are caused by this engine, keep its "
                    "proposed weight reduction."
                ),
            }
        )

    if not actions:
        actions.append(
            {
                "title": "Keep current config as baseline",
                "detail": (
                    "The scorecard is balanced enough that the next step is a harder benchmark, "
                    "not a config change."
                ),
            }
        )

    return {
        "available": True,
        "config_file": "src/backend/engines/engine_weights.yaml",
        "mode": tuning_mode,
        "summary": (
            f"Precision {precision:.1%}, recall {recall:.1%}, F1 {f1_score:.1%}, "
            f"FPR {false_positive_rate:.1%}. Proposed changes are candidates for the next rerun."
        ),
        "dominant_engine": dominant_engine,
        "dominant_engine_contribution": round(dominant_value, 4),
        "confusion_matrix": confusion_matrix,
        "score_diagnostics": score_diagnostics,
        "actions": actions,
        "config_changes": changes,
        "manual_config_options": _manual_engine_tuning_options(
            weights,
            decision,
            precision_guard,
            ast_boost,
            deep_verify,
            tuning_mode,
            dominant_engine,
        ),
        "apply_instructions": [
            "Copy the proposed values into src/backend/engines/engine_weights.yaml.",
            "Rerun the same benchmark dataset and compare F1, precision, recall, and FPR.",
            "Only keep the changes if held-out F1 improves and FPR does not regress.",
        ],
    }


ENGINE_OPTIMIZATION_ALLOWED_PREFIXES = {
    "weights",
    "decision",
    "precision_guard",
    "ast_boost",
    "deep_verify",
    "thresholds",
}


def _validate_engine_optimization_value(path: str, proposed: Any) -> None:
    """Validate an optimization value according to its engine config path."""
    if not isinstance(proposed, (int, float, bool)):
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported proposed value for {path}",
        )
    if isinstance(proposed, bool):
        return

    numeric = float(proposed)
    unit_interval_paths = path.startswith(("weights.", "thresholds.")) or path.endswith(
        (
            "_threshold",
            "_floor",
            "_cap",
            "_multiplier",
            ".default_threshold",
            ".minimum_confidence",
        )
    )
    count_paths = path.endswith(
        ("_engines", "_engines_high_score", "_agreement", ".minimum_engine_agreement")
    )

    if unit_interval_paths and not 0.0 <= numeric <= 1.0:
        raise HTTPException(
            status_code=400,
            detail=f"{path} must be between 0.0 and 1.0",
        )
    if count_paths and not 1 <= numeric <= 10:
        raise HTTPException(
            status_code=400,
            detail=f"{path} must be between 1 and 10",
        )
    if not unit_interval_paths and not count_paths and not 0.0 <= numeric <= 10.0:
        raise HTTPException(
            status_code=400,
            detail=f"{path} must be between 0.0 and 10.0",
        )


def _apply_engine_optimization_changes(
    config: dict[str, Any], changes: list[dict[str, Any]]
) -> dict[str, Any]:
    """Apply vetted benchmark optimization changes to an engine config copy."""
    updated_config = json.loads(json.dumps(config))
    applied_changes: list[dict[str, Any]] = []

    for change in changes:
        if not isinstance(change, dict):
            continue
        path = str(change.get("path") or "").strip()
        parts = [part for part in path.split(".") if part]
        if len(parts) < 2 or parts[0] not in ENGINE_OPTIMIZATION_ALLOWED_PREFIXES:
            raise HTTPException(
                status_code=400, detail=f"Unsupported config path: {path}"
            )

        proposed = change.get("proposed")
        _validate_engine_optimization_value(path, proposed)

        target = updated_config
        for part in parts[:-1]:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise HTTPException(
                    status_code=400, detail=f"Invalid config path: {path}"
                )
        target[parts[-1]] = proposed
        applied_changes.append(
            {
                "path": path,
                "proposed": proposed,
                "reason": change.get("reason", ""),
            }
        )

    if "weights" in updated_config and isinstance(updated_config["weights"], dict):
        total = sum(
            float(value)
            for value in updated_config["weights"].values()
            if isinstance(value, (int, float))
        )
        if total > 0:
            updated_config["weights"] = {
                key: _round_config_value(float(value) / total)
                for key, value in updated_config["weights"].items()
                if isinstance(value, (int, float))
            }
        updated_config.setdefault("advanced", {})["weights_need_validation"] = True

    return {"config": updated_config, "applied_changes": applied_changes}


def _build_threshold_calibration_points(
    scores_arr: np.ndarray, labels_arr: np.ndarray, thresholds: list[float]
) -> list[dict[str, Any]]:
    """Compute precision, recall, and FPR at fixed decision thresholds."""
    points = []
    for threshold in sorted({round(float(value), 6) for value in thresholds}):
        preds = (scores_arr >= threshold).astype(int)
        tp = int(np.sum((preds == 1) & (labels_arr == 1)))
        fp = int(np.sum((preds == 1) & (labels_arr == 0)))
        tn = int(np.sum((preds == 0) & (labels_arr == 0)))
        fn = int(np.sum((preds == 0) & (labels_arr == 1)))
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        false_positive_rate = fp / (fp + tn) if (fp + tn) > 0 else 0.0
        f1_score = (
            2 * precision * recall / (precision + recall)
            if (precision + recall) > 0
            else 0.0
        )
        points.append(
            {
                "threshold": round(threshold, 4),
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "f1_score": round(f1_score, 4),
                "false_positive_rate": round(false_positive_rate, 4),
                "confusion_matrix": {"tp": tp, "fp": fp, "tn": tn, "fn": fn},
            }
        )
    return points


def _build_score_diagnostics(
    scores_arr: np.ndarray, labels_arr: np.ndarray
) -> dict[str, Any]:
    """Summarize score separation to explain precision and retrieval failures."""
    positives = scores_arr[labels_arr == 1]
    negatives = scores_arr[labels_arr == 0]

    diagnostics: dict[str, Any] = {
        "positive_count": len(positives),
        "negative_count": len(negatives),
        "label_conflict": False,
        "message": "",
    }
    if len(positives) == 0 or len(negatives) == 0:
        diagnostics["message"] = (
            "Need both positive and negative labeled pairs to explain score separation."
        )
        return diagnostics

    max_positive = float(np.max(positives))
    min_positive = float(np.min(positives))
    mean_positive = float(np.mean(positives))
    median_positive = float(np.median(positives))
    max_negative = float(np.max(negatives))
    mean_negative = float(np.mean(negatives))
    median_negative = float(np.median(negatives))
    negatives_above_best_positive = int(np.sum(negatives > max_positive))
    negatives_above_worst_positive = int(np.sum(negatives >= min_positive))
    negatives_above_median_positive = int(np.sum(negatives >= median_positive))
    label_conflict = bool(
        max_negative >= max_positive or mean_negative >= mean_positive
    )
    score_overlap_warning = bool(
        label_conflict
        or max_negative >= median_positive
        or median_negative >= median_positive
    )

    diagnostics.update(
        {
            "max_positive_score": round(max_positive, 4),
            "min_positive_score": round(min_positive, 4),
            "mean_positive_score": round(mean_positive, 4),
            "median_positive_score": round(median_positive, 4),
            "max_negative_score": round(max_negative, 4),
            "mean_negative_score": round(mean_negative, 4),
            "median_negative_score": round(median_negative, 4),
            "negatives_above_best_positive": negatives_above_best_positive,
            "negatives_above_worst_positive": negatives_above_worst_positive,
            "negatives_above_median_positive": negatives_above_median_positive,
            "label_conflict": label_conflict,
            "score_overlap_warning": score_overlap_warning,
        }
    )

    if label_conflict:
        diagnostics["message"] = (
            "Some labeled negatives score as high as or higher than labeled positives. "
            "Inspect dataset labels and common starter-code/template pairs before "
            "treating every high-scoring negative as an engine false positive."
        )
    elif score_overlap_warning:
        diagnostics["message"] = (
            "Labeled negatives overlap the positive score band. Treat this as a score "
            "separation problem before lowering the final decision threshold."
        )
    else:
        diagnostics["message"] = (
            "Positive scores are separated from negatives; tune the decision threshold "
            "and feature weights around this margin."
        )
    return diagnostics


def _compute_top_k_precision(
    scores: list[float], binary_labels: list[int], k: int = 10
) -> float:
    """Compute precision@k for whether the top-ranked pairs are true positives."""
    if k <= 0 or not scores:
        return 0.0

    ranked = sorted(zip(scores, binary_labels), key=lambda item: item[0], reverse=True)
    top_k = ranked[: min(k, len(ranked))]
    if not top_k:
        return 0.0
    return sum(label for _, label in top_k) / len(top_k)


def _compute_top_k_recall(
    scores: list[float], binary_labels: list[int], k: int = 10
) -> float:
    """Compute recall@k as a supplemental retrieval diagnostic."""
    total_positives = sum(binary_labels)
    if total_positives <= 0:
        return 0.0

    ranked = sorted(zip(scores, binary_labels), key=lambda item: item[0], reverse=True)
    retrieved_positives = sum(label for _, label in ranked[:k])
    return retrieved_positives / total_positives


def _compute_top_k_retrieval(
    scores: list[float], binary_labels: list[int], k: int = 10
) -> float:
    """Backward-compatible alias for top-k precision."""
    return _compute_top_k_precision(scores, binary_labels, k)


def _compute_engine_contribution(pairs: list[dict[str, Any]]) -> dict[str, float]:
    """Estimate per-engine contribution from IntegrityDesk feature scores."""
    totals: dict[str, float] = {}
    for pair in pairs:
        contribution_source = pair.get("contributions") or pair.get("features") or {}
        for name, value in contribution_source.items():
            numeric_value = _coerce_float(value)
            if numeric_value > 0:
                totals[str(name)] = totals.get(str(name), 0.0) + numeric_value

    total = sum(totals.values())
    if total <= 0:
        return {}

    return {
        name: round(value / total, 4)
        for name, value in sorted(
            totals.items(), key=lambda item: item[1], reverse=True
        )
    }


def _compute_auc_fallback(
    scores: np.ndarray, labels: np.ndarray, curve_type: str
) -> float:
    """Fallback AUC computation without sklearn."""
    if len(np.unique(labels)) < 2:
        return 0.0

    sorted_idx = np.argsort(scores)[::-1]
    sorted_labels = labels[sorted_idx]

    if curve_type == "roc":
        tp = np.cumsum(sorted_labels)
        fp = np.cumsum(1 - sorted_labels)
        tpr = tp / max(1, tp[-1])
        fpr = fp / max(1, fp[-1])
        return np.trapz(tpr, fpr)
    else:
        tp = np.cumsum(sorted_labels)
        prec = tp / (tp + np.arange(1, len(tp) + 1))
        rec = tp / max(1, tp[-1])
        return np.trapz(prec, rec)


def _resolve_report_path(job_id: str, job_key: str, fallback_filename: str) -> PathLib:
    """Resolve a report path from live job state or on-disk report output.

    Generated reports remain on disk under `reports/<job_id>/` and completed
    jobs now persist there as well. This helper keeps report downloads working
    even when the in-memory cache has not been warmed yet.
    """
    job = _get_job(job_id)
    if job and job_key in job:
        return PathLib(job[job_key])

    return REPORTS_DIR / job_id / fallback_filename


def _ensure_similarity_context(report_payload: dict[str, Any]) -> None:
    """Derive a cohort context for reports written before it existed.

    Old report JSONs carry their pairs but no ``similarity_context``. Without
    this, regenerating their HTML leaves the score with no statement of what it
    ranks against. An existing context is never replaced: it was computed from
    the full cohort at analysis time.

    Args:
        report_payload: Stored report payload, mutated in place.
    """
    if isinstance(report_payload.get("similarity_context"), dict):
        return
    pair_scores = [
        float(pair["similarity_score"])
        for pair in report_payload.get("pairs") or []
        if isinstance(pair, dict)
        and isinstance(pair.get("similarity_score"), (int, float))
    ]
    report_payload["similarity_context"] = CohortContext.from_scores(
        pair_scores
    ).to_dict()


def _refresh_html_report_from_json(job_id: str) -> None:
    """Regenerate the browsable HTML report from the stored JSON payload."""
    report_json_path = _resolve_report_path(job_id, "report_json_path", "report.json")
    report_html_path = _resolve_report_path(job_id, "report_path", "report.html")
    if not report_json_path.exists():
        return

    try:
        report_payload = json.loads(report_json_path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Failed to read stored report JSON for %s", job_id)
        return

    # Hoist report_id from metadata to top-level so generate_html_report can find it
    if not report_payload.get("report_id"):
        report_payload["report_id"] = (
            report_payload.get("metadata", {}).get("report_id") or job_id
        )

    institution_name = str(
        report_payload.get("metadata", {}).get("institution")
        or report_payload.get("course_name")
        or "Course"
    )
    # Reports written before the cohort context existed still have their pairs,
    # so derive it here instead of leaving old reports with a bare score.
    _ensure_similarity_context(report_payload)
    report_html_path.parent.mkdir(parents=True, exist_ok=True)
    report_html_path.write_text(
        ReportGenerator(
            institution_name=institution_name,
            branding_color="#2563eb",
        ).generate_html_report(report_payload),
        encoding="utf-8",
    )


def _format_env_value(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _quote_env_value(value: str) -> str:
    if "\x00" in value:
        raise ValueError("Environment values cannot contain NUL")
    if value == "":
        return '""'
    # A raw newline was not quoted, so a value like "x\nALLOW_ANONYMOUS_ANALYSIS=true"
    # wrote a second, attacker-chosen line into .env.local.
    if any(
        ch in value for ch in (" ", "#", '"', "'", "\\", "\n", "\r", "\t", "$", "`")
    ):
        return json.dumps(value, ensure_ascii=False)
    return value


_ENV_FILE_LOCK = threading.Lock()


def _persist_env_settings(updates: dict[str, Any]) -> None:
    # Read-modify-write of the file: two concurrent saves used to drop each other's keys.
    with _ENV_FILE_LOCK:
        _persist_env_settings_locked(updates)


def _persist_env_settings_locked(updates: dict[str, Any]) -> None:
    lines = (
        ENV_SETTINGS_PATH.read_text(encoding="utf-8").splitlines()
        if ENV_SETTINGS_PATH.exists()
        else []
    )
    rendered_updates = {key: _format_env_value(value) for key, value in updates.items()}

    new_lines: list[str] = []
    seen = set()

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue

        key = line.split("=", 1)[0].strip()
        if key not in rendered_updates:
            new_lines.append(line)
            continue

        seen.add(key)
        value = rendered_updates[key]
        if value is None:
            continue
        new_lines.append(f"{key}={_quote_env_value(value)}")

    for key, value in rendered_updates.items():
        if key in seen or value is None:
            continue
        new_lines.append(f"{key}={_quote_env_value(value)}")

    content = "\n".join(new_lines).rstrip()
    ENV_SETTINGS_PATH.write_text(f"{content}\n" if content else "", encoding="utf-8")
    try:
        os.chmod(ENV_SETTINGS_PATH, 0o600)  # it holds API keys: owner-only
    except OSError:
        logger.warning(
            "Could not restrict permissions on the settings file", exc_info=True
        )


def _should_require_auth(path: str) -> bool:
    if path in AUTH_EXEMPT_PATHS:
        return False
    # All API, report and benchmark routes are protected. Anonymous polling
    # would otherwise allow callers to probe job IDs without a tenant context.
    return path.startswith(AUTH_PROTECTED_PREFIXES)


def _ensure_auth_secret() -> str:
    if not settings.AUTH_JWT_SECRET:
        raise RuntimeError(
            "AUTH_JWT_SECRET is required. Set it in src/backend/.env.local with a secure random string. "
            'Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
        )
    return settings.auth_jwt_secret


def _hash_token(token: str) -> str:
    """Digest stored for an emailed one-time token (SHA-256, URL-safe base64).

    Only the digest is persisted, so a database read cannot be replayed as a valid
    link. It is 43 characters, the same length as the raw token. Links issued before
    this change stop working; the user registers again to get a new one.
    """
    import base64

    digest = hashlib.sha256(token.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _normalize_email(value: str) -> str:
    return value.strip().lower()


def _validate_password_input(password: str) -> None:
    _validate_password_strength(password)


def _password_fingerprint(password_hash: str | None) -> str:
    """Short digest of the stored hash: changing the password changes it.

    Carried in each session token and checked on every request, so a password
    reset ends every session issued before it. The hash itself never leaves the
    database; a 64-bit SHA-256 prefix only has to tell two hashes apart.
    """
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def _create_access_token(user: User, auth_time: datetime | None = None) -> str:
    """A session token; ``auth_time`` is when the user signed in (kept on refresh)."""
    secret = _ensure_auth_secret()
    now = datetime.now(timezone.utc)
    signed_in = auth_time or now
    # Refreshing renews the token, but never past the maximum session length.
    expires = min(
        now + timedelta(minutes=settings.AUTH_TOKEN_EXPIRE_MINUTES),
        signed_in + timedelta(hours=settings.AUTH_SESSION_MAX_HOURS),
    )
    payload = {
        "sub": str(user.id),
        "role": user.role,
        "tenant_id": str(user.tenant_id) if user.tenant_id is not None else None,
        "exp": expires,
        "iat": now,
        "auth_time": int(signed_in.timestamp()),
        "pwd": _password_fingerprint(user.password_hash),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


def _session_claims(request: Request) -> dict[str, Any]:
    """The verified claims of the request's session token (cookie or bearer)."""
    token = request.cookies.get(AUTH_COOKIE_NAME)
    auth_header = request.headers.get("Authorization", "")
    if not token and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        return jwt.decode(
            token,
            _ensure_auth_secret(),
            algorithms=["HS256"],
            options={"require_exp": True},
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired session"
        ) from exc


def _serialize_user(user: User) -> dict[str, Any]:
    tenant = getattr(user, "tenant", None)

    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "tenant_id": str(user.tenant_id) if user.tenant_id is not None else None,
        "tenant_name": tenant.name if tenant else None,
        "organization_id": (
            str(user.organization_id) if user.organization_id is not None else None
        ),
        "is_active": bool(user.is_active),
        "suspended": not bool(user.is_active),
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
    }


USER_EDITABLE_SETTINGS_DEFAULTS: dict[str, Any] = {
    "default_threshold": settings.DEFAULT_THRESHOLD,
    "openai_api_key": settings.OPENAI_API_KEY or "",
    "openai_base_url": settings.OPENAI_BASE_URL,
    "openai_model": settings.OPENAI_MODEL,
    "anthropic_api_key": settings.ANTHROPIC_API_KEY or "",
    "anthropic_model": settings.ANTHROPIC_MODEL,
    "llm_provider": settings.LLM_PROVIDER,
    "llm_fallback_provider": settings.LLM_FALLBACK_PROVIDER,
    "llm_api_keys": dict(settings.LLM_API_KEYS or {}),
    "llm_model_overrides": dict(settings.LLM_MODEL_OVERRIDES or {}),
    "llm_base_urls": dict(settings.LLM_BASE_URLS or {}),
    "moss_user_id": settings.MOSS_USER_ID or "",
    "embedding_runtime": settings.EMBEDDING_RUNTIME,
    "embedding_model": settings.EMBEDDING_MODEL,
    "embedding_server_url": settings.EMBEDDING_SERVER_URL,
    "embedding_server_host": settings.EMBEDDING_SERVER_HOST,
    "embedding_server_port": settings.EMBEDDING_SERVER_PORT,
    "embedding_device": settings.EMBEDDING_DEVICE,
    "embedding_batch_size": settings.EMBEDDING_BATCH_SIZE,
    "engine_weights": settings.ENGINE_WEIGHTS,
    "batch_size": settings.BATCH_SIZE,
    "max_file_size_mb": settings.MAX_FILE_SIZE_MB,
    "max_files_per_job": settings.MAX_FILES_PER_JOB,
    "webhook_url": "",
    "notify_email_on_finish": False,
    "debug_mode": False,
    "source_scan_enabled": False,
    "source_scan_sites": ["https://github.com"],
    "email_backend": settings.EMAIL_BACKEND,
    "email_host": settings.EMAIL_HOST,
    "email_port": settings.EMAIL_PORT,
    "email_user": settings.EMAIL_USER,
    "email_password": settings.EMAIL_PASSWORD or "",
    "email_from": settings.EMAIL_FROM,
    "email_use_tls": settings.EMAIL_USE_TLS,
    "sendgrid_api_key": settings.SENDGRID_API_KEY or "",
    "professor_profile": {
        "assignment_type": "auto_detect",
        "sensitivity": "balanced",
        "starter_code_handling": "student_written_only",
        "previous_term_matching": "off",
        "ai_rewrite_detection": "off",
        "result_volume": "top_25",
    },
}

SETTINGS_ATTR_MAP = {
    "default_threshold": "DEFAULT_THRESHOLD",
    "openai_api_key": "OPENAI_API_KEY",
    "openai_base_url": "OPENAI_BASE_URL",
    "openai_model": "OPENAI_MODEL",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "anthropic_model": "ANTHROPIC_MODEL",
    "llm_provider": "LLM_PROVIDER",
    "llm_fallback_provider": "LLM_FALLBACK_PROVIDER",
    "llm_api_keys": "LLM_API_KEYS",
    "llm_model_overrides": "LLM_MODEL_OVERRIDES",
    "llm_base_urls": "LLM_BASE_URLS",
    "moss_user_id": "MOSS_USER_ID",
    "embedding_runtime": "EMBEDDING_RUNTIME",
    "embedding_model": "EMBEDDING_MODEL",
    "embedding_server_url": "EMBEDDING_SERVER_URL",
    "embedding_server_host": "EMBEDDING_SERVER_HOST",
    "embedding_server_port": "EMBEDDING_SERVER_PORT",
    "embedding_device": "EMBEDDING_DEVICE",
    "embedding_batch_size": "EMBEDDING_BATCH_SIZE",
    "engine_weights": "ENGINE_WEIGHTS",
    "batch_size": "BATCH_SIZE",
    "max_file_size_mb": "MAX_FILE_SIZE_MB",
    "max_files_per_job": "MAX_FILES_PER_JOB",
    "webhook_url": "WEBHOOK_URL",
    "notify_email_on_finish": None,
    "debug_mode": "DEBUG_MODE",
    "source_scan_enabled": "SOURCE_SCAN_ENABLED",
    "source_scan_sites": "SOURCE_SCAN_SITES",
    "email_backend": "EMAIL_BACKEND",
    "email_host": "EMAIL_HOST",
    "email_port": "EMAIL_PORT",
    "email_user": "EMAIL_USER",
    "email_password": "EMAIL_PASSWORD",
    "email_from": "EMAIL_FROM",
    "email_use_tls": "EMAIL_USE_TLS",
    "sendgrid_api_key": "SENDGRID_API_KEY",
}

#: Server-wide switches a workspace admin may not change: debug_mode relaxes the
#: password policy and authentication for every workspace in the process.
PLATFORM_ONLY_SETTING_KEYS = frozenset({"debug_mode"})

#: Credentials: sealed at rest (infrastructure/secret_box) and never sent back
#: to the browser.
SECRET_SETTING_KEYS = set(secret_box.WORKSPACE_SECRET_FIELDS)
#: Single-vendor key settings mirrored in the per-provider ``llm_api_keys`` map.
LEGACY_KEY_PROVIDERS = {"openai_api_key": "openai", "anthropic_api_key": "anthropic"}
ENGINE_DISPLAY_LABELS = {
    "token": "Token",
    "ast": "AST",
    "winnowing": "Winnowing",
    "gst": "String Tiling",
    "ngram": "N-gram",
    "semantic": "Semantic",
    "embedding": "Embedding",
    "graph": "Graph",
    "static_rules": "Static Rules",
    "web": "Web",
    "ai_detection": "AI Detection",
}
#: Display names for the signals the learned similarity model combines.
#: The names the results page uses for the same signals.
LEARNED_SIGNAL_LABELS = {
    "ast": "Structure (AST)",
    "fingerprint": "Token fingerprint",
    "embedding": "Semantic meaning",
    "ngram": "Token n-gram match",
    "winnowing": "Chunk hash match",
    "logic_flow": "Logic flow",
    "coverage": "Matched-line coverage",
    "structural_containment": "Shared program structure",
    "function_alignment": "Matching functions",
}


@functools.lru_cache(maxsize=1)
def _learned_scoring_status() -> dict[str, Any]:
    """Whether pair scores come from the learned similarity model.

    That model always combines its own fixed signals, so the upload page's
    engine weights only reach the rule-based fallback; the page and the job's
    "active engines" have to say so rather than imply the weights were used.
    Cached: the artifact only changes on deploy.
    """
    from src.backend.engines.scoring.learned_fusion import LearnedFusionScorer

    scorer = LearnedFusionScorer()
    if not scorer.available:
        return {"active": False, "signals": [], "influence": []}

    def label(name: str) -> str:
        return LEARNED_SIGNAL_LABELS.get(name, name.replace("_", " ").title())

    return {
        "active": True,
        "signals": [label(name) for name in scorer.feature_names],
        # What the model actually weighs, strongest first, so the upload page
        # can show it in place of weight sliders the model ignores.
        "influence": [
            {"key": name, "label": label(name), "weight": round(weight, 2)}
            for name, weight in sorted(
                scorer.coefficients.items(), key=lambda item: -item[1]
            )
        ],
    }


UPLOAD_ENGINE_KEYS = (
    "token",
    "winnowing",
    "gst",
    "ast",
    "ngram",
    "graph",
    "embedding",
    "static_rules",
)


def _load_tenant_settings_record(tenant_id: str | None) -> dict[str, Any]:
    if not tenant_id:
        return {}
    try:
        uuid.UUID(str(tenant_id))
    except ValueError:
        return {}  # not a workspace row (e.g. a test or service principal)

    with SessionLocal() as db:
        tenant = db.get(Tenant, tenant_id)
        if not tenant or not isinstance(tenant.settings, dict):
            return {}
        return dict(tenant.settings)


def _build_settings_payload(tenant_id: str | None) -> dict[str, Any]:
    stored = _load_tenant_settings_record(tenant_id)
    # Only known settings go back to the browser: a retired key still in an
    # old record (e.g. gptzero_api_key) would otherwise be sent unmasked.
    payload = {
        **USER_EDITABLE_SETTINGS_DEFAULTS,
        **{k: v for k, v in stored.items() if k in USER_EDITABLE_SETTINGS_DEFAULTS},
    }
    payload["engine_weights"] = _normalize_engine_weights(payload.get("engine_weights"))
    payload["source_scan_sites"] = _normalize_source_scan_sites(
        payload.get("source_scan_sites")
    )

    # Every secret-like setting is blanked before it leaves the server; the
    # accompanying ``<key>_configured`` flag lets the UI show status without
    # ever receiving the stored value.
    for secret_key in SECRET_SETTING_KEYS:
        payload[f"{secret_key}_configured"] = bool(str(payload.get(secret_key) or ""))
        payload[secret_key] = ""

    # Per-provider keys are secrets too: blank the values, report which
    # providers have a key stored, and attach the provider catalog so the
    # settings page can render every supported vendor.
    raw_llm_keys = payload.get("llm_api_keys")
    llm_keys = dict(raw_llm_keys) if isinstance(raw_llm_keys, dict) else {}
    payload["llm_api_keys"] = {str(prov): "" for prov in llm_keys}
    payload["llm_api_keys_configured"] = {
        str(prov): bool(val) for prov, val in llm_keys.items()
    }
    overrides = payload.get("llm_model_overrides")
    payload["llm_model_overrides"] = (
        dict(overrides) if isinstance(overrides, dict) else {}
    )
    base_urls = payload.get("llm_base_urls")
    payload["llm_base_urls"] = dict(base_urls) if isinstance(base_urls, dict) else {}

    from src.backend.integrations.provider_catalog import provider_catalog_payload

    payload["llm_providers"] = provider_catalog_payload()
    from src.backend.integrations.llm_provider import latest_recommended_model

    active_provider = str(payload.get("llm_provider") or "openai")
    payload["llm_active_provider"] = active_provider
    payload["llm_latest_model"] = latest_recommended_model(active_provider)
    from src.backend.engines.scoring.professor_profiles import (
        apply_professor_profile,
        professor_profile_catalog,
    )

    applied_professor_profile = apply_professor_profile(
        payload.get("professor_profile")
    )
    payload["professor_profile_catalog"] = professor_profile_catalog()
    payload["professor_profile"] = dict(applied_professor_profile.profile.__dict__)
    payload["applied_professor_profile"] = applied_professor_profile.to_dict()
    return payload


def _workspace_setting_overrides(
    record: dict[str, Any] | None, tenant_id: str | None = None
) -> dict[str, Any]:
    """A workspace's saved settings as ``AppSettings`` attribute overrides.

    Used with ``workspace_overrides()`` for the length of one request or job,
    so ``settings.<ATTR>`` reads the workspace's choice over the start-up
    value. These used to be assigned onto the one process-wide settings object
    (and API keys into ``os.environ``) on every request, so a workspace briefly
    ran with whichever workspace had made the previous request.

    A secret overrides only when the workspace saved a non-empty value of its
    own; otherwise the server's start-up key stays in force. Server-wide
    switches (``debug_mode``) are never taken from a workspace. Stored
    credentials are decrypted with ``tenant_id`` (they are sealed to it).
    """
    record = secret_box.open_record(record or {}, tenant_id)
    overrides: dict[str, Any] = {}
    for key, attr in SETTINGS_ATTR_MAP.items():
        if attr is None or key not in record or key in PLATFORM_ONLY_SETTING_KEYS:
            continue
        value = record[key]
        if key in SECRET_SETTING_KEYS:
            if not (value and isinstance(value, str)):
                continue
        elif key == "engine_weights":
            value = _normalize_engine_weights(value)
        elif key == "llm_api_keys":
            if not isinstance(value, dict):
                continue
            value = {str(name): str(val) for name, val in value.items() if val}
            if not value:
                continue
        elif key in ("llm_model_overrides", "llm_base_urls") and not isinstance(
            value, dict
        ):
            continue
        overrides[attr] = value
    return overrides


def _new_credential_keys(data: dict[str, Any]) -> list[str]:
    """Settings keys in a save request that carry a new credential value."""
    keys = [
        key
        for key in SECRET_SETTING_KEYS
        if isinstance(data.get(key), str) and data[key].strip()
    ]
    provider_keys = data.get("llm_api_keys")
    if isinstance(provider_keys, dict) and any(
        isinstance(v, str) and v.strip() for v in provider_keys.values()
    ):
        keys.append("llm_api_keys")
    return keys


def _saves_new_credential(data: dict[str, Any]) -> bool:
    return bool(_new_credential_keys(data))


def _workspace_settings_scope(tenant_id: str | None):
    """Read ``settings`` as this workspace sees it (a context manager)."""
    return workspace_overrides(
        _workspace_setting_overrides(_load_tenant_settings_record(tenant_id), tenant_id)
    )


def _normalize_source_scan_sites(value: Any) -> list[str]:
    """Normalize admin-configured external source scan locations."""
    if isinstance(value, str):
        raw_sites = re.split(r"[\n,]+", value)
    elif isinstance(value, list):
        raw_sites = [str(item) for item in value]
    else:
        raw_sites = []

    sites: list[str] = []
    for site in raw_sites:
        normalized = site.strip()
        if normalized and normalized not in sites:
            sites.append(normalized)
    return sites[:20]


def _get_upload_engine_weights(
    tenant_id: str | None, selected_keys: list[str] | None = None
) -> dict[str, float]:
    payload = _build_settings_payload(tenant_id)
    engine_weights = _normalize_engine_weights(payload.get("engine_weights"))

    if selected_keys:
        selected = {key for key in selected_keys if key in UPLOAD_ENGINE_KEYS}
        if selected:
            for key in UPLOAD_ENGINE_KEYS:
                if key not in selected:
                    engine_weights[key] = 0.0

    return {key: _coerce_float(engine_weights.get(key)) for key in UPLOAD_ENGINE_KEYS}


# Alias pairs that resolve to the same underlying fusion engine. Used by
# `_apply_upload_engine_selection` and kept in sync with `_build_fusion_weights`.
# The key is the canonical upload key (present in UPLOAD_ENGINE_KEYS) and the
# value is the alternate name that assignment-mode weight dicts may use.
_ENGINE_ALIASES: dict[str, str] = {
    "token": "fingerprint",
    "embedding": "semantic",
}


def _apply_upload_engine_selection(
    engine_weights: dict[str, float], selected_keys: list[str]
) -> dict[str, float]:
    """Zero out upload engines the user disabled, regardless of weights source.

    ``selected_keys`` are the on/off engine toggles submitted from the upload
    form. Only engines the fusion pipeline actually consumes
    (``UPLOAD_ENGINE_KEYS``) are filtered, along with their aliases
    (``token``/``fingerprint``, ``embedding``/``semantic``); mode-only signals
    (e.g. ``tree_kernel``, ``cfg``, ``web``) are left untouched.
    """
    selected = {key for key in selected_keys if key in UPLOAD_ENGINE_KEYS}
    if not selected:
        return engine_weights
    for key in UPLOAD_ENGINE_KEYS:
        if key in selected:
            continue
        engine_weights[key] = 0.0
        alias = _ENGINE_ALIASES.get(key)
        if alias in engine_weights:
            engine_weights[alias] = 0.0
    return engine_weights


def _build_fusion_weights(engine_weights: dict[str, float]) -> dict[str, float]:
    """Translate upload/mode engine weights into the fusion scorer's keys.

    Assignment-mode weight dicts name their signals differently from
    ``UPLOAD_ENGINE_KEYS`` and from the fusion engine, so several signals used
    to be read as ``0.0`` and silently dropped:

    * ``cfg`` is the control-flow-graph signal the mode catalog assigns weight
      to, but the fusion key is ``graph``. Without the alias every mode fed
      the graph engine a zero.
    * ``execution_cfg`` is the execution/control-flow behaviour signal, which
      the fusion scorer groups with ``static_rules``.

    Regression: ``graph`` and ``static_rules`` were ``0.0`` for *all six*
    weighted modes, so no mode could actually weight the code-graph engine even
    though the UI advertises "CFG / execution focus".
    """

    def total(*keys: str) -> float:
        """Sum every alias that denotes the same underlying engine."""
        return sum(_coerce_float(engine_weights.get(key)) for key in keys)

    fusion_weights = {
        # `token` and `fingerprint` both denote the token-level engine.
        "fingerprint": total("token", "fingerprint"),
        "winnowing": total("winnowing"),
        "string_tiling": total("gst"),
        "ast": total("ast"),
        "ngram": total("ngram"),
        # `graph` and `cfg` are both the code-graph / control-flow engine.
        "graph": total("graph", "cfg"),
        # `semantic` and `embedding` both denote the semantic/embedding engine.
        "embedding": total("semantic", "embedding"),
        # `static_rules` and `execution_cfg` are the behavioural/static signal.
        "static_rules": total("static_rules", "execution_cfg"),
        # Signals that exist in the mode catalog but have no upload toggle.
        # They are passed through so a mode's weighting is not silently lost;
        # the scorer ignores keys it does not consume.
        "tree_kernel": total("tree_kernel"),
        "web": total("web"),
        "ai_detection": total("ai_detection"),
    }
    if not any(value > 0 for value in fusion_weights.values()):
        return {}
    return fusion_weights


def _issue_auth_cookie(
    response: Response, user: User, auth_time: datetime | None = None
) -> None:
    token = _create_access_token(user, auth_time)
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=AUTH_COOKIE_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.AUTH_COOKIE_SECURE,
        path="/",
    )


def _clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(
        key=AUTH_COOKIE_NAME, path="/", secure=settings.AUTH_COOKIE_SECURE
    )


# ---------------------------------------------------------------------------
# Guest demo sessions
# ---------------------------------------------------------------------------
# A guest session is a real, server-signed cookie so the whole authenticated
# surface (upload -> poll -> results -> report) works exactly as it does for a
# professor. What makes it a *demo* is everything around it: the principal owns
# no workspace, its jobs are never written to the database, and both the
# session and the results it produced are swept when the session expires.

_GUEST_SWEEPER_STARTED = False
_GUEST_SWEEPER_LOCK = threading.Lock()


def _is_guest_principal(user: dict[str, Any] | None) -> bool:
    """Return True when the authenticated principal is a guest demo session."""
    return bool(user and user.get("is_guest"))


def _guest_job_flags(user: dict[str, Any] | None) -> dict[str, Any]:
    """Return the job fields that mark an upload as an ephemeral guest job.

    Empty for everyone else, so a normal upload's job dict is untouched.

    Args:
        user: The authenticated principal, or ``None``.

    Returns:
        ``guest`` (bool) and ``guest_expires_at`` (unix time) for guest
        sessions, otherwise an empty dict.
    """
    if not _is_guest_principal(user):
        return {}
    return {
        "guest": True,
        "guest_expires_at": time.time() + _guest_session_minutes() * 60,
    }


def _guest_principal(subject: str) -> dict[str, Any]:
    """Build the synthetic user payload for a guest demo session.

    Deliberately carries no ``tenant_id``: every listing, course query and
    settings lookup filters by workspace, so a tenant-less principal resolves
    to "nothing shared" instead of to another tenant's data.
    """
    return {
        "id": subject,
        "email": "",
        "full_name": "Guest",
        "role": "guest",
        "tenant_id": None,
        "tenant_name": None,
        "organization_id": None,
        "is_active": True,
        "suspended": False,
        "is_guest": True,
        "last_login_at": None,
        "created_at": None,
    }


def _guest_session_minutes() -> int:
    """Return the guest session lifetime in minutes, clamped to a sane range."""
    try:
        minutes = int(settings.GUEST_SESSION_MINUTES)
    except (TypeError, ValueError):
        return 30
    return max(1, minutes)


def _create_guest_token(subject: str) -> str:
    """Mint the signed guest session token.

    Signed with the same ``AUTH_JWT_SECRET`` as user sessions so
    ``_authenticate_request`` can decode it, but marked ``guest`` so the
    database lookup for a ``User`` row is skipped entirely.
    """
    now = datetime.now(timezone.utc)
    payload = {
        "sub": subject,
        "role": "guest",
        "tenant_id": None,
        "guest": True,
        "exp": now + timedelta(minutes=_guest_session_minutes()),
        "iat": now,
    }
    return jwt.encode(payload, _ensure_auth_secret(), algorithm="HS256")


def _issue_guest_cookie(response: Response, subject: str) -> None:
    """Set the guest session cookie using the guest (not the user) lifetime."""
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=_create_guest_token(subject),
        max_age=_guest_session_minutes() * 60,
        httponly=True,
        samesite="lax",
        secure=settings.AUTH_COOKIE_SECURE,
        path="/",
    )


def _sweep_expired_guest_jobs(now: float | None = None) -> int:
    """Delete guest jobs whose session TTL has elapsed.

    A guest job's entire footprint is its in-memory entry plus the directories
    written under ``uploads/<id>`` and ``reports/<id>``. Removing both is what
    makes "results are not saved" true on disk as well as in the database.

    Args:
        now: Optional Unix timestamp to test against, for deterministic tests.

    Returns:
        The number of guest jobs removed.
    """
    current = time.time() if now is None else now
    removed = 0

    # A guest job still being analysed owns CPU time and holds results that
    # exist nowhere else. Dropping it mid-flight stops _set_job_progress from
    # ever updating again (the upload page freezes on its last reported
    # percent) and the worker later raises KeyError writing to the _jobs entry
    # that was removed here. Those jobs are expired by the next sweep instead,
    # once they have reported a terminal status.
    active_statuses = {"queued", "processing", "analyzing"}

    for job_id, job in list(_jobs.items()):
        if not job.get("guest"):
            continue

        if str(job.get("status") or "").lower() in active_statuses:
            continue

        try:
            expires_at = float(job.get("guest_expires_at") or 0)
        except (TypeError, ValueError):
            expires_at = 0.0

        if expires_at > current:
            continue

        _jobs.pop(job_id, None)
        shutil.rmtree(UPLOADS_DIR / job_id, ignore_errors=True)
        shutil.rmtree(_job_report_dir(job_id), ignore_errors=True)
        removed += 1

    if removed:
        _JOB_LIST_CACHE.clear()
        logger.info("Swept %d expired guest job(s)", removed)

    return removed


def _guest_sweeper_loop() -> None:
    """Background loop that expires guest jobs (daemon thread)."""
    while True:
        time.sleep(30)
        try:
            _sweep_expired_guest_jobs()
        except Exception:
            logger.exception("Guest job sweeper error")


def _ensure_guest_sweeper() -> None:
    """Start the guest-job sweeper once, on first use (idempotent).

    Started lazily rather than at import time so importing this module in the
    test suite never spawns a thread.
    """
    global _GUEST_SWEEPER_STARTED

    with _GUEST_SWEEPER_LOCK:
        if _GUEST_SWEEPER_STARTED:
            return
        _GUEST_SWEEPER_STARTED = True

    threading.Thread(
        target=_guest_sweeper_loop, name="guest-job-sweeper", daemon=True
    ).start()


def _generate_tenant_name(full_name: str, email: str) -> str:
    base = full_name.strip() or email.split("@", 1)[0]
    return f"{base} Workspace"


def _institution_organization_id(db, *, create: bool = False) -> str | None:
    """The deployment's one organization (docs/ORGANIZATION_MEMBERSHIP_DESIGN.md).

    ``create`` (bootstrap only) makes it, named ``INSTITUTION_NAME``, when none
    exists. None when several exist: one per deployment is assumed, and nobody is
    guessed into one of them.
    """
    ids = db.scalars(select(Organization.id).limit(2)).all()
    if len(ids) == 1:
        return str(ids[0])
    if ids or not create:
        return None
    organization = Organization(
        name=settings.INSTITUTION_NAME.strip() or DEFAULT_INSTITUTION_NAME
    )
    db.add(organization)
    db.flush()
    return str(organization.id)


def _member_organization_id(db, creator: dict[str, Any] | None) -> str | None:
    """Where an account an admin creates or imports belongs: the admin's organization."""
    organization_id = (creator or {}).get("organization_id")
    return str(organization_id) if organization_id else _institution_organization_id(db)


def _registration_organization_id(db, email: str) -> str | None:
    """A self-registration joins only from a listed domain; anyone else waits for an admin.

    The account stays inactive until the emailed link proves the address, so the
    domain is checked against an inbox the registrant controls.
    """
    if email_domain(email) in parse_domains(settings.INSTITUTION_EMAIL_DOMAINS):
        return _institution_organization_id(db)
    return None


def _create_tenant(db, name: str) -> Tenant:
    tenant = Tenant(
        name=name,
        api_key_hash=hashlib.sha256(f"{uuid.uuid4()}:{name}".encode()).hexdigest(),
    )
    db.add(tenant)
    db.flush()
    return tenant


def _authenticate_request(request: Request) -> dict[str, Any]:
    token = request.cookies.get(AUTH_COOKIE_NAME)
    auth_header = request.headers.get("Authorization", "")
    if not token and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()

    if not token:
        # Programmatic access: a valid X-API-Key authenticates the tenant
        # without a dashboard session (documented REST API contract).
        api_key = request.headers.get("X-API-Key", "")
        if api_key:
            key_data = api_key_manager.validate_key(api_key)
            if not key_data:
                raise HTTPException(status_code=401, detail="Invalid API key")
            # The rate limit is NOT counted here: AuthMiddleware (which runs next for
            # every protected path) already counts and enforces it. Counting in both
            # places consumed two units per request and halved every key's limit.
            return {
                "id": "",
                "role": "api",
                "tenant_id": key_data["tenant_id"],
                "permissions": key_data["permissions"],
            }
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        payload = jwt.decode(
            token,
            _ensure_auth_secret(),
            algorithms=["HS256"],
            options={"require_exp": True},
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=401, detail="Invalid or expired session"
        ) from exc

    user_id = str(payload.get("sub") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid session payload")

    # Guest demo sessions never touch the User table: the token itself carries
    # everything the request needs, and the principal it maps to owns no
    # workspace (see ``_guest_principal``).
    if payload.get("guest"):
        if not settings.GUEST_LOGIN_ENABLED:
            raise HTTPException(status_code=401, detail="Guest login is disabled")
        if not user_id.startswith("guest-"):
            raise HTTPException(status_code=401, detail="Invalid session payload")
        return _guest_principal(user_id)

    with SessionLocal() as db:
        user = db.scalar(
            select(User).options(joinedload(User.tenant)).where(User.id == user_id)
        )
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User account is unavailable")
        # A token carrying an older password's fingerprint belongs to a session
        # from before a password change (or reset): it ends here. Tokens issued
        # before fingerprints existed carry none and run out within the token
        # lifetime, since refresh no longer renews them.
        fingerprint = payload.get("pwd")
        if fingerprint is not None and fingerprint != _password_fingerprint(
            user.password_hash
        ):
            raise HTTPException(
                status_code=401,
                detail="Your password was changed. Sign in again.",
            )
        serialized = _serialize_user(user)

    return serialized


def _require_current_user(request: Request, admin_only: bool = False) -> dict[str, Any]:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    if admin_only and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Administrator access required")
    return user


def _require_non_guest(request: Request) -> dict[str, Any]:
    """Return the principal, rejecting guest demo sessions.

    Used by endpoints that *write* durable state (review dispositions) or that
    list across a whole workspace — the two things a demo session must never do.

    Args:
        request: The incoming request with ``request.state.user`` populated.

    Returns:
        The authenticated principal.

    Raises:
        HTTPException: 403 when the principal is a guest demo session.
    """
    user = _require_current_user(request)
    if _is_guest_principal(user):
        raise HTTPException(status_code=403, detail=GUEST_WRITE_DENIED_DETAIL)
    return user


def _job_is_accessible(
    job: dict[str, Any],
    user: dict[str, Any] | None,
    scope: sharing.AccessScope | None = None,
) -> bool:
    # Deny access if no user is authenticated (except for guest jobs)
    if user is None:
        # Guest access applies to unowned jobs. Jobs persisted to the DB always
        # carry a tenant (jobs.tenant_id is NOT NULL — guest uploads join the
        # default workspace), so ownership, not tenancy, marks a guest job.
        owner_user_id = str(job.get("owner_user_id") or "")
        return not owner_user_id

    if _is_guest_principal(user):
        # A guest demo session may only reach jobs it created itself: flagged
        # ``guest``, belonging to no workspace. Every other job — including
        # those of other guests — stays invisible, so a leaked job id is useless.
        if not job.get("guest"):
            return False
        return str(job.get("owner_user_id") or "") == str(user.get("id") or "")

    owner_user_id = str(job.get("owner_user_id") or "")
    if owner_user_id and owner_user_id == str(user.get("id") or ""):
        return True

    if scope is None:
        with SessionLocal() as db:
            scope = sharing.access_scope(db, user)
    return _job_in_scope(job, scope)


def _job_in_scope(job: dict[str, Any], scope: sharing.AccessScope) -> bool:
    """Non-owner access: shared with the caller, or under a course they reach.

    Same-tenant users used to see every job, and admins every job in every
    organization. Professors now see their own and shared work; admins see
    their own organization's (application/services/sharing).
    """
    if str(job.get("id") or "") in scope.shared_job_ids:
        return True
    if scope.is_platform_admin:
        return True
    course_id = _assignment_course_id(job.get("assignment_id"))
    if course_id and course_id in scope.course_ids:
        return True
    tenant_id = str(job.get("tenant_id") or "")
    return bool(scope.is_admin and tenant_id and tenant_id == scope.tenant_id)


@functools.lru_cache(maxsize=4096)
def _lookup_assignment_course_id(assignment_id: str) -> str | None:
    """Course of an assignment (assignments never move between courses).

    A database error propagates, so it is not cached: a cached None after one
    dropped connection hid the assignment's analyses from its course's other
    instructors until the server restarted.
    """
    with SessionLocal() as db:
        return academic_access.course_id_for_assignment(db, assignment_id)


def _assignment_course_id(assignment_id: str | None) -> str | None:
    """Course of an assignment, or None when unknown or the lookup failed."""
    if not assignment_id:
        return None
    try:
        return _lookup_assignment_course_id(str(assignment_id))
    except SQLAlchemyError:
        logger.warning("Could not resolve course for assignment %s", assignment_id)
        return None


def _require_job_access(job_id: str, request: Request) -> dict[str, Any]:
    job = _get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    # Allow unauthenticated access for guest users
    user = getattr(request.state, "user", None)
    if not _job_is_accessible(job, user):
        raise HTTPException(status_code=404, detail="Job not found")

    return job


@app.middleware("http")
async def dashboard_auth_middleware(request: Request, call_next):
    """Authentication middleware for protected endpoints."""
    # Always allow OPTIONS requests for CORS preflight - let CORS middleware handle headers
    if request.method == "OPTIONS":
        return await call_next(request)

    path = request.url.path
    if not _should_require_auth(path):
        return await call_next(request)

    try:
        # Token decoding plus a user lookup: blocking database I/O that used to run
        # directly on the event loop for every authenticated request.
        user = await run_in_threadpool(_authenticate_request, request)
    except HTTPException as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    request.state.user = user
    request.state.user_id = user["id"]
    request.state.user_role = user["role"]
    request.state.tenant_id = user.get("tenant_id")

    # A guest demo session saves nothing: it may read its own results and
    # upload files, but no other write (review, setting, course, case) can be
    # attributed to a session that has no workspace behind it.
    if (
        _is_guest_principal(user)
        and request.method not in ("GET", "HEAD")
        and path not in GUEST_WRITE_EXEMPT_PATHS
    ):
        return JSONResponse(
            status_code=403,
            content={"detail": GUEST_WRITE_DENIED_DETAIL},
        )

    # The workspace's saved settings apply to this request only (API-key
    # principals included: they act for their workspace too).
    record = await run_in_threadpool(
        _load_tenant_settings_record, user.get("tenant_id")
    )
    overrides = _workspace_setting_overrides(record, user.get("tenant_id"))
    with workspace_overrides(overrides):
        return await call_next(request)


@app.get("/report/{job_id}/download", response_class=HTMLResponse)
async def download_report_html(request: Request, job_id: str):
    _require_job_access(job_id, request)
    _refresh_html_report_from_json(job_id)
    rp = _resolve_report_path(job_id, "report_path", "report.html")
    if not rp.exists():
        raise HTTPException(status_code=404, detail="Report file not found")
    return FileResponse(
        str(rp),
        media_type="text/html",
        headers={
            "Content-Disposition": f'inline; filename="integritydesk_report_{job_id}.html"'
        },
    )


@app.get("/report/{job_id}/download-json")
async def download_report_json(job_id: str, request: Request):
    _require_job_access(job_id, request)
    rp = _resolve_report_path(job_id, "report_json_path", "report.json")
    if not rp.exists():
        raise HTTPException(status_code=404, detail="Report file not found")
    return FileResponse(
        str(rp),
        media_type="application/json",
        filename=f"integritydesk_report_{job_id}.json",
    )


@app.get("/report/{job_id}/committee", response_class=HTMLResponse)
async def download_committee_report(request: Request, job_id: str):
    _require_job_access(job_id, request)
    rp = _resolve_report_path(job_id, "committee_report_path", "committee_report.html")
    if not rp.exists():
        raise HTTPException(status_code=404, detail="Committee report not found")
    return FileResponse(
        str(rp),
        media_type="text/html",
        headers={
            "Content-Disposition": (
                f'inline; filename="integritydesk_committee_report_{job_id}.html"'
            )
        },
    )


@app.get("/api/jobs/{job_id}/reports")
async def list_job_reports(job_id: str, request: Request):
    """List all generated reports for a job."""
    _require_job_access(job_id, request)
    with SessionLocal() as db:
        reports = (
            db.query(Report)
            .filter(Report.job_id == job_id)
            .order_by(Report.generated_at.desc())
            .all()
        )
        return JSONResponse(
            content={
                "reports": [
                    {
                        "id": r.id,
                        "report_type": r.report_type,
                        "format": r.format,
                        "status": r.status,
                        "file_path": r.file_path,
                        "file_size_bytes": r.file_size_bytes,
                        "generated_at": (
                            r.generated_at.isoformat() if r.generated_at else None
                        ),
                    }
                    for r in reports
                ]
            }
        )


@app.get("/report/{job_id}/download-pdf")
async def download_report_pdf(job_id: str, request: Request):
    """Generate and return a PDF version of the originality report.

    Checks the reports table for a cached PDF first. If not found, generates
    a new one, saves to disk, tracks in DB, and serves.
    """
    job = _require_job_access(job_id, request)

    # Check for cached PDF
    cached = _resolve_cached_report(job_id, "originality", "pdf")
    if cached:
        return FileResponse(
            str(cached),
            media_type="application/pdf",
            filename=f"integritydesk_report_{job_id}.pdf",
        )

    # Always regenerate HTML from JSON so report_id and all fields are current
    _refresh_html_report_from_json(job_id)

    rp = _resolve_report_path(job_id, "report_path", "report.html")
    if not rp.exists():
        raise HTTPException(status_code=404, detail="Report file not found")

    html_content = rp.read_text(encoding="utf-8")

    # Strip the in-page Download PDF / Print buttons — they make no sense in a PDF
    html_content = html_content.replace(
        'class="action-buttons no-print"',
        'class="action-buttons no-print" style="display:none"',
    )

    try:
        import weasyprint

        # base_url lets WeasyPrint resolve any relative asset references
        base_url = str(rp.parent.as_uri())
        pdf_bytes = weasyprint.HTML(string=html_content, base_url=base_url).write_pdf(
            stylesheets=[
                weasyprint.CSS(
                    string="""
                    @page {
                        size: A4;
                        margin: 15mm 12mm 18mm 12mm;
                        @bottom-center {
                            content: "Originality Report  ·  Page " counter(page) " of " counter(pages);
                            font-size: 9pt;
                            color: #64748b;
                        }
                    }
                    body { background: #fff !important; }
                    .shell { box-shadow: none !important; max-width: 100% !important; }
                    .no-print, .action-buttons { display: none !important; }
                    details.finding, .code-card, .sec { page-break-inside: auto; }
                    .code-tbl thead { display: table-header-group; }
                    .code-tbl tr { page-break-inside: avoid; }
                    summary::after { display: none !important; }
                    details > .finding-body { display: block !important; }
                    """
                )
            ]
        )

        # Cache PDF to disk and track in DB
        pdf_path = REPORTS_DIR / job_id / f"report_{job_id}.pdf"
        try:
            _atomic_write(pdf_path, pdf_bytes)
        except Exception as write_err:
            logger.warning("Failed to write PDF to disk for %s: %s", job_id, write_err)
        else:
            try:
                # The job's tenant: without it the row went to the first tenant.
                _persist_report_record(
                    job_id, "originality", "pdf", str(pdf_path), job.get("tenant_id")
                )
            except SQLAlchemyError:
                logger.warning("Failed to cache PDF report record for job %s", job_id)

        response = Response(content=pdf_bytes, media_type="application/pdf")
        response.headers["Content-Disposition"] = (
            f'attachment; filename="integritydesk_report_{job_id}.pdf"'
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    except ImportError:
        logger.warning(
            "weasyprint not available, returning print-ready HTML for %s", job_id
        )
        styled_html = html_content.replace(
            "</head>",
            """<style>
            @media print {
                body { background: #fff !important; }
                .shell { box-shadow: none !important; max-width: 100% !important; }
                .no-print, .action-buttons { display: none !important; }
                details > .finding-body { display: block !important; }
                details.finding, .code-card, .sec { page-break-inside: auto; }
                .code-tbl tr { page-break-inside: avoid; }
            }
            </style></head>""",
        )
        return Response(
            content=styled_html,
            media_type="text/html",
            headers={
                "Content-Disposition": f'attachment; filename="integritydesk_report_{job_id}.html"'
            },
        )
    except Exception as exc:
        logger.exception("PDF generation failed for %s", job_id)
        exc_detail = str(exc) or "no additional details"
        raise HTTPException(
            status_code=500,
            detail=(
                f"PDF generation failed ({type(exc).__name__}: {exc_detail}). "
                "Try using the Print button in your browser instead."
            ),
        )


#: Leading characters that make Excel, LibreOffice and Sheets read a cell as a
#: formula (OWASP "CSV injection").
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_text_cell(value: Any) -> str:
    """Text for a CSV cell that a spreadsheet will show rather than evaluate.

    Submission names come from students' own file and folder names, so a name
    like ``=HYPERLINK(...)`` ran as a formula when a professor opened the export.
    """
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_CSV_FORMULA_PREFIXES) else text


@app.get("/report/{job_id}/download-csv")
async def download_report_csv(job_id: str, request: Request):
    """Generate and return a CSV of similarity results for a job.

    The CSV is always built from the live job, then saved to disk and tracked in
    the DB. It used to be served from that saved copy, but it carries each
    pair's ``review_status``, so a professor who exported, then recorded
    decisions, got the old statuses back. Building it is cheap.
    """
    job = _require_job_access(job_id, request)
    results = job.get("results", [])
    if not results:
        raise HTTPException(status_code=404, detail="No results found for this job")

    # Generate CSV
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "file_a",
            "file_b",
            "similarity_score",
            "risk_level",
            "review_status",
            "ast_score",
            "fingerprint_score",
            "embedding_score",
            "ngram_score",
            "winnowing_score",
            "logic_flow_score",
        ]
    )
    for r in results:
        features = r.get("features", {})
        writer.writerow(
            [
                _csv_text_cell(r.get("file_a", "")),
                _csv_text_cell(r.get("file_b", "")),
                round(r.get("score", 0), 4),
                _csv_text_cell(r.get("risk_level", "")),
                _csv_text_cell(r.get("review_status", "")),
                round(features.get("ast", 0), 4),
                round(features.get("fingerprint", 0), 4),
                round(features.get("embedding", 0), 4),
                round(features.get("ngram", 0), 4),
                round(features.get("winnowing", 0), 4),
                round(features.get("logic_flow", 0), 4),
            ]
        )

    csv_content = buffer.getvalue()
    # With a byte-order mark, as the app's other CSV downloads: without one,
    # Excel reads the file in the local code page and garbles accented names.
    csv_bytes = csv_content.encode("utf-8-sig")

    # Cache CSV to disk and track in DB
    csv_path = REPORTS_DIR / job_id / f"report_{job_id}.csv"
    # Rebuilt on every download into the same file, so it is catalogued once;
    # each export used to add another row to the job's report list.
    already_catalogued = _resolve_cached_report(job_id, "originality", "csv")
    try:
        _atomic_write(csv_path, csv_bytes)
    except Exception as write_err:
        logger.warning("Failed to write CSV to disk for %s: %s", job_id, write_err)
    else:
        try:
            if not already_catalogued:
                # The job's tenant: without it the row went to the first tenant.
                _persist_report_record(
                    job_id, "originality", "csv", str(csv_path), job.get("tenant_id")
                )
        except SQLAlchemyError:
            logger.warning("Failed to cache CSV report record for job %s", job_id)

    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="integritydesk_report_{job_id}.csv"'
        },
    )


def _build_ai_originality_report_html(job: dict[str, Any]) -> str:
    """Build a Turnitin-grade printable AI Detector originality report."""
    from src.backend.infrastructure.ai_report_generator import (
        build_ai_originality_report_html,
    )

    return build_ai_originality_report_html(job)


@app.get("/report/{job_id}/ai-originality-pdf")
async def download_ai_originality_pdf(job_id: str, request: Request):
    job = _require_job_access(job_id, request)
    if job.get("job_type") != "ai_detector":
        raise HTTPException(status_code=404, detail="AI Detector report not found")

    html_content = _build_ai_originality_report_html(job)
    try:
        import weasyprint

        # WeasyPrint 60+ returns bytes directly from write_pdf()
        pdf_bytes = weasyprint.HTML(string=html_content).write_pdf()
        response = Response(content=pdf_bytes, media_type="application/pdf")
    except Exception as exc:
        logger.warning("AI originality PDF fallback for %s: %s", job_id, exc)
        response = Response(
            content=_minimal_pdf_bytes(f"Originality Report {job_id}"),
            media_type="application/pdf",
        )

    response.headers["Content-Disposition"] = (
        f"attachment; filename=integritydesk_originality_report_{job_id}.pdf"
    )
    return response


def _pdf_escape(value: Any) -> str:
    """Escape text for a simple PDF content stream."""
    return str(value).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _format_report_percent(value: Any, scale: bool = True) -> str:
    """Format benchmark values as report-ready percentages."""
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return "N/A"
    if scale:
        numeric *= 100
    return f"{numeric:.1f}%"


def _format_report_number(value: Any, digits: int = 3) -> str:
    """Format numeric values for the benchmark report."""
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "N/A"


def _benchmark_tool_display_name(tool_id: str) -> str:
    """Return a stable human-readable benchmark tool name."""
    metadata = BENCHMARK_TOOL_METADATA.get(str(tool_id).lower(), {})
    return str(metadata.get("name") or tool_id)


def _metric_action(metric: str, value: float) -> str:
    """Return actionable guidance for a benchmark metric value."""
    if metric == "precision":
        if value < 0.85:
            return (
                "False positives are the priority. Raise the decision threshold, "
                "suppress boilerplate/templates, and require agreement from at least "
                "two independent engines before high-risk flags."
            )
        return "Precision is usable. Preserve current negative filters while tuning recall."
    if metric == "recall":
        if value < 0.85:
            return (
                "Known plagiarism is being missed. Lower candidate retrieval cutoffs, "
                "strengthen renamed and structural clone handling, and rerank a wider "
                "shortlist with heavier engines."
            )
        return "Recall is usable. Keep the broad candidate path while reducing noisy matches."
    if metric == "f1_score":
        if value < 0.85:
            return (
                "The precision/recall tradeoff is not calibrated. Run threshold sweeps "
                "on the labeled holdout and optimize F1 and PlagDet together."
            )
        return "F1 is strong enough for a baseline. Validate again on harder negatives."
    if metric == "false_positive_rate":
        if value > 0.05:
            return (
                "False positive rate is above the preferred review threshold. Add starter-code "
                "filters, common-library suppression, and stricter high-confidence gates."
            )
        return "False positive rate is controlled. Keep this guardrail in regression checks."
    if metric == "auc_pr":
        if value < 0.85:
            return (
                "Ranking quality is weak. Tune fusion weights with PR-AUC and add hard "
                "negative pairs that look structurally similar but are independently written."
            )
        return "Ranking quality is good. Use PR-AUC as a regression metric."
    if metric == "top_10_retrieval":
        if value < 0.90:
            return (
                "True positives are not consistently near the top. Improve cheap lexical/AST "
                "retrieval before expensive reranking."
            )
        return "Top-10 retrieval is healthy. Keep it as a candidate-stage acceptance check."
    if metric == "granularity":
        if value > 1.10:
            return (
                "Detections may be split into too many fragments. Merge adjacent or overlapping "
                "evidence spans for the same file pair."
            )
        return (
            "Granularity is close to ideal. Keep one coherent detection per true pair."
        )
    if metric == "avg_runtime_seconds":
        if value > 0.5:
            return (
                "Runtime is expensive for iterative benchmarking. Cache parsing/tokenization and "
                "run embeddings or execution checks only on shortlisted pairs."
            )
        return "Runtime is suitable for tight benchmark iteration."
    return "Track this value across benchmark runs and investigate regressions."


def _build_detailed_evaluation_scorecard(payload: dict[str, Any]) -> dict[str, Any]:
    """Build a comprehensive evaluation scorecard with visual elements and detailed analysis."""
    pair_results = payload.get("pair_results") or []
    evaluation = payload.get("evaluation") or {}
    tool_timings = payload.get("tool_timings") or {}
    dataset_name = (
        payload.get("datasetName") or payload.get("dataset_name") or "Benchmark Dataset"
    )
    generated_at = payload.get("runAt") or datetime.now(timezone.utc).isoformat()
    benchmark_type = payload.get("benchmark_type") or "tool_comparison"
    total_submissions = payload.get("total_submissions", 0)
    total_pairs = payload.get("total_pairs", 0)

    # Extract valid evaluations
    valid_evaluations = {
        tool: metrics
        for tool, metrics in evaluation.items()
        if isinstance(metrics, dict) and not metrics.get("error")
    }

    # Create scorecard structure
    scorecard = {
        "metadata": {
            "title": "IntegrityDesk Detailed Evaluation Scorecard",
            "dataset": dataset_name,
            "generated_at": generated_at,
            "benchmark_type": benchmark_type,
            "total_submissions": total_submissions,
            "total_pairs": total_pairs,
            "tools_evaluated": len(valid_evaluations),
        },
        "executive_summary": _build_executive_summary(valid_evaluations),
        "performance_metrics": _build_performance_metrics(valid_evaluations),
        "tool_comparison": _build_tool_comparison(valid_evaluations, tool_timings),
        "risk_assessment": _build_risk_assessment(valid_evaluations),
        "recommendations": _build_recommendations(valid_evaluations),
        "detailed_breakdown": _build_detailed_breakdown(
            pair_results, valid_evaluations
        ),
    }

    return scorecard


def _build_executive_summary(evaluations: dict[str, Any]) -> dict[str, Any]:
    """Build executive summary section."""
    if not evaluations:
        return {"status": "No valid evaluations available"}

    # Find best performing tool
    best_tool = max(evaluations.keys(), key=lambda t: evaluations[t].get("f1_score", 0))

    best_metrics = evaluations[best_tool]
    plagdet = best_metrics.get("plagdet", 0)
    f1_score = best_metrics.get("f1_score", 0)
    precision = best_metrics.get("precision", 0)
    recall = best_metrics.get("recall", 0)

    # Determine overall status
    if f1_score >= 0.9 and plagdet >= 0.9:
        status = "Excellent"
        status_color = "green"
        status_description = "Ready for production use with high confidence"
    elif f1_score >= 0.8 and plagdet >= 0.8:
        status = "Good"
        status_color = "blue"
        status_description = "Suitable for most academic integrity workflows"
    elif f1_score >= 0.7:
        status = "Needs Improvement"
        status_color = "yellow"
        status_description = "Functional but requires threshold tuning"
    else:
        status = "Critical Issues"
        status_color = "red"
        status_description = "Significant optimization required before use"

    return {
        "status": status,
        "status_color": status_color,
        "status_description": status_description,
        "best_tool": _benchmark_tool_display_name(best_tool),
        "key_metrics": {
            "plagdet": round(plagdet, 3),
            "f1_score": round(f1_score, 3),
            "precision": round(precision, 3),
            "recall": round(recall, 3),
        },
        "tools_compared": len(evaluations),
        "confidence_level": _calculate_confidence_level(best_metrics),
    }


def _build_performance_metrics(evaluations: dict[str, Any]) -> dict[str, Any]:
    """Build detailed performance metrics section."""
    metrics_data = {}

    for tool_name, metrics in evaluations.items():
        display_name = _benchmark_tool_display_name(tool_name)
        metrics_data[display_name] = {
            "primary_metrics": {
                "plagdet": {
                    "value": round(metrics.get("plagdet", 0), 3),
                    "description": "Primary PAN evaluation score",
                    "target": ">= 0.90",
                    "weight": "high",
                },
                "f1_score": {
                    "value": round(metrics.get("f1_score", 0), 3),
                    "description": "Balanced precision and recall",
                    "target": ">= 0.85",
                    "weight": "high",
                },
                "precision": {
                    "value": round(metrics.get("precision", 0), 3),
                    "description": "Accuracy of plagiarism flags",
                    "target": ">= 0.90",
                    "weight": "high",
                },
                "recall": {
                    "value": round(metrics.get("recall", 0), 3),
                    "description": "Detection of true plagiarism",
                    "target": ">= 0.90",
                    "weight": "high",
                },
            },
            "secondary_metrics": {
                "granularity": {
                    "value": round(metrics.get("granularity", 1.0), 3),
                    "description": "Detection fragmentation (closer to 1.0 is better)",
                    "target": "<= 1.05",
                    "weight": "medium",
                },
                "auc_pr": {
                    "value": round(metrics.get("auc_pr", 0), 3),
                    "description": "Ranking quality across all thresholds",
                    "target": ">= 0.85",
                    "weight": "medium",
                },
                "false_positive_rate": {
                    "value": round(metrics.get("false_positive_rate", 0), 3),
                    "description": "Rate of false plagiarism flags",
                    "target": "<= 0.05",
                    "weight": "medium",
                },
                "top_10_retrieval": {
                    "value": round(metrics.get("top_10_retrieval", 0), 3),
                    "description": "True positives in top 10 results",
                    "target": ">= 0.90",
                    "weight": "medium",
                },
                "avg_runtime_seconds": {
                    "value": round(metrics.get("avg_runtime_seconds", 0), 3),
                    "description": "Average processing time per pair",
                    "target": "<= 0.50",
                    "weight": "low",
                },
            },
        }

    return metrics_data


def _build_tool_comparison(
    evaluations: dict[str, Any], tool_timings: dict[str, float]
) -> dict[str, Any]:
    """Build tool comparison section."""
    comparison_data = []

    # Tool logo mapping
    tool_logos = {
        "moss": "https://theory.stanford.edu/~aiken/moss/mosslogo.gif",
        "jplag": "https://github.com/jplag/JPlag/raw/main/core/src/main/resources/de/jplag/logo-dark.png",
        "dolos": "https://avatars.githubusercontent.com/u/40892657?s=48&v=4",
        "pmd": "https://raw.githubusercontent.com/pmd/pmd/main/docs/images/logo/pmd-logo-300px.png",
        "nicad": None,
        "sherlock": None,
        "integritydesk": "data:image/svg+xml;base64,PHN2ZyB3aWR0aD0iMzIiIGhlaWdodD0iMzIiIHZpZXdCb3g9IjAgMCAzMiAzMiIgZmlsbD0ibm9uZSIgeG1sbnM9Imh0dHA6Ly93d3cudzMub3JnLzIwMDAvc3ZnIj4KPHJlY3Qgd2lkdGg9IjMyIiBoZWlnaHQ9IjMyIiByeD0iOCIgZmlsbD0iIzcwM0FFRCIvPgo8dGV4dCB4PSIxNiIgeT0iMjAiIGZvbnQtZmFtaWx5PSJBcmlhbCwgc2Fucy1zZXJpZiIgZm9udC1zaXplPSIxNCIgZmlsbD0id2hpdGUiIHRleHQtYW5jaG9yPSJtaWRkbGUiPkQ8L3RleHQ+Cjwvc3ZnPg==",
    }

    for tool_name, metrics in evaluations.items():
        display_name = _benchmark_tool_display_name(tool_name)
        runtime = tool_timings.get(tool_name, 0)
        logo_url = tool_logos.get(tool_name.lower())

        tool_data = {
            "tool_name": display_name,
            "logo_url": logo_url,
            "metrics": {
                "f1_score": round(metrics.get("f1_score", 0), 3),
                "precision": round(metrics.get("precision", 0), 3),
                "recall": round(metrics.get("recall", 0), 3),
                "plagdet": round(metrics.get("plagdet", 0), 3),
                "runtime_seconds": round(runtime, 2),
            },
            "performance_tier": _calculate_performance_tier(metrics),
            "strengths": _identify_tool_strengths(metrics),
            "weaknesses": _identify_tool_weaknesses(metrics),
        }
        comparison_data.append(tool_data)

    # Sort by F1 score
    comparison_data.sort(key=lambda x: x["metrics"]["f1_score"], reverse=True)

    return {
        "tools": comparison_data,
        "summary": {
            "best_overall": (
                comparison_data[0]["tool_name"] if comparison_data else "N/A"
            ),
            "fastest": (
                min(comparison_data, key=lambda x: x["metrics"]["runtime_seconds"])[
                    "tool_name"
                ]
                if comparison_data
                else "N/A"
            ),
            "most_accurate": (
                max(comparison_data, key=lambda x: x["metrics"]["f1_score"])[
                    "tool_name"
                ]
                if comparison_data
                else "N/A"
            ),
        },
    }


def _build_risk_assessment(evaluations: dict[str, Any]) -> dict[str, Any]:
    """Build risk assessment section."""
    if not evaluations:
        return {"overall_risk": "high", "issues": ["No evaluation data available"]}

    # Use the best performing tool for risk assessment
    best_tool = max(evaluations.keys(), key=lambda t: evaluations[t].get("f1_score", 0))
    metrics = evaluations[best_tool]

    risks = []
    risk_level = "low"

    # Precision risk
    precision = metrics.get("precision", 0)
    if precision < 0.8:
        risks.append(
            {
                "severity": "high",
                "category": "False Positives",
                "description": f"High false positive rate ({(1-precision)*100:.1f}%) may overwhelm reviewers",
                "impact": "Reduced reviewer efficiency and trust",
                "recommendation": "Increase decision threshold and require multi-engine agreement",
            }
        )
        risk_level = "high"
    elif precision < 0.9:
        risks.append(
            {
                "severity": "medium",
                "category": "False Positives",
                "description": "Moderate false positive rate may require additional review",
                "impact": "Increased manual review workload",
                "recommendation": "Fine-tune threshold for better precision/recall balance",
            }
        )
        if risk_level == "low":
            risk_level = "medium"

    # Recall risk
    recall = metrics.get("recall", 0)
    if recall < 0.8:
        risks.append(
            {
                "severity": "high",
                "category": "Missed Plagiarism",
                "description": f"High miss rate ({(1-recall)*100:.1f}%) means plagiarism may go undetected",
                "impact": "Academic integrity compromised",
                "recommendation": "Lower candidate thresholds and enhance clone detection",
            }
        )
        risk_level = "high"
    elif recall < 0.9:
        risks.append(
            {
                "severity": "medium",
                "category": "Missed Plagiarism",
                "description": "Some plagiarism cases may be missed",
                "impact": "Partial coverage of academic integrity threats",
                "recommendation": "Expand detection scope for edge cases",
            }
        )
        if risk_level == "low":
            risk_level = "medium"

    # Runtime risk
    runtime = metrics.get("avg_runtime_seconds", 0)
    if runtime > 2.0:
        risks.append(
            {
                "severity": "medium",
                "category": "Performance",
                "description": f"Slow processing ({runtime:.2f}s per pair) may impact scalability",
                "impact": "Limited to smaller assignments or slower workflows",
                "recommendation": "Optimize processing pipeline and enable caching",
            }
        )
        if risk_level == "low":
            risk_level = "medium"

    # Granularity risk
    granularity = metrics.get("granularity", 1.0)
    if granularity > 1.2:
        risks.append(
            {
                "severity": "low",
                "category": "User Experience",
                "description": f"Over-fragmented detections (granularity: {granularity:.2f})",
                "impact": "Reviewers see multiple alerts for same plagiarism case",
                "recommendation": "Merge adjacent/overlapping evidence spans",
            }
        )

    return {
        "overall_risk": risk_level,
        "risk_count": len(risks),
        "risks": risks,
        "mitigation_strategy": _generate_mitigation_strategy(risks, metrics),
    }


def _build_recommendations(evaluations: dict[str, Any]) -> list[dict[str, Any]]:
    """Build recommendations section."""
    if not evaluations:
        return [
            {
                "priority": "high",
                "category": "System",
                "recommendation": "Run benchmark evaluation to generate recommendations",
            }
        ]

    recommendations = []

    # Use best performing tool for analysis
    best_tool = max(evaluations.keys(), key=lambda t: evaluations[t].get("f1_score", 0))
    metrics = evaluations[best_tool]

    # Precision recommendations
    precision = metrics.get("precision", 0)
    if precision < 0.85:
        recommendations.append(
            {
                "priority": "high",
                "category": "Threshold Tuning",
                "recommendation": "Increase the decision threshold to reduce false positives",
                "expected_impact": f"Could improve precision by {(0.9-precision)*100:.1f}%",
                "implementation_effort": "medium",
            }
        )

    # Recall recommendations
    recall = metrics.get("recall", 0)
    if recall < 0.85:
        recommendations.append(
            {
                "priority": "high",
                "category": "Detection Coverage",
                "recommendation": "Lower candidate retrieval thresholds and enhance similarity detection",
                "expected_impact": f"Could improve recall by {(0.9-recall)*100:.1f}%",
                "implementation_effort": "high",
            }
        )

    # Runtime recommendations
    runtime = metrics.get("avg_runtime_seconds", 0)
    if runtime > 1.0:
        recommendations.append(
            {
                "priority": "medium",
                "category": "Performance Optimization",
                "recommendation": "Implement result caching and optimize processing pipeline",
                "expected_impact": f"Could reduce runtime by {runtime*0.5:.1f}s per pair",
                "implementation_effort": "medium",
            }
        )

    # AUC-PR recommendations
    auc_pr = metrics.get("auc_pr", 0)
    if auc_pr < 0.85:
        recommendations.append(
            {
                "priority": "medium",
                "category": "Ranking Quality",
                "recommendation": "Tune fusion weights with PR-AUC as optimization objective",
                "expected_impact": f"Could improve ranking quality by {(0.9-auc_pr)*100:.1f}%",
                "implementation_effort": "high",
            }
        )

    # Default recommendations if none above apply
    if not recommendations:
        recommendations.append(
            {
                "priority": "low",
                "category": "Monitoring",
                "recommendation": "Continue regular benchmark evaluations to track performance trends",
                "expected_impact": "Maintain current performance levels",
                "implementation_effort": "low",
            }
        )

    return recommendations


def _build_detailed_breakdown(
    pair_results: list[dict[str, Any]], evaluations: dict[str, Any]
) -> dict[str, Any]:
    """Build detailed breakdown section."""
    if not pair_results:
        return {
            "available": False,
            "message": "No pair results available for detailed analysis",
        }

    # Analyze top false positives and false negatives
    false_positives = []
    false_negatives = []
    true_positives = []
    true_negatives = []

    for pair in pair_results:
        ground_truth = pair.get("ground_truth_label", 0)
        tool_results = pair.get("tool_results", [])

        # Use the best tool for analysis
        best_tool_result = None
        if evaluations:
            best_tool = max(
                evaluations.keys(), key=lambda t: evaluations[t].get("f1_score", 0)
            )
            best_tool_result = next(
                (tr for tr in tool_results if tr.get("tool") == best_tool), None
            )

        if best_tool_result:
            predicted_score = best_tool_result.get("score", 0)
            predicted_positive = predicted_score >= 0.5  # Assuming 0.5 threshold

            if ground_truth == 1 and predicted_positive:
                true_positives.append(
                    {
                        "file_a": pair.get("file_a", ""),
                        "file_b": pair.get("file_b", ""),
                        "score": round(predicted_score, 3),
                        "label": pair.get("label", ""),
                    }
                )
            elif ground_truth == 1 and not predicted_positive:
                false_negatives.append(
                    {
                        "file_a": pair.get("file_a", ""),
                        "file_b": pair.get("file_b", ""),
                        "score": round(predicted_score, 3),
                        "label": pair.get("label", ""),
                    }
                )
            elif ground_truth == 0 and predicted_positive:
                false_positives.append(
                    {
                        "file_a": pair.get("file_a", ""),
                        "file_b": pair.get("file_b", ""),
                        "score": round(predicted_score, 3),
                        "label": pair.get("label", ""),
                    }
                )
            elif ground_truth == 0 and not predicted_positive:
                true_negatives.append(
                    {
                        "file_a": pair.get("file_a", ""),
                        "file_b": pair.get("file_b", ""),
                        "score": round(predicted_score, 3),
                        "label": pair.get("label", ""),
                    }
                )

    # Sort by score for most interesting cases
    false_positives.sort(key=lambda x: x["score"], reverse=True)
    false_negatives.sort(key=lambda x: x["score"])

    return {
        "available": True,
        "summary": {
            "total_pairs": len(pair_results),
            "true_positives": len(true_positives),
            "true_negatives": len(true_negatives),
            "false_positives": len(false_positives),
            "false_negatives": len(false_negatives),
        },
        "top_false_positives": false_positives[
            :10
        ],  # Top 10 most confident false positives
        "top_false_negatives": false_negatives[:10],  # Top 10 most missed true cases
        "confusion_matrix": {
            "predicted_positive_actual_positive": len(true_positives),
            "predicted_positive_actual_negative": len(false_positives),
            "predicted_negative_actual_positive": len(false_negatives),
            "predicted_negative_actual_negative": len(true_negatives),
        },
    }


def _calculate_confidence_level(metrics: dict[str, Any]) -> str:
    """Calculate confidence level based on metric stability and sample size."""
    plagdet = metrics.get("plagdet", 0)
    sample_size = metrics.get("sample_size", 0)

    if plagdet >= 0.9 and sample_size >= 100:
        return "High"
    elif plagdet >= 0.8 and sample_size >= 50:
        return "Medium"
    elif plagdet >= 0.7:
        return "Low"
    else:
        return "Very Low"


def _calculate_performance_tier(metrics: dict[str, Any]) -> str:
    """Calculate performance tier for a tool."""
    f1_score = metrics.get("f1_score", 0)

    if f1_score >= 0.9:
        return "Excellent"
    elif f1_score >= 0.8:
        return "Good"
    elif f1_score >= 0.7:
        return "Fair"
    else:
        return "Poor"


def _identify_tool_strengths(metrics: dict[str, Any]) -> list[str]:
    """Identify strengths of a tool based on its metrics."""
    strengths = []

    if metrics.get("precision", 0) >= 0.9:
        strengths.append("Excellent precision - very few false positives")
    if metrics.get("recall", 0) >= 0.9:
        strengths.append("Excellent recall - catches most plagiarism")
    if metrics.get("auc_pr", 0) >= 0.9:
        strengths.append("Strong ranking quality across all thresholds")
    if metrics.get("top_10_retrieval", 0) >= 0.9:
        strengths.append("Effective at surfacing true positives early")
    if metrics.get("avg_runtime_seconds", 1) <= 0.5:
        strengths.append("Fast processing for real-time use")
    if metrics.get("granularity", 1.1) <= 1.05:
        strengths.append("Clean, consolidated detections")

    return strengths if strengths else ["Consistent baseline performance"]


def _identify_tool_weaknesses(metrics: dict[str, Any]) -> list[str]:
    """Identify weaknesses of a tool based on its metrics."""
    weaknesses = []

    if metrics.get("precision", 1) < 0.8:
        weaknesses.append("High false positive rate may overwhelm reviewers")
    if metrics.get("recall", 1) < 0.8:
        weaknesses.append("Misses significant amount of actual plagiarism")
    if metrics.get("auc_pr", 1) < 0.8:
        weaknesses.append("Poor ranking - true cases don't appear early in results")
    if metrics.get("false_positive_rate", 0) > 0.1:
        weaknesses.append("Too many clean pairs flagged as suspicious")
    if metrics.get("avg_runtime_seconds", 0) > 2.0:
        weaknesses.append("Slow processing may limit scalability")
    if metrics.get("granularity", 1) > 1.2:
        weaknesses.append("Over-fragmented detections create review noise")

    return weaknesses if weaknesses else ["No major weaknesses identified"]


def _generate_mitigation_strategy(
    risks: list[dict[str, Any]], metrics: dict[str, Any]
) -> str:
    """Generate an overall mitigation strategy."""
    if not risks:
        return "Current configuration appears stable. Continue monitoring performance."

    high_risks = [r for r in risks if r["severity"] == "high"]
    if high_risks:
        return "Address high-priority risks immediately. Focus on threshold calibration and multi-engine agreement requirements."

    medium_risks = [r for r in risks if r["severity"] == "medium"]
    if medium_risks:
        return "Address medium-priority issues through iterative tuning. Consider performance optimizations for better scalability."

    return "Minor adjustments may improve user experience. Focus on monitoring and trend analysis."


def _build_benchmark_report_lines(payload: dict[str, Any]) -> list[str]:
    """Build a detailed, professional benchmark report from a benchmark payload."""
    pair_results = payload.get("pair_results") or []
    summary = payload.get("summary") or {}
    evaluation = payload.get("evaluation") or {}
    tool_scores = payload.get("tool_scores") or {}
    dataset_name = (
        payload.get("datasetName") or summary.get("dataset_name") or "Benchmark"
    )
    generated_at = payload.get("runAt") or datetime.now(timezone.utc).isoformat()
    benchmark_type = payload.get("benchmark_type") or payload.get("benchmarkMode") or ""
    requested_tools = payload.get("requested_tools") or list(tool_scores.keys())

    valid_eval = {
        tool: metrics
        for tool, metrics in evaluation.items()
        if isinstance(metrics, dict) and not metrics.get("error")
    }
    primary_tool = "integritydesk" if "integritydesk" in valid_eval else None
    if not primary_tool and valid_eval:
        primary_tool = next(iter(valid_eval.keys()))
    primary_metrics = valid_eval.get(primary_tool or "", {})

    lines: list[str] = [
        f"IntegrityDesk Benchmark Report - {dataset_name}",
        "",
        "Executive Summary",
        f"Generated: {generated_at}",
        f"Benchmark type: {benchmark_type or 'tool comparison'}",
        f"Dataset: {dataset_name}",
        f"Pairs tested: {summary.get('pairs_tested', len(pair_results))}",
        f"Tools completed: {summary.get('tools_compared', len(tool_scores))}",
        f"Ground truth available: {'yes' if payload.get('has_ground_truth') else 'no'}",
        "",
    ]

    if primary_metrics:
        f1 = float(
            primary_metrics.get("f1_score") or primary_metrics.get("best_f1") or 0
        )
        precision = float(primary_metrics.get("precision") or 0)
        recall = float(primary_metrics.get("recall") or 0)
        fpr = float(primary_metrics.get("false_positive_rate") or 0)
        lines.extend(
            [
                "Primary Finding",
                (
                    f"{_benchmark_tool_display_name(primary_tool)} scored "
                    f"{_format_report_percent(primary_metrics.get('plagdet', f1))} PlagDet, "
                    f"{_format_report_percent(f1)} F1, "
                    f"{_format_report_percent(precision)} precision, "
                    f"{_format_report_percent(recall)} recall, and "
                    f"{_format_report_percent(fpr)} false positive rate."
                ),
                "",
            ]
        )
        if precision < 0.85:
            lines.append(
                "Main risk: false positives are too high for trusted review workflows."
            )
        elif recall < 0.85:
            lines.append("Main risk: known plagiarism pairs are being missed.")
        elif f1 < 0.85:
            lines.append("Main risk: threshold calibration needs more work.")
        else:
            lines.append(
                "Main result: the detector is suitable as a baseline for regression tracking."
            )
        lines.append("")

        metric_integrity = primary_metrics.get("metric_integrity") or {}
        split_protocol = primary_metrics.get("split_protocol") or {}
        confidence_intervals = primary_metrics.get("confidence_intervals") or {}
        benchmark_trust = primary_metrics.get(
            "benchmark_trust"
        ) or metric_integrity.get("benchmark_trust", {})
        heldout_confusion = metric_integrity.get("heldout_confusion_matrix") or {}
        fixed_threshold_metrics = primary_metrics.get("fixed_threshold_metrics") or {}
        trust_level = benchmark_trust.get("grade", "limited")
        lines.extend(
            [
                "Score Trust and Error Audit",
                f"Trust level: {trust_level}",
                f"Trust score: {benchmark_trust.get('score', 'N/A')}/100",
                (
                    "Protocol: "
                    + (
                        "stratified calibration/holdout"
                        if split_protocol.get("protocol")
                        == "deterministic_stratified_calibration_holdout"
                        else (
                            "locked fixed-threshold evaluation"
                            if split_protocol.get("protocol")
                            == "locked_full_sample_evaluation"
                            else "fallback evaluation without separate holdout"
                        )
                    )
                ),
                (
                    f"Held-out labels: {split_protocol.get('holdout_positive_pairs', 0)} "
                    f"positive and {split_protocol.get('holdout_negative_pairs', 0)} negative pairs"
                ),
                f"Optimized threshold: {_format_report_number(primary_metrics.get('best_threshold'), 2)}",
                (
                    f"Held-out F1: {_format_report_number(metric_integrity.get('heldout_f1', f1), 3)}; "
                    f"fixed {_format_report_number(primary_metrics.get('fixed_threshold'), 2)} F1: "
                    f"{_format_report_number(metric_integrity.get('fixed_threshold_f1', fixed_threshold_metrics.get('f1_score')), 3)}"
                ),
                (
                    "Held-out confusion matrix: "
                    f"TP {heldout_confusion.get('tp', 0)}, FP {heldout_confusion.get('fp', 0)}, "
                    f"TN {heldout_confusion.get('tn', 0)}, FN {heldout_confusion.get('fn', 0)}"
                ),
            ]
        )
        if confidence_intervals.get("available") and confidence_intervals.get("f1"):
            f1_interval = confidence_intervals["f1"]
            lines.append(
                "95% bootstrap F1 confidence interval: "
                f"{_format_report_number(f1_interval.get('ci_lower'), 3)}-"
                f"{_format_report_number(f1_interval.get('ci_upper'), 3)}"
            )
        else:
            lines.append(
                "Confidence interval: unavailable; use a larger labeled holdout to "
                "narrow uncertainty before making certification claims."
            )
        lines.append(
            "Interpretation: precision drops when clean pairs are above threshold; "
            "recall drops when labeled plagiarism pairs are below threshold."
        )
        lines.append("")

        tuning = primary_metrics.get("tuning_recommendations") or {}
        tuning_changes = tuning.get("config_changes") or []
        if tuning.get("available"):
            lines.extend(
                [
                    "Engine Tuning Plan",
                    str(tuning.get("summary") or ""),
                    f"Config file: {tuning.get('config_file', 'src/backend/engines/engine_weights.yaml')}",
                ]
            )
            for action in tuning.get("actions") or []:
                lines.append(
                    f"- {action.get('title', 'Action')}: {action.get('detail', '')}"
                )
            if tuning_changes:
                lines.append("Proposed YAML edits:")
                for change in tuning_changes:
                    lines.append(
                        f"- {change.get('path')}: {change.get('current')} -> "
                        f"{change.get('proposed')} ({change.get('reason', '')})"
                    )
            lines.append("")

    if requested_tools:
        lines.extend(["Tool Coverage"])
        for tool in requested_tools:
            meta = tool_scores.get(tool, {})
            status = "failed" if meta.get("error") else "completed"
            runtime = _format_report_number(meta.get("runtime_seconds"), 3)
            pairs = meta.get("pairs", 0)
            lines.append(
                f"- {_benchmark_tool_display_name(tool)}: {status}; {pairs} pairs; "
                f"{runtime}s total runtime"
            )
            if meta.get("error"):
                lines.append(f"  Error: {meta.get('error')}")
        lines.append("")

    if valid_eval:
        lines.extend(["Metric Scorecard"])
        for tool, metrics in valid_eval.items():
            lines.append(f"{_benchmark_tool_display_name(tool)}")
            score_rows = [
                ("PlagDet", "plagdet", True),
                ("Precision", "precision", True),
                ("Recall", "recall", True),
                ("F1 Score", "f1_score", True),
                ("False Positive Rate", "false_positive_rate", True),
                ("AUC-PR", "auc_pr", True),
                ("Top-10 Retrieval", "top_10_retrieval", True),
                ("Granularity", "granularity", False),
                ("Avg Runtime Seconds", "avg_runtime_seconds", False),
            ]
            for label, key, as_percent in score_rows:
                value = metrics.get(key)
                if value is None and key == "f1_score":
                    value = metrics.get("best_f1")
                if value is None:
                    continue
                display = (
                    _format_report_percent(value)
                    if as_percent
                    else _format_report_number(value, 3)
                )
                lines.append(f"- {label}: {display}")
            lines.append("")

    if primary_metrics:
        lines.extend(["Detailed Improvement Guide"])
        guide_metrics = [
            ("precision", "Precision"),
            ("recall", "Recall"),
            ("f1_score", "F1 Score"),
            ("false_positive_rate", "False Positive Rate"),
            ("auc_pr", "AUC-PR"),
            ("top_10_retrieval", "Top-10 Retrieval"),
            ("granularity", "Granularity"),
            ("avg_runtime_seconds", "Runtime"),
        ]
        for key, label in guide_metrics:
            value = primary_metrics.get(key)
            if value is None and key == "f1_score":
                value = primary_metrics.get("best_f1")
            if value is None:
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            lines.append(f"{label}: {_metric_action(key, numeric)}")
        contribution = primary_metrics.get("engine_contribution") or {}
        if contribution:
            top_contributors = sorted(
                contribution.items(), key=lambda item: float(item[1] or 0), reverse=True
            )[:4]
            rendered = ", ".join(
                f"{name} {_format_report_percent(value)}"
                for name, value in top_contributors
            )
            lines.append(f"Engine contribution focus: {rendered}.")
        warnings = (primary_metrics.get("metric_integrity") or {}).get("warnings") or []
        if warnings:
            lines.append("Metric integrity warnings:")
            lines.extend(f"- {warning}" for warning in warnings)
        lines.append("")

    if payload.get("benchmark_quality"):
        quality = payload["benchmark_quality"]
        lines.extend(
            [
                "Dataset Quality Notes",
                f"Certification level: {quality.get('certification_level', 'unknown')}",
                f"Quality score: {_format_report_percent(quality.get('score_percent'), scale=False)}",
                f"Pair count: {quality.get('pair_count', 'N/A')}",
                f"Positive pairs: {quality.get('positive_pairs', 'N/A')}",
                f"Negative pairs: {quality.get('negative_pairs', 'N/A')}",
                "",
            ]
        )

    if primary_metrics and pair_results:
        threshold = _coerce_float(primary_metrics.get("best_threshold"), 0.5)
        labeled_rows = []
        for pair in pair_results:
            if pair.get("ground_truth_label") is None:
                continue
            tool_result = next(
                (
                    result
                    for result in pair.get("tool_results") or []
                    if result.get("tool") == primary_tool
                ),
                None,
            )
            if not tool_result:
                continue
            score = _coerce_float(tool_result.get("score"))
            actual = int(pair.get("ground_truth_label") or 0) >= 2
            predicted = score >= threshold
            labeled_rows.append(
                {
                    "pair": pair,
                    "score": score,
                    "actual": actual,
                    "predicted": predicted,
                }
            )

        if labeled_rows:
            false_positives = sorted(
                [row for row in labeled_rows if not row["actual"] and row["predicted"]],
                key=lambda row: row["score"],
                reverse=True,
            )[:5]
            false_negatives = sorted(
                [row for row in labeled_rows if row["actual"] and not row["predicted"]],
                key=lambda row: row["score"],
            )[:5]
            lines.extend(["Error Examples"])
            if false_positives:
                lines.append("False positives: clean pairs above threshold.")
                for row in false_positives:
                    pair = row["pair"]
                    lines.append(
                        f"- {pair.get('label', 'Pair')}: {pair.get('file_a', '')} vs "
                        f"{pair.get('file_b', '')}; score {_format_report_percent(row['score'])}"
                    )
            else:
                lines.append("False positives: none in labeled pair rows.")
            if false_negatives:
                lines.append("False negatives: plagiarism pairs below threshold.")
                for row in false_negatives:
                    pair = row["pair"]
                    lines.append(
                        f"- {pair.get('label', 'Pair')}: {pair.get('file_a', '')} vs "
                        f"{pair.get('file_b', '')}; score {_format_report_percent(row['score'])}"
                    )
            else:
                lines.append("False negatives: none in labeled pair rows.")
            lines.append("")

    if pair_results:
        lines.extend(["Pair-Level Appendix"])
        for pair in pair_results[:80]:
            label = pair.get("label") or "Pair"
            ground_truth = pair.get("ground_truth_label")
            lines.append(
                f"{label}: {pair.get('file_a', '')} vs {pair.get('file_b', '')}"
                + (
                    f" | ground truth {ground_truth}"
                    if ground_truth is not None
                    else ""
                )
            )
            for tool_result in pair.get("tool_results") or []:
                tool = _benchmark_tool_display_name(tool_result.get("tool", "tool"))
                score = _format_report_percent(tool_result.get("score"))
                lines.append(f"- {tool}: {score}")
            features = next(
                (
                    tr.get("features")
                    for tr in pair.get("tool_results") or []
                    if tr.get("tool") == "integritydesk" and tr.get("features")
                ),
                None,
            )
            if features:
                top_features = sorted(
                    features.items(), key=lambda item: float(item[1] or 0), reverse=True
                )[:4]
                rendered_features = ", ".join(
                    f"{name} {_format_report_percent(value)}"
                    for name, value in top_features
                )
                lines.append(f"  IntegrityDesk signal breakdown: {rendered_features}")
        if len(pair_results) > 80:
            lines.append(f"... {len(pair_results) - 80} additional pairs omitted.")
    else:
        lines.extend(
            ["Pair-Level Appendix", "No pair-level rows were included in the result."]
        )

    return lines


def _generate_detailed_scorecard_pdf(scorecard: dict[str, Any]) -> bytes:
    """Generate a detailed, visually appealing scorecard PDF using HTML/CSS and WeasyPrint."""

    # Build HTML content
    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>{scorecard["metadata"]["title"]}</title>
        <style>
            @page {{
                size: letter;
                margin: 0.75in;
            }}
            body {{
                font-family: 'Helvetica', 'Arial', sans-serif;
                color: #1f2937;
                line-height: 1.6;
                font-size: 11pt;
            }}
            .header {{
                text-align: center;
                border-bottom: 2px solid #e5e7eb;
                padding-bottom: 20pt;
                margin-bottom: 30pt;
            }}
            .title {{
                font-size: 24pt;
                font-weight: bold;
                color: #1f2937;
                margin-bottom: 10pt;
            }}
            .subtitle {{
                font-size: 12pt;
                color: #6b7280;
            }}
            .section {{
                margin-bottom: 40pt;
                page-break-inside: auto;
            }}
            .section-header {{
                font-size: 16pt;
                font-weight: bold;
                color: #374151;
                border-bottom: 1px solid #e5e7eb;
                padding-bottom: 8pt;
                margin-bottom: 15pt;
            }}
            .status-badge {{
                display: inline-block;
                padding: 6pt 12pt;
                border-radius: 6pt;
                font-weight: bold;
                font-size: 11pt;
                margin: 10pt 0;
            }}
            .status-excellent {{ background-color: #dcfce7; color: #166534; }}
            .status-good {{ background-color: #dbeafe; color: #1e40af; }}
            .status-needs-improvement {{ background-color: #fef3c7; color: #92400e; }}
            .status-critical {{ background-color: #fee2e2; color: #991b1b; }}
            table {{
                width: 100%;
                border-collapse: collapse;
                margin: 15pt 0;
                font-size: 10pt;
            }}
            th, td {{
                border: 1px solid #e5e7eb;
                padding: 8pt;
                text-align: left;
                vertical-align: top;
            }}
            th {{
                background-color: #f9fafb;
                font-weight: bold;
                color: #374151;
            }}
            .metric-table {{
                font-size: 9pt;
            }}
            .metric-table th {{
                text-align: center;
                font-size: 10pt;
            }}
            .metric-table td {{
                text-align: center;
            }}
            .metric-good {{ color: #166534; font-weight: bold; }}
            .metric-warning {{ color: #92400e; font-weight: bold; }}
            .metric-bad {{ color: #991b1b; font-weight: bold; }}
            .priority-high {{ color: #991b1b; }}
            .priority-medium {{ color: #92400e; }}
            .priority-low {{ color: #166534; }}
            .footer {{
                font-size: 8pt;
                color: #9ca3af;
                text-align: center;
                border-top: 1px solid #e5e7eb;
                padding-top: 20pt;
                margin-top: 40pt;
            }}
            .page-break {{
                page-break-before: always;
            }}
        </style>
    </head>
    <body>
        <div class="header">
            <div class="title">{scorecard["metadata"]["title"]}</div>
            <div class="subtitle">Dataset: {scorecard["metadata"]["dataset"]} | Generated: {scorecard["metadata"]["generated_at"][:19].replace('T', ' ')}</div>
        </div>
    """

    # Executive Summary
    exec_summary = scorecard["executive_summary"]
    status_class = (
        f"status-{exec_summary.get('status_color', 'blue').lower().replace(' ', '-')}"
    )
    status_description = exec_summary.get("status_description", "")

    html_content += f"""
        <div class="section">
            <div class="section-header">Executive Summary</div>
            <div class="status-badge {status_class}">{exec_summary["status"]}</div>
            <p>{status_description}</p>
            <table class="metric-table">
                <thead>
                    <tr>
                        <th>Metric</th>
                        <th>Value</th>
                        <th>Target</th>
                        <th>Status</th>
                    </tr>
                </thead>
                <tbody>
    """

    key_metrics = exec_summary.get("key_metrics", {})
    metrics_info = [
        ("PlagDet Score", key_metrics.get("plagdet", 0), "≥ 0.90"),
        ("F1 Score", key_metrics.get("f1_score", 0), "≥ 0.85"),
        ("Precision", key_metrics.get("precision", 0), "≥ 0.90"),
        ("Recall", key_metrics.get("recall", 0), "≥ 0.90"),
    ]

    for name, value, target in metrics_info:
        status = "✓" if _meets_target(value, target) else "⚠"
        status_class = (
            "metric-good" if _meets_target(value, target) else "metric-warning"
        )
        html_content += f"""
                    <tr>
                        <td>{name}</td>
                        <td>{value:.3f}</td>
                        <td>{target}</td>
                        <td class="{status_class}">{status}</td>
                    </tr>
        """

    html_content += """
                </tbody>
            </table>
        </div>
    """

    # Tool Comparison with Logos
    comparison_data = scorecard["tool_comparison"]
    if comparison_data and comparison_data.get("tools"):
        html_content += """
            <div class="section page-break">
                <div class="section-header">Tool Comparison</div>
                <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 20pt; margin: 20pt 0;">
        """

        for tool_data in comparison_data["tools"]:
            logo_html = ""
            if tool_data.get("logo_url"):
                logo_html = f'<img src="{tool_data["logo_url"]}" alt="{tool_data["tool_name"]} logo" style="height: 32px; width: auto; margin-right: 10pt; vertical-align: middle;">'

            tier_color = {
                "Excellent": "#166534",
                "Good": "#1e40af",
                "Fair": "#92400e",
                "Poor": "#991b1b",
            }.get(tool_data["performance_tier"], "#6b7280")

            html_content += f"""
                <div style="border: 1px solid #e5e7eb; border-radius: 8pt; padding: 15pt; background-color: #f9fafb;">
                    <div style="display: flex; align-items: center; margin-bottom: 10pt;">
                        {logo_html}
                        <div>
                            <h4 style="margin: 0; color: #1f2937; font-size: 16pt;">{tool_data["tool_name"]}</h4>
                            <span style="background-color: {tier_color}20; color: {tier_color}; padding: 2pt 8pt; border-radius: 4pt; font-size: 10pt; font-weight: bold;">{tool_data["performance_tier"]}</span>
                        </div>
                    </div>
                    <table style="width: 100%; font-size: 9pt; margin-bottom: 10pt;">
                        <tr>
                            <td style="padding: 4pt; font-weight: bold;">F1 Score:</td>
                            <td style="padding: 4pt;">{tool_data["metrics"]["f1_score"]:.3f}</td>
                            <td style="padding: 4pt; font-weight: bold;">Runtime:</td>
                            <td style="padding: 4pt;">{tool_data["metrics"]["runtime_seconds"]:.2f}s</td>
                        </tr>
                        <tr>
                            <td style="padding: 4pt; font-weight: bold;">Precision:</td>
                            <td style="padding: 4pt;">{tool_data["metrics"]["precision"]:.3f}</td>
                            <td style="padding: 4pt; font-weight: bold;">Recall:</td>
                            <td style="padding: 4pt;">{tool_data["metrics"]["recall"]:.3f}</td>
                        </tr>
                    </table>
                    <div style="font-size: 9pt; color: #374151;">
                        <strong>Strengths:</strong> {" • ".join(tool_data["strengths"][:2])}
                    </div>
                </div>
            """

        html_content += """
                </div>
            </div>
        """

    # Performance Metrics
    html_content += """
        <div class="section page-break">
            <div class="section-header">Detailed Performance Metrics</div>
    """

    performance_data = scorecard["performance_metrics"]
    for tool_name, tool_metrics in performance_data.items():
        html_content += f"""
            <h3 style="color: #374151; margin: 20pt 0 10pt 0;">{tool_name}</h3>
            <table class="metric-table">
                <thead>
                    <tr>
                        <th>Metric</th>
                        <th>Value</th>
                        <th>Target</th>
                        <th>Description</th>
                    </tr>
                </thead>
                <tbody>
        """

        for metric_name, metric_info in tool_metrics["primary_metrics"].items():
            value = metric_info["value"]
            target = metric_info["target"]
            description = metric_info["description"]
            meets = _meets_target(value, target)
            status_class = "metric-good" if meets else "metric-warning"

            html_content += f"""
                    <tr>
                        <td>{metric_name.replace('_', ' ').title()}</td>
                        <td class="{status_class}">{value:.3f}</td>
                        <td>{target}</td>
                        <td>{description}</td>
                    </tr>
            """

        html_content += """
                </tbody>
            </table>
        """

    html_content += "</div>"

    # Risk Assessment
    risk_data = scorecard["risk_assessment"]
    overall_risk = risk_data["overall_risk"]
    risk_color = {"low": "#166534", "medium": "#92400e", "high": "#991b1b"}.get(
        overall_risk, "#6b7280"
    )

    html_content += f"""
        <div class="section page-break">
            <div class="section-header">Risk Assessment</div>
            <div style="background-color: #fef3c7; padding: 15pt; border-radius: 6pt; margin: 15pt 0;">
                <strong style="color: {risk_color};">Overall Risk Level: {overall_risk.upper()}</strong>
                <p style="margin: 10pt 0 0 0;">{risk_data["mitigation_strategy"]}</p>
            </div>
    """

    if risk_data["risks"]:
        html_content += """
            <table>
                <thead>
                    <tr>
                        <th>Severity</th>
                        <th>Category</th>
                        <th>Description</th>
                        <th>Recommendation</th>
                    </tr>
                </thead>
                <tbody>
        """

        for risk in risk_data["risks"][:5]:
            severity_color = {
                "high": "#991b1b",
                "medium": "#92400e",
                "low": "#ca8a04",
            }.get(risk["severity"], "#6b7280")
            html_content += f"""
                    <tr>
                        <td><span style="color: {severity_color}; font-weight: bold;">{risk["severity"].upper()}</span></td>
                        <td>{risk["category"]}</td>
                        <td>{risk["description"][:100]}{"..." if len(risk["description"]) > 100 else ""}</td>
                        <td>{risk["recommendation"][:80]}{"..." if len(risk["recommendation"]) > 80 else ""}</td>
                    </tr>
            """

        html_content += """
                </tbody>
            </table>
        """

    html_content += "</div>"

    # Recommendations
    recommendations = scorecard["recommendations"]
    if recommendations:
        html_content += """
            <div class="section page-break">
                <div class="section-header">Recommendations</div>
                <table>
                    <thead>
                        <tr>
                            <th>Priority</th>
                            <th>Category</th>
                            <th>Recommendation</th>
                            <th>Expected Impact</th>
                            <th>Effort</th>
                        </tr>
                    </thead>
                    <tbody>
        """

        for rec in recommendations:
            priority_color = {
                "high": "#991b1b",
                "medium": "#92400e",
                "low": "#166534",
            }.get(rec["priority"], "#6b7280")
            html_content += f"""
                        <tr>
                            <td><span style="color: {priority_color}; font-weight: bold;">{rec["priority"].upper()}</span></td>
                            <td>{rec["category"]}</td>
                            <td>{rec["recommendation"][:80]}{"..." if len(rec["recommendation"]) > 80 else ""}</td>
                            <td>{rec["expected_impact"][:60]}{"..." if len(rec["expected_impact"]) > 60 else ""}</td>
                            <td>{rec["implementation_effort"].title()}</td>
                        </tr>
            """

        html_content += """
                </tbody>
            </table>
        </div>
        """

    # Footer
    html_content += f"""
        <div class="footer">
            Generated on {scorecard['metadata']['generated_at'][:19].replace('T', ' ')} |
            Dataset: {scorecard['metadata']['dataset']} |
            {scorecard['metadata']['tools_evaluated']} tools evaluated
        </div>
    </body>
    </html>
    """

    # Generate PDF using the existing simple text method
    # Convert the HTML structure to plain text format for PDF
    lines = []

    # Title
    lines.append(scorecard["metadata"]["title"])
    lines.append("")
    lines.append(f"Dataset: {scorecard['metadata']['dataset']}")
    lines.append(
        f"Generated: {scorecard['metadata']['generated_at'][:19].replace('T', ' ')}"
    )
    lines.append("")

    # Executive Summary
    exec_summary = scorecard["executive_summary"]
    lines.append("EXECUTIVE SUMMARY")
    lines.append("-" * 20)
    lines.append(f"Status: {exec_summary['status']}")
    lines.append(f"Description: {exec_summary['status_description']}")
    lines.append("")
    lines.append("Key Metrics:")
    key_metrics = exec_summary.get("key_metrics", {})
    lines.append(".3f")
    lines.append(".3f")
    lines.append(".3f")
    lines.append(".3f")
    lines.append("")

    # Tool Comparison with Logos
    comparison_data = scorecard["tool_comparison"]
    if comparison_data and comparison_data.get("tools"):
        lines.append("TOOL COMPARISON")
        lines.append("-" * 20)
        for tool_data in comparison_data["tools"]:
            logo_indicator = "[LOGO]" if tool_data.get("logo_url") else ""
            lines.append(f"{tool_data['tool_name']} {logo_indicator}")
            lines.append(f"  Performance Tier: {tool_data['performance_tier']}")
            lines.append(f"  F1 Score: {tool_data['metrics']['f1_score']:.3f}")
            lines.append(f"  Precision: {tool_data['metrics']['precision']:.3f}")
            lines.append(f"  Recall: {tool_data['metrics']['recall']:.3f}")
            lines.append(f"  Runtime: {tool_data['metrics']['runtime_seconds']:.2f}s")
            if tool_data["strengths"]:
                lines.append(f"  Strengths: {', '.join(tool_data['strengths'][:2])}")
            lines.append("")

    # Performance Metrics
    lines.append("PERFORMANCE METRICS")
    lines.append("-" * 20)
    performance_data = scorecard["performance_metrics"]
    for tool_name, tool_metrics in performance_data.items():
        lines.append(f"{tool_name}:")
        for metric_name, metric_info in tool_metrics["primary_metrics"].items():
            value = metric_info["value"]
            target = metric_info["target"]
            status = "✓" if _meets_target(value, target) else "⚠"
            lines.append(
                f"  {metric_name.replace('_', ' ').title()}: {value:.3f} (Target: {target}) {status}"
            )
        lines.append("")

    # Risk Assessment
    risk_data = scorecard["risk_assessment"]
    lines.append("RISK ASSESSMENT")
    lines.append("-" * 20)
    lines.append(f"Overall Risk Level: {risk_data['overall_risk'].upper()}")
    lines.append(f"Strategy: {risk_data['mitigation_strategy']}")
    lines.append("")

    if risk_data["risks"]:
        lines.append("Top Risks:")
        for risk in risk_data["risks"][:3]:
            lines.append(
                f"  {risk['severity'].upper()}: {risk['category']} - {risk['description'][:60]}..."
            )
        lines.append("")

    # Recommendations
    recommendations = scorecard["recommendations"]
    if recommendations:
        lines.append("RECOMMENDATIONS")
        lines.append("-" * 20)
        for rec in recommendations:
            lines.append(
                f"{rec['priority'].upper()}: {rec['category']} - {rec['recommendation'][:80]}..."
            )
            lines.append(
                f"  Impact: {rec['expected_impact'][:60]}... | Effort: {rec['implementation_effort'].title()}"
            )
        lines.append("")

    # Footer
    lines.append("-" * 60)
    lines.append(
        f"Generated on {scorecard['metadata']['generated_at'][:19].replace('T', ' ')}"
    )
    lines.append(
        f"Dataset: {scorecard['metadata']['dataset']} | {scorecard['metadata']['tools_evaluated']} tools evaluated"
    )

    return _simple_text_pdf_bytes(scorecard["metadata"]["title"], lines)


def _meets_target(value: float, target_str: str) -> bool:
    """Check if a value meets its target."""
    if "≥" in target_str:
        target = float(target_str.replace("≥", "").strip())
        return value >= target
    elif "≤" in target_str:
        target = float(target_str.replace("≤", "").strip())
        return value <= target
    return True


def _simple_text_pdf_bytes(title: str, lines: list[str]) -> bytes:
    """Generate a reliable multi-page text PDF without external PDF dependencies."""
    import textwrap

    page_width = 612
    page_height = 792
    margin_x = 42
    start_y = 742
    max_lines = 52
    wrap_width = 92

    rendered_lines: list[str] = []
    for raw_line in lines:
        line = str(raw_line).strip("\n")
        if not line:
            rendered_lines.append("")
            continue
        wrapped = textwrap.wrap(
            line,
            width=wrap_width,
            break_long_words=False,
            replace_whitespace=False,
        )
        rendered_lines.extend(wrapped or [""])

    pages = [
        rendered_lines[index : index + max_lines]
        for index in range(0, len(rendered_lines), max_lines)
    ] or [[title]]

    objects: list[bytes] = []
    page_object_ids: list[int] = []

    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"")

    font_id = 3 + (len(pages) * 2)
    for page_index, page_lines in enumerate(pages):
        page_id = 3 + (page_index * 2)
        content_id = page_id + 1
        page_object_ids.append(page_id)

        page = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>"
        )
        objects.append(page.encode("utf-8"))

        stream_lines = ["BT", "/F1 10 Tf", f"{margin_x} {start_y} Td", "14 TL"]
        for idx, line in enumerate(page_lines):
            if idx > 0:
                stream_lines.append("T*")
            stream_lines.append(f"({_pdf_escape(line)}) Tj")
        stream_lines.append("ET")
        stream = "\n".join(stream_lines).encode("utf-8")
        objects.append(
            b"<< /Length "
            + str(len(stream)).encode("ascii")
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )

    kids = " ".join(f"{page_id} 0 R" for page_id in page_object_ids)
    objects[1] = f"<< /Type /Pages /Count {len(pages)} /Kids [{kids}] >>".encode()
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for object_id, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{object_id} 0 obj\n".encode("ascii"))
        output.extend(body)
        output.extend(b"\nendobj\n")

    xref_start = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        (
            f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_start}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(output)


def _extract_student_info(filename):
    stem = PathLib(filename).stem
    parts = re.split(r"[_\-\s]+", stem)
    id_num = ""
    for part in parts:
        if part.isdigit() and len(part) >= 4:
            id_num = part
            break
    if id_num and len(parts) >= 2:
        name = (
            " ".join(p.capitalize() for p in parts if not p.isdigit())
            or f"Student {id_num}"
        )
    elif id_num:
        name = f"Student {id_num}"
    else:
        name = stem.replace("_", " ").replace("-", " ").title()
    return {"name": name, "id": id_num or "N/A", "filename": filename}


def _escape_html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _render_code_table(code, max_lines=80):
    lines = (code or "").split("\n")[:max_lines]
    if not lines:
        return '<div class="code-scroll"><table class="code-table"><tr><td class="line-num">-</td><td class="line-code">No code available</td></tr></table></div>'
    rows = []
    for i, line in enumerate(lines, 1):
        escaped = _escape_html(line)
        rows.append(
            f'<tr><td class="line-num">{i}</td><td class="line-code">{escaped}</td></tr>'
        )
    if len(code or "") > sum(len(line) for line in lines):
        rows.append(
            f'<tr><td class="line-num"></td><td class="line-code" style="color:#6b7280;">// ... truncated ({len(code.split(chr(10)))-max_lines} more lines)</td></tr>'
        )
    return f'<div class="code-scroll"><table class="code-table">{"".join(rows)}</table></div>'


def _build_mode_features(
    mode_name: str, mode_version: str, preprocessing, evidence_surfaces
) -> str:
    """Build a plain-language description of what the assignment mode means."""
    preprocessing_note = ""
    if preprocessing and isinstance(preprocessing, (list, tuple)):
        prep_items = []
        for p in preprocessing[:3]:
            try:
                prep_items.append(str(p).replace("_", " ").title())
            except Exception:
                prep_items.append(str(p))
        if prep_items:
            preprocessing_note = f"<div class='mode-feature'><strong>Preprocessing:</strong> {', '.join(prep_items)}</div>"

    evidence_note = ""
    if evidence_surfaces and isinstance(evidence_surfaces, (list, tuple)):
        evidence_items = []
        for e in evidence_surfaces[:4]:
            try:
                evidence_items.append(str(e).replace("_", " ").title())
            except Exception:
                evidence_items.append(str(e))
        if evidence_items:
            evidence_note = f"<div class='mode-feature'><strong>Evidence Surfaces:</strong> Includes {', '.join(evidence_items)}</div>"

    return f"""
<div class='mode-features'>
{preprocessing_note}
{evidence_note}
<div class='mode-feature'><strong>What this means:</strong> This mode adjusts sensitivity for beginner-level assignments where legitimate code convergence is common (e.g., standard algorithms, starter code patterns). Boilerplate tolerance is higher, and AST-based matching is weighted appropriately for simple programs.</div>
</div>"""


def _build_top_case_row(comparison, student_info: dict, index: int) -> str:
    """Build a row for the top cases table with plain-language drivers."""
    file_a = getattr(comparison, "file_a", None)
    file_a = file_a if file_a else "unknown"
    file_b = getattr(comparison, "file_b", None)
    file_b = file_b if file_b else "unknown"
    ia = student_info.get(file_a, {"name": file_a, "id": "N/A"})
    ib = student_info.get(file_b, {"name": file_b, "id": "N/A"})

    # Determine main drivers from features
    features = getattr(comparison, "features", None)
    if features and isinstance(features, dict):
        try:

            def _safe_score(item):
                try:
                    return -float(item[1])
                except (TypeError, ValueError):
                    return 0.0

            sorted_features = sorted(features.items(), key=_safe_score)
            top_drivers = [
                (k, v) for k, v in sorted_features[:3] if isinstance(v, (int, float))
            ]
            driver_labels = {
                "token_similarity": "Token match",
                "ast_similarity": "AST/structure match",
                "winnowing_similarity": "Fingerprint match",
                "gst_similarity": "Algorithmic pattern match",
                "semantic_similarity": "Semantic match",
                "web_similarity": "Web/source match",
                "ai_probability": "AI-text signal",
                "cfg_similarity": "CFG/execution match",
            }
            driver_text = (
                "; ".join(
                    f"{driver_labels.get(k, str(k).replace('_', ' ').title())} ({v:.0%})"
                    for k, v in top_drivers
                    if isinstance(v, (int, float)) and v >= 0.3
                )
                or "Multiple signals detected"
            )
        except (TypeError, ValueError, AttributeError):
            driver_text = "See detailed evidence below"
    else:
        driver_text = "See detailed evidence below"

    # Recommended action
    score = getattr(comparison, "score", 0.0)
    try:
        score = float(score)
    except (TypeError, ValueError):
        score = 0.0

    if score >= 0.9:
        action = "<span class='action-critical'>Critical — immediate review</span>"
    elif score >= 0.75:
        action = "<span class='action-high'>High priority — schedule meeting</span>"
    elif score >= 0.65:
        action = "<span class='action-medium'>Manual review recommended</span>"
    else:
        action = "<span class='action-low'>Low priority — monitor</span>"

    score_color = (
        "#dc3545" if score >= 0.9 else "#fd7e14" if score >= 0.75 else "#ffc107"
    )

    return f"""<tr>
<td><strong>{_escape_html(str(file_a))}</strong><br>{_escape_html(str(ia['name']))}<br>vs<br><strong>{_escape_html(str(file_b))}</strong><br>{_escape_html(str(ib['name']))}</td>
<td style="color:{score_color};font-weight:700;text-align:center">{(score*100):.1f}%</td>
<td style="font-size:12px">{driver_text}</td>
<td>{action}</td>
</tr>"""


def _generate_committee_report(
    job_id,
    course_name,
    assignment_name,
    threshold,
    report,
    comparisons,
    submissions,
    output_path,
    selected_tools=None,
    assignment_mode=None,
    calibration_report=None,
    reproducibility_report=None,
    ai_text_trust=None,
):
    try:
        return _generate_committee_report_inner(
            job_id,
            course_name,
            assignment_name,
            threshold,
            report,
            comparisons,
            submissions,
            output_path,
            selected_tools,
            assignment_mode,
            calibration_report,
            reproducibility_report,
            ai_text_trust,
        )
    except Exception:
        # The traceback goes to the server log; the file a professor opens gets
        # a generic message and the job id to quote (it used to embed the full
        # traceback, exposing internal paths and code).
        logger.exception("Committee report generation failed for job %s", job_id)
        error_html = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Report Error</title>
<style>body{{font-family:system-ui,sans-serif;max-width:800px;margin:40px auto;padding:20px;color:#1e293b}}
.error-box{{background:#fef2f2;border:2px solid #dc2626;border-radius:8px;padding:20px;margin:20px 0}}
</style></head><body>
<h1>Report Generation Error</h1>
<div class="error-box">
<p><strong>The committee report could not be generated.</strong></p>
<p>Please try again or contact support, quoting reference {_escape_html(str(job_id))}.</p>
</div>
</body></html>"""
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(error_html, encoding="utf-8")
        raise


def _generate_committee_report_inner(
    job_id,
    course_name,
    assignment_name,
    threshold,
    report,
    comparisons,
    submissions,
    output_path,
    selected_tools=None,
    assignment_mode=None,
    calibration_report=None,
    reproducibility_report=None,
    ai_text_trust=None,
):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    selected_tools = selected_tools or ["IntegrityDesk"]
    assignment_mode = assignment_mode or {}
    calibration_report = calibration_report or {}
    reproducibility_report = reproducibility_report or {}
    ai_text_trust = ai_text_trust or {}
    # Course, assignment and file names are user-supplied; escape before
    # they go into the HTML a professor opens.
    course_name = _escape_html(str(course_name)) if course_name else course_name
    assignment_name = (
        _escape_html(str(assignment_name)) if assignment_name else assignment_name
    )
    # Scores are NOT normalised to the class (the report used to say they were);
    # give the class median instead so a committee can read a score in context.
    summary = report.get("summary", {}) if isinstance(report, dict) else {}
    class_scores = [
        float(row.get("score", 0.0))
        for row in (report.get("all_results") or [] if isinstance(report, dict) else [])
        if isinstance(row, dict)
    ]
    if class_scores:
        cohort = CohortContext.from_scores(class_scores)
        class_context_note = _escape_html(
            f"Pair scores are not rescaled to this class. Across the {cohort.size} "
            f"pairs compared, the median similarity was {cohort.median:.0%} "
            f"(middle half {cohort.p25:.0%}\u2013{cohort.p75:.0%}). {COHORT_DISCLOSURE}"
        )
    else:
        class_context_note = _escape_html(COHORT_DISCLOSURE)
    common_code_lines = int(summary.get("common_code_lines") or 0)
    common_code_note = (
        f"<p><strong>Shared code:</strong> {common_code_lines} distinct "
        f"line{'' if common_code_lines == 1 else 's'} found in at least half of "
        "the submissions (likely starter or handout code) "
        f"{'was' if common_code_lines == 1 else 'were'} left out of every "
        "comparison.</p>"
        if common_code_lines
        else ""
    )
    mode_name = assignment_mode.get("name") or "Introductory Programming"
    mode_version = assignment_mode.get("version") or "1.0.0"
    mode_context = assignment_mode.get("context") or ""
    mode_preprocessing = assignment_mode.get("preprocessing") or []
    mode_evidence_surfaces = assignment_mode.get("evidence_surfaces") or []
    mode_policy = assignment_mode.get("policy") or {}
    comparisons = comparisons or []
    suspicious = []
    review_zone = []
    for c in comparisons:
        try:
            score = float(getattr(c, "score", 0.0))
        except (TypeError, ValueError):
            score = 0.0
        if score >= threshold:
            suspicious.append(c)
        elif 0.4 <= score < threshold:
            review_zone.append(c)
    students_involved = set()
    for c in suspicious:
        try:
            fa = getattr(c, "file_a", None)
            fb = getattr(c, "file_b", None)
            if fa:
                students_involved.add(str(fa))
            if fb:
                students_involved.add(str(fb))
        except Exception:
            pass
    student_info = {}
    for fn in students_involved:
        try:
            student_info[str(fn)] = _extract_student_info(str(fn))
        except Exception:
            student_info[str(fn)] = {"name": str(fn), "id": "N/A"}

    css = """
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
    * { margin: 0; padding: 0; box-sizing: border-box; }
    body { font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif; background: #f8fafc; color: #1e293b; line-height: 1.6; }
    .report-container { max-width: 1000px; margin: 0 auto; background: #ffffff; box-shadow: 0 10px 25px rgba(0,0,0,0.1), 0 4px 10px rgba(0,0,0,0.05); border: 1px solid #e2e8f0; }
    .conf-banner { background: linear-gradient(135deg, #1e293b 0%, #334155 100%); color: #ffffff; text-align: center; padding: 12px; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.15em; border-bottom: 1px solid #475569; }
    .report-header { background: linear-gradient(135deg, #1e40af 0%, #1e3a8a 100%); color: #ffffff; padding: 32px 40px; display: flex; align-items: center; justify-content: space-between; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
    .report-header-left { display: flex; align-items: center; gap: 20px; }
    .report-logo { width: 50px; height: 50px; background: rgba(255,255,255,0.15); border-radius: 12px; display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.2); }
    .report-title { font-size: 24px; font-weight: 700; letter-spacing: -0.02em; }
    .report-subtitle { font-size: 14px; opacity: 0.9; margin-top: 4px; font-weight: 500; }
    .report-header-right { text-align: right; font-size: 12px; opacity: 0.9; font-weight: 500; }
    .report-meta { padding: 28px 40px; border-bottom: 2px solid #e2e8f0; display: grid; grid-template-columns: repeat(3, 1fr); gap: 20px; font-size: 14px; background: #f8fafc; }
    .meta-item { background: #ffffff; padding: 16px; border-radius: 8px; border: 1px solid #e2e8f0; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }
    .meta-label { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #64748b; margin-bottom: 6px; }
    .meta-value { font-size: 15px; font-weight: 600; color: #1e293b; }
    .similarity-overview { padding: 40px; text-align: center; border-bottom: 2px solid #e2e8f0; background: linear-gradient(135deg, #f8fafc 0%, #f1f5f9 100%); }
    .similarity-circle { width: 140px; height: 140px; border-radius: 50%; margin: 0 auto 20px; display: flex; align-items: center; justify-content: center; font-size: 36px; font-weight: 800; color: #ffffff; position: relative; box-shadow: 0 4px 12px rgba(0,0,0,0.15); }
    .similarity-circle::before { content: ''; position: absolute; inset: 8px; border-radius: 50%; background: #ffffff; }
    .similarity-circle span { position: relative; z-index: 1; }
    .similarity-label { font-size: 18px; font-weight: 700; color: #1e293b; margin-bottom: 6px; }
    .similarity-desc { font-size: 14px; color: #64748b; font-weight: 500; }
    .color-legend { display: flex; justify-content: center; gap: 24px; margin-top: 20px; }
    .legend-item { display: flex; align-items: center; gap: 8px; font-size: 12px; color: #475569; font-weight: 600; }
    .legend-dot { width: 12px; height: 12px; border-radius: 50%; box-shadow: 0 1px 3px rgba(0,0,0,0.2); }
    .sources-section { padding: 32px 40px; border-bottom: 1px solid #e2e8f0; }
    .section-title { font-size: 20px; font-weight: 700; color: #1e293b; margin-bottom: 20px; padding-bottom: 12px; border-bottom: 3px solid #1e40af; letter-spacing: -0.01em; }
    .sources-table { width: 100%; border-collapse: collapse; font-size: 14px; border-radius: 8px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
    .sources-table th { background: linear-gradient(135deg, #f8fafc 0%, #e2e8f0 100%); padding: 14px 16px; text-align: left; font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #475569; border-bottom: 2px solid #cbd5e1; }
    .sources-table td { padding: 14px 16px; border-bottom: 1px solid #e2e8f0; background: #ffffff; }
    .sources-table tr:hover td { background: #f8fafc; transition: background-color 0.2s; }
    .similarity-badge { display: inline-flex; align-items: center; padding: 6px 12px; border-radius: 20px; font-size: 12px; font-weight: 700; color: #ffffff; box-shadow: 0 2px 4px rgba(0,0,0,0.1); }
    .sim-high { background: linear-gradient(135deg, #dc2626 0%, #b91c1c 100%); }
    .sim-medium { background: linear-gradient(135deg, #ea580c 0%, #c2410c 100%); }
    .sim-low { background: linear-gradient(135deg, #ca8a04 0%, #a16207 100%); color: #ffffff; }
    .sim-none { background: linear-gradient(135deg, #16a34a 0%, #15803d 100%); }
    .findings-section { padding: 32px 40px; }
    .finding-card { border: 2px solid #e2e8f0; border-radius: 12px; margin-bottom: 24px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.08); background: #ffffff; }
    .finding-header { display: flex; align-items: center; justify-content: space-between; padding: 18px 24px; background: linear-gradient(135deg, #f8fafc 0%, #e2e8f0 100%); border-bottom: 2px solid #cbd5e1; }
    .finding-title { font-size: 16px; font-weight: 700; color: #1e293b; }
    .finding-body { padding: 24px; }
    .finding-summary { font-size: 14px; color: #475569; margin-bottom: 16px; line-height: 1.7; }
    .engine-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 20px; }
    .engine-item { text-align: center; padding: 12px; background: linear-gradient(135deg, #f8fafc 0%, #e2e8f0 100%); border-radius: 8px; border: 1px solid #cbd5e1; }
    .engine-name { font-size: 10px; font-weight: 700; text-transform: uppercase; color: #64748b; margin-bottom: 6px; letter-spacing: 0.05em; }
    .engine-score { font-size: 18px; font-weight: 800; }
    .code-evidence { display: grid; grid-template-columns: 1fr 1fr; gap: 0; border: 2px solid #e2e8f0; border-radius: 8px; overflow: hidden; margin-top: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.1); }
    .code-panel { background: #0f172a; }
    .code-panel-header { padding: 12px 16px; background: linear-gradient(135deg, #1e293b 0%, #334155 100%); color: #e2e8f0; font-size: 13px; font-weight: 700; border-bottom: 1px solid #475569; }
    .code-table { width: 100%; border-collapse: collapse; font-family: 'JetBrains Mono', 'Fira Code', 'SF Mono', 'Consolas', monospace; font-size: 12px; line-height: 1.6; }
    .code-table td { padding: 0; vertical-align: top; }
    .code-table .line-num { width: 50px; text-align: right; padding: 0 10px 0 6px; color: #94a3b8; background: #1e293b; border-right: 1px solid #475569; user-select: none; font-size: 11px; white-space: nowrap; }
    .code-table .line-code { padding: 0 16px; white-space: pre; color: #cbd5e1; }
    .code-table tr.matched { background: rgba(250, 204, 21, 0.15); }
    .code-table tr.matched .line-num { background: #fef3c7; color: #92400e; }
    .code-table tr.matched .line-code { color: #fef08a; }
    .code-table tr.highlight { background: rgba(239, 68, 68, 0.2); }
    .code-table tr.highlight .line-num { background: #fecaca; color: #991b1b; }
    .code-table tr.highlight .line-code { color: #fca5a5; }
    .code-scroll { max-height: 500px; overflow-y: auto; }
    .code-scroll::-webkit-scrollbar { width: 8px; }
    .code-scroll::-webkit-scrollbar-track { background: #1e293b; }
    .code-scroll::-webkit-scrollbar-thumb { background: #64748b; border-radius: 4px; }
    .code-scroll::-webkit-scrollbar-thumb:hover { background: #94a3b8; }
    .match-legend { display: flex; gap: 20px; margin-top: 12px; padding: 12px 16px; background: #f8fafc; border-radius: 6px; font-size: 11px; color: #64748b; border: 1px solid #e2e8f0; }
    .match-legend-item { display: flex; align-items: center; gap: 6px; }
    .match-legend-dot { width: 10px; height: 10px; border-radius: 3px; }
    .tool-chip { display: inline-flex; margin: 4px 6px 4px 0; padding: 6px 12px; border-radius: 20px; background: linear-gradient(135deg, #dbeafe 0%, #bfdbfe 100%); color: #1e40af; font-size: 12px; font-weight: 700; border: 1px solid #93c5fd; }
    .policy-list { margin-top: 12px; padding-left: 24px; font-size: 13px; color: #475569; line-height: 1.7; }
    .policy-list li { margin-bottom: 6px; }
    .methodology { padding: 32px 40px; border-top: 2px solid #e2e8f0; background: #f8fafc; }
    .methodology p { font-size: 14px; color: #475569; line-height: 1.7; margin-bottom: 12px; }
    .methodology-intro p { margin-bottom: 10px; }
    .engine-list { margin: 8px 0 16px 20px; font-size: 13px; color: #475569; }
    .engine-list li { margin-bottom: 4px; }
    .score-fusion, .mode-explanation, .calibration-note, .class-baseline, .reproducibility, .ai-caution { margin: 16px 0; padding: 14px 18px; background: #ffffff; border-radius: 8px; border-left: 4px solid #1e40af; }
    .calibration-note { border-left-color: #f59e0b; }
    .class-baseline { border-left-color: #10b981; }
    .ai-caution { border-left-color: #8b5cf6; }
    .ai-warning { color: #7c3aed; font-weight: 500; background: #f5f3ff; padding: 8px 12px; border-radius: 6px; margin-top: 8px; }
    .signature-row { display: grid; grid-template-columns: 1fr 1fr; gap: 48px; margin-top: 48px; padding-top: 24px; border-top: 2px solid #e2e8f0; }
    .sig-line { border-top: 1px solid #334155; padding-top: 8px; font-size: 14px; color: #475569; text-align: center; }

    /* Executive Summary Styles */
    .executive-summary { padding: 32px 40px; background: linear-gradient(135deg, #f8fafc 0%, #f1f5f9 100%); border-bottom: 2px solid #e2e8f0; }
    .mode-context-box { margin-bottom: 24px; padding: 16px 20px; background: #ffffff; border-radius: 10px; border: 1px solid #e2e8f0; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }
    .mode-context-label { font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #64748b; margin-bottom: 6px; }
    .mode-context-desc { font-size: 14px; color: #334155; line-height: 1.6; margin-bottom: 10px; }
    .mode-features { font-size: 13px; color: #475569; }
    .mode-feature { margin-bottom: 6px; padding-left: 12px; border-left: 3px solid #1e40af; }
    .mode-feature strong { color: #1e293b; }

    .key-metrics-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 28px; }
    .metric-card { background: #ffffff; padding: 18px 20px; border-radius: 10px; border: 1px solid #e2e8f0; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }
    .metric-card.highlight { border-color: #1e40af; background: linear-gradient(135deg, #eff6ff 0%, #dbeafe 100%); }
    .metric-card.warning { border-color: #f59e0b; background: linear-gradient(135deg, #fffbeb 0%, #fef3c7 100%); }
    .metric-label { font-size: 10px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; color: #64748b; margin-bottom: 6px; }
    .metric-value { font-size: 28px; font-weight: 800; color: #1e293b; line-height: 1.2; }
    .metric-note { font-size: 11px; color: #64748b; margin-top: 4px; }

    .score-interpretation-guide { margin-bottom: 28px; }
    .guide-title { font-size: 14px; font-weight: 700; color: #1e293b; margin-bottom: 12px; }
    .guide-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
    .guide-band { padding: 14px 16px; border-radius: 8px; border: 1px solid #e2e8f0; }
    .guide-band.high { background: linear-gradient(135deg, #fef2f2 0%, #fee2e2 100%); border-color: #fca5a5; }
    .guide-band.medium { background: linear-gradient(135deg, #fffbeb 0%, #fef3c7 100%); border-color: #fcd34d; }
    .guide-band.low { background: linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%); border-color: #86efac; }
    .guide-range { font-size: 18px; font-weight: 800; margin-bottom: 4px; }
    .guide-band.high .guide-range { color: #dc2626; }
    .guide-band.medium .guide-range { color: #d97706; }
    .guide-band.low .guide-range { color: #16a34a; }
    .guide-label { font-size: 12px; font-weight: 700; color: #1e293b; margin-bottom: 2px; }
    .guide-action { font-size: 11px; color: #64748b; line-height: 1.5; }

    .top-cases-section { margin-top: 24px; }
    .top-cases-title { font-size: 16px; font-weight: 700; color: #1e293b; margin-bottom: 14px; }
    .top-cases-table { width: 100%; border-collapse: collapse; font-size: 13px; border-radius: 8px; overflow: hidden; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }
    .top-cases-table th { background: linear-gradient(135deg, #f8fafc 0%, #e2e8f0 100%); padding: 12px 14px; text-align: left; font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: #475569; border-bottom: 2px solid #cbd5e1; }
    .top-cases-table td { padding: 12px 14px; border-bottom: 1px solid #e2e8f0; background: #ffffff; vertical-align: top; }
    .top-cases-table tr:hover td { background: #f8fafc; }
    .action-critical { color: #dc2626; font-weight: 700; }
    .action-high { color: #ea580c; font-weight: 700; }
    .action-medium { color: #d97706; font-weight: 600; }
    .action-low { color: #64748b; font-weight: 500; }
    .ai-caution-box { margin-top: 16px; padding: 12px 16px; background: #f5f3ff; border: 1px solid #c4b5fd; border-radius: 8px; font-size: 12px; color: #5b21b6; line-height: 1.6; }
    .ai-caution-box strong { color: #4c1d95; }
    .footer { padding: 28px 40px; border-top: 2px solid #e2e8f0; text-align: center; font-size: 12px; color: #64748b; background: #f1f5f9; }
    .signature-row { display: grid; grid-template-columns: 1fr 1fr; gap: 48px; margin-top: 48px; padding-top: 24px; border-top: 2px solid #e2e8f0; }
    .sig-line { border-top: 1px solid #334155; padding-top: 8px; font-size: 14px; color: #475569; text-align: center; }

    /* Evidence Surfaces Styles */
    .evidence-surfaces { padding: 32px 40px; background: #f8fafc; border-top: 2px solid #e2e8f0; border-bottom: 2px solid #e2e8f0; }
    .evidence-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 20px; }
    .evidence-card { background: #ffffff; padding: 20px; border-radius: 10px; border: 1px solid #e2e8f0; text-align: center; box-shadow: 0 1px 3px rgba(0,0,0,0.05); }
    .evidence-icon { font-size: 32px; margin-bottom: 10px; }
    .evidence-title { font-size: 14px; font-weight: 700; color: #1e293b; margin-bottom: 6px; }
    .evidence-desc { font-size: 12px; color: #64748b; line-height: 1.6; }
    .evidence-note { font-size: 13px; color: #475569; background: #ffffff; padding: 14px 18px; border-radius: 8px; border-left: 4px solid #1e40af; }

    @media print { body { background: #ffffff; } .report-container { box-shadow: none; border: none; } .no-print { display: none; } page-break-before: always; }
    @page { margin: 1in; size: letter; }
    """

    now = datetime.now()
    max_score = max((c.score for c in suspicious), default=0)
    if max_score >= 0.9:
        circle_color = "#dc3545"
        circle_label = "High Similarity"
    elif max_score >= 0.75:
        circle_color = "#fd7e14"
        circle_label = "Moderate Similarity"
    elif max_score >= 0.5:
        circle_color = "#ffc107"
        circle_label = "Some Similarity"
    else:
        circle_color = "#28a745"
        circle_label = "Low Similarity"

    fp_rate = float(calibration_report.get("estimated_false_positive_rate", 0.0)) * 100

    html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Originality Report - {course_name or 'Course'}</title><style>{css}</style></head><body>
<div class="report-container">
<div class="conf-banner">Confidential — Academic Integrity Report</div>
<div class="report-header">
<div class="report-header-left">
<div class="report-logo">ID</div>
<div>
<div class="report-title">Originality Report</div>
<div class="report-subtitle">Academic Integrity Evidence</div>
</div>
</div>
<div class="report-header-right">
<div>Generated: {now.strftime('%B %d, %Y')}</div>
<div>Case ID: {job_id}</div>
</div>
</div>

<div class="report-meta">
<div class="meta-item"><div class="meta-label">Course</div><div class="meta-value">{course_name or "Not Specified"}</div></div>
<div class="meta-item"><div class="meta-label">Assignment</div><div class="meta-value">{assignment_name or "Not Specified"}</div></div>
<div class="meta-item"><div class="meta-label">Submissions</div><div class="meta-value">{len(submissions) if submissions is not None else 0} files analyzed</div></div>
<div class="meta-item"><div class="meta-label">Pairs Compared</div><div class="meta-value">{report.get('summary', {}).get('total_pairs', len(comparisons) if comparisons is not None else 0)}</div></div>
</div>

<div class="similarity-overview">
<div class="similarity-circle" style="background: conic-gradient({circle_color} {max_score*360:.1f}deg, #e0e0e0 {max_score*360:.1f}deg);">
<span style="color: {circle_color}">{(max_score*100):.0f}%</span>
</div>
<div class="similarity-label">{circle_label}</div>
<div class="similarity-desc">Highest similarity score detected across {len(submissions)} submissions</div>
<div class="color-legend">
<div class="legend-item"><div class="legend-dot" style="background:#dc3545"></div>High (90%+)</div>
<div class="legend-item"><div class="legend-dot" style="background:#fd7e14"></div>Moderate (75-89%)</div>
<div class="legend-item"><div class="legend-dot" style="background:#ffc107"></div>Some (50-74%)</div>
<div class="legend-item"><div class="legend-dot" style="background:#28a745"></div>Low (&lt;50%)</div>
</div>
</div>

<div class="executive-summary">
<div class="section-title">Executive Summary</div>

<div class="mode-context-box">
<div class="mode-context-label">Assignment Mode Context</div>
<div class="mode-context-desc">{_escape_html(str(mode_context))}</div>
{_build_mode_features(mode_name, mode_version, mode_preprocessing, mode_evidence_surfaces)}
</div>

<div class="key-metrics-grid">
<div class="metric-card">
<div class="metric-label">Threshold Used</div>
<div class="metric-value">{threshold:.0%}</div>
</div>
<div class="metric-card">
<div class="metric-label">Estimated False Positive Rate</div>
<div class="metric-value">~{fp_rate:.1f}%</div>
<div class="metric-note">Calibrated on benchmark data; weights tuned on train/val only</div>
</div>
<div class="metric-card highlight">
<div class="metric-label">Pairs Above Threshold</div>
<div class="metric-value">{len(suspicious)}</div>
<div class="metric-note">Requires formal review</div>
</div>
<div class="metric-card warning">
<div class="metric-label">Pairs in Review Zone</div>
<div class="metric-value">{len(review_zone)}</div>
<div class="metric-note">40–{threshold:.0%} — inspect matched regions</div>
</div>
</div>

<div class="score-interpretation-guide">
<div class="guide-title">How to Interpret Similarity Scores</div>
<div class="guide-grid">
<div class="guide-band high">
<div class="guide-range">≥65%</div>
<div class="guide-label">Very Likely Substantial Overlap</div>
<div class="guide-action">Prioritize for review. Strong structural match likely present.</div>
</div>
<div class="guide-band medium">
<div class="guide-range">40–65%</div>
<div class="guide-label">Inspect Matched Regions</div>
<div class="guide-action">Focus on algorithmic core vs. boilerplate. May include legitimate shared patterns.</div>
</div>
<div class="guide-band low">
<div class="guide-range">&lt;30%</div>
<div class="guide-label">Usually Ignorable</div>
<div class="guide-action">For medium/large assignments. May matter for very short tasks.</div>
</div>
</div>
</div>

<div class="top-cases-section">
<div class="top-cases-title">Top Cases to Review</div>
<table class="top-cases-table">
<thead><tr><th>Student Pair</th><th>Score</th><th>Main Drivers</th><th>Recommended Action</th></tr></thead>
<tbody>
{''.join(_build_top_case_row(c, student_info, i) for i, c in enumerate(sorted(suspicious, key=lambda x: -(float(getattr(x, 'score', 0.0)) or 0))[:5], 1))}
</tbody>
</table>
<div class="ai-caution-box">
<strong>AI Detection Note:</strong> AI scores are probabilistic and are not accusations. Borderline results are queued for manual review only. AI detection alone cannot trigger a high or critical risk classification — it must be combined with other signals.
</div>
</div>
</div>

<div class="sources-section">
<div class="section-title">Flagged Pairs</div>
<table class="sources-table">
<thead><tr><th>Pair</th><th>Students</th><th>Similarity</th><th>Risk Level</th><th>Engines Flagged</th></tr></thead>
<tbody>"""

    for i, c in enumerate(suspicious, 1):
        fa = getattr(c, "file_a", "unknown")
        fb = getattr(c, "file_b", None)
        fb = fb if fb else "unknown"
        ia = student_info.get(str(fa), {"name": str(fa), "id": "N/A"})
        ib = student_info.get(str(fb), {"name": str(fb), "id": "N/A"})
        ia = {**ia, "name": _escape_html(str(ia["name"]))}
        ib = {**ib, "name": _escape_html(str(ib["name"]))}
        fa, fb = _escape_html(str(fa)), _escape_html(str(fb))
        score = float(getattr(c, "score", 0.0) or 0.0)
        badge_class = (
            "sim-high" if score >= 0.9 else "sim-medium" if score >= 0.75 else "sim-low"
        )
        risk_label = (
            "Critical" if score >= 0.9 else "High" if score >= 0.75 else "Medium"
        )
        features = getattr(c, "features", None)
        if features and isinstance(features, dict):
            flagged_engines = sum(
                1
                for v in features.values()
                if isinstance(v, (int, float)) and v >= threshold
            )
        else:
            flagged_engines = 0
        html += f"""<tr>
<td><strong>{fa}</strong> vs <strong>{fb}</strong></td>
<td>{ia['name']} vs {ib['name']}</td>
<td><span class="similarity-badge {badge_class}">{(score*100):.1f}%</span></td>
<td>{risk_label}</td>
<td>{flagged_engines}/5</td>
</tr>"""

    html += """</tbody></table></div>

<div class="findings-section">
<div class="section-title">Detailed Findings &amp; Evidence</div>"""

    for i, c in enumerate(suspicious, 1):
        fa = getattr(c, "file_a", "unknown")
        fb = getattr(c, "file_b", None)
        fb = fb if fb else "unknown"
        ia = student_info.get(str(fa), {"name": str(fa), "id": "N/A"})
        ib = student_info.get(str(fb), {"name": str(fb), "id": "N/A"})
        ia = {**ia, "name": _escape_html(str(ia["name"]))}
        ib = {**ib, "name": _escape_html(str(ib["name"]))}
        fa, fb = _escape_html(str(fa)), _escape_html(str(fb))
        score = float(getattr(c, "score", 0.0) or 0.0)
        badge_class = (
            "sim-high" if score >= 0.9 else "sim-medium" if score >= 0.75 else "sim-low"
        )
        engine_items = ""
        features = getattr(c, "features", None)
        if features and isinstance(features, dict):
            try:
                for name, value in sorted(
                    features.items(),
                    key=lambda x: -(
                        float(x[1]) if isinstance(x[1], (int, float)) else 0
                    ),
                )[:5]:
                    v = float(value) if isinstance(value, (int, float)) else 0.0
                    ecolor = (
                        "#dc3545" if v >= 0.75 else "#fd7e14" if v >= 0.5 else "#28a745"
                    )
                    engine_items += f'<div class="engine-item"><div class="engine-name">{name}</div><div class="engine-score" style="color:{ecolor}">{(v*100):.0f}%</div></div>'
            except (TypeError, ValueError, AttributeError):
                engine_items = '<div class="engine-item"><div class="engine-name">N/A</div><div class="engine-score">-</div></div>'

        ca = getattr(c, "code_a", None) or "N/A"
        cb = getattr(c, "code_b", None) or "N/A"
        code_a_table = _render_code_table(ca)
        code_b_table = _render_code_table(cb)
        risk_level = getattr(c, "risk", "N/A") or "N/A"

        html += f"""<div class="finding-card">
<div class="finding-header">
<div class="finding-title">Finding #{i}: {ia['name']} vs {ib['name']}</div>
<span class="similarity-badge {badge_class}">{(score*100):.1f}% Similarity</span>
</div>
<div class="finding-body">
<div class="finding-summary">
<strong>Files:</strong> {fa} vs {fb}<br>
<strong>Overall Score:</strong> {(score*100):.1f}% | <strong>Risk:</strong> {risk_level}
</div>
<div class="engine-grid">{engine_items}</div>
<div class="match-legend">
<div class="match-legend-item"><div class="match-legend-dot" style="background:#fef08a"></div> Matching lines</div>
<div class="match-legend-item"><div class="match-legend-dot" style="background:#fca5a5"></div> High similarity</div>
<div class="match-legend-item"><div class="match-legend-dot" style="background:#d1d5db"></div> No match</div>
</div>
<div class="code-evidence">
<div class="code-panel"><div class="code-panel-header">{fa}</div>{code_a_table}</div>
<div class="code-panel"><div class="code-panel-header">{fb}</div>{code_b_table}</div>
</div>
</div>
</div>"""

    html += f"""</div>

<div class="methodology">
<div class="section-title">How Scores Are Computed (Plain Language)</div>

<div class="methodology-intro">
<p>This report uses a <strong>multi-engine detection approach</strong> that looks for different kinds of similarity:</p>
<ul class="engine-list">
<li><strong>Token fingerprint and n-grams:</strong> Surface-level matching of normalized tokens (identifiers renamed, comments and layout ignored)</li>
<li><strong>Winnowing:</strong> Document fingerprints, the technique MOSS uses</li>
<li><strong>AST:</strong> Structure of the code's abstract syntax tree</li>
<li><strong>Logic flow:</strong> The sequence of control-flow and operator tokens, ignoring names</li>
<li><strong>Embedding:</strong> A code language model's representation of what the code does</li>
<li><strong>Coverage:</strong> How much of each file falls inside matching regions</li>
</ul>
<p>When enabled, a separate <strong>web scan</strong> also checks public code sources; it is reported alongside, not folded into, the pair score.</p>
<p>Optional <strong>AI Detection</strong> and <strong>Execution/CFG</strong> layers provide additional signals for deeper review when needed.</p>
</div>

<div class="score-fusion">
<p><strong>Score combination:</strong> The signals are combined by a <strong>logistic-regression model trained on labelled plagiarism benchmarks</strong>, then checked by rule-based guardrails: exact copies score 100%, overlap that is mostly starter code is held at review level, and pairs with very little code are never ranked above review. Normalizing tokens means renamed variables, changed comments and reformatted whitespace do not hide copying.</p>
</div>

<div class="mode-explanation">
<p><strong>Assignment mode ({_escape_html(str(mode_name))} v{_escape_html(str(mode_version))}):</strong> {mode_context}</p>
<p>This mode controls preprocessing expectations (e.g., starter code elimination, identifier normalization), calibration parameters, and which evidence surfaces are emphasized in the results.</p>
</div>

<div class="calibration-note">
<p><strong>Calibration:</strong> At the selected {threshold:.0%} threshold, the estimated false-positive rate is approximately {float(calibration_report.get("estimated_false_positive_rate", 0.0))*100:.1f}% based on benchmark calibration guidance. {_escape_html(str(calibration_report.get("overfit_guard", "")))}</p>
<p><strong>Important:</strong> Engine weights and thresholds are tuned on historical training/validation data only — never on this assignment's test submissions. This prevents overfitting to specific assignments.</p>
</div>

<div class="class-baseline">
<p><strong>Class context:</strong> {class_context_note}</p>
{common_code_note}
</div>

<div class="reproducibility">
<p><strong>Reproducibility:</strong> Submission set hash {_escape_html(str(reproducibility_report.get("submission_set_hash", ""))[:16])}. {_escape_html(str(reproducibility_report.get("cache_note", "")))}</p>
<p>Tools used: {"".join(f'<span class="tool-chip">{_escape_html(str(tool))}</span>' for tool in selected_tools)}</p>
</div>

<div class="ai-caution">
<p><strong>AI-text detection caution:</strong> AI scores are probabilistic and should not be used as the sole basis for adverse actions. {_escape_html(str(ai_text_trust.get("false_positive_policy", "")))} Humanizer recall is tracked separately for {_escape_html(", ".join(ai_text_trust.get("humanizer_tools", [])))}.</p>
<p class="ai-warning">AI detection alone cannot trigger a high or critical risk classification — it must be combined with other signals (structural, token, web matches, etc.). Borderline AI results are queued for manual review only.</p>
</div>

<ul class="policy-list">
{"".join(f'<li>{_escape_html(str(item))}</li>' for item in (mode_policy.get("calibration") or [])[:4])}
</ul>
</div>

<div class="evidence-surfaces">
<div class="section-title">Evidence Surfaces (What You'll See When You Click)</div>
<div class="evidence-grid">
<div class="evidence-card">
<div class="evidence-icon">📄</div>
<div class="evidence-title">Side-by-Side Diff</div>
<div class="evidence-desc">When you click on a case, you'll see the two submitted files displayed side-by-side with matching regions highlighted. Matched lines appear in yellow; highly similar regions appear in red.</div>
</div>
<div class="evidence-card">
<div class="evidence-icon">🌳</div>
<div class="evidence-title">AST Match Visualization</div>
<div class="evidence-desc">For structural matches, an AST subtree view shows which code structures are shared. This helps distinguish legitimate shared patterns from copied logic.</div>
</div>
<div class="evidence-card">
<div class="evidence-icon">🔗</div>
<div class="evidence-title">Web-Source Matches</div>
<div class="evidence-desc">If web matching is enabled, any matches to public code sources (GitHub gists, Stack Overflow, tutorials) are shown with links. Clicking takes you directly to the source.</div>
</div>
<div class="evidence-card">
<div class="evidence-icon">🤖</div>
<div class="evidence-title">AI Probability Gauge</div>
<div class="evidence-desc">An AI-text probability indicator appears when AI detection is enabled. Remember: this is a probabilistic signal, not an accusation. Borderline results are flagged for manual review only.</div>
</div>
</div>
<p class="evidence-note">The evidence surfaces available depend on the assignment mode and which engines were active for this analysis. For <strong>{_escape_html(str(mode_name))} v{_escape_html(str(mode_version))}</strong>, the following evidence views are provided: {', '.join(e.replace('_', ' ').title() for e in mode_evidence_surfaces) if mode_evidence_surfaces else 'See detailed findings below'}.</p>
</div>

<div class="signature-row">
<div><div class="sig-line">Instructor Signature</div></div>
<div><div class="sig-line">Date</div></div>
</div>

<div class="footer">
<p>Case ID: {job_id} | {now.strftime('%Y-%m-%d %H:%M:%S')}</p>
<p>This report is confidential and intended solely for academic integrity review.</p>
</div>
</div>
</body></html>"""
    output_path.write_text(html, encoding="utf-8")


@app.get("/")
async def root():
    """Root endpoint returning API information."""
    return {
        "message": "Welcome to IntegrityDesk API",
        "version": "1.0.0",
        "docs": "/docs",
    }


@app.get("/health")
async def health():
    """Liveness probe for load balancers and systemd health checks."""
    return {"status": "healthy"}


@app.get("/api/settings")
async def get_settings(request: Request):
    current_user = _require_current_user(request, admin_only=False)
    return JSONResponse(content=_build_settings_payload(current_user.get("tenant_id")))


@app.get("/api/upload-settings")
async def get_upload_settings(request: Request):
    current_user = _require_current_user(request)
    from src.backend.engines.scoring.assignment_modes import assignment_modes_payload

    payload = _build_settings_payload(current_user.get("tenant_id"))
    engine_weights = _get_upload_engine_weights(current_user.get("tenant_id"))
    active_engines = [
        ENGINE_DISPLAY_LABELS.get(key, key.replace("_", " ").title())
        for key, value in engine_weights.items()
        if _coerce_float(value) > 0
    ]
    return JSONResponse(
        content={
            "default_threshold": payload.get(
                "default_threshold", settings.DEFAULT_THRESHOLD
            ),
            "active_engines": active_engines,
            "active_engine_keys": [
                key for key, value in engine_weights.items() if _coerce_float(value) > 0
            ],
            "assignment_modes": assignment_modes_payload(),
            "learned_scoring": _learned_scoring_status(),
        }
    )


@app.get("/api/assignment-modes")
async def get_assignment_modes_catalog() -> dict[str, Any]:
    """Return professor-facing assignment modes and preprocessing policy."""
    from src.backend.engines.scoring.assignment_modes import assignment_modes_payload

    return assignment_modes_payload()


@app.post("/api/assignment-modes/suggest")
async def suggest_assignment_mode(request: Request) -> dict[str, Any]:
    """Suggest an assignment mode from professor-provided metadata."""
    _require_current_user(request)
    from src.backend.engines.scoring.assignment_modes import recommend_assignment_mode

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid suggestion payload")

    filenames = (
        payload.get("filenames") if isinstance(payload.get("filenames"), list) else []
    )
    content_samples = (
        payload.get("content_samples")
        if isinstance(payload.get("content_samples"), list)
        else []
    )
    return recommend_assignment_mode(
        assignment_name=str(payload.get("assignment_name") or ""),
        course_name=str(payload.get("course_name") or ""),
        filenames=[str(name) for name in filenames[:200]],
        content_samples=[str(sample)[:2000] for sample in content_samples[:20]],
    )


def _number_setting(minimum: float, maximum: float, integer: bool = True):
    """Validator: a number in ``[minimum, maximum]`` (an int when ``integer``)."""

    def check(value: Any) -> int | float:
        if isinstance(value, bool):
            # ValueError on purpose: the caller turns it into a field message.
            raise ValueError("must be a number")  # noqa: TRY004
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError("must be a number") from None
        if integer and not number.is_integer():
            raise ValueError("must be a whole number")
        if not minimum <= number <= maximum:
            raise ValueError(f"must be between {minimum:g} and {maximum:g}")
        return int(number) if integer else number

    return check


def _choice_setting(*choices: str):
    """Validator: one of ``choices`` (case-insensitive)."""

    def check(value: Any) -> str:
        text = str(value or "").strip().lower()
        if text not in choices:
            raise ValueError(f"must be one of: {', '.join(choices)}")
        return text

    return check


def _url_setting(value: Any) -> str:
    """Validator: empty, or an http(s) URL."""
    text = str(value or "").strip()
    if text and urlparse(text).scheme not in ("http", "https"):
        raise ValueError("must be an http:// or https:// URL")
    return text.rstrip("/") if text else ""


def _webhook_url_setting(value: Any) -> str:
    """Validator: empty, or a public https URL (the server POSTs to it)."""
    from src.backend.api.routes.jobs import validate_webhook_url

    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return (validate_webhook_url(text) or "").rstrip("/")
    except HTTPException as exc:
        raise ValueError(
            "must be a public https:// URL without a username or password"
        ) from exc


def _device_setting(value: Any) -> str:
    """Same rule as AppSettings.EMBEDDING_DEVICE: auto, cpu, mps, cuda or cuda:N."""
    text = str(value or "").strip().lower()
    if not re.fullmatch(r"auto|cpu|mps|cuda(:\d+)?", text):
        raise ValueError("must be auto, cpu, mps, cuda or cuda:N")
    return text


def _bool_setting(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError("must be true or false")


def _email_setting(value: Any) -> str:
    text = str(value or "").strip()
    if text and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text):
        raise ValueError("must be an email address")
    return text


#: Server-side checks for workspace settings (PATCH /api/settings).
SETTINGS_VALIDATORS: dict[str, Callable[[Any], Any]] = {
    "default_threshold": _number_setting(0.05, 0.99, integer=False),
    "max_file_size_mb": _number_setting(1, 4096),
    "max_files_per_job": _number_setting(2, 100000),
    "batch_size": _number_setting(1, 10000),
    "embedding_batch_size": _number_setting(1, 4096),
    "embedding_server_port": _number_setting(1, 65535),
    "email_port": _number_setting(1, 65535),
    "embedding_device": _device_setting,
    "embedding_runtime": _choice_setting(
        "local_unixcoder", "local", "unixcoder", "remote_openai_compatible", "none"
    ),
    "email_backend": _choice_setting("console", "smtp", "sendgrid"),
    "email_use_tls": _bool_setting,
    "email_from": _email_setting,
    "source_scan_enabled": _bool_setting,
    "webhook_url": _webhook_url_setting,
    "notify_email_on_finish": _bool_setting,
    "openai_base_url": _url_setting,
    "embedding_server_url": _url_setting,
}


@app.patch("/api/settings")
async def update_settings(request: Request):
    from src.backend.engines.scoring.fusion_policy import (
        evaluate_weight_change_governance,
    )

    current_user = _require_current_user(request, admin_only=True)
    data = await _read_json_object(request)
    tenant_id = current_user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(
            status_code=400,
            detail="Admin account is not attached to a workspace tenant",
        )
    # Validate before anything is stored: values such as a -5 threshold, 0
    # files per job or port "abc" used to be saved and then broke analysis.
    errors: dict[str, str] = {}
    for key in list(data):
        if key in PLATFORM_ONLY_SETTING_KEYS:
            errors[key] = "is a server-wide setting and cannot be changed here"
            continue
        if key in SETTINGS_VALIDATORS:
            try:
                data[key] = SETTINGS_VALIDATORS[key](data[key])
            except ValueError as exc:
                errors[key] = str(exc)
    if errors:
        raise HTTPException(
            status_code=400,
            detail={"message": "Some settings are invalid", "fields": errors},
        )

    with SessionLocal() as db:
        tenant = db.get(Tenant, tenant_id)
        if not tenant:
            raise HTTPException(status_code=404, detail="Workspace tenant not found")

        stored_settings = dict(tenant.settings or {})
        applied = {}
        ignored: dict[str, str] = {}
        governance_result = None
        weight_audit = None

        for key, value in data.items():
            if key not in SETTINGS_ATTR_MAP and key != "professor_profile":
                continue
            if key in SECRET_SETTING_KEYS and value == "":
                continue
            # null removes a saved credential, so the workspace falls back to
            # the server's own key (blank above means "keep it").
            if key in SECRET_SETTING_KEYS and value is None:
                stored_settings.pop(key, None)
                provider_name = LEGACY_KEY_PROVIDERS.get(key)
                if provider_name:
                    provider_keys = dict(stored_settings.get("llm_api_keys") or {})
                    provider_keys.pop(provider_name, None)
                    stored_settings["llm_api_keys"] = provider_keys
                applied[key] = False
                continue
            if key == "engine_weights":
                value = _normalize_engine_weights(value)
                # These are the weights this workspace's analyses use, so the
                # validation-evidence rule applies here (it used to guard only
                # the shared engine config, while these were saved anyway).
                previous_weights = _normalize_engine_weights(
                    stored_settings.get("engine_weights")
                    or USER_EDITABLE_SETTINGS_DEFAULTS["engine_weights"]
                )
                governance_result = evaluate_weight_change_governance(
                    previous_weights, value, data.get("weight_governance_evidence")
                )
                weight_audit = (previous_weights, value, governance_result.allowed)
                if (
                    governance_result.requires_validation
                    and not governance_result.allowed
                ):
                    ignored[key] = "changed weights need validation evidence"
                    continue
            if key == "source_scan_sites":
                value = _normalize_source_scan_sites(value)
            if key in ("llm_provider", "llm_fallback_provider"):
                from src.backend.integrations.provider_catalog import (
                    get_provider_spec,
                )

                raw_provider = str(value or "").strip().lower()
                if not raw_provider:
                    value = ""
                else:
                    try:
                        value = get_provider_spec(raw_provider).key
                    except ValueError:
                        ignored[key] = f"unsupported provider {raw_provider!r}"
                        continue
            if key == "llm_api_keys":
                if not isinstance(value, dict):
                    continue
                # An empty entry means "keep the stored key" (the frontend
                # blanks masked secrets before saving), mirroring the legacy
                # single-vendor key handling above.
                merged_keys = dict(stored_settings.get("llm_api_keys") or {})
                for provider_name, key_value in value.items():
                    provider_key = str(provider_name).strip().lower()
                    if provider_key and key_value is None:
                        merged_keys.pop(provider_key, None)
                        for legacy, legacy_provider in LEGACY_KEY_PROVIDERS.items():
                            if legacy_provider == provider_key:
                                stored_settings.pop(legacy, None)
                    elif provider_key and key_value:
                        merged_keys[provider_key] = str(key_value)
                value = merged_keys
            if key == "llm_model_overrides":
                if not isinstance(value, dict):
                    continue
                value = {
                    str(name).strip().lower(): str(model or "").strip()
                    for name, model in value.items()
                    if str(name).strip()
                }
            if key == "llm_base_urls":
                if not isinstance(value, dict):
                    continue
                value = {
                    str(name).strip().lower(): str(url or "").strip().rstrip("/")
                    for name, url in value.items()
                    if str(name).strip()
                }
            if key == "professor_profile":
                from src.backend.engines.scoring.professor_profiles import (
                    apply_professor_profile,
                )

                value = dict(apply_professor_profile(value).profile.__dict__)
            stored_settings[key] = value
            if key == "llm_api_keys":
                # Never echo stored keys back to the client.
                applied[key] = {str(name): True for name in value}
            else:
                applied[key] = bool(value) if key in SECRET_SETTING_KEYS else value
            if key == "professor_profile":
                continue

        # When only a professor profile is sent (no explicit engine weights),
        # derive and persist the profile-based weights so the advanced sliders
        # and the detection config stay in sync with the selected profile.
        if "professor_profile" in data and "engine_weights" not in data:
            from src.backend.engines.scoring.professor_profiles import (
                apply_professor_profile,
                professor_profile_to_engine_weights,
            )

            applied_profile = apply_professor_profile(data["professor_profile"])
            stored_settings["engine_weights"] = professor_profile_to_engine_weights(
                applied_profile
            )

        # Keep the generic per-provider key map in sync with the legacy
        # single-vendor fields so both entry points stay equivalent.
        for legacy_key, provider_name in LEGACY_KEY_PROVIDERS.items():
            legacy_value = data.get(legacy_key)
            if legacy_value:
                synced_keys = dict(stored_settings.get("llm_api_keys") or {})
                synced_keys[provider_name] = str(legacy_value)
                stored_settings["llm_api_keys"] = synced_keys

        # Credentials are sealed with AES-256-GCM before they are stored.
        if secret_box.is_available():
            stored_settings = secret_box.seal_record(stored_settings, str(tenant_id))
        elif _saves_new_credential(data):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "API keys and passwords can't be saved yet",
                    "fields": {
                        key: "can't be stored until the server's encryption key is "
                        "configured (ask your platform administrator)"
                        for key in _new_credential_keys(data)
                    },
                },
            )
        tenant.settings = stored_settings
        db.add(tenant)
        db.commit()

    # Secrets are not written to src/backend/.env.local any more: that one file
    # is every workspace's start-up config, so the last admin's keys became all
    # workspaces' defaults. Each request reads its own workspace's record.

    # Weights and profiles are kept per workspace (above) and are what its
    # analyses use. They used to be written into the shared engine config too,
    # so one workspace's save changed the defaults for every other workspace;
    # that file is platform calibration, edited via PUT engine-config.
    if weight_audit is not None:
        submitted_evidence = data.get("weight_governance_evidence")
        _record_weight_audit(
            "weights_updated",
            actor_user_id=current_user.get("id"),
            weights_before=weight_audit[0],
            weights_after=weight_audit[1],
            evidence=(
                submitted_evidence if isinstance(submitted_evidence, dict) else None
            ),
            allowed=weight_audit[2],
        )

    response: dict[str, Any] = {
        "status": "ok",
        "settings": applied,
        "source": "database",
    }
    if ignored:
        response["ignored"] = ignored
    if governance_result is not None:
        response["weight_governance"] = governance_result.to_dict()

    return JSONResponse(content=response)


@app.post("/api/settings/ai-provider/test")
async def test_ai_provider_connection(request: Request) -> dict[str, Any]:
    """Test an AI provider connection using the configured (or supplied) key.

    This makes a real minimal model call so the settings page can report an
    honest connection status instead of inferring it from a stored key.
    """
    _require_current_user(request, admin_only=True)
    from src.backend.integrations.llm_provider import test_provider_connection

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid test payload")
    from src.backend.integrations.provider_catalog import get_provider_spec

    provider = str(payload.get("provider") or "").strip()
    try:
        provider = get_provider_spec(provider).key
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    api_key_override = payload.get("api_key")
    api_key_override = str(api_key_override).strip() if api_key_override else None

    try:
        result = await test_provider_connection(provider, api_key_override)
    except Exception as exc:
        logger.exception("AI provider test failed unexpectedly")
        result = {
            "ok": False,
            "message": f"Test failed: {exc}",
            "provider": provider,
        }
    if not result.get("ok"):
        result["message"] = (
            f"Connection failed: {result.get('message', 'unknown error')}"
        )
    return result


@app.get("/api/settings/ai-providers")
async def get_ai_providers(request: Request) -> dict[str, Any]:
    """Return the catalog of supported AI providers (no secrets included)."""
    _require_current_user(request, admin_only=True)
    from src.backend.integrations.provider_catalog import provider_catalog_payload

    return {
        "providers": provider_catalog_payload(),
        "default_provider": settings.LLM_PROVIDER,
        "fallback_provider": settings.LLM_FALLBACK_PROVIDER,
    }


@app.get("/api/settings/ai-providers/models")
async def get_ai_provider_models(
    request: Request,
    provider: str = "",
    refresh: int = 0,
) -> dict[str, Any]:
    """Return the most useful current models a provider offers.

    Models are discovered live from the vendor's model-listing endpoint (with
    a short in-memory cache) so the settings page always offers the latest
    models instead of a hardcoded list. Falls back to the provider's
    recommended IDs when discovery is impossible (for example no API key yet).
    """
    _require_current_user(request, admin_only=True)
    from src.backend.integrations.llm_provider import configured_api_key
    from src.backend.integrations.provider_catalog import (
        get_provider_spec,
        list_provider_models,
        normalize_provider,
    )

    key = normalize_provider(provider) or str(settings.LLM_PROVIDER or "openai")
    try:
        spec = get_provider_spec(key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    base_url_override = (settings.LLM_BASE_URLS or {}).get(spec.key) or None
    return await list_provider_models(
        spec.key,
        api_key=configured_api_key(spec.key),
        base_url=base_url_override,
        refresh=bool(refresh),
    )


@app.post("/api/analyze/evidence-summary")
async def analyze_evidence_summary(request: Request) -> dict[str, Any]:
    """Generate a neutral evidence-based summary for a submission pair.

    Uses the configured OpenAI/Anthropic key when available and falls back to
    a heuristic feature summary otherwise.
    """
    _require_current_user(request)
    from src.backend.integrations.llm_provider import summarize_pair_evidence

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid summary payload")
    code_a = str(payload.get("code_a") or "")
    code_b = str(payload.get("code_b") or "")
    if not code_a or not code_b:
        raise HTTPException(status_code=400, detail="code_a and code_b are required")
    features = payload.get("features")
    if not isinstance(features, dict):
        features = {}
    features = {str(k): float(v) if v is not None else 0.0 for k, v in features.items()}
    provider = str(payload.get("provider") or "openai").strip().lower()

    try:
        result = await summarize_pair_evidence(
            code_a,
            code_b,
            features,
            provider=provider,
            api_key_override=payload.get("api_key"),
            file_a=str(payload.get("file_a") or "file_a"),
            file_b=str(payload.get("file_b") or "file_b"),
            task=str(payload.get("task") or "evidence"),
        )
    except Exception as exc:
        logger.exception("Evidence summary generation failed unexpectedly")
        return {
            "summary": "Evidence summary unavailable.",
            "provider": "error",
            "source": "error",
            "fallback_reason": str(exc),
        }
    return result


# === SETTINGS API ENDPOINTS ===


@app.post("/api/settings/email/test")
async def test_email_delivery(request: Request) -> dict[str, Any]:
    """Send a test email so admins can verify the delivery backend.

    The recipient defaults to the signed-in administrator's address so the
    button works without extra input, but an explicit ``email`` may be supplied
    to check an alternate mailbox.
    """
    current_user = _require_current_user(request, admin_only=True)
    from src.backend.infrastructure.email_service import EmailService

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid test payload")

    recipient = str(payload.get("email") or current_user.get("email") or "").strip()
    if not recipient:
        raise HTTPException(status_code=400, detail="No recipient email available")

    backend = EmailService._get_backend()
    ok = await EmailService.send_test_email(recipient)
    return {
        "ok": bool(ok),
        "recipient": recipient,
        "backend": backend,
        "message": (
            f"Test email accepted by the '{backend}' backend."
            if ok
            else "Delivery failed. Check the backend configuration and credentials."
        ),
    }


@app.post("/api/settings/webhook/test")
async def test_webhook_delivery(request: Request) -> dict[str, Any]:
    """POST a signed test event to the workspace's saved webhook URL."""
    _require_current_user(request, admin_only=True)
    from src.backend.application.services.job_notifications import post_webhook

    raw = settings.WEBHOOK_URL
    url = (raw.get_secret_value() if hasattr(raw, "get_secret_value") else raw) or ""
    if not url.strip():
        return {"ok": False, "message": "Save a webhook URL first."}
    payload = {
        "event": "test",
        "message": "IntegrityDesk webhook test",
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }
    ok = await run_in_threadpool(post_webhook, url.strip(), payload)
    return {
        "ok": bool(ok),
        "message": (
            "The receiver accepted the test event."
            if ok
            else "The test event was not accepted. Check that the URL is a public "
            "https address and that the receiver answers with a 2xx status."
        ),
    }


@app.get("/api/settings/engine-config")
async def get_engine_config(request: Request):
    """Get current engine configuration for settings page (admin only)."""
    _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.fusion_engine import load_engine_config

    config = load_engine_config()
    return {
        "weights": config.get("weights", {}),
        "baselines": config.get("baseline_correction", {}).get("baselines", {}),
        "arbitration": config.get("arbitration", {}),
        "ast_boost": config.get("ast_boost", {}),
        "decision": config.get("decision", {}),
        "thresholds": config.get("thresholds", {}),
        "toggles": config.get("toggles", {}),
        "performance": config.get("performance", {}),
        "advanced": config.get("advanced", {}),
        "score_normalization": config.get("score_normalization", {}),
        "fusion_presets": config.get("fusion_presets", {}),
        "weight_governance": config.get("weight_governance", {}),
        "assignment_modes": config.get("assignment_modes", {}),
    }


@app.put("/api/settings/engine-config")
async def update_engine_config(request: Request, config_update: dict[str, Any]):
    """Update engine configuration (admin only)."""
    current_user = _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.fusion_engine import (
        load_engine_config,
        save_engine_config,
    )
    from src.backend.engines.scoring.fusion_policy import (
        evaluate_weight_change_governance,
    )

    try:
        # Load current config
        current_config = load_engine_config()

        # Merge updates section by section. A shallow merge replaced a whole
        # section, so saving one toggle erased the others. GET returns the
        # baselines at the top level, so map them back to where the engine reads
        # them, and keep the request-only evidence out of the config file.
        from src.backend.api.routes.settings import deep_merge

        update = {
            key: value
            for key, value in config_update.items()
            if key not in ("baselines", "weight_governance_evidence")
        }
        if "baselines" in config_update:
            if not isinstance(config_update["baselines"], dict):
                raise HTTPException(status_code=400, detail="baselines must be an object")
            update = deep_merge(
                update,
                {"baseline_correction": {"baselines": config_update["baselines"]}},
            )
        updated_config = deep_merge(current_config, update)
        governance_result = None
        if "weights" in config_update:
            governance_result = evaluate_weight_change_governance(
                current_config.get("weights", {}),
                updated_config.get("weights", {}),
                config_update.get("weight_governance_evidence"),
            )
            if not governance_result.allowed:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "message": "Default weight changes require validation evidence",
                        "weight_governance": governance_result.to_dict(),
                    },
                )

        # Validate weights sum to 1.0
        if updated_config.get("weights"):
            total = sum(updated_config["weights"].values())
            if abs(total - 1.0) > 0.001:
                raise HTTPException(
                    status_code=400, detail=f"Weights must sum to 1.0, got {total:.3f}"
                )

        # Validate value ranges (0-1)
        validate_sections = ["weights", "thresholds"]
        for section in validate_sections:
            if section in updated_config:
                for key, value in updated_config[section].items():
                    if isinstance(value, (int, float)) and not 0.0 <= value <= 1.0:
                        raise HTTPException(
                            status_code=400,
                            detail=f"{section}.{key} must be between 0.0 and 1.0, got {value}",
                        )

        # Save configuration
        save_engine_config(updated_config)
        if "weights" in config_update:
            _record_weight_audit(
                "weights_updated",
                actor_user_id=current_user.get("id"),
                weights_before=current_config.get("weights", {}),
                weights_after=updated_config.get("weights", {}),
                evidence=(
                    config_update.get("weight_governance_evidence")
                    if isinstance(config_update.get("weight_governance_evidence"), dict)
                    else None
                ),
                allowed=governance_result.allowed if governance_result else None,
            )

        response: dict[str, Any] = {
            "success": True,
            "message": "Engine configuration updated successfully",
        }
        if governance_result is not None:
            response["weight_governance"] = governance_result.to_dict()
        return response

    except HTTPException:
        raise
    except Exception as e:
        logger.warning("Engine settings update rejected: %s", e)
        raise HTTPException(status_code=400, detail="Invalid engine settings.")


@app.post("/api/settings/calibrate")
async def trigger_calibration(request: Request) -> dict[str, Any]:
    """Run a read-only calibration benchmark (admin only).

    Measures current-engine accuracy on synthetic labeled pairs and reports
    the optimal threshold. Changes nothing: applying any finding is a
    separate, deliberate settings save.
    """
    _require_current_user(request, admin_only=True)
    try:
        from src.backend.engines.scoring.fusion_engine import FusionEngine

        # CPU-bound for minutes: keep it off the event loop so the API stays
        # responsive while calibration runs.
        result = await run_in_threadpool(FusionEngine.run_calibration_benchmark)

        if result.get("status") == "failed":
            raise HTTPException(
                status_code=500,
                detail=f"Calibration failed: {result.get('error', 'unknown error')}",
            )

        return {
            "success": True,
            "message": "Calibration completed successfully",
            "results": result,
        }

    except HTTPException:
        raise
    except Exception:
        logger.exception("Engine calibration failed")
        raise HTTPException(
            status_code=500, detail="Calibration failed. See server logs for details."
        )


@app.get("/api/settings/validation")
async def validate_current_config():
    """Validate current configuration for issues."""
    from src.backend.engines.scoring.fusion_engine import load_engine_config
    from src.backend.engines.scoring.fusion_policy import (
        default_score_normalizer,
        evaluate_weight_change_governance,
    )

    config = load_engine_config()
    issues = []

    # Check weights sum
    if "weights" in config:
        total = sum(config["weights"].values())
        if abs(total - 1.0) > 0.001:
            issues.append(f"Weights don't sum to 1.0 (current: {total:.3f})")

    # Check value ranges
    for section in ["weights", "thresholds"]:
        if section in config:
            for key, value in config[section].items():
                if isinstance(value, (int, float)) and not 0.0 <= value <= 1.0:
                    issues.append(f"{section}.{key} out of range: {value}")

    advanced = config.get("advanced", {})
    stored_evidence = advanced.get("weight_governance_evidence")
    needs_validation = bool(advanced.get("weights_need_validation"))
    governance_block: dict[str, Any] = {
        "needs_validation": needs_validation,
        "changed_engines": [],
        "evidence": dict(stored_evidence) if isinstance(stored_evidence, dict) else {},
        "warnings": [],
    }
    if needs_validation:
        from src.backend.engines.scoring.fusion_engine import DEFAULT_WEIGHTS

        pending = evaluate_weight_change_governance(
            DEFAULT_WEIGHTS,
            config.get("weights", {}),
            stored_evidence,
        )
        governance_block["changed_engines"] = _direct_changed_engines(
            DEFAULT_WEIGHTS, config.get("weights", {})
        )
        governance_block["warnings"] = pending.warnings
        issues.extend(pending.warnings)

    normalizer = default_score_normalizer()

    return {
        "valid": len(issues) == 0,
        "issues": issues,
        "weight_governance": governance_block,
        "config_summary": {
            "weights_count": len(config.get("weights", {})),
            "thresholds_count": len(config.get("thresholds", {})),
            "toggles_enabled": sum(
                1 for value in config.get("toggles", {}).values() if value is True
            ),
            "normalization_rules_count": len(normalizer.rules),
            "fusion_presets_count": len(config.get("fusion_presets", {})),
        },
    }


@app.get("/api/system/status")
async def get_system_status(request: Request) -> dict[str, Any]:
    """Live service-health overview for the Settings → System tab.

    Fans out database, embedding, LLM, GPU and disk probes concurrently.
    No probe can fail the request: each degrades to ``down``/``unconfigured``.
    """
    _require_current_user(request, admin_only=True)
    from src.backend.integrations.system_status import collect_system_status

    return await collect_system_status(reports_dir=str(REPORTS_DIR))


@app.post("/api/settings/weight-governance-evidence")
async def attach_weight_governance_evidence(request: Request) -> dict[str, Any]:
    """Record validation evidence for pending default weight changes.

    The Configuration Check keeps warning until a weight change names its
    validation run, benchmark dataset and metric snapshot on the validation
    split. This endpoint stores that evidence; when it satisfies governance
    the pending-validation flag is cleared as well.
    """
    current_user = _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.fusion_engine import (
        DEFAULT_WEIGHTS,
        load_engine_config,
        save_engine_config,
    )
    from src.backend.engines.scoring.fusion_policy import (
        evaluate_weight_change_governance,
    )

    payload = await _read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid evidence payload")
    evidence: dict[str, Any] = {
        "validation_run_id": str(payload.get("validation_run_id") or "").strip(),
        "benchmark_dataset_id": str(payload.get("benchmark_dataset_id") or "").strip(),
        "metric_snapshot": payload.get("metric_snapshot"),
        "split": "validation",
    }
    if isinstance(evidence["metric_snapshot"], str):
        evidence["metric_snapshot"] = evidence["metric_snapshot"].strip()
    missing = [
        field
        for field in ("validation_run_id", "benchmark_dataset_id", "metric_snapshot")
        if not evidence.get(field)
    ]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing validation evidence: {', '.join(missing)}",
        )
    config = load_engine_config()
    advanced = config.get("advanced")
    if not isinstance(advanced, dict):
        config["advanced"] = advanced = {}
    advanced["weight_governance_evidence"] = evidence
    governance_result = evaluate_weight_change_governance(
        DEFAULT_WEIGHTS, config.get("weights", {}), evidence
    )
    cleared = governance_result.allowed
    if cleared:
        advanced.pop("weights_need_validation", None)
    save_engine_config(config)
    _record_weight_audit(
        "evidence_attached",
        actor_user_id=current_user.get("id"),
        weights_after=config.get("weights", {}),
        evidence=evidence,
        allowed=cleared,
    )
    return {
        "ok": cleared,
        "cleared": cleared,
        "weight_governance": governance_result.to_dict(),
        "message": (
            "Validation evidence recorded — weight warnings cleared."
            if cleared
            else "Evidence recorded, but governance still warns: "
            + "; ".join(governance_result.warnings)
        ),
    }


def _direct_changed_engines(
    baseline: dict[str, Any], current: dict[str, Any], tolerance: float = 0.0001
) -> list[str]:
    """List engines whose raw weights differ, without normalization.

    Governance gates on *normalized* weights (scaling every engine equally is
    a no-op), but that reshuffles every share when a single engine is tuned —
    useless for telling the admin what they actually edited. This compares
    raw values with the same tolerance so the UI names the real edits.

    Args:
        baseline: Reference weights (shipped defaults).
        current: Live weights.
        tolerance: Minimum absolute difference that counts as a change.

    Returns:
        Sorted engine names whose raw weights differ.
    """
    changed: list[str] = []
    for key in set(baseline) | set(current):
        try:
            before = float(baseline.get(key, 0.0) or 0.0)
            after = float(current.get(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(before - after) > tolerance:
            changed.append(str(key))
    return sorted(changed)


def _record_weight_audit(
    action: str,
    actor_user_id: str | None = None,
    weights_before: dict[str, Any] | None = None,
    weights_after: dict[str, Any] | None = None,
    evidence: dict[str, Any] | None = None,
    allowed: bool | None = None,
    note: str | None = None,
) -> None:
    """Append a weight-governance audit row; never raises.

    The audit trail must not break the action it records: any persistence
    failure is logged and swallowed. Callers pass plain JSON-safe dicts.

    Args:
        action: One of ``weights_updated``, ``evidence_attached``,
            ``reverted_to_defaults``.
        actor_user_id: Admin user id, when a principal is available.
        weights_before: Weights before the change, if known.
        weights_after: Weights after the change, if known.
        evidence: Validation evidence attached or used, if any.
        allowed: Governance verdict, when one was computed.
        note: Free-text context.
    """
    try:
        with SessionLocal() as db:
            db.add(
                WeightAudit(
                    action=action,
                    actor_user_id=actor_user_id,
                    weights_before=weights_before,
                    weights_after=weights_after,
                    evidence=evidence,
                    allowed=allowed,
                    note=note,
                )
            )
            db.commit()
    except Exception:
        logger.warning("Could not record weight audit event", exc_info=True)


def _latest_labeled_benchmark_run() -> tuple[str, dict[str, Any]] | None:
    """Return the newest benchmark run carrying ground-truth labels.

    Returns:
        A ``(run_id, run_payload)`` tuple, or ``None`` when no labeled run
        exists on disk. Corrupt files are skipped, never fatal.
    """
    try:
        paths = sorted(
            BENCHMARK_RUNS_DIR.glob("*.json"),
            key=lambda path: path.stat().st_mtime if path.exists() else 0.0,
            reverse=True,
        )
    except OSError:
        return None
    for path in paths[:10]:
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if (
            isinstance(run, dict)
            and run.get("has_ground_truth")
            and run.get("pair_results")
        ):
            run_id = str(run.get("run_id") or run.get("id") or path.stem)
            return run_id, run
    return None


def _benchmark_run_evidence(run_id: str, run: dict[str, Any]) -> dict[str, Any]:
    """Build governance evidence from a labeled benchmark run.

    Args:
        run_id: Stable identifier for the run (payload id or filename).
        run: Decoded benchmark run payload.

    Returns:
        An evidence dict satisfying the governance policy.
    """
    summary = run.get("summary") if isinstance(run.get("summary"), dict) else {}
    evaluation = (
        run.get("evaluation") if isinstance(run.get("evaluation"), dict) else {}
    )
    tool_scores = (
        run.get("tool_scores") if isinstance(run.get("tool_scores"), dict) else {}
    )
    primary = (
        "integritydesk"
        if "integritydesk" in tool_scores
        else next(iter(tool_scores), None)
    )
    tool_metrics = (
        evaluation.get(primary)
        if primary and isinstance(evaluation.get(primary), dict)
        else {}
    )
    metrics = {
        key: tool_metrics.get(key)
        for key in (
            "precision",
            "recall",
            "f1",
            "auc_pr",
            "false_positive_rate",
            "best_threshold",
            "fixed_threshold",
        )
        if tool_metrics.get(key) is not None
    }
    pairs = run.get("pair_results") or []
    dataset = str(
        run.get("dataset_id")
        or summary.get("dataset_name")
        or run.get("dataset")
        or "benchmark"
    )
    return {
        "validation_run_id": run_id,
        "benchmark_dataset_id": dataset,
        "metric_snapshot": {
            "dataset": dataset,
            "tool": primary or "integritydesk",
            "metrics": metrics,
            "pairs": len(pairs) if isinstance(pairs, list) else 0,
        },
        "split": "validation",
    }


@app.post("/api/settings/weight-governance-evidence/auto")
async def attach_weight_governance_evidence_auto(
    request: Request,
) -> dict[str, Any]:
    """Attach the newest labeled benchmark run as validation evidence.

    One-click resolution for the Configuration Check warnings when a real
    benchmark run exists: the run id, dataset and metric snapshot are taken
    from the stored run instead of typed by hand.
    """
    current_user = _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.fusion_engine import (
        DEFAULT_WEIGHTS,
        load_engine_config,
        save_engine_config,
    )
    from src.backend.engines.scoring.fusion_policy import (
        evaluate_weight_change_governance,
    )

    config = load_engine_config()
    advanced = config.get("advanced")
    if not isinstance(advanced, dict):
        config["advanced"] = advanced = {}
    found = _latest_labeled_benchmark_run()
    if found is None:
        raise HTTPException(
            status_code=404,
            detail="No labeled benchmark runs found. Run a benchmark with ground truth first, or fill the evidence form manually.",
        )
    run_id, run = found
    evidence = _benchmark_run_evidence(run_id, run)
    advanced["weight_governance_evidence"] = evidence
    governance_result = evaluate_weight_change_governance(
        DEFAULT_WEIGHTS, config.get("weights", {}), evidence
    )
    cleared = governance_result.allowed
    if cleared:
        advanced.pop("weights_need_validation", None)
    save_engine_config(config)
    _record_weight_audit(
        "evidence_attached",
        actor_user_id=current_user.get("id"),
        weights_after=config.get("weights", {}),
        evidence=evidence,
        allowed=cleared,
        note=f"auto-attached from benchmark run {run_id}",
    )
    snapshot = evidence["metric_snapshot"]
    return {
        "ok": cleared,
        "cleared": cleared,
        "weight_governance": governance_result.to_dict(),
        "evidence": {
            "validation_run_id": evidence["validation_run_id"],
            "benchmark_dataset_id": evidence["benchmark_dataset_id"],
            "pairs": snapshot.get("pairs", 0),
        },
        "message": (
            f"Attached benchmark run {run_id} ({snapshot.get('pairs', 0)} labeled pairs) — weight warnings cleared."
            if cleared
            else "Attached benchmark run, but governance still warns: "
            + "; ".join(governance_result.warnings)
        ),
    }


@app.post("/api/settings/weight-governance-revert")
async def revert_weight_governance_to_defaults(
    request: Request,
) -> dict[str, Any]:
    """Revert default weights to shipped values, clearing validation state.

    The honest escape hatch when no validation evidence exists: instead of
    leaving an unevidenced change flagged forever, restore the validated
    shipped defaults so there is nothing left to validate.
    """
    current_user = _require_current_user(request, admin_only=True)
    from src.backend.engines.scoring.fusion_engine import (
        DEFAULT_WEIGHTS,
        load_engine_config,
        save_engine_config,
    )

    config = load_engine_config()
    previous_weights = dict(config.get("weights", {}))
    config["weights"] = dict(DEFAULT_WEIGHTS)
    advanced = config.get("advanced")
    if not isinstance(advanced, dict):
        config["advanced"] = advanced = {}
    advanced.pop("weights_need_validation", None)
    advanced.pop("weight_governance_evidence", None)
    save_engine_config(config)
    _record_weight_audit(
        "reverted_to_defaults",
        actor_user_id=current_user.get("id"),
        weights_before=previous_weights,
        weights_after=config.get("weights", {}),
        allowed=True,
    )
    return {
        "ok": True,
        "cleared": True,
        "message": "Default weights reverted to shipped values — validation warnings cleared.",
        "weights": config["weights"],
    }


@app.get("/api/settings/weight-audit")
async def list_weight_audit(request: Request, limit: int = 20):
    """Recent weight-governance audit entries, newest first (admin only).

    Args:
        request: Authenticated request (admin only).
        limit: Maximum entries to return (1-100).

    Returns:
        The audit trail backing the Configuration Check governance panel.
    """
    _require_current_user(request, admin_only=True)
    limit = max(1, min(int(limit or 20), 100))
    entries: list[dict[str, Any]] = []
    try:
        with SessionLocal() as db:
            rows = (
                db.query(WeightAudit)
                .order_by(WeightAudit.created_at.desc())
                .limit(limit)
                .all()
            )
            for row in rows:
                created = getattr(row, "created_at", None)
                entries.append(
                    {
                        "id": str(row.id),
                        "action": row.action,
                        "actor_user_id": (
                            str(row.actor_user_id) if row.actor_user_id else None
                        ),
                        "weights_before": row.weights_before,
                        "weights_after": row.weights_after,
                        "evidence": row.evidence,
                        "allowed": row.allowed,
                        "note": row.note,
                        "created_at": created.isoformat() if created else None,
                    }
                )
    except Exception:
        logger.warning("Weight audit listing unavailable", exc_info=True)
    return JSONResponse(content={"entries": entries})


def _purge_expired_jobs() -> int:
    """Run one retention sweep: delete jobs older than their tenant's ``retention_days``.

    Only the ``jobs`` row used to be deleted. The job's ``job.json``, reports and
    uploaded student code stayed on disk, and the job is loaded from ``job.json``
    first, so a purged analysis still opened with its results and came back in job
    lists. Each purged job's files and in-memory entry now go with the row.

    Returns:
        How many jobs were purged.
    """
    purged: list[str] = []
    with SessionLocal() as db:
        tenants = db.query(Tenant).filter(Tenant.retention_days.isnot(None)).all()
        for tenant in tenants:
            cutoff = datetime.now(timezone.utc) - timedelta(days=tenant.retention_days)
            expired_jobs = (
                db.query(Job)
                .filter(
                    Job.tenant_id == tenant.id,
                    Job.created_at < cutoff,
                    Job.status.in_(["completed", "failed", "cancelled"]),
                )
                .all()
            )
            for job in expired_jobs:
                purged.append(str(job.id))
                db.delete(job)
            if expired_jobs:
                db.commit()
                logger.info(
                    "Cleaned up %d expired jobs for tenant %s",
                    len(expired_jobs),
                    tenant.id,
                )
    for job_id in purged:
        _jobs.pop(job_id, None)
        shutil.rmtree(UPLOADS_DIR / job_id, ignore_errors=True)
        shutil.rmtree(_job_report_dir(job_id), ignore_errors=True)
    if purged:
        _JOB_LIST_CACHE.clear()
    return len(purged)


#: Seconds after startup before the first retention sweep.
_RETENTION_FIRST_SWEEP_DELAY_SECONDS = 300


def _cleanup_expired_jobs():
    """Apply each tenant's retention_days shortly after startup, then once a day.

    The first sweep used to wait a full day, so a server restarted more often
    than daily never applied retention at all.
    """
    import time

    time.sleep(_RETENTION_FIRST_SWEEP_DELAY_SECONDS)
    while True:
        try:
            _purge_expired_jobs()
        except Exception:
            logger.exception("Job cleanup worker error")
        time.sleep(86400)  # Run once per day


# ============================================================
# Integrity Assessment Report — Dean/Chair-grade export
# ============================================================


@app.get("/api/reports/integrity-assessment/{job_id}")
async def get_integrity_assessment_report(
    job_id: str,
    request: Request,
    format: str = Query("html", description="Output format: html, pdf, or json"),
):
    """Generate the class-level Integrity Assessment Report (HTML, PDF or JSON).

    It shows the highest-scoring pair and what raised its score, the matched
    code with the code matcher's block types, AI detection, class context, an
    evidence-chain hash and a student response template. It covers the whole
    check, names no student, and never decides misconduct.
    """
    from src.backend.infrastructure.integrity_assessment_report import (
        IntegrityAssessmentReportGenerator,
    )
    from src.backend.infrastructure.integrity_assessment_report_html import (
        render_integrity_report_html,
    )

    job_data = _require_job_access(job_id, request)
    if job_data is None:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    generator = IntegrityAssessmentReportGenerator()
    report = generator.generate_from_job(job_data)

    if format == "json":
        from fastapi.responses import JSONResponse

        return JSONResponse(content=report.to_dict())

    html_content = render_integrity_report_html(report)

    if format == "html":
        return HTMLResponse(content=html_content)

    # PDF
    from src.backend.infrastructure.integrity_assessment_report_pdf import (
        export_integrity_report_pdf,
    )

    pdf_bytes = export_integrity_report_pdf(report, html_content=html_content)
    # Check if it's actually HTML (PDF generation failed)
    if pdf_bytes[:15] == b"<!DOCTYPE html>" or pdf_bytes[:6] == b"<html>":
        logger.warning("PDF generation failed for %s; serving HTML", job_id)
        return HTMLResponse(content=pdf_bytes.decode("utf-8"))

    response = Response(content=pdf_bytes, media_type="application/pdf")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="integrity_report_{job_id}.pdf"'
    )
    return response


# ==================== Secondary router mounting ====================
# These two routers already carry their own `prefix`, so they are mounted here
# without an extra "/api" (which previously produced /api/api/... paths that the
# frontend could not reach). They are mounted last, at the end of the module, so
# that the canonical handlers defined above in server.py keep precedence on the
# handful of paths both definitions share (GET /api/courses, the settings
# calibration/validation endpoints). FastAPI matches the first registered route.
def _mount_secondary_routers() -> None:
    """Mount routers that must not shadow server.py's own route definitions."""
    from src.backend.api.routes import academic as academic_router
    from src.backend.api.routes import settings as settings_module

    app.include_router(settings_module.router)
    app.include_router(academic_router.router)


_mount_secondary_routers()


def _install_outer_middleware() -> None:
    """Install CORS and request-id tracing as the OUTERMOST middleware.

    Must run after every other middleware is registered (the last one added is
    outermost). Resulting order, outermost first: request id -> CORS ->
    dashboard session auth -> API-key auth -> routes.
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=sorted(frontend_origin_candidates),
        allow_credentials=True,
        # PATCH was missing although several endpoints use it (review, user
        # suspension, settings), so a cross-origin preflight for them was refused.
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "content-type",
            "authorization",
            "accept",
            "accept-language",
            "content-language",
            "*",
        ],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    app.add_middleware(RequestIdMiddleware)


_install_outer_middleware()

_cleanup_worker_started = False
_cleanup_worker_lock = threading.Lock()
_queue_watchdog_started = False
_queue_watchdog_lock = threading.Lock()


def _start_cleanup_worker() -> None:
    """Start the retention sweeper once per process.

    It used to start only inside ``main()``, so under ``uvicorn
    src.backend.api.server:app`` (how a deployment normally runs) retention was
    never enforced.
    """
    global _cleanup_worker_started
    with _cleanup_worker_lock:
        if _cleanup_worker_started:
            return
        _cleanup_worker_started = True
    threading.Thread(
        target=_cleanup_expired_jobs, daemon=True, name="job-cleanup-worker"
    ).start()


def _start_queue_watchdog() -> None:
    """Start the stuck-queue watchdog once per process (see workers/queue_watchdog)."""
    global _queue_watchdog_started
    with _queue_watchdog_lock:
        if _queue_watchdog_started:
            return
        _queue_watchdog_started = True
    from src.backend.workers.queue_watchdog import _watchdog_loop

    threading.Thread(target=_watchdog_loop, daemon=True, name="queue-watchdog").start()


@app.on_event("startup")
def _start_background_workers() -> None:
    _start_cleanup_worker()
    _start_queue_watchdog()


def main():
    import uvicorn

    _start_cleanup_worker()

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("BACKEND_PORT", "8000")))


if __name__ == "__main__":
    main()
