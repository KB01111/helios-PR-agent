import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import type { BackendClient, EnsureState, WorkflowTickState } from "../src/backend.ts";
import { openRunner } from "../src/runner.ts";
import { createApi } from "../src/server.ts";

const tuning = { pollMs: 20, maxErrors: 3, backoffMs: () => 20 };

function fakeBackend(script: (runId: string, call: number) => EnsureState | Error, giveUpFailures = 0) {
  const calls = new Map<string, number>();
  const giveUps: string[] = [];
  let failuresLeft = giveUpFailures;
  const client: BackendClient = {
    async ensure(runId) {
      const n = (calls.get(runId) ?? 0) + 1;
      calls.set(runId, n);
      const out = script(runId, n);
      if (out instanceof Error) throw out;
      return out;
    },
    async giveUp(runId) {
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        throw new Error("backend still down");
      }
      giveUps.push(runId);
    },
    async check() {
      return "ok";
    },
  };
  return { client, calls, giveUps };
}

async function until(check: () => Promise<boolean>, ms = 5000): Promise<void> {
  const end = Date.now() + ms;
  while (Date.now() < end) {
    if (await check()) return;
    await new Promise((r) => setTimeout(r, 25));
  }
  throw new Error("timed out");
}

function tmpDb() {
  const dir = mkdtempSync(join(tmpdir(), "pi-durable-"));
  return { path: join(dir, "d.sqlite"), cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

test("polls until the backend reports the run done", async () => {
  const db = tmpDb();
  const backend = fakeBackend((_id, n) => (n < 3 ? "running" : "done"));
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    await runner.submit("run-1");
    await until(async () => (await runner.stats()).live === 0);
    assert.equal(backend.calls.get("run-1"), 3);
    assert.deepEqual(backend.giveUps, []);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("a repeated submit for a live run is a duplicate", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => "running");
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    const first = await runner.submit("run-dup");
    const second = await runner.submit("run-dup");
    assert.equal(second.duplicate, true);
    assert.equal(second.taskId, first.taskId);
    assert.equal(await runner.cancel("run-dup"), true);
    await until(async () => (await runner.stats()).live === 0);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("a job survives a restart of the worker and finishes on the next process", async () => {
  const db = tmpDb();
  const down = fakeBackend(() => "running");
  const first = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: down.client, tuning });
  await first.submit("run-crash");
  await until(async () => (down.calls.get("run-crash") ?? 0) >= 1);
  await first.close(); // the process goes away with the job unfinished

  const up = fakeBackend(() => "done");
  const second = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: up.client, tuning });
  try {
    await until(async () => (await second.stats()).live === 0);
    assert.ok((up.calls.get("run-crash") ?? 0) >= 1, "the reopened worker resumed the job");
  } finally {
    await second.close();
    db.cleanup();
  }
});

test("gives up and tells the backend after repeated transport errors", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => new Error("connection refused"));
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    await runner.submit("run-down");
    await until(async () => (await runner.stats()).live === 0);
    assert.deepEqual(backend.giveUps, ["run-down"]);
    assert.equal(backend.calls.get("run-down"), 3);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("a failed give-up notification is retried until the backend accepts it", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => new Error("connection refused"), 2);
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    await runner.submit("run-retry-giveup");
    await until(async () => (await runner.stats()).live === 0);
    assert.deepEqual(backend.giveUps, ["run-retry-giveup"], "the run is eventually failed on the backend, not left queued");
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("the job deadline comes from the backend's max_age_s and is clamped", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => "running");
  let clock = 1_000_000;
  const runner = await openRunner({
    storage: await openNodeSqliteStorage(db.path),
    backend: backend.client,
    tuning,
    now: () => clock,
  });
  const server = createApi(runner, "s3cret", () => "ok");
  await new Promise<void>((r) => server.listen(0, r));
  const { port } = server.address() as { port: number };
  try {
    const headers = { authorization: "Bearer s3cret", "content-type": "application/json" };
    const post = (run_id: string, max_age_s: number) =>
      fetch(`http://127.0.0.1:${port}/v1/runs`, { method: "POST", headers, body: JSON.stringify({ run_id, max_age_s }) });
    assert.equal((await post("short-job", 5)).status, 202); // clamped up to 60 s
    await until(async () => (backend.calls.get("short-job") ?? 0) >= 1);
    clock += 61_000; // past the clamped deadline: the worker tells the backend to fail it
    await until(async () => backend.giveUps.includes("short-job"));
    const health = await (await fetch(`http://127.0.0.1:${port}/healthz`)).json();
    assert.deepEqual(health, { ok: true, backend: "ok" });
  } finally {
    server.close();
    await runner.close();
    db.cleanup();
  }
});

test("the http api requires the bearer token and validates run ids", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => "done");
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  const server = createApi(runner, "s3cret");
  await new Promise<void>((r) => server.listen(0, r));
  const { port } = server.address() as { port: number };
  const call = (path: string, init: RequestInit = {}) => fetch(`http://127.0.0.1:${port}${path}`, init);
  try {
    assert.equal((await call("/healthz")).status, 200);
    assert.equal((await call("/v1/stats")).status, 401);
    const headers = { authorization: "Bearer s3cret", "content-type": "application/json" };
    const bad = await call("/v1/runs", { method: "POST", headers, body: JSON.stringify({ run_id: "../x" }) });
    assert.equal(bad.status, 400);
    const ok = await call("/v1/runs", { method: "POST", headers, body: JSON.stringify({ run_id: "run-http" }) });
    assert.equal(ok.status, 202);
  } finally {
    server.close();
    await runner.close();
    db.cleanup();
  }
  assert.throws(() => createApi(runner, ""), /PI_DURABLE_TOKEN/);
});

function fakeWorkflowBackend(
  script: (taskId: string, call: number) => WorkflowTickState | Error,
  giveUpFailures = 0,
) {
  const calls = new Map<string, number>();
  const giveUps: Array<{ taskId: string; reason: string }> = [];
  let failuresLeft = giveUpFailures;
  const client: BackendClient = {
    async ensure() {
      return "done";
    },
    async giveUp() {},
    async tickWorkflow(taskId) {
      const n = (calls.get(taskId) ?? 0) + 1;
      calls.set(taskId, n);
      const out = script(taskId, n);
      if (out instanceof Error) throw out;
      return out;
    },
    async giveUpWorkflow(taskId, reason) {
      if (failuresLeft > 0) {
        failuresLeft -= 1;
        throw new Error("backend still down");
      }
      giveUps.push({ taskId, reason });
    },
    async check() {
      return "ok";
    },
  };
  return { client, calls, giveUps };
}

test("workflow-tick polls through active states and terminates cleanly", async () => {
  const db = tmpDb();
  const sequence: WorkflowTickState[] = ["started", "running", "busy", "waiting", "done"];
  const backend = fakeWorkflowBackend((_id, n) => sequence[Math.min(n - 1, sequence.length - 1)]!);
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    const first = await runner.submitWorkflow("wf-1");
    assert.equal(first.duplicate, false);
    await until(async () => (await runner.stats()).live === 0);
    assert.equal(backend.calls.get("wf-1"), 5);
    assert.deepEqual(backend.giveUps, []);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("workflow-tick terminates on superseded and cancelled states", async () => {
  const db = tmpDb();
  const backend = fakeWorkflowBackend((id, n) => {
    if (id === "wf-sup") return n < 2 ? "waiting" : "superseded";
    return n < 2 ? "running" : "cancelled";
  });
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    await runner.submitWorkflow("wf-sup");
    await runner.submitWorkflow("wf-can");
    await until(async () => (await runner.stats()).live === 0);
    assert.equal(backend.calls.get("wf-sup"), 2);
    assert.equal(backend.calls.get("wf-can"), 2);
    assert.deepEqual(backend.giveUps, []);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("workflow-tick survives worker restart and completes on reopened runner", async () => {
  const db = tmpDb();
  const firstBackend = fakeWorkflowBackend(() => "waiting");
  const first = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: firstBackend.client, tuning });
  await first.submitWorkflow("wf-restart");
  await until(async () => (firstBackend.calls.get("wf-restart") ?? 0) >= 1);
  await first.close();

  const secondBackend = fakeWorkflowBackend(() => "done");
  const second = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: secondBackend.client, tuning });
  try {
    await until(async () => (await second.stats()).live === 0);
    assert.ok((secondBackend.calls.get("wf-restart") ?? 0) >= 1, "reopened worker resumed workflow-tick");
  } finally {
    await second.close();
    db.cleanup();
  }
});

test("workflow-tick gives up after repeated transport errors", async () => {
  const db = tmpDb();
  const backend = fakeWorkflowBackend(() => new Error("connection reset"));
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    await runner.submitWorkflow("wf-down");
    await until(async () => (await runner.stats()).live === 0);
    assert.equal(backend.calls.get("wf-down"), 3);
    assert.equal(backend.giveUps.length, 1);
    assert.equal(backend.giveUps[0]?.taskId, "wf-down");
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("http workflow endpoints support submission, deduplication, validation, and cancellation", async () => {
  const db = tmpDb();
  const backend = fakeWorkflowBackend(() => "waiting");
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  const server = createApi(runner, "s3cret");
  await new Promise<void>((r) => server.listen(0, r));
  const { port } = server.address() as { port: number };
  const headers = { authorization: "Bearer s3cret", "content-type": "application/json" };
  const call = (path: string, init: RequestInit = {}) => fetch(`http://127.0.0.1:${port}${path}`, init);
  try {
    assert.equal((await call("/v1/workflows", { method: "POST", body: JSON.stringify({ task_id: "wf-noauth" }) })).status, 401);
    const bad = await call("/v1/workflows", { method: "POST", headers, body: JSON.stringify({ task_id: "../evil" }) });
    assert.equal(bad.status, 400);

    const firstRes = await call("/v1/workflows", { method: "POST", headers, body: JSON.stringify({ task_id: "wf-http-1", max_age_s: 120 }) });
    assert.equal(firstRes.status, 202);
    const firstBody = (await firstRes.json()) as { task_id: string; duplicate: boolean };
    assert.equal(firstBody.duplicate, false);

    const dupRes = await call("/v1/workflows", { method: "POST", headers, body: JSON.stringify({ task_id: "wf-http-1" }) });
    assert.equal(dupRes.status, 202);
    const dupBody = (await dupRes.json()) as { task_id: string; duplicate: boolean };
    assert.equal(dupBody.duplicate, true);
    assert.equal(dupBody.task_id, firstBody.task_id);

    const cancelRes = await call("/v1/workflows/wf-http-1/cancel", { method: "POST", headers });
    assert.equal(cancelRes.status, 200);
    assert.deepEqual(await cancelRes.json(), { cancelled: true });
    await until(async () => (await runner.stats()).live === 0);

    const cancelAgain = await call("/v1/workflows/wf-http-1/cancel", { method: "POST", headers });
    assert.equal(cancelAgain.status, 200);
    assert.deepEqual(await cancelAgain.json(), { cancelled: false });
  } finally {
    server.close();
    await runner.close();
    db.cleanup();
  }
});

test("http api rejects traversal run_ids, oversized bodies with 413, whitespace tokens, and hides internal errors", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => "done");
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  assert.throws(() => createApi(runner, "   "), /PI_DURABLE_TOKEN/);

  const failingRunner = {
    ...runner,
    async stats() {
      throw new Error("sqlite internal path /secret/db.sqlite failed");
    },
  };
  const server = createApi(failingRunner, "s3cret");
  await new Promise<void>((r) => server.listen(0, r));
  const { port } = server.address() as { port: number };
  const headers = { authorization: "Bearer s3cret", "content-type": "application/json" };
  const call = (path: string, init: RequestInit = {}) => fetch(`http://127.0.0.1:${port}${path}`, init);
  try {
    // Traversal in run_id (.. inside allowed charset) must be rejected.
    const dotRun = await call("/v1/runs", { method: "POST", headers, body: JSON.stringify({ run_id: "a..b" }) });
    assert.equal(dotRun.status, 400);
    // Oversized body returns 413.
    const huge = await call("/v1/runs", {
      method: "POST",
      headers,
      body: JSON.stringify({ run_id: "r1", pad: "x".repeat(5000) }),
    });
    assert.equal(huge.status, 413);
    // Internal 500 error does not leak raw error message.
    const errRes = await call("/v1/stats", { headers });
    assert.equal(errRes.status, 500);
    assert.deepEqual(await errRes.json(), { error: "internal error" });
  } finally {
    server.close();
    await runner.close();
    await runner.close(); // idempotent double close
    await assert.rejects(runner.submit("after-close"), /closed/);
    db.cleanup();
  }
});

test("unknown backend states count as errors and eventually give up instead of polling forever", async () => {
  const db = tmpDb();
  const backend = fakeBackend(() => "bogus-state" as unknown as EnsureState);
  const runner = await openRunner({ storage: await openNodeSqliteStorage(db.path), backend: backend.client, tuning });
  try {
    // NaN maxAgeMs falls back cleanly to default deadline rather than creating a never-expiring job.
    await runner.submit("run-bogus", Number.NaN);
    await until(async () => (await runner.stats()).live === 0);
    assert.equal(backend.calls.get("run-bogus"), 3);
    assert.deepEqual(backend.giveUps, ["run-bogus"]);
  } finally {
    await runner.close();
    db.cleanup();
  }
});

test("httpBackend rejects unsafe URLs, sets redirect: manual, and accepts empty 204 on giveUp", async () => {
  const { httpBackend } = await import("../src/backend.ts");
  assert.throws(() => httpBackend("https://user:pass@backend.example", "tok"), /invalid BACKEND_URL/);
  assert.throws(() => httpBackend("ftp://backend.example", "tok"), /invalid BACKEND_URL/);

  const calls: Array<{ url: string; init: RequestInit | undefined }> = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    if (String(url).endsWith("/give-up")) {
      return new Response(null, { status: 204 });
    }
    return new Response(null, { status: 403 });
  };
  try {
    const client = httpBackend("https://backend.example", "tok");
    await client.giveUp("r1", "deadline");
    assert.equal(calls[0]?.init?.redirect, "manual");
    assert.equal(await client.check(), "unauthorized");
    assert.equal(calls[1]?.init?.redirect, "manual");
  } finally {
    globalThis.fetch = origFetch;
  }
});
