import { exportJWK, generateKeyPair, SignJWT, type CryptoKey } from "jose";
import { beforeAll, describe, expect, it, vi } from "vitest";
import { handleApi, type Env } from "./index";
import { AuthError, frontendApiFromPublishableKey, isAllowed, verifySession, type AuthEnv } from "./auth";
import { accessHeaders, listBackends, pickBackend, pickOperationsBackend } from "./backends";
import { autoConfigureGitHubApp, completeManifest } from "./github-app";
import { isAllowedRoute } from "./routes";

const HOST = "epic-blowfish-2097.clerk.accounts.dev";
const PK = `pk_test_${btoa(`${HOST}$`)}`;
const ISS = `https://${HOST}`;
const ORIGIN = "https://dash.example.dev";

let priv: CryptoKey;
let pub: CryptoKey;
beforeAll(async () => {
  ({ privateKey: priv, publicKey: pub } = await generateKeyPair("RS256"));
  await exportJWK(pub);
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
    expect(s).toEqual({ userId: "user_ok", orgId: null, authorized: true });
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
