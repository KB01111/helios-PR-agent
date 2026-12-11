// Clerk session verification for the dashboard Worker.
//
// Networkless apart from Clerk's *public* JWKS: the Worker needs only the
// publishable key (which encodes the Frontend API host), never the Clerk secret
// key. Every /api request carries the short-lived Clerk session JWT as a Bearer
// token; we check signature, expiry, issuer and authorized party (azp), then an
// explicit allowlist of user ids / organization ids. No allowlist = no access.
import { createRemoteJWKSet, jwtVerify, type JWTPayload } from "jose";
import type { Role } from "./routes";

export type { Role };

export interface AuthEnv {
  CLERK_PUBLISHABLE_KEY: string;
  /** Comma-separated Clerk user ids (user_...) allowed to manage the agent. */
  ALLOWED_USER_IDS?: string;
  /** Comma-separated Clerk organization ids (org_...); any member of an active org is allowed. */
  ALLOWED_ORG_IDS?: string;
  /** Comma-separated extra origins allowed as `azp` (the dashboard's own origin is always allowed). */
  AUTHORIZED_PARTIES?: string;
  /** "1"/"true" enables hosted self-serve: any authenticated user with an active org is authorized. */
  SELF_SERVE_ORGS?: string;
}

export interface Session {
  userId: string;
  orgId: string | null;
  tenantId: string;
  role: Role;
  authorized: boolean;
}

export class AuthError extends Error {
  constructor(
    message: string,
    readonly status: 401 | 403 = 401,
  ) {
    super(message);
  }
}

export function csv(raw: string | undefined): string[] {
  return (raw ?? "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

/** Frontend API host encoded in a Clerk publishable key (`pk_test_<base64("host$")>`). */
export function frontendApiFromPublishableKey(pk: string): string {
  const m = /^pk_(test|live)_([A-Za-z0-9+/=_-]+)$/.exec((pk ?? "").trim());
  if (!m) throw new Error("CLERK_PUBLISHABLE_KEY is missing or malformed");
  let decoded: string;
  try {
    decoded = atob(m[2].replace(/-/g, "+").replace(/_/g, "/"));
  } catch {
    throw new Error("CLERK_PUBLISHABLE_KEY is not valid base64");
  }
  const host = decoded.replace(/\$$/, "");
  if (!/^[a-z0-9.-]+$/i.test(host)) throw new Error("CLERK_PUBLISHABLE_KEY does not encode a host");
  return host;
}

const jwksCache = new Map<string, ReturnType<typeof createRemoteJWKSet>>();

function jwksFor(issuer: string) {
  let set = jwksCache.get(issuer);
  if (!set) {
    set = createRemoteJWKSet(new URL(`${issuer}/.well-known/jwks.json`), {
      cacheMaxAge: 10 * 60 * 1000,
      cooldownDuration: 30 * 1000,
    });
    jwksCache.set(issuer, set);
  }
  return set;
}

type KeyInput = Parameters<typeof jwtVerify>[1];

/** Organization id from a Clerk session token (v2 `o.id`, v1 `org_id`). */
export function orgIdFromClaims(claims: JWTPayload): string | null {
  const o = (claims as { o?: { id?: unknown } }).o;
  if (o && typeof o.id === "string") return o.id;
  const legacy = (claims as { org_id?: unknown }).org_id;
  return typeof legacy === "string" ? legacy : null;
}

export function isSelfServe(env: AuthEnv): boolean {
  const v = (env.SELF_SERVE_ORGS ?? "").trim().toLowerCase();
  return v === "1" || v === "true";
}

/**
 * Role from Clerk session claims, defensively across claim shapes, in order:
 * `org_role`, `o.rol`, `o.role`, `org.role`. Values may look like
 * "org:admin", "admin", "org:member", "viewer", "guest", ...
 * A personal (org-less) allowlisted user is the legacy single operator: admin.
 */
export function roleFromClaims(claims: JWTPayload, orgId: string | null): Role {
  if (orgId === null) return "admin";
  const c = claims as {
    org_role?: unknown;
    o?: { rol?: unknown; role?: unknown };
    org?: { role?: unknown };
  };
  const raw = [c.org_role, c.o?.rol, c.o?.role, c.org?.role].find(
    (v): v is string => typeof v === "string" && v.trim() !== "",
  );
  if (!raw) return "member";
  // Exact matching only (mirrors backend normalize_role): substring tests
  // would promote custom roles like org:billing_admin / org:non_admin to
  // admin. Unknown custom roles fail closed to viewer.
  const v = raw.trim().toLowerCase().replace(/^org:/, "");
  if (v === "admin") return "admin";
  if (v === "member") return "member";
  return "viewer";
}

export function isAllowed(env: AuthEnv, userId: string, orgId: string | null): boolean {
  if (csv(env.ALLOWED_USER_IDS).includes(userId)) return true;
  if (orgId !== null && csv(env.ALLOWED_ORG_IDS).includes(orgId)) return true;
  return isSelfServe(env) && orgId !== null;
}

export async function verifySession(
  request: Request,
  env: AuthEnv,
  /** Injected in tests; production uses Clerk's remote JWKS. */
  key?: KeyInput,
): Promise<Session> {
  const header = request.headers.get("Authorization") ?? "";
  const m = /^Bearer ([A-Za-z0-9._-]+)$/.exec(header.trim());
  if (!m) throw new AuthError("missing session token");

  const issuer = `https://${frontendApiFromPublishableKey(env.CLERK_PUBLISHABLE_KEY)}`;
  let claims: JWTPayload;
  try {
    ({ payload: claims } = await jwtVerify(m[1], key ?? jwksFor(issuer), {
      issuer,
      algorithms: ["RS256"],
      clockTolerance: 5,
    }));
  } catch {
    throw new AuthError("invalid or expired session token");
  }
  if (typeof claims.sub !== "string" || !claims.sub) throw new AuthError("session token has no subject");

  // azp = origin that requested the token. Reject tokens minted for other sites.
  const azp = (claims as { azp?: unknown }).azp;
  const origin = new URL(request.url).origin;
  const parties = new Set([origin, ...csv(env.AUTHORIZED_PARTIES)]);
  if (typeof azp === "string" && azp && !parties.has(azp)) {
    throw new AuthError("session token was issued for a different origin");
  }

  const orgId = orgIdFromClaims(claims);
  return {
    userId: claims.sub,
    orgId,
    tenantId: orgId ?? "default",
    role: roleFromClaims(claims, orgId),
    authorized: isAllowed(env, claims.sub, orgId),
  };
}
