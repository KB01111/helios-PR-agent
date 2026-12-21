import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { httpBackend } from "./backend.ts";
import type { BackendStatus } from "./backend.ts";
import { openRunner } from "./runner.ts";
import { createApi } from "./server.ts";

function need(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) {
    console.error(`${name} is required`);
    process.exit(1);
  }
  return value;
}

const token = need("PI_DURABLE_TOKEN");
const backendUrl = need("BACKEND_URL");
const dbPath = process.env.PI_DURABLE_DB?.trim() || "./data/durable.sqlite";
const port = Number(process.env.PORT ?? 8787);
if (!Number.isInteger(port) || port < 1 || port > 65535) {
  console.error(`invalid PORT: ${process.env.PORT}`);
  process.exit(1);
}

mkdirSync(dirname(dbPath), { recursive: true });
const backend = httpBackend(backendUrl, token);
const runner = await openRunner({ storage: await openNodeSqliteStorage(dbPath), backend });

// Verify the wiring at boot and keep verifying: a wrong token or URL is logged loudly instead of failing quietly.
let backendStatus: BackendStatus = "unreachable";
let lastLogged: BackendStatus | undefined;
async function verifyBackend(): Promise<void> {
  backendStatus = await backend.check();
  if (backendStatus === lastLogged) return;
  lastLogged = backendStatus;
  if (backendStatus === "ok") console.log(`backend ${backendUrl}: reachable and token accepted`);
  else if (backendStatus === "unauthorized") console.error(`backend ${backendUrl}: REJECTED PI_DURABLE_TOKEN. It must equal the backend's PI_DURABLE_TOKEN.`);
  else console.error(`backend ${backendUrl}: unreachable. Check BACKEND_URL and the network. Jobs keep retrying meanwhile.`);
}
// Re-check quickly until connected (the backend may still be booting), then every 30 s to catch later drift.
let stopping = false;
let watchTimer: ReturnType<typeof setTimeout> | undefined;
async function watchBackend(): Promise<void> {
  if (stopping) return;
  await verifyBackend();
  if (stopping) return;
  watchTimer = setTimeout(() => void watchBackend(), backendStatus === "ok" ? 30_000 : 3_000);
  watchTimer.unref();
}
await watchBackend();

const server = createApi(runner, token, () => backendStatus);
server.listen(port, () => console.log(`pi-durable worker listening on :${port} (db ${dbPath})`));

async function stop(): Promise<void> {
  if (stopping) return;
  stopping = true;
  if (watchTimer) clearTimeout(watchTimer);
  server.close();
  await runner.close(); // a clean close; unfinished jobs resume on next start
  process.exit(0);
}
process.on("SIGTERM", () => void stop());
process.on("SIGINT", () => void stop());
