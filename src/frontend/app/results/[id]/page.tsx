// @ts-nocheck — TODO: add proper types (tracked in types/api.ts)

'use client';

import DashboardLayout from '@/components/DashboardLayout';
import { useAuth } from '@/components/AuthProvider';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useParams, useRouter } from 'next/navigation';
import Link from 'next/link';
import { apiClient } from '@/lib/apiClient';

interface WebAnalysisSubmission {
  name: string;
  match_count?: number;
}
import { ButtonLink, Card, Modal } from '@/components/saas/SaaSPrimitives';
import ShareDialog from '@/components/ShareDialog';
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  FileDown,
  Filter,
  Globe,
  Search,
  TreePine,
  GitBranch,
  BookOpen,
  Calendar,
  Undo2,
} from 'lucide-react';

// Dispositions available in the Pair Detail Inspector status dropdown.
// Values match the backend pair review statuses.
const REFERENCE_HEADERS = ['x-correlation-id', 'x-request-id'];

/** Generic, status-keyed text; a correlation id is appended when the backend sends one. */
function describeActionError(error, fallback) {
  const status = typeof error?.response?.status === 'number' ? error.response.status : undefined;
  const headers = error?.response?.headers || {};
  const reference = REFERENCE_HEADERS.map((name) => headers[name]).find((v) => typeof v === 'string' && v);

  let message = fallback;
  if (status === 401) message = 'Your session has expired. Please sign in again.';
  else if (status === 403) message = 'You don’t have permission to do that.';
  else if (status === 404) message = 'This analysis could not be found.';
  else if (status === 409) message = 'This analysis was changed elsewhere. Reload the page and try again.';
  else if (status === 429) message = 'Too many requests. Please wait a moment and try again.';

  return reference ? `${message} (Reference: ${reference})` : message;
}

const STATUS_OPTIONS = [
  { value: 'unreviewed', label: 'Unreviewed' },
  { value: 'needs_review', label: 'Needs review' },
  { value: 'confirmed', label: 'Confirmed' },
  { value: 'dismissed', label: 'Dismissed' },
  { value: 'escalated', label: 'Escalated' },
];

// A measured share as a percentage with one decimal under 10% ("1.5%") and none above ("56%").
function formatRate(value) {
  const pct = Math.max(0, Math.min(1, Number(value) || 0)) * 100;
  return `${pct < 10 ? Math.round(pct * 10) / 10 : Math.round(pct)}%`;
}

function formatMeasuredDate(iso) {
  const date = new Date(`${iso}T00:00:00`);
  return Number.isNaN(date.getTime())
    ? iso
    : `measured ${date.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })}`;
}

function formatPercent(value) {
  const num = Number(value) || 0;
  return `${Math.round(num * 100)}`;
}

function getAssignmentTitle(job) {
  return (
    (typeof job?.assignment_name === 'string' && job.assignment_name.trim()) ||
    (typeof job?.course_name === 'string' && job.course_name.trim()) ||
    'Analysis Results'
  );
}

function formatRunDate(iso) {
  if (!iso) {
    return 'unknown date';
  }
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) {
    return 'unknown date';
  }
  return `${date.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })} · ${date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}`;
}

// The backend always stores a threshold (0.5 when none was chosen, `_normalize_job`); 0.75 here made a job
// without one read as flagged at a cut-off the backend never used.
function getThreshold(job) {
  const threshold = Number(job?.threshold);
  return Number.isFinite(threshold) ? threshold : 0.5;
}

function sortResultsByScore(results) {
  return [...results].sort((a, b) => (Number(b.score) || 0) - (Number(a.score) || 0));
}

// A pair's band is the backend's `risk_level`, assigned from the cut-offs in `job.similarity_bands`
// (engines/similarity/fp_baseline.py). The page used to derive its own from the score with three
// different schemes (0.9/0.75/0.5 for the label, 0.75/0.45 for the colour, 0.75 for the high-risk count),
// so a 0.70 pair was High in the backend, amber in the table and missing from the count.
const BANDS = {
  critical: { label: 'Critical', order: 0, tone: 'bg-red-100 text-red-700 border-red-200', text: 'text-red-700 dark:text-red-400' },
  high: { label: 'High', order: 1, tone: 'bg-red-50 text-red-700 border-red-200', text: 'text-red-700 dark:text-red-400' },
  review: { label: 'Review', order: 2, tone: 'bg-amber-50 text-amber-800 border-amber-200', text: 'text-amber-700 dark:text-amber-400' },
  low: { label: 'Low', order: 3, tone: 'bg-slate-100 text-slate-600 border-slate-200', text: 'text-slate-600 dark:text-slate-400' },
};
const DETAIL_TABS = [
  { id: 'signals', label: 'Evidence Signals' },
  { id: 'blocks', label: 'Evidence Blocks' },
  { id: 'code', label: 'Side-by-side' },
];

const RISK_LEVEL_BANDS = { CRITICAL: 'critical', HIGH: 'high', MEDIUM: 'review', LOW: 'low' };

function bandCutoffs(job) {
  const cutoffs = job?.similarity_bands?.cutoffs;
  const valid = ['review', 'high', 'critical'].every((name) => typeof cutoffs?.[name] === 'number');
  return valid ? cutoffs : null;
}

// The stored risk_level first; the job's cut-offs only for a pair that has none (older runs). With
// neither, the band is unknown and the page says nothing rather than guessing.
function pairBand(row, cutoffs) {
  const stored = RISK_LEVEL_BANDS[String(row?.risk_level || '').trim().toUpperCase()];
  if (stored) return stored;
  if (!cutoffs) return null;
  const score = Number(row?.score) || 0;
  if (score >= cutoffs.critical) return 'critical';
  if (score >= cutoffs.high) return 'high';
  if (score >= cutoffs.review) return 'review';
  return 'low';
}

function BandBadge({ band }) {
  const meta = BANDS[band];
  if (!meta) {
    return <span className="text-xs text-[var(--text-muted)]">Not banded</span>;
  }
  return (
    <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-xs font-semibold ${meta.tone}`}>
      {meta.label}
    </span>
  );
}

// Evidence chips come from the blocks the analysis actually isolated. They used to be guessed from the
// *names* of the feature scores, and when nothing matched the page invented "identical blocks, renamed
// variables, uncommon logic match" for the pair.
function getEvidenceTypes(result) {
  const blocks = Array.isArray(result?.matching_blocks) ? result.matching_blocks : [];
  const counts = { identical: 0, renamed: 0, logic: 0 };
  blocks.forEach((block) => {
    counts[cloneCategory(block)] += 1;
  });
  const labels = { identical: 'identical', renamed: 'renamed-variable', logic: 'same-logic' };
  return Object.entries(counts)
    .filter(([, n]) => n > 0)
    .map(([category, n]) => `${n} ${labels[category]} block${n === 1 ? '' : 's'}`);
}

// When a submission's source isn't in the response this returns '', and the panel says so. It used to return
// made-up sample code (`solve_tree`) labelled with the student's file name, which read as their submission.
function getSubmissionCode(submissions, name) {
  const code = submissions?.[name];
  return typeof code === 'string' ? code : '';
}

function cloneCategory(block) {
  // Map backend clone_type to a display category for color highlighting.
  const type = block?.clone_type;
  if (type === 'Type 1') return 'identical';
  if (type === 'Type 2') return 'renamed';
  if (type === 'Type 3' || type === 'Type 4') return 'logic';
  // Fallback when clone_type is missing (legacy data): infer from similarity. With no similarity either,
  // the weakest category; it used to assume 0.75 and call the block a renamed-variable copy.
  const similarity = blockSimilarity(block);
  if (similarity === null) return 'logic';
  if (similarity >= 0.9) return 'identical';
  if (similarity >= 0.7) return 'renamed';
  return 'logic';
}

function cloneCategoryLabel(block) {
  const labels = {
    identical: 'identical block',
    renamed: 'renamed variables',
    logic: 'same logic, different syntax',
  };
  return labels[cloneCategory(block)];
}

// A block's own similarity, or null when the analysis did not record one. The page used to substitute
// 0.75 and print it as a measured "75% match".
function blockSimilarity(block) {
  const value = block?.similarity;
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function cloneReason(block) {
  // Plain-language basis for a matching block, mirroring the code-matching
  // engine's clone-type classification (Type 1..4).
  const type = block?.clone_type;
  const similarity = blockSimilarity(block);
  const pct = similarity === null ? null : Math.round(similarity * 100);
  if (type === 'Type 1') {
    return `The snippet matches line-for-line between the two files${pct === null ? '' : ` (${pct}%)`}. Exact matches are the strongest form of textual similarity, although shared starter code or a common idiom can also match exactly.`;
  }
  if (type === 'Type 2') {
    return `The snippet has identical structure and literal values, but identifier names were changed.${pct === null ? '' : ` Renaming still scores ${pct}% because the underlying tokens match after normalizing names.`}`;
  }
  if (type === 'Type 3') {
    return `The snippet is a near match with some statements added, removed, or reordered.${pct === null ? '' : ` It matches at ${pct}%.`} Small edits like these are common in copied code, and also in independent solutions to a tightly specified task.`;
  }
  return `The snippet achieves the same behavior through different syntax.${pct === null ? '' : ` It matches at ${pct}%.`} Different syntax for the same steps is weaker evidence than shared code: many students reach the same approach on their own.`;
}

const CATEGORY_PRIORITY = { identical: 3, renamed: 2, logic: 1 };

// Accepts "12-18" or a single line "12". A single-line block used to be ignored (its end was NaN).
function parseRange(value) {
  if (value === null || value === undefined) return null;
  const parts = String(value).split('-').map((p) => Number(p.trim()));
  const start = parts[0];
  const end = parts.length > 1 ? parts[1] : parts[0];
  if (!Number.isInteger(start) || !Number.isInteger(end) || start < 1 || end < start) return null;
  return [start, Math.min(end, start + 5000)];
}

function highlightedLines(code, matchingBlocks, isLeft = true) {
  // Returns a Map of line number -> category ('identical' | 'renamed' | 'logic').
  // Categories map to clone types: Type 1 = identical, Type 2 = renamed
  // identifiers/literals, Type 3/4 = modified or semantically similar logic.
  const lineCategories = new Map();
  if (!Array.isArray(matchingBlocks)) {
    return lineCategories;
  }
  for (const block of matchingBlocks) {
    const range = parseRange(block?.[isLeft ? 'lines_a' : 'lines_b']);
    if (!range) continue;
    const category = cloneCategory(block);
    for (let i = range[0]; i <= range[1]; i++) {
      // Keep the strongest category for each line
      const existing = lineCategories.get(i);
      if (!existing || CATEGORY_PRIORITY[category] > CATEGORY_PRIORITY[existing]) {
        lineCategories.set(i, category);
      }
    }
  }
  return lineCategories;
}

function pairKey(result) {
  if (!result) return '';
  return `${result.file_a || ''}::${result.file_b || ''}`;
}

/** Order-independent pair key: the cases API returns a pair's names sorted. */
function sortedPairKey(fileA, fileB) {
  return [fileA || '', fileB || ''].sort().join('::');
}

const ENGINE_META = {
  ast: {
    name: 'Structure (AST)',
    what: 'How similarly the code is organized at the syntax level.',
    why: 'Same structure even when names or details differ.',
  },
  fingerprint: {
    name: 'Token fingerprint',
    what: 'Overlap in the raw token (identifier/keyword) sequence.',
    why: 'The token streams line up almost exactly.',
  },
  embedding: {
    name: 'Semantic meaning',
    what: 'Model-based comparison of what both files mean.',
    why: 'A language model reads both files as doing the same thing.',
  },
  ngram: {
    name: 'Token n-gram match',
    what: 'Shared consecutive token runs (typical n-gram overlap).',
    why: 'Long identical token runs appear in both files.',
  },
  winnowing: {
    name: 'Chunk hash match',
    what: 'Overlap in short runs of code, found by hashing them (the method MOSS uses).',
    why: 'Many short runs of code appear in both files.',
  },
  logic_flow: {
    name: 'Logic flow',
    what: 'Order and shape of the control flow graph.',
    why: 'Both files follow the same path through branches and loops.',
  },
  coverage: {
    name: 'Matched-line coverage',
    what: 'Share of lines that sit inside matched blocks, in whichever file is more covered.',
    why: 'Most of one file can be found in the other.',
  },
  structural_containment: {
    name: 'Shared program structure',
    what: 'How much of the smaller file’s syntax structure appears in the other, ignoring names, values and comments.',
    why: 'The same program structure appears in both files, even where names or formatting were changed.',
  },
  function_alignment: {
    name: 'Matching functions',
    what: 'How closely each function in the smaller file matches its closest function in the other, statement by statement, ignoring names, values, comments and functions the program never calls.',
    why: 'The same functions appear in both files, even where they were moved into a different program around them.',
  },
};

function normalizeKeyword(key) {
  return String(key || '')
    .toLowerCase()
    .replace(/[^a-z0-9]/g, '');
}

function engineMetaFor(key) {
  const norm = normalizeKeyword(key);
  for (const k of Object.keys(ENGINE_META)) {
    if (normalizeKeyword(k) === norm) return ENGINE_META[k];
  }
  // Fuzzy match so legacy keys like "ast_similarity" still resolve.
  for (const k of Object.keys(ENGINE_META)) {
    if (norm.includes(normalizeKeyword(k)) || normalizeKeyword(k).includes(norm)) {
      return ENGINE_META[k];
    }
  }
  return {
    name: key,
    what: 'Similarity signal from this analysis engine.',
    why: 'This signal draws comparisons across the two files.',
  };
}

function buildEvidenceSignals(result) {
  // Derive professor-readable evidence from the real backend feature keys
  // plus the fusion_debug breakdown (which engine fired past the threshold).
  // Returns an ordered list of { key, name, what, why, score, contribution, fired }.
  // When the result carries per-engine contributions (the learned model's terms),
  // a signal is contributing only if it raised the score, and signals are ordered
  // by how much: a high engine score the model gives no weight is not evidence.
  const features = result?.features || {};
  const debug = result?.fusion_debug || {};
  const threshold = typeof debug.threshold === 'number' ? debug.threshold : 0.5;
  const firedSet = new Set((debug.engines_fired || []).map(normalizeKeyword));
  const contributions = result?.contributions || {};
  const hasContributions = Object.keys(contributions).length > 0;
  const contributionFor = (key) => (key in contributions ? Number(contributions[key]) || 0 : null);

  const signals = [];
  for (const [key, raw] of Object.entries(features)) {
    const score = Number(raw) || 0;
    if (score <= 0) continue;
    const meta = engineMetaFor(key);
    const contribution = contributionFor(key);
    const fired = hasContributions
      ? contribution !== null && contribution > 0
      : debug.engines_fired ? firedSet.has(normalizeKeyword(key)) : score >= threshold;
    signals.push({
      key,
      name: meta.name,
      what: meta.what,
      why: meta.why,
      score,
      contribution,
      fired,
    });
  }

  // If fusion_debug carries active_evidence with engines the feature map
  // omits, backfill them so no fired engine is hidden.
  for (const entry of debug.active_evidence || []) {
    const key = String(entry.engine);
    if (signals.some((s) => s.key === key)) continue;
    const score = Number(entry.score) || 0;
    if (score <= 0) continue;
    const meta = engineMetaFor(key);
    const contribution = contributionFor(key);
    signals.push({
      key,
      name: meta.name,
      what: meta.what,
      why: meta.why,
      score,
      contribution,
      fired: hasContributions ? contribution !== null && contribution > 0 : Boolean(entry.fired),
    });
  }

  return signals
    .sort((a, b) => (hasContributions ? (b.contribution ?? -Infinity) - (a.contribution ?? -Infinity) : 0) || b.score - a.score)
    .slice(0, 6);
}

export default function ResultsPage() {
  const params = useParams();
  const id = Array.isArray(params?.id) ? params.id[0] : params?.id;
  const encId = encodeURIComponent(id || '');
  const router = useRouter();
  const { user, loading: authLoading } = useAuth();
  // A guest demo session can read this run but never record a verdict on it:
  // the review PATCH is rejected server-side, so the controls stay read-only
  // here rather than showing an optimistic status that was never saved.
  const isGuest = user?.role === 'guest';
  const [shareOpen, setShareOpen] = useState(false);
  const leftRef = useRef(null);
  const rightRef = useRef(null);
  const syncingRef = useRef(false);

  const [job, setJob] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // The open pair is tracked by its key. It was an index into `reviewResults` (only pairs above the job
  // threshold), so opening a pair below that threshold showed whichever pair was open before.
  const [activeKey, setActiveKey] = useState('');
  const [saving, setSaving] = useState(false);
  const [reviewError, setReviewError] = useState('');
  const [savedFlash, setSavedFlash] = useState(false);
  const [pendingConfirm, setPendingConfirm] = useState(null); // { row, status }
  const [blocksExpanded, setBlocksExpanded] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  const flashTimerRef = useRef(null);
  const hasUser = Boolean(user);

  // New triage state for ranked table UX
  const [searchTerm, setSearchTerm] = useState('');
  const [minSimilarity, setMinSimilarity] = useState(0.5);
  const [statusFilter, setStatusFilter] = useState('all'); // all | unreviewed | needs_review | dismissed
  const [sortMode, setSortMode] = useState('unreviewed'); // unreviewed | similarity | evidence | verdict
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [pairStatuses, setPairStatuses] = useState({}); // key `${a}::${b}` -> status string
  const [reportsOpen, setReportsOpen] = useState(false); // Reports dropdown in inspector header
  const [detailTab, setDetailTab] = useState('signals'); // signals | blocks | code
  const [pairCases, setPairCases] = useState({}); // sortedPairKey -> { case_id, status }
  const [openingCase, setOpeningCase] = useState(false);
  // The pair whose "Open a case" is waiting for a second click: a case is a lasting record and escalates the pair.
  const [caseConfirmKey, setCaseConfirmKey] = useState('');
  const [lastChange, setLastChange] = useState(null); // { row, key, from, to } of the last saved status
  // While a pair is open, Prev/Next walk the order the list had when it was opened. A status change re-sorted
  // "Unreviewed first" (or dropped the pair from a status filter) and the open pair, counter and Next jumped.
  const [frozenOrder, setFrozenOrder] = useState(null);

  useEffect(() => () => {
    if (flashTimerRef.current) clearTimeout(flashTimerRef.current);
  }, []);

  // Keyed on whether there is a user, not the user object: an auth refresh used to re-run this and
  // replace any status changes with the server copy.
  useEffect(() => {
    if (authLoading) {
      return;
    }
    const loginUrl = `/login?next=${encodeURIComponent(`/results/${id || ''}`)}`;
    if (!hasUser) {
      router.replace(loginUrl);
      return;
    }
    if (!id) {
      setError('This page needs an analysis id.');
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    setLoading(true);
    setError(null);

    apiClient.get(`/api/jobs/${encodeURIComponent(id)}`, { signal: controller.signal })
      .then((res) => {
        setJob(res.data);
        setError(null);
        setLoading(false);
        // Seed local pair statuses from the per-pair review persisted in the DB. A job-level status is
        // not copied onto every pair here (see legacyJobStatus below).
        const pairs = Array.isArray(res.data?.results) ? res.data.results : [];
        const seeded = {};
        pairs.forEach((r) => {
          const k = pairKey(r);
          if (k && r.review_status) {
            seeded[k] = r.review_status;
          }
        });
        setPairStatuses(seeded);
      })
      .catch((err) => {
        if (controller.signal.aborted) {
          return;
        }
        const status = err?.response?.status;
        // Only 401 means "sign in". A 403 used to bounce a signed-in user to the login page.
        if (status === 401) {
          router.replace(loginUrl);
          return;
        }
        setError(
          status === 403
            ? 'You don’t have access to this analysis.'
            : status === 404
              ? 'This analysis doesn’t exist, or it was deleted.'
              : describeActionError(err, 'Couldn’t load this analysis.'),
        );
        setLoading(false);
      });

    return () => controller.abort();
  }, [authLoading, hasUser, id, router, loadAttempt]);

  // Which pairs already have a case, so the inspector offers "View case" instead of opening a second one.
  // A check with no stored pairs (or none of the caller's) simply has no cases to show.
  const jobId = job?.id;
  useEffect(() => {
    if (!jobId || isGuest) {
      return;
    }
    const controller = new AbortController();
    apiClient.get(`/api/cases/for-job/${encodeURIComponent(jobId)}`, { signal: controller.signal })
      .then((res) => {
        const next = {};
        (Array.isArray(res.data) ? res.data : []).forEach((row) => {
          next[sortedPairKey(row.file_a, row.file_b)] = { case_id: row.case_id, status: row.status };
        });
        setPairCases(next);
      })
      .catch(() => {});
    return () => controller.abort();
  }, [jobId, isGuest]);

  const updateReview = async (payload) => {
    const res = await apiClient.patch(`/api/job/${encId}/review`, payload);
    // Only GET /api/jobs/{id} attaches the live bands; keep them when the review response replaces the job.
    setJob((prev) => ({ ...res.data, similarity_bands: res.data?.similarity_bands ?? prev?.similarity_bands }));
  };

  // Saves one pair's status. The new value is shown immediately and rolled back, with a visible error,
  // if the save fails. Before, a failure was an unhandled rejection and the screen kept showing a status
  // that had never been recorded.
  const updatePairStatus = async (row, newStatus) => {
    const key = pairKey(row);
    if (!key || saving || isGuest) {
      return;
    }
    const previous = pairStatuses[key];
    setSaving(true);
    setReviewError('');
    setSavedFlash(false);
    setPairStatuses((prev) => ({ ...prev, [key]: newStatus }));

    try {
      // Only the pair's decision: the backend derives the job's review status
      // from all its flagged pairs (sending this pair's status as the job's
      // made the last pair touched decide the whole assignment).
      await updateReview({
        pair_reviews: { [key]: { status: newStatus } },
      });
      // What was just saved, so the reviewer can see it and take it back from the table as well as the pair.
      setLastChange({ row, key, from: previous || row._status || 'unreviewed', to: newStatus });
      setSavedFlash(true);
      if (flashTimerRef.current) clearTimeout(flashTimerRef.current);
      flashTimerRef.current = setTimeout(() => setSavedFlash(false), 3000);
    } catch (err) {
      setPairStatuses((prev) => {
        const next = { ...prev };
        if (previous === undefined) delete next[key];
        else next[key] = previous;
        return next;
      });
      setReviewError(describeActionError(err, 'Couldn’t save the review status. The change was not recorded.'));
    } finally {
      setSaving(false);
    }
  };

  // Opens a case on the pair (or returns the one it already has) and marks the pair Escalated, which is
  // what the review status means: sent on for formal review. A Confirmed pair keeps its status.
  const openCaseForPair = async (row) => {
    if (!row || openingCase || isGuest || !job?.id) {
      return;
    }
    setCaseConfirmKey('');
    setOpeningCase(true);
    setReviewError('');
    try {
      const res = await apiClient.post('/api/cases/from-pair', {
        job_id: job.id,
        file_a: row.file_a,
        file_b: row.file_b,
      });
      const opened = res.data?.case;
      if (opened?.id) {
        setPairCases((prev) => ({
          ...prev,
          [sortedPairKey(row.file_a, row.file_b)]: { case_id: opened.id, status: opened.status },
        }));
      }
    } catch (err) {
      setReviewError(
        err?.response?.status === 404
          ? 'A case can’t be opened for this pair because it isn’t stored for this check.'
          : describeActionError(err, 'Couldn’t open a case for this pair.'),
      );
      return;
    } finally {
      setOpeningCase(false);
    }
    if (!['confirmed', 'escalated'].includes(row._status || 'unreviewed')) {
      await updatePairStatus(row, 'escalated');
    }
  };

  // A "Confirmed" pair is a formal finding, so it asks first. Other statuses save straight away.
  const requestStatusChange = (row, newStatus) => {
    if (!row || newStatus === (row._status || 'unreviewed')) {
      return;
    }
    if (newStatus === 'confirmed') {
      setPendingConfirm({ row, status: newStatus });
      return;
    }
    updatePairStatus(row, newStatus);
  };

  const syncScroll = (source, target) => {
    if (syncingRef.current || !source.current || !target.current) {
      return;
    }
    syncingRef.current = true;
    target.current.scrollTop = source.current.scrollTop;
    target.current.scrollLeft = source.current.scrollLeft;
    window.requestAnimationFrame(() => {
      syncingRef.current = false;
    });
  };

  const results = useMemo(() => sortResultsByScore(Array.isArray(job?.results) ? job.results : []), [job]);
  // A job-level status applies to pairs only for older runs that carry no per-pair review at all. Otherwise
  // reviewing one pair (which also writes the job-level status) made every other pair look reviewed after a reload.
  const legacyJobStatus = results.some((r) => 'review_status' in r) ? null : job?.review_status || null;
  const statusOf = (r) => pairStatuses[pairKey(r)] || r.review_status || legacyJobStatus || 'unreviewed';

  // The workspace's "pairs shown" setting, stamped on the job at analysis time.
  const resultLimit = Number(job?.result_limit) > 0 ? Number(job.result_limit) : null;
  const [showAllPairs, setShowAllPairs] = useState(false);

  const cutoffs = bandCutoffs(job);

  // Every pair with its current status and band, before any filter. The open pair is looked up here, so a
  // filter that hides it (Status: Unreviewed, then marking it Dismissed) no longer swaps in another pair.
  const allRows = useMemo(() => results.map((r, idx) => {
    const feats = r.features || {};
    const k = pairKey(r);
    return {
      ...r,
      _rank: idx + 1,
      _score: Number(r.score) || 0,
      _confidence: typeof r.confidence === 'number' ? Math.max(0, Math.min(1, r.confidence)) : null,
      _evidence: Object.values(feats).filter((v) => Number(v) >= 0.5).length,
      _status: pairStatuses[k] || r.review_status || legacyJobStatus || 'unreviewed',
      _key: k,
      // Chosen at random from just below the flag threshold (backend spot_checks).
      _spot: Boolean(r.spot_check),
      _band: pairBand(r, cutoffs),
    };
  }), [results, pairStatuses, legacyJobStatus, cutoffs]);
  const rowsByKey = useMemo(() => new Map(allRows.map((row) => [row._key, row])), [allRows]);

  // === Ranked + filterable table data (client-side, no new API) ===
  const tableData = useMemo(() => {
    let rows = [...allRows];

    // Filter
    const q = searchTerm.trim().toLowerCase();
    rows = rows.filter((row) => {
      // A spot check sits below the threshold on purpose, so the similarity filter never hides it.
      const simOk = row._spot || row._score >= minSimilarity;
      const statusOk = statusFilter === 'all'
        || (statusFilter === 'spot_check' ? row._spot : row._status === statusFilter);
      const textOk = !q || (row.file_a || '').toLowerCase().includes(q) || (row.file_b || '').toLowerCase().includes(q);
      return simOk && statusOk && textOk;
    });

    // Sort
    rows.sort((a, b) => {
      if (sortMode === 'similarity') return b._score - a._score;
      if (sortMode === 'evidence') return (b._evidence - a._evidence) || (b._score - a._score);
      if (sortMode === 'band') {
        const aOrder = BANDS[a._band]?.order ?? 4;
        const bOrder = BANDS[b._band]?.order ?? 4;
        return aOrder - bOrder || b._score - a._score;
      }
      if (sortMode === 'unreviewed') {
        const aNew = a._status === 'unreviewed' || a._status === 'needs_review' ? 0 : 1;
        const bNew = b._status === 'unreviewed' || b._status === 'needs_review' ? 0 : 1;
        return aNew - bNew || b._score - a._score;
      }
      // default confidence proxy via score
      return b._score - a._score;
    });

    // Keep the N highest-scoring matching pairs (in the chosen sort order)
    // unless the reviewer asked for all of them.
    const matching = rows.length;
    if (resultLimit && !showAllPairs && rows.length > resultLimit) {
      const top = new Set(
        [...rows].sort((a, b) => b._score - a._score).slice(0, resultLimit).map((row) => row._key),
      );
      rows = rows.filter((row) => top.has(row._key) || row._spot);
    }
    // Re-assign dense rank after filter
    return Object.assign(rows.map((row, i) => ({ ...row, _denseRank: i + 1 })), { matching });
  }, [allRows, searchTerm, minSimilarity, statusFilter, sortMode, resultLimit, showAllPairs]);
  const hiddenPairs = Math.max(0, (tableData.matching ?? tableData.length) - tableData.length);

  // Active result for the detail view: the open pair whatever the filters say, else the first row.
  const activeResult = useMemo(
    () => rowsByKey.get(activeKey) || tableData[0] || null,
    [rowsByKey, tableData, activeKey],
  );
  // The order Prev/Next walk while a pair is open (see frozenOrder); the live table order otherwise.
  const queue = useMemo(
    () => (frozenOrder ? frozenOrder.map((key) => rowsByKey.get(key)).filter(Boolean) : tableData),
    [frozenOrder, rowsByKey, tableData],
  );

  const submissions = job?.submissions && typeof job.submissions === 'object' ? job.submissions : {};
  // Use code_a/code_b from the result if available, otherwise the submission text. If neither exists the
  // panel says the source isn't available.
  const leftCode = (typeof activeResult?.code_a === 'string' && activeResult.code_a) || getSubmissionCode(submissions, activeResult?.file_a);
  const rightCode = (typeof activeResult?.code_b === 'string' && activeResult.code_b) || getSubmissionCode(submissions, activeResult?.file_b);
  const leftHighlights = highlightedLines(leftCode, activeResult?.matching_blocks, true);
  const rightHighlights = highlightedLines(rightCode, activeResult?.matching_blocks, false);
  const score = Number(activeResult?.score) || Number(activeResult?._score) || 0;
  const safeScore = Number.isFinite(score) ? score : 0;
  // This is the similarity score. It was labelled "Confidence", which it isn't; real confidence is
  // shown separately when the analysis returns one.
  const similarityDisplay = Math.round(safeScore * 100);
  const hasConfidence = typeof activeResult?._confidence === 'number';
  const confidencePct = hasConfidence ? Math.round(activeResult._confidence * 100) : 0;
  const evidenceTypes = getEvidenceTypes(activeResult);
  const evidenceSignals = buildEvidenceSignals(activeResult).filter((s) => s.fired);
  // One plain-language paragraph: the score against the threshold, the strongest
  // evidence, and what was left out before comparing.
  const plainSummary = (() => {
    if (!activeResult) return '';
    const threshold = getThreshold(job);
    const cutoff = Math.round(threshold * 100);
    // The backend flags on the raw score; comparing rounded percentages called a 49.6% pair
    // "at or above" a 50% threshold. Just under it, one decimal keeps the sentence true.
    const flagged = safeScore >= threshold;
    const shownScore = !flagged && similarityDisplay >= cutoff
      ? Math.floor(safeScore * 1000) / 10
      : similarityDisplay;
    const parts = [
      `This pair scored ${shownScore}% overall, ${flagged ? 'at or above' : 'below'} the ${cutoff}% flag threshold.`,
    ];
    if (activeResult.spot_check) {
      parts.push('IntegrityDesk did not flag it. It is a spot check, chosen at random from the pairs just below the threshold: marking it Confirmed or Dismissed shows what the threshold misses.');
    }
    if (activeResult.review_hold === 'short_files') {
      parts.push('The score is held at 50% because at least one file is very short: a few lines are too little evidence to rank a pair higher, however alike they look.');
    } else if (activeResult.review_hold === 'shared_code') {
      parts.push('The score is held at 50% because most of the overlap is starter or boilerplate code, which is expected to match.');
    }
    const strongest = Object.keys(activeResult.contributions || {}).length > 0
      ? evidenceSignals.slice(0, 2)
      : [...buildEvidenceSignals(activeResult)].sort((a, b) => b.score - a.score).slice(0, 2);
    if (strongest.length > 0) {
      parts.push(`Strongest evidence: ${strongest.map((signal) => `${signal.name.toLowerCase()} (${Math.round(signal.score * 100)}%)`).join(' and ')}.`);
    }
    const earlier = [activeResult.file_a, activeResult.file_b].find((name) => typeof name === 'string' && name.startsWith('[') && job?.previous_term);
    if (earlier) parts.push(`One file comes from an earlier offering (${earlier.slice(1, earlier.indexOf(']'))}).`);
    const commonLines = Number(job?.summary?.common_code_lines) || 0;
    if (commonLines > 0) parts.push(`${commonLines} line${commonLines === 1 ? '' : 's'} most of the class shares (likely handout code) ${commonLines === 1 ? 'was' : 'were'} left out first, so ${commonLines === 1 ? 'it does' : 'they do'} not count toward this score.`);
    parts.push('A high score is a reason to look closely, not proof of misconduct.');
    return parts.join(' ');
  })();

  // External / Public source matches for this specific pair (for side-by-side integration)
  const externalA = job?.web_analysis?.submissions?.find((s: WebAnalysisSubmission) => s.name === activeResult?.file_a);
  const externalB = job?.web_analysis?.submissions?.find((s: WebAnalysisSubmission) => s.name === activeResult?.file_b);
  const hasExternalMatches = (externalA?.match_count || 0) > 0 || (externalB?.match_count || 0) > 0;

  const openDrawerFor = (row) => {
    setReportsOpen(false);
    setDetailTab('signals');
    setBlocksExpanded(false);
    setCaseConfirmKey('');
    setActiveKey(row._key);
    setFrozenOrder(tableData.map((r) => r._key));
    setDrawerOpen(true);
    window.scrollTo({ top: 0 });
  };

  // Arrow keys, Home and End move between the detail tabs and select the one they land on.
  const onTabKeyDown = (event) => {
    const ids = DETAIL_TABS.map((tab) => tab.id);
    const index = ids.indexOf(detailTab);
    const next = {
      ArrowRight: (index + 1) % ids.length,
      ArrowLeft: (index - 1 + ids.length) % ids.length,
      Home: 0,
      End: ids.length - 1,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    // Left/Right also page between pairs; inside the tablist they belong to the tabs.
    event.stopPropagation();
    setDetailTab(ids[next]);
    document.getElementById(`pair-tab-${ids[next]}`)?.focus();
  };

  const closeDrawer = () => {
    setDrawerOpen(false);
    setFrozenOrder(null);
    setCaseConfirmKey('');
  };

  // Navigate to the adjacent pair in the order the list had when the pair was opened
  const navigatePair = useCallback((direction: 1 | -1) => {
    if (queue.length === 0) return;
    setReportsOpen(false);
    const currentKey = pairKey(activeResult);
    const currentTableIdx = queue.findIndex((r) => r._key === currentKey);
    const nextTableIdx = currentTableIdx + direction;
    if (nextTableIdx < 0 || nextTableIdx >= queue.length) return;
    setBlocksExpanded(false);
    setCaseConfirmKey('');
    setActiveKey(queue[nextTableIdx]._key);
  }, [activeResult, queue]);

  const currentTableIndex = useMemo(() => {
    const key = pairKey(activeResult);
    return queue.findIndex((r) => r._key === key);
  }, [activeResult, queue]);

  // Current disposition of the pair shown in the inspector
  const activeStatus = activeResult?._status || 'unreviewed';

  // Review progress for the workspace header
  const reviewedCount = results.filter((r) => statusOf(r) !== 'unreviewed').length;
  const reviewPct = results.length ? Math.round((reviewedCount / results.length) * 100) : 0;
  const resetFilters = () => {
    setSearchTerm('');
    setMinSimilarity(0.5);
    setStatusFilter('all');
    setSortMode('unreviewed');
  };

  // Why the table is empty. Three different situations shared one "no pairs match the filters" line, so a
  // run where nothing was alike read as a filter mistake.
  const anyBanded = allRows.some((r) => r._band && r._band !== 'low');
  const emptyReason = results.length === 0
    ? 'no_pairs'
    : !anyBanded && cutoffs && statusFilter === 'all' && !searchTerm.trim()
      ? 'nothing_banded'
      : 'filtered';
  const statusLabel = (value) => STATUS_OPTIONS.find((opt) => opt.value === value)?.label || value;

  // Pairs in the High or Critical band, from the same risk_level the table shows.
  const highRiskCount = allRows.filter(
    (r) => (r._band === 'high' || r._band === 'critical') && r._status !== 'dismissed',
  ).length;
  const activeBand = activeResult?._band || null;

  // How often the High band is wrong, measured (job.similarity_bands, engines/similarity/fp_baseline.py).
  // Shown beside the count, where the instructor decides what to escalate. Absent when no measurement
  // matches the live cut-offs, in which case the page claims nothing.
  const measured = job?.similarity_bands?.measured;
  const measuredHigh = measured?.bands?.high;
  const measuredNote = measuredHigh && typeof measuredHigh.innocent_rate === 'number'
    ? `How often this is wrong: when tested on ${measured.corpus || 'labelled pairs'}${measured.measured_at ? ` (${formatMeasuredDate(measured.measured_at)})` : ''}, ${formatRate(measuredHigh.innocent_rate)} of innocent pairs reached High or Critical, and ${formatRate(1 - measuredHigh.copies_rate)} of known copies stayed below it. A band is a reason to look closely, not a finding.`
    : null;
  // The AI-authorship check is off by default (README, #41). Say so here, or a committee reading this
  // analysis may assume AI-written code was checked for.
  const aiCheckNote = job?.ai_detection && !job.ai_detection.enabled
    ? 'AI-authorship check: not run for this analysis. It is off by default because on code unlike its training data it ranks close to chance.'
    : null;

  // The backend attaches the distribution the pair scores were ranked in.
  // A score ranks a pair; it is not a plagiarism probability, so the workspace
  // states the cohort median next to the flag counts instead of implying that
  // every pair above 50% is a finding.
  const cohort = job?.similarity_context;
  const cohortSize = Number(cohort?.size) || 0;
  const cohortNote = cohortSize > 0
    ? `Scores rank pairs within this analysis: of ${cohortSize} compared pairs, the middle one scored ${formatPercent(cohort.median)}% and half scored between ${formatPercent(cohort.p25)}% and ${formatPercent(cohort.p75)}%. ${cohort.disclosure || ''}`.trim()
    : null;
  // Lines most of the class shared (a handout) were left out of every pair;
  // say so, or a professor comparing against the raw files sees a lower score
  // than the visible overlap suggests.
  const commonCodeLines = Number(job?.summary?.common_code_lines) || 0;
  const commonCodeNote = commonCodeLines > 0
    ? `${commonCodeLines} line${commonCodeLines === 1 ? '' : 's'} shared by at least half of the submissions (likely starter or handout code) ${commonCodeLines === 1 ? 'was' : 'were'} left out of every comparison.`
    : null;
  // Previous-term matching: what this check was also compared against.
  const previousTerm = job?.previous_term;
  const previousTermNote = previousTerm
    ? (previousTerm.offerings || []).length > 0
      ? `Also compared with ${previousTerm.archived_submissions || 0} submission${previousTerm.archived_submissions === 1 ? '' : 's'} from ${(previousTerm.offerings || []).join(', ')}: ${previousTerm.matches || 0} match${previousTerm.matches === 1 ? '' : 'es'} at or above the threshold. Earlier submissions appear in pairs with their course, term and assignment in brackets.`
      : previousTerm.note || null
    : null;
  // Uploaded files that were never compared (unsupported type, a zip inside the
  // zip, a submission with no code): a student whose work only came in that form
  // is otherwise just missing.
  const skippedFiles = job?.skipped_files;
  const skippedCount = Number(skippedFiles?.count) || 0;
  const skippedFilesNote = skippedCount > 0
    ? `${skippedCount} uploaded file${skippedCount === 1 ? ' was' : 's were'} not compared (an unsupported file type, an archive inside the upload, or a file with no code): ${(skippedFiles.files || []).slice(0, 5).map((file) => file.path).join(', ')}${skippedCount > 5 ? ', …' : ''}. Extract nested archives and upload again if those files hold student work; a submission with no code has nothing to compare.`
    : null;
  // Pairs the engines could not score are not in the table; say which, or a
  // missing pair reads as "not similar".
  const failedPairs = Array.isArray(job?.failed_pairs) ? job.failed_pairs : [];
  const failedPairsNote = failedPairs.length > 0
    ? `${failedPairs.length} pair${failedPairs.length === 1 ? '' : 's'} could not be compared and ${failedPairs.length === 1 ? 'is' : 'are'} not listed: ${failedPairs.slice(0, 5).map((pair) => `${pair.file_a} / ${pair.file_b}`).join('; ')}${failedPairs.length > 5 ? '; …' : ''}. Run the check again; if it repeats, report error ID ${failedPairs[0].error_id}.`
    : null;

  // Keyboard navigation: J/K or ArrowLeft/ArrowRight when drawer is open
  useEffect(() => {
    if (!drawerOpen) return;
    const handler = (e: KeyboardEvent) => {
      // Leave browser and OS shortcuts alone (Cmd/Ctrl+K used to be swallowed as "previous pair").
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      // Don't intercept when typing in inputs/textareas
      const target = e.target as HTMLElement;
      const tag = target?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target?.isContentEditable) return;
      // A dialog owns the keyboard while it is open (the share dialog used to let J/K change the pair behind it).
      if (pendingConfirm || shareOpen) return;
      if (e.key === 'Escape') {
        // Close the Reports menu first, then the pair.
        if (reportsOpen) setReportsOpen(false);
        else closeDrawer();
      } else if (e.key === 'ArrowRight' || e.key === 'j' || e.key === 'J') {
        e.preventDefault();
        navigatePair(1);
      } else if (e.key === 'ArrowLeft' || e.key === 'k' || e.key === 'K') {
        e.preventDefault();
        navigatePair(-1);
      }
    };
    window.addEventListener('keydown', handler);
    return () => window.removeEventListener('keydown', handler);
  }, [drawerOpen, navigatePair, reportsOpen, pendingConfirm, shareOpen]);

  if (loading) {
    return (
      <DashboardLayout>
        {/* The shape of the workspace (header, filters, pair rows) rather than a bare spinner, so the page
            doesn't jump when the pairs arrive. */}
        <div role="status" aria-live="polite" className="theme-page-container space-y-6">
          <span className="sr-only">Loading the analysis…</span>
          <div className="theme-card rounded-2xl p-5" aria-hidden="true">
            <div className="skeleton h-6 w-1/3" />
            <div className="skeleton mt-3 h-4 w-1/4" />
          </div>
          <div className="skeleton h-9 w-2/3" aria-hidden="true" />
          <div className="theme-card space-y-3 rounded-2xl p-5" aria-hidden="true">
            {[0, 1, 2, 3, 4, 5].map((i) => (
              <div key={i} className="skeleton h-8 w-full" />
            ))}
          </div>
        </div>
      </DashboardLayout>
    );
  }

  if (!job || error) {
    return (
      <DashboardLayout>
        <div className="flex min-h-[60vh] flex-col items-center justify-center p-8">
          <div role="alert" className="theme-card-strong max-w-md rounded-2xl p-6 text-center">
            <div className="text-lg font-semibold text-[var(--text-primary)]">{error || 'This analysis doesn’t exist, or it was deleted.'}</div>
            <div className="mt-5 flex items-center justify-center gap-3">
              <button
                type="button"
                onClick={() => setLoadAttempt((n) => n + 1)}
                className="inline-flex rounded-md border border-slate-200 px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50"
              >
                Try again
              </button>
              <Link href="/" className="inline-flex rounded-md bg-blue-600 px-4 py-2 text-sm font-semibold text-white">
                Back to Dashboard
              </Link>
            </div>
          </div>
        </div>
      </DashboardLayout>
    );
  }

  return (
    <DashboardLayout>
      <div className="theme-page-container space-y-6">

        {/* ── Header ──────────────────────────────────────────────────────────── */}
        <Card className="overflow-hidden">
          {/* Row 1: identity (left) + page-level action (right) */}
          <div className="flex flex-col gap-4 px-5 py-5 sm:flex-row sm:items-start sm:justify-between">
            <div className="min-w-0">
              <div className="inline-flex items-center gap-2 rounded-full border border-blue-600/10 bg-blue-600/[0.06] px-3 py-1 text-[11px] font-semibold uppercase tracking-[0.2em] text-blue-600 dark:border-blue-400/20 dark:bg-blue-400/10 dark:text-blue-400">
                Review Workspace
              </div>
              <h1 className="mt-2.5 truncate text-2xl font-semibold tracking-tight text-slate-950 dark:text-white">
                {getAssignmentTitle(job)}
              </h1>
              <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm text-slate-500 dark:text-slate-400">
                <span className="inline-flex items-center gap-1.5" title="Course">
                  <BookOpen size={14} /> {job?.course_name || 'No course linked'}
                </span>
                <span className="inline-flex items-center gap-1.5" title="Analysis run time">
                  <Calendar size={14} /> Analyzed {formatRunDate(job?.created_at)}
                </span>
              </div>
            </div>

            {/* Page-level navigation CTA — top-right, aligned with identity.
                Omitted for the guest demo: /dossier is outside the demo's
                route set, so the link would only bounce back to the checker. */}
            {!isGuest && (
              <div className="flex shrink-0 items-center gap-2 sm:pt-1">
                <button
                  type="button"
                  onClick={() => setShareOpen(true)}
                  className="theme-button-secondary rounded-xl px-4 py-2 text-sm font-semibold"
                >
                  Share
                </button>
                <ButtonLink href={`/dossier/${encId}`} variant="secondary">
                  Evidence Dossier &amp; Viva Questions
                </ButtonLink>
              </div>
            )}
            {!isGuest && (
              <ShareDialog
                open={shareOpen}
                onClose={() => setShareOpen(false)}
                endpoint={`/api/job/${encId}/sharing`}
                itemLabel="this analysis"
                ownersNote="The uploader and the course’s instructors always have access, and so does anyone the course is shared with."
              />
            )}
          </div>

          {/* Row 2: metrics strip */}
          <div className="flex flex-wrap items-center gap-x-6 gap-y-3 border-t border-slate-200 bg-slate-50/60 px-5 py-3.5 dark:border-slate-800 dark:bg-slate-900/40">
            <div className="flex flex-wrap items-center gap-2">
              <span className="inline-flex items-center gap-1.5 rounded-full bg-white px-3 py-1 text-sm font-medium text-slate-700 ring-1 ring-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-700">
                {job?.file_count || Object.keys(submissions).length || 0} submissions
              </span>
              <span className="inline-flex items-center gap-1.5 rounded-full bg-white px-3 py-1 text-sm font-medium text-slate-700 ring-1 ring-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-700">
                {results.length} pair{results.length === 1 ? '' : 's'}
              </span>
              <span className="inline-flex items-center gap-1.5 rounded-full bg-red-100 px-3 py-1 text-sm font-medium text-red-700 dark:bg-red-900/30 dark:text-red-400">
                {highRiskCount} High or Critical
              </span>
            </div>

            {/* Review progress */}
            <div className="ml-auto w-full max-w-xs">
              <div className="flex items-center justify-between text-xs font-medium text-slate-500 dark:text-slate-400">
                <span>Review progress</span>
                <span className="font-mono">{reviewedCount}/{results.length} · {reviewPct}%</span>
              </div>
              <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-slate-200/70 dark:bg-slate-800">
                <div
                  className={`h-full rounded-full transition-all duration-300 ${reviewPct === 100 ? 'bg-emerald-500' : 'bg-blue-600'}`}
                  style={{ width: `${reviewPct}%` }}
                />
              </div>
            </div>
          </div>
          {/* Row 3: what the scores mean. Similarity is a ranking signal, not
              a probability; without this line the flag counts read as a
              plagiarism rate. */}
          {measuredNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-[var(--text-secondary)] dark:border-slate-800">
              {measuredNote}
            </div>
          )}
          {aiCheckNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {aiCheckNote}
            </div>
          )}
          {cohortNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {cohortNote}
            </div>
          )}
          {commonCodeNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {commonCodeNote}
            </div>
          )}
          {skippedFilesNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-amber-700 dark:border-slate-800 dark:text-amber-400">
              {skippedFilesNote}
            </div>
          )}
          {failedPairsNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-amber-700 dark:border-slate-800 dark:text-amber-400">
              {failedPairsNote}
            </div>
          )}
          {previousTermNote && (
            <div className="border-t border-slate-200 px-5 py-3 text-xs leading-relaxed text-slate-500 dark:border-slate-800 dark:text-slate-400">
              {previousTermNote}
            </div>
          )}
        </Card>

        {reviewError && (
          <div role="alert" className="flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
            <AlertCircle size={16} className="mt-0.5 shrink-0" aria-hidden="true" />
            <span className="flex-1">{reviewError}</span>
            <button type="button" onClick={() => setReviewError('')} className="shrink-0 font-semibold underline underline-offset-2">Dismiss</button>
          </div>
        )}

        {/* The last saved status, with a way back. A change made from the table's select gave no
            feedback at all, and neither view could take one back. */}
        {lastChange && !isGuest && (
          <div role="status" className="theme-card-muted flex flex-wrap items-center gap-x-3 gap-y-2 rounded-xl px-4 py-2.5 text-sm text-[var(--text-secondary)]">
            <CheckCircle2 size={16} className="shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
            <span className="min-w-0 flex-1">
              Saved: <span className="font-medium text-[var(--text-primary)]">{lastChange.row.file_a} / {lastChange.row.file_b}</span>{' '}
              is now {statusLabel(lastChange.to)} (was {statusLabel(lastChange.from)}).
            </span>
            <button
              type="button"
              disabled={saving}
              onClick={() => {
                const { row, from } = lastChange;
                setLastChange(null);
                updatePairStatus(row, from);
              }}
              className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-[color:var(--border)] bg-[var(--surface-strong)] px-3 py-1.5 text-sm font-semibold text-[var(--text-primary)] hover:bg-[var(--surface-muted)] disabled:cursor-not-allowed disabled:opacity-50"
            >
              <Undo2 size={14} aria-hidden="true" /> Undo
            </button>
            <button
              type="button"
              onClick={() => setLastChange(null)}
              className="shrink-0 text-sm font-medium text-[var(--text-muted)] underline underline-offset-2 hover:text-[var(--text-primary)]"
            >
              Dismiss
            </button>
          </div>
        )}

        {/* ── Filters bar ──────────────────────────────────────────────────────── */}
        <div className="flex flex-wrap items-center gap-3">
          {/* Sort (most important action after seeing summary) */}
          <div className="flex items-center gap-2">
            <span className="text-xs font-medium text-slate-500 dark:text-slate-400">Sort by</span>
            <select
              value={sortMode}
              aria-label="Sort pairs by"
              onChange={(e) => setSortMode(e.target.value)}
              className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 dark:border-slate-800 dark:bg-slate-900 dark:text-white"
            >
              <option value="unreviewed">Unreviewed first</option>
              <option value="similarity">Highest similarity</option>
              <option value="evidence">Most evidence</option>
              <option value="band">By band</option>
            </select>
          </div>

          {/* Min similarity filter */}
          <div className="flex items-center gap-2">
            <span className="text-xs font-medium text-slate-500 dark:text-slate-400">Min similarity</span>
            <div className="flex items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-2 py-1 dark:border-slate-800 dark:bg-slate-900">
              <input
                type="range"
                min={0}
                max={1}
                step={0.05}
                value={minSimilarity}
                aria-label="Minimum similarity"
                onChange={(e) => setMinSimilarity(Number(e.target.value))}
                className="w-24 accent-blue-600"
              />
              <span className="w-10 text-right font-mono text-xs font-medium">{Math.round(minSimilarity * 100)}%</span>
            </div>
          </div>

          {/* Status filter */}
          <div className="flex items-center gap-2">
            <span className="text-xs font-medium text-slate-500 dark:text-slate-400">Status</span>
            <select
              value={statusFilter}
              aria-label="Filter by status"
              onChange={(e) => setStatusFilter(e.target.value)}
              className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 dark:border-slate-800 dark:bg-slate-900 dark:text-white"
            >
              <option value="all">All statuses</option>
              <option value="unreviewed">Unreviewed</option>
              <option value="needs_review">Needs review</option>
              <option value="confirmed">Confirmed</option>
              <option value="dismissed">Dismissed</option>
              <option value="escalated">Escalated</option>
              <option value="spot_check">Spot checks</option>
            </select>
          </div>

          {/* Search (secondary) */}
          <div className="relative flex-1 min-w-[180px] max-w-xs">
            <Search size={13} className="absolute left-3 top-2 text-slate-400" />
            <input
              type="text"
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
              placeholder="Search files..."
              aria-label="Search files"
              className="w-full rounded-lg border border-slate-200 bg-white py-1.5 pl-8 pr-3 text-sm outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 dark:border-slate-800 dark:bg-slate-900 dark:text-white dark:placeholder:text-slate-500"
            />
          </div>

          {/* Reset — last and secondary */}
          <button
            type="button"
            onClick={resetFilters}
            className="ml-auto inline-flex items-center gap-1.5 rounded-lg border border-slate-200 px-3 py-1.5 text-xs text-slate-600 hover:bg-slate-50 dark:border-slate-800 dark:text-slate-400 dark:hover:bg-slate-900"
          >
            <Filter size={12} /> Reset filters
          </button>
        </div>

        {/* ── Compared pairs table ─────────────────────────────────────────────── */}
        {!(drawerOpen && activeResult) && (
          <Card className="overflow-hidden">
            <div className="flex items-center justify-between border-b border-slate-200 px-5 py-3 dark:border-slate-800">
              <h2 className="text-sm font-semibold text-slate-950 dark:text-white">Compared pairs</h2>
              <div className="text-xs text-slate-500 dark:text-slate-400">
                {tableData.length} of {results.length} pairs shown
                {hiddenPairs > 0 && (
                  <button
                    type="button"
                    onClick={() => setShowAllPairs(true)}
                    className="ml-2 font-semibold text-blue-600 hover:underline dark:text-blue-400"
                  >
                    Show {hiddenPairs} more
                  </button>
                )}
                {showAllPairs && resultLimit && (
                  <button
                    type="button"
                    onClick={() => setShowAllPairs(false)}
                    className="ml-2 font-semibold text-blue-600 hover:underline dark:text-blue-400"
                  >
                    Show top {resultLimit} only
                  </button>
                )}
                {tableData.length > 0 && (
                  <span className="ml-2 text-slate-500 dark:text-slate-400">· Open a pair to review it</span>
                )}
              </div>
            </div>

            {tableData.length === 0 ? (
              <div className="mx-auto max-w-xl px-6 py-10 text-center text-sm leading-relaxed text-[var(--text-secondary)]">
                {emptyReason === 'no_pairs' && (
                  <>
                    <p className="font-semibold text-[var(--text-primary)]">No pairs were compared in this analysis.</p>
                    <p className="mt-2">Comparing needs at least two submissions in a supported language. Any files that were skipped or couldn’t be compared are listed above.</p>
                  </>
                )}
                {emptyReason === 'nothing_banded' && (
                  <>
                    <p className="font-semibold text-[var(--text-primary)]">
                      No pair reached the review band ({Math.round(cutoffs.review * 100)}%).
                    </p>
                    <p className="mt-2">
                      None of these submissions look alike to the similarity checks. That doesn’t rule out copying: a copy rewritten inside a student’s own template or scaffolding is often missed.
                    </p>
                  </>
                )}
                {emptyReason === 'filtered' && (
                  <>
                    <p className="font-semibold text-[var(--text-primary)]">No pairs match these filters.</p>
                    <p className="mt-2">
                      All {results.length} pair{results.length === 1 ? ' is' : 's are'} hidden by the minimum similarity, status or search.
                    </p>
                    <button
                      type="button"
                      onClick={resetFilters}
                      className="mt-4 inline-flex items-center gap-1.5 rounded-lg border border-[color:var(--border)] bg-[var(--surface-strong)] px-3 py-1.5 text-sm font-semibold text-[var(--text-primary)] hover:bg-[var(--surface-muted)]"
                    >
                      <Filter size={14} aria-hidden="true" /> Reset filters
                    </button>
                  </>
                )}
              </div>
            ) : (
              <div className="max-h-[520px] overflow-auto">
                <table className="w-full min-w-[860px] table-fixed border-collapse text-sm">
                  <caption className="sr-only">Compared pairs, with score, band and review status</caption>
                  <thead className="sticky top-0 z-10 bg-slate-50 text-left text-xs font-semibold uppercase tracking-wider text-slate-600 dark:bg-slate-900/50 dark:text-slate-400">
                    <tr>
                      <th scope="col" className="w-12 px-4 py-3">#</th>
                      <th scope="col" className="w-[23%] px-4 py-3">Submission A</th>
                      <th scope="col" className="w-[23%] px-4 py-3">Submission B</th>
                      <th scope="col" className="w-20 px-4 py-3">Score</th>
                      <th scope="col" className="w-28 px-4 py-3">Band</th>
                      <th scope="col" className="w-28 px-4 py-3">Status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-200 dark:divide-slate-800">
                    {tableData.map((row) => {
                      const isActive = row._key === activeKey;
                      const status = row._status || 'unreviewed';
                      const statusTone =
                        status === 'dismissed'
                          ? 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-400'
                          : status === 'confirmed'
                            ? 'bg-red-100 text-red-700 dark:bg-red-900/30 dark:text-red-400'
                            : status === 'escalated'
                              ? 'bg-violet-100 text-violet-700 dark:bg-violet-900/30 dark:text-violet-400'
                              : status === 'needs_review'
                                ? 'bg-amber-100 text-amber-700 dark:bg-amber-900/30 dark:text-amber-400'
                                : 'bg-blue-100 text-blue-700 dark:bg-blue-900/30 dark:text-blue-400';

                      return (
                        <tr
                          key={row._key}
                          onClick={() => openDrawerFor(row)}
                          tabIndex={0}
                          onKeyDown={(e) => {
                            // The row was click-only. Enter/Space on the row itself (not on its status select) opens it.
                            if (e.target === e.currentTarget && (e.key === 'Enter' || e.key === ' ')) {
                              e.preventDefault();
                              openDrawerFor(row);
                            }
                          }}
                          className={`cursor-pointer transition hover:bg-slate-50 dark:hover:bg-slate-900/50 ${isActive ? 'bg-blue-50/60 dark:bg-blue-900/20' : ''}`}
                        >
                          <td className="px-4 py-3 font-mono text-xs text-slate-500 dark:text-slate-400">{row._denseRank}</td>
                          <td className="truncate px-4 py-3 font-medium text-slate-950 dark:text-white" title={row.file_a}>{row.file_a}</td>
                          <td className="truncate px-4 py-3 font-medium text-slate-950 dark:text-white" title={row.file_b}>{row.file_b}</td>
                          <td className="px-4 py-3">
                            <span className={`font-mono text-sm font-semibold ${BANDS[row._band]?.text || 'text-slate-600 dark:text-slate-400'}`}>
                              {Math.round((row._score || 0) * 100)}%
                            </span>
                            {row._spot && (
                              <span
                                className="ml-1.5 rounded bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-indigo-700 dark:bg-indigo-900/40 dark:text-indigo-300"
                                title="Not flagged. Chosen at random from pairs just below the threshold: marking it Confirmed or Dismissed shows what the threshold misses."
                              >
                                Spot check
                              </span>
                            )}
                            {row.review_hold && (
                              <span
                                className="ml-1.5 rounded bg-slate-100 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-slate-500 dark:bg-slate-800 dark:text-slate-400"
                                title={row.review_hold === 'short_files' ? 'Held at review: a file is too short to judge' : 'Held at review: the overlap is mostly starter or boilerplate code'}
                              >
                                Held
                              </span>
                            )}
                          </td>
                          <td className="px-4 py-3">
                            <BandBadge band={row._band} />
                          </td>
                          <td className="px-4 py-3">
                            <select
                              value={status}
                              aria-label={`Status for ${row.file_a} versus ${row.file_b}`}
                              disabled={saving || isGuest}
                              title={
                                isGuest
                                  ? 'Guest demo sessions cannot record verdicts.'
                                  : undefined
                              }
                              onClick={(e) => e.stopPropagation()}
                              onChange={(e) => requestStatusChange(row, e.target.value)}
                              className={`cursor-pointer rounded-full border-0 px-2.5 py-0.5 text-xs font-semibold focus:outline-none focus:ring-2 focus:ring-blue-200 disabled:opacity-50 ${statusTone}`}
                            >
                              {STATUS_OPTIONS.map((opt) => (
                                <option key={opt.value} value={opt.value} className="bg-white text-slate-800 dark:bg-slate-900 dark:text-slate-200">
                                  {opt.label}
                                </option>
                              ))}
                            </select>
                            {savedFlash && lastChange?.key === row._key && (
                              <CheckCircle2
                                size={14}
                                className="ml-1.5 inline text-emerald-600 dark:text-emerald-400"
                                aria-label="Saved"
                              />
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
        )}

        {/* ── Full-screen Pair Detail View ────────────────────────────────────── */}
        {drawerOpen && activeResult ? (
          <div className="space-y-4">
            <Card className="overflow-hidden">
              {/* Row 1: identity + navigation */}
              <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 px-5 py-4 dark:border-slate-800">
                <div className="min-w-0">
                  <button
                    type="button"
                    onClick={closeDrawer}
                    className="text-xs font-semibold text-blue-600 hover:underline dark:text-blue-400"
                  >
                    ← All pairs
                  </button>

                  {/* Filename pair: two large titles + elegant "VS" divider */}
                  <div className="mt-2.5 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                    <h2 className="truncate text-xl font-semibold tracking-tight text-slate-950 dark:text-white">
                      {activeResult.file_a}
                    </h2>
                    <span className="inline-flex shrink-0 items-center rounded-md border border-slate-200 bg-slate-100 px-2 py-0.5 text-[10px] font-bold uppercase tracking-[0.15em] text-slate-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-400">
                      vs
                    </span>
                    <h2 className="truncate text-xl font-semibold tracking-tight text-slate-950 dark:text-white">
                      {activeResult.file_b}
                    </h2>
                  </div>

                  {/* Band + similarity as labeled mini-metrics */}
                  <div className="mt-3.5 flex flex-wrap items-center gap-x-6 gap-y-2">
                    <div className="flex items-center gap-2">
                      <span className="text-[10px] font-semibold uppercase tracking-[0.15em] text-slate-400 dark:text-slate-500">
                        Band
                      </span>
                      <BandBadge band={activeBand} />
                    </div>
                    <div className="flex items-center gap-2">
                      <span className="text-[10px] font-semibold uppercase tracking-[0.15em] text-slate-400 dark:text-slate-500">
                        Similarity
                      </span>
                      <span className="font-mono text-sm font-semibold text-slate-700 dark:text-slate-200">
                        {similarityDisplay}%
                      </span>
                      <div className="h-1 w-16 overflow-hidden rounded-full bg-slate-100 dark:bg-slate-800">
                        <div
                          className={`h-full rounded-full ${activeBand === 'critical' || activeBand === 'high'
                              ? 'bg-red-500'
                              : activeBand === 'review'
                                ? 'bg-amber-500'
                                : 'bg-slate-400'
                            }`}
                          style={{ width: `${Math.max(similarityDisplay, 4)}%` }}
                        />
                      </div>
                    </div>
                    {/* Where this pair sits in the job's distribution. The raw
                        score is not comparable across assignments; the
                        percentile is. Midrank ties make exact-1.0 blocks read
                        as a band rather than as the top pair. */}
                    {typeof activeResult?.cohort_percentile === 'number' && (
                      <div className="flex items-center gap-2">
                        <span className="text-[10px] font-semibold uppercase tracking-[0.15em] text-slate-400 dark:text-slate-500">
                          In this analysis
                        </span>
                        <span className="text-sm font-semibold text-slate-700 dark:text-slate-200">
                          Higher than {Math.round(activeResult.cohort_percentile * 100)}% of pairs
                        </span>
                      </div>
                    )}
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  {/* Reports dropdown — consolidates all report / export links */}
                  <div className="relative">
                    <button
                      type="button"
                      onClick={() => setReportsOpen((v) => !v)}
                      aria-haspopup="menu"
                      aria-expanded={reportsOpen}
                      className="inline-flex items-center gap-1.5 rounded-xl border border-slate-200 bg-white px-3 py-2 text-sm font-semibold text-slate-700 transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300 dark:hover:bg-slate-800/50"
                    >
                      <FileDown size={14} /> Reports
                      <ChevronDown size={14} className={`transition ${reportsOpen ? 'rotate-180' : ''}`} />
                    </button>
                    {reportsOpen && (
                      <>
                        <div className="fixed inset-0 z-20" onClick={() => setReportsOpen(false)} />
                        <div className="absolute right-0 z-30 mt-2 w-56 overflow-hidden rounded-xl border border-slate-200 bg-white py-1 shadow-lg dark:border-slate-800 dark:bg-slate-900">
                          {[
                            { label: 'HTML Report', href: `/report/${encId}/download` },
                            { label: 'PDF Report', href: `/report/${encId}/download-pdf` },
                            { label: 'Committee Report', href: `/report/${encId}/committee` },
                            { label: 'JSON Data', href: `/report/${encId}/download-json` },
                            { label: 'CSV Data', href: `/report/${encId}/download-csv` },
                            { label: 'Integrity Report', href: `/api/reports/integrity-assessment/${encId}?format=html`, accent: true },
                            { label: 'Integrity PDF', href: `/api/reports/integrity-assessment/${encId}?format=pdf`, accent: true },
                          ].map((item) => (
                            <a
                              key={item.label}
                              href={item.href}
                              target="_blank"
                              rel="noopener noreferrer"
                              onClick={() => setReportsOpen(false)}
                              className={`block px-4 py-2 text-sm hover:bg-slate-50 dark:hover:bg-slate-800 ${item.accent
                                  ? 'text-blue-700 dark:text-blue-300'
                                  : 'text-slate-700 dark:text-slate-300'
                                }`}
                            >
                              {item.label}
                            </a>
                          ))}
                        </div>
                      </>
                    )}
                  </div>
                  {/* Prev / Next navigation */}
                  <div className="flex items-center gap-1 rounded-xl border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
                    <button
                      type="button"
                      onClick={() => navigatePair(-1)}
                      disabled={currentTableIndex <= 0}
                      title="Previous pair (K / ←)"
                      className="rounded-l-xl px-3 py-2 text-sm font-medium text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-30 dark:text-slate-400 dark:hover:bg-slate-800"
                    >
                      ‹ Prev
                    </button>
                    <span className="select-none border-x border-slate-200 px-2 py-2 text-xs text-slate-400 dark:border-slate-700">
                      {currentTableIndex >= 0 ? currentTableIndex + 1 : '–'} / {queue.length}
                    </span>
                    <button
                      type="button"
                      onClick={() => navigatePair(1)}
                      disabled={currentTableIndex >= queue.length - 1}
                      title="Next pair (J / →)"
                      className="rounded-r-xl px-3 py-2 text-sm font-medium text-slate-600 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-30 dark:text-slate-400 dark:hover:bg-slate-800"
                    >
                      Next ›
                    </button>
                  </div>
                </div>
              </div>

              {/* Review decision for this pair. The status could only be changed from the list, which is
                  hidden while a pair is open, even though the footer said changes save immediately. */}
              <div className="flex flex-wrap items-center gap-x-6 gap-y-2 border-b border-slate-200 px-5 py-3 dark:border-slate-800">
                <label className="flex items-center gap-2 text-[10px] font-semibold uppercase tracking-[0.15em] text-slate-500 dark:text-slate-400">
                  Review status
                  <select
                    value={activeStatus}
                    disabled={saving || isGuest}
                    title={isGuest ? 'Guest demo sessions cannot record verdicts.' : undefined}
                    onChange={(e) => requestStatusChange(activeResult, e.target.value)}
                    className="rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium normal-case tracking-normal text-slate-800 outline-none focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200"
                  >
                    {STATUS_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </label>
                {hasConfidence && (
                  <div className="flex items-center gap-2">
                    <span className="text-[10px] font-semibold uppercase tracking-[0.15em] text-slate-400 dark:text-slate-500">Confidence</span>
                    <span className="font-mono text-sm font-semibold text-slate-700 dark:text-slate-200">{confidencePct}%</span>
                  </div>
                )}
                {!isGuest && (() => {
                  const linkedCase = pairCases[sortedPairKey(activeResult.file_a, activeResult.file_b)];
                  return linkedCase ? (
                    <Link
                      href={`/cases/${encodeURIComponent(linkedCase.case_id)}`}
                      className="inline-flex items-center gap-1 rounded-lg border border-violet-500/30 bg-violet-500/10 px-3 py-1.5 text-sm font-medium text-violet-700 hover:bg-violet-500/15 dark:text-violet-300"
                    >
                      View case →
                    </Link>
                  ) : caseConfirmKey === activeResult._key ? (
                    // A case is a lasting record in My Cases and escalates the pair, so it takes a second click.
                    <div role="group" aria-label="Confirm opening a case" className="flex flex-wrap items-center gap-2 text-sm text-[var(--text-secondary)]">
                      <span>
                        {['confirmed', 'escalated'].includes(activeStatus)
                          ? 'This adds a case for this pair to My Cases.'
                          : 'This adds a case for this pair to My Cases and marks the pair Escalated.'}
                      </span>
                      <button
                        type="button"
                        onClick={() => openCaseForPair(activeResult)}
                        disabled={openingCase || saving}
                        className="theme-button-primary inline-flex items-center rounded-lg px-3 py-1.5 text-sm font-semibold disabled:cursor-not-allowed disabled:opacity-50"
                      >
                        {openingCase ? 'Opening case…' : 'Open case'}
                      </button>
                      <button
                        type="button"
                        onClick={() => setCaseConfirmKey('')}
                        disabled={openingCase}
                        className="rounded-lg px-2 py-1.5 text-sm font-medium text-[var(--text-secondary)] underline underline-offset-2 hover:text-[var(--text-primary)]"
                      >
                        Cancel
                      </button>
                    </div>
                  ) : (
                    <button
                      type="button"
                      onClick={() => setCaseConfirmKey(activeResult._key)}
                      disabled={openingCase || saving}
                      title="Start a formal review record for this pair: assign a reviewer, add comments, and track the outcome in My Cases."
                      className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                    >
                      Open a case…
                    </button>
                  );
                })()}
                {saving && <span role="status" className="text-xs text-slate-500">Saving…</span>}
                {savedFlash && !saving && (
                  <span role="status" className="inline-flex items-center gap-1 text-xs font-medium text-emerald-600 dark:text-emerald-400">
                    <CheckCircle2 size={13} aria-hidden="true" /> Saved
                  </span>
                )}
              </div>

              {/* Row 2: section tabs. A real tablist: one tab stop, arrow keys move between tabs (they were three
                  toggle buttons, announced as such, with no link to the content they switch). */}
              <div
                role="tablist"
                aria-label="Pair evidence"
                className="flex gap-1 overflow-x-auto border-b border-slate-200 px-3 dark:border-slate-800"
              >
                {DETAIL_TABS.map((tab) => {
                  const isActive = detailTab === tab.id;
                  const count = tab.id === 'signals'
                    ? evidenceSignals.length
                    : tab.id === 'blocks'
                      ? activeResult?.matching_blocks?.length || 0
                      : null;
                  return (
                    <button
                      key={tab.id}
                      id={`pair-tab-${tab.id}`}
                      type="button"
                      role="tab"
                      aria-selected={isActive}
                      aria-controls="pair-tabpanel"
                      tabIndex={isActive ? 0 : -1}
                      onClick={() => setDetailTab(tab.id)}
                      onKeyDown={onTabKeyDown}
                      className={`flex items-center gap-1.5 border-b-2 px-3 py-2.5 text-sm font-medium transition ${isActive
                          ? 'border-blue-600 text-blue-700 dark:border-blue-400 dark:text-blue-300'
                          : 'border-transparent text-slate-500 hover:text-slate-800 dark:text-slate-400 dark:hover:text-slate-200'
                        }`}
                    >
                      {tab.label}
                      {count !== null && (
                        <span className={`rounded-full px-1.5 py-0.5 text-[10px] font-semibold ${isActive
                            ? 'bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300'
                            : 'bg-slate-100 text-slate-500 dark:bg-slate-800 dark:text-slate-400'
                          }`}>
                          {count}
                        </span>
                      )}
                    </button>
                  );
                })}
              </div>
            </Card>

            <div
              role="tabpanel"
              id="pair-tabpanel"
              aria-labelledby={`pair-tab-${detailTab}`}
              className="space-y-4"
            >
            {detailTab === 'signals' && (
              <div>
                <Card className="overflow-hidden">
                  <div className="flex items-center gap-2 border-b border-slate-200 bg-slate-50/60 px-5 py-4 dark:border-slate-800 dark:bg-slate-900/40">
                    <TreePine size={16} className="text-blue-600 dark:text-blue-400" />
                    <div>
                      <div className="text-sm font-semibold text-slate-950 dark:text-white">How this score was reached</div>
                      <div className="text-xs text-slate-500 dark:text-slate-400">
                        {Object.keys(activeResult?.contributions || {}).length > 0
                          ? 'The checks that raised this pair’s score, listed by how much each raised it. The percentage is that check’s own similarity, so a check lower in the list can show a higher percentage. Checks the scoring model gives no weight are left out.'
                          : 'The checks whose own similarity crossed the alert threshold for this pair, highest first.'}
                      </div>
                    </div>
                  </div>
                  <div className="px-5 py-4">
                    {plainSummary && (
                      <p className="mb-4 rounded-lg bg-slate-50 px-3 py-2.5 text-sm leading-6 text-slate-700 dark:bg-slate-900/60 dark:text-slate-300">
                        {plainSummary}
                      </p>
                    )}
                    {evidenceSignals.length > 0 ? (
                      <div className="space-y-3">
                        {evidenceSignals.map((signal) => (
                          <div
                            key={signal.key}
                            className={`rounded-lg border p-3 ${signal.fired ? 'border-blue-200 bg-blue-50/70 dark:border-blue-800/40 dark:bg-blue-950/30' : 'border-slate-200 bg-slate-50/60 dark:border-slate-800 dark:bg-slate-900/40'}`}
                          >
                            <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1">
                              <div className="flex flex-wrap items-center gap-2">
                                <span className="text-sm font-semibold text-slate-950 dark:text-white">{signal.name}</span>
                                {signal.fired ? (
                                  <span className="rounded-full bg-blue-600 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-white">
                                    Contributing
                                  </span>
                                ) : (
                                  <span className="rounded-full bg-slate-200 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-slate-600 dark:bg-slate-800 dark:text-slate-400">
                                    Supporting
                                  </span>
                                )}
                                <span className="font-mono text-sm font-semibold text-slate-700 dark:text-slate-300">
                                  {Math.round(signal.score * 100)}%
                                </span>
                              </div>
                            </div>
                            <div className="mt-2 h-1.5 w-full overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800">
                              <div
                                className={`h-full rounded-full ${signal.fired ? 'bg-blue-600 dark:bg-blue-500' : 'bg-slate-400 dark:bg-slate-600'}`}
                                style={{ width: `${Math.min(100, Math.max(0, Math.round(signal.score * 100)))}%` }}
                              />
                            </div>
                            <p className="mt-2 text-xs leading-5 text-slate-600 dark:text-slate-400">
                              {signal.what}{' '}
                              <span className="font-medium text-slate-700 dark:text-slate-300">{signal.why}</span>
                            </p>
                          </div>
                        ))}
                      </div>
                    ) : (
                      <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-6 text-center text-sm text-slate-500 dark:border-slate-800 dark:bg-slate-900/40 dark:text-slate-400">
                        No check raised this pair’s score. The Evidence Blocks and Side-by-side tabs show
                        the code itself.
                      </div>
                    )}
                  </div>
                </Card>

                {/* Public-source matches for either file (this data was computed but never displayed). Similar
                    code in two submissions can come from a shared public source rather than from each other. */}
                {(externalA || externalB) && (
                  <div className="mt-4">
                    <Card className="overflow-hidden">
                      <div className="flex items-start gap-2 px-5 py-4">
                        <Globe size={16} className="mt-0.5 shrink-0 text-blue-600 dark:text-blue-400" aria-hidden="true" />
                        <div>
                          <div className="text-sm font-semibold text-slate-950 dark:text-white">Public source matches</div>
                          <p className="mt-1 text-xs leading-5 text-slate-600 dark:text-slate-400">
                            {hasExternalMatches
                              ? `${activeResult.file_a}: ${externalA?.match_count || 0} · ${activeResult.file_b}: ${externalB?.match_count || 0} match${(externalA?.match_count || 0) + (externalB?.match_count || 0) === 1 ? '' : 'es'} found on public sources. Check them before attributing the similarity between these two submissions to each other.`
                              : 'No public-source matches were found for either file.'}
                          </p>
                        </div>
                      </div>
                    </Card>
                  </div>
                )}

                {/* Evidence chips — simplified signal summary */}
                {evidenceTypes.length > 0 && (
                  <Card className="mt-4 overflow-hidden">
                    <div className="px-5 py-4">
                      <div className="mb-3 text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                        Matched block types
                      </div>
                      <div className="flex flex-wrap gap-2">
                        {evidenceTypes.map((item) => (
                          <span key={item} className="rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs font-semibold text-slate-700 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-300">
                            {item}
                          </span>
                        ))}
                      </div>
                    </div>
                  </Card>
                )}
              </div>
            )}

            {/* Evidence Blocks - matching code blocks between submissions */}
            {detailTab === 'blocks' && (
              <Card className="overflow-hidden">
                <div className="flex items-center gap-2 border-b border-slate-200 bg-slate-50/60 px-5 py-4 dark:border-slate-800 dark:bg-slate-900/40">
                  <GitBranch size={16} className="text-purple-600 dark:text-purple-400" />
                  <div>
                    <div className="text-sm font-semibold text-slate-950 dark:text-white">Evidence Blocks</div>
                    <div className="text-xs text-slate-500 dark:text-slate-400">
                      Matching code regions highlighted in the panels below.
                    </div>
                  </div>
                </div>
                <div className="space-y-3 px-5 py-4">
                  {(activeResult?.matching_blocks || []).slice(0, blocksExpanded ? 200 : 5).map((block, idx) => (
                    <BlockDetail key={idx} block={block} codeA={leftCode} codeB={rightCode} />
                  ))}
                  {(activeResult?.matching_blocks?.length || 0) > 5 && (
                    <button
                      type="button"
                      onClick={() => setBlocksExpanded((v) => !v)}
                      className="text-xs font-semibold text-blue-600 hover:underline dark:text-blue-400"
                    >
                      {blocksExpanded
                        ? 'Show fewer blocks'
                        : `Show ${activeResult.matching_blocks.length - 5} more block${activeResult.matching_blocks.length - 5 === 1 ? '' : 's'}`}
                    </button>
                  )}
                  {(activeResult?.matching_blocks?.length || 0) === 0 && (
                    <div className="rounded-lg border border-slate-200 bg-slate-50 px-4 py-6 text-center text-sm text-slate-500 dark:border-slate-800 dark:bg-slate-900/40 dark:text-slate-400">
                      No matching code blocks were isolated for this pair. The Side-by-side tab still shows both files in full.
                    </div>
                  )}
                </div>
              </Card>
            )}

            {detailTab === 'code' && (
              <>
                {/* Similarity Legend */}
                <Card className="overflow-hidden">
                  <div className="px-5 py-3">
                    <div className="mb-3 text-xs font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
                      Highlight Legend
                    </div>
                    <div className="flex flex-wrap gap-x-6 gap-y-2 text-xs text-slate-600 dark:text-slate-400">
                      <span className="flex items-center gap-2">
                        <span className="w-4 h-3 rounded-sm bg-red-500/60 border border-red-400"></span>
                        Identical lines
                      </span>
                      <span className="flex items-center gap-2">
                        <span className="w-4 h-3 rounded-sm bg-amber-500/50 border border-amber-400"></span>
                        Same code, different names or values
                      </span>
                      <span className="flex items-center gap-2">
                        <span className="w-4 h-3 rounded-sm bg-blue-500/50 border border-blue-400"></span>
                        Same logic, different syntax
                      </span>
                    </div>
                  </div>
                </Card>

                {/* Side-by-side code comparison */}
                <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                  <CodePanel
                    title={activeResult?.file_a || 'Student A'}
                    code={leftCode}
                    highlights={leftHighlights}
                    panelRef={leftRef}
                    isLeft={true}
                    onScroll={() => syncScroll(leftRef, rightRef)}
                  />
                  <CodePanel
                    title={activeResult?.file_b || 'Student B'}
                    code={rightCode}
                    highlights={rightHighlights}
                    panelRef={rightRef}
                    isLeft={false}
                    onScroll={() => syncScroll(rightRef, leftRef)}
                  />
                </div>

                {job?.review_notes && (
                  <Card>
                    <div className="font-semibold text-slate-950 dark:text-white mb-1">Review Note</div>
                    <div className="text-sm text-slate-600 dark:text-slate-400">{job.review_notes}</div>
                  </Card>
                )}
              </>
            )}
            </div>

            <div className="text-center text-[11px] text-slate-500 dark:text-slate-400">
              Changes update the pair status immediately. Use the tabs above to inspect signals, blocks, and source.
            </div>
          </div>
        ) : null}

        <Modal
          open={pendingConfirm !== null}
          title="Mark this pair as confirmed?"
          description="Confirmed records a finding for this pair in the review history."
          onClose={() => { if (!saving) setPendingConfirm(null); }}
          footer={(
            <>
              <button
                type="button"
                onClick={() => setPendingConfirm(null)}
                disabled={saving}
                className="rounded-xl border border-slate-200 px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-50 disabled:opacity-60"
              >
                Cancel
              </button>
              <button
                type="button"
                disabled={saving}
                onClick={async () => {
                  if (!pendingConfirm) return;
                  const { row, status } = pendingConfirm;
                  await updatePairStatus(row, status);
                  setPendingConfirm(null);
                }}
                className="rounded-xl bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
              >
                {saving ? 'Saving…' : 'Confirm pair'}
              </button>
            </>
          )}
        >
          {pendingConfirm && (
            <p className="text-sm leading-6 text-slate-600 dark:text-slate-300">
              <strong className="font-semibold">{pendingConfirm.row.file_a}</strong> and{' '}
              <strong className="font-semibold">{pendingConfirm.row.file_b}</strong>. Similarity is a reason to look closer,
              not a finding on its own: confirm only after you have reviewed the code and any public-source matches.
            </p>
          )}
        </Modal>
      </div>
    </DashboardLayout>
  );
}

const BLOCK_STYLES = {
  identical: {
    border: 'border-red-200 dark:border-red-800/40',
    chip: 'bg-red-100 text-red-700 dark:bg-red-900/40 dark:text-red-300',
    label: 'identical block',
  },
  renamed: {
    border: 'border-amber-200 dark:border-amber-800/40',
    chip: 'bg-amber-100 text-amber-700 dark:bg-amber-900/40 dark:text-amber-300',
    label: 'renamed variables',
  },
  logic: {
    border: 'border-blue-200 dark:border-blue-800/40',
    chip: 'bg-blue-100 text-blue-700 dark:bg-blue-900/40 dark:text-blue-300',
    label: 'same logic, different syntax',
  },
};

function sliceCodeLines(code, rangeKey) {
  // Extract the exact source lines a matching block spans so the professor
  // sees the matched region verbatim, not just a line range.
  const lines = String(code || '').split('\n');
  const range = parseRange(rangeKey);
  return range ? lines.slice(range[0] - 1, range[1]) : [];
}

function BlockDetail({ block, codeA, codeB }) {
  const cat = cloneCategory(block);
  const style = BLOCK_STYLES[cat] || BLOCK_STYLES.logic;
  const sliceA = sliceCodeLines(codeA, block.lines_a);
  const sliceB = sliceCodeLines(codeB, block.lines_b);
  const startA = parseRange(block.lines_a)?.[0] || 0;
  const paneClass = PANEL_COLORS[cat] || PANEL_COLORS.logic;

  return (
    <div className={`rounded-lg border p-3 ${style.border}`}>
      <div className="flex flex-wrap items-center gap-2 text-xs font-medium mb-2">
        <span className="text-slate-500 dark:text-slate-400">Block</span>
        <span className={`rounded px-2 py-0.5 ${style.chip}`}>{style.label}</span>
        <span className={`rounded px-2 py-0.5 ${style.chip}`}>
          {blockSimilarity(block) === null
            ? 'Similarity not recorded'
            : `${Math.round(blockSimilarity(block) * 100)}% match`}
        </span>
        <span className="text-slate-500 dark:text-slate-400">
          File A lines {block.lines_a || 'N/A'} · File B lines {block.lines_b || 'N/A'}
        </span>
      </div>
      <div className="grid grid-cols-1 gap-2 lg:grid-cols-2">
        {[
          { title: 'File A', lines: sliceA, base: startA, paneClass },
          { title: 'File B', lines: sliceB, base: parseRange(block.lines_b)?.[0] || 0, paneClass },
        ].map(({ title, lines, base, paneClass }) => (
          <div key={title} className="overflow-hidden rounded-md bg-slate-950">
            <div className="border-b border-slate-800 px-2 py-1 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
              {title}
            </div>
            <pre className="max-h-40 overflow-auto p-2 font-mono text-xs leading-5 text-slate-100">
              {lines.length > 0 ? lines.map((line, i) => (
                <div key={i} className={`px-1 ${paneClass}`}>
                  <span className="mr-2 select-none text-white/60">{base + i}</span>
                  {line || ' '}
                </div>
              )) : (<div className="text-slate-500">No source available</div>)}
            </pre>
          </div>
        ))}
      </div>
      <p className="mt-2 text-xs leading-5 text-slate-600 dark:text-slate-400">{cloneReason(block)}</p>
    </div>
  );
}

const PANEL_COLORS = {
  identical: 'bg-red-500/60 text-red-50',
  renamed: 'bg-amber-500/50 text-amber-50',
  logic: 'bg-blue-500/50 text-blue-50',
};

const CATEGORY_SWATCH = {
  identical: 'bg-red-500/60 border-red-400',
  renamed: 'bg-amber-500/50 border-amber-400',
  logic: 'bg-blue-500/50 border-blue-400',
};

const CodePanel = ({ title, code, highlights, panelRef, onScroll, isLeft }) => {
  // One shared palette across both files so a matching pair is instantly
  // recognizable: identical (exact copy) -> red, renamed (renamed
  // identifiers/literals) -> amber, logic (modified/semantically similar)
  // -> blue. The panels are still distinguishable by their tinted headers.
  const getHighlightClass = (category) => PANEL_COLORS[category] || PANEL_COLORS.logic;

  return (
    <div className="overflow-hidden rounded-lg border border-[color:var(--border)] bg-white shadow-sm">
      <div className={`border-b px-4 py-3 ${isLeft ? 'border-red-200/70 bg-red-50/50 dark:border-red-900/40 dark:bg-red-950/20' : 'border-blue-200/70 bg-blue-50/50 dark:border-blue-900/40 dark:bg-blue-950/20'}`}>
        <h2 className={`font-semibold ${isLeft ? 'text-red-800 dark:text-red-300' : 'text-blue-800 dark:text-blue-300'}`}>{title}</h2>
        {highlights && highlights.size > 0 && (
          <div className="mt-0.5 text-[11px] text-slate-500 dark:text-slate-400">
            {highlights.size} highlighted line{highlights.size === 1 ? '' : 's'}
          </div>
        )}
      </div>
      <div
        ref={panelRef}
        onScroll={onScroll}
        role="region"
        tabIndex={0}
        aria-label={`${title} source code`}
        className="max-h-[560px] overflow-auto bg-slate-950 text-sm leading-6 text-slate-100"
      >
        {!String(code || '').trim() ? (
          <div className="px-4 py-6 text-sm text-slate-400">
            Source code isn’t available for this submission, so nothing can be shown or highlighted.
          </div>
        ) : (
        <pre className="min-w-full py-3 font-mono">
          {String(code || '').split('\n').map((line, index) => {
            const lineNumber = index + 1;
            const category = highlights.get(lineNumber);
            const isMatched = Boolean(category);
            // Color coding (per panel palette): identical / renamed /
            // uncommon logic match
            const highlightClass = isMatched
              ? `${getHighlightClass(category)}`
              : '';
            return (
              <div
                key={lineNumber}
                className={`grid grid-cols-[52px_1fr] px-3 ${highlightClass}`}
              >
                <span className={`select-none pr-3 text-right ${isMatched ? 'text-white/70' : 'text-slate-500'}`}>{lineNumber}</span>
                <code className="whitespace-pre">{line || ' '}</code>
              </div>
            );
          })}
        </pre>
        )}
      </div>
    </div>
  );
};
