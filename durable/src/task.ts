import { defineTask } from "@earendil-works/pi-durable";
import type { BackendClient } from "./backend.ts";

export interface DispatchInput {
  readonly runId: string;
  /** Epoch ms after which the job is abandoned and the backend is told to fail the run. */
  readonly deadline: number;
}

/** `giveUp` is set once the job decided to abandon the run; the notification is retried until the backend accepts it. */
export type DispatchState = { readonly phase: "ensure"; readonly errors: number; readonly giveUp?: string };

export type DispatchResult = { readonly status: "done" | "failed" | "missing" | "gave_up" | "aborted" };

export interface DispatchTuning {
  /** Delay between checks while the backend is executing the run. */
  readonly pollMs: number;
  /** Consecutive transport failures tolerated before giving up. */
  readonly maxErrors: number;
  /** Backoff after transport failure number `errors` (1-based). */
  readonly backoffMs: (errors: number) => number;
}

export const DEFAULT_TUNING: DispatchTuning = {
  pollMs: 5_000,
  maxErrors: 12,
  backoffMs: (errors) => Math.min(5_000 * 2 ** (errors - 1), 5 * 60_000),
};

/** After the deadline, how long to keep retrying a failed give-up notification before the job ends anyway. */
const GIVE_UP_GRACE_MS = 24 * 60 * 60 * 1000;

function safeDelayMs(ms: number, fallback = 5_000): number {
  return Number.isFinite(ms) && ms >= 0 ? ms : fallback;
}

export const DISPATCH_TASK_NAME = "pragent.dispatch-run";
export const WORKFLOW_TICK_TASK_NAME = "pragent.workflow-tick";

export interface WorkflowTickInput {
  readonly taskId: string;
  /** Epoch ms after which the workflow tick job is abandoned and the backend is notified. */
  readonly deadline: number;
}

export type WorkflowTickTaskState = {
  readonly phase: "tick";
  readonly errors: number;
  readonly giveUp?: string;
};

export type WorkflowTickResult = {
  readonly status: "done" | "stopped" | "failed" | "missing" | "superseded" | "cancelled" | "gave_up" | "aborted";
};

/**
 * One durable task per PR Agent run. It owns *delivery*, not the review itself: it keeps asking the backend to make
 * sure the run is executing until the run is terminal, and survives restarts of either side. The backend's `ensure` is
 * idempotent and lease based, so a replayed phase never starts a second review.
 */
export function createDispatchTask(backend: BackendClient, tuning: DispatchTuning = DEFAULT_TUNING) {
  return defineTask<DispatchInput, DispatchState, DispatchResult>({
    name: DISPATCH_TASK_NAME,
    version: 1,
    initial: () => ({ phase: "ensure", errors: 0 }),
    phases: {
      ensure: async (task, runtime, context) => {
        const { runId, deadline } = task.input;
        const errors = task.state.checkpoint.errors;
        const done = (result: DispatchResult) =>
          runtime.commit(() => ({ status: "terminal", outcome: { status: "completed", result } }), context);

        const abandon = task.state.checkpoint.giveUp ?? (runtime.now() >= deadline ? "durable job exceeded its deadline" : undefined);
        if (abandon !== undefined) {
          try {
            await backend.giveUp(runId, abandon);
            return done({ status: "gave_up" });
          } catch {
            // Do not end the task with the run still queued: keep retrying the notification, but not forever.
            if (runtime.now() >= deadline + GIVE_UP_GRACE_MS) return done({ status: "gave_up" });
            const next = errors + 1;
            return runtime.sleepUntil(runtime.now() + safeDelayMs(tuning.backoffMs(next)), { phase: "ensure", errors: next, giveUp: abandon }, context);
          }
        }

        const recordError = () => {
          const next = errors + 1;
          const delay = safeDelayMs(tuning.backoffMs(next));
          if (next >= tuning.maxErrors) {
            // Decide to abandon now; the next invocation delivers the notification (and retries it if that fails too).
            return runtime.sleepUntil(
              runtime.now() + delay,
              { phase: "ensure", errors: next, giveUp: "backend unreachable from the durable worker" },
              context,
            );
          }
          return runtime.sleepUntil(runtime.now() + delay, { phase: "ensure", errors: next }, context);
        };

        let state;
        try {
          state = await backend.ensure(runId);
        } catch {
          return recordError();
        }

        switch (state) {
          case "done":
            return done({ status: "done" });
          case "failed":
            return done({ status: "failed" });
          case "missing":
            return done({ status: "missing" });
          case "started":
          case "running":
          case "busy":
            return runtime.sleepUntil(runtime.now() + safeDelayMs(tuning.pollMs), { phase: "ensure", errors: 0 }, context);
          default:
            // Unknown/malformed state must not reset errors or poll forever.
            return recordError();
        }
      },
    },
    abort: (_task, runtime, context) =>
      runtime.commit(() => ({ status: "terminal", outcome: { status: "completed", result: { status: "aborted" } } }), context),
  });
}

/**
 * One durable tick task per Helios workflow task. Polls `backend.tickWorkflow(taskId)`
 * while the workflow reports started | running | busy | waiting, terminates on
 * done | failed | missing | superseded | cancelled, and invokes `backend.giveUpWorkflow`
 * after repeated transport failures or deadline expiry.
 */
export function createWorkflowTickTask(backend: BackendClient, tuning: DispatchTuning = DEFAULT_TUNING) {
  return defineTask<WorkflowTickInput, WorkflowTickTaskState, WorkflowTickResult>({
    name: WORKFLOW_TICK_TASK_NAME,
    version: 1,
    initial: () => ({ phase: "tick", errors: 0 }),
    phases: {
      tick: async (task, runtime, context) => {
        const { taskId, deadline } = task.input;
        const errors = task.state.checkpoint.errors;
        const done = (result: WorkflowTickResult) =>
          runtime.commit(() => ({ status: "terminal", outcome: { status: "completed", result } }), context);

        const abandon =
          task.state.checkpoint.giveUp ??
          (runtime.now() >= deadline ? "durable workflow exceeded its deadline" : undefined);
        if (abandon !== undefined) {
          try {
            if (backend.giveUpWorkflow) {
              await backend.giveUpWorkflow(taskId, abandon);
            }
            return done({ status: "gave_up" });
          } catch {
            if (runtime.now() >= deadline + GIVE_UP_GRACE_MS) return done({ status: "gave_up" });
            const next = errors + 1;
            return runtime.sleepUntil(
              runtime.now() + safeDelayMs(tuning.backoffMs(next)),
              { phase: "tick", errors: next, giveUp: abandon },
              context,
            );
          }
        }

        const recordError = () => {
          const next = errors + 1;
          const delay = safeDelayMs(tuning.backoffMs(next));
          if (next >= tuning.maxErrors) {
            return runtime.sleepUntil(
              runtime.now() + delay,
              { phase: "tick", errors: next, giveUp: "backend unreachable from the durable worker" },
              context,
            );
          }
          return runtime.sleepUntil(
            runtime.now() + delay,
            { phase: "tick", errors: next },
            context,
          );
        };

        let state;
        try {
          if (!backend.tickWorkflow) {
            throw new Error("backend client does not implement tickWorkflow");
          }
          state = await backend.tickWorkflow(taskId);
        } catch {
          return recordError();
        }

        switch (state) {
          case "done":
            return done({ status: "done" });
          case "stopped":
            return done({ status: "stopped" });
          case "failed":
            return done({ status: "failed" });
          case "missing":
            return done({ status: "missing" });
          case "superseded":
            return done({ status: "superseded" });
          case "cancelled":
            return done({ status: "cancelled" });
          case "started":
          case "running":
          case "busy":
          case "waiting":
            return runtime.sleepUntil(
              runtime.now() + safeDelayMs(tuning.pollMs),
              { phase: "tick", errors: 0 },
              context,
            );
          default:
            // Unknown/malformed workflow state must not reset errors or poll forever.
            return recordError();
        }
      },
    },
    abort: (_task, runtime, context) =>
      runtime.commit(() => ({ status: "terminal", outcome: { status: "completed", result: { status: "aborted" } } }), context),
  });
}
