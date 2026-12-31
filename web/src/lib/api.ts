// Typed client for the dashboard Worker's /api proxy (which forwards to the FastAPI backend).
import { useCallback, useEffect, useRef, useState } from "react";
import { useAuth } from "@clerk/react";
import { DATA_CHANGED_EVENT } from "./events";

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

type TokenGetter = () => Promise<string | null>;

export type BackendId = "primary" | "backup";
const BACKEND_KEY = "pr-agent.backend";

// Concurrent identical GETs (shell summary + the page that just mounted) share
// one request; the entry is dropped as soon as it settles so the next call
// always reads fresh data.
const inflightGets = new Map<string, Promise<unknown>>();

/** Backend the user picked in the sidebar (per browser). null = the Worker's default. */
export function getSelectedBackend(): BackendId | null {
  try {
    const v = localStorage.getItem(BACKEND_KEY);
    return v === "primary" || v === "backup" ? v : null;
  } catch {
    return null;
  }
}

export function selectBackend(id: BackendId): void {
  try {
    localStorage.setItem(BACKEND_KEY, id);
  } catch {
    /* private mode: the choice just won't stick */
  }
  window.location.reload();
}

async function request<T>(
  getToken: TokenGetter,
  method: string,
  path: string,
  body?: unknown,
  signal?: AbortSignal,
): Promise<T> {
  const token = await getToken();
  if (!token) throw new ApiError("Not signed in", 401);
  const res = await fetch(`/api${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${token}`,
      ...(getSelectedBackend() ? { "X-PR-Agent-Backend": getSelectedBackend()! } : {}),
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
    signal,
  });
  const text = await res.text();
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = text;
  }
  if (!res.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    const msg =
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((d: { msg?: string; loc?: unknown[] }) => `${(d.loc ?? []).slice(1).join(".")}: ${d.msg}`).join("; ")
          : `HTTP ${res.status}`;
    throw new ApiError(msg, res.status);
  }
  if (method !== "GET") {
    // Never let a GET that started before this mutation satisfy a later read.
    inflightGets.clear();
    if (typeof window !== "undefined") window.dispatchEvent(new Event(DATA_CHANGED_EVENT));
  }
  return data as T;
}

export type Api = ReturnType<typeof makeApi>;

export function repoPath(repo: string): string {
  const [owner, name] = repo.split("/");
  return `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`;
}

export function isValidRepo(repo: string): boolean {
  const m = /^([A-Za-z0-9_.-]{1,100})\/([A-Za-z0-9_.-]{1,100})$/.exec(repo.trim());
  return !!m && ![".", ".."].includes(m[1]) && ![".", ".."].includes(m[2]);
}

function makeApi(getToken: TokenGetter) {
  const get = <T>(p: string, signal?: AbortSignal): Promise<T> => {
    if (signal) return request<T>(getToken, "GET", p, undefined, signal);
    const key = `${getSelectedBackend() ?? ""}:${p}`;
    const pending = inflightGets.get(key);
    if (pending) return pending as Promise<T>;
    const req = request<T>(getToken, "GET", p, undefined, undefined);
    inflightGets.set(key, req);
    const done = () => {
      if (inflightGets.get(key) === req) inflightGets.delete(key);
    };
    req.then(done, done);
    return req;
  };
  const send = <T>(m: string, p: string, b?: unknown, signal?: AbortSignal) => request<T>(getToken, m, p, b ?? {}, signal);
  const del = <T>(p: string) => request<T>(getToken, "DELETE", p);
  return {
    me: () => get<Me>("/me"),
    health: () => get<Health>("/health"),
    configStatus: () => get<ConfigStatus>("/config/status"),
    settings: () => get<CloudSettings>("/config/settings"),
    saveSettings: (values: Record<string, string | null>) => send<CloudSettings>("PUT", "/config/settings", { values }),
    testProvider: (provider: string) => send<Record<string, unknown>>("POST", "/config/test", { provider }),
    appHealth: () => get<AppHealth>("/github-app/health"),
    appRepos: () => get<AppRepos>("/github-app/repositories"),
    completeAppManifest: (code: string) =>
      send<{ slug: string; name: string; html_url: string; install_url: string; agent_created?: boolean }>("POST", "/github-app/manifest/complete", { code }),
    autoSetupGitHubApp: (opts?: { force_webhook?: boolean; enable_repos?: boolean }) =>
      send<AutoSetupResult>("POST", "/github-app/auto-setup", opts ?? {}),
    fixWebhook: (base_url: string) => send<{ url: string }>("POST", "/github-app/webhook", { base_url }),
    quota: () => get<Quota>("/quota"),
    analytics: (repo?: string) => get<Analytics>(`/analytics${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`),

    agents: () => get<Agent[]>("/agents"),
    createAgent: (a: Partial<Agent>) => send<Agent>("POST", "/agents", a),
    updateAgent: (a: Agent) => send<Agent>("PUT", `/agents/${encodeURIComponent(a.id)}`, a),
    deleteAgent: (id: string) => del<{ deleted: string }>(`/agents/${encodeURIComponent(id)}`),

    runs: (limit = 100) => get<Run[]>(`/runs?limit=${limit}`),
    run: (id: string) => get<Run>(`/runs/${encodeURIComponent(id)}`),
    approveRun: (id: string, approved_by: string) =>
      send<Run>("POST", `/runs/${encodeURIComponent(id)}/approve`, { approved_by }),

    inbox: (repo?: string, state = "open") =>
      get<{ items: InboxPR[] }>(`/prs/inbox?state=${state}${repo ? `&repo=${encodeURIComponent(repo)}` : ""}`),
    readiness: (repo: string, pr: number) => get<PullReadiness>(`${repoPath(repo)}/pulls/${pr}/readiness`),
    prDetail: (repo: string, pr: number) => get<PrDetail>(`${repoPath(repo)}/pulls/${pr}/detail`),
    tenancyMe: async (): Promise<TenancyMe> => normalizeTenancyMe(await get<TenancyMeRaw>("/tenancy/me")),
    tenancyMembers: () => get<{ items?: MemberEntry[]; members?: MemberEntry[] } & Partial<Record<string, unknown>>>("/tenancy/members"),
    tenancyAudit: (limit = 100) => get<{ items?: AuditEntry[]; entries?: AuditEntry[]; audit?: AuditEntry[] } & Partial<Record<string, unknown>>>(`/tenancy/audit?limit=${limit}`),
    recompute: (repo: string, pr: number) => send<{ report: ReadinessReport }>("POST", `${repoPath(repo)}/pulls/${pr}/readiness/recompute`),
    // Helios workflow intelligence is still rolling out: never throw into the page —
    // a 404 / any error (or a non-object payload) resolves to null so callers render
    // an explicit "not available" state instead of breaking the rest of the PR page.
    // Accepts workflow(owner, repo, n, opts); workflow("owner/repo", n, opts) also works.
    workflow: async (
      owner: string,
      repoOrPr: string | number,
      prOrOpts?: number | { signal?: AbortSignal },
      opts?: { signal?: AbortSignal },
    ): Promise<WorkflowIntelligence | null> => {
      try {
        const signal = typeof prOrOpts === "object" && prOrOpts !== null ? prOrOpts.signal : opts?.signal;
        const path =
          typeof repoOrPr === "number"
            ? `${repoPath(owner)}/pulls/${repoOrPr}/workflow`
            : `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repoOrPr)}/pulls/${prOrOpts as number}/workflow`;
        const data = await get<WorkflowIntelligence>(path, signal);
        return data && typeof data === "object" ? data : null;
      } catch {
        return null;
      }
    },
    workflowReconcile: (repo: string, pr: number, body?: { force?: boolean; reason?: string }) =>
      send<WorkflowOperatorResponse>("POST", `${repoPath(repo)}/pulls/${pr}/workflow/reconcile`, body ?? {}),
    workflowRetry: (repo: string, pr: number, body?: { stage?: string; subtask_id?: string }) =>
      send<WorkflowOperatorResponse>("POST", `${repoPath(repo)}/pulls/${pr}/workflow/retry`, body ?? {}),
    workflowCancel: (repo: string, pr: number, body?: { reason?: string }) =>
      send<WorkflowOperatorResponse>("POST", `${repoPath(repo)}/pulls/${pr}/workflow/cancel`, body ?? {}),
    workflowVerify: (repo: string, pr: number, body?: { provider?: string }) =>
      send<WorkflowOperatorResponse>("POST", `${repoPath(repo)}/pulls/${pr}/workflow/verify`, body ?? {}),
    workflowSetBudget: (repo: string, pr: number, mode: WorkflowBudgetMode) =>
      send<WorkflowOperatorResponse>("POST", `${repoPath(repo)}/pulls/${pr}/workflow/budget`, { mode }),
    mergeGateEnforcement: (repo: string, branch?: string) => {
      const b = branch?.trim();
      const qs = b ? `?branch=${encodeURIComponent(b)}` : "";
      return get<WorkflowEnforcement>(`${repoPath(repo)}/merge-gate/enforcement${qs}`);
    },
    sandboxSmokeTest: (body?: { provider?: string }) =>
      send<SandboxSmokeTestResult>("POST", "/sandboxes/smoke-test", body ?? {}),
    workflowReputation: () =>
      get<WorkflowReputationResponse>("/workflow/reputation"),
    workflowLearning: (repo?: string) =>
      get<WorkflowLearningResponse>(`/workflow/learning${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`),
    approveLearning: (id: string, body?: { reason?: string }) =>
      send<WorkflowOperatorResponse>("POST", `/workflow/learning/${encodeURIComponent(id)}/approve`, body ?? {}),
    rollbackLearning: (id: string, body?: { reason?: string }) =>
      send<WorkflowOperatorResponse>("POST", `/workflow/learning/${encodeURIComponent(id)}/rollback`, body ?? {}),
    review: (repo: string, pr: number, force_full = false) =>
      send<ManualReview>("POST", `${repoPath(repo)}/pulls/${pr}/review`, { force_full, queued: true }),
    setFinding: (repo: string, pr: number, fp: string, state: "dismissed" | "resolved" | "open", reason?: string) =>
      send<{ finding: Finding }>("POST", `${repoPath(repo)}/pulls/${pr}/findings/${fp}/state`, { state, reason }),

    repoConfig: (repo: string) => get<RepoConfig>(`${repoPath(repo)}/config`),
    repoPulls: (repo: string, state: "open" | "closed" | "all" = "open") =>
      get<{ repo: string; items: RepoPull[] }>(`${repoPath(repo)}/pulls?state=${state}`),
    memory: (repo: string) => get<MemoryList>(`${repoPath(repo)}/memory`),
    addMemory: (repo: string, m: Partial<MemoryEntry>) => send<MemoryEntry>("POST", `${repoPath(repo)}/memory`, m),
    importMemory: (repo: string, items: Partial<MemoryEntry>[]) =>
      send<{ imported: number; skipped?: number }>("POST", `${repoPath(repo)}/memory/import`, { items }),
    patchMemory: (repo: string, id: string, m: Partial<MemoryEntry>) =>
      send<MemoryEntry>("PATCH", `${repoPath(repo)}/memory/${encodeURIComponent(id)}`, m),
    deleteMemory: (repo: string, id: string) => del<unknown>(`${repoPath(repo)}/memory/${encodeURIComponent(id)}`),
    approveMemory: (repo: string, id: string) =>
      send<MemoryEntry>("POST", `${repoPath(repo)}/memory/${encodeURIComponent(id)}/approve`),
    bootstrapMemory: (repo: string) =>
      send<{ created: MemoryEntry[]; skipped: number }>("POST", `${repoPath(repo)}/memory/bootstrap`),
    memoryMarkdown: (repo: string) => get<{ markdown: string }>(`${repoPath(repo)}/memory/markdown`),
    simulateMemoryRecall: (
      repo: string,
      body: { changed_paths: string[]; diff_text?: string; max_chars?: number; include_pending?: boolean; include_org?: boolean },
    ) => send<MemoryRecallResult>("POST", `${repoPath(repo)}/memory/recall`, body),
    memoryHygiene: (repo: string, stale_days = 14) =>
      get<MemoryHygieneReport>(`${repoPath(repo)}/memory/hygiene?stale_days=${stale_days}`),
    mergeMemories: (
      repo: string,
      body: { keep_id: string; merge_ids: string[]; text?: string; scope_globs?: string[]; blocking?: boolean; archive_merged?: boolean },
    ) => send<{ kept: MemoryEntry; merged_ids: string[]; archived: boolean }>("POST", `${repoPath(repo)}/memory/merge`, body),
    decayMemories: (repo: string, body?: { stale_days?: number; decay_step?: number; archive_below?: number; dry_run?: boolean }) =>
      send<{ decayed_count: number; archived_count: number }>("POST", `${repoPath(repo)}/memory/decay`, body ?? {}),

    orgMemory: (org: string) => get<{ org: string; items: MemoryEntry[] }>(`/orgs/${encodeURIComponent(org)}/memory`),
    addOrgMemory: (org: string, m: Partial<MemoryEntry>) =>
      send<MemoryEntry>("POST", `/orgs/${encodeURIComponent(org)}/memory`, m),
    patchOrgMemory: (org: string, id: string, m: Partial<MemoryEntry>) =>
      send<MemoryEntry>("PATCH", `/orgs/${encodeURIComponent(org)}/memory/${encodeURIComponent(id)}`, m),
    deleteOrgMemory: (org: string, id: string) =>
      del<{ deleted: boolean }>(`/orgs/${encodeURIComponent(org)}/memory/${encodeURIComponent(id)}`),

    wiki: (repo: string) => get<WikiState>(`${repoPath(repo)}/wiki`),
    saveWikiSettings: (repo: string, patch: Partial<WikiSettings>) =>
      send<{ repo: string; settings: WikiSettings; has_index: boolean }>("PUT", `${repoPath(repo)}/wiki/settings`, patch),
    indexWiki: (repo: string, force = false) =>
      send<{ repo: string; index: WikiIndex }>("POST", `${repoPath(repo)}/wiki/index`, { force }),
    clearWikiIndex: (repo: string) => del<{ repo: string; cleared: boolean }>(`${repoPath(repo)}/wiki/index`),
    askWiki: (repo: string, question: string) =>
      send<WikiAskResponse>("POST", `${repoPath(repo)}/wiki/ask`, { question }),

    runPullFix: (
      repo: string,
      pr: number,
      body: {
        fingerprints?: string[];
        scope?: "single" | "all-critical" | "all-major" | "all" | "instruction";
        instruction?: string;
        mode?: "auto" | "preview" | "suggest" | "stacked" | "push";
      },
    ) => send<FixRun>("POST", `${repoPath(repo)}/pulls/${pr}/fix`, body),
    pullFixes: (repo: string, pr: number) =>
      get<{ repo: string; pr_number: number; items: FixRun[] }>(`${repoPath(repo)}/pulls/${pr}/fixes`),

    pullVisual: (repo: string, pr: number, opts?: { headSha?: string; signal?: AbortSignal }) => {
      const qs = opts?.headSha ? `?head_sha=${encodeURIComponent(opts.headSha)}` : "";
      return get<PullVisualResponse>(`${repoPath(repo)}/pulls/${pr}/visual${qs}`, opts?.signal);
    },
    pullVisualHistory: (repo: string, pr: number, signal?: AbortSignal) =>
      get<{ repo: string; pr_number: number; items: VisualHistoryEntry[] }>(
        `${repoPath(repo)}/pulls/${pr}/visual/history`,
        signal,
      ),
    triggerVisualVerify: (
      repo: string,
      pr: number,
      body?: { comparison_strategy?: string; provider?: string; intentional_redesign?: boolean },
    ) => send<{ ok: boolean; report: VisualVerificationReport }>("POST", `${repoPath(repo)}/pulls/${pr}/visual/verify`, body ?? {}),
    approveVisual: (
      repo: string,
      pr: number,
      body: { head_sha: string; baseline_sha?: string; evidence_digest?: string; reason?: string },
    ) => send<{ ok: boolean; report: VisualVerificationReport }>("POST", `${repoPath(repo)}/pulls/${pr}/visual/approve`, body),
    visualConfig: (repo: string) => get<{ repo: string; config: VisualVerificationConfig }>(`${repoPath(repo)}/visual/config`),
    saveVisualConfig: (repo: string, config: VisualVerificationConfig) =>
      send<{ repo: string; config: VisualVerificationConfig }>("PUT", `${repoPath(repo)}/visual/config`, { config }),
    fetchVisualArtifact: async (
      path: string,
      signal?: AbortSignal,
    ): Promise<{ blobUrl?: string; expired?: boolean; forbidden?: boolean; error?: string }> => {
      const token = await getToken();
      if (!token) return { forbidden: true, error: "Not signed in" };
      const cleanPath = path.startsWith("/api/") ? path : `/api${path.startsWith("/") ? path : `/${path}`}`;
      const res = await fetch(cleanPath, {
        method: "GET",
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: "image/png,application/octet-stream,*/*",
          ...(getSelectedBackend() ? { "X-PR-Agent-Backend": getSelectedBackend()! } : {}),
        },
        signal,
      });
      if (res.status === 410) return { expired: true, error: "Artifact binary has expired." };
      if (res.status === 403 || res.status === 401) return { forbidden: true, error: "Permission denied." };
      if (!res.ok) return { error: `HTTP ${res.status}` };
      const blob = await res.blob();
      return { blobUrl: URL.createObjectURL(blob) };
    },
  };
}

export function useApi(): Api {
  const { getToken } = useAuth();
  const ref = useRef(getToken);
  ref.current = getToken;
  const [api] = useState(() => makeApi(() => ref.current()));
  return api;
}

/** Load data with reload + error state. */
export function useQuery<T>(load: () => Promise<T>, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const loadRef = useRef(load);
  loadRef.current = load;
  const seq = useRef(0);
  const reload = useCallback(async () => {
    const id = ++seq.current;
    setLoading(true);
    try {
      const out = await loadRef.current();
      if (id === seq.current) {
        setData(out);
        setError(null);
      }
    } catch (e) {
      if (id === seq.current) setError((e as Error).message);
    } finally {
      if (id === seq.current) setLoading(false);
    }
  }, []);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => void reload(), deps);
  return { data, error, loading, reload, setData };
}

/* ---------------------------------------------------------------- types */

export interface BackendInfo {
  id: BackendId;
  label: string;
  /** URL and token are both configured on the Worker */
  ready: boolean;
  /** Public base URL of the backend (not secret) */
  url: string | null;
}

export interface Me {
  userId: string;
  orgId: string | null;
  authorized: boolean;
  backends?: BackendInfo[];
  defaultBackend?: BackendId | null;
  webhookBase?: string | null;
  tenantId?: string | null;
  role?: string | null;
  selfServe?: boolean;
}

export interface Health {
  ok: boolean;
  store: string;
  redis_source?: string;
  model: string;
}

export interface ConfigStatus {
  settings: { persistent: boolean; encryption: boolean; cloud_keys: string[]; errors: string[] };
  github: {
    webhook_secret_set: boolean;
    token_set: boolean;
    app_configured: boolean;
    app_webhook_secret_set: boolean;
    app_slug: string | null;
    auth_mode: string;
  };
  redis: { configured: boolean; mode: string };
  openrouter: { configured: boolean };
  commandcode: { configured: boolean };
  opencode_go: { configured: boolean };
  opencode_zen?: { configured: boolean };
  llm_provider: string;
  model: string;
  auth_required: boolean;
}

export interface CloudSettings {
  persistent: boolean;
  encryption: boolean;
  values: Record<string, string>;
  cloud_keys: string[];
  secrets: Record<string, { set: boolean; cloud: boolean }>;
  errors: string[];
}

export interface AppHealth {
  configured: boolean;
  ok: boolean;
  problems: string[];
  slug?: string;
  name?: string;
  html_url?: string;
  webhook_url?: string;
  installations?: { id: number; account: string; repository_selection: string; suspended: boolean }[];
  mode?: string | null;
  public?: boolean;
  hosted_slug?: string | null;
  install_url?: string | null;
}

export interface AppRepo {
  full_name: string;
  private: boolean;
  archived: boolean;
  default_branch: string | null;
  html_url: string;
  installation_id: number;
  account: string;
}

export interface AppRepos {
  configured: boolean;
  install_url: string | null;
  repositories: AppRepo[];
  problems: string[];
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

export function activeBackendUrl(me: Me | null | undefined): string | null {
  const list = me?.backends ?? [];
  if (!list.length) return null;
  const chosen = getSelectedBackend();
  return (list.find((b) => b.id === chosen) ?? list.find((b) => b.id === me?.defaultBackend) ?? list[0])?.url ?? null;
}

export interface Quota {
  upstash_box: { used: number; limit: number; remaining: number };
  vercel_sandbox: { used: number; limit: number; remaining: number };
}

export type Trigger = "on_commit" | "on_label" | "manual";

export type DesignViewport = "desktop" | "mobile" | "tablet";

export interface DesignSettings {
  enabled: boolean;
  screenshots: boolean;
  sandbox: "auto" | "vercel" | "box" | "none";
  preview_url: string;
  routes: string[];
  themes: "light" | "dark" | "both";
  viewports: DesignViewport[];
  max_screenshots: number;
  project_dir: string;
  ready_selector: string;
  install_command: string;
  dev_command: string;
  ui_globs: string[];
  focus: string;
  analyze_images: boolean;
}

export interface Agent {
  id: string;
  name: string;
  system_prompt: string;
  target_repos: string[];
  trigger: Trigger;
  trigger_label: string | null;
  runtime_mode: "review_only" | "interactive" | "ephemeral";
  profile: "chill" | "assertive";
  memory_enabled: boolean;
  merge_gate: "off" | "advisory" | "required";
  score_threshold: number;
  path_instructions: { path: string; instructions: string }[];
  tools: string[];
  chat_enabled: boolean;
  autofix: "off" | "suggest" | "stacked" | "push";
  agent_kind?: "code" | "design";
  design?: DesignSettings;
}

export interface Run {
  run_id: string;
  agent_id: string;
  repo: string;
  pr_number: number;
  sha: string;
  action: string;
  status: string;
  created_at: string;
  approved_by?: string;
  logs?: string[];
  agent_kind?: "code" | "design";
  design_review?: { summary: string; verdict: string; observations?: { message: string }[] };
  design_coverage?: {
    planned: number;
    configured: number;
    captured: number;
    attached: number;
    model_images: number;
    reason: string;
    analysis_reason?: string;
    upload_reason?: string;
    failures: { name: string; route: string; viewport: string; theme: string; reason: string }[];
  };
  design_comment_url?: string;
  screenshots?: { name: string; route: string; viewport: string; theme: string; url: string; image_url?: string }[];
  /** Focused review passes for this run (opt-in per repo). Absent when the engine reported none. */
  specialists?: WorkflowSpecialists;
  /** Per-pass status of the review pipeline. Absent for runs recorded before stage tracking. */
  pipeline?: PipelineState | null;
  [k: string]: unknown;
}

/** One review pass recorded by the engine while the review runs. */
export interface PipelineStage {
  id: string;
  label: string;
  status: "pending" | "running" | "done" | "failed" | "skipped" | "degraded" | string;
  started_at?: string | null;
  finished_at?: string | null;
  duration_ms?: number | null;
  detail?: string | null;
  counts?: Record<string, unknown>;
}

export interface PipelineState {
  run_id?: string | null;
  stages?: PipelineStage[];
  updated_at?: string | null;
}

/** Independent verifier outcome for one edited file of an AI fix run. */
export interface FixVerification {
  file?: string;
  /** fixed | partial | not_fixed | unverified */
  verdict?: string;
  confidence?: number;
  objections?: string[];
  attempts?: number;
  available?: boolean;
  reason?: string;
  [k: string]: unknown;
}

export type Band = "ready" | "ready_with_nits" | "needs_work" | "blocked";

export interface InboxPR {
  repo: string;
  pr_number: number;
  title: string;
  url: string;
  author: string;
  score: number;
  band: Band;
  blockers_count: number;
  top_blockers: string[];
  findings_counts: { critical: number; major: number; minor: number; nit: number };
  updated_at: string;
  merge_gate: string;
  score_threshold: number;
}

export interface ReadinessReport {
  score: number;
  band: Band;
  items: { kind: "blocker" | "should_fix" | "nice_to_have"; code: string; text: string; url?: string | null; done: boolean }[];
  computed_at?: string;
}

export interface Finding {
  fingerprint: string;
  file: string;
  start_line: number;
  end_line: number;
  side?: "LEFT" | "RIGHT";
  severity: "critical" | "major" | "minor" | "nit";
  category: string;
  title: string;
  body?: string;
  suggestion_patch?: string | null;
  confidence?: number;
  source?: "llm" | "tool" | "memory";
  learning_ids?: string[];
  state: "open" | "resolved" | "dismissed" | "outdated";
  url?: string | null;
}

export interface PreMergeCheckResult {
  name: string;
  mode: "warning" | "error";
  passed: boolean;
  detail?: string;
}

export interface LinkedIssueResult {
  number: number;
  title: string;
  url?: string | null;
  addressed: "yes" | "partial" | "no";
  evidence?: string;
}

export interface PullReadiness {
  report: ReadinessReport | null;
  findings: Finding[];
  activity_stale?: boolean;
  pre_merge_checks?: PreMergeCheckResult[];
  linked_issues?: LinkedIssueResult[];
}

export interface RepoPull {
  number: number;
  title: string;
  state: string;
  draft: boolean;
  author: string;
  url: string;
  head_ref: string;
  base_ref: string;
  updated_at: string;
}

export interface Analytics {
  repo: string | null;
  prs: {
    total: number;
    open: number;
    merged: number;
    avg_score: number | null;
    bands: Record<Band, number>;
  };
  findings: {
    total: number;
    by_severity: Record<"critical" | "major" | "minor" | "nit", number>;
    by_category: Record<string, number>;
    by_state: Record<"open" | "resolved" | "dismissed" | "outdated", number>;
    by_source: Record<"llm" | "tool" | "memory", number>;
    signal_rate: number | null;
  };
  memory: {
    total: number;
    by_status: Record<"active" | "pending" | "archived", number>;
    by_kind: Record<MemoryEntry["kind"], number>;
    top_learnings: { id: string; repo: string; kind: string; text: string; hits: number; blocking: boolean }[];
  };
  runs: {
    total: number;
    completed: number;
    failed: number;
    queued: number;
    running: number;
  };
  /** Daily snapshots, oldest first (empty for tenant-restricted org-wide views). */
  history?: AnalyticsDay[];
}

export interface AnalyticsDay {
  date: string;
  prs_open: number | null;
  prs_merged: number | null;
  avg_score: number | null;
  findings_total: number | null;
  signal_rate: number | null;
  memory_total: number | null;
  runs_completed: number | null;
  runs_failed: number | null;
}

export interface ManualReview {
  status: string;
  run_id?: string;
  durable?: boolean;
  findings_count?: number;
  summary?: string;
  readiness?: ReadinessReport | null;
}

export interface RepoConfig {
  repo: string;
  config: Record<string, unknown>;
  source: "repo" | "default";
  filename?: string | null;
}

export interface MemoryEntry {
  id: string;
  kind: "learning" | "dismissed_pattern" | "repo_fact" | "incident";
  text: string;
  scope_globs: string[];
  source: string;
  confidence: number;
  blocking: boolean;
  status: "active" | "pending" | "archived";
  hits: number;
  created_at: string;
}

export interface MemoryList {
  repo: string;
  items: MemoryEntry[];
  profile?: { languages?: string[]; frameworks?: string[]; bootstrapped_at?: string } | null;
}

export interface MemoryRecallMatch {
  entry: MemoryEntry & { inherited_org?: string | null };
  score: number;
  matched_globs: string[];
  matched_keywords: string[];
  specific_match: boolean;
  char_cost: number;
  inherited_org?: string | null;
  included: boolean;
  excluded_reason?: string | null;
  breakdown: {
    blocking: number;
    keyword_overlap: number;
    confidence: number;
    recency: number;
    specificity: number;
  };
}

export interface MemoryRecallResult {
  repo: string;
  matches: MemoryRecallMatch[];
  used_chars: number;
  max_chars: number;
  candidate_count: number;
}

export interface MemoryHygieneReport {
  repo: string;
  total_active_and_pending: number;
  health_score: number;
  duplicate_pairs: {
    a: MemoryEntry;
    b: MemoryEntry;
    similarity: number;
    shared_tokens: string[];
    scopes_overlap: boolean;
  }[];
  contradictions: {
    a: MemoryEntry;
    b: MemoryEntry;
    shared_topics: string[];
    polarity_a: string;
    polarity_b: string;
  }[];
  low_confidence: MemoryEntry[];
  stale_entries: (MemoryEntry & { age_days: number })[];
}

export interface WikiSettings {
  enabled: boolean;
  auto_update_on_merge: boolean;
  drift_alerts: boolean;
  sync_policy_changes: boolean;
  cadence: "every_merge" | "daily" | "weekly";
  ignored_paths: string[];
  enabled_at?: string | null;
  updated_at?: string;
}

export interface WikiModule {
  id: string;
  label: string;
  glob: string;
  file_count: number;
  primary_language: string;
  role: string;
  entrypoints: string[];
  sample_files: string[];
  memory_ids: string[];
}

export interface WikiIndex {
  repo: string;
  status: "ready" | "indexing" | "failed";
  branch: string;
  indexed_sha: string;
  indexed_at: string;
  file_count: number;
  ignored_count: number;
  truncated?: boolean;
  module_count: number;
  languages: { name: string; files: number; pct: number }[];
  modules: WikiModule[];
  key_files: string[];
  pages: {
    overview?: {
      title: string;
      summary: string;
      ai_generated: boolean;
      description?: string;
      topics?: string[];
      readme_excerpt?: string;
    };
    getting_started?: {
      title: string;
      commands: { test: string[]; build: string[]; lint: string[]; dev: string[] };
      key_files: string[];
    };
  };
  unchanged?: boolean;
}

export interface WikiState {
  repo: string;
  settings: WikiSettings;
  has_index: boolean;
  index: WikiIndex | null;
}

export interface WikiAskResponse {
  repo: string;
  question: string;
  answer: string;
  used_llm: boolean;
  indexed: boolean;
  references: { label: string; detail: string; section: string; badge?: string }[];
}

export interface FixRun {
  id: string;
  repo: string;
  pr_number: number;
  mode: "preview" | "suggest" | "stacked" | "push";
  status: "preview" | "completed" | "failed" | "no_changes";
  target: string;
  finding_fingerprints: string[];
  files_changed: string[];
  summary: string;
  diff: string;
  branch?: string | null;
  commit_sha?: string | null;
  pr_url?: string | null;
  pr_number_created?: number | null;
  error?: string | null;
  author?: string | null;
  created_at: string;
  /** Independent verifier evidence per edited file (absent for older runs). */
  verification?: FixVerification[];
  /** Highest generate→verify attempt count across the run's files. */
  iterations?: number;
}

/* ---------------------------------------------------------- PR detail / walkthrough */

export interface WalkthroughFileRow {
  path?: string;
  file?: string;
  description?: string;
  change_summary?: string;
  summary?: string;
  additions?: number;
  deletions?: number;
  changes?: number;
  status?: string;
  [k: string]: unknown;
}

/** Defensive: backend currently stores {summary, effort, file_table:[{file,change_summary}], sequence_diagram};
 *  the detail contract may also use effort_score/diagram/file_table:[{path,description,…}]. All optional. */
export interface Walkthrough {
  summary?: string;
  effort?: number | string;
  effort_score?: number | string;
  highlights?: string[];
  file_table?: WalkthroughFileRow[];
  diagram?: string | null;
  sequence_diagram?: string | null;
  reviewed_sha?: string;
  scope?: string;
  generated_at?: string;
  [k: string]: unknown;
}

export interface PrDetailPr {
  title?: string;
  author?: string;
  state?: string;
  draft?: boolean;
  head_ref?: string;
  base_ref?: string;
  head_sha?: string;
  url?: string;
  created_at?: string;
  updated_at?: string;
  [k: string]: unknown;
}

export interface PrDetail {
  repo: string;
  pr_number: number;
  pr?: PrDetailPr | null;
  readiness?: PullReadiness | null;
  walkthrough?: Walkthrough | null;
  latest_design_run?: Run | null;
  latest_code_review_run?: Run | null;
  /** Most recent run of any kind for this PR. */
  latest_run?: Run | null;
  fixes?: FixRun[];
  activity?: unknown[];
  [k: string]: unknown;
}

/* ------------------------------------------------- Helios workflow intelligence */

/** Defensive: every field is optional — the endpoint may be absent (404 -> null in
 *  `api.workflow`), partial, or return null gate/budget. Render only what is reported. */
export interface WorkflowExternalProvider {
  provider?: string;
  state?: string;
  [k: string]: unknown;
}

export type WorkflowBudgetMode = "BUDGET" | "BALANCED" | "PRECISE" | "ULTRA";

export interface WorkflowFindingProvenance {
  provider: string;
  source_url?: string | null;
  [k: string]: unknown;
}

export interface WorkflowUnifiedFinding {
  id?: string;
  fingerprint?: string;
  title?: string;
  file?: string;
  line?: number | null;
  severity?: string;
  validation_state?: string;
  remediation_state?: string;
  evidence_count?: number;
  source_provider?: string | null;
  provenance?: WorkflowFindingProvenance[];
  suggested_repair?: string | null;
  fix_commit_sha?: string | null;
  evidence_summary?: string | null;
  [k: string]: unknown;
}

export interface WorkflowActiveSpecialist {
  role: string;
  description?: string;
  status?: string;
  [k: string]: unknown;
}

export interface WorkflowTaskNode {
  subtask_id: string;
  stage?: string;
  assigned_agent: string;
  mission?: string;
  status: string;
  dependencies: string[];
  attempt_count?: number;
  error?: string | null;
  evidence_refs?: string[];
  [k: string]: unknown;
}

export interface WorkflowTaskGraph {
  task_id: string;
  nodes: WorkflowTaskNode[];
  [k: string]: unknown;
}

export interface WorkflowExternalFinding {
  id?: string;
  provider: string;
  file_path?: string | null;
  line?: number | null;
  severity?: string | null;
  summary?: string;
  validation_state?: string;
  provenance?: WorkflowFindingProvenance[];
  [k: string]: unknown;
}

export interface WorkflowValidationVerdict {
  finding_id: string;
  state: string;
  validator_model?: string | null;
  reasoning_summary?: string;
  needs_execution_reason?: string | null;
  [k: string]: unknown;
}

export interface WorkflowFix {
  id: string;
  status: string;
  branch?: string | null;
  commit_sha?: string | null;
  pr_url?: string | null;
  verification_verdict?: string | null;
  verification_objections?: string[];
  [k: string]: unknown;
}

export interface WorkflowSandboxLastResult {
  provider?: string;
  commit_sha?: string | null;
  exit_code?: number | null;
  outcome?: string;
  duration_s?: number | null;
  cleaned_up?: boolean;
  [k: string]: unknown;
}

export interface WorkflowSandboxProviderStatus {
  available: boolean;
  operator_action?: string | null;
  [k: string]: unknown;
}

export interface WorkflowSandboxVerification {
  available?: boolean;
  last_result?: WorkflowSandboxLastResult | null;
  providers?: Record<string, WorkflowSandboxProviderStatus>;
  [k: string]: unknown;
}

export interface WorkflowCiRepair {
  failure_class?: string;
  attributable_to_pr?: boolean;
  root_cause_summary?: string;
  iteration?: number;
  max_iterations?: number;
  action?: string;
  reason?: string;
  [k: string]: unknown;
}

export interface WorkflowEnforcement {
  checked?: boolean;
  branch?: string | null;
  enforcement_active?: boolean;
  check_required?: boolean;
  allows_admin_bypass?: boolean;
  missing_requirements?: string[];
  recommended_actions?: string[];
  error?: string | null;
  [k: string]: unknown;
}

export interface WorkflowGateBlocker {
  code?: string;
  text?: string;
  [k: string]: unknown;
}

export interface WorkflowGate {
  status?: string;
  blockers?: WorkflowGateBlocker[];
  incomplete?: string[];
  [k: string]: unknown;
}

export interface WorkflowEvent {
  kind?: string;
  at?: number | string;
  summary?: string;
  [k: string]: unknown;
}

export interface WorkflowBudget {
  mode?: string;
  remaining?: unknown;
  llm_calls?: number;
  input_tokens?: number;
  output_tokens?: number;
  known_cost_usd?: number;
  unknown_cost_calls?: number;
  cost_complete?: boolean;
  github_api_requests?: number;
  sandbox_seconds?: number;
  spent?: unknown;
  [k: string]: unknown;
}

/** Focused review passes reported by the engine (`Run.specialists`). */
export interface WorkflowSpecialists {
  enabled?: boolean;
  risk_band?: string | null;
  focus_roles?: string[];
  roles_run?: string[];
  roles_failed?: string[];
  roles_skipped?: string[];
  findings_added?: number;
  [k: string]: unknown;
}

export interface WorkflowIntelligence {
  stage?: string;
  head_sha?: string;
  base_sha?: string | null;
  tenant_id?: string | null;
  status?: string | null;
  cancelled?: boolean;
  generation?: number;
  risk_band?: string;
  coverage_complete?: boolean;
  coverage_gaps?: string[];
  active_specialists?: WorkflowActiveSpecialist[];
  task_graph?: WorkflowTaskGraph | null;
  external_providers?: WorkflowExternalProvider[];
  external_findings?: WorkflowExternalFinding[];
  unified_findings?: WorkflowUnifiedFinding[];
  validation_verdicts?: WorkflowValidationVerdict[];
  fixes?: WorkflowFix[];
  sandbox_verification?: WorkflowSandboxVerification | null;
  ci_repair?: WorkflowCiRepair | null;
  enforcement?: WorkflowEnforcement | null;
  gate?: WorkflowGate | null;
  /** Effective gate mode (repo `.pragent.yaml`/agent `workflow_gate` > backend default). */
  gate_mode?: "shadow" | "enforce" | string;
  /** Whether `gate_mode` came from a repo/agent override ("repo") or backend default ("default"). */
  gate_mode_source?: "repo" | "default" | string;
  collection?: WorkflowCollection | null;
  events?: WorkflowEvent[];
  budget?: WorkflowBudget | null;
  [k: string]: unknown;
}

export interface WorkflowOperatorResponse {
  ok?: boolean;
  status?: string;
  message?: string;
  detail?: string;
  workflow?: WorkflowIntelligence | null;
  [k: string]: unknown;
}

export interface SandboxSmokeTestResult {
  ok?: boolean;
  smoke_test?: {
    ok?: boolean;
    available?: boolean;
    provider?: string | null;
    exit_code?: number | null;
    outcome?: string;
    status?: string;
    duration_s?: number | null;
    cleaned_up?: boolean;
    error?: string | null;
    operator_action?: string | null;
    [k: string]: unknown;
  };
  provider_health?: Record<string, WorkflowSandboxProviderStatus>;
  [k: string]: unknown;
}

export interface WorkflowReputationResponse {
  tenant_id?: string | null;
  providers?: Record<string, Record<string, unknown>>;
  reviewers?: Array<{
    provider?: string;
    confirmed?: number;
    false_positives?: number;
    duplicates?: number;
    total?: number;
    precision?: number | null;
    smoothed_precision?: number | null;
    duplicate_rate?: number | null;
    [k: string]: unknown;
  }>;
  dimensions?: Record<string, Record<string, Record<string, unknown>>>;
  routing_hints?: Record<string, Record<string, unknown>>;
  [k: string]: unknown;
}

export interface WorkflowLearningProposal {
  proposal_id: string;
  id?: string;
  tenant_id?: string;
  source_repo?: string;
  status?: string;
  rule_text?: string;
  rule?: string;
  summary?: string;
  category?: string;
  target_scope?: string;
  version?: number;
  evaluation_score?: number | null;
  created_at?: string;
  [k: string]: unknown;
}

export interface WorkflowLearningResponse {
  tenant_id?: string | null;
  items?: WorkflowLearningProposal[];
  [k: string]: unknown;
}

export interface WorkflowCollection {
  state: "collected" | "pending" | "not_scheduled" | "disabled" | string;
  complete?: boolean;
  decided_by?: string;
  finding_count?: number;
  providers?: Record<string, string>;
}

/* ---------------------------------------------------------------- tenancy */

export interface TenancyMeRaw {
  tenant_id?: string;
  tenantId?: string;
  user_id?: string;
  userId?: string;
  role?: string;
  legacy?: boolean;
  members_count?: number;
  membersCount?: number;
  tenant?: { tenant_id?: string; tenantId?: string; id?: string; [k: string]: unknown } | null;
  [k: string]: unknown;
}

export interface TenancyMe {
  tenantId: string;
  userId: string;
  role: string;
  legacy: boolean;
  membersCount?: number;
  tenant?: { tenantId?: string; id?: string; [k: string]: unknown } | null;
}

export function normalizeTenancyMe(raw: TenancyMeRaw | null | undefined): TenancyMe {
  const r = raw ?? {};
  const tenantObj = r.tenant ?? null;
  const tenantId = String(r.tenantId ?? r.tenant_id ?? tenantObj?.tenantId ?? tenantObj?.tenant_id ?? tenantObj?.id ?? "");
  return {
    tenantId,
    userId: String(r.userId ?? r.user_id ?? ""),
    role: String(r.role ?? ""),
    legacy: !!r.legacy,
    membersCount: typeof r.membersCount === "number" ? r.membersCount : typeof r.members_count === "number" ? r.members_count : undefined,
    tenant: tenantObj
      ? { ...tenantObj, tenantId: String(tenantObj.tenantId ?? tenantObj.tenant_id ?? tenantObj.id ?? tenantId) }
      : null,
  };
}

export interface MemberEntry {
  user_id?: string;
  userId?: string;
  role?: string;
  updated_at?: string;
  [k: string]: unknown;
}

export interface AuditEntry {
  ts?: string;
  timestamp?: string;
  created_at?: string;
  action?: string;
  target?: string;
  user_id?: string;
  user?: string;
  userId?: string;
  role?: string;
  tenant_id?: string;
  tenantId?: string;
  [k: string]: unknown;
}

/* ----------------------------------------------------- visual verification */

export interface VisualArtifactRef {
  artifact_id: string;
  kind: "before" | "after" | "diff" | "heatmap" | "trace" | "report" | "accessibility";
  content_hash: string;
  mime_type: string;
  byte_size: number;
  width?: number | null;
  height?: number | null;
  repo: string;
  pr_number: number;
  baseline_sha: string;
  head_sha: string;
  scenario_id: string;
  checkpoint_id: string;
  storage_backend: string;
  public_url: string;
  authenticated_path: string;
  private_repo: boolean;
  created_at?: string;
  expires_at?: string | null;
  expired: boolean;
}

export interface VisualMaskRegion {
  id: string;
  selector?: string | null;
  x?: number | null;
  y?: number | null;
  width?: number | null;
  height?: number | null;
  reason: string;
  reviewed_in_base: boolean;
}

export interface VisualAssertionResult {
  assertion_id: string;
  description: string;
  passed: boolean;
  expected?: string;
  actual?: string;
  locator?: string;
  error?: string;
}

export interface VisualBrowserError {
  kind: "console_error" | "page_error" | "request_failed" | "http_error";
  message: string;
  url?: string;
  status_code?: number | null;
  route?: string;
  intentional: boolean;
  timestamp?: string;
}

export interface VisualAccessibilityViolation {
  rule_id: string;
  impact: "critical" | "serious" | "moderate" | "minor" | "unknown";
  help: string;
  description: string;
  help_url?: string;
  targets: string[];
  route: string;
  viewport: string;
  theme: string;
  source: string;
  fingerprint: string;
}

export interface VisualAccessibilityDiff {
  scan_complete: boolean;
  scanner_engine: string;
  new_violations: VisualAccessibilityViolation[];
  preexisting_violations: VisualAccessibilityViolation[];
  resolved_violations: VisualAccessibilityViolation[];
  keyboard_checks_passed: number;
  keyboard_checks_failed: number;
  blocking_new_violations: number;
  notes: string[];
  wcag_disclaimer: string;
}

export interface VisualScenarioResult {
  scenario_id: string;
  scenario_name: string;
  app_id: string;
  route: string;
  viewport: string;
  theme: string;
  browser: string;
  runtime_surface: string;
  trusted: boolean;
  outcome: "PASSED" | "DETERMINISTIC_FAILURE" | "LIKELY_FLAKY" | "INFRA_FAILURE" | "TIMED_OUT" | "NOT_EXECUTED" | "UNKNOWN";
  attempts: number;
  duration_ms: number;
  assertions: VisualAssertionResult[];
  browser_errors: VisualBrowserError[];
  failure_reason: string;
}

export interface VisualCheckpointEvidence {
  evidence_id: string;
  scenario_id: string;
  checkpoint_id: string;
  app_id: string;
  route: string;
  viewport: string;
  width: number;
  height: number;
  theme: "light" | "dark";
  browser: "chromium" | "firefox" | "webkit";
  runtime_surface: string;
  before_artifact?: VisualArtifactRef | null;
  after_artifact?: VisualArtifactRef | null;
  diff_artifact?: VisualArtifactRef | null;
  heatmap_artifact?: VisualArtifactRef | null;
  changed_pixels: number | null;
  total_pixels: number;
  changed_ratio: number | null;
  changed_percent: number | null;
  diff_threshold: number;
  before_dimensions?: [number, number] | null;
  after_dimensions?: [number, number] | null;
  dimensions_match: boolean;
  classification:
    | "UNCHANGED"
    | "EXPECTED_VISUAL_CHANGE"
    | "UNEXPECTED_VISUAL_CHANGE"
    | "NEWLY_INTRODUCED_UI"
    | "REMOVED_UI"
    | "BASELINE_UNAVAILABLE"
    | "CANDIDATE_UNAVAILABLE"
    | "INCOMPARABLE"
    | "INCOMPLETE_VERIFICATION";
  classification_reason: string;
  masks_applied: VisualMaskRegion[];
  assertions: VisualAssertionResult[];
  browser_errors: VisualBrowserError[];
  accessibility?: VisualAccessibilityDiff | null;
  baseline_sha: string;
  candidate_sha: string;
  comparison_strategy: string;
  fixture_version: string;
  capture_plan_version: string;
  provider: string;
  runner_version: string;
  baseline_cache_hit: boolean;
  captured_at: string;
}

export interface VisualAnalysisResult {
  available: boolean;
  vision_used: boolean;
  model_used?: string;
  provider_used?: string;
  fallback_reason: string;
  verdict: "pass" | "warn" | "fail" | "skip" | "unavailable";
  summary: string;
  matches_pr_intent?: boolean | null;
  intent_assessment: string;
  layout_coherence: string;
  responsive_assessment: string;
  clipping_or_overlap: string[];
  unexpected_changes: string[];
  deterministic_confirmed: string[];
  advisory_observations: Array<{
    severity: string;
    area: string;
    checkpoint_id?: string;
    message: string;
    suggestion?: string;
  }>;
  wins: string[];
  images_analyzed: number;
  score: number;
  scores: Record<string, number>;
  prompt_injection_detected?: boolean;
}

export interface VisualApproval {
  approval_id: string;
  repo: string;
  pr_number: number;
  baseline_sha: string;
  head_sha: string;
  evidence_digest: string;
  policy_version: string;
  approved_by: string;
  reason: string;
  approved_at: string;
}

export interface VisualVerificationReport {
  report_id: string;
  tenant_id: string;
  repo: string;
  pr_number: number;
  revision: {
    repo: string;
    target_branch: string;
    base_sha: string;
    merge_base_sha?: string | null;
    head_sha: string;
    comparison_strategy: "target_branch" | "merge_base" | "merge_candidate";
  };
  policy_mode: "off" | "advisory" | "enforce";
  policy_version: string;
  status:
    | "PENDING"
    | "PASSED"
    | "PASSED_WITH_CHANGES"
    | "APPROVAL_REQUIRED"
    | "FAILED"
    | "INCOMPLETE"
    | "NOT_APPLICABLE"
    | "STALE";
  plan_digest: string;
  evidence_digest: string;
  coverage: {
    required_planned: number;
    required_completed: number;
    optional_planned: number;
    optional_completed: number;
    baseline_cache_hits: number;
    missing_reasons: string[];
    incomplete_file_list: boolean;
    budget_exceeded: boolean;
    provider_unavailable: boolean;
    surface_coverage: Record<string, string>;
  };
  checkpoints: VisualCheckpointEvidence[];
  scenario_results: VisualScenarioResult[];
  accessibility: VisualAccessibilityDiff;
  browser_errors: VisualBrowserError[];
  findings: Array<{
    finding_id: string;
    kind: string;
    severity: string;
    blocking: boolean;
    confirmed_deterministic: boolean;
    title: string;
    message: string;
    suggestion?: string;
    route?: string;
    viewport?: string;
    theme?: string;
    source: string;
  }>;
  ai_analysis: VisualAnalysisResult;
  approvals: VisualApproval[];
  resource_usage: {
    wall_clock_seconds: number;
    sandbox_seconds: number;
    screenshots_captured: number;
    baseline_cache_hits: number;
    deduplicated_artifacts: number;
    llm_calls: number;
    llm_images_sent: number;
  };
  comment_url?: string;
  created_at: string;
  updated_at: string;
}

export interface VisualHistoryEntry {
  head_sha: string;
  baseline_sha: string;
  report_id: string;
  status: string;
  policy_mode: string;
  evidence_digest: string;
  checkpoints_count: number;
  blocking_count: number;
  updated_at: string;
}

export interface VisualVerificationConfig {
  enabled: boolean;
  mode: "off" | "advisory" | "enforce";
  policy_version?: string;
  comparison_strategy: "target_branch" | "merge_base" | "merge_candidate";
  routes: string[];
  viewports: ("desktop" | "mobile" | "tablet")[];
  themes: "light" | "dark" | "both";
  browsers: ("chromium" | "firefox" | "webkit")[];
  max_screenshots: number;
  max_scenarios?: number;
  execution_budget_s?: number;
  diff_threshold?: number;
  ready_selector?: string;
  human_approval_required?: boolean;
  accessibility?: {
    enabled: boolean;
    fail_on_new_impacts: ("critical" | "serious" | "moderate" | "minor")[];
    block_existing: boolean;
    ignore_rules: string[];
  };
  vision?: {
    enabled: boolean;
    allow_private_images: boolean;
    max_images: number;
  };
  [k: string]: unknown;
}

export interface PullVisualResponse {
  repo: string;
  pr_number: number;
  report: VisualVerificationReport | null;
  history: VisualHistoryEntry[];
  config: VisualVerificationConfig;
}
