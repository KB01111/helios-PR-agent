import { useEffect, useRef, useState } from "react";
import type { Api, PipelineState, PipelineStage, Run } from "./api";

type Toast = (text: string, tone?: "success" | "error", action?: { label: string; run: () => void }) => void;

const ACTIVE = new Set(["queued", "approved", "running"]);
const POLL_MS = [2000, 3000, 5000, 8000];
const GIVE_UP_MS = 20 * 60 * 1000;
const watching = new Set<string>();
const watchers = new Set<(labels: string[]) => void>();
/** Run id -> the label the user started it with ("owner/repo#42"). */
const activeLabels = new Map<string, string>();

/** How often an open pipeline view refetches its run while it is still working. */
export const LIVE_RUN_POLL_MS = 3000;

/** True while a run is still on its way to a terminal status. */
export function isRunActive(status: string | null | undefined): boolean {
  return ACTIVE.has(String(status ?? "").toLowerCase());
}

/** Counts by status for a stage record; everything unknown counts as unknown. */
export function summarizePipeline(pipeline: PipelineState | null | undefined): {
  done: number;
  total: number;
  running: number;
  failed: number;
  degraded: number;
  skipped: number;
  pending: number;
} {
  const stages: PipelineStage[] = Array.isArray(pipeline?.stages)
    ? pipeline!.stages!.filter((s): s is PipelineStage => !!s && typeof s === "object")
    : [];
  const out = { done: 0, total: stages.length, running: 0, failed: 0, degraded: 0, skipped: 0, pending: 0 };
  for (const stage of stages) {
    const status = String(stage.status ?? "").toLowerCase();
    if (status === "done") out.done++;
    else if (status === "running") out.running++;
    else if (status === "failed") out.failed++;
    else if (status === "degraded") out.degraded++;
    else if (status === "skipped") out.skipped++;
    else out.pending++;
  }
  return out;
}

/** Keep a newer pipeline snapshot and never regress a settled run to active. */
function reconcileRun(current: Run | null, next: Run, preferCurrentOnTie = false): Run {
  if (current?.run_id !== next.run_id) return next;
  const currentActive = isRunActive(current.status);
  const nextActive = isRunActive(next.status);
  if (currentActive !== nextActive) return nextActive ? current : next;
  const currentAt = current.pipeline?.updated_at ?? "";
  const nextAt = next.pipeline?.updated_at ?? "";
  return nextAt < currentAt || (nextAt === currentAt && preferCurrentOnTie) ? current : next;
}

/**
 * Follow one run while it is active. Caller reloads can supply fresher data
 * for the same run without restarting its polling loop.
 */
export function useLiveRun(api: Api, runId: string | null | undefined, initial: Run | null = null) {
  const [run, setRun] = useState<Run | null>(null);
  const [liveId, setLiveId] = useState<string | null>(null);
  const latest = useRef<Run | null>(null);

  useEffect(() => {
    if (latest.current?.run_id !== runId) latest.current = null;
    if (initial && initial.run_id === runId) {
      latest.current = reconcileRun(latest.current, initial);
      setRun(latest.current);
    }
  }, [initial, runId]);

  useEffect(() => {
    setLiveId(null);
    if (!runId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const tick = async () => {
      // A hidden tab doesn't need live stage updates; resume on the next tick
      // once the user comes back.
      if (typeof document !== "undefined" && document.hidden) {
        if (!cancelled) timer = setTimeout(tick, LIVE_RUN_POLL_MS);
        return;
      }
      const beforeRequest = latest.current;
      let next: Run | undefined;
      try {
        next = await api.run(runId);
      } catch {
        // Keep the last snapshot visible and retry transient failures.
      }
      if (cancelled) return;
      if (next?.run_id === runId) {
        latest.current = reconcileRun(latest.current, next, latest.current !== beforeRequest);
        setRun(latest.current);
      }
      const current = latest.current;
      const polling = !current || isRunActive(current.status);
      setLiveId(polling ? runId : null);
      if (polling) timer = setTimeout(tick, LIVE_RUN_POLL_MS);
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [api, runId]);

  const visibleRun = run?.run_id === runId ? run : initial?.run_id === runId ? initial : null;
  return { run: visibleRun, live: liveId === runId && isRunActive(visibleRun?.status) };
}

function publishActive() {
  const labels = [...activeLabels.values()];
  for (const notify of watchers) notify(labels);
}

/** Snapshot for tests and non-React callers; React code should use `useActiveReviews`. */
export function activeReviewLabels(): string[] {
  return [...activeLabels.values()];
}

/** Labels of the reviews this tab is still waiting on (persists across route changes). */
export function useActiveReviews(): string[] {
  const [labels, setLabels] = useState<string[]>(() => [...activeLabels.values()]);
  useEffect(() => {
    watchers.add(setLabels);
    setLabels([...activeLabels.values()]);
    return () => {
      watchers.delete(setLabels);
    };
  }, []);
  return labels;
}

/** Fired when any tracked review settles, so pages that load their own data (e.g. the inbox) can refetch. */
export const REVIEW_SETTLED_EVENT = "review:settled";

export function useReviewSettled(reload: () => void) {
  const reloadRef = useRef(reload);
  reloadRef.current = reload;
  useEffect(() => {
    const onSettled = () => reloadRef.current();
    window.addEventListener(REVIEW_SETTLED_EVENT, onSettled);
    return () => window.removeEventListener(REVIEW_SETTLED_EVENT, onSettled);
  }, []);
}

/** One line the user can act on, from a finished run record. */
export function describeRun(run: Run, label: string): { text: string; tone: "success" | "error"; retry?: true } {
  if (run.status === "failed") {
    const reason = [...(run.logs ?? [])].reverse().find((l) => /error|failed|missing|cannot/i.test(l));
    return { text: `Review of ${label} failed${reason ? `: ${reason.replace(/^review_only:\s*/, "").slice(0, 160)}` : ""}`, tone: "error" };
  }
  if (run.status === "skipped") return { text: `Review of ${label} was skipped by the repo's auto-review rules`, tone: "success" };
  const n = typeof run.findings_count === "number" ? run.findings_count : undefined;
  if (run.status === "completed_no_comment" && n !== undefined && n > 0) {
    return { text: `Review of ${label} could not publish its findings to GitHub.`, tone: "error", retry: true };
  }
  const found = n === undefined ? "" : n === 0 ? " — no new issues found" : ` — ${n} new finding${n === 1 ? "" : "s"}`;
  return { text: `Review of ${label} finished${found}`, tone: "success" };
}

/**
 * Follow a queued review until it settles, then toast the outcome and let the page refresh.
 * Module-level on purpose: it keeps going after the dialog or page that started it unmounts.
 */
export function trackReviewRun(
  api: Api,
  runId: string,
  label: string,
  toast: Toast,
  onSettled?: () => void,
  forceFull = false,
): void {
  if (!runId || watching.has(runId)) return;
  watching.add(runId);
  activeLabels.set(runId, label);
  publishActive();
  let attempt = 0;
  let misses = 0;
  let finished = false;
  let pollTimer: ReturnType<typeof setTimeout>;

  const finish = (run?: Run) => {
    if (finished) return;
    finished = true;
    clearTimeout(pollTimer);
    clearTimeout(deadline);
    watching.delete(runId);
    activeLabels.delete(runId);
    publishActive();
    if (run) {
      const out = describeRun(run, label);
      if (out.retry) {
        toast(out.text, out.tone, {
          label: "Retry review",
          run: async () => {
            try {
              const next = await api.review(run.repo, run.pr_number, forceFull);
              if (!next.run_id) throw new Error("No review run was queued");
              toast(`Review restarted for ${label}.`);
              trackReviewRun(api, next.run_id, label, toast, onSettled, forceFull);
            } catch (error) {
              toast(`Could not retry the review of ${label}: ${(error as Error).message}`, "error");
            }
          },
        });
      } else {
        toast(out.text, out.tone);
      }
    } else {
      toast(`Still waiting on the review of ${label}. Check the Runs page for its status.`, "error");
    }
    onSettled?.();
    if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent(REVIEW_SETTLED_EVENT, { detail: { runId } }));
  };

  const tick = async () => {
    let run: Run;
    try {
      run = await api.run(runId);
    } catch {
      // Keep polling through transient fetch failures until the tracking deadline.
      if (finished) return;
      misses++;
      attempt++;
      pollTimer = setTimeout(tick, Math.min(30_000, 5000 * misses));
      return;
    }
    if (finished) return;
    misses = 0;
    if (!ACTIVE.has(run.status)) return finish(run);
    pollTimer = setTimeout(tick, POLL_MS[Math.min(attempt++, POLL_MS.length - 1)]);
  };
  const deadline = setTimeout(() => finish(), GIVE_UP_MS);
  pollTimer = setTimeout(tick, POLL_MS[0]);
}
