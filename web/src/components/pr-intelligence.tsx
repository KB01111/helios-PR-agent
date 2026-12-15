// Helios "Workflow intelligence" section for the PR detail page.
//
// Honesty rules (every field is optional and backward-compatible):
// - null / field-less payloads render an explicit "not available" state; progress,
//   percentages and success are never inferred or simulated.
// - Green ("success") styling is strictly reserved for literal gate status "MERGE_READY"
//   or genuine execution-verified states ("verified" / passed with exit_code === 0).
//   LLM summaries, "completed" (unverified), "review_only", "unavailable", "stale",
//   and "human_required" NEVER render green.
// - Unknown coverage is labelled "Coverage unknown", unknown/absent values say
//   "Not reported", and unpriced LLM calls always surface an explicit incomplete-cost notice.
import {
  ArrowsClockwise,
  ArrowSquareOut,
  CheckCircle,
  Cpu,
  CurrencyDollar,
  GitBranch,
  Prohibit,
  ShieldCheck,
  Terminal,
  Warning,
  Wrench,
  X,
} from "@phosphor-icons/react";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Badge,
  Button,
  Card,
  CodeChip,
  KeyValueList,
  Select,
  Skeleton,
  StatusPill,
  cn,
  relTime,
  type Tone,
} from "./ui";
import {
  useApi,
  type Api,
  type WorkflowBudget,
  type WorkflowBudgetMode,
  type WorkflowCiRepair,
  type WorkflowEnforcement,
  type WorkflowEvent,
  type WorkflowExternalFinding,
  type WorkflowFix,
  type WorkflowIntelligence,
  type WorkflowSandboxVerification,
  type WorkflowSpecialists,
  type WorkflowTaskGraph,
  type WorkflowUnifiedFinding,
  type WorkflowValidationVerdict,
} from "../lib/api";

import {
  BUDGET_MODES,
  WORK_STATES,
  WORK_STATE_META,
  classifyWorkState,
  clean,
  createStaleResponseGuard,
  fixVerificationTone,
  formatFindingProvenance,
  formatRemaining,
  gateStatusTone,
  hasWorkflowData,
  humanize,
  inspectTaskNode,
  sandboxOutcomeTone,
  summarizeBudgetCost,
  summarizeFixVerification,
  workStateMeta,
  type BudgetCostSummary,
  type FixVerificationSummary,
  type StaleResponseGuard,
  type StaleResponseToken,
  type TaskNodeInspection,
  type WorkState,
  type WorkStateMeta,
} from "../lib/pr-intelligence-model";

export {
  BUDGET_MODES,
  WORK_STATES,
  WORK_STATE_META,
  classifyWorkState,
  createStaleResponseGuard,
  fixVerificationTone,
  formatFindingProvenance,
  formatRemaining,
  gateStatusTone,
  hasWorkflowData,
  inspectTaskNode,
  sandboxOutcomeTone,
  summarizeBudgetCost,
  summarizeFixVerification,
  workStateMeta,
  type BudgetCostSummary,
  type FixVerificationSummary,
  type StaleResponseGuard,
  type StaleResponseToken,
  type TaskNodeInspection,
  type WorkState,
  type WorkStateMeta,
};

const MAX_EVENTS = 20;

/** Friendly names for the specialist roles the engine reports. */
const ROLE_LABELS: Record<string, string> = {
  security_reviewer: "Security",
  performance_reviewer: "Performance",
  test_and_regression_agent: "Regression tests",
  architecture_reviewer: "Architecture",
};

function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? humanize(role);
}

/** Epoch seconds or ms, or a date string -> epoch ms; null when unparseable/absent. */
function eventTimeMs(ev: WorkflowEvent): number | null {
  const at = ev.at;
  if (typeof at === "number" && Number.isFinite(at)) return Math.round(at < 1e12 ? at * 1000 : at);
  if (typeof at === "string" && at.trim()) {
    const t = Date.parse(at);
    return Number.isNaN(t) ? null : t;
  }
  return null;
}

function eventTimeLabel(ev: WorkflowEvent): string {
  const ms = eventTimeMs(ev);
  if (ms != null) return relTime(new Date(ms).toISOString());
  if (typeof ev.at === "string" && ev.at.trim()) return ev.at.trim();
  return typeof ev.at === "number" ? String(ev.at) : "—";
}

function riskTone(band: string | null): Tone {
  const b = (band ?? "").toLowerCase();
  if (!b || b === "unknown") return "neutral";
  if (b.includes("critical") || b.includes("high")) return "danger";
  if (b.includes("medium") || b.includes("moderate") || b.includes("elevated")) return "warning";
  if (b.includes("low") || b.includes("minimal")) return "info";
  return "neutral";
}

function severityTone(sev: string | null | undefined): Tone {
  const s = (sev ?? "").toLowerCase();
  if (s === "critical" || s === "high" || s === "error") return "danger";
  if (s === "major" || s === "medium" || s === "warning") return "warning";
  if (s === "minor" || s === "low" || s === "info") return "info";
  return "neutral";
}

function formatUsd(usd: number): string {
  if (usd === 0) return "$0.00";
  if (usd < 0.01) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

function formatInt(n: number): string {
  return n.toLocaleString("en-US");
}

function countBy(values: (string | null)[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const v of values) {
    const key = v ?? "unknown";
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

function WorkStatePill({ state, labelOverride }: { state: WorkState; labelOverride?: string }) {
  const meta = workStateMeta(state);
  return (
    <StatusPill
      tone={meta.tone}
      pulse={meta.pulse}
      className="motion-reduce:[&_.animate-ping]:animate-none"
      icon={state === "verified" ? <CheckCircle aria-hidden="true" /> : undefined}
    >
      {labelOverride ?? meta.label}
    </StatusPill>
  );
}

/**
 * Focused review passes for the PR's latest run (opt-in per repo).
 * Renders nothing when the engine did not report a plan, and says so plainly
 * when it reported one that was switched off.
 */
export function SpecialistPasses({ specialists }: { specialists: WorkflowSpecialists | null | undefined }) {
  if (!specialists || typeof specialists !== "object") return null;
  const run = Array.isArray(specialists.roles_run) ? specialists.roles_run.filter(Boolean) : [];
  const failed = Array.isArray(specialists.roles_failed) ? specialists.roles_failed.filter(Boolean) : [];
  const skipped = Array.isArray(specialists.roles_skipped) ? specialists.roles_skipped.filter(Boolean) : [];
  const added = typeof specialists.findings_added === "number" ? specialists.findings_added : null;
  const riskBand = clean(specialists.risk_band);
  const enabled = specialists.enabled === true;

  return (
    <section aria-label="Specialist review passes">
      <h3 className="text-sm font-semibold text-foreground">Specialist passes</h3>
      {!enabled ? (
        <p className="mt-2 text-xs text-muted-foreground">
          Off for this repository — reviews use the single-pass engine
          {skipped.length ? ` with guidance for: ${skipped.map(roleLabel).join(", ")}` : ""}. Enable
          <span className="font-medium text-foreground"> Deep specialist passes</span> in the repository config to add focused
          security, performance, regression and architecture passes.
        </p>
      ) : (
        <div className="mt-2 grid gap-2 text-xs">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-muted-foreground">Ran:</span>
            {run.length ? (
              run.map((role) => (
                <Badge key={role} tone="info">
                  {roleLabel(role)}
                </Badge>
              ))
            ) : (
              <span className="text-muted-foreground">
                {failed.length ? "No focused pass completed" : "no focused pass was justified by this diff"}
              </span>
            )}
            {failed.map((role) => (
              <Badge key={role} tone="warning">
                {roleLabel(role)} unavailable
              </Badge>
            ))}
          </div>
          {skipped.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-muted-foreground">Guidance only:</span>
              {skipped.map((role) => (
                <Badge key={role}>{roleLabel(role)}</Badge>
              ))}
            </div>
          )}
          <p className="text-muted-foreground">
            {riskBand ? `Risk band ${riskBand}. ` : ""}
            {added === null
              ? "Added findings were not reported."
              : `${added} candidate finding${added === 1 ? "" : "s"} from focused passes, before deduplication.`}
          </p>
        </div>
      )}
    </section>
  );
}

/* --------------------------------------------------- Operator controls bar */

function OperatorControls({
  owner,
  repo,
  prNumber,
  baseBranch,
  currentBudgetMode,
  cancelled,
  apiOverride,
  onEnforcementResult,
  onActionComplete,
}: {
  owner: string;
  repo: string;
  prNumber: number;
  baseBranch?: string | null;
  currentBudgetMode: string | null;
  cancelled: boolean;
  apiOverride?: Api;
  onEnforcementResult: (result: WorkflowEnforcement) => void;
  onActionComplete?: () => void | Promise<void>;
}) {
  const hookApi = useApi();
  const api = apiOverride ?? hookApi;
  const fullRepo = `${owner}/${repo}`;
  const normalizedBudget: WorkflowBudgetMode = BUDGET_MODES.includes(
    (currentBudgetMode ?? "").toUpperCase() as WorkflowBudgetMode,
  )
    ? ((currentBudgetMode ?? "").toUpperCase() as WorkflowBudgetMode)
    : "BALANCED";
  const [budgetMode, setBudgetMode] = useState<WorkflowBudgetMode>(normalizedBudget);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [feedback, setFeedback] = useState<{ tone: "info" | "danger"; text: string } | null>(null);
  const mounted = useRef(true);

  useEffect(() => {
    setBudgetMode(normalizedBudget);
  }, [normalizedBudget]);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const runAction = async (
    key: string,
    fn: () => Promise<string | { ok: boolean; text: string }>,
    refresh = true,
  ) => {
    if (busyAction) return;
    setBusyAction(key);
    setFeedback(null);
    try {
      const outcome = await fn();
      if (!mounted.current) return;
      const ok = typeof outcome === "string" ? true : outcome.ok;
      const text = typeof outcome === "string" ? outcome : outcome.text;
      if (text) {
        setFeedback({ tone: ok ? "info" : "danger", text });
      }
      if (refresh && onActionComplete) await onActionComplete();
    } catch (e) {
      if (!mounted.current) return;
      setFeedback({ tone: "danger", text: e instanceof Error ? e.message : "Operator action failed." });
    } finally {
      if (mounted.current) {
        setBusyAction(null);
        if (key === "cancel") setConfirmCancel(false);
      }
    }
  };

  return (
    <section
      aria-label="Workflow operator controls"
      className="mt-4 rounded-lg border border-border/80 bg-surface-subtle/60 p-3"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[11px] font-medium tracking-wide text-muted-foreground uppercase">Operator controls</span>
        <div className="flex flex-wrap items-center gap-1.5">
          <Button
            size="xs"
            variant="outline"
            busy={busyAction === "reconcile"}
            disabled={!!busyAction && busyAction !== "reconcile"}
            onClick={() =>
              void runAction("reconcile", async () => {
                const res = await api.workflowReconcile(fullRepo, prNumber);
                const ok = res?.ok !== false;
                return {
                  ok,
                  text:
                    clean(res?.message) ??
                    clean(res?.detail) ??
                    clean(res?.status) ??
                    (ok ? "Reconcile requested." : "Reconcile failed."),
                };
              })
            }
          >
            <ArrowsClockwise /> Reconcile
          </Button>
          <Button
            size="xs"
            variant="outline"
            busy={busyAction === "retry"}
            disabled={!!busyAction && busyAction !== "retry"}
            onClick={() =>
              void runAction("retry", async () => {
                const res = await api.workflowRetry(fullRepo, prNumber);
                const ok = res?.ok !== false;
                return {
                  ok,
                  text:
                    clean(res?.message) ??
                    clean(res?.detail) ??
                    clean(res?.status) ??
                    (ok ? "Retry requested for failed stage." : "Retry failed."),
                };
              })
            }
          >
            Retry failed stage
          </Button>
          <Button
            size="xs"
            variant="outline"
            busy={busyAction === "verify"}
            disabled={!!busyAction && busyAction !== "verify"}
            onClick={() =>
              void runAction("verify", async () => {
                const res = await api.workflowVerify(fullRepo, prNumber, {});
                const verification =
                  res && typeof res.verification === "object" && res.verification !== null
                    ? (res.verification as Record<string, unknown>)
                    : null;
                const ok =
                  res?.ok !== false &&
                  verification?.ok !== false &&
                  verification?.cleaned_up !== false;
                if (!ok) {
                  const guidance =
                    clean(verification?.operator_action) ??
                    clean(verification?.error) ??
                    clean(res?.message) ??
                    clean(res?.detail) ??
                    "Sandbox smoke test failed.";
                  return { ok: false, text: guidance };
                }
                const note = clean(verification?.gate_note);
                return {
                  ok: true,
                  text: note
                    ? `Sandbox smoke test passed (smoke-only: ${note}).`
                    : (clean(res?.message) ?? "Sandbox smoke test passed (smoke-only; does not verify PR commit)."),
                };
              })
            }
          >
            <Terminal /> Sandbox smoke test
          </Button>
          <div className="inline-flex items-center gap-1">
            <label htmlFor={`budget-profile-${prNumber}`} className="sr-only">
              Budget profile
            </label>
            <Select
              id={`budget-profile-${prNumber}`}
              value={budgetMode}
              disabled={!!busyAction}
              onChange={(e) => setBudgetMode(e.target.value as WorkflowBudgetMode)}
              className="h-7 px-2 text-xs"
            >
              {BUDGET_MODES.map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </Select>
            <Button
              size="xs"
              variant="secondary"
              busy={busyAction === "budget"}
              disabled={!!busyAction && busyAction !== "budget"}
              onClick={() =>
                void runAction("budget", async () => {
                  const res = await api.workflowSetBudget(fullRepo, prNumber, budgetMode);
                  const ok = res?.ok !== false;
                  return {
                    ok,
                    text:
                      clean(res?.message) ??
                      clean(res?.detail) ??
                      (ok ? `Budget profile set to ${budgetMode}.` : "Failed to update budget profile."),
                  };
                })
              }
            >
              Apply
            </Button>
          </div>
          <Button
            size="xs"
            variant="outline"
            busy={busyAction === "enforcement"}
            disabled={!!busyAction && busyAction !== "enforcement"}
            onClick={() =>
              void runAction(
                "enforcement",
                async () => {
                  const targetBase = clean(baseBranch);
                  const res = await (
                    api.mergeGateEnforcement as (repo: string, branch?: string) => Promise<WorkflowEnforcement>
                  )(fullRepo, targetBase ?? undefined);
                  if (!mounted.current) return "";
                  const auditedBranch = clean(res.branch);
                  onEnforcementResult(res);
                  if (res.error) return { ok: false, text: `Enforcement check returned error: ${res.error}` };
                  if (!targetBase) {
                    const label = auditedBranch ?? "default branch";
                    return res.enforcement_active
                      ? `Branch "${label}" enforcement is active on GitHub (PR base branch unknown — informational only).`
                      : `Branch "${label}" enforcement is not active on GitHub (PR base branch unknown — informational only).`;
                  }
                  if (auditedBranch && auditedBranch !== targetBase) {
                    return {
                      ok: false,
                      text: `Enforcement audit returned branch "${auditedBranch}", which does not match PR base branch "${targetBase}".`,
                    };
                  }
                  return res.enforcement_active
                    ? `GitHub branch/ruleset enforcement reported active on "${targetBase}".`
                    : `GitHub enforcement is not fully active on "${targetBase}" — review missing requirements below.`;
                },
                false,
              )
            }
          >
            <ShieldCheck /> Check GitHub enforcement
          </Button>
          {!confirmCancel ? (
            <Button
              size="xs"
              variant="ghost"
              disabled={cancelled || !!busyAction}
              className="text-destructive hover:bg-destructive/10 hover:text-destructive"
              onClick={() => setConfirmCancel(true)}
            >
              <Prohibit /> {cancelled ? "Cancelled" : "Cancel workflow"}
            </Button>
          ) : (
            <span className="inline-flex items-center gap-1 rounded-lg border border-destructive/30 bg-destructive/[0.06] px-2 py-0.5 text-xs">
              <span className="text-destructive">Cancel?</span>
              <Button
                size="xs"
                variant="destructive"
                busy={busyAction === "cancel"}
                onClick={() =>
                  void runAction("cancel", async () => {
                    const res = await api.workflowCancel(fullRepo, prNumber);
                    const ok = res?.ok !== false;
                    return {
                      ok,
                      text:
                        clean(res?.message) ??
                        clean(res?.detail) ??
                        (ok ? "Workflow cancellation requested." : "Workflow cancellation failed."),
                    };
                  })
                }
              >
                Confirm
              </Button>
              <Button size="xs" variant="ghost" disabled={busyAction === "cancel"} onClick={() => setConfirmCancel(false)}>
                Keep
              </Button>
            </span>
          )}
        </div>
      </div>
      {feedback && (
        <p
          role={feedback.tone === "danger" ? "alert" : "status"}
          aria-live="polite"
          className={cn(
            "mt-2 flex items-center gap-1.5 text-xs",
            feedback.tone === "danger" ? "text-destructive" : "text-muted-foreground",
          )}
        >
          {feedback.tone === "danger" ? <Warning className="size-3.5 shrink-0" aria-hidden="true" /> : null}
          <span>{feedback.text}</span>
        </p>
      )}
    </section>
  );
}

/* --------------------------------------------------- Interactive Task Graph */

function TaskGraphSection({ graph }: { graph: WorkflowTaskGraph }) {
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const nodes = Array.isArray(graph.nodes) ? graph.nodes : [];
  const inspection = useMemo(() => inspectTaskNode(graph, selectedId), [graph, selectedId]);

  const stateCounts = useMemo(() => {
    const map = new Map<WorkState, number>();
    for (const node of nodes) {
      const ws = classifyWorkState(node.status);
      map.set(ws, (map.get(ws) ?? 0) + 1);
    }
    return WORK_STATES.filter((ws) => (map.get(ws) ?? 0) > 0).map((ws) => ({
      state: ws,
      count: map.get(ws) ?? 0,
    }));
  }, [nodes]);

  return (
    <section aria-label="Task graph" className="mt-5 border-t border-border/70 pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Cpu className="size-4 text-primary-ink" aria-hidden="true" /> Task graph
          </h3>
          {clean(graph.task_id) && <CodeChip copyText={graph.task_id}>{graph.task_id}</CodeChip>}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {stateCounts.map(({ state, count }) => (
            <Badge key={state} tone={workStateMeta(state).tone} dot className="tabular-nums">
              {workStateMeta(state).label} ×{count}
            </Badge>
          ))}
        </div>
      </div>

      {nodes.length === 0 ? (
        <p className="mt-2 text-xs text-muted-foreground">No task graph nodes reported.</p>
      ) : (
        <>
          <p className="mt-1 text-[11px] text-muted-foreground">
            Select a node to inspect its assigned agent, mission, dependencies, attempts, evidence references, and errors.
          </p>
          <div className="mt-2.5 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {nodes.map((node) => {
              const ws = classifyWorkState(node.status);
              const meta = workStateMeta(ws);
              const isSelected = selectedId === node.subtask_id;
              const deps = Array.isArray(node.dependencies) ? node.dependencies : [];
              return (
                <button
                  key={node.subtask_id}
                  type="button"
                  aria-pressed={isSelected}
                  onClick={() => setSelectedId((cur) => (cur === node.subtask_id ? null : node.subtask_id))}
                  className={cn(
                    "grid cursor-pointer gap-1.5 rounded-lg border px-3 py-2.5 text-left text-xs transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring/60",
                    isSelected
                      ? "border-primary/60 bg-primary/[0.06]"
                      : "border-border/80 bg-surface-subtle/65 hover:border-border hover:bg-surface-subtle",
                  )}
                >
                  <div className="flex items-start justify-between gap-2">
                    <span className="min-w-0 truncate font-mono font-medium text-foreground">{node.subtask_id}</span>
                    <WorkStatePill state={ws} labelOverride={clean(node.status) ? humanize(node.status) : meta.label} />
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                    <span>{roleLabel(node.assigned_agent)}</span>
                    {clean(node.stage) && <Badge className="text-[10px]">{humanize(node.stage!)}</Badge>}
                    {typeof node.attempt_count === "number" && node.attempt_count > 1 && (
                      <span className="font-mono tabular-nums">attempt {node.attempt_count}</span>
                    )}
                  </div>
                  {deps.length > 0 && (
                    <div className="flex flex-wrap items-center gap-1 text-[10px] text-muted-foreground">
                      <span>deps:</span>
                      {deps.slice(0, 3).map((d) => (
                        <span key={d} className="rounded bg-muted px-1.5 py-0.5 font-mono text-foreground/80">
                          {d}
                        </span>
                      ))}
                      {deps.length > 3 && <span>+{deps.length - 3}</span>}
                    </div>
                  )}
                  {clean(node.error) && (
                    <p className="truncate text-[11px] text-destructive">{node.error}</p>
                  )}
                </button>
              );
            })}
          </div>

          {inspection && (
            <div
              role="region"
              aria-label={`Task node details for ${inspection.node.subtask_id}`}
              className="mt-3 rounded-xl border border-border bg-card p-4 text-xs"
            >
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-border/70 pb-2.5">
                <div className="flex flex-wrap items-center gap-2">
                  <CodeChip copyText={inspection.node.subtask_id}>{inspection.node.subtask_id}</CodeChip>
                  <WorkStatePill state={inspection.workState} />
                  {clean(inspection.node.stage) && <Badge>{humanize(inspection.node.stage!)}</Badge>}
                </div>
                <Button size="xs" variant="ghost" aria-label="Close node inspector" onClick={() => setSelectedId(null)}>
                  <X /> Close
                </Button>
              </div>
              <div className="mt-3 grid gap-2.5 md:grid-cols-2">
                <div>
                  <p className="text-[11px] font-medium text-muted-foreground">Assigned agent</p>
                  <p className="mt-0.5 font-medium text-foreground">
                    {roleLabel(inspection.node.assigned_agent)}{" "}
                    <span className="font-mono text-[11px] text-muted-foreground">({inspection.node.assigned_agent})</span>
                  </p>
                </div>
                <div>
                  <p className="text-[11px] font-medium text-muted-foreground">Attempts</p>
                  <p className="mt-0.5 font-mono tabular-nums text-foreground">
                    {typeof inspection.node.attempt_count === "number" ? inspection.node.attempt_count : "Not reported"}
                  </p>
                </div>
                {clean(inspection.node.mission) && (
                  <div className="md:col-span-2">
                    <p className="text-[11px] font-medium text-muted-foreground">Mission</p>
                    <p className="mt-0.5 leading-relaxed text-foreground/90">{inspection.node.mission}</p>
                  </div>
                )}
                <div>
                  <p className="text-[11px] font-medium text-muted-foreground">Dependencies</p>
                  {inspection.dependencies.length === 0 ? (
                    <p className="mt-0.5 text-muted-foreground">None (root subtask)</p>
                  ) : (
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      {inspection.dependencies.map((dep) => (
                        <button
                          key={dep.subtask_id}
                          type="button"
                          disabled={!dep.found}
                          onClick={() => dep.found && setSelectedId(dep.subtask_id)}
                          className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border/80 bg-surface-subtle px-2 py-0.5 font-mono text-[11px] hover:border-primary/50 disabled:cursor-default disabled:opacity-70"
                        >
                          <span>{dep.subtask_id}</span>
                          <Badge tone={workStateMeta(dep.workState).tone} className="px-1 py-0 text-[10px]">
                            {workStateMeta(dep.workState).label}
                          </Badge>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <div>
                  <p className="text-[11px] font-medium text-muted-foreground">Dependents</p>
                  {inspection.dependents.length === 0 ? (
                    <p className="mt-0.5 text-muted-foreground">None</p>
                  ) : (
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      {inspection.dependents.map((dep) => (
                        <button
                          key={dep.subtask_id}
                          type="button"
                          onClick={() => setSelectedId(dep.subtask_id)}
                          className="inline-flex cursor-pointer items-center gap-1 rounded-md border border-border/80 bg-surface-subtle px-2 py-0.5 font-mono text-[11px] hover:border-primary/50"
                        >
                          <span>{dep.subtask_id}</span>
                          <Badge tone={workStateMeta(dep.workState).tone} className="px-1 py-0 text-[10px]">
                            {workStateMeta(dep.workState).label}
                          </Badge>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                {Array.isArray(inspection.node.evidence_refs) && inspection.node.evidence_refs.length > 0 && (
                  <div className="md:col-span-2">
                    <p className="text-[11px] font-medium text-muted-foreground">Evidence references</p>
                    <div className="mt-1 flex flex-wrap gap-1.5">
                      {inspection.node.evidence_refs.map((ref, idx) => (
                        <CodeChip key={`${ref}-${idx}`} copyText={ref}>
                          {ref}
                        </CodeChip>
                      ))}
                    </div>
                  </div>
                )}
                {clean(inspection.node.error) && (
                  <div className="rounded-lg border border-destructive/30 bg-destructive/[0.06] px-3 py-2 text-destructive md:col-span-2">
                    <p className="font-medium">Error</p>
                    <p className="mt-0.5 font-mono text-[11px] whitespace-pre-wrap">{inspection.node.error}</p>
                  </div>
                )}
              </div>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/* --------------------------------------------------- Individual Findings */

type UnifiedFilter = "all" | "verified" | "needs_execution" | "pending" | "dismissed";

function UnifiedFindingsSection({
  findings,
  externalFindings,
  verdicts,
}: {
  findings: WorkflowUnifiedFinding[] | null;
  externalFindings: WorkflowExternalFinding[];
  verdicts: WorkflowValidationVerdict[];
}) {
  const [filter, setFilter] = useState<UnifiedFilter>("all");
  const [expandedList, setExpandedList] = useState(true);

  const verdictById = useMemo(() => {
    const map = new Map<string, WorkflowValidationVerdict>();
    for (const v of verdicts) {
      if (clean(v.finding_id)) map.set(v.finding_id, v);
    }
    return map;
  }, [verdicts]);

  const list = findings ?? [];
  const validationCounts = useMemo(() => countBy(list.map((f) => clean(f.validation_state))), [list]);
  const remediationCounts = useMemo(() => countBy(list.map((f) => clean(f.remediation_state))), [list]);

  const filtered = useMemo(() => {
    if (filter === "all") return list;
    return list.filter((f) => {
      const verdict = (f.id && verdictById.get(f.id)) || (f.fingerprint && verdictById.get(f.fingerprint)) || null;
      const state = (clean(verdict?.state) ?? clean(f.validation_state) ?? "").toLowerCase();
      if (filter === "verified") return state === "verified" || state === "confirmed";
      if (filter === "needs_execution") return state.includes("needs_execution") || state.includes("human");
      if (filter === "dismissed") return state.includes("dismiss") || state.includes("false") || state.includes("reject");
      return !state || state === "pending" || state === "unverified" || state === "planned";
    });
  }, [filter, list, verdictById]);

  return (
    <section aria-label="Unified findings" className="mt-5 border-t border-border/70 pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-foreground">Normalized findings</h3>
        {list.length > 0 && (
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter normalized findings">
            {(
              [
                ["all", `All (${list.length})`],
                ["verified", "Confirmed/Verified"],
                ["needs_execution", "Needs execution"],
                ["pending", "Pending"],
                ["dismissed", "Dismissed"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                aria-pressed={filter === key}
                onClick={() => setFilter(key)}
                className={cn(
                  "cursor-pointer rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors focus-visible:ring-2 focus-visible:ring-ring/60",
                  filter === key
                    ? "border-primary/50 bg-primary/12 text-primary-ink"
                    : "border-border/80 bg-surface-subtle/60 text-muted-foreground hover:text-foreground",
                )}
              >
                {label}
              </button>
            ))}
            <Button size="xs" variant="ghost" onClick={() => setExpandedList((v) => !v)}>
              {expandedList ? "Collapse list" : "Expand list"}
            </Button>
          </div>
        )}
      </div>

      {findings == null && externalFindings.length === 0 ? (
        <p className="mt-2 text-xs text-muted-foreground">Unified findings not reported.</p>
      ) : list.length === 0 && externalFindings.length === 0 ? (
        <p className="mt-2 text-xs text-muted-foreground">0 unified findings reported.</p>
      ) : (
        <div className="mt-2.5 grid gap-3 text-xs">
          {list.length > 0 && (
            <div className="grid gap-1.5">
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-foreground">Validation:</span>
                {validationCounts.map(([state, n]) => (
                  <Badge key={state} tone={workStateMeta(classifyWorkState(state)).tone} className="tabular-nums">
                    {humanize(state)} ×{n}
                  </Badge>
                ))}
              </div>
              <div className="flex flex-wrap items-center gap-1.5">
                <span className="font-medium text-foreground">Remediation:</span>
                {remediationCounts.map(([state, n]) => (
                  <Badge key={state} tone={workStateMeta(classifyWorkState(state)).tone} className="tabular-nums">
                    {humanize(state)} ×{n}
                  </Badge>
                ))}
              </div>
            </div>
          )}

          {expandedList && list.length > 0 && (
            filtered.length === 0 ? (
              <p className="rounded-lg border border-dashed border-border px-3 py-4 text-center text-muted-foreground">
                No findings match the selected filter.
              </p>
            ) : (
              <ul className="grid gap-2">
                {filtered.map((f, idx) => {
                  const key = clean(f.id) ?? clean(f.fingerprint) ?? `${clean(f.file) ?? "finding"}-${idx}`;
                  const verdict =
                    (f.id && verdictById.get(f.id)) ||
                    (f.fingerprint && verdictById.get(f.fingerprint)) ||
                    null;
                  const valState = clean(verdict?.state) ?? clean(f.validation_state);
                  const remState = clean(f.remediation_state);
                  const provenance = formatFindingProvenance(f);
                  const fileLoc = clean(f.file)
                    ? `${f.file}${typeof f.line === "number" ? `:${f.line}` : ""}`
                    : null;
                  return (
                    <li
                      key={key}
                      className="grid gap-2 rounded-lg border border-border/80 bg-surface-subtle/65 px-3 py-2.5"
                    >
                      <div className="flex flex-wrap items-center gap-1.5">
                        {clean(f.severity) && <Badge tone={severityTone(f.severity)}>{f.severity}</Badge>}
                        {valState && (
                          <WorkStatePill state={classifyWorkState(valState)} labelOverride={`validation: ${humanize(valState)}`} />
                        )}
                        {remState && (
                          <Badge tone={workStateMeta(classifyWorkState(remState)).tone}>
                            remediation: {humanize(remState)}
                          </Badge>
                        )}
                        {typeof f.evidence_count === "number" && (
                          <Badge className="tabular-nums">
                            {f.evidence_count} evidence {f.evidence_count === 1 ? "item" : "items"}
                          </Badge>
                        )}
                        {clean(f.fix_commit_sha) && (
                          <CodeChip copyText={f.fix_commit_sha!}>fix {f.fix_commit_sha!.slice(0, 7)}</CodeChip>
                        )}
                      </div>

                      <div className="flex flex-wrap items-baseline justify-between gap-2">
                        <p className="font-medium text-foreground">{clean(f.title) ?? "Untitled finding"}</p>
                        {fileLoc && <CodeChip copyText={fileLoc}>{fileLoc}</CodeChip>}
                      </div>

                      {provenance.length > 0 && (
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="text-[11px] text-muted-foreground">Provenance:</span>
                          {provenance.map((p) =>
                            p.sourceUrl ? (
                              <a
                                key={p.provider}
                                href={p.sourceUrl}
                                target="_blank"
                                rel="noreferrer"
                                className="inline-flex items-center gap-1 rounded-md border border-border/80 bg-card px-2 py-0.5 text-[11px] font-medium text-foreground hover:border-primary/50 hover:text-primary-ink"
                              >
                                {p.provider}
                                <ArrowSquareOut className="size-3" aria-hidden="true" />
                              </a>
                            ) : (
                              <Badge key={p.provider}>{p.provider}</Badge>
                            ),
                          )}
                        </div>
                      )}

                      {clean(f.evidence_summary) && (
                        <p className="leading-relaxed text-foreground/85">{f.evidence_summary}</p>
                      )}

                      {verdict && (
                        <div className="rounded-md border border-border/70 bg-card/70 px-2.5 py-2 text-[11px]">
                          <div className="flex flex-wrap items-center gap-1.5 text-muted-foreground">
                            <span className="font-medium text-foreground">Validator verdict:</span>
                            <span>{humanize(verdict.state)}</span>
                            {clean(verdict.validator_model) && (
                              <span className="font-mono">({verdict.validator_model})</span>
                            )}
                          </div>
                          {clean(verdict.reasoning_summary) && (
                            <p className="mt-1 leading-relaxed text-foreground/85">{verdict.reasoning_summary}</p>
                          )}
                          {clean(verdict.needs_execution_reason) && (
                            <p className="mt-1 flex items-start gap-1 text-warning">
                              <Warning className="mt-0.5 size-3 shrink-0" aria-hidden="true" />
                              <span>Needs execution: {verdict.needs_execution_reason}</span>
                            </p>
                          )}
                        </div>
                      )}

                      {clean(f.suggested_repair) && (
                        <details className="rounded-md border border-border/70 bg-card/60">
                          <summary className="cursor-pointer px-2.5 py-1.5 font-medium text-foreground">
                            Suggested repair
                          </summary>
                          <pre className="overflow-x-auto px-2.5 pb-2.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap text-foreground/85">
                            {f.suggested_repair}
                          </pre>
                        </details>
                      )}
                    </li>
                  );
                })}
              </ul>
            )
          )}

          {externalFindings.length > 0 && (
            <details className="rounded-lg border border-border/80 bg-surface-subtle/40">
              <summary className="cursor-pointer px-3 py-2 font-medium text-foreground">
                External reviewer findings ({externalFindings.length})
              </summary>
              <ul className="grid gap-1.5 border-t border-border/70 p-3">
                {externalFindings.map((ef, idx) => {
                  const loc = clean(ef.file_path)
                    ? `${ef.file_path}${typeof ef.line === "number" ? `:${ef.line}` : ""}`
                    : null;
                  return (
                    <li
                      key={clean(ef.id) ?? `${ef.provider}-${idx}`}
                      className="flex flex-wrap items-start justify-between gap-2 rounded-md border border-border/70 bg-card px-2.5 py-2"
                    >
                      <div className="min-w-0 flex-1 grid gap-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <Badge tone="info">{ef.provider}</Badge>
                          {clean(ef.severity) && <Badge tone={severityTone(ef.severity)}>{ef.severity}</Badge>}
                          {clean(ef.validation_state) && (
                            <WorkStatePill state={classifyWorkState(ef.validation_state)} labelOverride={humanize(ef.validation_state!)} />
                          )}
                          {loc && <CodeChip copyText={loc}>{loc}</CodeChip>}
                        </div>
                        {clean(ef.summary) && <p className="text-foreground/90">{ef.summary}</p>}
                      </div>
                    </li>
                  );
                })}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  );
}

/* ------------------------------------------- Fixes, Sandbox & CI Repair */

function ExecutionAndRepairSection({
  fixes,
  sandbox,
  ciRepair,
}: {
  fixes: WorkflowFix[];
  sandbox: WorkflowSandboxVerification | null;
  ciRepair: WorkflowCiRepair | null;
}) {
  if (fixes.length === 0 && !sandbox && !ciRepair) return null;
  const providerEntries = sandbox?.providers ? Object.entries(sandbox.providers) : [];
  const lastResult = sandbox?.last_result ?? null;

  return (
    <div className="mt-5 grid gap-5 border-t border-border/70 pt-4 md:grid-cols-2">
      {/* Fixes */}
      {fixes.length > 0 && (
        <section aria-label="Workflow fixes">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Wrench className="size-4 text-primary-ink" aria-hidden="true" /> Workflow fixes
          </h3>
          <ul className="mt-2 grid gap-2 text-xs">
            {fixes.map((fx) => {
              const vSummary = summarizeFixVerification(fx);
              return (
                <li key={fx.id} className="grid gap-1.5 rounded-lg border border-border/80 bg-surface-subtle/65 px-3 py-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <WorkStatePill state={classifyWorkState(fx.status)} labelOverride={humanize(fx.status)} />
                      {vSummary.overallVerdict ? (
                        <StatusPill
                          tone={fixVerificationTone(vSummary.overallVerdict)}
                          icon={
                            fixVerificationTone(vSummary.overallVerdict) === "success" ? (
                              <CheckCircle aria-hidden="true" />
                            ) : undefined
                          }
                        >
                          verifier: {humanize(vSummary.overallVerdict)}
                        </StatusPill>
                      ) : (
                        <Badge>unverified</Badge>
                      )}
                      {vSummary.iterations != null && vSummary.iterations > 1 && (
                        <Badge className="tabular-nums">{vSummary.iterations} attempts</Badge>
                      )}
                    </div>
                    <CodeChip copyText={fx.id}>{fx.id.slice(0, 10)}</CodeChip>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
                    {clean(fx.branch) && (
                      <span className="inline-flex items-center gap-1 font-mono">
                        <GitBranch className="size-3" aria-hidden="true" />
                        {fx.branch}
                      </span>
                    )}
                    {clean(fx.commit_sha) && <CodeChip copyText={fx.commit_sha!}>{fx.commit_sha!.slice(0, 8)}</CodeChip>}
                    {clean(fx.pr_url) && (
                      <a
                        href={fx.pr_url!}
                        target="_blank"
                        rel="noreferrer"
                        className="ml-auto inline-flex items-center gap-1 font-medium text-primary-ink hover:underline"
                      >
                        Fix PR <ArrowSquareOut className="size-3" aria-hidden="true" />
                      </a>
                    )}
                  </div>
                  {vSummary.files.length > 0 ? (
                    <ul className="grid gap-1.5 border-t border-border/60 pt-1.5 text-[11px]">
                      {vSummary.files.map((entry, idx) => {
                        const entryVerdict = clean(entry.verdict);
                        const entryObjections = Array.isArray(entry.objections)
                          ? entry.objections.filter((o): o is string => typeof o === "string" && !!o.trim())
                          : [];
                        return (
                          <li key={`${clean(entry.file) ?? "file"}-${idx}`} className="grid gap-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <StatusPill
                                tone={fixVerificationTone(entryVerdict)}
                                icon={
                                  fixVerificationTone(entryVerdict) === "success" ? (
                                    <CheckCircle aria-hidden="true" />
                                  ) : undefined
                                }
                              >
                                {entryVerdict ? humanize(entryVerdict) : "unverified"}
                              </StatusPill>
                              {clean(entry.file) && <CodeChip copyText={entry.file!}>{entry.file}</CodeChip>}
                              {typeof entry.confidence === "number" && entry.confidence > 0 && (
                                <span className="font-mono text-muted-foreground tabular-nums">
                                  {Math.round(entry.confidence * 100)}%
                                </span>
                              )}
                            </div>
                            {entryObjections.length > 0 && (
                              <ul className="list-disc space-y-0.5 pl-4 text-warning">
                                {entryObjections.map((obj, j) => (
                                  <li key={j}>{obj}</li>
                                ))}
                              </ul>
                            )}
                            {entry.available === false && clean(entry.reason) && (
                              <p className="text-muted-foreground">{entry.reason}</p>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  ) : vSummary.legacyObjections.length > 0 ? (
                    <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-warning">
                      {vSummary.legacyObjections.map((obj, idx) => (
                        <li key={idx}>{obj}</li>
                      ))}
                    </ul>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </section>
      )}

      {/* Sandbox verification */}
      {sandbox && (
        <section aria-label="Sandbox verification">
          <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
            <Terminal className="size-4 text-primary-ink" aria-hidden="true" /> Sandbox verification
          </h3>
          {sandbox.available === false && !lastResult ? (
            <div className="mt-2 rounded-lg border border-border/80 bg-surface-subtle/65 px-3 py-2.5 text-xs">
              <div className="flex items-center gap-2">
                <WorkStatePill state="unavailable" />
                <span className="text-muted-foreground">No sandbox execution provider is currently available.</span>
              </div>
              {providerEntries.length > 0 && (
                <ul className="mt-2 grid gap-1.5">
                  {providerEntries.map(([name, info]) => (
                    <li key={name} className="flex flex-wrap items-center justify-between gap-1.5 text-[11px]">
                      <span className="font-mono text-foreground">{name}</span>
                      <span className="text-muted-foreground">
                        {info.available ? "available" : info.operator_action ?? "unavailable"}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          ) : (
            <div className="mt-2 grid gap-2 text-xs">
              {lastResult ? (() => {
                const lrOk = typeof lastResult.ok === "boolean" ? lastResult.ok : undefined;
                const lrGateSatisfied =
                  typeof lastResult.execution_gate_satisfied === "boolean"
                    ? lastResult.execution_gate_satisfied
                    : undefined;
                const lrSmokeVerified = lastResult.smoke_verified === true;
                const lrGateNote = clean(lastResult.gate_note);
                const lrOperatorAction = clean(lastResult.operator_action);
                const probeFailed = lrOk === false || lastResult.cleaned_up === false;
                const isCommitVerified =
                  !probeFailed &&
                  (lrGateSatisfied === true || clean(lastResult.outcome)?.toLowerCase() === "verified");
                const isSmokeOnly =
                  !isCommitVerified && (lrGateSatisfied === false || lrSmokeVerified || !!lrGateNote);
                const tone = sandboxOutcomeTone(lastResult.outcome, lastResult.exit_code, {
                  ok: lrOk,
                  cleanedUp: lastResult.cleaned_up,
                  smokeOnly: isSmokeOnly,
                });
                const rawOutcome = clean(lastResult.outcome);
                const outcomeLabel = probeFailed
                  ? rawOutcome && !/^(passed|pass|verified|verified_pass)$/i.test(rawOutcome)
                    ? humanize(rawOutcome)
                    : lastResult.cleaned_up === false
                      ? "cleanup failed"
                      : "failed"
                  : rawOutcome
                    ? humanize(rawOutcome)
                    : "outcome not reported";
                return (
                  <div className="grid gap-1.5 rounded-lg border border-border/80 bg-surface-subtle/65 px-3 py-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-medium text-foreground">{clean(lastResult.provider) ?? "Sandbox run"}</span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        {isSmokeOnly && <Badge>smoke-only</Badge>}
                        <StatusPill
                          tone={tone}
                          icon={tone === "success" ? <CheckCircle aria-hidden="true" /> : undefined}
                        >
                          {outcomeLabel}
                        </StatusPill>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-2 font-mono text-[11px] text-muted-foreground">
                      {clean(lastResult.commit_sha) && (
                        <CodeChip copyText={lastResult.commit_sha!}>{lastResult.commit_sha!.slice(0, 8)}</CodeChip>
                      )}
                      {typeof lastResult.exit_code === "number" && (
                        <span className={cn("tabular-nums", lastResult.exit_code !== 0 && "text-destructive")}>
                          cmd exit {lastResult.exit_code}
                        </span>
                      )}
                      {typeof lastResult.duration_s === "number" && (
                        <span className="tabular-nums">{lastResult.duration_s.toFixed(1)}s</span>
                      )}
                      {typeof lastResult.cleaned_up === "boolean" && (
                        <Badge tone={lastResult.cleaned_up ? "neutral" : "warning"}>
                          {lastResult.cleaned_up ? "cleaned up" : "teardown pending"}
                        </Badge>
                      )}
                    </div>
                    {lrOperatorAction && (
                      <p className={cn("text-[11px]", probeFailed ? "text-destructive" : "text-muted-foreground")}>
                        {lrOperatorAction}
                      </p>
                    )}
                    {lrGateNote && <p className="text-[11px] text-muted-foreground">{lrGateNote}</p>}
                  </div>
                );
              })() : (
                <p className="text-muted-foreground">Sandbox configured — no execution result recorded for this head yet.</p>
              )}

              {providerEntries.length > 0 && (
                <ul className="grid gap-1">
                  {providerEntries.map(([name, info]) => (
                    <li
                      key={name}
                      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border/70 bg-card px-2.5 py-1.5 text-[11px]"
                    >
                      <span className="font-mono font-medium text-foreground">{name}</span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={info.available ? "info" : "neutral"}>
                          {info.available ? "configured" : "unavailable"}
                        </Badge>
                        {!info.available && clean(info.operator_action) && (
                          <span className="text-muted-foreground">{info.operator_action}</span>
                        )}
                      </div>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </section>
      )}

      {/* CI Repair */}
      {ciRepair && (
        <section aria-label="CI repair" className={cn(!sandbox && fixes.length === 0 ? "md:col-span-2" : "")}>
          <h3 className="text-sm font-semibold text-foreground">CI repair</h3>
          <div className="mt-2 grid gap-1.5 rounded-lg border border-border/80 bg-surface-subtle/65 px-3 py-2.5 text-xs">
            <div className="flex flex-wrap items-center gap-1.5">
              {clean(ciRepair.failure_class) && <Badge tone="warning">{humanize(ciRepair.failure_class!)}</Badge>}
              {typeof ciRepair.attributable_to_pr === "boolean" && (
                <Badge tone={ciRepair.attributable_to_pr ? "danger" : "neutral"}>
                  {ciRepair.attributable_to_pr ? "attributable to PR" : "external / flaky"}
                </Badge>
              )}
              {typeof ciRepair.iteration === "number" && (
                <Badge className="font-mono tabular-nums">
                  iteration {ciRepair.iteration}
                  {typeof ciRepair.max_iterations === "number" ? `/${ciRepair.max_iterations}` : ""}
                </Badge>
              )}
              {clean(ciRepair.action) && <Badge tone="info">{humanize(ciRepair.action!)}</Badge>}
            </div>
            {clean(ciRepair.root_cause_summary) && (
              <p className="leading-relaxed text-foreground/90">{ciRepair.root_cause_summary}</p>
            )}
            {clean(ciRepair.reason) && <p className="text-muted-foreground">{ciRepair.reason}</p>}
          </div>
        </section>
      )}
    </div>
  );
}

/* ------------------------------------------- Token & Cost Breakdown */

function BudgetCostSection({ budget }: { budget: WorkflowBudget | null | undefined }) {
  const summary = useMemo(() => summarizeBudgetCost(budget), [budget]);
  if (!summary.hasAnyData) return null;

  return (
    <section aria-label="Token and cost breakdown" className="mt-5 border-t border-border/70 pt-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="flex items-center gap-1.5 text-sm font-semibold text-foreground">
          <CurrencyDollar className="size-4 text-primary-ink" aria-hidden="true" /> Budget, tokens &amp; cost
        </h3>
        {summary.mode && <Badge>{summary.mode}</Badge>}
      </div>

      {summary.incompleteCostNotice && (
        <div
          role="status"
          className="mt-2 flex items-start gap-2 rounded-lg border border-warning/35 bg-warning/[0.08] px-3 py-2 text-xs text-warning"
        >
          <Warning className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
          <span>{summary.incompleteCostNotice}</span>
        </div>
      )}

      <div className="mt-2.5 grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">LLM calls</p>
          <p className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
            {summary.llmCalls != null ? formatInt(summary.llmCalls) : "Not reported"}
          </p>
        </div>
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">Tokens (in / out)</p>
          <p className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
            {summary.inputTokens != null || summary.outputTokens != null
              ? `${formatInt(summary.inputTokens ?? 0)} / ${formatInt(summary.outputTokens ?? 0)}`
              : "Not reported"}
          </p>
        </div>
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">Known cost</p>
          <p className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
            {summary.knownCostUsd != null ? formatUsd(summary.knownCostUsd) : "Not reported"}
            {!summary.costComplete && <span className="ml-1 text-[10px] font-normal text-warning">(partial)</span>}
          </p>
        </div>
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">GitHub API calls</p>
          <p className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
            {summary.githubApiRequests != null ? formatInt(summary.githubApiRequests) : "Not reported"}
          </p>
        </div>
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">Sandbox time</p>
          <p className="mt-0.5 font-mono text-xs font-semibold tabular-nums text-foreground">
            {summary.sandboxSeconds != null ? `${summary.sandboxSeconds.toFixed(1)}s` : "Not reported"}
          </p>
        </div>
        <div className="rounded-lg border border-border/70 bg-surface-subtle/60 px-3 py-2">
          <p className="text-[11px] text-muted-foreground">Remaining</p>
          <p className="mt-0.5 truncate font-mono text-xs font-semibold tabular-nums text-foreground" title={summary.remaining ?? undefined}>
            {summary.remaining ?? "Not reported"}
          </p>
        </div>
      </div>
    </section>
  );
}

/* ------------------------------------------- GitHub Enforcement Card */

function EnforcementBlock({
  enforcement,
  baseBranch,
}: {
  enforcement: WorkflowEnforcement | null | undefined;
  baseBranch?: string | null;
}) {
  if (!enforcement) return null;
  const auditedBranch = clean(enforcement.branch);
  const targetBase = clean(baseBranch);
  const matchesPrBase = !!targetBase && (!auditedBranch || auditedBranch === targetBase);
  const missing = Array.isArray(enforcement.missing_requirements)
    ? enforcement.missing_requirements.filter((x): x is string => typeof x === "string" && !!x.trim())
    : [];
  const actions = Array.isArray(enforcement.recommended_actions)
    ? enforcement.recommended_actions.filter((x): x is string => typeof x === "string" && !!x.trim())
    : [];

  return (
    <div className="mt-3 rounded-lg border border-border/80 bg-surface-subtle/60 px-3 py-2.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-foreground">
          GitHub branch / ruleset enforcement{auditedBranch ? ` (${auditedBranch})` : ""}
        </span>
        {clean(enforcement.error) ? (
          <StatusPill tone="danger">Check failed</StatusPill>
        ) : enforcement.enforcement_active ? (
          <StatusPill tone="info">Active on GitHub</StatusPill>
        ) : enforcement.checked ? (
          <StatusPill tone="warning">Not enforced</StatusPill>
        ) : (
          <StatusPill tone="neutral">Not checked</StatusPill>
        )}
      </div>
      {!matchesPrBase && (
        <p className="mt-1.5 text-[11px] text-muted-foreground">
          {targetBase
            ? `Branch-specific audit for "${auditedBranch ?? "unknown"}" does not match PR base "${targetBase}" — not used as PR verdict.`
            : "Branch-specific audit only (PR base branch unknown — not used as PR verdict)."}
        </p>
      )}
      <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
        {typeof enforcement.check_required === "boolean" && (
          <Badge tone={enforcement.check_required ? "info" : "warning"}>
            check {enforcement.check_required ? "required" : "optional"}
          </Badge>
        )}
        {typeof enforcement.allows_admin_bypass === "boolean" && (
          <Badge tone={enforcement.allows_admin_bypass ? "warning" : "neutral"}>
            {enforcement.allows_admin_bypass ? "admin bypass allowed" : "admin bypass blocked"}
          </Badge>
        )}
      </div>
      {clean(enforcement.error) && <p className="mt-1.5 text-destructive">{enforcement.error}</p>}
      {missing.length > 0 && (
        <div className="mt-2">
          <p className="font-medium text-warning">Missing requirements</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-foreground/90">
            {missing.map((m, i) => (
              <li key={i}>{m}</li>
            ))}
          </ul>
        </div>
      )}
      {actions.length > 0 && (
        <div className="mt-2">
          <p className="font-medium text-foreground">Recommended actions</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4 text-muted-foreground">
            {actions.map((a, i) => (
              <li key={i}>{a}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/* --------------------------------------------------- Main Component */

export function PrIntelligence({
  data,
  loading = false,
  specialists = null,
  owner,
  repo,
  prNumber,
  baseBranch = null,
  liveHeadSha = null,
  apiOverride,
  onActionComplete,
}: {
  data: WorkflowIntelligence | null | undefined;
  loading?: boolean;
  specialists?: WorkflowSpecialists | null;
  owner?: string;
  repo?: string;
  prNumber?: number;
  baseBranch?: string | null;
  liveHeadSha?: string | null;
  apiOverride?: Api;
  onActionComplete?: () => void | Promise<void>;
}) {
  const scopeKey = `${clean(owner) ?? ""}/${clean(repo) ?? ""}#${prNumber ?? ""}`;
  const [liveEnforcementState, setLiveEnforcementState] = useState<{
    result: WorkflowEnforcement;
    scopeKey: string;
    dataRef: WorkflowIntelligence | null | undefined;
  } | null>(null);

  const liveEnforcement =
    liveEnforcementState &&
    liveEnforcementState.scopeKey === scopeKey &&
    liveEnforcementState.dataRef === data
      ? liveEnforcementState.result
      : null;

  const handleEnforcementResult = (result: WorkflowEnforcement) => {
    setLiveEnforcementState({ result, scopeKey, dataRef: data });
  };

  if (loading && data == null) {
    return (
      <Card className="p-5" aria-busy="true">
        <span className="sr-only">Loading workflow intelligence…</span>
        <div className="flex items-center gap-2">
          <Skeleton className="size-4 rounded-full" />
          <Skeleton className="h-4 w-44" />
        </div>
        <div className="mt-4 grid gap-2.5">
          <Skeleton className="h-4 w-full max-w-md" />
          <Skeleton className="h-4 w-3/4 max-w-sm" />
          <Skeleton className="h-4 w-1/2 max-w-xs" />
        </div>
      </Card>
    );
  }

  const canOperate = !!clean(owner) && !!clean(repo) && typeof prNumber === "number" && prNumber > 0;
  const normalizedBase = clean(baseBranch);
  const liveMatchesBase =
    !!liveEnforcement &&
    !!normalizedBase &&
    (!clean(liveEnforcement.branch) || clean(liveEnforcement.branch) === normalizedBase);
  const cachedMatchesBase =
    !!data?.enforcement &&
    !!normalizedBase &&
    (!clean(data.enforcement.branch) || clean(data.enforcement.branch) === normalizedBase);
  const effectiveEnforcement =
    liveEnforcement && (liveMatchesBase || !cachedMatchesBase)
      ? liveEnforcement
      : (data?.enforcement ?? liveEnforcement ?? null);
  const effectiveEnforcementMatchesPrBase =
    !!effectiveEnforcement &&
    !!normalizedBase &&
    (!clean(effectiveEnforcement.branch) || clean(effectiveEnforcement.branch) === normalizedBase);

  if (!data || !hasWorkflowData(data)) {
    return (
      <Card className="p-5">
        <h2 className="flex items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
          <ShieldCheck className="size-4 text-primary-ink" aria-hidden="true" /> Workflow intelligence
        </h2>
        {canOperate && (
          <OperatorControls
            owner={owner!}
            repo={repo!}
            prNumber={prNumber!}
            baseBranch={normalizedBase}
            currentBudgetMode={null}
            cancelled={false}
            apiOverride={apiOverride}
            onEnforcementResult={handleEnforcementResult}
            onActionComplete={onActionComplete}
          />
        )}
        {effectiveEnforcement && <EnforcementBlock enforcement={effectiveEnforcement} baseBranch={normalizedBase} />}
        {specialists ? (
          <div className="mt-3 border-t border-border/70 pt-3">
            <SpecialistPasses specialists={specialists} />
          </div>
        ) : null}
        <p className="mt-3 flex items-start gap-1.5 border-t border-border/70 pt-3 text-xs text-muted-foreground">
          <Warning className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
          <span>
            No verified workflow state for this pull request, so nothing is inferred here. Stage, gate and coverage appear
            once the backend reports them.
          </span>
        </p>
      </Card>
    );
  }

  const stage = clean(data.stage);
  const statusStr = clean(data.status);
  const workState = data.cancelled ? "failed" : statusStr ? classifyWorkState(statusStr) : null;
  const headSha = clean(data.head_sha);
  const liveHead = clean(liveHeadSha);
  const headMismatch = !!liveHead && !!headSha && liveHead.toLowerCase() !== headSha.toLowerCase();
  const baseSha = clean(data.base_sha);
  const riskBand = clean(data.risk_band);
  const gaps = (Array.isArray(data.coverage_gaps) ? data.coverage_gaps : []).filter(
    (g): g is string => typeof g === "string" && !!g.trim(),
  );
  const coverageKnown = typeof data.coverage_complete === "boolean";
  const coverageIncomplete = data.coverage_complete === false || gaps.length > 0;

  const activeSpecialists = Array.isArray(data.active_specialists) ? data.active_specialists : [];
  const providers = Array.isArray(data.external_providers) ? data.external_providers : null;
  const externalFindings = Array.isArray(data.external_findings) ? data.external_findings : [];
  const findings = Array.isArray(data.unified_findings) ? data.unified_findings : null;
  const verdicts = Array.isArray(data.validation_verdicts) ? data.validation_verdicts : [];
  const fixes = Array.isArray(data.fixes) ? data.fixes : [];

  const gateStatus = clean(data.gate?.status);
  const isMergeReady = gateStatus === "MERGE_READY";
  const gateTone = gateStatusTone(gateStatus);
  const blockers = Array.isArray(data.gate?.blockers) ? data.gate.blockers : [];
  const incomplete = (Array.isArray(data.gate?.incomplete) ? data.gate.incomplete : []).filter(
    (g): g is string => typeof g === "string" && !!g.trim(),
  );

  const budgetMode = clean(data.budget?.mode);
  const budgetRemaining = formatRemaining(data.budget?.remaining);

  const events = (Array.isArray(data.events) ? data.events : [])
    .map((ev, i) => ({ ev, i, ms: eventTimeMs(ev) }))
    .sort((a, b) => {
      if (a.ms != null && b.ms != null) return b.ms - a.ms || a.i - b.i;
      if (a.ms != null) return -1;
      if (b.ms != null) return 1;
      return a.i - b.i;
    })
    .slice(0, MAX_EVENTS);

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 className="flex flex-wrap items-center gap-2 text-sm font-semibold tracking-tight text-foreground">
            <ShieldCheck className="size-4 text-primary-ink" aria-hidden="true" /> Workflow intelligence
            {data.cancelled && <Badge tone="danger">Cancelled</Badge>}
            {workState && !data.cancelled && (
              <WorkStatePill state={workState} labelOverride={statusStr ? humanize(statusStr) : undefined} />
            )}
          </h2>
          <p className="mt-1 text-xs text-muted-foreground">
            Verified workflow state reported by the backend for this pull request.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {effectiveEnforcement && effectiveEnforcementMatchesPrBase && (
            <Badge tone={effectiveEnforcement.enforcement_active ? "info" : "warning"}>
              {effectiveEnforcement.enforcement_active ? "GitHub enforced" : "GitHub unenforced"}
            </Badge>
          )}
          {headMismatch ? (
            <StatusPill tone="warning">Pending new head</StatusPill>
          ) : gateStatus ? (
            <StatusPill tone={gateTone} icon={isMergeReady ? <CheckCircle aria-hidden="true" /> : undefined}>
              {gateStatus}
            </StatusPill>
          ) : (
            <StatusPill tone="neutral">Gate status unknown</StatusPill>
          )}
        </div>
      </div>

      <KeyValueList
        className="mt-3"
        items={[
          {
            label: "Current stage",
            value: stage ? <Badge tone="info">{humanize(stage)}</Badge> : <span className="text-muted-foreground">Not reported</span>,
          },
          {
            label: "Head SHA",
            value: headSha ? (
              <CodeChip copyText={headSha} title={headSha}>
                {headSha.slice(0, 8)}
              </CodeChip>
            ) : (
              <span className="text-muted-foreground">Not reported</span>
            ),
          },
          ...(baseSha
            ? [
                {
                  label: "Base SHA",
                  value: (
                    <CodeChip copyText={baseSha} title={baseSha}>
                      {baseSha.slice(0, 8)}
                    </CodeChip>
                  ),
                },
              ]
            : []),
          {
            label: "Generation",
            value:
              data.generation != null ? (
                <span className="tabular-nums">{String(data.generation)}</span>
              ) : (
                <span className="text-muted-foreground">Not reported</span>
              ),
          },
          {
            label: "Risk band",
            value: riskBand ? (
              <Badge tone={riskTone(riskBand)}>{humanize(riskBand)}</Badge>
            ) : (
              <span className="text-muted-foreground">Not reported</span>
            ),
          },
          {
            label: "Coverage",
            value: !coverageKnown ? (
              <Badge tone="warning">Coverage unknown</Badge>
            ) : data.coverage_complete ? (
              <Badge tone="info">Complete</Badge>
            ) : (
              <Badge tone="warning">Incomplete</Badge>
            ),
          },
          { label: "Budget mode", value: budgetMode ?? <span className="text-muted-foreground">Not reported</span> },
          {
            label: "Budget remaining",
            value: budgetRemaining ? (
              <span className="tabular-nums">{budgetRemaining}</span>
            ) : (
              <span className="text-muted-foreground">Not reported</span>
            ),
          },
        ]}
      />

      {canOperate && (
        <OperatorControls
          owner={owner!}
          repo={repo!}
          prNumber={prNumber!}
          baseBranch={normalizedBase}
          currentBudgetMode={budgetMode}
          cancelled={data.cancelled === true}
          apiOverride={apiOverride}
          onEnforcementResult={handleEnforcementResult}
          onActionComplete={onActionComplete}
        />
      )}

      {/* Interactive Task Graph */}
      {data.task_graph && <TaskGraphSection graph={data.task_graph} />}

      {/* Active Specialists & External Reviewers */}
      <div className="mt-5 grid gap-5 border-t border-border/70 pt-4 md:grid-cols-2">
        <section aria-label="Active specialists">
          <h3 className="text-sm font-semibold text-foreground">Active specialists</h3>
          {activeSpecialists.length > 0 ? (
            <ul className="mt-2 grid gap-2 text-xs">
              {activeSpecialists.map((sp, i) => {
                const ws = classifyWorkState(sp.status);
                return (
                  <li
                    key={`${sp.role}-${i}`}
                    className="flex items-start justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <div className="min-w-0">
                      <p className="font-medium text-foreground">{roleLabel(sp.role)}</p>
                      {clean(sp.description) && <p className="mt-0.5 text-[11px] text-muted-foreground">{sp.description}</p>}
                    </div>
                    <WorkStatePill state={ws} labelOverride={clean(sp.status) ? humanize(sp.status!) : undefined} />
                  </li>
                );
              })}
            </ul>
          ) : specialists ? (
            <div className="mt-2">
              <SpecialistPasses specialists={specialists} />
            </div>
          ) : (
            <p className="mt-2 text-xs text-muted-foreground">No active specialists reported for this PR.</p>
          )}
        </section>

        <section aria-label="External reviewer providers">
          <h3 className="text-sm font-semibold text-foreground">External reviewers</h3>
          {data.collection && (
            <p className="mt-1 text-[11px] text-muted-foreground">
              Collection: {humanize(data.collection.state)}
              {data.collection.state === "collected"
                ? ` · ${data.collection.complete ? "complete" : "incomplete"} · ${data.collection.finding_count ?? 0} finding(s)`
                : ""}
            </p>
          )}
          {providers == null ? (
            <p className="mt-2 text-xs text-muted-foreground">External provider states not reported.</p>
          ) : providers.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground">No external providers reported for this PR.</p>
          ) : (
            <ul className="mt-2 grid gap-2 text-xs">
              {providers.map((p, i) => {
                const state = clean(p.state);
                const ws = classifyWorkState(state);
                return (
                  <li
                    key={`${clean(p.provider) ?? "provider"}-${i}`}
                    className="flex items-center justify-between gap-2.5 rounded-lg border border-border/70 bg-surface-subtle/65 px-3 py-2"
                  >
                    <span className="min-w-0 truncate font-medium text-foreground">
                      {clean(p.provider) ?? "Unknown provider"}
                    </span>
                    <WorkStatePill state={ws} labelOverride={state ? humanize(state) : "state not reported"} />
                  </li>
                );
              })}
            </ul>
          )}
        </section>
      </div>

      {/* Individual Normalized Findings + Aggregate Counts */}
      <UnifiedFindingsSection findings={findings} externalFindings={externalFindings} verdicts={verdicts} />

      {/* Proposed/Applied Fixes, Sandbox Verification & CI Repair */}
      <ExecutionAndRepairSection fixes={fixes} sandbox={data.sandbox_verification ?? null} ciRepair={data.ci_repair ?? null} />

      {/* Token & Cost Breakdown */}
      <BudgetCostSection budget={data.budget} />

      {/* Merge Gate, Enforcement & Coverage */}
      <div className="mt-5 grid gap-5 border-t border-border/70 pt-4 md:grid-cols-2">
        <section aria-label="Merge gate">
          <h3 className="flex flex-wrap items-center gap-2 text-sm font-semibold text-foreground">
            Merge gate
            {data.gate_mode ? (
              <span className="rounded border border-border/80 px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground">
                {data.gate_mode === "enforce"
                  ? data.gate_mode_source === "repo"
                    ? "enforced"
                    : "enforced (default)"
                  : "shadow (advisory)"}
              </span>
            ) : null}
          </h3>
          {headMismatch ? (
            <div className="mt-2 grid gap-2 text-xs">
              <p className="flex flex-wrap items-center gap-2">
                <span className="text-muted-foreground">Status:</span>
                <StatusPill tone="warning">Pending sync for {liveHead!.slice(0, 8)}</StatusPill>
              </p>
              <p className="text-muted-foreground">
                Stored workflow gate is for head <code className="font-mono">{headSha!.slice(0, 8)}</code>; waiting for
                workflow state to update for live PR head <code className="font-mono">{liveHead!.slice(0, 8)}</code>.
              </p>
            </div>
          ) : !gateStatus && blockers.length === 0 && incomplete.length === 0 ? (
            <p className="mt-2 text-xs text-muted-foreground">Gate status unknown — no gate reported for this PR.</p>
          ) : (
            <div className="mt-2 grid gap-2.5 text-xs">
              <p className="flex flex-wrap items-center gap-2">
                <span className="text-muted-foreground">Status:</span>
                {gateStatus ? (
                  <StatusPill tone={gateTone} icon={isMergeReady ? <CheckCircle aria-hidden="true" /> : undefined}>
                    {gateStatus}
                  </StatusPill>
                ) : (
                  <span className="font-medium text-foreground">Not reported</span>
                )}
              </p>
              {blockers.length > 0 ? (
                <ul className="grid gap-1.5">
                  {blockers.map((b, i) => {
                    const code = clean(b.code);
                    const text = clean(b.text) ?? code ?? "Blocker reported";
                    return (
                      <li
                        key={`${code ?? "blocker"}-${i}`}
                        className="flex items-start gap-2 rounded-lg border border-destructive/25 bg-destructive/[0.06] px-3 py-2"
                      >
                        <Warning className="mt-0.5 size-3.5 shrink-0 text-destructive" aria-hidden="true" />
                        <span className="min-w-0 leading-relaxed text-foreground">
                          {code && (
                            <Badge tone="danger" className="mr-1.5 font-mono">
                              {code}
                            </Badge>
                          )}
                          {text}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              ) : (
                <p className="text-muted-foreground">No blockers were reported in the gate payload.</p>
              )}
              {incomplete.length > 0 && (
                <div>
                  <p className="font-medium text-foreground">Incomplete</p>
                  <ul className="mt-1.5 list-disc space-y-1 pl-5 text-muted-foreground">
                    {incomplete.map((g, i) => (
                      <li key={`${g}-${i}`}>{g}</li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
          <EnforcementBlock enforcement={effectiveEnforcement} baseBranch={normalizedBase} />
        </section>

        <section aria-label="Coverage">
          <h3 className="text-sm font-semibold text-foreground">Coverage</h3>
          {gaps.length > 0 ? (
            <div className="mt-2 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs">
              <p className="flex items-center gap-1.5 font-medium text-warning">
                <Warning className="size-3.5 shrink-0" aria-hidden="true" /> Coverage gaps reported
              </p>
              <ul className="mt-1.5 list-disc space-y-1 pl-5 text-foreground/90">
                {gaps.map((g, i) => (
                  <li key={`${g}-${i}`}>{g}</li>
                ))}
              </ul>
            </div>
          ) : coverageIncomplete ? (
            <p className="mt-2 flex items-start gap-1.5 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs font-medium text-warning">
              <Warning className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" /> Coverage incomplete — no specific gaps were listed.
            </p>
          ) : data.coverage_complete === true ? (
            <p className="mt-2 flex items-center gap-1.5 rounded-lg border border-info/25 bg-info/[0.06] px-3 py-2.5 text-xs font-medium text-info">
              Coverage reported complete.
            </p>
          ) : (
            <p className="mt-2 flex items-start gap-1.5 rounded-lg border border-warning/30 bg-warning/[0.06] px-3 py-2.5 text-xs font-medium text-warning">
              <Warning className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              <span>Coverage unknown — the workflow payload did not report whether coverage is complete.</span>
            </p>
          )}
        </section>
      </div>

      {activeSpecialists.length > 0 && specialists ? (
        <div className="mt-5 border-t border-border/70 pt-4">
          <SpecialistPasses specialists={specialists} />
        </div>
      ) : null}

      {/* Timeline */}
      <section aria-label="Workflow timeline" className="mt-5 border-t border-border/70 pt-4">
        <h3 className="text-sm font-semibold text-foreground">Workflow timeline</h3>
        {events.length === 0 ? (
          <p className="mt-2 text-xs text-muted-foreground">No workflow events reported.</p>
        ) : (
          <ol className="mt-2.5 grid gap-2 text-xs">
            {events.map(({ ev, i, ms }) => (
              <li key={i} className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                <Badge tone="info" className="font-mono">
                  {clean(ev.kind) ?? "event"}
                </Badge>
                <time
                  dateTime={ms != null ? new Date(ms).toISOString() : undefined}
                  className="font-mono text-[11px] tabular-nums text-muted-foreground"
                >
                  {eventTimeLabel(ev)}
                </time>
                <span className="min-w-0 flex-1 text-foreground/90">
                  {clean(ev.summary) ?? <span className="text-muted-foreground">No summary reported.</span>}
                </span>
              </li>
            ))}
          </ol>
        )}
      </section>
    </Card>
  );
}
