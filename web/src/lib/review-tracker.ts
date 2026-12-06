import type { Api, Run } from "./api";

type Toast = (text: string, tone?: "success" | "error") => void;

const ACTIVE = new Set(["queued", "running"]);
const POLL_MS = [2000, 3000, 5000, 8000];
const GIVE_UP_MS = 20 * 60 * 1000;
const watching = new Set<string>();

/** Fired when any tracked review settles, so pages that load their own data (e.g. the inbox) can refetch. */
export const REVIEW_SETTLED_EVENT = "review:settled";

/** One line the user can act on, from a finished run record. */
export function describeRun(run: Run, label: string): { text: string; tone: "success" | "error" } {
  if (run.status === "failed") {
    const reason = [...(run.logs ?? [])].reverse().find((l) => /error|failed|missing|cannot/i.test(l));
    return { text: `Review of ${label} failed${reason ? `: ${reason.replace(/^review_only:\s*/, "").slice(0, 160)}` : ""}`, tone: "error" };
  }
  if (run.status === "skipped") return { text: `Review of ${label} was skipped by the repo's auto-review rules`, tone: "success" };
  const n = typeof run.findings_count === "number" ? run.findings_count : undefined;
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
): void {
  if (!runId || watching.has(runId)) return;
  watching.add(runId);
  const startedAt = Date.now();
  let attempt = 0;
  let misses = 0;

  const finish = (run?: Run) => {
    watching.delete(runId);
    if (run) {
      const out = describeRun(run, label);
      toast(out.text, out.tone);
    }
    onSettled?.();
    if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent(REVIEW_SETTLED_EVENT, { detail: { runId } }));
  };

  const tick = async () => {
    if (Date.now() - startedAt > GIVE_UP_MS) {
      watching.delete(runId);
      toast(`Still waiting on the review of ${label}. Check the Runs page for its status.`, "error");
      onSettled?.();
      if (typeof window !== "undefined") window.dispatchEvent(new CustomEvent(REVIEW_SETTLED_EVENT, { detail: { runId } }));
      return;
    }
    try {
      const run = await api.run(runId);
      misses = 0;
      if (!ACTIVE.has(run.status)) return finish(run);
    } catch {
      // A blip (network, deploy) must not drop a durable run that is still being delivered:
      // keep polling with capped backoff until the give-up deadline, which tells the user.
      misses++;
      attempt++;
      return void setTimeout(tick, Math.min(30_000, 5000 * misses));
    }
    setTimeout(tick, POLL_MS[Math.min(attempt++, POLL_MS.length - 1)]);
  };
  setTimeout(tick, POLL_MS[0]);
}
