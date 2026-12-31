// PR Agent dashboard Worker.
//
//   browser ──(Clerk session JWT)──> /api/*  ──(BACKEND_API_TOKEN)──> FastAPI backend
//                                                ──(BACKUP_BACKEND_API_TOKEN)──> backup backend (worker/backends.ts)
//
// * Static assets (the React SPA) are served by Workers Static Assets; only
//   /api/* runs this code (`run_worker_first` in wrangler.jsonc).
// * The backend API token lives only here as a Worker secret. The browser never
//   sees it; it proves who it is with a Clerk session instead.
// * Only allowlisted Clerk users / orgs get through, and only to an explicit
//   list of backend routes (worker/routes.ts).
import { AuthError, isSelfServe, verifySession, type AuthEnv } from "./auth";
import { BACKEND_HEADER, accessHeaders, listBackends, pickOperationsBackend, type BackendEnv } from "./backends";
import { autoConfigureGitHubApp, completeManifest, ManifestError } from "./github-app";
import { canAccess, isAllowedRoute, timeoutFor, type Role } from "./routes";

interface ProxyIdentity {
  userId: string;
  tenantId: string;
  role: Role;
}

const OPERATOR_IDENTITY: ProxyIdentity = { userId: "review-operator", tenantId: "default", role: "admin" };

export interface Env extends AuthEnv, BackendEnv {
  ASSETS: Fetcher;
  REVIEW_OPERATOR_REPO?: string;
  REVIEW_OPERATOR_TOKEN?: string;
}

const MAX_BODY_BYTES = 1024 * 1024;
const MAX_WEBHOOK_BYTES = 5 * MAX_BODY_BYTES;

/** Read at most `max` bytes, cancelling the stream as soon as the limit is exceeded. */
async function readBounded(request: Request, max: number): Promise<Uint8Array | null> {
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > max) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let offset = 0;
  for (const c of chunks) {
    out.set(c, offset);
    offset += c.byteLength;
  }
  return out;
}

const SECURITY_HEADERS: Record<string, string> = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
};

function json(body: unknown, status = 200, extra: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...SECURITY_HEADERS, ...extra },
  });
}

async function operatorRequest(request: Request, env: Env, path: string): Promise<Response | null> {
  const repo = env.REVIEW_OPERATOR_REPO?.toLowerCase();
  const token = env.REVIEW_OPERATOR_TOKEN;
  if (!repo || !token || !env.OPERATIONS_BACKEND) return null;
  const match = /^\/repos\/([^/]+\/[^/]+)\/pulls\/[1-9]\d*\/review$/.exec(path);
  const trigger = request.method === "POST" && match?.[1].toLowerCase() === repo;
  const receipt = request.method === "GET" && /^\/runs\/rev-[a-f0-9]+$/.test(path);
  if (!trigger && !receipt) return null;
  const encode = new TextEncoder();
  const supplied = encode.encode(request.headers.get("Authorization") ?? "");
  const expected = encode.encode(`Bearer ${token}`);
  if (supplied.byteLength !== expected.byteLength || !crypto.subtle.timingSafeEqual(supplied, expected)) return null;
  if (trigger) {
    const body = await request.json<{ force_full?: boolean }>().catch(() => ({} as { force_full?: boolean }));
    const queued = new Request(request.url, {
      method: "POST",
      body: JSON.stringify({ force_full: body.force_full === true, queued: true }),
    });
    return proxy(queued, env, path, OPERATOR_IDENTITY);
  }
  const upstream = await proxy(request, env, path, OPERATOR_IDENTITY);
  if (!upstream.ok) return upstream;
  const run = await upstream.clone().json<{ repo?: string; action?: string }>().catch(() => null);
  return run?.repo?.toLowerCase() === repo && run.action === "manual"
    ? upstream
    : json({ detail: "run not found" }, 404);
}

async function proxy(request: Request, env: Env, path: string, identity: ProxyIdentity): Promise<Response> {
  const backend = path === "/health" && env.OPERATIONS_BACKEND
    ? listBackends(env).find((entry) => entry.id === "primary")
    : pickOperationsBackend(env, request.headers.get(BACKEND_HEADER));
  if (!backend?.url) return json({ detail: "no backend is configured on the dashboard Worker (BACKEND_URL)" }, 503);
  const secretName = backend.id === "primary" ? "BACKEND_API_TOKEN" : "BACKUP_BACKEND_API_TOKEN";

  const url = new URL(request.url);
  const isVisualArtifact = /\/visual\/artifacts\/[^/]+$/.test(path);
  const headers = new Headers({
    Accept: isVisualArtifact ? (request.headers.get("Accept") || "image/png,application/octet-stream,*/*") : "application/json",
    "X-PR-Agent-Dashboard-User": identity.userId,
    "X-PR-Agent-Tenant": identity.tenantId,
    "X-PR-Agent-Role": identity.role,
    ...accessHeaders(backend),
  });
  if (backend.token) headers.set("Authorization", `Bearer ${backend.token}`);

  let body: ArrayBuffer | undefined;
  if (request.method !== "GET" && request.method !== "DELETE") {
    const declared = Number(request.headers.get("Content-Length") ?? "0");
    if (declared > MAX_BODY_BYTES) return json({ detail: "request body too large" }, 413);
    body = await request.arrayBuffer();
    if (body.byteLength > MAX_BODY_BYTES) return json({ detail: "request body too large" }, 413);
    headers.set("Content-Type", "application/json");
  }

  let upstream: Response;
  try {
    upstream = await fetch(`${backend.url}${path}${url.search}`, {
      method: request.method,
      headers,
      body,
      redirect: "manual",
      signal: AbortSignal.timeout(timeoutFor(path)),
    });
  } catch (err) {
    const timedOut = err instanceof Error && err.name === "TimeoutError";
    return json({ detail: `${backend.label.toLowerCase()} backend ${timedOut ? "timed out" : "unreachable"}` }, timedOut ? 504 : 502);
  }

  const out = new Headers(SECURITY_HEADERS);
  out.set("Content-Type", upstream.headers.get("Content-Type") ?? "application/json");
  // A 401 from the backend means the Worker's token is wrong, not the user's session.
  if (upstream.status === 401) {
    const detail = backend.token
      ? `the ${backend.label.toLowerCase()} backend rejected the dashboard's ${secretName}`
      : `${secretName} is not set on the dashboard Worker (npx wrangler secret put ${secretName})`;
    return json({ detail }, 502);
  }
  // With redirect:"manual", a 3xx (e.g. a Cloudflare Access login redirect from a
  // missing/wrong service token) would otherwise reach the browser as a bare,
  // bodyless redirect to an Access page. Surface it as a 502 with guidance instead.
  if (upstream.status >= 300 && upstream.status < 400) {
    return json({ detail: `${backend.label.toLowerCase()} backend redirected (HTTP ${upstream.status}); check the backend URL and Cloudflare Access service token configured for the ${backend.label.toLowerCase()} backend` }, 502);
  }
  return new Response(upstream.body, { status: upstream.status, headers: out });
}

export async function handleApi(request: Request, env: Env): Promise<Response> {
  const url = new URL(request.url);
  const path = url.pathname.slice("/api".length) || "/";

  if (path === "/webhooks/github" && request.method === "POST" && env.OPERATIONS_BACKEND) {
    const backend = pickOperationsBackend(env);
    if (!backend?.url) return json({ detail: "review backend is unavailable" }, 503);
    const signature = request.headers.get("X-Hub-Signature-256") ?? "";
    if (!/^sha256=[a-f0-9]{64}$/i.test(signature)) return json({ detail: "invalid GitHub signature" }, 401);
    const declared = request.headers.get("Content-Length");
    if (declared && Number(declared) > MAX_WEBHOOK_BYTES) return json({ detail: "payload too large" }, 413);
    // Content-Length can be absent or inaccurate; enforce the limit on the bytes
    // actually received (streamed, so an oversized body is never buffered) and
    // forward those exact bytes for HMAC verification.
    const body = await readBounded(request, MAX_WEBHOOK_BYTES);
    if (body === null) return json({ detail: "payload too large" }, 413);
    const headers = new Headers(accessHeaders(backend));
    for (const name of ["Content-Type", "X-Hub-Signature-256", "X-GitHub-Event", "X-GitHub-Delivery"]) {
      const value = request.headers.get(name);
      if (value) headers.set(name, value);
    }
    headers.set("Content-Length", String(body.byteLength));
    // The Dokploy backend verifies the HMAC over the original request body.
    const upstream = await fetch(`${backend.url}/webhooks/github`, {
      method: "POST", headers, body, redirect: "manual", signal: AbortSignal.timeout(15000),
    });
    // Same fail-loud conversion as proxy(): a Cloudflare Access redirect from the
    // review backend must not surface to GitHub as a bare 3xx.
    if (upstream.status >= 300 && upstream.status < 400) {
      const urlSetting = backend.id === "backup" ? "BACKUP_BACKEND_URL" : "BACKEND_URL";
      return json({ detail: `review backend redirected (HTTP ${upstream.status}); check ${urlSetting} and the Cloudflare Access service token configured for the review backend` }, 502);
    }
    return upstream;
  }

  // Public: lets the SPA boot without the key baked into the build.
  if (path === "/public-config" && request.method === "GET") {
    return json({ clerkPublishableKey: env.CLERK_PUBLISHABLE_KEY ?? "" }, 200, { "Cache-Control": "public, max-age=300" });
  }

  const operator = await operatorRequest(request, env, path);
  if (operator) return operator;

  let session;
  try {
    session = await verifySession(request, env);
  } catch (err) {
    if (err instanceof AuthError) return json({ detail: err.message }, err.status);
    return json({ detail: (err as Error).message || "auth misconfigured" }, 500);
  }

  if (path === "/me" && request.method === "GET") {
    const backends = session.authorized ? listBackends(env)
      .filter((entry) => !env.OPERATIONS_BACKEND || entry.id === env.OPERATIONS_BACKEND)
      .map(({ id, label, ready, url }) => ({ id, label, ready, url })) : [];
    return json({
      userId: session.userId,
      orgId: session.orgId,
      tenantId: session.tenantId,
      role: session.role,
      selfServe: isSelfServe(env),
      authorized: session.authorized,
      backends,
      defaultBackend: session.authorized ? (pickOperationsBackend(env)?.id ?? null) : null,
      webhookBase: session.authorized && env.OPERATIONS_BACKEND ? `${url.origin}/api` : null,
    });
  }
  if (!session.authorized) {
    return json({ detail: `user ${session.userId} is not on the dashboard allowlist` }, 403);
  }
  // Role gate before manifest/auto-setup and proxying (both are POST /github-app/*, admin-only).
  if (!canAccess(session.role, request.method, path)) {
    return json(
      { detail: session.role === "viewer" ? "read-only role cannot perform this request" : "this request requires admin role" },
      403,
    );
  }
  if (path === "/github-app/manifest/complete" && request.method === "POST") {
    const backend = pickOperationsBackend(env, request.headers.get(BACKEND_HEADER));
    if (!backend) return json({ detail: "no backend is configured on the dashboard Worker" }, 503);
    try {
      const body = (await request.json().catch(() => ({}))) as { code?: unknown };
      return json(await completeManifest(body.code, backend));
    } catch (err) {
      if (err instanceof ManifestError) return json({ detail: err.message }, err.status);
      return json({ detail: "could not complete the GitHub App setup" }, 502);
    }
  }
  if (path === "/github-app/auto-setup" && request.method === "POST") {
    const backend = pickOperationsBackend(env, request.headers.get(BACKEND_HEADER));
    if (!backend) return json({ detail: "no backend is configured on the dashboard Worker" }, 503);
    try {
      const body = (await request.json().catch(() => ({}))) as { force_webhook?: boolean; enable_repos?: boolean };
      return json(
        await autoConfigureGitHubApp(backend, {
          forceWebhook: Boolean(body.force_webhook),
          enableRepos: Boolean(body.enable_repos),
          webhookBase: env.OPERATIONS_BACKEND ? `${url.origin}/api` : undefined,
        }),
      );
    } catch (err) {
      if (err instanceof ManifestError) return json({ detail: err.message }, err.status);
      return json({ detail: "could not auto-configure the GitHub App" }, 502);
    }
  }
  if (!isAllowedRoute(request.method, path)) return json({ detail: "not found" }, 404);
  return proxy(request, env, path, session);
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/api" || url.pathname.startsWith("/api/")) return handleApi(request, env);
    return env.ASSETS.fetch(request);
  },
} satisfies ExportedHandler<Env>;
