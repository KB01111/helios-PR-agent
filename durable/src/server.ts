import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { createHash, timingSafeEqual } from "node:crypto";
import type { Runner } from "./runner.ts";

const RUN_ID = /^[A-Za-z0-9_.:-]{1,128}$/;
const WORKFLOW_TASK_ID = /^[A-Za-z0-9_.:/#-]{1,256}$/;

function isValidRunId(id: unknown): id is string {
  return typeof id === "string" && RUN_ID.test(id) && !id.includes("..");
}

function isValidWorkflowTaskId(id: unknown): id is string {
  return typeof id === "string" && WORKFLOW_TASK_ID.test(id) && !id.includes("..");
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Constant-time, constant-length comparison using SHA-256 digests so token length does not leak. */
function safeEqual(a: string, b: string): boolean {
  const ah = createHash("sha256").update(a, "utf8").digest();
  const bh = createHash("sha256").update(b, "utf8").digest();
  return timingSafeEqual(ah, bh);
}

class BodyTooLargeError extends Error {
  constructor() {
    super("body too large");
  }
}

function send(res: ServerResponse, status: number, body: unknown): void {
  const text = JSON.stringify(body);
  res.writeHead(status, { "content-type": "application/json", "content-length": Buffer.byteLength(text) });
  res.end(text);
}

async function readJson(req: IncomingMessage, limit = 4096): Promise<unknown> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += (chunk as Buffer).length;
    if (size > limit) throw new BodyTooLargeError();
    chunks.push(chunk as Buffer);
  }
  return chunks.length ? JSON.parse(Buffer.concat(chunks).toString("utf8")) : {};
}

/**
 * Tiny HTTP front door for the Python backend. Only /healthz is open; everything else needs the shared bearer token,
 * and the server refuses to start without one so a misconfigured deploy can never expose job submission.
 */
export function createApi(runner: Runner, token: string, backendStatus: () => string = () => "unknown"): Server {
  const trimmedToken = typeof token === "string" ? token.trim() : "";
  if (!trimmedToken) throw new Error("PI_DURABLE_TOKEN is required");
  const server = createServer(async (req, res) => {
    try {
      const url = new URL(req.url ?? "/", "http://localhost");
      if (req.method === "GET" && url.pathname === "/healthz") return send(res, 200, { ok: true, backend: backendStatus() });

      const presented = /^Bearer (.+)$/.exec(req.headers.authorization ?? "")?.[1] ?? "";
      if (!safeEqual(presented, trimmedToken)) return send(res, 401, { error: "unauthorized" });

      if (req.method === "GET" && url.pathname === "/v1/stats") return send(res, 200, await runner.stats());

      if (req.method === "POST" && url.pathname === "/v1/runs") {
        let rawBody: unknown;
        try {
          rawBody = await readJson(req);
        } catch (err) {
          if (err instanceof BodyTooLargeError) return send(res, 413, { error: "payload too large" });
          return send(res, 400, { error: "bad run_id" });
        }
        if (!isPlainObject(rawBody)) return send(res, 400, { error: "bad run_id" });
        const body = rawBody as { run_id?: unknown; max_age_s?: unknown };
        if (!isValidRunId(body.run_id)) return send(res, 400, { error: "bad run_id" });
        // The backend owns the deadline, so the two sides can never disagree. Clamped to a sane range.
        const age = typeof body.max_age_s === "number" && Number.isFinite(body.max_age_s) ? body.max_age_s : undefined;
        const maxAgeMs = age === undefined ? undefined : Math.min(Math.max(age, 60), 7 * 86_400) * 1000;
        const out = await runner.submit(body.run_id, maxAgeMs);
        return send(res, 202, { task_id: out.taskId, duplicate: out.duplicate });
      }

      const cancel = /^\/v1\/runs\/([^/]+)\/cancel$/.exec(url.pathname);
      if (req.method === "POST" && cancel) {
        let runId: string;
        try {
          runId = decodeURIComponent(cancel[1] ?? "");
        } catch {
          return send(res, 400, { error: "bad run_id" });
        }
        if (!isValidRunId(runId)) return send(res, 400, { error: "bad run_id" });
        return send(res, 200, { cancelled: await runner.cancel(runId) });
      }

      if (req.method === "POST" && url.pathname === "/v1/workflows") {
        let rawBody: unknown;
        try {
          rawBody = await readJson(req);
        } catch (err) {
          if (err instanceof BodyTooLargeError) return send(res, 413, { error: "payload too large" });
          return send(res, 400, { error: "bad task_id" });
        }
        if (!isPlainObject(rawBody)) return send(res, 400, { error: "bad task_id" });
        const body = rawBody as { task_id?: unknown; max_age_s?: unknown };
        if (!isValidWorkflowTaskId(body.task_id)) return send(res, 400, { error: "bad task_id" });
        const age = typeof body.max_age_s === "number" && Number.isFinite(body.max_age_s) ? body.max_age_s : undefined;
        const maxAgeMs = age === undefined ? undefined : Math.min(Math.max(age, 60), 7 * 86_400) * 1000;
        const out = await runner.submitWorkflow(body.task_id, maxAgeMs);
        return send(res, 202, { task_id: out.taskId, duplicate: out.duplicate });
      }

      const wfCancel = /^\/v1\/workflows\/([^/]+)\/cancel$/.exec(url.pathname);
      if (req.method === "POST" && wfCancel) {
        let taskId: string;
        try {
          taskId = decodeURIComponent(wfCancel[1] ?? "");
        } catch {
          return send(res, 400, { error: "bad task_id" });
        }
        if (!isValidWorkflowTaskId(taskId)) return send(res, 400, { error: "bad task_id" });
        return send(res, 200, { cancelled: await runner.cancelWorkflow(taskId) });
      }

      return send(res, 404, { error: "not found" });
    } catch (err) {
      console.error("durable api error:", err instanceof Error ? err.message : err);
      return send(res, 500, { error: "internal error" });
    }
  });
  server.headersTimeout = 10_000;
  server.requestTimeout = 15_000;
  return server;
}
