import { useApp } from "./store";
import { parseJsonLoose, tauriInvoke, tauriUnavailable } from "./tauri";

/* Backend access: the Rust proxy first (no CORS, token stays out of the webview
 * network stack), falling back to fetch() when running outside Tauri. */

export const backendUrl = () => useApp.getState().backendUrl;
const apiToken = () => useApp.getState().secrets.api;

// Concurrent identical GETs (boot + the page that just mounted, reload + poll)
// share one request; the entry is dropped as soon as it settles so the next
// call always reads fresh data.
const inflightGets = new Map<string, Promise<unknown>>();

// Bumped after a successful mutation so callers never join a GET that started
// before the mutation landed.
let dataEpoch = 0;
export const dataEpochNow = () => dataEpoch;
function markDataChanged() {
  dataEpoch += 1;
  inflightGets.clear();
}

function fetchOptions(extra?: RequestInit, timeoutMs = 15000): RequestInit {
  const opts: RequestInit = { ...(extra || {}) };
  if (typeof AbortSignal !== "undefined" && "timeout" in AbortSignal) {
    opts.signal = AbortSignal.timeout(timeoutMs);
  }
  return opts;
}

async function apiGetUncached<T>(path: string, base: string, timeoutMs: number): Promise<T> {
  const token = apiToken();
  let raw: unknown;
  try {
    raw = await tauriInvoke("backend_mutate", {
      method: "GET",
      backendUrl: base,
      path,
      bodyJson: null,
      apiToken: token || null,
    });
  } catch (e) {
    if (!tauriUnavailable(e)) throw e;
  }
  if (raw !== undefined) {
    const d = parseJsonLoose(raw);
    if (d !== null) return d as T;
    throw new Error("backend returned a non-JSON response");
  }
  const headers: Record<string, string> = token ? { Authorization: "Bearer " + token } : {};
  const r = await fetch(base + path, fetchOptions({ headers }, timeoutMs));
  if (!r.ok) throw new Error("HTTP " + r.status + " " + (await r.text()).slice(0, 300));
  return r.json() as Promise<T>;
}

export function apiGet<T = any>(path: string, baseOverride?: string, timeoutMs = 15000): Promise<T> {
  const base = (baseOverride || backendUrl()).replace(/\/+$/, "");
  const key = `${base}|${apiToken()}|${path}|${timeoutMs}`;
  const pending = inflightGets.get(key);
  if (pending) return pending as Promise<T>;
  const req = apiGetUncached<T>(path, base, timeoutMs);
  inflightGets.set(key, req);
  const done = () => {
    if (inflightGets.get(key) === req) inflightGets.delete(key);
  };
  req.then(done, done);
  return req;
}

export async function apiMut<T = any>(
  method: string,
  path: string,
  body?: unknown,
  baseOverride?: string,
  tokenOverride?: string,
  timeoutMs = 15000,
): Promise<T> {
  const base = (baseOverride || backendUrl()).replace(/\/+$/, "");
  const token = tokenOverride !== undefined ? tokenOverride : apiToken();
  let raw: unknown;
  try {
    raw = await tauriInvoke("backend_mutate", {
      method,
      backendUrl: base,
      path,
      bodyJson: body === undefined ? null : JSON.stringify(body || {}),
      apiToken: token || null,
    });
  } catch (e) {
    if (!tauriUnavailable(e)) throw e;
  }
  if (raw !== undefined) {
    const d = parseJsonLoose(raw);
    markDataChanged();
    return (d !== null ? d : raw) as T;
  }
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (token) headers["Authorization"] = "Bearer " + token;
  const r = await fetch(
    base + path,
    fetchOptions(
      {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body || {}),
      },
      timeoutMs,
    ),
  );
  if (!r.ok) throw new Error("HTTP " + r.status + " " + (await r.text()).slice(0, 300));
  const t = await r.text();
  markDataChanged();
  return (t ? parseJsonLoose(t) : {}) as T;
}

/* ------------------------------------------------- Helios workflow intelligence */

export type WorkflowBudgetMode = "BUDGET" | "BALANCED" | "PRECISE" | "ULTRA";

export interface WorkflowExternalProvider {
  provider?: string;
  state?: string;
  [k: string]: unknown;
}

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

export interface WorkflowFixVerification {
  file?: string;
  verdict?: string;
  confidence?: number;
  objections?: string[];
  attempts?: number;
  available?: boolean;
  reason?: string;
  [k: string]: unknown;
}

export interface WorkflowFix {
  id: string;
  status: string;
  branch?: string | null;
  commit_sha?: string | null;
  pr_url?: string | null;
  verification?: WorkflowFixVerification[];
  iterations?: number;
  verification_verdict?: string | null;
  verification_objections?: string[];
  [k: string]: unknown;
}

export interface WorkflowSandboxLastResult {
  ok?: boolean;
  smoke_verified?: boolean;
  execution_gate_satisfied?: boolean;
  provider?: string;
  status?: string;
  commit_sha?: string | null;
  exit_code?: number | null;
  outcome?: string;
  duration_s?: number | null;
  cleaned_up?: boolean;
  error?: string | null;
  operator_action?: string | null;
  gate_note?: string | null;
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
  repo?: string | null;
  branch?: string | null;
  checked?: boolean;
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

export interface WorkflowCollection {
  state: string;
  complete?: boolean;
  decided_by?: string;
  finding_count?: number;
  providers?: Record<string, string>;
}

export interface WorkflowIntelligence {
  stage?: string | null;
  head_sha?: string | null;
  base_sha?: string | null;
  tenant_id?: string | null;
  status?: string | null;
  cancelled?: boolean;
  generation?: number | null;
  risk_band?: string | null;
  coverage_complete?: boolean | null;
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
  gate_mode?: string;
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
  verification?: WorkflowSandboxLastResult | null;
  [k: string]: unknown;
}

export interface SandboxSmokeTestResult {
  ok: boolean;
  smoke_test?: WorkflowSandboxLastResult | null;
  provider_health?: {
    checked_at?: string;
    providers?: Record<string, WorkflowSandboxProviderStatus>;
    available_providers?: string[];
    cloud_providers_available?: string[];
    operator_actions?: string[];
    [k: string]: unknown;
  } | null;
  [k: string]: unknown;
}

export interface WorkflowReputationResponse {
  tenant_id?: string | null;
  providers?: Record<string, unknown>;
  reviewers?: Array<{
    provider?: string;
    role?: string;
    precision?: number | null;
    smoothed_precision?: number | null;
    duplicate_rate?: number | null;
    total?: number;
    confirmed?: number;
    false_positives?: number;
    duplicates?: number;
    dismissed?: number;
    [k: string]: unknown;
  }>;
  dimensions?: Record<string, unknown>;
  routing_hints?: unknown;
  [k: string]: unknown;
}

export interface WorkflowLearningProposal {
  proposal_id: string;
  tenant_id?: string;
  source_repo?: string;
  source_pr?: number | null;
  source_head_sha?: string;
  finding_ids?: string[];
  evidence_refs?: string[];
  rule_text: string;
  category?: string;
  target_scope?: string;
  status?: string;
  version?: number;
  evaluation_score?: number | null;
  evaluation_notes?: string;
  created_at?: string;
  [k: string]: unknown;
}

export interface WorkflowLearningResponse {
  tenant_id?: string | null;
  items?: WorkflowLearningProposal[];
  [k: string]: unknown;
}

export interface PullDetailSummary {
  repo?: string;
  pr_number?: number;
  pr?: {
    title?: string;
    base_ref?: string;
    head_ref?: string;
    head_sha?: string;
    [k: string]: unknown;
  } | null;
  [k: string]: unknown;
}

export function repoApiPath(repo: string): string {
  const [owner, name] = repo.trim().split("/");
  return `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`;
}

export function getPullWorkflow(repo: string, pr: number, timeoutMs = 20000): Promise<WorkflowIntelligence> {
  return apiGet<WorkflowIntelligence>(`${repoApiPath(repo)}/pulls/${pr}/workflow`, undefined, timeoutMs);
}

export function getPullDetail(repo: string, pr: number, timeoutMs = 15000): Promise<PullDetailSummary> {
  return apiGet<PullDetailSummary>(`${repoApiPath(repo)}/pulls/${pr}/detail`, undefined, timeoutMs);
}

export function reconcileWorkflow(
  repo: string,
  pr: number,
  body?: { force?: boolean; reason?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>(
    "POST",
    `${repoApiPath(repo)}/pulls/${pr}/workflow/reconcile`,
    body ?? {},
    undefined,
    undefined,
    60000,
  );
}

export function retryWorkflow(
  repo: string,
  pr: number,
  body?: { stage?: string; subtask_id?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>(
    "POST",
    `${repoApiPath(repo)}/pulls/${pr}/workflow/retry`,
    body ?? {},
    undefined,
    undefined,
    60000,
  );
}

export function cancelWorkflow(
  repo: string,
  pr: number,
  body?: { reason?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>(
    "POST",
    `${repoApiPath(repo)}/pulls/${pr}/workflow/cancel`,
    body ?? {},
  );
}

export function verifyWorkflow(
  repo: string,
  pr: number,
  body?: { provider?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>(
    "POST",
    `${repoApiPath(repo)}/pulls/${pr}/workflow/verify`,
    body ?? {},
    undefined,
    undefined,
    60000,
  );
}

export function setWorkflowBudget(
  repo: string,
  pr: number,
  mode: WorkflowBudgetMode,
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>(
    "POST",
    `${repoApiPath(repo)}/pulls/${pr}/workflow/budget`,
    { mode },
  );
}

export function getMergeGateEnforcement(repo: string, branch?: string): Promise<WorkflowEnforcement> {
  const query = branch?.trim() ? `?branch=${encodeURIComponent(branch.trim())}` : "";
  return apiGet<WorkflowEnforcement>(`${repoApiPath(repo)}/merge-gate/enforcement${query}`);
}

export function runSandboxSmokeTest(body?: { provider?: string }): Promise<SandboxSmokeTestResult> {
  return apiMut<SandboxSmokeTestResult>("POST", "/sandboxes/smoke-test", body ?? {}, undefined, undefined, 60000);
}

export function getWorkflowReputation(): Promise<WorkflowReputationResponse> {
  return apiGet<WorkflowReputationResponse>("/workflow/reputation");
}

export function getWorkflowLearning(repo?: string): Promise<WorkflowLearningResponse> {
  return apiGet<WorkflowLearningResponse>(
    `/workflow/learning${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`,
  );
}

export function approveWorkflowLearning(
  id: string,
  body?: { reason?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>("POST", `/workflow/learning/${encodeURIComponent(id)}/approve`, body ?? {});
}

export function rollbackWorkflowLearning(
  id: string,
  body?: { reason?: string },
): Promise<WorkflowOperatorResponse> {
  return apiMut<WorkflowOperatorResponse>("POST", `/workflow/learning/${encodeURIComponent(id)}/rollback`, body ?? {});
}

/* ----------------------------------------------------- visual verification */

export interface DesktopVisualArtifactRef {
  artifact_id: string;
  kind: string;
  content_hash: string;
  mime_type: string;
  byte_size: number;
  width?: number | null;
  height?: number | null;
  authenticated_path: string;
  public_url: string;
  private_repo: boolean;
  expired: boolean;
}

export interface DesktopVisualCheckpoint {
  evidence_id: string;
  scenario_id: string;
  checkpoint_id: string;
  route: string;
  viewport: string;
  width: number;
  height: number;
  theme: "light" | "dark";
  browser: string;
  runtime_surface: string;
  before_artifact?: DesktopVisualArtifactRef | null;
  after_artifact?: DesktopVisualArtifactRef | null;
  diff_artifact?: DesktopVisualArtifactRef | null;
  heatmap_artifact?: DesktopVisualArtifactRef | null;
  changed_pixels: number | null;
  total_pixels: number;
  changed_percent: number | null;
  classification: string;
  classification_reason: string;
  baseline_sha: string;
  candidate_sha: string;
  baseline_cache_hit: boolean;
}

export interface DesktopVisualReport {
  report_id: string;
  repo: string;
  pr_number: number;
  status: string;
  policy_mode: string;
  evidence_digest: string;
  revision: {
    base_sha: string;
    merge_base_sha?: string | null;
    head_sha: string;
    comparison_strategy: string;
  };
  coverage: {
    required_planned: number;
    required_completed: number;
    baseline_cache_hits: number;
    missing_reasons: string[];
    surface_coverage: Record<string, string>;
  };
  checkpoints: DesktopVisualCheckpoint[];
  scenario_results: Array<{
    scenario_id: string;
    viewport: string;
    theme: string;
    browser: string;
    outcome: string;
    failure_reason: string;
  }>;
  accessibility: {
    scan_complete: boolean;
    new_violations: Array<{ rule_id: string; impact: string; help: string; fingerprint: string }>;
    preexisting_violations: Array<{ rule_id: string; impact: string }>;
    blocking_new_violations: number;
    wcag_disclaimer: string;
  };
  browser_errors: Array<{ kind: string; message: string; intentional: boolean }>;
  ai_analysis: {
    available: boolean;
    verdict: string;
    summary: string;
    fallback_reason: string;
    score: number;
  };
  updated_at: string;
}

export interface DesktopPullVisualResponse {
  repo: string;
  pr_number: number;
  report: DesktopVisualReport | null;
  history: Array<{
    head_sha: string;
    baseline_sha: string;
    status: string;
    updated_at: string;
  }>;
}

export function getPullVisual(
  repo: string,
  pr: number,
  headSha?: string,
  timeoutMs = 20000,
): Promise<DesktopPullVisualResponse> {
  const qs = headSha ? `?head_sha=${encodeURIComponent(headSha)}` : "";
  return apiGet<DesktopPullVisualResponse>(`${repoApiPath(repo)}/pulls/${pr}/visual${qs}`, undefined, timeoutMs);
}

export function triggerPullVisualVerify(
  repo: string,
  pr: number,
): Promise<{ ok: boolean; report: DesktopVisualReport }> {
  return apiMut("POST", `${repoApiPath(repo)}/pulls/${pr}/visual/verify`, {}, undefined, undefined, 90000);
}

export function approvePullVisual(
  repo: string,
  pr: number,
  body: { head_sha: string; baseline_sha: string; evidence_digest: string; reason?: string },
): Promise<{ ok: boolean; report: DesktopVisualReport }> {
  return apiMut("POST", `${repoApiPath(repo)}/pulls/${pr}/visual/approve`, body);
}

export async function fetchVisualArtifactObjectUrl(
  path: string,
  options?: { baseOverride?: string; signal?: AbortSignal },
): Promise<string> {
  const base = (options?.baseOverride || backendUrl()).replace(/\/+$/, "");
  const token = apiToken();
  const normPath = path.startsWith("/") ? path : `/${path}`;

  // Prefer Tauri's authenticated binary proxy so Bearer credentials stay out of webview URLs.
  try {
    const res = await tauriInvoke<{ content_type: string; data_base64: string }>("backend_fetch_binary", {
      backendUrl: base,
      path: normPath,
      apiToken: token || null,
    });
    if (res && typeof res.data_base64 === "string") {
      const bin = atob(res.data_base64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
      const blob = new Blob([bytes], { type: res.content_type || "image/png" });
      return URL.createObjectURL(blob);
    }
  } catch (e) {
    if (!tauriUnavailable(e)) throw e;
  }

  const headers: Record<string, string> = { Accept: "image/png, image/*, application/octet-stream" };
  if (token) headers["Authorization"] = `Bearer ${token}`;
  const resp = await fetch(base + normPath, { headers, signal: options?.signal });
  if (!resp.ok) {
    const txt = (await resp.text().catch(() => "")).slice(0, 200);
    throw new Error(`HTTP ${resp.status}${txt ? `: ${txt}` : ""}`);
  }
  const blob = await resp.blob();
  return URL.createObjectURL(blob);
}
