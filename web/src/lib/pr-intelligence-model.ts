// Pure view-model, honesty-tone, and stale-response race guard helpers for PrIntelligence.
// Kept framework-free so Vitest tests run directly in Node without loading UI icon bundles.
import type { Tone } from "../components/ui";
import type {
  FixVerification,
  WorkflowBudget,
  WorkflowBudgetMode,
  WorkflowFix,
  WorkflowIntelligence,
  WorkflowTaskGraph,
  WorkflowTaskNode,
  WorkflowUnifiedFinding,
} from "./api";

export const BUDGET_MODES: readonly WorkflowBudgetMode[] = ["BUDGET", "BALANCED", "PRECISE", "ULTRA"] as const;

export const WORK_STATES = [
  "planned",
  "running",
  "completed",
  "verified",
  "failed",
  "unavailable",
  "stale",
  "human_required",
] as const;

export type WorkState = (typeof WORK_STATES)[number];

export interface WorkStateMeta {
  state: WorkState;
  label: string;
  tone: Tone;
  pulse?: boolean;
  description: string;
}

/**
 * Visual metadata for the 8 canonical Helios work states.
 * Strict honesty rule: ONLY `verified` uses tone "success".
 */
export const WORK_STATE_META: Record<WorkState, WorkStateMeta> = {
  planned: {
    state: "planned",
    label: "Planned",
    tone: "neutral",
    description: "Scheduled and waiting to run",
  },
  running: {
    state: "running",
    label: "Running",
    tone: "info",
    pulse: true,
    description: "Currently in progress",
  },
  completed: {
    state: "completed",
    label: "Completed",
    tone: "info",
    description: "Finished without execution verification",
  },
  verified: {
    state: "verified",
    label: "Verified",
    tone: "success",
    description: "Verified by real execution evidence",
  },
  failed: {
    state: "failed",
    label: "Failed",
    tone: "danger",
    description: "Execution or stage failed",
  },
  unavailable: {
    state: "unavailable",
    label: "Unavailable",
    tone: "neutral",
    description: "Provider, sandbox, or data unavailable",
  },
  stale: {
    state: "stale",
    label: "Stale",
    tone: "warning",
    description: "Outdated relative to latest PR head",
  },
  human_required: {
    state: "human_required",
    label: "Human required",
    tone: "warning",
    description: "Requires operator or reviewer decision",
  },
};

export function clean(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

export function humanize(value: string): string {
  return value.replace(/[_-]+/g, " ").trim();
}

/**
 * Map arbitrary backend state strings into one of the 8 canonical work states.
 * Strict honesty: `completed`, `review_only`, `fixed`, `passed` (without verified
 * execution) NEVER promote to `verified`.
 */
export function classifyWorkState(raw: string | null | undefined): WorkState {
  const s = (raw ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!s) return "unavailable";
  if (s === "verified" || s === "sandbox_verified" || s === "execution_verified" || s === "verified_pass") {
    return "verified";
  }
  if (s === "stale" || s === "outdated" || s === "superseded") {
    return "stale";
  }
  if (
    s === "human_required" ||
    s === "human_review" ||
    s === "needs_human" ||
    s === "escalated" ||
    s === "awaiting_human" ||
    s === "approval_required" ||
    s === "needs_execution" ||
    s === "blocked"
  ) {
    return "human_required";
  }
  if (
    s === "failed" ||
    s === "dead_letter" ||
    s === "deadletter" ||
    s === "error" ||
    s === "crashed" ||
    s === "rejected" ||
    s === "not_fixed" ||
    s === "denied" ||
    s === "cancelled" ||
    s === "canceled" ||
    s === "timed_out" ||
    s === "timeout"
  ) {
    return "failed";
  }
  if (s === "running" || s === "in_progress" || s === "executing" || s === "active" || s === "retrying" || s === "reconciling") {
    return "running";
  }
  if (s === "planned" || s === "pending" || s === "queued" || s === "scheduled" || s === "not_started" || s === "waiting") {
    return "planned";
  }
  if (
    s === "unavailable" ||
    s === "disabled" ||
    s === "unconfigured" ||
    s === "not_configured" ||
    s === "skipped" ||
    s === "missing" ||
    s === "unverified" ||
    s === "unknown" ||
    s === "not_scheduled"
  ) {
    return "unavailable";
  }
  if (
    s === "completed" ||
    s === "complete" ||
    s === "done" ||
    s === "finished" ||
    s === "reviewed" ||
    s === "review_only" ||
    s === "fixed" ||
    s === "applied" ||
    s === "passed" ||
    s === "pass" ||
    s === "approved" ||
    s === "partial" ||
    s === "confirmed" ||
    s === "dismissed"
  ) {
    return "completed";
  }
  return "unavailable";
}

export function workStateMeta(state: WorkState): WorkStateMeta {
  return WORK_STATE_META[state];
}

/**
 * Strict gate status tone: ONLY literal `"MERGE_READY"` gets `"success"`.
 * `review_only`, `unavailable`, `stale`, `human_required`, etc. NEVER get `"success"`.
 */
export function gateStatusTone(status: string | null | undefined): Tone {
  const s = clean(status);
  if (!s) return "neutral";
  if (s === "MERGE_READY") return "success";
  if (/^(unavailable|unknown)$/i.test(s)) return "neutral";
  if (/block|fail|reject|not[_ ]ready|deny|cancel/i.test(s)) return "danger";
  return "warning";
}

/**
 * Strict sandbox execution tone: ONLY `"verified"` or explicit passing execution with exit_code === 0
 * gets `"success"`, and only when overall probe success / cleanup did not fail and the result is not smoke-only.
 * Summary-only or missing-exit outcomes never get `"success"`.
 */
export function sandboxOutcomeTone(
  outcome: string | null | undefined,
  exitCode?: number | null,
  opts?: { ok?: boolean | null; cleanedUp?: boolean | null; smokeOnly?: boolean },
): Tone {
  if (opts?.ok === false || opts?.cleanedUp === false) return "danger";
  const s = (outcome ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!s) {
    if (typeof exitCode === "number" && exitCode !== 0) return "danger";
    return "neutral";
  }
  if (s === "verified" || s === "verified_pass") {
    if (typeof exitCode === "number" && exitCode !== 0) return "danger";
    return opts?.smokeOnly ? "info" : "success";
  }
  if ((s === "passed" || s === "pass") && exitCode === 0) {
    return opts?.smokeOnly ? "info" : "success";
  }
  if (typeof exitCode === "number" && exitCode !== 0) return "danger";
  if (/fail|error|crash|reject|cancel/.test(s)) return "danger";
  if (/unavailable|disabled|unconfigured|skipped|unknown/.test(s)) return "neutral";
  return "warning";
}

const FIX_VERDICT_RANK: Record<string, number> = {
  not_fixed: 5,
  failed: 5,
  rejected: 5,
  partial: 4,
  needs_execution: 4,
  human_required: 4,
  stale: 4,
  unverified: 3,
  fixed: 2,
  completed: 2,
  review_only: 2,
  verified: 1,
  sandbox_verified: 1,
};

export interface FixVerificationSummary {
  overallVerdict: string | null;
  files: FixVerification[];
  iterations: number | null;
  legacyObjections: string[];
}

/** Extract per-file verification evidence from FixRun.verification[], falling back to legacy fields when absent. */
export function summarizeFixVerification(fx: WorkflowFix): FixVerificationSummary {
  const rawList = (fx as { verification?: unknown }).verification;
  const files = Array.isArray(rawList)
    ? rawList.filter((v): v is FixVerification => !!v && typeof v === "object")
    : [];
  const rawIterations = (fx as { iterations?: unknown }).iterations;
  const iterations = typeof rawIterations === "number" && Number.isFinite(rawIterations) ? rawIterations : null;
  if (files.length > 0) {
    let worstVerdict: string | null = null;
    let worstRank = 0;
    for (const entry of files) {
      const v = clean(entry.verdict);
      if (!v) continue;
      const key = v.toLowerCase().replace(/[\s-]+/g, "_");
      const rank = FIX_VERDICT_RANK[key] ?? 3;
      if (rank >= worstRank) {
        worstRank = rank;
        worstVerdict = v;
      }
    }
    return { overallVerdict: worstVerdict, files, iterations, legacyObjections: [] };
  }
  const legacyVerdict = clean(fx.verification_verdict);
  const legacyObjections = Array.isArray(fx.verification_objections)
    ? fx.verification_objections.filter((o): o is string => typeof o === "string" && !!o.trim())
    : [];
  return { overallVerdict: legacyVerdict, files: [], iterations, legacyObjections };
}

/**
 * Strict fix verification tone: ONLY `"verified"` gets `"success"`.
 * `"fixed"` without execution verification gets `"info"`, never green.
 */
export function fixVerificationTone(verdict: string | null | undefined): Tone {
  const s = (verdict ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!s) return "neutral";
  if (s === "verified" || s === "sandbox_verified") return "success";
  if (s === "not_fixed" || s === "failed" || s === "rejected") return "danger";
  if (s === "partial" || s === "needs_execution" || s === "human_required" || s === "stale") return "warning";
  if (s === "fixed" || s === "completed" || s === "review_only") return "info";
  return "neutral";
}

/** Normalize multi-reviewer provenance badges for an individual finding. */
export function formatFindingProvenance(
  finding: Pick<WorkflowUnifiedFinding, "source_provider" | "provenance">,
): Array<{ provider: string; sourceUrl: string | null }> {
  const byKey = new Map<string, { provider: string; sourceUrl: string | null }>();
  const add = (providerRaw: unknown, urlRaw?: unknown) => {
    const provider = clean(providerRaw);
    if (!provider) return;
    const key = provider.toLowerCase();
    const sourceUrl = clean(urlRaw);
    const existing = byKey.get(key);
    if (!existing) {
      byKey.set(key, { provider, sourceUrl });
    } else if (!existing.sourceUrl && sourceUrl) {
      existing.sourceUrl = sourceUrl;
    }
  };
  if (Array.isArray(finding.provenance)) {
    for (const item of finding.provenance) {
      if (typeof item === "string") add(item);
      else if (item && typeof item === "object") add(item.provider, item.source_url);
    }
  }
  add(finding.source_provider);
  return [...byKey.values()];
}

export interface TaskNodeInspection {
  node: WorkflowTaskNode;
  workState: WorkState;
  dependencies: Array<{ subtask_id: string; found: boolean; status: string; workState: WorkState }>;
  dependents: Array<{ subtask_id: string; status: string; workState: WorkState }>;
}

/** Resolve a selected task graph node together with its dependencies and downstream dependents. */
export function inspectTaskNode(
  graph: WorkflowTaskGraph | null | undefined,
  subtaskId: string | null | undefined,
): TaskNodeInspection | null {
  if (!graph || !Array.isArray(graph.nodes) || !subtaskId) return null;
  const byId = new Map(graph.nodes.map((n) => [n.subtask_id, n]));
  const node = byId.get(subtaskId);
  if (!node) return null;
  const deps = (Array.isArray(node.dependencies) ? node.dependencies : []).map((depId) => {
    const depNode = byId.get(depId);
    const status = depNode?.status ?? "unavailable";
    return {
      subtask_id: depId,
      found: !!depNode,
      status,
      workState: classifyWorkState(status),
    };
  });
  const dependents = graph.nodes
    .filter((candidate) => Array.isArray(candidate.dependencies) && candidate.dependencies.includes(node.subtask_id))
    .map((candidate) => ({
      subtask_id: candidate.subtask_id,
      status: candidate.status,
      workState: classifyWorkState(candidate.status),
    }));
  return {
    node,
    workState: classifyWorkState(node.status),
    dependencies: deps,
    dependents,
  };
}

export interface BudgetCostSummary {
  mode: string | null;
  llmCalls: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  totalTokens: number | null;
  knownCostUsd: number | null;
  unknownCostCalls: number;
  costComplete: boolean;
  incompleteCostNotice: string | null;
  githubApiRequests: number | null;
  sandboxSeconds: number | null;
  remaining: string | null;
  spent: string | null;
  hasAnyData: boolean;
}

function finiteNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function formatRemaining(value: unknown): string | null {
  if (value == null) return null;
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : null;
  if (typeof value === "string") return value.trim() || null;
  if (typeof value === "boolean") return String(value);
  try {
    const s = JSON.stringify(value);
    return s && s !== "{}" && s !== "[]" ? s : null;
  } catch {
    return null;
  }
}

/** Build an honest token & cost breakdown; explicitly flags unknown-cost calls. */
export function summarizeBudgetCost(budget: WorkflowBudget | null | undefined): BudgetCostSummary {
  const mode = clean(budget?.mode);
  const llmCalls = finiteNumber(budget?.llm_calls);
  const inputTokens = finiteNumber(budget?.input_tokens);
  const outputTokens = finiteNumber(budget?.output_tokens);
  const totalTokens =
    inputTokens != null || outputTokens != null ? (inputTokens ?? 0) + (outputTokens ?? 0) : null;
  const knownCostUsd = finiteNumber(budget?.known_cost_usd);
  const unknownCostCalls = Math.max(0, Math.floor(finiteNumber(budget?.unknown_cost_calls) ?? 0));
  const githubApiRequests = finiteNumber(budget?.github_api_requests);
  const sandboxSeconds = finiteNumber(budget?.sandbox_seconds);
  const remaining = formatRemaining(budget?.remaining);
  const spent = formatRemaining(budget?.spent);
  const costComplete = budget?.cost_complete !== false && unknownCostCalls === 0;
  const incompleteCostNotice = !costComplete
    ? unknownCostCalls > 0
      ? `Cost incomplete: ${unknownCostCalls} LLM ${unknownCostCalls === 1 ? "call" : "calls"} had unknown model pricing and ${unknownCostCalls === 1 ? "is" : "are"} excluded from known USD.`
      : "Cost incomplete: one or more LLM calls could not be priced and are excluded from known USD."
    : null;
  const hasAnyData =
    !!mode ||
    llmCalls != null ||
    totalTokens != null ||
    knownCostUsd != null ||
    unknownCostCalls > 0 ||
    githubApiRequests != null ||
    sandboxSeconds != null ||
    !!remaining ||
    !!spent ||
    budget?.cost_complete === false;
  return {
    mode,
    llmCalls,
    inputTokens,
    outputTokens,
    totalTokens,
    knownCostUsd,
    unknownCostCalls,
    costComplete,
    incompleteCostNotice,
    githubApiRequests,
    sandboxSeconds,
    remaining,
    spent,
    hasAnyData,
  };
}

export interface StaleResponseToken {
  readonly seq: number;
  readonly scopeKey: string;
}

export interface StaleResponseGuard {
  begin(scopeKey: string): { token: StaleResponseToken; signal: AbortSignal };
  isCurrent(token: StaleResponseToken): boolean;
  invalidate(): void;
}

/**
 * Race guard for PR workflow fetches: aborts superseded requests and rejects
 * out-of-order responses whenever a newer request starts or the PR changes.
 */
export function createStaleResponseGuard(): StaleResponseGuard {
  let seq = 0;
  let activeScope: string | null = null;
  let controller: AbortController | null = null;

  return {
    begin(scopeKey: string) {
      if (controller) controller.abort();
      controller = new AbortController();
      seq += 1;
      activeScope = scopeKey;
      return {
        token: { seq, scopeKey },
        signal: controller.signal,
      };
    },
    isCurrent(token: StaleResponseToken) {
      return token.seq === seq && token.scopeKey === activeScope;
    },
    invalidate() {
      seq += 1;
      activeScope = null;
      if (controller) {
        controller.abort();
        controller = null;
      }
    },
  };
}

/** True only when the payload actually reports something verifiable. */
export function hasWorkflowData(data: WorkflowIntelligence): boolean {
  return (
    !!clean(data.stage) ||
    !!clean(data.status) ||
    typeof data.cancelled === "boolean" ||
    !!clean(data.head_sha) ||
    !!clean(data.base_sha) ||
    data.generation != null ||
    !!clean(data.risk_band) ||
    typeof data.coverage_complete === "boolean" ||
    (Array.isArray(data.coverage_gaps) && data.coverage_gaps.length > 0) ||
    (Array.isArray(data.active_specialists) && data.active_specialists.length > 0) ||
    (!!data.task_graph && Array.isArray(data.task_graph.nodes) && data.task_graph.nodes.length > 0) ||
    (Array.isArray(data.external_providers) && data.external_providers.length > 0) ||
    (Array.isArray(data.external_findings) && data.external_findings.length > 0) ||
    (Array.isArray(data.unified_findings) && data.unified_findings.length > 0) ||
    (Array.isArray(data.validation_verdicts) && data.validation_verdicts.length > 0) ||
    (Array.isArray(data.fixes) && data.fixes.length > 0) ||
    data.sandbox_verification != null ||
    data.ci_repair != null ||
    data.enforcement != null ||
    (Array.isArray(data.events) && data.events.length > 0) ||
    data.gate != null ||
    data.budget != null
  );
}
