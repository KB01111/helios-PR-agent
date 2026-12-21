import { BACKGROUND_CONTEXT } from "@earendil-works/chord/context";
import { createModels } from "@earendil-works/pi-ai/models";
import { createRegistry, defineExtension, Harness } from "@earendil-works/pi-durable";
import type { Storage } from "@earendil-works/pi-durable";
import type { BackendClient } from "./backend.ts";
import {
  createDispatchTask,
  createWorkflowTickTask,
  DEFAULT_TUNING,
  DISPATCH_TASK_NAME,
  WORKFLOW_TICK_TASK_NAME,
} from "./task.ts";
import type { DispatchInput, DispatchTuning, WorkflowTickInput } from "./task.ts";

const context = BACKGROUND_CONTEXT;

export interface RunnerOptions {
  readonly storage: Storage;
  readonly backend: BackendClient;
  /** A job older than this is abandoned and the backend fails the run. */
  readonly maxAgeMs?: number;
  readonly tuning?: DispatchTuning;
  readonly now?: () => number;
}

export interface Runner {
  /** Idempotent per runId: a repeat while the job is live returns the same task. */
  submit(runId: string, maxAgeMs?: number): Promise<{ taskId: string; duplicate: boolean }>;
  /** Abort a live job. The backend run itself is left alone. */
  cancel(runId: string): Promise<boolean>;
  /** Idempotent per workflow taskId: a repeat while live returns the same durable task. */
  submitWorkflow(taskId: string, maxAgeMs?: number): Promise<{ taskId: string; duplicate: boolean }>;
  /** Abort a live durable workflow tick job. */
  cancelWorkflow(taskId: string): Promise<boolean>;
  stats(): Promise<{ live: number; sleeping: number; pending: number; running: number; runs: number; workflows: number }>;
  close(): Promise<void>;
}

const SIX_HOURS = 6 * 60 * 60 * 1000;

/** Open (or reopen after a crash) the durable store and resume every unfinished dispatch or workflow job. */
export async function openRunner(options: RunnerOptions): Promise<Runner> {
  const now = options.now ?? Date.now;
  const tuning = options.tuning ?? DEFAULT_TUNING;
  const task = createDispatchTask(options.backend, tuning);
  const workflowTask = createWorkflowTickTask(options.backend, tuning);
  const registry = createRegistry();
  registry.install(defineExtension({ name: "pragent", tasks: [task, workflowTask] }));

  // No model is ever called: the harness is used purely as a durable task scheduler.
  const harness = await Harness.open(options.storage, { models: createModels(), registry, now }, context);
  const root = await harness.root(context);
  harness.resume(); // continue whatever the previous process left unfinished

  const liveAllFor = async (runId: string) => {
    const snapshot = await harness.inspect(context);
    return snapshot.tasks.filter(
      (t) => t.record.kind === DISPATCH_TASK_NAME && (t.record.input as { runId?: string } | null)?.runId === runId,
    );
  };

  const liveAllWorkflowsFor = async (workflowTaskId: string) => {
    const snapshot = await harness.inspect(context);
    return snapshot.tasks.filter(
      (t) =>
        t.record.kind === WORKFLOW_TICK_TASK_NAME &&
        (t.record.input as { taskId?: string } | null)?.taskId === workflowTaskId,
    );
  };

  // Serialize check+create per key so concurrent submissions cannot create duplicate live tasks.
  const inflight = new Map<string, Promise<unknown>>();
  let closed = false;
  const resolveMaxAgeMs = (maxAgeMs?: number): number => {
    if (typeof maxAgeMs === "number" && Number.isFinite(maxAgeMs) && maxAgeMs > 0) return maxAgeMs;
    if (typeof options.maxAgeMs === "number" && Number.isFinite(options.maxAgeMs) && options.maxAgeMs > 0) {
      return options.maxAgeMs;
    }
    return SIX_HOURS;
  };
  const serialize = async <T>(key: string, fn: () => Promise<T>): Promise<T> => {
    const prev = inflight.get(key) ?? Promise.resolve();
    const run = prev.catch(() => undefined).then(fn);
    inflight.set(key, run);
    try {
      return await run;
    } finally {
      if (inflight.get(key) === run) {
        inflight.delete(key);
      }
    }
  };

  return {
    async submit(runId, maxAgeMs) {
      if (closed) throw new Error("runner is closed");
      return serialize(`run:${runId}`, async () => {
        if (closed) throw new Error("runner is closed");
        const existing = (await liveAllFor(runId))[0];
        if (existing) return { taskId: String(existing.record.id), duplicate: true };
        const input: DispatchInput = { runId, deadline: now() + resolveMaxAgeMs(maxAgeMs) };
        const taskId = await root.commit(
          (tx) => tx.createTask(task, input, { ownership: { kind: "conversation" }, background: true }),
          context,
        );
        harness.resume();
        return { taskId: String(taskId), duplicate: false };
      });
    },
    async cancel(runId) {
      if (closed) return false;
      return serialize(`run:${runId}`, async () => {
        if (closed) return false;
        const matches = await liveAllFor(runId);
        if (matches.length === 0) return false;
        for (const match of matches) {
          await harness.abortTask(match.record.id, context);
        }
        return true;
      });
    },
    async submitWorkflow(workflowTaskId, maxAgeMs) {
      if (closed) throw new Error("runner is closed");
      return serialize(`wf:${workflowTaskId}`, async () => {
        if (closed) throw new Error("runner is closed");
        const existing = (await liveAllWorkflowsFor(workflowTaskId))[0];
        if (existing) return { taskId: String(existing.record.id), duplicate: true };
        const input: WorkflowTickInput = {
          taskId: workflowTaskId,
          deadline: now() + resolveMaxAgeMs(maxAgeMs),
        };
        const durableTaskId = await root.commit(
          (tx) => tx.createTask(workflowTask, input, { ownership: { kind: "conversation" }, background: true }),
          context,
        );
        harness.resume();
        return { taskId: String(durableTaskId), duplicate: false };
      });
    },
    async cancelWorkflow(workflowTaskId) {
      if (closed) return false;
      return serialize(`wf:${workflowTaskId}`, async () => {
        if (closed) return false;
        const matches = await liveAllWorkflowsFor(workflowTaskId);
        if (matches.length === 0) return false;
        for (const match of matches) {
          await harness.abortTask(match.record.id, context);
        }
        return true;
      });
    },
    async stats() {
      const snapshot = await harness.inspect(context);
      const runs = snapshot.tasks.filter((t) => t.record.kind === DISPATCH_TASK_NAME);
      const workflows = snapshot.tasks.filter((t) => t.record.kind === WORKFLOW_TICK_TASK_NAME);
      const mine = [...runs, ...workflows];
      const count = (kind: string) => mine.filter((t) => t.state.kind === kind).length;
      return {
        live: mine.length,
        sleeping: count("sleeping"),
        pending: count("pending"),
        running: count("running"),
        runs: runs.length,
        workflows: workflows.length,
      };
    },
    async close() {
      if (closed) return;
      closed = true;
      await harness.close(context);
    },
  };
}
