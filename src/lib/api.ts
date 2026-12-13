import { useApp } from "./store";
import { parseJsonLoose, tauriInvoke, tauriUnavailable } from "./tauri";

/* Backend access: the Rust proxy first (no CORS, token stays out of the webview
 * network stack), falling back to fetch() when running outside Tauri. */

export const backendUrl = () => useApp.getState().backendUrl;
const apiToken = () => useApp.getState().secrets.api;

function fetchOptions(extra?: RequestInit, timeoutMs = 15000): RequestInit {
  const opts: RequestInit = { ...(extra || {}) };
  if (typeof AbortSignal !== "undefined" && "timeout" in AbortSignal) {
    opts.signal = AbortSignal.timeout(timeoutMs);
  }
  return opts;
}

export async function apiGet<T = any>(path: string, baseOverride?: string, timeoutMs = 15000): Promise<T> {
  const base = (baseOverride || backendUrl()).replace(/\/+$/, "");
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
  [k: string]: unknown;
}

export interface SandboxSmokeTestResult {
  ok?: boolean;
  available?: boolean;
  provider?: string | null;
  exit_code?: number | null;
  outcome?: string;
  duration_s?: number | null;
  cleaned_up?: boolean;
  error?: string | null;
  providers?: Record<string, WorkflowSandboxProviderStatus>;
  [k: string]: unknown;
}

export interface WorkflowReputationResponse {
  repo?: string | null;
  reviewers?: Array<{
    provider?: string;
    role?: string;
    precision?: number | null;
    total?: number;
    confirmed?: number;
    dismissed?: number;
    [k: string]: unknown;
  }>;
  [k: string]: unknown;
}

export interface WorkflowLearningResponse {
  repo?: string | null;
  items?: Array<{
    id: string;
    status?: string;
    summary?: string;
    rule?: string;
    confidence?: number;
    created_at?: string;
    [k: string]: unknown;
  }>;
  [k: string]: unknown;
}

export function repoApiPath(repo: string): string {
  const [owner, name] = repo.trim().split("/");
  return `/repos/${encodeURIComponent(owner)}/${encodeURIComponent(name)}`;
}

export function getPullWorkflow(repo: string, pr: number, timeoutMs = 20000): Promise<WorkflowIntelligence> {
  return apiGet<WorkflowIntelligence>(`${repoApiPath(repo)}/pulls/${pr}/workflow`, undefined, timeoutMs);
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
  body?: { deeper?: boolean; commands?: string[] },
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

export function getMergeGateEnforcement(repo: string): Promise<WorkflowEnforcement> {
  return apiGet<WorkflowEnforcement>(`${repoApiPath(repo)}/merge-gate/enforcement`);
}

export function runSandboxSmokeTest(body?: { provider?: string; repo?: string }): Promise<SandboxSmokeTestResult> {
  return apiMut<SandboxSmokeTestResult>("POST", "/sandboxes/smoke-test", body ?? {}, undefined, undefined, 60000);
}

export function getWorkflowReputation(repo?: string): Promise<WorkflowReputationResponse> {
  return apiGet<WorkflowReputationResponse>(
    `/workflow/reputation${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`,
  );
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
