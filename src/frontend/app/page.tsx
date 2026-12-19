'use client';

import DashboardLayout from '@/components/DashboardLayout';
import { useAuth } from '@/components/AuthProvider';
import { Job, ReviewStatus, SimilarityResult } from '@/types/api';
import Link from 'next/link';
import type { ComponentType, ReactNode, SyntheticEvent } from 'react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { apiClient } from '@/lib/apiClient';
import {
  ArrowLeft,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  Bot,
  CheckCircle2,
  ClipboardCheck,
  GripVertical,
  LayoutGrid,
  EyeOff,
  ChevronRight,
  Download,
  FileSearch,
  FileText,
  Loader2,
  Plus,
  RotateCcw,
  Settings2,
  Shield,
  Upload,
  Users,
  X,
} from 'lucide-react';

const HOME_CARD_STORAGE_KEY = 'integritydesk-home-layout-v1';
const HOME_LAYOUT_TIP_STORAGE_KEY = 'integritydesk-home-layout-tip-v1';
const HOME_CARD_DEFAULT_ORDER = [
  'recent-checks',
  'review-workload',
  'report-center',
  'plagiarism-checker',
  'ai-detector',
  'settings',
];
const HOME_CARD_OPTIONAL_ORDER = ['compare-tools', 'benchmark-suite', 'admin-console'];
const REVIEW_STATUS_LABELS: Record<ReviewStatus, string> = {
  unreviewed: 'Unreviewed',
  needs_review: 'Needs Review',
  confirmed: 'Confirmed',
  dismissed: 'Dismissed',
  escalated: 'Escalated',
};

function isReviewStatus(value: unknown): value is ReviewStatus {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(REVIEW_STATUS_LABELS, value);
}

/** localStorage can throw (Safari private mode, quota, disabled storage); never let that crash the page. */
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
      // Storage unavailable or full; layout simply won't persist.
    }
  },
};

function sortJobsNewestFirst(list: Job[]): Job[] {
  const time = (job: Job) => {
    const t = Date.parse(job.created_at ?? '');
    return Number.isNaN(t) ? 0 : t;
  };
  return [...list].sort((a, b) => time(b) - time(a));
}

function formatTimestamp(value: string | null | undefined): string {
  if (!value) {
    return 'Awaiting upload';
  }

  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }

  return new Intl.DateTimeFormat('en-US', {
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  }).format(date);
}

/** Compact "3h ago" style label; the absolute timestamp stays in the title attribute. */
function formatRelativeTime(value: string | null | undefined): string {
  if (!value) {
    return 'Awaiting upload';
  }

  const date = new Date(value);
  if (Number.isNaN(date.getTime())) {
    return value;
  }

  const diffSeconds = Math.round((date.getTime() - Date.now()) / 1000);
  const abs = Math.abs(diffSeconds);
  const rtf = new Intl.RelativeTimeFormat('en', { numeric: 'auto' });

  if (abs < 60) return rtf.format(diffSeconds, 'second');

  const minutes = Math.round(diffSeconds / 60);
  if (Math.abs(minutes) < 60) return rtf.format(minutes, 'minute');

  const hours = Math.round(diffSeconds / 3600);
  if (Math.abs(hours) < 24) return rtf.format(hours, 'hour');

  const days = Math.round(diffSeconds / 86400);
  if (Math.abs(days) < 30) return rtf.format(days, 'day');
  return new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric' }).format(date);
}

function formatPercent(value: number): string {
  return `${Math.round((value || 0) * 100)}%`;
}

function getAssignmentTitle(job: Job): string {
  return job.assignment_name || job.course_name || 'Untitled assignment check';
}

function getReferenceLabel(job: Job): string {
  if (!job.course_name || job.course_name === job.assignment_name) {
    return '';
  }

  return job.course_name;
}

function getThreshold(job: Job | null | undefined): number {
  // Number(null) === 0 would flag every pair, so treat missing values as the default.
  if (job?.threshold === null || job?.threshold === undefined) {
    return 0.5;
  }
  const threshold = Number(job.threshold);
  return Number.isFinite(threshold) ? threshold : 0.5;
}

function getReviewStatus(job: Job | null | undefined): ReviewStatus {
  const status = job?.review_status;
  return isReviewStatus(status) ? status : 'unreviewed';
}

function formatReviewStatus(status: string | null | undefined): string {
  if (isReviewStatus(status)) {
    return REVIEW_STATUS_LABELS[status];
  }
  return REVIEW_STATUS_LABELS.unreviewed;
}

function getReviewTone(status: string | null | undefined): string {
  const toneMap: Record<ReviewStatus, string> = {
    unreviewed: 'border-slate-500/20 bg-slate-500/10 text-slate-600',
    needs_review: 'border-amber-500/20 bg-amber-500/10 text-amber-600',
    confirmed: 'border-red-500/20 bg-red-500/10 text-red-600',
    dismissed: 'border-emerald-500/20 bg-emerald-500/10 text-emerald-600',
    escalated: 'border-violet-500/20 bg-violet-500/10 text-violet-600',
  };

  if (isReviewStatus(status)) {
    return toneMap[status];
  }
  return toneMap.unreviewed;
}

function truncateText(value: string | null | undefined, max = 120): string {
  if (!value || value.length <= max) {
    return value || '';
  }

  return `${value.slice(0, max - 1)}…`;
}

function getFlaggedResults(job: Job | null | undefined): SimilarityResult[] {
  if (!job?.results?.length) {
    return [];
  }

  const threshold = getThreshold(job);
  return [...job.results]
    .filter((result) => result.score >= threshold)
    .sort((a, b) => b.score - a.score);
}

function getTopFeature(result: SimilarityResult | null | undefined): string {
  const topFeature = Object.entries(result?.features || {}).sort((a, b) => b[1] - a[1])[0];

  if (!topFeature) {
    return 'Open the result to compare the code side by side';
  }

  return `Strongest signal: ${topFeature[0].replace(/_/g, ' ')}`;
}

function pluralize(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? '' : 's'}`;
}

function getHomeCardStorageKey(userId: string | null | undefined): string {
  return `${HOME_CARD_STORAGE_KEY}:${userId || 'guest'}`;
}

function getHomeLayoutTipStorageKey(userId: string | null | undefined): string {
  return `${HOME_LAYOUT_TIP_STORAGE_KEY}:${userId || 'guest'}`;
}

function normalizeCardOrder(
  value: unknown,
  validIds: string[] = [...HOME_CARD_DEFAULT_ORDER, ...HOME_CARD_OPTIONAL_ORDER]
): string[] {
  const validIdSet = new Set(validIds);
  const preferredOrder = validIds;
  const seen = new Set<string>();
  const normalized: string[] = [];

  if (Array.isArray(value)) {
    value.forEach((id) => {
      if (typeof id === 'string' && validIdSet.has(id) && !seen.has(id)) {
        normalized.push(id);
        seen.add(id);
      }
    });
  }

  preferredOrder.forEach((id) => {
    if (!seen.has(id)) {
      normalized.push(id);
    }
  });

  return normalized;
}

function normalizeHiddenCards(
  value: unknown,
  validIds: string[] = [...HOME_CARD_DEFAULT_ORDER, ...HOME_CARD_OPTIONAL_ORDER]
): string[] {
  const validIdSet = new Set(validIds);
  const seen = new Set<string>();
  const normalized: string[] = [];

  if (!Array.isArray(value)) {
    return normalized;
  }

  value.forEach((id) => {
    if (typeof id === 'string' && validIdSet.has(id) && !seen.has(id)) {
      normalized.push(id);
      seen.add(id);
    }
  });

  return normalized;
}

export default function Home() {
  const { user, loading: authLoading } = useAuth();
  const [jobs, setJobs] = useState<Job[]>([]);
  const [loading, setLoading] = useState(true);
  const [cardOrder, setCardOrder] = useState<string[]>(HOME_CARD_DEFAULT_ORDER);
  const [hiddenCards, setHiddenCards] = useState<string[]>([]);
  const [editMode, setEditMode] = useState(false);
  const [activeCardId, setActiveCardId] = useState<string | null>(null);
  const [draggedCardId, setDraggedCardId] = useState<string | null>(null);
  const [layoutLoadedFor, setLayoutLoadedFor] = useState<string | null>(null);
  const [loadError, setLoadError] = useState(false);
  const [selectedReportId, setSelectedReportId] = useState<string | null>(null);
  const requestIdRef = useRef(0);
  const [showLayoutTip, setShowLayoutTip] = useState(false);
  const longPressTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const longPressTriggeredRef = useRef(false);
  const availableCardIds = user?.role === 'admin'
    ? [...HOME_CARD_DEFAULT_ORDER, ...HOME_CARD_OPTIONAL_ORDER]
    : [...HOME_CARD_DEFAULT_ORDER, 'compare-tools'];
  const optionalCardIds = availableCardIds.filter((id) => !HOME_CARD_DEFAULT_ORDER.includes(id));
  // Bug 10: layout only counts as "loaded" for the user whose storage key it was read from,
  // so a user switch can never write the previous user's layout under the new key.
  const layoutStorageKey = getHomeCardStorageKey(user?.id);
  const layoutLoaded = layoutLoadedFor === layoutStorageKey;

  const fetchJobs = useCallback(async () => {
    // Ignore out-of-order responses: only the newest request may update state.
    const requestId = ++requestIdRef.current;

    try {
      const res = await apiClient.get('/api/jobs');
      if (requestId !== requestIdRef.current) {
        return;
      }
      // AI authorship runs share /api/jobs but are not plagiarism checks: they became the
      // "latest check" with no pairs, counted as awaiting review, and opened the pair results page.
      const checks = (res.data.jobs || []).filter((job: Job) => job.job_type !== 'ai_detector');
      setJobs(sortJobsNewestFirst(checks));
      setLoadError(false);
    } catch {
      if (requestId !== requestIdRef.current) {
        return;
      }
      // Keep the last good data on screen; a failed refresh must not look like "no checks".
      setLoadError(true);
    } finally {
      if (requestId === requestIdRef.current) {
        setLoading(false);
      }
    }
  }, []);

  const hasActiveJobs = jobs.some((job) => ['pending', 'processing', 'analyzing'].includes(job.status));
  const pollIntervalMs = hasActiveJobs ? 8000 : 30000;

  useEffect(() => {
    if (authLoading) {
      return;
    }
    if (!user) {
      setLoading(false);
      return;
    }

    fetchJobs();

    const interval = setInterval(() => {
      if (document.visibilityState === 'visible') {
        fetchJobs();
      }
    }, pollIntervalMs);
    const handleVisibility = () => {
      if (document.visibilityState === 'visible') {
        fetchJobs();
      }
    };
    document.addEventListener('visibilitychange', handleVisibility);

    return () => {
      clearInterval(interval);
      document.removeEventListener('visibilitychange', handleVisibility);
    };
  }, [authLoading, fetchJobs, pollIntervalMs, user]);

  useEffect(() => {
    if (authLoading || typeof window === 'undefined') {
      return;
    }

    setEditMode(false);
    setActiveCardId(null);

    try {
      const rawLayout = safeStorage.get(layoutStorageKey);

      if (!rawLayout) {
        setCardOrder(availableCardIds);
        setHiddenCards(optionalCardIds);
      } else {
        const parsedLayout = JSON.parse(rawLayout);
        setCardOrder(normalizeCardOrder(parsedLayout?.order, availableCardIds));
        setHiddenCards(normalizeHiddenCards(parsedLayout?.hidden, availableCardIds));
      }
    } catch {
      setCardOrder(availableCardIds);
      setHiddenCards(optionalCardIds);
    }

    setLayoutLoadedFor(layoutStorageKey);
  }, [authLoading, availableCardIds.join('|'), optionalCardIds.join('|'), user?.id]);

  useEffect(() => {
    if (authLoading || typeof window === 'undefined') {
      return;
    }

    const dismissed = safeStorage.get(getHomeLayoutTipStorageKey(user?.id)) === 'hidden';
    setShowLayoutTip(!dismissed);
  }, [authLoading, user?.id]);

  useEffect(() => {
    if (!layoutLoaded) {
      return;
    }

    safeStorage.set(
      layoutStorageKey,
      JSON.stringify({
        order: normalizeCardOrder(cardOrder, availableCardIds),
        hidden: normalizeHiddenCards(hiddenCards, availableCardIds),
      })
    );
  }, [availableCardIds.join('|'), cardOrder, hiddenCards, layoutLoaded, layoutStorageKey]);

  useEffect(() => () => {
    if (longPressTimerRef.current) {
      clearTimeout(longPressTimerRef.current);
    }
  }, []);

  const recentJobs = jobs.slice(0, 4);
  const latestCompleted = jobs.find((job) => job.status === 'completed');
  const completedJobs = useMemo(
    () => jobs.filter((job) => job.status === 'completed'),
    [jobs]
  );
  // Derive the selection from the id so it never goes stale after a poll or when a job disappears.
  const selectedReportJob =
    completedJobs.find((job) => job.id === selectedReportId) ?? completedJobs[0] ?? null;
  const runningCount = jobs.filter((job) => ['pending', 'processing', 'analyzing'].includes(job.status)).length;
  const latestFlaggedResults = latestCompleted ? getFlaggedResults(latestCompleted) : [];

  // Review workload: how many completed jobs still need attention
  const workload = useMemo(() => {
    const completed = jobs.filter((j) => j.status === 'completed');
    const pending = completed.filter(
      (j) => !j.review_status || j.review_status === 'unreviewed'
    );
    const inProgress = completed.filter((j) => j.review_status === 'needs_review');
    const confirmed = completed.filter((j) => j.review_status === 'confirmed');
    const escalated = completed.filter((j) => j.review_status === 'escalated');
    // Pair-level count: total flagged pairs across unreviewed/needs-review jobs
    const flaggedPairs = [...pending, ...inProgress].reduce((sum, j) => {
      const s = j.summary as { suspicious_pairs?: number } | undefined;
      return sum + (s?.suspicious_pairs ?? 0);
    }, 0);
    return { total: completed.length, pending: pending.length, inProgress: inProgress.length, confirmed: confirmed.length, escalated: escalated.length, flaggedPairs };
  }, [jobs]);
  const latestPreviewResults = latestFlaggedResults.slice(0, 3);
  const latestThreshold = getThreshold(latestCompleted);
  const latestSummary = latestCompleted?.summary || {};
  // Prefer the server-side summary: job.results may be omitted from the list endpoint.
  const latestFlaggedCount = latestSummary.suspicious_pairs ?? latestFlaggedResults.length;
  const latestHighestMatch = latestFlaggedResults[0];
  const latestReviewStatus = getReviewStatus(latestCompleted);
  const visibleCardIds = normalizeCardOrder(cardOrder, availableCardIds).filter((id) => !hiddenCards.includes(id));

  const startCardPress = (cardId: string) => {
    if (editMode) {
      return;
    }

    longPressTriggeredRef.current = false;
    if (longPressTimerRef.current) {
      clearTimeout(longPressTimerRef.current);
    }

    longPressTimerRef.current = setTimeout(() => {
      longPressTriggeredRef.current = true;
      setEditMode(true);
      setActiveCardId(cardId);
    }, 550);
  };

  const stopCardPress = () => {
    if (longPressTimerRef.current) {
      clearTimeout(longPressTimerRef.current);
      longPressTimerRef.current = null;
    }
  };

  const handleCardClickCapture = (event: SyntheticEvent) => {
    if (longPressTriggeredRef.current) {
      event.preventDefault();
      event.stopPropagation();
      longPressTriggeredRef.current = false;
    }
  };

  const moveCard = (cardId: string, direction: number) => {
    const currentVisible = visibleCardIds;
    const currentIndex = currentVisible.indexOf(cardId);
    const nextIndex = currentIndex + direction;

    if (currentIndex === -1 || nextIndex < 0 || nextIndex >= currentVisible.length) {
      return;
    }

    const targetId = currentVisible[nextIndex];
    const nextOrder = [...cardOrder];
    const sourceIndex = nextOrder.indexOf(cardId);
    const targetIndex = nextOrder.indexOf(targetId);

    nextOrder[sourceIndex] = targetId;
    nextOrder[targetIndex] = cardId;
    setCardOrder(nextOrder);
    setActiveCardId(cardId);
  };

  const moveCardBefore = (draggedId: string | null, targetId: string) => {
    if (!draggedId || !targetId || draggedId === targetId) {
      return;
    }

    const nextOrder = cardOrder.filter((id) => id !== draggedId);
    const targetIndex = nextOrder.indexOf(targetId);

    if (targetIndex === -1) {
      return;
    }

    nextOrder.splice(targetIndex, 0, draggedId);
    setCardOrder(nextOrder);
    setActiveCardId(draggedId);
  };

  const hideCard = (cardId: string) => {
    if (hiddenCards.includes(cardId)) {
      return;
    }

    setHiddenCards((current) => [...current, cardId]);
    setActiveCardId((current) => (current === cardId ? null : current));
  };

  const restoreCard = (cardId: string) => {
    setHiddenCards((current) => current.filter((id) => id !== cardId));
    setCardOrder((current) => normalizeCardOrder(current, availableCardIds));
    setEditMode(true);
    setActiveCardId(cardId);
  };

  const resetLayout = () => {
    setCardOrder(availableCardIds);
    setHiddenCards(optionalCardIds);
    setEditMode(false);
    setActiveCardId(null);
    setDraggedCardId(null);
  };

  const dismissLayoutTip = () => {
    setShowLayoutTip(false);
    safeStorage.set(getHomeLayoutTipStorageKey(user?.id), 'hidden');
  };

  const dashboardCards: Record<
    string,
    { id: string; label: string; className: string; content: ReactNode }
  > = {
    'recent-checks': {
      id: 'recent-checks',
      label: 'Recent checks',
      className: 'xl:col-span-8 lg:col-span-12',
      content: (
        <div className="theme-card rounded-[30px] overflow-hidden">
          <div className="theme-section-line px-6 py-5">
            <div className="flex items-end justify-between gap-4">
              <div>
                <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                  Recent checks
                </div>
                <h2 className="font-display mt-2 text-2xl font-semibold text-[var(--text-primary)]">
                  Your latest checks
                </h2>
              </div>

              <Link href="/upload" className="theme-link inline-flex items-center gap-1 text-sm font-medium">
                Start new check
                <ChevronRight size={16} />
              </Link>
            </div>
            <div className="mt-1">
              <Link href="/history" className="text-xs font-medium text-[var(--text-muted)] hover:text-[var(--text-primary)]">
                View all past checks →
              </Link>
            </div>
          </div>

          {loadError && (
            <div role="alert" className="px-6 pb-3 text-xs font-medium text-amber-600 dark:text-amber-400">
              Couldn&apos;t refresh your checks. Retrying automatically.
            </div>
          )}

          {loading ? (
            <div aria-busy="true" className="space-y-4 px-6 pb-6">
              {[1, 2, 3, 4].map((item) => (
                <div key={item} className="rounded-[22px] border border-[color:var(--border)] bg-[var(--surface-muted)] p-4">
                  <div className="flex items-center gap-4">
                    <div className="h-12 w-12 rounded-2xl skeleton" />
                    <div className="flex-1 space-y-2">
                      <div className="h-4 rounded skeleton w-3/4" />
                      <div className="h-3 rounded skeleton w-1/2" />
                    </div>
                    <div className="h-6 w-16 rounded-full skeleton" />
                  </div>
                </div>
              ))}
            </div>
          ) : recentJobs.length === 0 && !loadError ? (
            <div className="px-6 pb-6">
              <div className="theme-card-muted rounded-[24px] px-6 py-12 text-center">
                <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-3xl bg-[var(--surface)] text-[var(--accent-blue)]">
                  <Upload size={22} />
                </div>
                <h3 className="mt-4 text-xl font-semibold text-[var(--text-primary)]">No checks yet</h3>
                <p className="mx-auto mt-3 max-w-md text-sm leading-6 text-[var(--text-secondary)]">
                  Upload an assignment to start the first similarity check. The latest results will appear here.
                </p>
                <Link
                  href="/upload"
                  className="theme-button-primary mt-6 inline-flex items-center gap-2 rounded-2xl px-5 py-3 text-sm font-semibold"
                >
                  <Upload size={16} />
                  Upload Assignment
                </Link>
              </div>
            </div>
          ) : (
            <div className="space-y-3 px-6 pb-6">
              {recentJobs.map((job) => {
                const flaggedPairs = (job.summary as { suspicious_pairs?: number } | undefined)?.suspicious_pairs ?? 0;
                const statusTile =
                  job.status === 'completed'
                    ? 'bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
                    : job.status === 'failed'
                      ? 'bg-red-500/10 text-red-600 dark:text-red-400'
                      : 'bg-blue-500/10 text-blue-600 dark:text-blue-400';

                return (
                  <div
                    key={job.id}
                    className="theme-card-muted rounded-[22px] px-4 py-4 transition hover:-translate-y-0.5 hover:shadow-[var(--shadow-soft)]"
                  >
                    <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
                      <div className="flex min-w-0 items-center gap-4">
                        <span className={`flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl ${statusTile}`}>
                          {job.status === 'completed' ? (
                            <FileSearch size={18} />
                          ) : job.status === 'failed' ? (
                            <AlertTriangle size={18} />
                          ) : (
                            <Loader2 size={18} className="animate-spin" />
                          )}
                        </span>
                        <div className="min-w-0">
                          <div className="font-medium text-[var(--text-primary)]">{getAssignmentTitle(job)}</div>
                          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-[var(--text-muted)]">
                            {getReferenceLabel(job) && <span>{getReferenceLabel(job)}</span>}
                            <span>{pluralize(job.file_count || 0, 'file')}</span>
                            <span title={formatTimestamp(job.created_at)}>{formatRelativeTime(job.created_at)}</span>
                          </div>
                        </div>
                      </div>

                      <div className="flex flex-wrap items-center gap-3 pl-[60px] lg:pl-0">
                        {job.status === 'completed' && flaggedPairs > 0 && (
                          <span className="inline-flex items-center gap-1.5 rounded-full border border-amber-500/20 bg-amber-500/10 px-2.5 py-1 text-xs font-semibold text-amber-600 dark:text-amber-400">
                            {pluralize(flaggedPairs, 'pair')} flagged
                          </span>
                        )}
                        {job.status === 'completed' && <ReviewBadge status={getReviewStatus(job)} />}
                        {job.status === 'completed' ? (
                          <Link
                            href={`/results/${encodeURIComponent(job.id)}`}
                            aria-label={`Open ${getAssignmentTitle(job)}`}
                            className="theme-link inline-flex items-center gap-1 text-sm font-medium"
                          >
                            Open
                            <ArrowRight size={15} />
                          </Link>
                        ) : job.status === 'failed' ? (
                          <span className="inline-flex items-center gap-2 text-sm text-red-600 dark:text-red-400">
                            <AlertTriangle size={14} />
                            Check failed
                          </span>
                        ) : (
                          <span className="inline-flex items-center gap-2 text-sm text-[var(--text-muted)]">
                            <Loader2 size={14} className="animate-spin" />
                            {job.status === 'pending' ? 'Waiting to start' : 'Checking…'}
                          </span>
                        )}
                      </div>
                    </div>
                    {job.review_notes && (
                      <div className="mt-3 pl-[60px] text-xs leading-5 text-[var(--text-secondary)]">
                        {truncateText(job.review_notes, 96)}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      ),
    },
    'review-workload': {
      id: 'review-workload',
      label: 'Review workload',
      className: 'xl:col-span-4 lg:col-span-6',
      content: (
        <div className="theme-card rounded-[30px] overflow-hidden">
          <div className="theme-section-line px-6 py-5">
            <div className="flex items-end justify-between gap-4">
              <div>
                <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                  Review workload
                </div>
                <h2 className="font-display mt-2 text-2xl font-semibold text-[var(--text-primary)]">
                  {loading ? '…' : workload.pending + workload.inProgress > 0
                    ? `${workload.pending + workload.inProgress} assignment${workload.pending + workload.inProgress === 1 ? '' : 's'} need attention`
                    : 'All caught up'}
                </h2>
                <p className="mt-1 text-xs leading-5 text-[var(--text-muted)]">
                  A check counts as reviewed once you record a decision on it.
                </p>
              </div>
              <Link href="/assignments" className="theme-link inline-flex shrink-0 items-center gap-1 text-sm font-medium">
                Review queue
                <ChevronRight size={16} />
              </Link>
            </div>
          </div>

          <div className="px-6 pb-6 space-y-3">
            {loading ? (
              <div className="space-y-3">
                {[1, 2, 3].map((i) => (
                  <div key={i} className="h-12 rounded-2xl skeleton" />
                ))}
              </div>
            ) : workload.total === 0 ? (
              <div className="theme-card-muted rounded-[20px] px-5 py-8 text-center">
                <ClipboardCheck size={22} className="mx-auto text-[var(--text-muted)]" />
                <p className="mt-3 text-sm text-[var(--text-secondary)]">No completed checks yet.</p>
              </div>
            ) : (
              <>
                {/* Summary row: colours match getReviewTone */}
                <div className="grid grid-cols-2 gap-3">
                  {[
                    { label: REVIEW_STATUS_LABELS.unreviewed, hint: 'Not opened for review yet', value: workload.pending, box: 'border-slate-500/15 bg-slate-500/[0.08]', text: 'text-slate-600 dark:text-slate-300' },
                    { label: REVIEW_STATUS_LABELS.needs_review, hint: 'Review started, no decision yet', value: workload.inProgress, box: 'border-amber-500/15 bg-amber-500/[0.08]', text: 'text-amber-600 dark:text-amber-400' },
                    { label: REVIEW_STATUS_LABELS.escalated, hint: 'Sent on for formal review', value: workload.escalated, box: 'border-violet-500/15 bg-violet-500/[0.08]', text: 'text-violet-600 dark:text-violet-400' },
                    { label: REVIEW_STATUS_LABELS.confirmed, hint: 'You confirmed the concern after review', value: workload.confirmed, box: 'border-red-500/15 bg-red-500/[0.08]', text: 'text-red-600 dark:text-red-400' },
                  ].map((tile) => (
                    <div key={tile.label} title={tile.hint} className={`rounded-[20px] border px-4 py-3 ${tile.box}`}>
                      <div className={`text-2xl font-bold ${tile.text}`}>{tile.value}</div>
                      <div className="mt-0.5 text-xs text-[var(--text-muted)]">{tile.label}</div>
                    </div>
                  ))}
                </div>

                {/* Flagged pairs summary */}
                {workload.flaggedPairs > 0 && (
                  <div className="flex items-center justify-between rounded-[20px] border border-amber-500/20 bg-amber-500/[0.08] px-4 py-3">
                    <span className="inline-flex items-center gap-2 text-sm text-[var(--text-secondary)]">
                      <AlertTriangle size={14} className="text-amber-500" />
                      Flagged pairs not yet reviewed
                    </span>
                    <span className="font-mono text-sm font-semibold text-amber-600 dark:text-amber-400">
                      {workload.flaggedPairs}
                    </span>
                  </div>
                )}

                {/* Progress bar: reviewed / total */}
                <div className="pt-1">
                  <div className="mb-1.5 flex items-center justify-between text-xs text-[var(--text-muted)]">
                    <span>Checks reviewed</span>
                    <span>{workload.total - workload.pending - workload.inProgress} / {workload.total} reviewed</span>
                  </div>
                  <div className="h-2 overflow-hidden rounded-full bg-[var(--surface-muted)]">
                    <div
                      className="h-full rounded-full bg-blue-500 transition-all duration-500"
                      style={{
                        width: workload.total > 0
                          ? `${Math.round((1 - (workload.pending + workload.inProgress) / workload.total) * 100)}%`
                          : '0%'
                      }}
                    />
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      ),
    },
    'report-center': {
      id: 'report-center',
      label: 'Report center',
      className: 'xl:col-span-4 lg:col-span-6',
      content: (
        <div className="theme-card rounded-[28px] overflow-hidden">
          <div className="theme-section-line px-5 py-5">
            <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
              Report center
            </div>
            <h2 className="font-display mt-2 text-xl font-semibold text-[var(--text-primary)]">
              Download a report for a check
            </h2>
          </div>

          <div className="px-5 pb-5">
            {completedJobs.length === 0 ? (
              <div className="theme-card-muted rounded-[22px] px-4 py-5 text-sm leading-6 text-[var(--text-secondary)]">
                Reports become available here once your first check finishes.
              </div>
            ) : (
              <div className="space-y-3">
                <select
                  aria-label="Choose a check to export reports from"
                  value={selectedReportJob?.id || ''}
                  onChange={(e) => setSelectedReportId(e.target.value)}
                  className="w-full rounded-xl border border-[color:var(--border)] bg-[var(--surface)] px-3 py-2 text-sm text-[var(--text-primary)] outline-none focus:ring-1 focus:ring-blue-400"
                >
                  {completedJobs.map((job) => (
                    <option key={job.id} value={job.id}>
                      {getAssignmentTitle(job)} — {formatTimestamp(job.created_at)}
                    </option>
                  ))}
                </select>

                {selectedReportJob && (
                  <>
                    <ReportLink
                      href={`/report/${encodeURIComponent(selectedReportJob.id)}/download`}
                      icon={FileText}
                      title="Summary report"
                      description="A readable summary of the check with the flagged pairs and their evidence."
                    />
                    <ReportLink
                      href={`/report/${encodeURIComponent(selectedReportJob.id)}/committee`}
                      icon={Shield}
                      title="Committee report"
                      description="The evidence laid out for an academic integrity committee or formal review."
                    />
                    <ReportLink
                      href={`/report/${encodeURIComponent(selectedReportJob.id)}/download-json`}
                      icon={Download}
                      title="Raw data (JSON)"
                      description="The full machine-readable output, for records or other software."
                    />

                    <Link
                      href={`/results/${encodeURIComponent(selectedReportJob.id)}`}
                      className="theme-button-secondary inline-flex w-full items-center justify-center gap-2 rounded-2xl px-4 py-3 text-sm font-semibold"
                    >
                      <FileSearch size={16} />
                      View results
                    </Link>
                  </>
                )}
              </div>
            )}
          </div>
        </div>
      ),
    },
    'plagiarism-checker': {
      id: 'plagiarism-checker',
      label: 'Plagiarism Checker',
      className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
      content: (
        <ActionCard
          href="/upload"
          icon={Upload}
          title="Plagiarism Checker"
          description="Upload two files, a whole class, or a ZIP. Every submission is compared with every other one."
        />
      ),
    },
    'ai-detector': {
      id: 'ai-detector',
      label: 'AI Detector',
      className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
      content: (
        <ActionCard
          href="/ai-detector"
          icon={Bot}
          title="AI Detector"
          description="Check one submission for signs of AI-generated code, with an explanation of each signal found."
        />
      ),
    },
    settings: {
      id: 'settings',
      label: 'Flagging threshold',
      className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
      content: (
        <ActionCard
          href="/settings"
          icon={Settings2}
          title="Flagging threshold"
          description="Set how similar two submissions must be before a pair is flagged. Applies to new checks."
        />
      ),
    },
    'benchmark-suite': {
      id: 'benchmark-suite',
      label: 'IntegrityDesk benchmark',
      className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
      content: (
        <ActionCard
          href="/benchmark"
          icon={BarChart3}
          title="Open IntegrityDesk benchmark"
          description="Admin only. Measure and tune IntegrityDesk's accuracy on labelled data."
        />
      ),
    },
    'compare-tools': {
      id: 'compare-tools',
      label: 'Compare tools',
      className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
      content: (
        <ActionCard
          href="/compare-tools"
          icon={BarChart3}
          title="Compare against other tools"
          description="Show how IntegrityDesk performs against MOSS, JPlag, Dolos, and other detectors."
        />
      ),
    },
    ...(user?.role === 'admin'
      ? {
        'admin-console': {
          id: 'admin-console',
          label: 'Admin console',
          className: 'xl:col-span-4 lg:col-span-6 sm:col-span-12',
          content: (
            <ActionCard
              href="/admin"
              icon={Users}
              title="Open admin console"
              description="Manage accounts, roles, and who can access the workspace."
            />
          ),
        },
      }
      : {}),
  };
  return (
    <DashboardLayout>
      <div className="theme-page-container">
        <div className="space-y-8 lg:space-y-10">
          <section className="theme-card-strong theme-section-line relative overflow-hidden rounded-[32px] px-6 py-6 lg:px-8 lg:py-8">
            <div className="absolute right-0 top-0 h-40 w-40 rounded-full bg-blue-600/[0.08] blur-3xl" />

            <div className="relative grid gap-8 xl:grid-cols-[1.2fr_1fr]">
              <div className="space-y-8">
                <div className="inline-flex items-center gap-2 rounded-full border border-blue-600/10 bg-blue-600/[0.06] px-3 py-1.5 text-[11px] font-semibold uppercase tracking-[0.2em] text-blue-600">
                  <Shield size={13} />
                  Professor Workspace
                </div>

                <div className="space-y-6">
                  <h1 className="font-display max-w-4xl text-3xl font-semibold leading-tight text-[var(--text-primary)] sm:text-4xl lg:text-5xl">
                    Check assignments for similar code and review what gets flagged.
                  </h1>
                  <p className="max-w-3xl text-sm leading-7 text-[var(--text-secondary)] sm:text-base lg:text-lg">
                    Upload student submissions and IntegrityDesk flags pairs whose code is unusually similar.
                    A flag is a reason to look closer, not proof of misconduct: you review the evidence and record the decision.
                  </p>
                </div>

                <div className="flex flex-wrap gap-3 lg:gap-4">
                  <Link
                    href="/upload"
                    className="theme-button-primary inline-flex items-center gap-2 rounded-2xl px-8 py-4 text-base font-semibold transition hover:scale-105"
                  >
                    <Plus size={18} />
                    Start a new check
                  </Link>

                  {latestCompleted && (
                    <Link
                      href={`/results/${encodeURIComponent(latestCompleted.id)}`}
                      className="theme-button-secondary inline-flex items-center gap-2 rounded-2xl px-6 py-4 text-sm font-semibold transition hover:scale-105"
                    >
                      <FileSearch size={16} />
                      Open latest result
                    </Link>
                  )}
                </div>

                <div className="flex flex-wrap gap-3 lg:gap-4">
                  <Link
                    href="/history"
                    className="inline-flex items-center gap-2.5 rounded-2xl border border-[color:var(--border)] bg-[var(--surface)] px-4 py-2.5 text-sm text-[var(--text-secondary)] transition hover:-translate-y-0.5 hover:border-blue-500/30"
                    title="Open the check history"
                  >
                    <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-blue-500/10 text-blue-500">
                      {runningCount > 0 ? <Loader2 size={14} className="animate-spin" /> : <FileSearch size={14} />}
                    </span>
                    <span>
                      {runningCount > 0 ? (
                        <>
                          <span className="font-semibold text-[var(--text-primary)]">{runningCount}</span>{' '}
                          check{runningCount === 1 ? '' : 's'} in progress
                        </>
                      ) : (
                        'No checks running'
                      )}
                    </span>
                  </Link>

                  <Link
                    href="/history"
                    className="inline-flex items-center gap-2.5 rounded-2xl border border-[color:var(--border)] bg-[var(--surface)] px-4 py-2.5 text-sm text-[var(--text-secondary)] transition hover:-translate-y-0.5 hover:border-blue-500/30"
                    title="Open the check history"
                  >
                    <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-500/10 text-[var(--text-muted)]">
                      <ClipboardCheck size={14} />
                    </span>
                    <span>
                      <span className="font-semibold text-[var(--text-primary)]">{jobs.length}</span>{' '}
                      total check{jobs.length === 1 ? '' : 's'}
                    </span>
                  </Link>

                  <Link
                    href="/assignments"
                    className="inline-flex items-center gap-2.5 rounded-2xl border border-[color:var(--border)] bg-[var(--surface)] px-4 py-2.5 text-sm text-[var(--text-secondary)] transition hover:-translate-y-0.5 hover:border-amber-500/40"
                    title="A flagged pair is two submissions whose similarity is at or above the threshold"
                  >
                    <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-amber-500/10 text-amber-500">
                      <AlertTriangle size={14} />
                    </span>
                    <span>
                      <span className="font-semibold text-[var(--text-primary)]">{workload.flaggedPairs}</span>{' '}
                      flagged pair{workload.flaggedPairs === 1 ? '' : 's'} to review
                    </span>
                  </Link>
                </div>
              </div>

              <div className="theme-card rounded-[28px] overflow-hidden">
                <div className="theme-section-line px-5 py-5">
                  <div className="flex items-end justify-between gap-4">
                    <div>
                      <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                        Latest result
                      </div>
                      <h2 className="font-display mt-2 text-xl font-semibold text-[var(--text-primary)]">
                        Your most recent finished check
                      </h2>
                    </div>

                    {latestCompleted && (
                      <Link href={`/results/${encodeURIComponent(latestCompleted.id)}`} className="theme-link inline-flex items-center gap-1 text-sm font-medium">
                        Open
                        <ChevronRight size={16} />
                      </Link>
                    )}
                  </div>
                </div>

                <div className="px-5 pb-5">
                  {!latestCompleted ? (
                    <div className="theme-card-muted rounded-[22px] px-5 py-8">
                      <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-3xl bg-[var(--surface)] text-[var(--accent-blue)]">
                        {runningCount > 0 ? <Loader2 size={22} className="animate-spin" /> : <Upload size={22} />}
                      </div>
                      <h3 className="mt-4 text-center text-lg font-semibold text-[var(--text-primary)]">
                        {runningCount > 0 ? 'Waiting for the first result' : 'No completed checks yet'}
                      </h3>
                      <p className="mx-auto mt-3 max-w-md text-center text-sm leading-6 text-[var(--text-secondary)]">
                        {runningCount > 0
                          ? 'Your check is still running. Its result will show here as soon as it finishes.'
                          : 'Upload submissions to run your first check. Its result will show here.'}
                      </p>
                      <div className="mt-6 flex justify-center">
                        <Link
                          href="/upload"
                          className="theme-button-primary inline-flex items-center gap-2 rounded-2xl px-5 py-3 text-sm font-semibold"
                        >
                          <Upload size={16} />
                          Upload Assignment
                        </Link>
                      </div>
                    </div>
                  ) : (
                    <div className="space-y-4">
                      <div
                        className={`rounded-[22px] border px-4 py-4 ${latestFlaggedCount > 0
                          ? 'border-amber-500/20 bg-amber-500/[0.08]'
                          : 'border-emerald-500/20 bg-emerald-500/[0.08]'
                          }`}
                      >
                        <div className="grid gap-4 2xl:grid-cols-[1.2fr_0.8fr] 2xl:items-start">
                          <div className="min-w-0">
                            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
                              {latestFlaggedCount > 0 ? (
                                <AlertTriangle size={16} className="text-amber-600" />
                              ) : (
                                <CheckCircle2 size={16} className="text-emerald-600" />
                              )}
                              {latestFlaggedCount > 0
                                ? `${latestFlaggedCount} pair${latestFlaggedCount === 1 ? '' : 's'} flagged`
                                : 'No pairs were flagged'}
                            </div>
                            <div className="mt-3">
                              <div className="text-lg font-semibold text-[var(--text-primary)]">{getAssignmentTitle(latestCompleted)}</div>
                              {getReferenceLabel(latestCompleted) && (
                                <div className="mt-1 text-sm text-[var(--text-muted)]">{getReferenceLabel(latestCompleted)}</div>
                              )}
                            </div>
                            <p className="mt-3 text-sm leading-6 text-[var(--text-secondary)]">
                              {latestHighestMatch
                                ? `Highest match: ${formatPercent(latestHighestMatch.score)} between ${latestHighestMatch.file_a} and ${latestHighestMatch.file_b}.`
                                : latestFlaggedCount > 0
                                  ? 'Open the result to see which pairs were flagged.'
                                  : `No pair of submissions reached the ${formatPercent(latestThreshold)} similarity threshold.`}
                            </p>
                          </div>

                          <div className="flex flex-wrap content-start gap-2 2xl:justify-end">
                            <ReviewBadge status={latestReviewStatus} />
                            {latestCompleted.review_updated_at && (
                              <span className="inline-flex items-center rounded-full border border-[color:var(--border)] bg-[var(--surface)] px-2.5 py-1 text-xs text-[var(--text-muted)]">
                                Updated {formatTimestamp(latestCompleted.review_updated_at)}
                              </span>
                            )}
                          </div>
                        </div>
                      </div>

                      <div className="grid gap-3 sm:grid-cols-3">
                        <SummaryChip label="Files checked" value={latestCompleted.file_count || 0} />
                        <SummaryChip label="Flagged pairs" value={latestFlaggedCount} />
                        <SummaryChip label="Flagged at" value={`${formatPercent(latestThreshold)}+`} />
                      </div>

                      {latestPreviewResults.length > 0 && (
                        <div>
                          <div className="flex items-end justify-between gap-4">
                            <div>
                              <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                                Top flagged pairs
                              </div>
                              <p className="mt-2 text-sm text-[var(--text-secondary)]">
                                The most similar pairs, highest first.
                              </p>
                            </div>

                            <Link href={`/results/${encodeURIComponent(latestCompleted.id)}`} className="theme-link inline-flex items-center gap-1 text-sm font-medium">
                              Review all
                              <ChevronRight size={16} />
                            </Link>
                          </div>

                          <div className="mt-4 space-y-3">
                            {latestPreviewResults.map((result) => (
                              <FindingPreviewRow key={`${result.file_a}-${result.file_b}`} result={result} />
                            ))}
                          </div>
                        </div>
                      )}


                    </div>
                  )}
                </div>
              </div>
            </div>
          </section>

          <section className="space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              {showLayoutTip && !editMode && (
                <div className="theme-card inline-flex items-center gap-3 rounded-2xl px-4 py-2.5 text-sm text-[var(--text-secondary)]">
                  <span className="inline-flex shrink-0 items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                    <LayoutGrid size={14} />
                    Tip
                  </span>
                  <span>Press and hold any card to customize your dashboard.</span>
                  <button
                    type="button"
                    onClick={dismissLayoutTip}
                    className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[var(--text-muted)] transition hover:bg-[var(--surface-muted)] hover:text-[var(--text-primary)]"
                    aria-label="Dismiss layout tip"
                    title="Dismiss"
                  >
                    <X size={14} />
                  </button>
                </div>
              )}

              <div className="flex flex-wrap gap-2 sm:ml-auto">
                {editMode ? (
                  <>
                    <button
                      type="button"
                      onClick={resetLayout}
                      className="theme-button-secondary inline-flex items-center gap-2 rounded-2xl px-4 py-2 text-sm font-semibold"
                    >
                      <RotateCcw size={15} />
                      Reset
                    </button>
                    <div className="inline-flex items-center rounded-2xl border border-[color:var(--border)] bg-[var(--surface-muted)] px-4 py-2 text-sm text-[var(--text-secondary)]">
                      Drag to reorder, hide cards, or restore them below.
                    </div>
                    <button
                      type="button"
                      onClick={() => {
                        setEditMode(false);
                        setActiveCardId(null);
                      }}
                      className="theme-button-primary inline-flex items-center gap-2 rounded-2xl px-4 py-2 text-sm font-semibold"
                    >
                      Done
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    onClick={() => setEditMode(true)}
                    className="theme-button-secondary inline-flex items-center gap-2 rounded-2xl px-4 py-2 text-sm font-semibold"
                  >
                    <GripVertical size={15} />
                    Customize cards
                  </button>
                )}
              </div>
            </div>

            {editMode && hiddenCards.length > 0 && (
              <div className="theme-card rounded-[28px] px-5 py-4">
                <div className="flex items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">
                  <Plus size={14} />
                  Add cards
                </div>
                <p className="mt-2 text-sm text-[var(--text-secondary)]">
                  Bring hidden or optional cards back onto the home dashboard.
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  {hiddenCards.map((cardId) => (
                    <button
                      key={cardId}
                      type="button"
                      onClick={() => restoreCard(cardId)}
                      className="theme-button-secondary inline-flex items-center gap-2 rounded-2xl px-4 py-2 text-sm font-semibold"
                    >
                      <Plus size={14} />
                      Add {dashboardCards[cardId]?.label || cardId}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {!layoutLoaded ? (
              <div aria-busy="true" className="h-64 rounded-[30px] skeleton" />
            ) : visibleCardIds.length === 0 ? (
              <div className="theme-card rounded-[30px] px-6 py-10 text-center">
                <div className="mx-auto flex h-14 w-14 items-center justify-center rounded-3xl bg-[var(--surface-muted)] text-[var(--accent-blue)]">
                  <LayoutGrid size={20} />
                </div>
                <h2 className="mt-4 text-xl font-semibold text-[var(--text-primary)]">All home cards are hidden</h2>
                <p className="mx-auto mt-3 max-w-lg text-sm leading-6 text-[var(--text-secondary)]">
                  Turn layout mode on and restore the cards you want to keep on your home dashboard.
                </p>
              </div>
            ) : (
              <div className="grid gap-6 lg:gap-8 xl:grid-cols-12">
                {visibleCardIds.map((cardId) => {
                  const card = dashboardCards[cardId];
                  if (!card) {
                    return null;
                  }
                  const cardIndex = visibleCardIds.indexOf(cardId);

                  return (
                    <EditableDashboardCard
                      key={cardId}
                      className={card.className}
                      label={card.label}
                      editMode={editMode}
                      isActive={activeCardId === cardId}
                      canMoveEarlier={cardIndex > 0}
                      canMoveLater={cardIndex < visibleCardIds.length - 1}
                      onActivate={() => {
                        setEditMode(true);
                        setActiveCardId(cardId);
                      }}
                      onMoveEarlier={() => moveCard(cardId, -1)}
                      onMoveLater={() => moveCard(cardId, 1)}
                      onHide={() => hideCard(cardId)}
                      onDragStart={() => {
                        setDraggedCardId(cardId);
                        setActiveCardId(cardId);
                        setEditMode(true);
                      }}
                      onDragOver={() => {
                        if (editMode && activeCardId !== cardId) {
                          setActiveCardId(cardId);
                        }
                      }}
                      onDrop={() => {
                        moveCardBefore(draggedCardId, cardId);
                        setDraggedCardId(null);
                      }}
                      onDragEnd={() => setDraggedCardId(null)}
                      isDragging={draggedCardId === cardId}
                      onPressStart={() => startCardPress(cardId)}
                      onPressEnd={stopCardPress}
                      onClickCapture={handleCardClickCapture}
                    >
                      {card.content}
                    </EditableDashboardCard>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </div>
    </DashboardLayout>
  );
}

const EditableDashboardCard = ({
  children,
  className,
  label,
  editMode,
  isActive,
  isDragging,
  canMoveEarlier,
  canMoveLater,
  onActivate,
  onMoveEarlier,
  onMoveLater,
  onHide,
  onDragStart,
  onDragOver,
  onDrop,
  onDragEnd,
  onPressStart,
  onPressEnd,
  onClickCapture,
}: {
  children: ReactNode;
  className?: string;
  label: string;
  editMode: boolean;
  isActive: boolean;
  isDragging: boolean;
  canMoveEarlier: boolean;
  canMoveLater: boolean;
  onActivate: () => void;
  onMoveEarlier: () => void;
  onMoveLater: () => void;
  onHide: () => void;
  onDragStart?: () => void;
  onDragOver?: () => void;
  onDrop?: () => void;
  onDragEnd?: () => void;
  onPressStart?: () => void;
  onPressEnd?: () => void;
  onClickCapture?: (event: SyntheticEvent) => void;
}) => (
  <div
    className={`relative ${className || ''}`}
    draggable={editMode}
    onDragStart={(event) => {
      if (!editMode) {
        return;
      }

      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', label);
      onDragStart?.();
    }}
    onDragOver={(event) => {
      if (!editMode) {
        return;
      }

      event.preventDefault();
      event.dataTransfer.dropEffect = 'move';
      onDragOver?.();
    }}
    onDrop={(event) => {
      if (!editMode) {
        return;
      }

      event.preventDefault();
      onDrop?.();
    }}
    onDragEnd={onDragEnd}
    onMouseDown={onPressStart}
    onMouseUp={onPressEnd}
    onMouseLeave={onPressEnd}
    onTouchStart={onPressStart}
    onTouchMove={onPressEnd}
    onTouchEnd={onPressEnd}
    onTouchCancel={onPressEnd}
    onClickCapture={onClickCapture}
  >
    <div
      className={`transition ${editMode ? 'pointer-events-none select-none' : ''} ${isActive ? 'scale-[0.995] opacity-95' : ''
        } ${isDragging ? 'opacity-60' : ''
        }`}
    >
      {children}
    </div>

    {editMode && (
      <div
        className={`pointer-events-none absolute inset-0 rounded-[30px] border-2 border-dashed bg-blue-600/[0.04] ${isActive ? 'border-blue-600/45 shadow-[0_0_0_1px_rgba(37,99,235,0.12)]' : 'border-blue-600/30'
          }`}
      >
        <div className="pointer-events-auto absolute left-3 top-3 inline-flex items-center gap-2 rounded-full border border-blue-600/15 bg-[var(--surface)] px-3 py-1.5 text-xs font-semibold text-[var(--text-primary)] shadow-sm">
          <GripVertical size={14} className="text-blue-600" />
          Drag {label}
        </div>

        <div className="pointer-events-auto absolute right-3 top-3 flex flex-wrap justify-end gap-2">
          <button
            type="button"
            onClick={onActivate}
            aria-label={`Select ${label} card`}
            className={`inline-flex items-center gap-1 rounded-full border px-3 py-1.5 text-xs font-semibold ${isActive
              ? 'border-blue-600/20 bg-blue-600/10 text-blue-600'
              : 'border-[color:var(--border)] bg-[var(--surface)] text-[var(--text-secondary)]'
              }`}
          >
            Select
          </button>
          <button
            type="button"
            onClick={onMoveEarlier}
            disabled={!canMoveEarlier}
            aria-label={`Move ${label} card earlier`}
            className="inline-flex items-center gap-1 rounded-full border border-[color:var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs font-semibold text-[var(--text-secondary)] disabled:cursor-not-allowed disabled:opacity-40"
          >
            <ArrowLeft size={13} />
            Earlier
          </button>
          <button
            type="button"
            onClick={onMoveLater}
            disabled={!canMoveLater}
            aria-label={`Move ${label} card later`}
            className="inline-flex items-center gap-1 rounded-full border border-[color:var(--border)] bg-[var(--surface)] px-3 py-1.5 text-xs font-semibold text-[var(--text-secondary)] disabled:cursor-not-allowed disabled:opacity-40"
          >
            Later
            <ArrowRight size={13} />
          </button>
          <button
            type="button"
            onClick={onHide}
            aria-label={`Hide ${label} card`}
            className="inline-flex items-center gap-1 rounded-full border border-red-500/20 bg-red-500/10 px-3 py-1.5 text-xs font-semibold text-red-600"
          >
            <EyeOff size={13} />
            Hide
          </button>
        </div>
      </div>
    )}
  </div>
);

const SummaryChip = ({ label, value }: { label: string; value: ReactNode }) => (
  <div className="theme-card-muted rounded-[22px] px-4 py-4">
    <div className="text-[11px] font-semibold uppercase tracking-[0.2em] text-[var(--text-muted)]">{label}</div>
    <div className="mt-2 text-2xl font-semibold text-[var(--text-primary)]">{value}</div>
  </div>
);

const ReviewBadge = ({ status }: { status: string }) => (
  <span className={`inline-flex rounded-full border px-2.5 py-1 text-xs font-semibold ${getReviewTone(status)}`}>
    {formatReviewStatus(status)}
  </span>
);

// The pair's band as the results page shows it: the stored risk_level, else the band cut-offs
// (Critical 85%, High 65%; engines/similarity/fp_baseline.py). At 90%/75% a 70% pair, High on its
// results page, was labelled only "Flagged" here.
function previewBand(result: SimilarityResult): 'critical' | 'high' | 'flagged' {
  const level = String(result.risk_level || '').toUpperCase();
  if (level === 'CRITICAL' || (!level && result.score >= 0.85)) return 'critical';
  if (level === 'HIGH' || (!level && result.score >= 0.65)) return 'high';
  return 'flagged';
}

const FindingPreviewRow = ({ result }: { result: SimilarityResult }) => {
  const band = previewBand(result);
  const risk = band === 'critical' ? 'Critical' : band === 'high' ? 'High' : 'Flagged';
  const badgeTone = band === 'critical'
    ? 'border-red-500/20 bg-red-500/10 text-red-600'
    : band === 'high'
      ? 'border-amber-500/20 bg-amber-500/10 text-amber-600'
      : 'border-blue-600/20 bg-blue-600/10 text-blue-600';
  const barTone = band === 'critical' ? 'bg-red-500' : band === 'high' ? 'bg-amber-500' : 'bg-blue-600';

  return (
    <div className="theme-card-muted rounded-[22px] px-4 py-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="text-sm font-semibold text-[var(--text-primary)] break-all">
            {result.file_a}
            <span className="mx-2 text-[var(--text-muted)]">vs</span>
            {result.file_b}
          </div>
          <div className="mt-1 text-xs text-[var(--text-muted)]">
            {getTopFeature(result)}
          </div>
        </div>
        <span className={`inline-flex rounded-full border px-2.5 py-1 text-xs font-semibold ${badgeTone}`}>
          {risk} {formatPercent(result.score)}
        </span>
      </div>

      <div className="mt-3 h-1.5 overflow-hidden rounded-full bg-[color:var(--border)]">
        <div className={`h-full rounded-full ${barTone}`} style={{ width: `${Math.max(result.score * 100, 4)}%` }} />
      </div>
    </div>
  );
};

const ReportLink = ({
  href,
  icon: Icon,
  title,
  description,
}: {
  href: string;
  icon: ComponentType<{ size?: number | string; className?: string }>;
  title: string;
  description: string;
}) => (
  <a
    href={href}
    className="theme-card-muted group flex items-start gap-4 rounded-[22px] px-5 py-5 transition-all duration-300 hover:-translate-y-1 hover:shadow-md"
  >
    <div className="flex h-11 w-11 items-center justify-center rounded-2xl bg-[var(--surface)] text-[var(--accent-blue)] transition group-hover:bg-blue-50 group-hover:scale-110">
      <Icon size={18} />
    </div>
    <div className="min-w-0 flex-1">
      <div className="text-sm font-semibold text-[var(--text-primary)] group-hover:text-blue-600">{title}</div>
      <div className="mt-1 text-xs leading-5 text-[var(--text-secondary)]">{description}</div>
    </div>
    <ArrowRight size={17} className="mt-1 text-[var(--text-muted)] transition-all group-hover:translate-x-1 group-hover:text-blue-600" />
  </a>
);

const ActionCard = ({
  href,
  icon: Icon,
  title,
  description,
}: {
  href: string;
  icon: ComponentType<{ size?: number | string; className?: string }>;
  title: string;
  description: string;
}) => (
  <Link
    href={href}
    className="theme-card group block rounded-[28px] px-6 py-6 transition-all duration-300 hover:-translate-y-1 hover:shadow-lg"
  >
    <div className="flex items-start justify-between gap-4">
      <div className="flex h-12 w-12 items-center justify-center rounded-2xl bg-blue-600/10 text-blue-600 transition group-hover:bg-blue-600/20 group-hover:scale-110">
        <Icon size={20} />
      </div>
      <ArrowRight size={18} className="text-[var(--text-muted)] transition-all group-hover:translate-x-1 group-hover:text-blue-600" />
    </div>
    <div className="mt-6 text-lg font-semibold text-[var(--text-primary)] group-hover:text-blue-600">{title}</div>
    <div className="mt-3 text-sm leading-6 text-[var(--text-secondary)]">{description}</div>
  </Link>
);
