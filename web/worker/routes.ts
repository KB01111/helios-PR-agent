// Backend routes the dashboard may reach through /api/*. Anything else is 404 at
// the edge, so a signed-in user can never hit /webhooks/github, /events/ticket,
// the decision daemon, or routes added to the backend later without review.

const SEG = "[A-Za-z0-9_.-]{1,100}";
const ORG = `/orgs/${SEG}`;
const REPO = `/repos/${SEG}/${SEG}`;
const PR = `${REPO}/pulls/[0-9]{1,9}`;
const MEM_ID = "[A-Za-z0-9_.-]{1,120}";
const FP = "[A-Za-z0-9_-]{1,128}";

type Method = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

export type Role = "admin" | "member" | "viewer";

/**
 * Authorization matrix (mirrored by the backend):
 * - viewer: only GET/HEAD.
 * - admin: everything.
 * - member: everything except the admin-only operations below.
 * `path` is without the /api prefix and without a query string.
 */
const ADMIN_ONLY: { method: string; re: RegExp }[] = [
  { method: "PUT", re: /^\/config\/settings$/ },
  { method: "POST", re: /^\/config\/test$/ },
  { method: "POST", re: /^\/github-app(?:\/.*)?$/ },
  { method: "POST", re: /^\/agents$/ },
  { method: "PUT", re: /^\/agents\/[^/]+$/ },
  { method: "DELETE", re: /^\/agents\/[^/]+$/ },
  { method: "DELETE", re: /\/memory\/[^/]+$/ },
  { method: "POST", re: /\/memory\/[^/]+\/approve$/ },
  { method: "POST", re: /\/memory\/merge$/ },
  { method: "POST", re: /\/memory\/decay$/ },
  { method: "DELETE", re: /\/wiki\/index$/ },
  { method: "POST", re: /^\/runs\/[^/]+\/approve$/ },
  { method: "POST", re: /^\/sandboxes\/smoke-test$/ },
  { method: "POST", re: /^\/workflow\/learning\/[^/]+\/approve$/ },
  { method: "POST", re: /^\/workflow\/learning\/[^/]+\/rollback$/ },
  { method: "POST", re: /^\/tenancy\/installations\/bind$/ },
  { method: "POST", re: /^\/tenancy\/migrate-legacy$/ },
  { method: "PUT", re: /\/visual\/config$/ },
];

export function canAccess(role: Role, method: string, path: string): boolean {
  const m = method.toUpperCase();
  const p = path.split("?")[0];
  if (role === "admin") return true;
  if (role === "viewer") return m === "GET" || m === "HEAD";
  if (role !== "member") return m === "GET" || m === "HEAD"; // unknown role: fail closed to read-only
  return !ADMIN_ONLY.some((rule) => rule.method === m && rule.re.test(p));
}

const RULES: [Method, string][] = [
  ["GET", "/health"],
  ["GET", "/quota"],
  ["GET", "/analytics"],
  ["GET", "/config/status"],
  ["GET", "/config/settings"],
  ["PUT", "/config/settings"],
  ["POST", "/config/test"],
  ["GET", "/github-app/health"],
  ["GET", "/github-app/repositories"],
  ["POST", "/github-app/webhook"],
  ["POST", "/github-app/auto-configure"],
  ["GET", "/agents"],
  ["POST", "/agents"],
  ["GET", `/agents/${SEG}`],
  ["PUT", `/agents/${SEG}`],
  ["DELETE", `/agents/${SEG}`],
  ["GET", "/runs"],
  ["GET", `/runs/${SEG}`],
  ["POST", `/runs/${SEG}/approve`],
  ["GET", "/prs/inbox"],
  ["GET", `${REPO}/pulls`],
  ["GET", `${REPO}/config`],
  ["GET", `${REPO}/memory`],
  ["POST", `${REPO}/memory`],
  ["GET", `${REPO}/memory/markdown`],
  ["POST", `${REPO}/memory/bootstrap`],
  ["POST", `${REPO}/memory/import`],
  ["POST", `${REPO}/memory/recall`],
  ["GET", `${REPO}/memory/hygiene`],
  ["POST", `${REPO}/memory/merge`],
  ["POST", `${REPO}/memory/decay`],
  ["PATCH", `${REPO}/memory/${MEM_ID}`],
  ["DELETE", `${REPO}/memory/${MEM_ID}`],
  ["POST", `${REPO}/memory/${MEM_ID}/approve`],
  ["GET", `${ORG}/memory`],
  ["POST", `${ORG}/memory`],
  ["PATCH", `${ORG}/memory/${MEM_ID}`],
  ["DELETE", `${ORG}/memory/${MEM_ID}`],
  ["GET", `${REPO}/wiki`],
  ["PUT", `${REPO}/wiki/settings`],
  ["POST", `${REPO}/wiki/index`],
  ["DELETE", `${REPO}/wiki/index`],
  ["POST", `${REPO}/wiki/ask`],
  ["GET", `${PR}/detail`],
  ["GET", "/tenancy/me"],
  ["GET", "/tenancy/members"],
  ["GET", "/tenancy/audit"],
  ["GET", "/tenancy/installations"],
  ["POST", "/tenancy/installations/bind"],
  ["POST", "/tenancy/migrate-legacy"],
  ["GET", `${REPO}/merge-gate/enforcement`],
  ["POST", "/sandboxes/smoke-test"],
  ["GET", "/workflow/reputation"],
  ["GET", "/workflow/learning"],
  ["POST", `/workflow/learning/${MEM_ID}/approve`],
  ["POST", `/workflow/learning/${MEM_ID}/rollback`],
  ["GET", `${PR}/readiness`],
  ["GET", `${PR}/workflow`],
  ["POST", `${PR}/workflow/reconcile`],
  ["POST", `${PR}/workflow/retry`],
  ["POST", `${PR}/workflow/cancel`],
  ["POST", `${PR}/workflow/verify`],
  ["POST", `${PR}/workflow/budget`],
  ["POST", `${PR}/readiness/recompute`],
  ["GET", `${PR}/findings`],
  ["POST", `${PR}/findings/${FP}/state`],
  ["GET", `${PR}/activity`],
  ["POST", `${PR}/review`],
  ["POST", `${PR}/fix`],
  ["GET", `${PR}/fixes`],
  ["GET", `${PR}/visual`],
  ["GET", `${PR}/visual/history`],
  ["POST", `${PR}/visual/verify`],
  ["POST", `${PR}/visual/approve`],
  ["GET", `${PR}/visual/artifacts/${MEM_ID}`],
  ["GET", `${REPO}/visual/config`],
  ["PUT", `${REPO}/visual/config`],
];

const COMPILED = RULES.map(([method, pattern]) => ({ method, re: new RegExp(`^${pattern}$`) }));

/** True when `method path` (path without the /api prefix) may be proxied. */
export function isAllowedRoute(method: string, path: string): boolean {
  // Reject traversal and encoded separators before matching.
  if (path.includes("..") || /%2f|%5c|%2e/i.test(path)) return false;
  return COMPILED.some((r) => r.method === method && r.re.test(path));
}

/** Calls that run an LLM review, wiki indexing, AI fix, workflow reconciliation/verification, or sandbox smoke test can take a while. */
export function timeoutFor(path: string): number {
  return /\/(review|bootstrap|recompute|wiki\/index|wiki\/ask|fix|workflow\/(reconcile|retry|verify)|visual\/verify|sandboxes\/smoke-test)$/.test(path)
    ? 120_000
    : 30_000;
}
