#!/usr/bin/env node
// CodeSandbox cloud execution helper (JSON-lines on stdin/stdout).
//
// Protocol: one JSON object per line in, one JSON object per line out.
// Logs go to stderr only; stdout is reserved for protocol replies. The
// API token is read from the CSB_API_KEY environment variable (set by the
// Python backend, never passed in argv) and is scrubbed from every reply.
//
// Actions: create, run, read_file, apply_patch, checkout, pause, resume,
// destroy. Unknown actions reply { ok: false, error: "unknown_action" }.
import readline from "node:readline";

let sdk = null;
let client = null;
let sandboxId = "";
let paused = false;
let destroyed = false;
let checkoutDest = "";

const CONNECT_TIMEOUT_MS = 60000;

function withTimeout(promise, ms, label) {
  let timer = null;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => {
      const err = new Error(`${label} timed out after ${ms}ms`);
      err.code = "connect_timeout";
      reject(err);
    }, ms);
    if (typeof timer.unref === "function") timer.unref();
  });
  return Promise.race([promise, timeout]).finally(() => {
    if (timer) clearTimeout(timer);
  });
}

function isAbsolutePath(p) {
  return p.startsWith("/") || /^[A-Za-z]:[\\/]/.test(p);
}

// Default cwd is the checkout dir (remembered after a successful checkout):
// explicit relative cwd is joined under it, absolute cwd is used as-is.
function cwdPrefix(cwd) {
  let target = "";
  const raw = cwd ? String(cwd) : "";
  if (raw) {
    if (isAbsolutePath(raw)) {
      target = raw;
    } else if (checkoutDest) {
      const rel = raw === "." ? "" : raw.replace(/^\.\//, "");
      target = rel ? `${checkoutDest.replace(/\/+$/, "")}/${rel}` : checkoutDest;
    } else {
      target = raw;
    }
  } else if (checkoutDest) {
    target = checkoutDest;
  }
  return target ? `cd ${shellQuote(target)} || exit 99; ` : "";
}

function scrub(text) {
  let out = String(text ?? "");
  for (const name of ["CSB_API_KEY", "CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN"]) {
    const value = process.env[name];
    if (value) out = out.split(value).join("[redacted]");
  }
  return out;
}

function log(...args) {
  process.stderr.write(`codesandbox_exec: ${args.map((a) => scrub(String(a))).join(" ")}\n`);
}

function reply(obj) {
  const scrubbed = (value) => {
    if (typeof value === "string") return scrub(value);
    if (Array.isArray(value)) return value.map(scrubbed);
    if (value && typeof value === "object") {
      const out = {};
      for (const [k, v] of Object.entries(value)) out[k] = scrubbed(v);
      return out;
    }
    return value;
  };
  process.stdout.write(`${JSON.stringify(scrubbed(obj))}\n`);
}

function shellQuote(value) {
  return `'${String(value ?? "").replace(/'/g, `'\\''`)}'`;
}

const EXIT_SUFFIX = `; printf '\\n__HELIOS_EXIT__:%s\\n' "$?"`;

function parseExitMarker(text) {
  const re = /__HELIOS_EXIT__:(\d+)/g;
  let match = null;
  let last = null;
  while ((match = re.exec(text)) !== null) last = match;
  if (!last) return null;
  const before = text.slice(0, last.index);
  // printf added one leading "\n" before the marker; drop exactly that one.
  const output = before.endsWith("\n") ? before.slice(0, -1) : before;
  return { exitCode: parseInt(last[1], 10), output };
}

function coerceOutput(raw) {
  if (typeof raw === "string") return raw;
  if (raw == null) return "";
  if (typeof raw === "object") {
    for (const key of ["output", "stdout", "text", "result", "data"]) {
      if (typeof raw[key] === "string") return raw[key];
    }
    try {
      return JSON.stringify(raw);
    } catch {
      return String(raw);
    }
  }
  return String(raw);
}

async function loadSdk() {
  if (sdk) return sdk;
  const mod = await import("@codesandbox/sdk");
  const Ctor = mod.CodeSandbox || mod.default;
  const token = process.env.CSB_API_KEY || process.env.CODESANDBOX_API_TOKEN || "";
  sdk = new Ctor(token);
  return sdk;
}

function sandboxIdOf(sandbox) {
  if (!sandbox || typeof sandbox !== "object") return "";
  return String(sandbox.id || sandbox.sandboxId || sandboxId || "");
}

function workspacePathOf(sandbox, connectedClient) {
  const candidates = [
    sandbox?.workspacePath,
    connectedClient?.workspacePath,
    sandbox?.path,
    connectedClient?.path,
    sandbox?.workingDirectory,
    connectedClient?.workingDirectory,
  ];
  for (const c of candidates) {
    if (typeof c === "string" && c) return c;
  }
  return "";
}

function stateOf(sandbox, connectedClient) {
  const raw = sandbox?.state || connectedClient?.state || sandbox?.status || "connected";
  return typeof raw === "string" && raw ? raw : "connected";
}

async function connectClient(sandbox, gitAccessToken) {
  if (gitAccessToken) {
    return await sandbox.connect({ git: { accessToken: gitAccessToken, provider: "github.com" } });
  }
  return await sandbox.connect();
}

async function runWrapped(fullCommand) {
  const raw = await client.commands.run(fullCommand);
  const text = coerceOutput(raw);
  const parsed = parseExitMarker(text);
  if (!parsed) {
    return { ok: false, error: "exit_marker_missing", output: text };
  }
  return { ok: true, exit_code: parsed.exitCode, output: parsed.output };
}

function errorReply(err, prefix = "") {
  const message = err && err.message ? String(err.message) : String(err ?? "error");
  return { ok: false, error: scrub(`${prefix}${message}`.slice(0, 500)) };
}

async function ensureClientForResume(targetId) {
  await loadSdk();
  const target = String(targetId || sandboxId || "");
  if (!target) return { ok: false, error: "no_sandbox_id" };
  let resumed = null;
  if (typeof sdk.sandboxes.resume === "function") {
    resumed = await sdk.sandboxes.resume(target);
  }
  if (resumed && resumed.commands && typeof resumed.commands.run === "function") {
    client = resumed;
  } else if (resumed && typeof resumed.connect === "function") {
    client = await resumed.connect();
    sandboxId = sandboxIdOf(resumed) || target;
  } else if (resumed) {
    // resume() may return the live sandbox/client shape opaquely; the
    // connect() path above is the documented one, so treat an opaque
    // return as a sandbox handle only when it exposes connect().
    if (typeof resumed.connect === "function") {
      client = await resumed.connect();
    } else {
      return { ok: false, error: "resume_returned_no_client" };
    }
    sandboxId = sandboxIdOf(resumed) || target;
  } else {
    return { ok: false, error: "resume_returned_no_client" };
  }
  if (client && typeof client.keepActiveWhileConnected === "function") {
    try {
      await client.keepActiveWhileConnected(true);
    } catch {
      /* best effort */
    }
  }
  paused = false;
  destroyed = false;
  return { ok: true, id: sandboxId || target, workspacePath: workspacePathOf(null, client), state: "connected" };
}

async function cleanupClient({ deleteSandbox = false, idOverride = "" } = {}) {
  let firstError = null;
  const active = client;
  if (active) {
    if (typeof active.keepActiveWhileConnected === "function") {
      try {
        await active.keepActiveWhileConnected(false);
      } catch (err) {
        firstError = firstError || err;
      }
    }
    if (typeof active.disconnect === "function") {
      try {
        await active.disconnect();
      } catch (err) {
        firstError = firstError || err;
      }
    }
    if (typeof active.dispose === "function") {
      try {
        await active.dispose();
      } catch (err) {
        firstError = firstError || err;
      }
    }
  }
  client = null;
  if (deleteSandbox && !destroyed) {
    const target = String(idOverride || sandboxId || "");
    if (target) {
      try {
        await loadSdk();
        await sdk.sandboxes.delete(target);
        destroyed = true;
      } catch (err) {
        firstError = firstError || err;
      }
    }
  }
  return firstError;
}

async function handle(req) {
  const action = String(req.action || "");
  try {
    switch (action) {
      case "create": {
        await loadSdk();
        const opts = { privacy: "private" };
        if (req.title) opts.title = String(req.title);
        if (req.tags) opts.tags = req.tags;
        const sandbox = await sdk.sandboxes.create(opts);
        sandboxId = sandboxIdOf(sandbox);
        checkoutDest = "";
        try {
          client = await withTimeout(
            connectClient(sandbox, req.gitAccessToken ? String(req.gitAccessToken) : ""),
            CONNECT_TIMEOUT_MS,
            "connect"
          );
        } catch (err) {
          // Preserve the recoverable sandbox id so Python can store it for
          // destroy/retry even when connect fails or times out.
          const message = err && err.message ? String(err.message) : String(err ?? "error");
          const isTimeout = err && err.code === "connect_timeout";
          return {
            ok: false,
            error: scrub(isTimeout ? `connect_timeout: ${message}` : `connect_failed: ${message}`),
            id: sandboxId,
          };
        }
        if (client && typeof client.keepActiveWhileConnected === "function") {
          try {
            await client.keepActiveWhileConnected(true);
          } catch {
            /* best effort */
          }
        }
        paused = false;
        destroyed = false;
        return {
          ok: true,
          id: sandboxId,
          workspacePath: workspacePathOf(sandbox, client),
          state: stateOf(sandbox, client),
        };
      }
      case "run": {
        if (!client) return { ok: false, error: "not_connected" };
        const full = `${cwdPrefix(req.cwd || "")}${String(req.command || "")}${EXIT_SUFFIX}`;
        return await runWrapped(full);
      }
      case "read_file": {
        if (!client) return { ok: false, error: "not_connected" };
        // Relative paths resolve inside the checkout dir (see cwdPrefix).
        const readPrefix = isAbsolutePath(String(req.path || "")) ? "" : cwdPrefix("");
        const full = `${readPrefix}base64 -w0 -- ${shellQuote(req.path || "")}${EXIT_SUFFIX}`;
        const res = await runWrapped(full);
        if (!res.ok) return res;
        if (res.exit_code !== 0) {
          return { ok: false, error: `base64_failed:${res.exit_code}`, output: res.output };
        }
        const compact = String(res.output || "").replace(/\s+/g, "");
        let content = "";
        try {
          content = Buffer.from(compact, "base64").toString("utf8");
        } catch {
          content = Buffer.from(compact, "base64").toString("utf8");
        }
        return { ok: true, path: String(req.path || ""), content };
      }
      case "apply_patch": {
        if (!client) return { ok: false, error: "not_connected" };
        const full = `${cwdPrefix(req.cwd || "")}printf %s ${shellQuote(req.patch_b64 || "")} | base64 -d | git apply -${EXIT_SUFFIX}`;
        return await runWrapped(full);
      }
      case "checkout": {
        if (!client) return { ok: false, error: "not_connected" };
        const dest = String(req.dest || "pr-agent-work");
        const ref = String(req.ref || "");
        const full =
          `git clone --depth 50 ${shellQuote(req.repo_url || "")} ${shellQuote(dest)}` +
          ` && cd ${shellQuote(dest)}` +
          ` && (git checkout ${shellQuote(ref)} || { git fetch --depth 50 origin ${shellQuote(ref)} && git checkout FETCH_HEAD; })` +
          EXIT_SUFFIX;
        const checkoutRes = await runWrapped(full);
        if (checkoutRes.ok && checkoutRes.exit_code === 0) {
          checkoutDest = dest;
        }
        return checkoutRes;
      }
      case "pause": {
        if (!client) return { ok: false, error: "not_connected" };
        if (typeof client.keepActiveWhileConnected === "function") {
          try {
            await client.keepActiveWhileConnected(false);
          } catch {
            /* best effort */
          }
        }
        if (typeof client.disconnect === "function") await client.disconnect();
        if (typeof client.dispose === "function") {
          try {
            await client.dispose();
          } catch {
            /* best effort */
          }
        }
        client = null;
        paused = true;
        return { ok: true, id: sandboxId, paused: true };
      }
      case "resume": {
        return await ensureClientForResume(req.id || "");
      }
      case "destroy": {
        const hadClient = Boolean(client);
        const err = await cleanupClient({ deleteSandbox: true, idOverride: String(req.id || "") });
        if (err) return errorReply(err);
        void hadClient;
        return { ok: true, id: sandboxId };
      }
      default:
        return { ok: false, error: "unknown_action" };
    }
  } catch (err) {
    log(`action ${action} failed: ${err && err.message ? err.message : err}`);
    return errorReply(err);
  }
}

async function cleanupOnExit() {
  try {
    if (client && !paused && !destroyed) {
      await cleanupClient({ deleteSandbox: true });
    } else if (client) {
      await cleanupClient({ deleteSandbox: false });
    }
  } catch (err) {
    log(`cleanup on exit failed: ${err && err.message ? err.message : err}`);
  }
}

let cleaningUp = false;
for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, async () => {
    if (cleaningUp) return;
    cleaningUp = true;
    await cleanupOnExit();
    process.exit(0);
  });
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  const trimmed = String(line || "").trim();
  if (!trimmed) continue;
  let req;
  try {
    req = JSON.parse(trimmed);
  } catch {
    reply({ ok: false, error: "invalid_json" });
    continue;
  }
  const res = await handle(req && typeof req === "object" ? req : {});
  reply(res);
}
await cleanupOnExit();
