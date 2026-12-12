// GitHub App manifest & auto-configuration flow, finished server-side.
//
// 1. Manifest flow (`completeManifest`):
//    The browser sends the user to GitHub with a manifest; GitHub redirects back
//    with a one-time `code`. The Worker trades that code for the App's credentials
//    (private key + webhook secret), stores them on the selected backend (never
//    returning secrets to the browser), and ensures a default reviewer agent exists.
//
// 2. Auto-configuration (`autoConfigureGitHubApp`):
//    Verifies the App's health, auto-fixes missing/placeholder/mismatched webhook URLs,
//    discovers all installed non-archived repositories, ensures a default agent exists,
//    and attaches every newly installed repository automatically.
import { accessHeaders, type Backend } from "./backends";

const CODE_RE = /^[A-Za-z0-9_-]{8,128}$/;

export const DEFAULT_AUTO_AGENT = {
  name: "Default reviewer",
  system_prompt: "",
  trigger: "on_commit",
  trigger_label: null,
  runtime_mode: "review_only",
  profile: "chill",
  merge_gate: "advisory",
  score_threshold: 85,
  memory_enabled: true,
  chat_enabled: true,
  autofix: "suggest",
  path_instructions: [],
  tools: ["security"],
  target_repos: [] as string[],
};

export interface CompleteResult {
  slug: string;
  name: string;
  html_url: string;
  install_url: string;
  agent_created: boolean;
}

export interface AutoSetupResult {
  configured: boolean;
  ok: boolean;
  slug: string | null;
  name: string | null;
  webhook_fixed: boolean;
  webhook_url: string | null;
  agent_created: boolean;
  agent_name: string | null;
  installed_count: number;
  newly_enabled: string[];
  total_enabled: number;
  install_url: string | null;
  problems: string[];
}

export class ManifestError extends Error {
  constructor(
    message: string,
    readonly status = 502,
  ) {
    super(message);
  }
}

interface BackendAgent {
  id: string;
  name: string;
  target_repos: string[];
  [k: string]: unknown;
}

// Design agents are not code reviewers. `createWithDesignAgents` keeps
// auto-setup from silently starting wildcard code reviews on a design-only
// backend, while manifest completion still creates the promised default reviewer.
async function ensureDefaultAgent(
  backend: Backend,
  fetchFn: typeof fetch,
  createWithDesignAgents = true,
): Promise<{ agent: BackendAgent | null; created: boolean; agents: BackendAgent[] }> {
  const headers = {
    Accept: "application/json",
    "Content-Type": "application/json",
    Authorization: `Bearer ${backend.token}`,
    ...accessHeaders(backend),
  };
  let agents: BackendAgent[] = [];
  let hasDesignAgent = false;
  try {
    const listResp = await fetchFn(`${backend.url}/agents`, {
      method: "GET",
      headers,
      signal: AbortSignal.timeout(20_000),
    });
    if (listResp.ok) {
      const parsed = (await listResp.json()) as unknown;
      if (Array.isArray(parsed)) {
        const allAgents = parsed as BackendAgent[];
        agents = allAgents.filter((agent) => agent.agent_kind !== "design");
        hasDesignAgent = allAgents.length > agents.length;
      }
    }
  } catch {
    return { agent: null, created: false, agents: [] };
  }

  if (agents.length > 0) {
    return { agent: agents[0], created: false, agents };
  }

  if (hasDesignAgent && !createWithDesignAgents) {
    return { agent: null, created: false, agents };
  }

  try {
    const createResp = await fetchFn(`${backend.url}/agents`, {
      method: "POST",
      headers,
      body: JSON.stringify(DEFAULT_AUTO_AGENT),
      signal: AbortSignal.timeout(20_000),
    });
    if (createResp.ok) {
      const created = (await createResp.json()) as BackendAgent;
      return { agent: created, created: true, agents: [created] };
    }
  } catch {
    /* non-fatal: user can still manage agents manually */
  }
  return { agent: null, created: false, agents: [] };
}

export async function completeManifest(
  code: unknown,
  backend: Backend,
  fetchFn: typeof fetch = fetch,
): Promise<CompleteResult> {
  if (typeof code !== "string" || !CODE_RE.test(code)) throw new ManifestError("invalid manifest code", 400);
  if (!backend.url || !backend.token) {
    throw new ManifestError(`the ${backend.label.toLowerCase()} backend has no API token configured on the Worker`, 503);
  }

  const conv = await fetchFn(`https://api.github.com/app-manifests/${code}/conversions`, {
    method: "POST",
    headers: { Accept: "application/vnd.github+json", "User-Agent": "pr-agent-dashboard", "X-GitHub-Api-Version": "2022-11-28" },
    signal: AbortSignal.timeout(20_000),
  });
  if (!conv.ok) {
    throw new ManifestError(
      conv.status === 404
        ? "GitHub no longer recognises this code (it is single-use and expires after an hour). Start again."
        : `GitHub refused the manifest code (HTTP ${conv.status})`,
      conv.status === 404 ? 410 : 502,
    );
  }
  const app = (await conv.json()) as {
    id?: number;
    slug?: string;
    name?: string;
    html_url?: string;
    pem?: string;
    webhook_secret?: string;
  };
  if (!app.id || !app.slug || !app.pem || !app.webhook_secret) throw new ManifestError("GitHub returned an incomplete App");

  const save = await fetchFn(`${backend.url}/config/settings`, {
    method: "PUT",
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${backend.token}`, ...accessHeaders(backend) },
    body: JSON.stringify({
      values: {
        GITHUB_APP_ID: String(app.id),
        GITHUB_APP_SLUG: app.slug,
        GITHUB_APP_PRIVATE_KEY: app.pem,
        GITHUB_APP_WEBHOOK_SECRET: app.webhook_secret,
      },
    }),
    signal: AbortSignal.timeout(30_000),
  });
  if (!save.ok) {
    throw new ManifestError(
      `The App "${app.slug}" was created on GitHub, but the ${backend.label.toLowerCase()} backend refused its credentials (HTTP ${save.status}). Delete the App at ${app.html_url} and try again.`,
    );
  }

  // Best-effort: make sure a default reviewer agent is ready before the user installs repos.
  const ensured = await ensureDefaultAgent(backend, fetchFn);

  return {
    slug: app.slug,
    name: app.name ?? app.slug,
    html_url: app.html_url ?? `https://github.com/apps/${app.slug}`,
    install_url: `https://github.com/apps/${app.slug}/installations/new`,
    agent_created: ensured.created,
  };
}

function isPlaceholderHook(url: string | undefined | null): boolean {
  const clean = (url ?? "").trim().toLowerCase();
  return !clean || clean.includes("example.com") || !clean.startsWith("https://");
}

/**
 * Automatically verifies and configures the connected GitHub App on `backend`:
 * 1. Fixes missing/placeholder (or optionally mismatched) webhook URL to `${backend.url}/webhooks/github`.
 * 2. Discovers all repositories across the App's installations so they appear in the dashboard.
 * 3. Ensures a Default reviewer agent exists (without auto-enabling repositories unless explicitly requested).
 */
export async function autoConfigureGitHubApp(
  backend: Backend,
  opts: { forceWebhook?: boolean; enableRepos?: boolean; webhookBase?: string } = {},
  fetchFn: typeof fetch = fetch,
): Promise<AutoSetupResult> {
  if (!backend.url || !backend.token) {
    throw new ManifestError(`the ${backend.label.toLowerCase()} backend has no API token configured on the Worker`, 503);
  }
  const headers = {
    Accept: "application/json",
    "Content-Type": "application/json",
    Authorization: `Bearer ${backend.token}`,
    ...accessHeaders(backend),
  };

  // 1. Check current App health
  const healthResp = await fetchFn(`${backend.url}/github-app/health`, {
    method: "GET",
    headers,
    signal: AbortSignal.timeout(25_000),
  });
  if (!healthResp.ok) {
    throw new ManifestError(`could not inspect GitHub App health (HTTP ${healthResp.status})`, 502);
  }
  let health = (await healthResp.json()) as {
    configured?: boolean;
    ok?: boolean;
    slug?: string;
    name?: string;
    webhook_url?: string;
    problems?: string[];
  };

  if (!health.configured) {
    return {
      configured: false,
      ok: false,
      slug: null,
      name: null,
      webhook_fixed: false,
      webhook_url: null,
      agent_created: false,
      agent_name: null,
      installed_count: 0,
      newly_enabled: [],
      total_enabled: 0,
      install_url: null,
      problems: health.problems ?? ["GitHub App credentials are not set on the backend"],
    };
  }

  const problems: string[] = [];
  let webhookFixed = false;
  let webhookUrl = health.webhook_url ?? null;

  // 2. Auto-fix webhook URL if missing/placeholder, or if explicitly forced to this backend's URL
  const webhookBase = opts.webhookBase ?? backend.url;
  const expectedHook = `${webhookBase}/webhooks/github`;
  const canPointToBackend = backend.url.startsWith("https://");
  if (canPointToBackend && (isPlaceholderHook(webhookUrl) || (opts.forceWebhook && webhookUrl !== expectedHook))) {
    try {
      const fixResp = await fetchFn(`${backend.url}/github-app/webhook`, {
        method: "POST",
        headers,
        body: JSON.stringify({ base_url: webhookBase }),
        signal: AbortSignal.timeout(25_000),
      });
      if (fixResp.ok) {
        const fixed = (await fixResp.json()) as { url?: string };
        webhookUrl = fixed.url ?? expectedHook;
        webhookFixed = true;
      } else {
        problems.push(`could not update webhook URL (HTTP ${fixResp.status})`);
      }
    } catch {
      problems.push("could not reach backend to update webhook URL");
    }
  }

  // 3. Discover installed repositories
  let installedRepos: { full_name: string; archived?: boolean }[] = [];
  let installUrl: string | null = health.slug ? `https://github.com/apps/${health.slug}/installations/new` : null;
  try {
    const reposResp = await fetchFn(`${backend.url}/github-app/repositories`, {
      method: "GET",
      headers,
      signal: AbortSignal.timeout(30_000),
    });
    if (reposResp.ok) {
      const data = (await reposResp.json()) as {
        repositories?: { full_name: string; archived?: boolean }[];
        install_url?: string | null;
        problems?: string[];
      };
      installedRepos = Array.isArray(data.repositories) ? data.repositories : [];
      if (data.install_url) installUrl = data.install_url;
      if (Array.isArray(data.problems)) problems.push(...data.problems);
    } else {
      problems.push(`could not list GitHub App repositories (HTTP ${reposResp.status})`);
    }
  } catch {
    problems.push("could not reach backend to list repositories");
  }

  // 4. Ensure a code reviewer when appropriate and attach eligible repositories on opt-in.
  const shouldEnable = opts.enableRepos === true;
  const ensured = await ensureDefaultAgent(backend, fetchFn, shouldEnable);
  const coveredLower = new Set<string>();
  for (const ag of ensured.agents) {
    for (const r of ag.target_repos ?? []) coveredLower.add(r.toLowerCase());
  }

  const newlyEnabled: string[] = [];
  if (shouldEnable && ensured.agent && installedRepos.length > 0) {
    const missing = installedRepos
      .filter((r) => !r.archived && r.full_name && !coveredLower.has(r.full_name.toLowerCase()))
      .map((r) => r.full_name);

    if (missing.length > 0) {
      const nextTargets = Array.from(new Set([...(ensured.agent.target_repos ?? []), ...missing]));
      try {
        const updResp = await fetchFn(`${backend.url}/agents/${encodeURIComponent(ensured.agent.id)}`, {
          method: "PUT",
          headers,
          body: JSON.stringify({ ...ensured.agent, target_repos: nextTargets }),
          signal: AbortSignal.timeout(25_000),
        });
        if (updResp.ok) {
          newlyEnabled.push(...missing);
          missing.forEach((r) => coveredLower.add(r.toLowerCase()));
        } else {
          problems.push(`could not enable repositories on agent (HTTP ${updResp.status})`);
        }
      } catch {
        problems.push("could not reach backend to enable repositories");
      }
    }
  }

  // Re-check health if we fixed the webhook so `ok` reflects the fresh state
  if (webhookFixed) {
    try {
      const reHealth = await fetchFn(`${backend.url}/github-app/health`, {
        method: "GET",
        headers,
        signal: AbortSignal.timeout(15_000),
      });
      if (reHealth.ok) health = (await reHealth.json()) as typeof health;
    } catch {
      /* keep previous health */
    }
  }

  const allProblems = Array.from(new Set([...(health.problems ?? []), ...problems]));

  return {
    configured: true,
    ok: allProblems.length === 0,
    slug: health.slug ?? null,
    name: health.name ?? null,
    webhook_fixed: webhookFixed,
    webhook_url: health.webhook_url ?? webhookUrl,
    agent_created: ensured.created,
    agent_name: ensured.agent?.name ?? null,
    installed_count: installedRepos.length,
    newly_enabled: newlyEnabled,
    total_enabled: coveredLower.size,
    install_url: installUrl,
    problems: allProblems,
  };
}
