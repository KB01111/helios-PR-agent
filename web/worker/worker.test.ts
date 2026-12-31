import { exportJWK, generateKeyPair, SignJWT, type CryptoKey } from "jose";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { handleApi, type Env } from "./index";
import { AuthError, frontendApiFromPublishableKey, isAllowed, isSelfServe, roleFromClaims, verifySession, type AuthEnv } from "./auth";
import { accessHeaders, listBackends, pickBackend, pickOperationsBackend } from "./backends";
import { autoConfigureGitHubApp, completeManifest } from "./github-app";
import { canAccess, isAllowedRoute } from "./routes";

const HOST = "epic-blowfish-2097.clerk.accounts.dev";
const PK = `pk_test_${btoa(`${HOST}$`)}`;
const ISS = `https://${HOST}`;
const ORIGIN = "https://dash.example.dev";

let priv: CryptoKey;
let pub: CryptoKey;
let pubJwk: Record<string, unknown>;
beforeAll(async () => {
  ({ privateKey: priv, publicKey: pub } = await generateKeyPair("RS256"));
  pubJwk = { ...(await exportJWK(pub)), kid: "test-key", alg: "RS256", use: "sig" };
});

const env = (over: Partial<AuthEnv> = {}): AuthEnv => ({ CLERK_PUBLISHABLE_KEY: PK, ALLOWED_USER_IDS: "user_ok", ...over });

async function token(claims: Record<string, unknown> = {}, opts: { iss?: string; exp?: string; key?: CryptoKey } = {}) {
  return new SignJWT({ azp: ORIGIN, ...claims })
    .setProtectedHeader({ alg: "RS256" })
    .setSubject((claims.sub as string) ?? "user_ok")
    .setIssuer(opts.iss ?? ISS)
    .setIssuedAt()
    .setExpirationTime(opts.exp ?? "2m")
    .sign(opts.key ?? priv);
}

const req = (tok?: string, origin = ORIGIN) =>
  new Request(`${origin}/api/agents`, { headers: tok ? { Authorization: `Bearer ${tok}` } : {} });

/** Token signed with kid "test-key" so handleApi (remote JWKS) can verify via the stubbed JWKS endpoint. */
async function tokenWithKid(claims: Record<string, unknown> = {}) {
  return new SignJWT({ azp: ORIGIN, ...claims })
    .setProtectedHeader({ alg: "RS256", kid: "test-key" })
    .setSubject((claims.sub as string) ?? "user_ok")
    .setIssuer(ISS)
    .setIssuedAt()
    .setExpirationTime("2m")
    .sign(priv);
}

describe("frontendApiFromPublishableKey", () => {
  it("decodes the Clerk Frontend API host", () => {
    expect(frontendApiFromPublishableKey(PK)).toBe(HOST);
  });
  it("rejects garbage", () => {
    expect(() => frontendApiFromPublishableKey("sk_live_abc")).toThrow();
    expect(() => frontendApiFromPublishableKey("")).toThrow();
  });
});

describe("verifySession", () => {
  it("accepts a valid allowlisted session", async () => {
    const s = await verifySession(req(await token()), env(), pub);
    expect(s).toEqual({ userId: "user_ok", orgId: null, tenantId: "default", role: "admin", authorized: true });
  });

  it("marks signed-in but non-allowlisted users as unauthorized", async () => {
    const s = await verifySession(req(await token({ sub: "user_other" })), env(), pub);
    expect(s.authorized).toBe(false);
  });

  it("fails closed with an empty allowlist", async () => {
    const s = await verifySession(req(await token()), env({ ALLOWED_USER_IDS: "" }), pub);
    expect(s.authorized).toBe(false);
  });

  it("allows members of an allowlisted org (v2 and v1 claims)", async () => {
    const e = env({ ALLOWED_USER_IDS: "", ALLOWED_ORG_IDS: "org_1" });
    expect((await verifySession(req(await token({ sub: "user_x", o: { id: "org_1" } })), e, pub)).authorized).toBe(true);
    expect((await verifySession(req(await token({ sub: "user_x", org_id: "org_1" })), e, pub)).authorized).toBe(true);
    expect((await verifySession(req(await token({ sub: "user_x", o: { id: "org_2" } })), e, pub)).authorized).toBe(false);
  });

  it.each([
    ["missing header", () => Promise.resolve(undefined)],
    ["wrong issuer", () => token({}, { iss: "https://evil.clerk.accounts.dev" })],
    ["expired", () => token({}, { exp: "-1m" })],
  ])("rejects %s", async (_n, mk) => {
    await expect(verifySession(req(await mk()), env(), pub)).rejects.toBeInstanceOf(AuthError);
  });

  it("rejects a token signed by another key", async () => {
    const other = await generateKeyPair("RS256");
    await expect(verifySession(req(await token({}, { key: other.privateKey })), env(), pub)).rejects.toThrow(/invalid/);
  });

  it("rejects a token minted for a different origin", async () => {
    const tok = await token({ azp: "https://evil.example" });
    await expect(verifySession(req(tok), env(), pub)).rejects.toThrow(/different origin/);
    const ok = await verifySession(req(tok), env({ AUTHORIZED_PARTIES: "https://evil.example" }), pub);
    expect(ok.authorized).toBe(true);
  });
});

describe("isAllowed", () => {
  it("trims csv entries", () => {
    expect(isAllowed({ CLERK_PUBLISHABLE_KEY: PK, ALLOWED_USER_IDS: " a , user_b " }, "user_b", null)).toBe(true);
  });

  it("self-serve authorizes any user with an active org, but not org-less users", () => {
    const e: AuthEnv = { CLERK_PUBLISHABLE_KEY: PK, SELF_SERVE_ORGS: "1" };
    expect(isAllowed(e, "user_any", "org_1")).toBe(true);
    expect(isAllowed(e, "user_any", null)).toBe(false);
    expect(isSelfServe(e)).toBe(true);
    expect(isSelfServe({ CLERK_PUBLISHABLE_KEY: PK, SELF_SERVE_ORGS: "true" })).toBe(true);
    expect(isSelfServe({ CLERK_PUBLISHABLE_KEY: PK })).toBe(false);
  });

  it("allowlist still works with self-serve off", () => {
    const e: AuthEnv = { CLERK_PUBLISHABLE_KEY: PK, ALLOWED_USER_IDS: "user_ok", ALLOWED_ORG_IDS: "org_1" };
    expect(isAllowed(e, "user_ok", null)).toBe(true);
    expect(isAllowed(e, "user_x", "org_1")).toBe(true);
    expect(isAllowed(e, "user_x", "org_2")).toBe(false);
    expect(isAllowed(e, "user_x", null)).toBe(false);
  });

  it("self-serve flows through verifySession", async () => {
    const e = env({ ALLOWED_USER_IDS: "", SELF_SERVE_ORGS: "1" });
    const withOrg = await verifySession(req(await token({ sub: "user_new", o: { id: "org_9", rol: "org:member" } })), e, pub);
    expect(withOrg).toMatchObject({ orgId: "org_9", tenantId: "org_9", role: "member", authorized: true });
    const noOrg = await verifySession(req(await token({ sub: "user_new" })), e, pub);
    expect(noOrg.authorized).toBe(false);
  });
});

describe("roleFromClaims", () => {
  it("org_role org:admin -> admin", () => {
    expect(roleFromClaims({ org_role: "org:admin" }, "org_1")).toBe("admin");
    expect(roleFromClaims({ org_role: "admin" }, "org_1")).toBe("admin");
  });
  it("o.rol org:member -> member", () => {
    expect(roleFromClaims({ o: { rol: "org:member" } }, "org_1")).toBe("member");
  });
  it("o.role / org.role shapes are honoured", () => {
    expect(roleFromClaims({ o: { role: "org:admin" } }, "org_1")).toBe("admin");
    expect(roleFromClaims({ org: { role: "org:member" } }, "org_1")).toBe("member");
  });
  it("viewer / guest claims -> viewer", () => {
    expect(roleFromClaims({ org_role: "org:viewer" }, "org_1")).toBe("viewer");
    expect(roleFromClaims({ o: { rol: "guest" } }, "org_1")).toBe("viewer");
  });
  it("no org -> admin (legacy single operator)", () => {
    expect(roleFromClaims({}, null)).toBe("admin");
    expect(roleFromClaims({ org_role: "org:viewer" }, null)).toBe("admin");
  });
  it("missing role in an org -> member; unknown custom roles fail closed to viewer", () => {
    expect(roleFromClaims({}, "org_1")).toBe("member");
    expect(roleFromClaims({ org_role: "org:editor" }, "org_1")).toBe("viewer");
    expect(roleFromClaims({ org_role: "org:billing_admin" }, "org_1")).toBe("viewer");
    expect(roleFromClaims({ org_role: "org:non_admin" }, "org_1")).toBe("viewer");
    expect(roleFromClaims({ org_role: "org:read_only" }, "org_1")).toBe("viewer");
  });
});

describe("canAccess", () => {
  it("viewer: only GET/HEAD", () => {
    expect(canAccess("viewer", "GET", "/agents")).toBe(true);
    expect(canAccess("viewer", "HEAD", "/agents")).toBe(true);
    expect(canAccess("viewer", "POST", "/repos/a/b/pulls/1/review")).toBe(false);
    expect(canAccess("viewer", "PUT", "/config/settings")).toBe(false);
    expect(canAccess("viewer", "DELETE", "/agents/x")).toBe(false);
  });

  it("member: ordinary writes allowed, admin-only denied", () => {
    expect(canAccess("member", "POST", "/repos/a/b/pulls/1/review")).toBe(true);
    expect(canAccess("member", "POST", "/repos/a/b/pulls/1/findings/0123456789abcdef/state")).toBe(true);
    expect(canAccess("member", "POST", "/repos/a/b/memory")).toBe(true);
    expect(canAccess("member", "PATCH", "/repos/a/b/memory/mem_1")).toBe(true);
    expect(canAccess("member", "POST", "/orgs/org_1/memory")).toBe(true);
    expect(canAccess("member", "PUT", "/config/settings")).toBe(false);
    expect(canAccess("member", "POST", "/config/test")).toBe(false);
    expect(canAccess("member", "DELETE", "/agents/x")).toBe(false);
    expect(canAccess("member", "PUT", "/agents/x")).toBe(false);
    expect(canAccess("member", "POST", "/agents")).toBe(false);
    expect(canAccess("member", "POST", "/github-app/auto-setup")).toBe(false);
    expect(canAccess("member", "POST", "/github-app/manifest/complete")).toBe(false);
    expect(canAccess("member", "POST", "/github-app/webhook")).toBe(false);
    expect(canAccess("member", "GET", "/github-app/health")).toBe(true);
    expect(canAccess("member", "DELETE", "/repos/a/b/memory/mem_1")).toBe(false);
    expect(canAccess("member", "DELETE", "/orgs/org_1/memory/mem_1")).toBe(false);
    expect(canAccess("member", "POST", "/repos/a/b/memory/mem_1/approve")).toBe(false);
    expect(canAccess("member", "POST", "/repos/a/b/memory/merge")).toBe(false);
    expect(canAccess("member", "POST", "/repos/a/b/memory/decay")).toBe(false);
    expect(canAccess("member", "DELETE", "/repos/a/b/wiki/index")).toBe(false);
    expect(canAccess("member", "POST", "/runs/run1/approve")).toBe(false);
  });

  it("admin: everything allowed", () => {
    for (const [m, p] of [
      ["PUT", "/config/settings"],
      ["POST", "/config/test"],
      ["POST", "/github-app/auto-setup"],
      ["POST", "/agents"],
      ["PUT", "/agents/x"],
      ["DELETE", "/agents/x"],
      ["DELETE", "/repos/a/b/memory/mem_1"],
      ["POST", "/repos/a/b/memory/mem_1/approve"],
      ["POST", "/repos/a/b/memory/merge"],
      ["POST", "/repos/a/b/memory/decay"],
      ["DELETE", "/repos/a/b/wiki/index"],
      ["POST", "/runs/run1/approve"],
      ["POST", "/repos/a/b/pulls/1/review"],
    ] as const) {
      expect(canAccess("admin", m, p)).toBe(true);
    }
  });
});

describe("isAllowedRoute tenancy/detail routes", () => {
  it.each([
    ["GET", "/tenancy/me"],
    ["GET", "/tenancy/members"],
    ["GET", "/tenancy/audit"],
    ["GET", "/repos/octo/api/pulls/12/detail"],
    ["GET", "/repos/octo/api/pulls/12/workflow"],
    ["GET", "/repos/octo/api/pulls/12/visual"],
    ["GET", "/repos/octo/api/pulls/12/visual/history"],
    ["POST", "/repos/octo/api/pulls/12/visual/verify"],
    ["POST", "/repos/octo/api/pulls/12/visual/approve"],
    ["GET", "/repos/octo/api/pulls/12/visual/artifacts/va-abc123def456"],
    ["GET", "/repos/octo/api/visual/config"],
    ["PUT", "/repos/octo/api/visual/config"],
  ])("allows %s %s", (m, p) => expect(isAllowedRoute(m, p)).toBe(true));

  it("restricts PUT visual/config to admin while allowing member verify/approve", () => {
    expect(canAccess("admin", "PUT", "/repos/octo/api/visual/config")).toBe(true);
    expect(canAccess("member", "PUT", "/repos/octo/api/visual/config")).toBe(false);
    expect(canAccess("viewer", "PUT", "/repos/octo/api/visual/config")).toBe(false);
    expect(canAccess("member", "POST", "/repos/octo/api/pulls/12/visual/verify")).toBe(true);
    expect(canAccess("member", "POST", "/repos/octo/api/pulls/12/visual/approve")).toBe(true);
    expect(canAccess("viewer", "POST", "/repos/octo/api/pulls/12/visual/approve")).toBe(false);
    expect(canAccess("viewer", "GET", "/repos/octo/api/pulls/12/visual/artifacts/va-abc123")).toBe(true);
    expect(isAllowedRoute("GET", "/repos/octo/api/pulls/12/visual/artifacts/../../secret")).toBe(false);
  });
});

describe("isAllowedRoute", () => {
  it.each([
    ["GET", "/agents"],
    ["GET", "/analytics"],
    ["PUT", "/agents/default-reviewer-a1b2c3"],
    ["GET", "/github-app/repositories"],
    ["GET", "/repos/octo/api/pulls"],
    ["POST", "/repos/octo/api/pulls/12/review"],
    ["POST", "/repos/octo/api/pulls/12/findings/0123456789abcdef/state"],
    ["PATCH", "/repos/octo/my.repo/memory/mem_123"],
  ])("allows %s %s", (m, p) => expect(isAllowedRoute(m, p)).toBe(true));

  it.each([
    ["POST", "/webhooks/github"],
    ["POST", "/events/ticket"],
    ["GET", "/events/stream"],
    ["DELETE", "/runs/abc"],
    ["GET", "/repos/octo/../x/config"],
    ["GET", "/repos/octo%2Fx/y/config"],
    ["POST", "/decisions/sweep"],
    ["POST", "/repos/octo/api/pulls/12/workflow"],
    ["GET", "/agents/a/b"],
  ])("blocks %s %s", (m, p) => expect(isAllowedRoute(m, p)).toBe(false));
});

describe("pickBackend", () => {
  const both = { BACKEND_URL: "https://a.dev", BACKEND_API_TOKEN: "t1", BACKUP_BACKEND_URL: "https://b.dev/", BACKUP_BACKEND_API_TOKEN: "t2" };
  it("defaults to primary and honours the requested backend", () => {
    expect(pickBackend(both)?.id).toBe("primary");
    expect(pickBackend(both, "backup")).toMatchObject({ id: "backup", url: "https://b.dev", token: "t2" });
  });
  it("keeps operational state on Dokploy even when an old client selects primary", () => {
    const isolated = {
      ...both, OPERATIONS_BACKEND: "backup" as const,
      DOKPLOY_ACCESS_CLIENT_ID: "service-id", DOKPLOY_ACCESS_CLIENT_SECRET: "service-secret",
    };
    const backend = pickOperationsBackend(isolated, "primary");
    expect(backend?.id).toBe("backup");
    expect(accessHeaders(backend!)).toEqual({
      "CF-Access-Client-Id": "service-id", "CF-Access-Client-Secret": "service-secret",
    });
    expect(pickOperationsBackend({ ...isolated, BACKUP_BACKEND_URL: "" })).toBeNull();
  });
  it("falls back to the first backend that has a token", () => {
    expect(pickBackend({ ...both, BACKEND_API_TOKEN: "" })?.id).toBe("backup");
  });
  it("ignores unknown ids, missing urls and non-https urls", () => {
    expect(pickBackend({ BACKEND_URL: "http://evil.dev", BACKEND_API_TOKEN: "x" })).toBeNull();
    expect(pickBackend({ BACKEND_URL: "https://a.dev", BACKEND_API_TOKEN: "x" }, "backup")?.id).toBe("primary");
    expect(listBackends({})).toEqual([]);
  });
});

describe("completeManifest", () => {
  const backend = { id: "backup", label: "Backup", url: "https://b.dev", token: "tok", ready: true } as const;
  const app = { id: 7, slug: "my-app", name: "My App", html_url: "https://github.com/apps/my-app", pem: "PEM", webhook_secret: "whs" };
  const ok = (b: unknown) => new Response(JSON.stringify(b), { status: 200 });

  it("converts the code, stores credentials, and ensures a default agent exists", async () => {
    const calls: { method: string; url: string; body?: string; auth?: string | null }[] = [];
    const f = (async (url: string, init?: RequestInit) => {
      calls.push({ method: init?.method ?? "GET", url, body: init?.body as string, auth: new Headers(init?.headers).get("Authorization") });
      if (url.includes("api.github.com")) return ok(app);
      if (url.endsWith("/agents") && (init?.method ?? "GET") === "GET") return ok([]);
      if (url.endsWith("/agents") && init?.method === "POST") return ok({ id: "default-1", name: "Default reviewer", target_repos: [] });
      return ok({});
    }) as unknown as typeof fetch;
    const r = await completeManifest("abc12345", backend, f);
    expect(r).toMatchObject({ slug: "my-app", install_url: "https://github.com/apps/my-app/installations/new", agent_created: true });
    expect(JSON.stringify(r)).not.toContain("PEM");
    expect(calls[1].url).toBe("https://b.dev/config/settings");
    expect(calls[1].auth).toBe("Bearer tok");
    expect(JSON.parse(calls[1].body!).values).toEqual({ GITHUB_APP_ID: "7", GITHUB_APP_SLUG: "my-app", GITHUB_APP_PRIVATE_KEY: "PEM", GITHUB_APP_WEBHOOK_SECRET: "whs" });
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/agents"))).toBe(true);
  });

  it("still creates the default reviewer when the backend only has design agents", async () => {
    const calls: { method: string; url: string }[] = [];
    const f = (async (url: string, init?: RequestInit) => {
      calls.push({ method: init?.method ?? "GET", url });
      if (url.includes("api.github.com")) return ok(app);
      if (url.endsWith("/agents") && (init?.method ?? "GET") === "GET") {
        return ok([{ id: "visual", name: "Visual QA", agent_kind: "design", target_repos: [] }]);
      }
      if (url.endsWith("/agents") && init?.method === "POST") return ok({ id: "default-1", name: "Default reviewer", target_repos: [] });
      return ok({});
    }) as unknown as typeof fetch;

    const r = await completeManifest("abc12345", backend, f);
    expect(r.agent_created).toBe(true);
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/agents"))).toBe(true);
  });

  it("rejects bad codes and reports a backend that refuses the credentials", async () => {
    await expect(completeManifest("../x", backend)).rejects.toThrow(/invalid manifest code/);
    const f = (async (url: string) => (url.includes("api.github.com") ? ok(app) : new Response("no", { status: 409 }))) as unknown as typeof fetch;
    await expect(completeManifest("abc12345", backend, f)).rejects.toThrow(/refused its credentials/);
  });
});

describe("autoConfigureGitHubApp", () => {
  const backend = { id: "backup", label: "Backup", url: "https://b.dev", token: "tok", ready: true } as const;
  const ok = (b: unknown) => new Response(JSON.stringify(b), { status: 200 });

  it.each([
    { designOnly: false, enableRepos: false, createsReviewer: true },
    { designOnly: true, enableRepos: false, createsReviewer: false },
    { designOnly: true, enableRepos: true, createsReviewer: true },
  ])("configures the webhook and respects code-review opt-in: %o", async ({ designOnly, enableRepos, createsReviewer }) => {
    let fixedHook = false;
    let updatedRepos: string[] = [];
    const f = (async (url: string, init?: RequestInit) => {
      const m = init?.method ?? "GET";
      if (url.endsWith("/github-app/health")) {
        return ok({
          configured: true,
          ok: fixedHook,
          slug: "helios-bot",
          name: "Helios Bot",
          webhook_url: fixedHook ? "https://b.dev/webhooks/github" : "https://example.com/hook",
          problems: fixedHook ? [] : ["placeholder webhook"],
        });
      }
      if (url.endsWith("/github-app/webhook") && m === "POST") {
        fixedHook = true;
        return ok({ url: "https://b.dev/webhooks/github" });
      }
      if (url.endsWith("/github-app/repositories")) {
        return ok({
          configured: true,
          install_url: "https://github.com/apps/helios-bot/installations/new",
          repositories: [
            { full_name: "acme/api", archived: false },
            { full_name: "acme/old", archived: true },
            { full_name: "acme/web", archived: false },
          ],
          problems: [],
        });
      }
      if (url.endsWith("/agents") && m === "GET") {
        return ok(designOnly ? [{ id: "visual", agent_kind: "design", target_repos: ["acme/api"] }] : []);
      }
      if (url.endsWith("/agents") && m === "POST") return ok({ id: "ag-1", name: "Default reviewer", target_repos: [] });
      if (url.endsWith("/agents/ag-1") && m === "PUT") {
        updatedRepos = JSON.parse(init?.body as string).target_repos;
        return ok({ id: "ag-1", name: "Default reviewer", target_repos: updatedRepos });
      }
      return new Response("not found", { status: 404 });
    }) as unknown as typeof fetch;

    const res = await autoConfigureGitHubApp(backend, { enableRepos }, f);
    expect(res.configured).toBe(true);
    expect(res.ok).toBe(true);
    expect(res.webhook_fixed).toBe(true);
    const expectedRepos = enableRepos ? ["acme/api", "acme/web"] : [];
    expect(res.agent_created).toBe(createsReviewer);
    expect(res.newly_enabled).toEqual(expectedRepos);
    expect(updatedRepos).toEqual(expectedRepos);
    expect(res.total_enabled).toBe(expectedRepos.length);
    expect(res.installed_count).toBe(3);
  });
});

describe("webhook ingress", () => {
  const webhookEnv = {
    OPERATIONS_BACKEND: "backup",
    BACKUP_BACKEND_URL: "https://b.dev",
    BACKUP_BACKEND_API_TOKEN: "t2",
  } as unknown as Env;

  const requestWith = (body: ReadableStream<Uint8Array>) => {
    const init = {
      method: "POST",
      headers: { "X-Hub-Signature-256": `sha256=${"a".repeat(64)}` },
      body,
      duplex: "half",
    } as RequestInit & { duplex: "half" };
    return new Request("https://dash.example.dev/api/webhooks/github", init);
  };

  it("rejects an oversized body with no Content-Length before forwarding", async () => {
    const forwarded = vi.fn();
    vi.stubGlobal("fetch", forwarded);
    try {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array(5 * 1024 * 1024 + 1));
          controller.close();
        },
      });
      const res = await handleApi(requestWith(stream), webhookEnv);
      expect(res.status).toBe(413);
      expect(forwarded).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("cancels an oversized chunked body before buffering the whole stream", async () => {
    const forwarded = vi.fn();
    vi.stubGlobal("fetch", forwarded);
    try {
      let cancelled = false;
      let sent = 0;
      const chunk = new Uint8Array(1024 * 1024);
      const stream = new ReadableStream<Uint8Array>({
        pull(controller) {
          if (sent >= 8) {
            controller.close();
            return;
          }
          sent += 1;
          controller.enqueue(chunk);
        },
        cancel() {
          cancelled = true;
        },
      });
      const res = await handleApi(requestWith(stream), webhookEnv);
      expect(res.status).toBe(413);
      expect(forwarded).not.toHaveBeenCalled();
      expect(cancelled).toBe(true);
      expect(sent).toBeLessThan(8);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("forwards the exact accepted bytes and derives Content-Length", async () => {
    const bytes = new TextEncoder().encode('{"zen":"hello"}');
    const forwarded = vi.fn(async () => new Response("ok", { status: 200 }));
    vi.stubGlobal("fetch", forwarded);
    try {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(bytes);
          controller.close();
        },
      });
      const res = await handleApi(requestWith(stream), webhookEnv);
      expect(res.status).toBe(200);
      expect(forwarded).toHaveBeenCalledTimes(1);
      const [url, init] = forwarded.mock.calls[0] as unknown as [string, RequestInit];
      expect(url).toBe("https://b.dev/webhooks/github");
      expect(new Uint8Array(init.body as ArrayBuffer)).toEqual(bytes);
      expect(new Headers(init.headers).get("Content-Length")).toBe(String(bytes.byteLength));
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("handleApi role gate (remote JWKS stubbed)", () => {
  // handleApi verifies via Clerk's remote JWKS; stub global fetch to serve our test JWK and record backend calls.
  function stubFetch() {
    const backendCalls: string[] = [];
    const f = vi.fn(async (url: unknown) => {
      const u = String(url);
      if (u.includes("/.well-known/jwks.json")) {
        return new Response(JSON.stringify({ keys: [pubJwk] }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      backendCalls.push(u);
      return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.stubGlobal("fetch", f);
    return { backendCalls, f };
  }

  const apiEnv = (over: Partial<Env> = {}) =>
    ({
      CLERK_PUBLISHABLE_KEY: PK,
      ALLOWED_ORG_IDS: "org_1",
      BACKEND_URL: "https://b.dev",
      BACKEND_API_TOKEN: "tok",
      ...over,
    }) as unknown as Env;

  const apiReq = (tok: string, path: string, method = "GET") =>
    new Request(`${ORIGIN}/api${path}`, {
      method,
      headers: { Authorization: `Bearer ${tok}`, "Content-Type": "application/json" },
      body: method === "GET" || method === "HEAD" ? undefined : "{}",
    });

  it("viewer POST review -> 403 read-only, no backend fetch", async () => {
    const { backendCalls } = stubFetch();
    try {
      const tok = await tokenWithKid({ sub: "user_v", o: { id: "org_1", rol: "org:viewer" } });
      const res = await handleApi(apiReq(tok, "/repos/octo/api/pulls/1/review", "POST"), apiEnv());
      expect(res.status).toBe(403);
      expect(((await res.json()) as { detail: string }).detail).toMatch(/read-only role/);
      expect(backendCalls).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("member PUT /config/settings -> 403 requires admin, no backend fetch", async () => {
    const { backendCalls } = stubFetch();
    try {
      const tok = await tokenWithKid({ sub: "user_m", o: { id: "org_1", rol: "org:member" } });
      const res = await handleApi(apiReq(tok, "/config/settings", "PUT"), apiEnv());
      expect(res.status).toBe(403);
      expect(((await res.json()) as { detail: string }).detail).toMatch(/requires admin role/);
      expect(backendCalls).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("member POST /github-app/auto-setup -> 403 requires admin (gate precedes manifest/auto-setup handlers)", async () => {
    const { backendCalls } = stubFetch();
    try {
      const tok = await tokenWithKid({ sub: "user_m", o: { id: "org_1", rol: "org:member" } });
      const res = await handleApi(apiReq(tok, "/github-app/auto-setup", "POST"), apiEnv());
      expect(res.status).toBe(403);
      expect(backendCalls).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("backend 302 (e.g. Cloudflare Access redirect) -> 502 JSON detail, not a bare 302", async () => {
    const f = vi.fn(async (url: unknown) => {
      const u = String(url);
      if (u.includes("/.well-known/jwks.json")) {
        return new Response(JSON.stringify({ keys: [pubJwk] }), { status: 200, headers: { "Content-Type": "application/json" } });
      }
      return new Response(null, { status: 302, headers: { Location: "https://b.dev/cdn-cgi/access/login" } });
    });
    vi.stubGlobal("fetch", f);
    try {
      const tok = await tokenWithKid({ sub: "user_m", o: { id: "org_1", rol: "org:member" } });
      const res = await handleApi(apiReq(tok, "/agents"), apiEnv());
      expect(res.status).toBe(502);
      expect(res.headers.get("Location")).toBeNull();
      const body = (await res.json()) as { detail: string };
      expect(body.detail).toMatch(/backend redirected \(HTTP 302\)/);
      expect(body.detail).toMatch(/Cloudflare Access service token/);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("points webhook redirect diagnostics to the selected backup URL", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 302 })));
    try {
      const request = new Request("https://dashboard.example/api/webhooks/github", {
        method: "POST",
        headers: { "X-Hub-Signature-256": `sha256=${"a".repeat(64)}` },
        body: "{}",
      });
      const response = await handleApi(request, apiEnv({
        OPERATIONS_BACKEND: "backup",
        BACKUP_BACKEND_URL: "https://backup.example",
      }));
      expect(response.status).toBe(502);
      expect(await response.json()).toMatchObject({ detail: expect.stringContaining("check BACKUP_BACKEND_URL") });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("/me includes tenantId, role and selfServe", async () => {
    stubFetch();
    try {
      const tok = await tokenWithKid({ sub: "user_v", o: { id: "org_1", rol: "org:viewer" } });
      const res = await handleApi(apiReq(tok, "/me"), apiEnv());
      expect(res.status).toBe(200);
      const body = await res.json();
      expect(body).toMatchObject({ userId: "user_v", orgId: "org_1", tenantId: "org_1", role: "viewer", selfServe: false, authorized: true });
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("/me reflects self-serve authorization", async () => {
    stubFetch();
    try {
      const tok = await tokenWithKid({ sub: "user_new", o: { id: "org_9", rol: "org:member" } });
      const res = await handleApi(apiReq(tok, "/me"), apiEnv({ ALLOWED_ORG_IDS: "", SELF_SERVE_ORGS: "1" }));
      expect(res.status).toBe(200);
      const body = await res.json();
      expect(body).toMatchObject({ tenantId: "org_9", role: "member", selfServe: true, authorized: true });
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
