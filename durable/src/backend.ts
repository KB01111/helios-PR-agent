/** What the Python backend says about a run when asked to make sure it is being executed. */
export type EnsureState =
  | "started" // this call claimed the run and began executing it
  | "running" // another worker holds a live lease
  | "busy" // the backend's local queue is full; try again later
  | "done" // the run reached a terminal status
  | "failed" // the run is terminal and failed (the backend already recorded why)
  | "missing"; // no such run or no stored job payload: nothing to execute

/** What the Python backend says when asked to advance a durable workflow task. */
export type WorkflowTickState =
  | "started"
  | "running"
  | "busy"
  | "waiting"
  | "done"
  | "stopped"
  | "failed"
  | "missing"
  | "superseded"
  | "cancelled";

export interface BackendClient {
  /** Idempotent. Throws on a transport error or a non-2xx reply, which the task treats as transient. */
  ensure(runId: string): Promise<EnsureState>;
  /** Tell the backend this job was abandoned so it marks the run failed instead of leaving it queued. */
  giveUp(runId: string, reason: string): Promise<void>;
  /** Advance a durable workflow task by one tick. Throws on transport or non-2xx error. */
  tickWorkflow?(taskId: string): Promise<WorkflowTickState>;
  /** Tell the backend a durable workflow task was abandoned after deadline or repeated transport errors. */
  giveUpWorkflow?(taskId: string, reason: string): Promise<void>;
  /** Can this worker reach the backend and authenticate? Never throws. */
  check(): Promise<BackendStatus>;
}

export type BackendStatus = "ok" | "unauthorized" | "unreachable";

const STATES: ReadonlySet<string> = new Set(["started", "running", "busy", "done", "failed", "missing"]);
const WORKFLOW_STATES: ReadonlySet<string> = new Set([
  "started",
  "running",
  "busy",
  "waiting",
  "done",
  "stopped",
  "failed",
  "missing",
  "superseded",
  "cancelled",
]);

export function httpBackend(baseUrl: string, token: string, timeoutMs = 15_000): BackendClient {
  const parsed = new URL(baseUrl);
  if ((parsed.protocol !== "https:" && parsed.protocol !== "http:") || parsed.username || parsed.password || parsed.search || parsed.hash) {
    throw new Error("invalid BACKEND_URL");
  }
  const base = baseUrl.trim().replace(/\/+$/, "");
  const effectiveTimeout = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : 15_000;

  async function post(path: string, body?: unknown, expectJson = true): Promise<unknown> {
    const res = await fetch(`${base}${path}`, {
      method: "POST",
      headers: { authorization: `Bearer ${token}`, "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      redirect: "manual",
      signal: AbortSignal.timeout(effectiveTimeout),
    });
    if (!res.ok) throw new Error(`backend ${path} -> HTTP ${res.status}`);
    if (!expectJson) {
      try {
        await res.text();
      } catch {
        // Ignore body drain errors on fire-and-forget 2xx responses.
      }
      return undefined;
    }
    return res.json();
  }
  return {
    async ensure(runId) {
      const data = (await post(`/internal/durable/runs/${encodeURIComponent(runId)}/ensure`)) as { state?: unknown };
      if (typeof data?.state !== "string" || !STATES.has(data.state)) {
        throw new Error(`backend returned an unknown state: ${String(data?.state)}`);
      }
      return data.state as EnsureState;
    },
    async tickWorkflow(taskId) {
      const data = (await post(`/internal/durable/workflows/${encodeURIComponent(taskId)}/tick`)) as { state?: unknown };
      if (typeof data?.state !== "string" || !WORKFLOW_STATES.has(data.state)) {
        throw new Error(`backend returned an unknown workflow state: ${String(data?.state)}`);
      }
      return data.state as WorkflowTickState;
    },
    async check() {
      try {
        // An unknown run id is answered "missing" once the token is accepted, so this has no side effects.
        const res = await fetch(`${base}/internal/durable/runs/_handshake/ensure`, {
          method: "POST",
          headers: { authorization: `Bearer ${token}` },
          redirect: "manual",
          signal: AbortSignal.timeout(effectiveTimeout),
        });
        if (res.status === 401 || res.status === 403) return "unauthorized";
        return res.ok ? "ok" : "unreachable";
      } catch {
        return "unreachable";
      }
    },
    async giveUp(runId, reason) {
      await post(`/internal/durable/runs/${encodeURIComponent(runId)}/give-up`, { reason }, false);
    },
    async giveUpWorkflow(taskId, reason) {
      await post(`/internal/durable/workflows/${encodeURIComponent(taskId)}/give-up`, { reason }, false);
    },
  };
}
