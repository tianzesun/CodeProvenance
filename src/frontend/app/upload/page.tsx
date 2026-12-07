'use client';

import DashboardLayout from '@/components/DashboardLayout';
import { PageHeader } from '@/components/saas/SaaSPrimitives';
import { useAuth } from '@/components/AuthProvider';
import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { useRouter } from 'next/navigation';
import { apiClient } from '@/lib/apiClient';
import Link from 'next/link';
import {
  Upload as UploadIcon,
  FileUp,
  FolderArchive,
  Loader2,
  Check,
  X,
  AlertCircle,
  Layers3,
  ArrowRight,
  Zap,
  Clock3,
  FileCode,
  SearchCheck,
  BookOpen,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

const UPLOAD_FORM_STORAGE_KEY = 'integritydesk-upload-form-v1';
/** Course/assignment labels a guest demo run files itself under. */
const GUEST_COURSE_LABEL = 'Guest demo';
const GUEST_ASSIGNMENT_LABEL = 'Guest demo check';
// Course & assignment are optional for signed-in reviewers; a run filed
// without them says so honestly instead of claiming a course it never had.
const UNTAGGED_LABEL = 'Unassigned';
const UPLOAD_ENGINE_OPTIONS = [
  { key: 'token', label: 'Token' },
  { key: 'ast', label: 'AST' },
  { key: 'winnowing', label: 'Winnowing' },
  { key: 'gst', label: 'GST' },
  { key: 'semantic', label: 'Semantic' },
  { key: 'embedding', label: 'Embedding' },
  { key: 'cfg', label: 'Control Flow' },
  { key: 'tree_kernel', label: 'Tree Kernel' },
  { key: 'web', label: 'Web Matching' },
  { key: 'ai_detection', label: 'AI Detection' },
];

/**
 * Engine key -> human label, for rendering server-side recommendations.
 * Covers every key an assignment-mode weight dict can use, which is a superset
 * of the upload toggles (e.g. execution_cfg and fingerprint are weight-only
 * signals that have no toggle).
 */
const ENGINE_LABELS: Record<string, string> = {
  ...Object.fromEntries(UPLOAD_ENGINE_OPTIONS.map((o) => [o.key, o.label])),
  ast: 'AST',
  cfg: 'Control Flow',
  execution_cfg: 'Execution Flow',
  fingerprint: 'Fingerprint',
  graph: 'Code Graph',
  ngram: 'N-gram',
  static_rules: 'Static Rules',
  web: 'Web Matching',
  ai_detection: 'AI Detection',
  semantic: 'Semantic',
  embedding: 'Embedding',
  token: 'Token',
  winnowing: 'Winnowing',
  gst: 'GST',
  tree_kernel: 'Tree Kernel',
};

const ASSIGNMENT_TYPE_OPTIONS = [
  {
    id: 'auto_detect',
    label: 'Auto Detect',
    eyebrow: 'Recommended',
    description: 'Picks the type from the course code when the check is linked to a course; otherwise uses the default.',
  },
  {
    id: 'foundations_code',
    label: 'Foundations Code (Intro CS)',
    eyebrow: 'CSCA08, CSCA48',
    description: 'CS1/CS2 assignments, where many correct solutions naturally look alike.',
  },
  {
    id: 'algorithmic_code',
    label: 'Algorithmic Code (Data Structures/Algo)',
    eyebrow: 'CSCB63, CSCC73',
    description: 'Data structures and algorithms, where the logic can survive a rewrite of the syntax.',
  },
  {
    id: 'systems_projects',
    label: 'Systems & Projects',
    eyebrow: 'CSCB09, CSCD01, CSCD58',
    description: 'Systems programming and larger projects with shared headers and frameworks.',
  },
  {
    id: 'sql_data_logic',
    label: 'SQL & Data Logic',
    eyebrow: 'CSCC43, CSCD43',
    description: 'SQL assignments, where the same query can be written many ways.',
  },
  {
    id: 'notebook_ai',
    label: 'Notebook & Applied AI',
    eyebrow: 'CSCC11, CSCD84',
    description: 'Notebook courses. Notebook files themselves cannot be uploaded yet: export the code to .py files.',
  },
  {
    id: 'reports_proofs',
    label: 'Reports & Proofs',
    eyebrow: 'CSCA67, CSCC63',
    description: 'Report and proof courses. Only code files can be uploaded, so written work is not checked yet.',
  },
];

/** File-extension chips: light tint by default, tinted dark surface in dark mode. */
const EXT_COLORS: Record<string, string> = {
  py: 'bg-blue-100 text-blue-700 dark:bg-blue-500/20 dark:text-blue-300',
  java: 'bg-orange-100 text-orange-700 dark:bg-orange-500/20 dark:text-orange-300',
  js: 'bg-yellow-100 text-yellow-700 dark:bg-yellow-500/20 dark:text-yellow-300',
  ts: 'bg-blue-100 text-blue-800 dark:bg-blue-500/20 dark:text-blue-300',
  c: 'bg-violet-100 text-violet-700 dark:bg-violet-500/20 dark:text-violet-300',
  cpp: 'bg-violet-100 text-violet-700 dark:bg-violet-500/20 dark:text-violet-300',
  h: 'bg-violet-100 text-violet-700 dark:bg-violet-500/20 dark:text-violet-300',
  go: 'bg-cyan-100 text-cyan-700 dark:bg-cyan-500/20 dark:text-cyan-300',
  rs: 'bg-red-100 text-red-700 dark:bg-red-500/20 dark:text-red-300',
  rb: 'bg-pink-100 text-pink-700 dark:bg-pink-500/20 dark:text-pink-300',
  php: 'bg-indigo-100 text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300',
  cs: 'bg-emerald-100 text-emerald-800 dark:bg-emerald-500/20 dark:text-emerald-300',
  kt: 'bg-pink-100 text-pink-700 dark:bg-pink-500/20 dark:text-pink-300',
  swift: 'bg-orange-100 text-orange-700 dark:bg-orange-500/20 dark:text-orange-300',
};

type AssignmentMode = {
  id: string; name: string; category?: string; access?: string;
  context?: string; version?: string; overlay?: boolean; warnings?: string[]; pipelines?: string[];
  weights?: Record<string, number>;
};

type LearnedInfluence = { key: string; label: string; weight: number };

/** Below this size (in log-odds) a model weight barely moves the score. */
const LITTLE_EFFECT_WEIGHT = 0.5;

/**
 * Why the model gives a signal a negative weight, measured on the ConPlag and Kaggle
 * class evaluations (docs/BENCHMARK_WORK.md), not assumed.
 */
const OFFSET_REASONS: Record<string, string> = {
  fingerprint:
    'it moves almost in lockstep with chunk hash match, so the model subtracts it rather than count the same overlap twice.',
  ast: 'independent solutions to the same task share about as much structure as copies do, so it is discounted.',
};

/**
 * What the learned model weighs, in place of weight sliders it ignores. Same
 * signal names as the results page's Evidence Signals tab, which shows how
 * much each one raised a particular pair's score.
 */
function LearnedInfluencePanel({ signals, influence }: { signals: string[]; influence: LearnedInfluence[] }) {
  const raise = influence.filter((item) => item.weight >= LITTLE_EFFECT_WEIGHT);
  const little = influence.filter((item) => Math.abs(item.weight) < LITTLE_EFFECT_WEIGHT);
  const offset = influence.filter((item) => item.weight <= -LITTLE_EFFECT_WEIGHT);
  const strongest = Math.max(...raise.map((item) => item.weight), 0);
  return (
    <div className="space-y-3 text-xs leading-relaxed text-slate-600 dark:text-slate-400">
      <p>
        Scores come from a model trained on labelled plagiarism benchmarks. It combines the same signals with fixed
        weights on every check, so there is nothing to tune here.
      </p>
      {influence.length === 0 ? (
        <p>Signals combined: {signals.join(', ')}.</p>
      ) : (
        <>
          {raise.length > 0 && (
            <div>
              <p className="mb-1.5 font-semibold text-slate-800 dark:text-slate-200">Raise the score</p>
              <ul className="space-y-1.5">
                {raise.map((item) => (
                  <li key={item.key} className="flex items-center gap-3">
                    <span className="w-44 shrink-0 text-slate-700 dark:text-slate-300">{item.label}</span>
                    <span className="h-1.5 flex-1 overflow-hidden rounded-full bg-slate-200 dark:bg-slate-800" aria-hidden="true">
                      <span
                        className="block h-full rounded-full bg-blue-600 dark:bg-blue-500"
                        style={{ width: `${Math.round((item.weight / strongest) * 100)}%` }}
                      />
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {little.length > 0 && (
            <p>
              <span className="font-semibold text-slate-800 dark:text-slate-200">Little effect: </span>
              {little.map((item) => item.label).join(', ')}.
            </p>
          )}
          {offset.length > 0 && (
            <div>
              <p className="mb-1 font-semibold text-slate-800 dark:text-slate-200">Offset by the model</p>
              <ul className="list-disc space-y-1 pl-4">
                {offset.map((item) => (
                  <li key={item.key}>
                    <span className="text-slate-700 dark:text-slate-300">{item.label}</span>
                    {': '}
                    {OFFSET_REASONS[item.key] ?? 'given a negative weight by the model.'}
                  </li>
                ))}
              </ul>
              <p className="mt-1">A high value on these does not make a pair look innocent.</p>
            </div>
          )}
        </>
      )}
      <p>Each result&apos;s Evidence Signals tab shows which of these raised that pair&apos;s score.</p>
    </div>
  );
}

const REFERENCE_HEADERS = ['x-correlation-id', 'x-request-id'];

function getErrorInfo(error: unknown): { status?: number; reference?: string } {
  const response = (error as { response?: { status?: unknown; headers?: unknown } } | null)?.response;
  if (!response || typeof response !== 'object') {
    return {};
  }

  const status = typeof response.status === 'number' ? response.status : undefined;
  const headers = (response.headers ?? {}) as Record<string, unknown>;
  const reference = REFERENCE_HEADERS.map((name) => headers[name]).find(
    (value): value is string => typeof value === 'string' && value.length > 0
  );

  return { status, reference };
}

/**
 * Generic, status-keyed text; the server's own wording is no longer echoed. A correlation id
 * is appended when the backend sends one.
 */
function describeApiError(error: unknown, fallback = 'Request failed'): string {
  const { status, reference } = getErrorInfo(error);

  let message = fallback;
  if (status === 401) {
    message = 'Your session has expired. Please sign in again.';
  } else if (status === 403) {
    message = 'You don’t have permission to do that.';
  } else if (status === 413) {
    message = 'The upload is too large. Remove some files or upload them in smaller batches.';
  } else if (status === 400 || status === 415 || status === 422) {
    message = 'The upload was rejected. Check that the files are supported source files and try again.';
  } else if (status === 429) {
    message = 'Too many requests. Please wait a moment and try again.';
  } else if (status !== undefined && status >= 500) {
    message = 'Something went wrong on our side. Please try again.';
  }

  return reference ? `${message} (Reference: ${reference})` : message;
}

/** localStorage can throw (private mode, quota, disabled); never let that break the page. */
const safeStorage = {
  get(key: string): string | null {
    if (typeof window === 'undefined') return null;
    try {
      return window.localStorage.getItem(key);
    } catch {
      return null;
    }
  },
  set(key: string, value: string): void {
    if (typeof window === 'undefined') return;
    try {
      window.localStorage.setItem(key, value);
    } catch {
      // Storage unavailable; the preference simply won't persist.
    }
  },
};

// The file inputs only *hint* at these types; dragged-in files bypass `accept` entirely.
const ALLOWED_EXTENSIONS = ['zip', 'py', 'java', 'c', 'cpp', 'h', 'js', 'ts', 'go', 'rs', 'rb', 'php', 'cs', 'kt', 'swift'];
const POLL_INTERVAL_MS = 1000;
const MAX_POLL_FAILURES = 3;

function fileExtension(name: string): string {
  const dot = name.lastIndexOf('.');
  return dot === -1 ? '' : name.slice(dot + 1).toLowerCase();
}

function fileKey(file: File): string {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

/** Appends `added` to `existing`, skipping files that are already in the list. */
function mergeFiles(existing: File[], added: File[]): File[] {
  const seen = new Set(existing.map(fileKey));
  const fresh = added.filter((file) => {
    const key = fileKey(file);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  return [...existing, ...fresh];
}

function describeSkipped(rejected: File[]): string {
  const names = rejected.slice(0, 3).map((f) => f.name).join(', ');
  const more = rejected.length > 3 ? ` and ${rejected.length - 3} more` : '';
  return `Skipped ${rejected.length} unsupported ${rejected.length === 1 ? 'file' : 'files'}: ${names}${more}. Supported types: .${ALLOWED_EXTENSIONS.join(', .')}. Zip a folder before uploading it.`;
}

/** Tailwind classes for the extension chip shown beside each selected file. */
function getExtColor(filename: string) {
  const ext = filename.split('.').pop()?.toLowerCase() || '';
  return EXT_COLORS[ext] || 'bg-slate-100 text-slate-600 dark:bg-slate-700/60 dark:text-slate-300';
}
function getExt(filename: string) {
  return (filename.split('.').pop() || 'FILE').toUpperCase();
}
function formatSize(bytes: number) {
  return bytes < 1024 * 1024
    ? `${(bytes / 1024).toFixed(1)} KB`
    : `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

const dotGrid = { backgroundImage: 'radial-gradient(circle, #cbd5e1 1px, transparent 1px)', backgroundSize: '22px 22px' };
type UploadProgressStage = { stage: string; label: string };

type UploadJobProgress = {
  stage: string;
  label: string;
  detail: string;
  percent: number;
  completed_units: number | null;
  total_units: number | null;
  unit: string;
  current_pair: { file_a: string; file_b: string } | null;
  plan: UploadProgressStage[];
  updated_at: string;
};

// Mirrors the backend stage plan. Only used until the first server progress
// payload arrives, since the upload request itself has no server-side progress.
const FALLBACK_PROGRESS_STAGES: UploadProgressStage[] = [
  { stage: 'queued', label: 'Queued for analysis' },
  { stage: 'reading_submissions', label: 'Reading submissions' },
  { stage: 'building_pairs', label: 'Building comparison plan' },
  { stage: 'comparing_submissions', label: 'Comparing submissions' },
  { stage: 'ai_detection', label: 'Detecting AI-generated code' },
  { stage: 'generating_reports', label: 'Generating reports' },
];

function describeProgress(progress: UploadJobProgress) {
  const pair = progress.current_pair;
  if (progress.stage === 'comparing_submissions' && pair) {
    const counter = progress.total_units
      ? `${progress.completed_units ?? 0}/${progress.total_units} · `
      : '';
    return `${counter}${pair.file_a} ↔ ${pair.file_b}`;
  }
  return progress.detail ? `${progress.label} — ${progress.detail}` : progress.label;
}

export default function UploadPage() {
  const router = useRouter();
  const { user, loading: authLoading } = useAuth();
  // A guest demo session owns no workspace: its run is not filed under a
  // course, so the picker stays hidden and the review starts without one.
  const isGuest = user?.role === 'guest';

  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pollingRef = useRef(false);
  const uploadAbortRef = useRef<AbortController | null>(null);
  const jobIdRef = useRef<string | null>(null);
  const dragDepth = useRef(0);
  const starterDragDepth = useRef(0);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const starterFileInputRef = useRef<HTMLInputElement | null>(null);

  const [files, setFiles] = useState<File[]>([]);
  const [isDragOver, setIsDragOver] = useState(false);
  const [starterFiles, setStarterFiles] = useState<File[]>([]);
  const [isStarterDragOver, setIsStarterDragOver] = useState(false);
  const [activeEngines, setActiveEngines] = useState<string[]>(
    UPLOAD_ENGINE_OPTIONS.map((e) => e.key)
  );
  const [engineWeights, setEngineWeights] = useState<Record<string, number>>({});
  // Signals the learned similarity model combines. While it scores the pairs the
  // engine weights below are not used, so the sliders are shown as inactive.
  const [learnedSignals, setLearnedSignals] = useState<string[]>([]);
  // What the learned model weighs, strongest first (its log-odds weights).
  const [learnedInfluence, setLearnedInfluence] = useState<LearnedInfluence[]>([]);
  const [threshold, setThreshold] = useState(0.5);
  const [assignmentModes, setAssignmentModes] = useState<AssignmentMode[]>([]);
  const [selectedAssignmentModeId, setSelectedAssignmentModeId] = useState('auto_detect');
  const [thresholdLoading, setThresholdLoading] = useState(true);
  const [modesLoading, setModesLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState('');
  const [progress, setProgress] = useState(0);
  const [jobProgress, setJobProgress] = useState<UploadJobProgress | null>(null);
  const [activity, setActivity] = useState<string[]>([]);
  const [notice, setNotice] = useState('');
  const [weightsTouched, setWeightsTouched] = useState(false);
  const [uploadInFlight, setUploadInFlight] = useState(false);
  const [modeRestored, setModeRestored] = useState(false);
  const [sourceScanEnabled, setSourceScanEnabled] = useState(true);
  // '' = use the workspace's Previous Term Matching setting.
  const [previousTermChoice, setPreviousTermChoice] = useState('');
  const [tenantExternalScanEnabled, setTenantExternalScanEnabled] = useState<boolean | null>(null);

  // Course / assignment picker (options are read from the database)
  type Course = { id: string; name: string; code?: string; assignment_count?: number };
  type RecommendedMode = {
    matched: boolean;
    mode_id: string | null;
    mode_name: string | null;
    engine_weights: Record<string, number>;
    top_engines: { key: string; weight: number }[];
    reason: string;
  };
  type Assignment = {
    id: string;
    name: string;
    assignment_type?: string;
    recommended_mode?: RecommendedMode | null;
  };
  const [courses, setCourses] = useState<Course[]>([]);
  const [coursesLoading, setCoursesLoading] = useState(true);
  const [coursesError, setCoursesError] = useState(false);
  const [selectedCourseId, setSelectedCourseId] = useState('');
  const [assignments, setAssignments] = useState<Assignment[]>([]);
  const [assignmentsLoading, setAssignmentsLoading] = useState(false);
  const [selectedAssignmentId, setSelectedAssignmentId] = useState('');

  useEffect(() => () => {
    pollingRef.current = false;
    if (pollTimerRef.current) clearTimeout(pollTimerRef.current);
    uploadAbortRef.current?.abort();
  }, []);

  // Closing the tab while files are still being sent would silently drop the upload. Once the
  // server has created the job it keeps running, so the warning only covers the upload itself.
  useEffect(() => {
    if (!uploadInFlight) return;
    const handler = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', handler);
    return () => window.removeEventListener('beforeunload', handler);
  }, [uploadInFlight]);

  // Fallback crawl for the window between "Analyze" and the first server-side
  // progress payload: real stage/percent values take over as soon as the job
  // status poll reports them.
  useEffect(() => {
    if (!uploading) {
      setProgress(0);
      return;
    }
    setProgress(0.03);
    const timer = window.setInterval(() => {
      setProgress((current) => Math.min(0.1, current + 0.015));
    }, 400);
    return () => window.clearInterval(timer);
  }, [uploading]);

  // Fetch tenant-level external source scan setting + source count for visibility
  const [configuredSourceCount, setConfiguredSourceCount] = useState(0);

  useEffect(() => {
    const fetchSettings = async () => {
      try {
        const res = await apiClient.get('/api/settings');
        const enabled = Boolean(res.data?.source_scan_enabled);
        const sites = res.data?.source_scan_sites || [];
        setTenantExternalScanEnabled(enabled);
        setConfiguredSourceCount(Array.isArray(sites) ? sites.length : 0);
      } catch {
        // Unknown, not "disabled": a failed request used to switch the option off and tell the
        // user an administrator had disabled it.
        setTenantExternalScanEnabled(null);
        setConfiguredSourceCount(0);
      }
    };
    if (user) {
      fetchSettings();
    }
  }, [user]);

  const stopPolling = useCallback(() => {
    pollingRef.current = false;
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  // A chained timeout instead of setInterval: requests can no longer overlap when one is slow,
  // and a single dropped request no longer ends the status updates.
  const startPolling = useCallback((jobId: string) => {
    stopPolling();
    pollingRef.current = true;
    let failures = 0;

    const tick = async () => {
      if (!pollingRef.current) return;
      try {
        const s = await apiClient.get(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (!pollingRef.current) return;
        failures = 0;

        const reported = s.data?.progress as UploadJobProgress | undefined;
        if (reported) {
          setJobProgress(reported);
          const entry = describeProgress(reported);
          setActivity((previous) =>
            previous[0] === entry ? previous : [entry, ...previous].slice(0, 6),
          );
        }
        if (s.data?.status === 'completed') {
          stopPolling();
          router.push(`/results/${encodeURIComponent(jobId)}`);
          return;
        }
        if (s.data?.status === 'failed') {
          stopPolling();
          setUploading(false);
          // The backend's failure text is not shown; the job id lets support find the details.
          setError(`The analysis could not be completed. Check the files and try again. (Reference: ${jobId})`);
          return;
        }
      } catch (e) {
        if (!pollingRef.current) return;
        failures += 1;
        if (failures >= MAX_POLL_FAILURES) {
          stopPolling();
          setUploading(false);
          setError(
            `${describeApiError(e, 'Could not load the analysis status.')} The analysis may still be running; check History.`,
          );
          return;
        }
      }
      pollTimerRef.current = setTimeout(tick, POLL_INTERVAL_MS);
    };

    pollTimerRef.current = setTimeout(tick, POLL_INTERVAL_MS);
  }, [router, stopPolling]);

  const zipFile = useMemo(() => {
    if (files.length !== 1) return null;
    return files[0].name.toLowerCase().endsWith('.zip') ? files[0] : null;
  }, [files]);

  const selectedFiles = useMemo(() => (zipFile ? [] : files), [files, zipFile]);
  const inferredComparisonScope = useMemo(() => {
    if (zipFile || files.length > 2) {
      return {
        label: 'Class-wide comparison',
        detail: 'IntegrityDesk will rank suspicious pairs across the uploaded submissions.',
      };
    }
    if (files.length === 2) {
      return {
        label: 'Pairwise comparison',
        detail: 'IntegrityDesk will compare the two selected submissions directly.',
      };
    }
    return {
      label: 'Awaiting submissions',
      detail: 'Upload two files, multiple files, or one ZIP to start plagiarism review.',
    };
  }, [files.length, zipFile]);
  const selectedAssignmentMode = useMemo(() => assignmentModes.find((m) => m.id === selectedAssignmentModeId), [assignmentModes, selectedAssignmentModeId]);
  const hasMixedZipSelection = useMemo(() => files.length > 1 && files.some((f) => f.name.toLowerCase().endsWith('.zip')), [files]);
  const submissionScope = zipFile ? '1 archive' : `${files.length} submissions`;
  // Live progress reported by the backend while the job runs; `progress` is the
  // local fallback animation used before the first poll response.
  const displayProgress = jobProgress ? jobProgress.percent : progress;
  const progressPlan = jobProgress?.plan?.length ? jobProgress.plan : FALLBACK_PROGRESS_STAGES;
  const reportedStageIndex = jobProgress
    ? progressPlan.findIndex((stage) => stage.stage === jobProgress.stage)
    : -1;
  // `completed`/`failed` are not part of the plan: treat them as "every
  // reported stage finished" so the checklist never flips back to all-pending.
  // Before the first poll response, `queued` is the stage in flight.
  const activeStageIndex = jobProgress
    ? (reportedStageIndex === -1 ? progressPlan.length : reportedStageIndex)
    : 0;
  const currentWork = jobProgress
    ? (jobProgress.current_pair
      ? `${jobProgress.current_pair.file_a} ↔ ${jobProgress.current_pair.file_b}`
      : jobProgress.detail)
    : 'Uploading files to the analysis queue…';
  const progressFooter = jobProgress?.total_units
    ? `${submissionScope} · ${jobProgress.completed_units ?? 0} of ${jobProgress.total_units} ${jobProgress.unit || 'units'} complete`
    : submissionScope;
  // Don't allow a run before the workspace defaults (threshold, modes) have loaded; clicking
  // early used to submit the hard-coded fallback threshold and no engine weights.
  const canRunCheck = useMemo(() => {
    if (uploading || hasMixedZipSelection || thresholdLoading || modesLoading) return false;
    // IntegrityDesk is always used, so we just need files
    return zipFile ? true : files.length >= 2;
  }, [files.length, hasMixedZipSelection, uploading, zipFile, thresholdLoading, modesLoading]);

  const progressPct = Math.max(0, Math.min(100, Math.round(displayProgress * 100)));
  const weightTotal = Object.values(engineWeights).reduce((sum, v) => sum + v, 0);
  // When the workspace has external scanning off, the per-run option is off too. The checkbox
  // used to show "checked" (and the run sent `true`) while disabled.
  const effectiveSourceScan = tenantExternalScanEnabled === false ? false : sourceScanEnabled;

  const uploadFormStorageKey = useMemo(
    () => `${UPLOAD_FORM_STORAGE_KEY}:${user?.tenant_id || 'no-tenant'}:${user?.id || 'guest'}`,
    [user?.id, user?.tenant_id],
  );

  // Normalize weights to sum to 1.0
  const normalizeWeights = useCallback((weights: Record<string, number>) => {
    const total = Object.values(weights).reduce((sum, v) => sum + v, 0);
    if (total === 0) return weights;
    const normalized: Record<string, number> = {};
    for (const [k, v] of Object.entries(weights)) {
      normalized[k] = Math.round((v / total) * 10000) / 10000;
    }
    return normalized;
  }, []);

  useEffect(() => {
    let active = true;
    apiClient.get('/api/upload-settings').then((res) => {
      if (!active) return;
      const t = Number(res.data?.default_threshold);
      setThreshold(Number.isFinite(t) ? t : 0.5);
      const keys = Array.isArray(res.data?.active_engine_keys) ? res.data.active_engine_keys : [];
      const mp = res.data?.assignment_modes;
      setActiveEngines(keys.length > 0 ? keys : UPLOAD_ENGINE_OPTIONS.map((e) => e.key));
      setAssignmentModes(Array.isArray(mp?.modes) ? mp.modes : []);
      const learned = res.data?.learned_scoring;
      setLearnedSignals(learned?.active && Array.isArray(learned.signals) ? learned.signals.map(String) : []);
      setLearnedInfluence(
        learned?.active && Array.isArray(learned.influence)
          ? (learned.influence as Partial<LearnedInfluence>[])
            .filter((item) => item && typeof item.key === 'string' && Number.isFinite(Number(item.weight)))
            .map((item) => ({ key: String(item.key), label: String(item.label || item.key), weight: Number(item.weight) }))
          : [],
      );
      if (typeof mp?.default_mode_id === 'string') setSelectedAssignmentModeId((c) => c || mp.default_mode_id);
    }).catch(() => {
      if (active) { setThreshold(0.5); setActiveEngines(UPLOAD_ENGINE_OPTIONS.map((e) => e.key)); setAssignmentModes([]); }
    }).finally(() => { if (active) { setThresholdLoading(false); setModesLoading(false); } });
    return () => { active = false; };
  }, []);

  // Initialize engine weights from selected assignment mode
  useEffect(() => {
    const mode = assignmentModes.find((m) => m.id === selectedAssignmentModeId);
    setWeightsTouched(false);
    if (mode?.weights && Object.keys(mode.weights).length > 0) {
      setEngineWeights(normalizeWeights(mode.weights));
    } else if (selectedAssignmentModeId !== 'auto_detect') {
      // Default: equal weights for active engines
      const defaultWeights: Record<string, number> = {};
      activeEngines.forEach((k) => { defaultWeights[k] = 1 / activeEngines.length; });
      setEngineWeights(defaultWeights);
    } else {
      // Auto Detect chooses weights per submission. The previous mode's weights used to stay
      // behind and were sent along with "auto_detect".
      setEngineWeights({});
    }
  }, [selectedAssignmentModeId, assignmentModes, activeEngines, normalizeWeights]);

  useEffect(() => {
    if (authLoading) return;
    const raw = safeStorage.get(uploadFormStorageKey);
    if (raw) {
      try {
        const p = JSON.parse(raw);
        if (typeof p.assignment_mode === 'string') setSelectedAssignmentModeId(p.assignment_mode);
      } catch {
        /* ignore a corrupt saved value */
      }
    }
    setModeRestored(true);
  }, [authLoading, uploadFormStorageKey]);

  // Wait until the saved value has been read, or the default would overwrite it on first render.
  useEffect(() => {
    if (authLoading || !modeRestored) return;
    safeStorage.set(uploadFormStorageKey, JSON.stringify({
      assignment_mode: selectedAssignmentModeId,
    }));
  }, [authLoading, modeRestored, selectedAssignmentModeId, uploadFormStorageKey]);

  // Fetch courses from the database once the session is known
  const fetchCourses = useCallback(async () => {
    setCoursesLoading(true);
    setCoursesError(false);
    try {
      const res = await apiClient.get('/api/courses');
      const list = Array.isArray(res.data?.courses) ? res.data.courses : (Array.isArray(res.data) ? res.data : []);
      setCourses(list);
    } catch {
      setCourses([]);
      setCoursesError(true);
    } finally {
      setCoursesLoading(false);
    }
  }, []);

  useEffect(() => {
    // Wait for the session check so we never flash an empty list at sign-in.
    if (authLoading) return;
    if (!user) { setCourses([]); setCoursesLoading(false); return; }
    fetchCourses();
  }, [authLoading, user, fetchCourses]);

  // Fetch the selected course's assignments from the database. The request is cancelled when
  // the course changes, so a slow answer for the previous course can't fill the list.
  useEffect(() => {
    if (!selectedCourseId) { setAssignments([]); setSelectedAssignmentId(''); return; }
    const controller = new AbortController();
    setAssignmentsLoading(true);
    setSelectedAssignmentId('');
    apiClient.get('/api/assignments', { params: { course_id: selectedCourseId }, signal: controller.signal })
      .then((res) => {
        const list = Array.isArray(res.data?.assignments) ? res.data.assignments : (Array.isArray(res.data) ? res.data : []);
        setAssignments(list);
      })
      .catch(() => { if (!controller.signal.aborted) setAssignments([]); })
      .finally(() => { if (!controller.signal.aborted) setAssignmentsLoading(false); });
    return () => controller.abort();
  }, [selectedCourseId]);

  // Recommendation for the chosen assignment, derived server-side from its
  // stored assignment_type. Null until a course + assignment are picked, and
  // also null when the stored type has no engine-weight-backed mode.
  const selectedAssignment = useMemo(
    () => assignments.find((a) => a.id === selectedAssignmentId) ?? null,
    [assignments, selectedAssignmentId],
  );
  const recommendedMode = selectedAssignment?.recommended_mode ?? null;

  // Apply the recommendation so the scan actually uses it rather than merely
  // displaying it. Guarded per-assignment so re-renders do not fight the
  // professor's own choice made afterwards in Advanced detection settings.
  const appliedRecommendationRef = useRef<string | null>(null);
  useEffect(() => {
    if (!recommendedMode?.matched || !recommendedMode.mode_id) return;
    if (appliedRecommendationRef.current === selectedAssignmentId) return;
    setSelectedAssignmentModeId(recommendedMode.mode_id);
    appliedRecommendationRef.current = selectedAssignmentId;
  }, [recommendedMode, selectedAssignmentId]);

  // Adds files to the list (it used to replace it, so "Add more" threw the earlier files away),
  // skipping duplicates and anything that isn't a supported type.
  const acceptFiles = useCallback((incoming: File[], target: 'main' | 'starter') => {
    if (incoming.length === 0) return;
    const accepted = incoming.filter((f) => ALLOWED_EXTENSIONS.includes(fileExtension(f.name)));
    const rejected = incoming.filter((f) => !ALLOWED_EXTENSIONS.includes(fileExtension(f.name)));
    if (accepted.length > 0) {
      const setter = target === 'main' ? setFiles : setStarterFiles;
      setter((current) => mergeFiles(current, accepted));
    }
    setError(rejected.length > 0 ? describeSkipped(rejected) : '');
  }, []);

  const handleDrop = useCallback((e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    dragDepth.current = 0;
    setIsDragOver(false);
    acceptFiles(Array.from(e.dataTransfer.files), 'main');
  }, [acceptFiles]);

  const handleStarterDrop = useCallback((e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    starterDragDepth.current = 0;
    setIsStarterDragOver(false);
    acceptFiles(Array.from(e.dataTransfer.files), 'starter');
  }, [acceptFiles]);

  const handleSubmit = async () => {
    if (uploading) return;
    setError('');
    setNotice('');
    if (hasMixedZipSelection) { setError('Upload either one ZIP archive or multiple files, not both.'); return; }
    if (!zipFile && files.length < 2) { setError('Select at least 2 submission files.'); return; }

    // Auto Detect picks weights per submission, so custom weights are only sent when the user
    // set them. A non-auto mode with every weight at zero used to be sent anyway.
    const sendWeights = selectedAssignmentModeId !== 'auto_detect' || weightsTouched;
    if (sendWeights && weightTotal <= 0) {
      setError('Give at least one similarity engine a weight above 0, or choose Auto Detect.');
      return;
    }

    const controller = new AbortController();
    uploadAbortRef.current = controller;
    jobIdRef.current = null;
    setUploading(true);
    setUploadInFlight(true);
    setProgress(0.03);
    setJobProgress(null);
    setActivity([]);

    const fd = new FormData();
    if (zipFile) fd.append('file', zipFile); else files.forEach((f) => fd.append('files', f));
    starterFiles.forEach((f) => fd.append('starter_files', f));
    const chosenCourse = courses.find((c) => c.id === selectedCourseId);
    const chosenAssignment = assignments.find((a) => a.id === selectedAssignmentId);
    // A guest run files itself under a demo label instead of a course it has
    // no access to; signed-in reviews keep the chosen course/assignment, or
    // "Unassigned" when the optional picker was skipped.
    fd.append(
      'course_name',
      chosenCourse?.name ?? (isGuest ? GUEST_COURSE_LABEL : UNTAGGED_LABEL),
    );
    fd.append(
      'assignment_name',
      chosenAssignment?.name ?? (isGuest ? GUEST_ASSIGNMENT_LABEL : UNTAGGED_LABEL),
    );
    if (chosenAssignment) fd.append('assignment_id', chosenAssignment.id);
    fd.append('assignment_mode', selectedAssignmentModeId);
    fd.append('threshold', String(threshold));
    fd.append('engine_weights', sendWeights ? JSON.stringify(normalizeWeights(engineWeights)) : '{}');
    fd.append('source_scan_enabled', String(effectiveSourceScan));
    if (previousTermChoice) fd.append('previous_term_matching', previousTermChoice);
    try {
      const url = zipFile ? '/api/upload-zip' : '/api/upload';
      // No manual Content-Type: the browser has to add the multipart boundary itself.
      const res = await apiClient.post(url, fd, {
        signal: controller.signal,
        onUploadProgress: (event) => {
          if (event.total) setProgress(0.03 + 0.07 * Math.min(1, event.loaded / event.total));
        },
      });
      setUploadInFlight(false);
      const jobId = res.data?.job_id;
      if (!jobId) { setUploading(false); setError('Upload completed but no job ID returned.'); return; }
      jobIdRef.current = jobId;
      if (res.data?.status === 'completed') { router.push(`/results/${encodeURIComponent(jobId)}`); return; }
      startPolling(jobId);
    } catch (err) {
      setUploadInFlight(false);
      if (controller.signal.aborted) return;
      setUploading(false);
      setError(describeApiError(err, 'Upload failed. Please try again.'));
    }
  };

  const handleCancel = () => {
    const hadJob = jobIdRef.current !== null;
    uploadAbortRef.current?.abort();
    stopPolling();
    setUploadInFlight(false);
    setUploading(false);
    setJobProgress(null);
    setActivity([]);
    setNotice(
      hadJob
        ? 'Stopped watching this analysis. It keeps running in the background and will appear in History when it finishes.'
        : 'Upload cancelled.',
    );
  };

  // Raw slider values are kept as the user sets them; they are only normalized when the run is
  // submitted. Normalizing on every change made the thumb jump away from the pointer.
  const updateEngineWeight = useCallback((engineKey: string, value: number) => {
    setWeightsTouched(true);
    setEngineWeights((prev) => ({ ...prev, [engineKey]: Math.min(1, Math.max(0, value)) }));
  }, []);

  return (
    <DashboardLayout>
      <div className="theme-page-container space-y-6">

          <PageHeader
            eyebrow="Upload"
            eyebrowStyle="badge"
            title="Plagiarism Checker"
            description="Upload files and IntegrityDesk compares them using similarity engines + AI detection. When enabled in Settings, it also scans admin-configured GitHub repos and public websites for copied code."
            action={
              <div className="flex flex-wrap items-center gap-2">
                {/* Small external scan status pill next to Analyze button */}
                {tenantExternalScanEnabled !== null && (
                  <div className={`hidden md:inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-semibold ${tenantExternalScanEnabled
                    ? 'border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-500/20 dark:bg-emerald-500/10 dark:text-emerald-300'
                    : 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-500/20 dark:bg-amber-500/10 dark:text-amber-300'
                    }`}>
                    <span className={`h-1.5 w-1.5 rounded-full ${tenantExternalScanEnabled ? 'bg-emerald-500' : 'bg-amber-500'}`} aria-hidden="true" />
                    External: {tenantExternalScanEnabled ? 'On' : 'Off'}
                  </div>
                )}

                <button
                  onClick={handleSubmit}
                  disabled={!canRunCheck}
                  className="inline-flex h-10 items-center gap-2 rounded-xl bg-blue-600 px-4 text-sm font-semibold text-white shadow-sm transition hover:bg-blue-700 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-blue-500/50 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  {uploading
                    ? <><Loader2 size={16} className="animate-spin" aria-hidden="true" />Analyzing…</>
                    : <><Zap size={16} aria-hidden="true" />Analyze<ArrowRight size={15} className="opacity-70" aria-hidden="true" /></>}
                </button>
              </div>
            }
          />

          {uploading && (
            <section className="rounded-2xl border border-blue-200 bg-blue-50 p-5 dark:border-blue-500/20 dark:bg-blue-500/10">
              <p role="status" className="sr-only">
                {jobProgress?.label ?? 'Uploading files to the analysis queue'}
              </p>
              <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 text-sm font-semibold text-blue-950 dark:text-blue-100">
                    <Loader2 size={16} className="animate-spin shrink-0" />
                    <span className="truncate">
                      {jobProgress?.label ?? `Analyzing ${zipFile ? 'submissions from archive' : `${files.length} submissions`}...`}
                    </span>
                    {jobProgress?.stage === 'comparing_submissions' && jobProgress.total_units ? (
                      <span className="rounded-full bg-blue-600/10 px-2 py-0.5 text-[11px] font-semibold text-blue-700 dark:bg-blue-500/20 dark:text-blue-300">
                        pair {jobProgress.completed_units ?? 0} of {jobProgress.total_units}
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-1.5 flex items-center gap-2 text-xs text-blue-800 dark:text-blue-300">
                    <FileCode size={12} className="shrink-0 text-blue-500 dark:text-blue-400" aria-hidden="true" />
                    <span className="truncate">{currentWork}</span>
                  </div>
                  <div
                    role="progressbar"
                    aria-label="Analysis progress"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={progressPct}
                    className="mt-3 h-3 overflow-hidden rounded-full bg-white shadow-inner dark:bg-slate-800"
                  >
                    <div className="h-full rounded-full bg-blue-600 shadow-sm transition-all duration-500" style={{ width: `${progressPct}%` }} />
                  </div>
                  <div className="mt-2 flex items-center justify-between gap-3">
                    <span className="truncate text-[11px] text-blue-700/80 dark:text-blue-300/80">{progressFooter}</span>
                    <span className="text-xs font-medium text-blue-700 dark:text-blue-300">{progressPct}%</span>
                  </div>
                </div>
                <div className="grid gap-2 text-sm text-blue-800 dark:text-blue-300 sm:grid-cols-2">
                  {progressPlan.map((task, index) => (
                    <div key={task.stage} className="flex items-center gap-2">
                      <span className="flex h-4 w-4 shrink-0 items-center justify-center">
                        {index < activeStageIndex ? (
                          <Check size={14} className="text-blue-700 dark:text-blue-300" aria-hidden="true" />
                        ) : index === activeStageIndex ? (
                          <Loader2 size={13} className="animate-spin text-blue-700 dark:text-blue-300" aria-hidden="true" />
                        ) : (
                          <span className="h-2 w-2 rounded-full bg-blue-300 dark:bg-blue-500/50" />
                        )}
                      </span>
                      <span className={index === activeStageIndex ? 'font-semibold text-blue-950 dark:text-blue-100' : index < activeStageIndex ? 'text-blue-700 dark:text-blue-300' : 'text-blue-500/70 dark:text-blue-400/70'}>
                        {task.label}
                      </span>
                    </div>
                  ))}
                </div>
              </div>

              {activity.length > 0 && (
                <div className="mt-4 rounded-xl border border-blue-100 bg-white/70 px-3 py-2.5 dark:border-blue-500/20 dark:bg-slate-900/60">
                  <div className="flex items-center gap-1.5 text-[11px] font-semibold uppercase tracking-wide text-blue-700 dark:text-blue-300">
                    <Clock3 size={12} aria-hidden="true" /> Live activity
                  </div>
                  <ul className="mt-2 space-y-1">
                    {activity.map((line, index) => (
                      <li key={`${index}-${line}`} className="truncate font-mono text-[11px] text-blue-900/80 dark:text-blue-200/80">
                        {line}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              <div className="mt-4 flex justify-end">
                <button
                  type="button"
                  onClick={handleCancel}
                  className="inline-flex h-10 items-center rounded-xl border border-slate-200 bg-white px-3 text-sm font-semibold text-slate-700 transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                >
                  Cancel
                </button>
              </div>
            </section>
          )}

          {inferredComparisonScope && (
            <section className="rounded-2xl border border-blue-200 bg-blue-50 px-5 py-4 dark:border-blue-500/20 dark:bg-blue-500/10">
              <div className="flex items-start gap-3">
                <SearchCheck size={16} className="mt-0.5 shrink-0 text-blue-600 dark:text-blue-300" aria-hidden="true" />
                <div>
                  <div className="text-sm font-semibold text-blue-950 dark:text-blue-100">{inferredComparisonScope.label}</div>
                  <p className="mt-1 text-sm leading-6 text-blue-800 dark:text-blue-300">{inferredComparisonScope.detail}</p>
                </div>
              </div>
            </section>
          )}

          {/* Only show this when tenant-level is disabled AND user hasn't overridden for this submission */}
          {tenantExternalScanEnabled === false && (
            <div className="rounded-2xl border border-amber-200 bg-amber-50 px-5 py-3.5 dark:border-amber-500/20 dark:bg-amber-500/10">
              <div className="flex items-center gap-3 text-sm">
                <AlertCircle size={16} className="shrink-0 text-amber-600 dark:text-amber-300" aria-hidden="true" />
                <div className="flex-1 text-amber-900 dark:text-amber-200">
                  External source scanning (GitHub + web) is disabled at the tenant level.
                  <Link href="/settings" className="ml-1.5 text-amber-700 underline hover:text-amber-800 dark:text-amber-300 dark:hover:text-amber-200">Enable it in Settings</Link>
                </div>
              </div>
            </div>
          )}

          {/* Course & Assignment Picker — omitted for the guest demo, which
              has no workspace to file a run under (and no Courses page to
              create one on). */}
          {!isGuest && (
            <div className="rounded-[24px] border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-950">
              <div className="mb-4 flex items-center gap-2">
                <BookOpen size={15} className="text-slate-500" aria-hidden="true" />
                <span className="text-sm font-semibold text-slate-900 dark:text-white">Course & Assignment</span>
                <span className="ml-auto rounded-full bg-blue-600/10 px-2 py-0.5 text-[11px] font-semibold text-blue-700 dark:bg-blue-500/15 dark:text-blue-300">
                  Optional
                </span>
              </div>
              <div className="grid gap-3 sm:grid-cols-2">
                {/* Course select — options are read from the database */}
                <div className="flex flex-col">
                  <label htmlFor="upload-course" className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300">Course</label>
                  <select
                    id="upload-course"
                    value={selectedCourseId}
                    onChange={(e) => { setSelectedCourseId(e.target.value); setSelectedAssignmentId(''); }}
                    disabled={coursesLoading}
                    className="h-10 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed dark:border-slate-800 dark:bg-slate-900 dark:text-white"
                  >
                    <option value="">
                      {coursesLoading
                        ? 'Loading courses…'
                        : coursesError
                          ? 'Courses unavailable'
                          : courses.length > 0
                            ? 'Select course…'
                            : user ? 'No courses yet' : 'Sign in to see courses'}
                    </option>
                    {courses.map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.code ? `${c.code} – ` : ''}{c.name}
                        {typeof c.assignment_count === 'number' ? ` (${c.assignment_count} assignment${c.assignment_count === 1 ? '' : 's'})` : ''}
                      </option>
                    ))}
                  </select>
                  {coursesError && (
                    <button type="button" onClick={() => { fetchCourses(); }} className="text-left text-xs text-blue-600 hover:underline">
                      Couldn&apos;t load courses — retry
                    </button>
                  )}
                  {!coursesLoading && !coursesError && courses.length === 0 && (
                    <span className="text-xs text-slate-500 dark:text-slate-400">
                      {user ? 'Create a course on the Courses page first.' : 'Sign in to load your courses.'}
                    </span>
                  )}
                </div>

                {/* Assignment select — filled from the selected course */}
                <div className="flex flex-col">
                  <label htmlFor="upload-assignment" className="mb-1.5 block text-sm font-medium text-slate-700 dark:text-slate-300">Assignment</label>
                  <select
                    id="upload-assignment"
                    value={selectedAssignmentId}
                    onChange={(e) => setSelectedAssignmentId(e.target.value)}
                    disabled={!selectedCourseId || assignmentsLoading}
                    className="h-10 w-full rounded-xl border border-slate-200 bg-white px-3 text-sm text-slate-900 outline-none transition focus:border-blue-500 focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed dark:border-slate-800 dark:bg-slate-900 dark:text-white"
                  >
                    <option value="">
                      {!selectedCourseId
                        ? 'Choose a course first…'
                        : assignmentsLoading
                          ? 'Loading assignments…'
                          : assignments.length > 0
                            ? 'Select assignment…'
                            : 'No assignments yet'}
                    </option>
                    {assignments.map((a) => (
                      <option key={a.id} value={a.id}>{a.name}</option>
                    ))}
                  </select>
                </div>
              </div>

              {/* Recommended scan engine — appears once a course and assignment are
                  chosen, so the professor can confirm the detection strategy
                  before uploading rather than after. */}
              {recommendedMode?.matched && recommendedMode.mode_id && (
                <div className="mt-4 rounded-2xl border border-blue-200 bg-blue-50 px-4 py-3 dark:border-blue-500/20 dark:bg-blue-500/10">
                  <div className="flex flex-wrap items-start gap-3">
                    <SearchCheck size={15} className="mt-0.5 shrink-0 text-blue-600" />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span className="text-sm font-semibold text-slate-900 dark:text-white">
                          Recommended scan engine
                        </span>
                        <span className="rounded-md bg-blue-600 px-1.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-white">
                          {recommendedMode.mode_name}
                        </span>
                      </div>
                      <p className="mt-1 text-xs leading-5 text-slate-600 dark:text-blue-200">
                        {selectedAssignment?.name} is stored as{' '}
                        <span className="font-medium">
                          {selectedAssignment?.assignment_type?.replace(/_/g, ' ') ?? 'programming'}
                        </span>
                        , so this detection strategy and its engine weighting were selected
                        automatically.
                      </p>
                      {recommendedMode.top_engines.length > 0 && (
                        <div className="mt-2 flex flex-wrap items-center gap-1.5">
                          <span className="text-[11px] font-semibold uppercase tracking-[0.14em] text-slate-500 dark:text-blue-300">
                            Key engines
                          </span>
                          {recommendedMode.top_engines.map((engine) => (
                            <span
                              key={engine.key}
                              className="rounded-md border border-blue-200 bg-white px-1.5 py-0.5 text-[11px] font-medium text-slate-700 dark:border-blue-500/20 dark:bg-slate-900 dark:text-blue-200"
                            >
                              {ENGINE_LABELS[engine.key] ?? engine.key}
                              <span className="ml-1 text-slate-400 dark:text-blue-300">
                                {Math.round(engine.weight * 100)}%
                              </span>
                            </span>
                          ))}
                        </div>
                      )}
                      <button
                        type="button"
                        onClick={() => {
                          const details = document.getElementById('advanced-detection');
                          if (details instanceof HTMLDetailsElement) details.open = true;
                        }}
                        className="theme-link mt-2 block text-xs font-medium"
                      >
                        Change engine weights
                      </button>
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}

          {/* Upload Cards */}
          <div className="grid gap-4 lg:grid-cols-2">
            {/* Upload Card */}
            <div className="relative overflow-hidden rounded-[24px] border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-950">
              <div
                onDrop={handleDrop}
                onDragEnter={() => { dragDepth.current += 1; setIsDragOver(true); }}
                onDragOver={(e) => { e.preventDefault(); }}
                onDragLeave={() => {
                  // dragleave also fires when the pointer crosses a child element, which made the
                  // highlight flicker; only clear it when the drag has really left the zone.
                  dragDepth.current = Math.max(0, dragDepth.current - 1);
                  if (dragDepth.current === 0) setIsDragOver(false);
                }}
                className="relative"
              >
                {/* Dot-grid bg — only visible in empty state */}
                {files.length === 0 && (
                  <div className="absolute inset-0 pointer-events-none dark:invisible" style={{ ...dotGrid, opacity: 0.5 }} />
                )}

                {/* Drag ring */}
                {isDragOver && (
                  <div className="absolute inset-0 z-10 pointer-events-none rounded-t-2xl bg-blue-50/60 ring-2 ring-inset ring-blue-500 dark:bg-blue-500/10" />
                )}

                {files.length === 0 ? (
                  /* ── Empty drop zone ── */
                  <div
                    className="relative flex cursor-pointer flex-col items-center justify-center px-5 py-16 text-center"
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <div
                      className={`mx-auto flex h-14 w-14 items-center justify-center rounded-3xl bg-slate-100 text-slate-500 shadow-sm transition-colors dark:bg-slate-900 dark:text-slate-400 ${isDragOver
                          ? 'bg-blue-100 text-blue-600 dark:bg-blue-500/20 dark:text-blue-300'
                          : ''}`}
                    >
                      <UploadIcon size={22} aria-hidden="true" />
                    </div>
                    <h3 className="mt-4 text-base font-semibold text-slate-900 dark:text-white">
                      {isDragOver ? 'Release to upload' : 'Drag files here'}
                    </h3>
                    <p className="mx-auto mt-2 max-w-md text-sm leading-6 text-slate-500 dark:text-slate-400">
                      Upload a ZIP archive, LMS export, repository bundle, or source files for this review.
                    </p>
                    <div className="mt-4 flex flex-wrap justify-center gap-3">
                      <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); fileInputRef.current?.click(); }}
                        className="inline-flex h-10 items-center gap-2 rounded-xl border border-slate-200 bg-white px-4 text-sm font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                      >
                        <FileUp size={14} aria-hidden="true" />Browse files
                      </button>
                    </div>
                    <p className="mt-4 text-xs text-slate-500 dark:text-slate-400">
                      .py · .java · .c · .cpp · .js · .ts · .go · .rs · .rb · .php · .cs · .kt · .swift · .zip
                    </p>
                  </div>
                ) : (
                  /* ── File list ── */
                  <div className="px-5 pt-5 pb-4">
                    <div className="flex items-center justify-between mb-3">
                      <div className="flex items-center gap-2.5">
                        {zipFile ? (
                          <>
                            <div className="flex h-5 w-5 items-center justify-center rounded-md bg-amber-100 dark:bg-amber-500/15">
                              <FolderArchive size={11} className="text-amber-600 dark:text-amber-300" aria-hidden="true" />
                            </div>
                            <span className="text-sm font-semibold text-slate-900 dark:text-white">ZIP Archive</span>
                          </>
                        ) : (
                          <>
                            <span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-blue-600 text-[11px] font-semibold text-white">
                              {selectedFiles.length}
                            </span>
                            <span className="text-sm font-semibold text-slate-700">
                              {selectedFiles.length} {selectedFiles.length === 1 ? 'file' : 'files'} selected
                            </span>
                            {files.length < 2 && (
                              <span className="text-[11px] font-semibold rounded-full px-2 py-0.5 bg-amber-100 text-amber-700">
                                Need 2+
                              </span>
                            )}
                          </>
                        )}
                      </div>
                      <div className="flex items-center gap-3">
                        <button type="button" onClick={() => fileInputRef.current?.click()} className="text-xs font-medium text-blue-600 hover:text-blue-700 transition-colors">
                          Add more
                        </button>
                        <button onClick={() => setFiles([])} className="text-xs text-slate-400 hover:text-red-500 transition-colors">
                          Clear all
                        </button>
                      </div>
                    </div>

                    <div className="grid gap-1.5 max-h-56 overflow-y-auto" style={{ scrollbarWidth: 'thin' }}>
                      {zipFile ? (
                        <div className="flex items-center gap-3 rounded-xl border border-amber-200 bg-amber-50 px-4 py-3.5 dark:border-amber-500/20 dark:bg-amber-500/10">
                          <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-amber-100 dark:bg-amber-500/15">
                            <FolderArchive size={15} className="text-amber-600 dark:text-amber-300" aria-hidden="true" />
                          </div>
                          <div className="min-w-0 flex-1">
                            <p className="truncate text-sm font-medium text-slate-900 dark:text-white">{zipFile.name}</p>
                            <p className="text-xs font-medium text-amber-700 dark:text-amber-300">{formatSize(zipFile.size)}</p>
                          </div>
                        </div>
                      ) : (
                        selectedFiles.map((f, i) => {
                          const c = getExtColor(f.name);
                          return (
                            <div
                              key={`${f.name}-${f.size}-${f.lastModified}-${i}`}
                              className="group/row flex items-center gap-3 rounded-xl border border-slate-100 bg-slate-50 px-3 py-2.5 transition-colors hover:border-slate-200 hover:bg-white dark:border-slate-800 dark:bg-slate-900/50 dark:hover:border-slate-700 dark:hover:bg-slate-900"
                            >
                              <div className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[11px] font-semibold ${c}`}>
                                {getExt(f.name)}
                              </div>
                              <span className="flex-1 truncate text-sm font-medium text-slate-900 dark:text-white">{f.name}</span>
                              <span className="mr-1 shrink-0 text-xs text-slate-500 dark:text-slate-400">{formatSize(f.size)}</span>
                              <button
                                onClick={(e) => { e.stopPropagation(); setFiles(files.filter((_, j) => j !== i)); }}
                                aria-label={`Remove ${f.name}`}
                                className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-slate-300 transition-colors hover:bg-red-50 hover:text-red-500 dark:text-slate-500 dark:hover:bg-red-500/10 dark:hover:text-red-400"
                              >
                                <X size={12} aria-hidden="true" />
                              </button>
                            </div>
                          );
                        })
                      )}
                    </div>
                  </div>
                )}
              </div>

              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".zip,.py,.java,.c,.cpp,.cc,.cxx,.h,.hh,.js,.ts,.go,.rs,.rb,.php,.cs,.kt,.swift"
                className="hidden"
                onChange={(e) => { acceptFiles(Array.from(e.target.files || []), 'main'); e.target.value = ''; }}
              />

              {error && (
                <div role="alert" className="flex items-start gap-3 rounded-2xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 dark:border-red-500/20 dark:bg-red-500/10 dark:text-red-300">
                  <AlertCircle size={16} className="mt-0.5 shrink-0 text-red-400" aria-hidden="true" />
                  <p className="flex-1">{error}</p>
                  <button onClick={() => setError('')} aria-label="Dismiss error" className="shrink-0 text-red-400 transition hover:text-red-600 dark:text-red-400/60 dark:hover:text-red-300"><X size={14} aria-hidden="true" /></button>
                </div>
              )}
              {notice && (
                <div role="status" className="flex items-start gap-3 rounded-2xl border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-700 dark:border-blue-500/20 dark:bg-blue-500/10 dark:text-blue-300">
                  <AlertCircle size={16} className="mt-0.5 shrink-0 text-blue-500 dark:text-blue-300" aria-hidden="true" />
                  <p className="flex-1">{notice}</p>
                  <button type="button" onClick={() => setNotice('')} aria-label="Dismiss message" className="shrink-0 text-blue-400 transition hover:text-blue-600 dark:text-blue-400/60 dark:hover:text-blue-300"><X size={14} aria-hidden="true" /></button>
                </div>
              )}
              {hasMixedZipSelection && (
                <div className="flex items-center gap-3 rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-700 dark:border-amber-500/20 dark:bg-amber-500/10 dark:text-amber-300">
                  <AlertCircle size={16} className="shrink-0 text-amber-500 dark:text-amber-300" aria-hidden="true" />
                  <p>Remove the ZIP or the other files. Do not mix both.</p>
                </div>
              )}
            </div>

            {/* Starter Code Upload */}
            <div className="relative overflow-hidden rounded-[24px] border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-950">
              <div
                onDrop={handleStarterDrop}
                onDragEnter={() => { starterDragDepth.current += 1; setIsStarterDragOver(true); }}
                onDragOver={(e) => { e.preventDefault(); }}
                onDragLeave={() => {
                  starterDragDepth.current = Math.max(0, starterDragDepth.current - 1);
                  if (starterDragDepth.current === 0) setIsStarterDragOver(false);
                }}
                className="relative"
              >
                {/* Dot-grid bg */}
                {starterFiles.length === 0 && (
                  <div className="absolute inset-0 pointer-events-none dark:invisible" style={{ ...dotGrid, opacity: 0.5 }} />
                )}

                {/* Drag ring */}
                {isStarterDragOver && (
                  <div className="absolute inset-0 z-10 pointer-events-none rounded-t-2xl bg-blue-50/60 ring-2 ring-inset ring-blue-500 dark:bg-blue-500/10" />
                )}

                {starterFiles.length === 0 ? (
                  /* Empty drop zone */
                  <div
                    className="relative flex cursor-pointer flex-col items-center justify-center px-5 py-16 text-center"
                    onClick={() => starterFileInputRef.current?.click()}
                  >
                    <div
                      className={`mx-auto flex h-14 w-14 items-center justify-center rounded-3xl bg-slate-100 text-slate-500 shadow-sm transition-colors dark:bg-slate-900 dark:text-slate-400 ${isStarterDragOver
                          ? 'bg-blue-100 text-blue-600 dark:bg-blue-500/20 dark:text-blue-300'
                          : ''}`}
                    >
                      <Layers3 size={22} aria-hidden="true" />
                    </div>
                    <h3 className="mt-4 text-base font-semibold text-slate-900 dark:text-white">
                      {isStarterDragOver ? 'Release to upload starter code' : 'Starter Code (Optional)'}
                    </h3>
                    <p className="mx-auto mt-2 max-w-md text-sm leading-6 text-slate-500 dark:text-slate-400">
                      Upload template files, boilerplate code, or reference implementations that should be ignored during comparison.
                    </p>
                    <div className="mt-4">
                      <button
                        type="button"
                        onClick={(e) => { e.stopPropagation(); starterFileInputRef.current?.click(); }}
                        className="inline-flex h-10 items-center gap-2 rounded-xl border border-slate-200 bg-white px-4 text-sm font-semibold text-slate-700 shadow-sm transition hover:bg-slate-50 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
                      >
                        <FileUp size={14} aria-hidden="true" />Browse files
                      </button>
                    </div>
                    <p className="mt-4 text-xs text-slate-500 dark:text-slate-400">
                      .py · .java · .c · .cpp · .js · .ts · .go · .rs · .rb · .php · .cs · .kt · .swift
                    </p>
                  </div>
                ) : (
                  /* File list */
                  <div className="px-5 pt-5 pb-4">
                    <div className="flex items-center justify-between mb-3">
                      <div className="flex items-center gap-2.5">
                        <span className="inline-flex h-5 w-5 items-center justify-center rounded-full bg-blue-600 text-[11px] font-semibold text-white">
                          {starterFiles.length}
                        </span>
                        <span className="text-sm font-semibold text-slate-900 dark:text-white">
                          Starter file{starterFiles.length === 1 ? '' : 's'} uploaded
                        </span>
                      </div>
                      <div className="flex items-center gap-3">
                        <button type="button" onClick={() => starterFileInputRef.current?.click()} className="text-xs font-medium text-blue-600 transition-colors hover:text-blue-700">
                          Add more
                        </button>
                        <button onClick={() => setStarterFiles([])} className="text-xs text-slate-400 hover:text-red-500 transition-colors">
                          Clear all
                        </button>
                      </div>
                    </div>

                    <div className="grid gap-1.5 max-h-48 overflow-y-auto" style={{ scrollbarWidth: 'thin' }}>
                      {starterFiles.map((f, i) => {
                        const c = getExtColor(f.name);
                        return (
                          <div
                            key={`${f.name}-${f.size}-${f.lastModified}-${i}`}
                            className="group/row flex items-center gap-3 rounded-xl border border-slate-100 bg-slate-50 px-3 py-2.5 transition-colors hover:border-slate-200 hover:bg-white dark:border-slate-800 dark:bg-slate-900/50 dark:hover:border-slate-700 dark:hover:bg-slate-900"
                          >
                            <div className={`flex h-8 w-8 shrink-0 items-center justify-center rounded-lg text-[11px] font-semibold ${c}`}>
                              {getExt(f.name)}
                            </div>
                            <span className="flex-1 truncate text-sm font-medium text-slate-900 dark:text-white">{f.name}</span>
                            <span className="mr-1 shrink-0 text-xs text-slate-500 dark:text-slate-400">{formatSize(f.size)}</span>
                            <button
                              onClick={(e) => { e.stopPropagation(); setStarterFiles(starterFiles.filter((_, j) => j !== i)); }}
                              aria-label={`Remove ${f.name}`}
                              className="flex h-6 w-6 shrink-0 items-center justify-center rounded-md text-slate-300 transition-colors hover:bg-red-50 hover:text-red-500 dark:text-slate-500 dark:hover:bg-red-500/10 dark:hover:text-red-400"
                            >
                              <X size={12} aria-hidden="true" />
                            </button>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}
              </div>

              <input
                ref={starterFileInputRef}
                type="file"
                multiple
                accept=".zip,.py,.java,.c,.cpp,.cc,.cxx,.h,.hh,.js,.ts,.go,.rs,.rb,.php,.cs,.kt,.swift"
                className="hidden"
                onChange={(e) => { acceptFiles(Array.from(e.target.files || []), 'starter'); e.target.value = ''; }}
              />

            </div>
          </div>

          {/* Config */}
          <details id="advanced-detection" className="rounded-[24px] border border-slate-200 bg-white p-5 shadow-sm dark:border-slate-800 dark:bg-slate-950">
            <summary className="cursor-pointer text-sm font-semibold text-slate-900 dark:text-white">
              Advanced detection settings
            </summary>
            <p className="mt-2 text-sm text-slate-500 dark:text-slate-400">
              {learnedSignals.length > 0
                ? 'Defaults are recommended for professors.'
                : 'Defaults are recommended for professors. Adjust engine weights for your specific assignment type.'}
            </p>

            {/* External Source Scan moved out of the main flow into advanced
                settings: it is a per-submission opt-in that most professors
                never change, so it should not compete with the primary
                upload/analysis controls. */}
            <div className="mt-4 rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3.5 dark:border-slate-800 dark:bg-slate-900/50">
              <label className="flex cursor-pointer items-start gap-3">
                <input
                  type="checkbox"
                  checked={effectiveSourceScan}
                  onChange={(e) => setSourceScanEnabled(e.target.checked)}
                  disabled={tenantExternalScanEnabled === false}
                  className="mt-1 h-4 w-4 rounded border-slate-300 text-blue-600 focus:ring-2 focus:ring-blue-500/20 disabled:cursor-not-allowed disabled:opacity-50 dark:border-slate-700 dark:text-blue-400"
                />
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-semibold text-slate-900 dark:text-white">
                    External Source Scan
                  </span>
                  <span className="mt-0.5 block text-xs leading-5 text-slate-500 dark:text-slate-400">
                    {tenantExternalScanEnabled === false
                      ? 'Disabled for this workspace. A tenant administrator can enable it in Settings → External Sources.'
                      : tenantExternalScanEnabled === true
                        ? `Check public sources for this submission (${configuredSourceCount} source${configuredSourceCount === 1 ? '' : 's'} configured).`
                        : 'Uses your workspace setting for external source scanning.'}
                  </span>
                </span>
              </label>
            </div>

            <div className="mt-3 rounded-2xl border border-slate-200 bg-slate-50 px-4 py-3.5 dark:border-slate-800 dark:bg-slate-900/50">
              <label htmlFor="previous-term-choice" className="block text-sm font-semibold text-slate-900 dark:text-white">
                Compare with earlier terms
              </label>
              <select
                id="previous-term-choice"
                value={previousTermChoice}
                onChange={(e) => setPreviousTermChoice(e.target.value)}
                className="mt-2 w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-900 dark:border-slate-700 dark:bg-slate-950 dark:text-white"
              >
                <option value="">Use my workspace setting</option>
                <option value="off">Off for this check</option>
                <option value="same_course_only">Earlier offerings of this course</option>
                <option value="all_historical_courses">All my earlier courses</option>
              </select>
              <span className="mt-1.5 block text-xs leading-5 text-slate-500 dark:text-slate-400">
                Checks each submission against stored submissions from earlier analyses of courses you can open. Earlier offerings need the same course code.
              </span>
            </div>

            <div className="mt-5 grid gap-4 lg:grid-cols-2">

              {/* Assignment Type - Left side */}
              <div className="rounded-2xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-950">
                <div className="p-5">
                  <div className="mb-4 flex items-center justify-between">
                    <div className="flex items-center gap-2.5">
                      <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-100 dark:bg-slate-800">
                        <Layers3 size={13} className="text-slate-500" aria-hidden="true" />
                      </div>
                      <span className="text-sm font-semibold text-slate-900 dark:text-white">Assignment Type</span>
                    </div>
                    {selectedAssignmentMode?.version && (
                      <span className="rounded-md bg-slate-100 px-2 py-0.5 text-[11px] font-semibold tracking-wider text-slate-500 dark:bg-slate-800 dark:text-slate-400">
                        v{selectedAssignmentMode.version}
                      </span>
                    )}
                  </div>

                  <div className="grid gap-3">
                    {ASSIGNMENT_TYPE_OPTIONS.map((option) => (
                      <button
                        key={option.id}
                        type="button"
                        onClick={() => setSelectedAssignmentModeId(option.id)}
                        aria-pressed={selectedAssignmentModeId === option.id}
                        className={`rounded-xl border p-4 text-left transition ${selectedAssignmentModeId === option.id
                          ? 'border-blue-300 bg-blue-50 ring-2 ring-blue-100 dark:border-blue-500/40 dark:bg-blue-500/10 dark:ring-blue-500/20'
                          : 'border-slate-200 bg-white hover:bg-slate-50 dark:border-slate-700 dark:bg-slate-900/50 dark:hover:bg-slate-800/50'
                          }`}
                      >
                        <div className="text-sm font-semibold text-slate-900 dark:text-white">{option.label}</div>
                        <div className={`mb-1 text-[11px] font-semibold uppercase tracking-[0.14em] ${selectedAssignmentModeId === option.id ? 'text-blue-600 dark:text-blue-400' : 'text-slate-500 dark:text-slate-400'}`}>{option.eyebrow}</div>
                        <div className="text-sm leading-6 text-slate-500 dark:text-slate-400">{option.description}</div>
                      </button>
                    ))}
                  </div>

                  {selectedAssignmentMode?.context && (
                    <p className="mt-2.5 text-xs leading-relaxed text-slate-500 dark:text-slate-400">{selectedAssignmentMode.context}</p>
                  )}
                  <p className="mt-2.5 text-xs leading-relaxed text-slate-500 dark:text-slate-400">
                    {learnedSignals.length > 0
                      ? 'The type labels this check in the committee report. Every type is currently checked the same way: the scoring model does not change with it.'
                      : 'The type labels this check in the committee report and sets the starting engine weights.'}
                  </p>

                  {selectedAssignmentMode?.warnings?.length ? (
                    <div className="mt-3 flex items-start gap-3 rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 dark:border-amber-500/20 dark:bg-amber-500/10">
                      <AlertCircle size={16} className="mt-0.5 shrink-0 text-amber-500 dark:text-amber-300" aria-hidden="true" />
                      <p className="text-xs leading-relaxed text-amber-800 dark:text-amber-200">{selectedAssignmentMode.warnings[0]}</p>
                    </div>
                  ) : null}

                </div>
              </div>

              {/* Similarity Engine Weights - Right side */}
              <div className="rounded-2xl border border-slate-200 bg-white shadow-sm dark:border-slate-800 dark:bg-slate-950">
                <div className="p-5">
                  <div className="mb-4 flex items-center justify-between">
                    <div className="flex items-center gap-2.5">
                      <div className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-100 dark:bg-slate-800">
                        <SearchCheck size={13} className="text-slate-500" aria-hidden="true" />
                      </div>
                      <span className="text-sm font-semibold text-slate-900 dark:text-white">
                        {learnedSignals.length > 0 ? 'How the similarity score is built' : 'Similarity Engine Weights'}
                      </span>
                    </div>
                    {learnedSignals.length === 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        const mode = assignmentModes.find((m) => m.id === selectedAssignmentModeId);
                        if (mode?.weights) {
                          setEngineWeights(normalizeWeights(mode.weights));
                          setWeightsTouched(false);
                        }
                      }}
                      disabled={!selectedAssignmentMode?.weights}
                      className="text-xs font-medium text-slate-400 hover:text-blue-600 transition-colors disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:text-slate-400"
                    >
                      Reset to preset
                    </button>
                    )}
                  </div>

                  {learnedSignals.length > 0 ? (
                    <LearnedInfluencePanel signals={learnedSignals} influence={learnedInfluence} />
                  ) : (
                  <>
                  <div className="space-y-1.5">
                    {/* Only engines the workspace has active are listed (every engine used to show). */}
                    {UPLOAD_ENGINE_OPTIONS.filter((engine) => activeEngines.includes(engine.key)).map((engine) => {
                      const weight = engineWeights[engine.key] ?? 0;
                      const sliderValue = Math.round(weight * 100);
                      const share = weightTotal > 0 ? Math.round((weight / weightTotal) * 100) : 0;
                      return (
                        <div
                          key={engine.key}
                          className={`flex w-full items-center gap-3 rounded-xl border px-3.5 py-3 text-left transition-colors ${weight > 0
                              ? 'border-blue-200 bg-blue-50 dark:border-blue-500/30 dark:bg-blue-500/10'
                              : 'border-slate-100 bg-slate-50 dark:border-slate-800 dark:bg-slate-900/50'
                            }`}
                        >
                          <div aria-hidden="true" className={`flex h-4 w-4 shrink-0 items-center justify-center rounded border-2 ${weight > 0
                              ? 'border-blue-600 bg-blue-600 dark:border-blue-400 dark:bg-blue-400'
                              : 'border-slate-300 bg-white dark:border-slate-600 dark:bg-slate-900'
                            }`}
                          >
                          </div>
                          <p className={`flex-1 text-sm font-semibold ${weight > 0 ? 'text-blue-700 dark:text-blue-300' : 'text-slate-700 dark:text-slate-300'}`}>{engine.label}</p>
                          <div className="flex items-center gap-2 w-48">
                            <input
                              type="range"
                              min="0"
                              max="100"
                              step="1"
                              value={sliderValue}
                              onChange={(e) => updateEngineWeight(engine.key, Number(e.target.value) / 100)}
                              aria-label={`${engine.label} weight`}
                              aria-valuetext={`${share}% of the total`}
                              className="h-2 flex-1 cursor-pointer appearance-none rounded-lg bg-slate-200 accent-blue-600 disabled:cursor-not-allowed dark:bg-slate-700"
                            />
                            <span title="Share of the total weight" className="w-10 text-right font-mono text-xs text-slate-600 dark:text-slate-400">{share}%</span>
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  {(selectedAssignmentModeId !== 'auto_detect' || weightsTouched) && weightTotal <= 0 && (
                    <div className="mt-3 flex items-center gap-3 rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 dark:border-amber-500/20 dark:bg-amber-500/10">
                      <AlertCircle size={16} className="shrink-0 text-amber-500 dark:text-amber-300" aria-hidden="true" />
                      <p className="text-xs text-amber-700 dark:text-amber-200">All weights are zero. At least one engine must have weight &#62; 0.</p>
                    </div>
                  )}

                  <div className="mt-2 text-xs text-slate-500 dark:text-slate-400">
                    {selectedAssignmentModeId === 'auto_detect' && !weightsTouched
                      ? 'Auto Detect chooses engine weights for each submission. Moving a slider overrides that.'
                      : 'The percentage beside each slider is that engine’s share of the total weight; shares always add up to 100%.'}
                  </div>
                  </>
                  )}
                </div>
              </div>
            </div>
          </details>

          {/* Ready Banner: status only — the header holds the single Analyze CTA */}
          {canRunCheck && (
            <div className="flex items-center gap-3 rounded-2xl border border-blue-200 bg-blue-50 px-5 py-4 dark:border-blue-500/20 dark:bg-blue-500/10">
              <div className="flex h-8 w-8 items-center justify-center rounded-xl bg-blue-100 dark:bg-blue-500/20">
                <Zap size={14} className="text-blue-600 dark:text-blue-300" aria-hidden="true" />
              </div>
              <div>
                <p className="text-sm font-semibold text-blue-900 dark:text-blue-100">
                  {zipFile ? '1 archive' : `${selectedFiles.length} files`} ready to analyze
                </p>
                <p className="text-xs text-blue-600 dark:text-blue-400">
                  Auto profile · starter code removal · previous-term matching when available
                </p>
              </div>
            </div>
          )}

      </div>
    </DashboardLayout>
  );
}
