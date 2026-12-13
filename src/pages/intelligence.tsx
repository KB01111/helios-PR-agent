import * as React from "react";
import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  Cpu,
  DollarSign,
  ExternalLink,
  GitBranch,
  MessageSquareText,
  RefreshCw,
  Search,
  ShieldCheck,
  Terminal,
  Wrench,
  X,
} from "lucide-react";
import { AsyncButton, ButtonRow, Field, FieldGrid, Hint, InlineNotice, KV, Page, Section } from "@/components/common";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  apiMut,
  cancelWorkflow,
  getMergeGateEnforcement,
  getPullWorkflow,
  reconcileWorkflow,
  repoApiPath,
  retryWorkflow,
  setWorkflowBudget,
  verifyWorkflow,
  type WorkflowBudgetMode,
  type WorkflowEnforcement,
  type WorkflowEvent,
  type WorkflowIntelligence,
  type WorkflowTaskNode,
  type WorkflowUnifiedFinding,
  type WorkflowValidationVerdict,
} from "@/lib/api";
import { useApp } from "@/lib/store";
import { errText } from "@/lib/tauri";
import { toastErr, toastOk } from "@/lib/toast";
import { cn } from "@/lib/utils";

/* Desktop parity for the web dashboard's Helios workflow intelligence card and
 * Repo Wiki "Ask" box. Strict honesty rules apply everywhere:
 * - Green ("success") styling is reserved strictly for literal gate status
 *   "MERGE_READY" or genuinely execution-"verified" states (or passed with exit 0).
 * - Unpriced LLM calls always surface an explicit incomplete-cost notice.
 * - Switching PRs/repos invalidates and discards out-of-order responses. */

interface WikiAnswer {
  answer: string;
  used_llm?: boolean;
  references: { label: string; detail: string; badge?: string }[];
}

type BadgeVariant = "outline" | "secondary" | "success" | "warning" | "danger";

type WorkState =
  | "planned"
  | "running"
  | "completed"
  | "verified"
  | "failed"
  | "unavailable"
  | "stale"
  | "human_required";

const BUDGET_MODES: readonly WorkflowBudgetMode[] = ["BUDGET", "BALANCED", "PRECISE", "ULTRA"] as const;
const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const MAX_EVENTS = 20;

const ROLE_LABELS: Record<string, string> = {
  security_reviewer: "Security",
  performance_reviewer: "Performance",
  test_and_regression_agent: "Regression tests",
  architecture_reviewer: "Architecture",
};

function clean(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null;
}

function humanize(value: string): string {
  return value.replace(/[_-]+/g, " ").trim();
}

function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? humanize(role);
}

function classifyWorkState(raw: string | null | undefined): WorkState {
  const s = (raw ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!s) return "unavailable";
  if (s === "verified" || s === "sandbox_verified" || s === "execution_verified" || s === "verified_pass") {
    return "verified";
  }
  if (s === "stale" || s === "outdated" || s === "superseded") return "stale";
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
  if (s === "running" || s === "in_progress" || s === "executing" || s === "active" || s === "retrying") {
    return "running";
  }
  if (s === "planned" || s === "pending" || s === "queued" || s === "scheduled" || s === "waiting") {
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
    s === "unknown"
  ) {
    return "unavailable";
  }
  return "completed";
}

function workStateBadge(state: WorkState): { variant: BadgeVariant; label: string } {
  switch (state) {
    case "verified":
      return { variant: "success", label: "Verified" };
    case "failed":
      return { variant: "danger", label: "Failed" };
    case "stale":
      return { variant: "warning", label: "Stale" };
    case "human_required":
      return { variant: "warning", label: "Human required" };
    case "running":
      return { variant: "secondary", label: "Running" };
    case "completed":
      return { variant: "secondary", label: "Completed" };
    case "planned":
      return { variant: "outline", label: "Planned" };
    default:
      return { variant: "outline", label: "Unavailable" };
  }
}

function gateTone(status: string | null | undefined): BadgeVariant {
  const s = clean(status);
  if (!s) return "outline";
  if (s === "MERGE_READY") return "success";
  if (/^(unavailable|unknown)$/i.test(s)) return "outline";
  if (/block|fail|reject|not[_ ]ready|deny|cancel/i.test(s)) return "danger";
  return "warning";
}

function sandboxTone(outcome: string | null | undefined, exitCode?: number | null): BadgeVariant {
  const s = (outcome ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (s === "verified" || s === "verified_pass") {
    return typeof exitCode === "number" && exitCode !== 0 ? "danger" : "success";
  }
  if ((s === "passed" || s === "pass") && exitCode === 0) return "success";
  if (typeof exitCode === "number" && exitCode !== 0) return "danger";
  if (/fail|error|crash|reject|cancel/.test(s)) return "danger";
  if (!s || /unavailable|disabled|unconfigured|skipped|unknown/.test(s)) return "outline";
  return "warning";
}

function fixVerdictTone(verdict: string | null | undefined): BadgeVariant {
  const s = (verdict ?? "").trim().toLowerCase().replace(/[\s-]+/g, "_");
  if (!s) return "outline";
  if (s === "verified" || s === "sandbox_verified") return "success";
  if (s === "not_fixed" || s === "failed" || s === "rejected") return "danger";
  if (s === "partial" || s === "needs_execution" || s === "human_required" || s === "stale") return "warning";
  return "secondary";
}

function severityTone(sev: string | null | undefined): BadgeVariant {
  const s = (sev ?? "").toLowerCase();
  if (s === "critical" || s === "high" || s === "error") return "danger";
  if (s === "major" || s === "medium" || s === "warning") return "warning";
  return "outline";
}

function formatProvenance(finding: WorkflowUnifiedFinding): Array<{ provider: string; sourceUrl: string | null }> {
  const map = new Map<string, { provider: string; sourceUrl: string | null }>();
  const add = (p: unknown, u?: unknown) => {
    const provider = clean(p);
    if (!provider) return;
    const key = provider.toLowerCase();
    const sourceUrl = clean(u);
    const cur = map.get(key);
    if (!cur) map.set(key, { provider, sourceUrl });
    else if (!cur.sourceUrl && sourceUrl) cur.sourceUrl = sourceUrl;
  };
  if (Array.isArray(finding.provenance)) {
    for (const item of finding.provenance) {
      if (item && typeof item === "object") add(item.provider, item.source_url);
    }
  }
  add(finding.source_provider);
  return [...map.values()];
}

function formatRemaining(value: unknown): string | null {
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

function formatUsd(usd: number): string {
  if (usd === 0) return "$0.00";
  if (usd < 0.01) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

function eventTimeMs(ev: WorkflowEvent): number | null {
  const at = ev.at;
  if (typeof at === "number" && Number.isFinite(at)) return Math.round(at < 1e12 ? at * 1000 : at);
  if (typeof at === "string" && at.trim()) {
    const t = Date.parse(at);
    return Number.isNaN(t) ? null : t;
  }
  return null;
}

function formatEventTime(ev: WorkflowEvent): string {
  const ms = eventTimeMs(ev);
  if (ms != null) {
    const d = new Date(ms);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }
  if (typeof ev.at === "string" && ev.at.trim()) return ev.at.trim();
  return typeof ev.at === "number" ? String(ev.at) : "—";
}

function countBy(values: (string | null)[]): [string, number][] {
  const map = new Map<string, number>();
  for (const v of values) {
    const k = v ?? "unknown";
    map.set(k, (map.get(k) ?? 0) + 1);
  }
  return [...map.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
}

export function IntelligencePage({ active }: { active: boolean }) {
  const picked = useApp((s) => s.pickedRepos);
  const [repo, setRepo] = React.useState("");
  const [pr, setPr] = React.useState("");
  const [wf, setWf] = React.useState<WorkflowIntelligence | null>(null);
  const [wfMsg, setWfMsg] = React.useState("Enter a repository and PR number to load its workflow state.");
  const [liveEnforcement, setLiveEnforcement] = React.useState<WorkflowEnforcement | null>(null);
  const [budgetMode, setBudgetMode] = React.useState<WorkflowBudgetMode>("BALANCED");
  const [confirmCancel, setConfirmCancel] = React.useState(false);
  const [opFeedback, setOpFeedback] = React.useState<{ variant: "info" | "error"; text: string } | null>(null);
  const [selectedNodeId, setSelectedNodeId] = React.useState<string | null>(null);
  const [findingFilter, setFindingFilter] = React.useState<"all" | "verified" | "needs_execution" | "pending" | "dismissed">("all");
  const [question, setQuestion] = React.useState("");
  const [answer, setAnswer] = React.useState<WikiAnswer | null>(null);
  const [asking, setAsking] = React.useState(false);

  // Generation counters for stale-response race protection across PR/repo switches.
  const wfReqRef = React.useRef(0);
  const askReqRef = React.useRef(0);
  const askingRef = React.useRef(false);

  React.useEffect(() => {
    setRepo((cur) => (!cur.trim() && picked.length ? picked[0] : cur));
  }, [picked]);

  React.useEffect(() => {
    // Switching repo or PR invalidates any in-flight workflow request and clears
    // prior PR state so stale responses can never overwrite the new selection.
    wfReqRef.current += 1;
    setWf(null);
    setLiveEnforcement(null);
    setSelectedNodeId(null);
    setConfirmCancel(false);
    setOpFeedback(null);
  }, [repo, pr]);

  React.useEffect(() => {
    askReqRef.current += 1;
    askingRef.current = false;
    setAsking(false);
  }, [repo]);

  React.useEffect(
    () => () => {
      wfReqRef.current += 1;
      askReqRef.current += 1;
    },
    [],
  );

  React.useEffect(() => {
    const mode = clean(wf?.budget?.mode)?.toUpperCase();
    if (mode && (BUDGET_MODES as readonly string[]).includes(mode)) {
      setBudgetMode(mode as WorkflowBudgetMode);
    }
  }, [wf?.budget?.mode]);

  const repoOk = REPO_RE.test(repo.trim());
  const prNum = Number.parseInt(pr, 10);
  const targetReady = repoOk && prNum > 0;

  const loadWorkflow = async () => {
    if (!targetReady) {
      setWfMsg("Enter owner/name and a positive PR number.");
      return;
    }
    const reqId = ++wfReqRef.current;
    const targetRepo = repo.trim();
    const targetPr = prNum;
    setWfMsg("Loading…");
    try {
      const data = await getPullWorkflow(targetRepo, targetPr);
      if (reqId !== wfReqRef.current) return;
      setWf(data);
      setWfMsg("");
    } catch (e) {
      if (reqId !== wfReqRef.current) return;
      setWf(null);
      const text = errText(e, 200);
      setWfMsg(/404/.test(text) ? "No workflow state recorded for this PR yet." : `Could not load workflow: ${text}`);
    }
  };

  const runOperator = async (label: string, fn: () => Promise<string>, reloadAfter = true) => {
    if (!targetReady) return;
    const reqId = wfReqRef.current;
    setOpFeedback(null);
    try {
      const msg = await fn();
      if (reqId !== wfReqRef.current) return;
      setOpFeedback({ variant: "info", text: msg });
      toastOk(label, msg);
      if (reloadAfter) await loadWorkflow();
    } catch (e) {
      if (reqId !== wfReqRef.current) return;
      const text = errText(e, 220);
      setOpFeedback({ variant: "error", text: `${label} failed: ${text}` });
      toastErr(`${label} failed`, text);
    } finally {
      setConfirmCancel(false);
    }
  };

  const ask = async () => {
    if (askingRef.current || !repoOk || !question.trim()) return;
    askingRef.current = true;
    setAsking(true);
    const reqId = ++askReqRef.current;
    const targetRepo = repo.trim();
    const trimmedQuestion = question.trim();
    try {
      const res = await apiMut<WikiAnswer>(
        "POST",
        `${repoApiPath(targetRepo)}/wiki/ask`,
        { question: trimmedQuestion },
        undefined,
        undefined,
        60000,
      );
      if (reqId !== askReqRef.current) return;
      setAnswer(res);
    } catch (e) {
      if (reqId !== askReqRef.current) return;
      setAnswer(null);
      toastErr("Wiki ask failed", errText(e, 200));
    } finally {
      if (reqId === askReqRef.current) {
        askingRef.current = false;
        setAsking(false);
      }
    }
  };

  const nodes: WorkflowTaskNode[] = Array.isArray(wf?.task_graph?.nodes) ? wf!.task_graph!.nodes : [];
  const selectedNode = React.useMemo(
    () => (selectedNodeId ? nodes.find((n) => n.subtask_id === selectedNodeId) ?? null : null),
    [nodes, selectedNodeId],
  );
  const verdictMap = React.useMemo(() => {
    const map = new Map<string, WorkflowValidationVerdict>();
    if (Array.isArray(wf?.validation_verdicts)) {
      for (const v of wf!.validation_verdicts!) {
        if (clean(v.finding_id)) map.set(v.finding_id, v);
      }
    }
    return map;
  }, [wf?.validation_verdicts]);

  const unifiedFindings = Array.isArray(wf?.unified_findings) ? wf!.unified_findings! : [];
  const externalFindings = Array.isArray(wf?.external_findings) ? wf!.external_findings! : [];
  const validationCounts = React.useMemo(() => countBy(unifiedFindings.map((f) => clean(f.validation_state))), [unifiedFindings]);
  const remediationCounts = React.useMemo(() => countBy(unifiedFindings.map((f) => clean(f.remediation_state))), [unifiedFindings]);
  const filteredFindings = React.useMemo(() => {
    if (findingFilter === "all") return unifiedFindings;
    return unifiedFindings.filter((f) => {
      const v = (f.id && verdictMap.get(f.id)) || (f.fingerprint && verdictMap.get(f.fingerprint)) || null;
      const state = (clean(v?.state) ?? clean(f.validation_state) ?? "").toLowerCase();
      if (findingFilter === "verified") return state === "verified" || state === "confirmed";
      if (findingFilter === "needs_execution") return state.includes("needs_execution") || state.includes("human");
      if (findingFilter === "dismissed") return state.includes("dismiss") || state.includes("false") || state.includes("reject");
      return !state || state === "pending" || state === "unverified" || state === "planned";
    });
  }, [findingFilter, unifiedFindings, verdictMap]);

  const events = React.useMemo(() => {
    const list = Array.isArray(wf?.events) ? wf!.events! : [];
    return list
      .map((ev, i) => ({ ev, i, ms: eventTimeMs(ev) }))
      .sort((a, b) => {
        if (a.ms != null && b.ms != null) return b.ms - a.ms || a.i - b.i;
        if (a.ms != null) return -1;
        if (b.ms != null) return 1;
        return a.i - b.i;
      })
      .slice(0, MAX_EVENTS);
  }, [wf?.events]);

  const effectiveEnforcement = liveEnforcement ?? wf?.enforcement ?? null;
  const budget = wf?.budget ?? null;
  const unknownCostCalls = Math.max(0, Math.floor(typeof budget?.unknown_cost_calls === "number" ? budget.unknown_cost_calls : 0));
  const costIncomplete = budget?.cost_complete === false || unknownCostCalls > 0;
  const activeSpecialists = Array.isArray(wf?.active_specialists) ? wf!.active_specialists! : [];
  const externalProviders = Array.isArray(wf?.external_providers) ? wf!.external_providers! : [];
  const fixes = Array.isArray(wf?.fixes) ? wf!.fixes! : [];
  const sandbox = wf?.sandbox_verification ?? null;
  const ciRepair = wf?.ci_repair ?? null;
  const gaps = Array.isArray(wf?.coverage_gaps) ? wf!.coverage_gaps!.filter((g) => typeof g === "string" && g.trim()) : [];
  const blockers = Array.isArray(wf?.gate?.blockers) ? wf!.gate!.blockers! : [];
  const incomplete = Array.isArray(wf?.gate?.incomplete) ? wf!.gate!.incomplete!.filter((g) => typeof g === "string" && g.trim()) : [];

  return (
    <Page active={active}>
      <Section
        title="Workflow intelligence"
        description="Helios PR workflow state: task graph, specialists, normalized findings, fixes, sandbox verification, CI repair, budget, merge gate & enforcement."
        action={
          <div className="flex flex-wrap items-center gap-1.5">
            {effectiveEnforcement ? (
              <Badge variant={effectiveEnforcement.enforcement_active ? "secondary" : "warning"}>
                {effectiveEnforcement.enforcement_active ? "GitHub enforced" : "GitHub unenforced"}
              </Badge>
            ) : null}
            {wf?.gate_mode ? (
              <Badge variant="outline">
                gate: {wf.gate_mode}
                {wf.gate_mode === "enforce" && wf.gate_mode_source !== "repo" ? " (default)" : ""}
              </Badge>
            ) : null}
          </div>
        }
        footer={
          <ButtonRow className="w-full">
            <AsyncButton onClick={loadWorkflow} disabled={!targetReady}>
              <Search /> Load workflow
            </AsyncButton>
            {wfMsg ? <span className="text-muted-foreground text-xs">{wfMsg}</span> : null}
          </ButtonRow>
        }
      >
        <FieldGrid>
          <Field label="Repository" hint="owner/name">
            <Input value={repo} onChange={(e) => setRepo(e.target.value)} placeholder="owner/name" />
          </Field>
          <Field label="Pull request">
            <Input
              value={pr}
              onChange={(e) => setPr(e.target.value.replace(/[^0-9]/g, ""))}
              placeholder="123"
              inputMode="numeric"
            />
          </Field>
        </FieldGrid>

        {/* Operator actions */}
        {targetReady && (
          <div className="bg-muted/30 grid gap-2.5 rounded-lg border p-3">
            <div className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">Operator actions</div>
            <div className="flex flex-wrap items-center gap-2">
              <AsyncButton
                size="xs"
                variant="outline"
                onClick={() =>
                  runOperator("Reconcile", async () => {
                    const res = await reconcileWorkflow(repo.trim(), prNum);
                    return clean(res?.message) ?? clean(res?.status) ?? "Reconcile requested.";
                  })
                }
              >
                <RefreshCw /> Reconcile
              </AsyncButton>
              <AsyncButton
                size="xs"
                variant="outline"
                onClick={() =>
                  runOperator("Retry failed stage", async () => {
                    const res = await retryWorkflow(repo.trim(), prNum);
                    return clean(res?.message) ?? clean(res?.status) ?? "Retry requested for failed stage.";
                  })
                }
              >
                Retry failed stage
              </AsyncButton>
              <AsyncButton
                size="xs"
                variant="outline"
                onClick={() =>
                  runOperator("Deeper verification", async () => {
                    const res = await verifyWorkflow(repo.trim(), prNum, { deeper: true });
                    return clean(res?.message) ?? clean(res?.status) ?? "Deeper verification requested.";
                  })
                }
              >
                <Terminal /> Deeper verify
              </AsyncButton>
              <div className="inline-flex items-center gap-1">
                <label htmlFor="desktop-budget-mode" className="sr-only">
                  Budget profile
                </label>
                <select
                  id="desktop-budget-mode"
                  value={budgetMode}
                  onChange={(e) => setBudgetMode(e.target.value as WorkflowBudgetMode)}
                  className="border-input bg-background text-foreground h-6 rounded-md border px-2 text-xs"
                >
                  {BUDGET_MODES.map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                </select>
                <AsyncButton
                  size="xs"
                  variant="secondary"
                  onClick={() =>
                    runOperator("Budget profile", async () => {
                      const res = await setWorkflowBudget(repo.trim(), prNum, budgetMode);
                      return clean(res?.message) ?? `Budget profile set to ${budgetMode}.`;
                    })
                  }
                >
                  Apply
                </AsyncButton>
              </div>
              <AsyncButton
                size="xs"
                variant="outline"
                onClick={() =>
                  runOperator(
                    "Check enforcement",
                    async () => {
                      const res = await getMergeGateEnforcement(repo.trim());
                      setLiveEnforcement(res);
                      if (res.error) return `Enforcement error: ${res.error}`;
                      return res.enforcement_active
                        ? "GitHub branch/ruleset enforcement reported active."
                        : "GitHub enforcement is not active — review missing requirements.";
                    },
                    false,
                  )
                }
              >
                <ShieldCheck /> Check enforcement
              </AsyncButton>
              {!confirmCancel ? (
                <Button
                  type="button"
                  size="xs"
                  variant="ghost"
                  disabled={wf?.cancelled === true}
                  className="text-destructive hover:text-destructive"
                  onClick={() => setConfirmCancel(true)}
                >
                  <Ban /> {wf?.cancelled ? "Cancelled" : "Cancel workflow"}
                </Button>
              ) : (
                <span className="border-destructive/40 bg-destructive/10 inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-xs">
                  <span className="text-destructive">Cancel?</span>
                  <AsyncButton
                    size="xs"
                    variant="destructive"
                    onClick={() =>
                      runOperator("Cancel workflow", async () => {
                        const res = await cancelWorkflow(repo.trim(), prNum);
                        return clean(res?.message) ?? "Workflow cancellation requested.";
                      })
                    }
                  >
                    Confirm
                  </AsyncButton>
                  <Button type="button" size="xs" variant="ghost" onClick={() => setConfirmCancel(false)}>
                    Keep
                  </Button>
                </span>
              )}
            </div>
            {opFeedback ? <InlineNotice variant={opFeedback.variant}>{opFeedback.text}</InlineNotice> : null}
          </div>
        )}

        {/* Enforcement check even before workflow is loaded */}
        {!wf && effectiveEnforcement ? (
          <div className="bg-muted/30 grid gap-1.5 rounded-lg border p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-medium">GitHub merge-gate enforcement</span>
              <Badge variant={effectiveEnforcement.error ? "danger" : effectiveEnforcement.enforcement_active ? "secondary" : "warning"}>
                {effectiveEnforcement.error
                  ? "Check failed"
                  : effectiveEnforcement.enforcement_active
                    ? "Active on GitHub"
                    : "Not enforced"}
              </Badge>
            </div>
            {clean(effectiveEnforcement.error) ? <p className="text-destructive">{effectiveEnforcement.error}</p> : null}
            {effectiveEnforcement.missing_requirements?.length ? (
              <ul className="list-disc space-y-0.5 pl-4">
                {effectiveEnforcement.missing_requirements.map((m, i) => (
                  <li key={i}>{m}</li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}

        {wf ? (
          <div className="grid gap-5 text-sm">
            {/* Core metadata summary */}
            <div className="grid gap-2 sm:grid-cols-4">
              <KV label="Stage" value={wf.stage ? humanize(wf.stage) : "Not reported"} />
              <KV label="Generation" value={wf.generation != null ? String(wf.generation) : "Not reported"} />
              <KV label="Head SHA" value={wf.head_sha ? <code className="font-mono text-xs">{wf.head_sha.slice(0, 8)}</code> : "Not reported"} />
              <KV label="Base SHA" value={wf.base_sha ? <code className="font-mono text-xs">{wf.base_sha.slice(0, 8)}</code> : "Not reported"} />
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {wf.cancelled ? (
                <Badge variant="danger">cancelled</Badge>
              ) : clean(wf.status) ? (
                (() => {
                  const meta = workStateBadge(classifyWorkState(wf.status));
                  return <Badge variant={meta.variant}>status: {humanize(wf.status!)}</Badge>;
                })()
              ) : null}
              {wf.risk_band ? <Badge variant="outline">risk: {humanize(wf.risk_band)}</Badge> : null}
              <Badge variant={wf.coverage_complete === true ? "secondary" : "warning"}>
                coverage: {wf.coverage_complete == null ? "unknown" : wf.coverage_complete ? "complete" : "incomplete"}
              </Badge>
              {wf.gate?.status ? (
                <Badge variant={gateTone(wf.gate.status)}>
                  {wf.gate.status === "MERGE_READY" ? <CheckCircle2 /> : null}
                  gate: {wf.gate.status}
                </Badge>
              ) : (
                <Badge variant="outline">gate: unknown</Badge>
              )}
              {wf.collection ? (
                <Badge variant="outline">
                  collection: {humanize(wf.collection.state)}
                  {wf.collection.state === "collected" ? ` (${wf.collection.finding_count ?? 0})` : ""}
                </Badge>
              ) : null}
            </div>

            {/* Interactive Task Graph */}
            {wf.task_graph && (
              <div className="grid gap-2 border-t pt-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                    <Cpu className="size-4" /> Task graph
                  </h3>
                  {clean(wf.task_graph.task_id) ? (
                    <code className="bg-muted rounded px-1.5 py-0.5 font-mono text-xs">{wf.task_graph.task_id}</code>
                  ) : null}
                </div>
                {nodes.length === 0 ? (
                  <Hint>No task graph nodes reported.</Hint>
                ) : (
                  <>
                    <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                      {nodes.map((node) => {
                        const ws = classifyWorkState(node.status);
                        const meta = workStateBadge(ws);
                        const selected = selectedNodeId === node.subtask_id;
                        return (
                          <button
                            key={node.subtask_id}
                            type="button"
                            aria-pressed={selected}
                            onClick={() => setSelectedNodeId((cur) => (cur === node.subtask_id ? null : node.subtask_id))}
                            className={cn(
                              "grid cursor-pointer gap-1.5 rounded-md border p-2.5 text-left text-xs transition-colors",
                              selected ? "border-primary bg-primary/5" : "bg-muted/30 hover:bg-muted/60",
                            )}
                          >
                            <div className="flex items-start justify-between gap-1.5">
                              <span className="truncate font-mono font-medium">{node.subtask_id}</span>
                              <Badge variant={meta.variant}>{clean(node.status) ? humanize(node.status) : meta.label}</Badge>
                            </div>
                            <div className="text-muted-foreground flex flex-wrap items-center gap-1.5 text-[11px]">
                              <span>{roleLabel(node.assigned_agent)}</span>
                              {clean(node.stage) ? <Badge variant="outline">{humanize(node.stage!)}</Badge> : null}
                            </div>
                            {node.dependencies?.length ? (
                              <div className="text-muted-foreground font-mono text-[10px]">
                                deps: {node.dependencies.join(", ")}
                              </div>
                            ) : null}
                            {clean(node.error) ? <p className="text-destructive truncate text-[11px]">{node.error}</p> : null}
                          </button>
                        );
                      })}
                    </div>
                    {selectedNode && (
                      <div className="bg-card grid gap-2 rounded-lg border p-3 text-xs">
                        <div className="flex items-center justify-between gap-2 border-b pb-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <code className="font-mono font-semibold">{selectedNode.subtask_id}</code>
                            <Badge variant={workStateBadge(classifyWorkState(selectedNode.status)).variant}>
                              {workStateBadge(classifyWorkState(selectedNode.status)).label}
                            </Badge>
                          </div>
                          <Button type="button" size="xs" variant="ghost" onClick={() => setSelectedNodeId(null)}>
                            <X /> Close
                          </Button>
                        </div>
                        <div className="grid gap-1.5 sm:grid-cols-2">
                          <div>
                            <span className="text-muted-foreground">Agent: </span>
                            <span className="font-medium">{roleLabel(selectedNode.assigned_agent)}</span>{" "}
                            <span className="text-muted-foreground font-mono">({selectedNode.assigned_agent})</span>
                          </div>
                          <div>
                            <span className="text-muted-foreground">Attempts: </span>
                            <span className="font-mono tabular-nums">{selectedNode.attempt_count ?? "Not reported"}</span>
                          </div>
                          {clean(selectedNode.mission) ? (
                            <div className="sm:col-span-2">
                              <span className="text-muted-foreground">Mission: </span>
                              <span>{selectedNode.mission}</span>
                            </div>
                          ) : null}
                          {selectedNode.dependencies?.length ? (
                            <div className="sm:col-span-2">
                              <span className="text-muted-foreground">Dependencies: </span>
                              <span className="font-mono">{selectedNode.dependencies.join(", ")}</span>
                            </div>
                          ) : null}
                          {selectedNode.evidence_refs?.length ? (
                            <div className="sm:col-span-2">
                              <span className="text-muted-foreground">Evidence refs: </span>
                              <span className="font-mono">{selectedNode.evidence_refs.join(", ")}</span>
                            </div>
                          ) : null}
                          {clean(selectedNode.error) ? (
                            <div className="text-destructive sm:col-span-2 font-mono whitespace-pre-wrap">
                              Error: {selectedNode.error}
                            </div>
                          ) : null}
                        </div>
                      </div>
                    )}
                  </>
                )}
              </div>
            )}

            {/* Active specialists & External reviewers */}
            {(activeSpecialists.length > 0 || externalProviders.length > 0) && (
              <div className="grid gap-4 border-t pt-4 sm:grid-cols-2">
                <div className="grid gap-1.5">
                  <h3 className="text-sm font-semibold">Active specialists</h3>
                  {activeSpecialists.length === 0 ? (
                    <Hint>No active specialists reported.</Hint>
                  ) : (
                    <ul className="grid gap-1.5 text-xs">
                      {activeSpecialists.map((sp, i) => {
                        const meta = workStateBadge(classifyWorkState(sp.status));
                        return (
                          <li key={`${sp.role}-${i}`} className="bg-muted/30 flex items-start justify-between gap-2 rounded-md border px-2.5 py-2">
                            <div className="min-w-0">
                              <p className="font-medium">{roleLabel(sp.role)}</p>
                              {clean(sp.description) ? <p className="text-muted-foreground text-[11px]">{sp.description}</p> : null}
                            </div>
                            <Badge variant={meta.variant}>{clean(sp.status) ? humanize(sp.status!) : meta.label}</Badge>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>

                <div className="grid gap-1.5">
                  <h3 className="text-sm font-semibold">External reviewers</h3>
                  {externalProviders.length === 0 ? (
                    <Hint>No external reviewers reported.</Hint>
                  ) : (
                    <ul className="grid gap-1.5 text-xs">
                      {externalProviders.map((p, i) => {
                        const meta = workStateBadge(classifyWorkState(p.state));
                        return (
                          <li key={`${clean(p.provider) ?? "ext"}-${i}`} className="bg-muted/30 flex items-center justify-between gap-2 rounded-md border px-2.5 py-2">
                            <span className="truncate font-medium">{clean(p.provider) ?? "Unknown provider"}</span>
                            <Badge variant={meta.variant}>{clean(p.state) ? humanize(p.state!) : meta.label}</Badge>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </div>
              </div>
            )}

            {/* Individual Normalized Findings */}
            <div className="grid gap-2.5 border-t pt-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold">Normalized findings ({unifiedFindings.length})</h3>
                {unifiedFindings.length > 0 && (
                  <div className="flex flex-wrap gap-1" role="group" aria-label="Filter findings">
                    {(
                      [
                        ["all", "All"],
                        ["verified", "Confirmed/Verified"],
                        ["needs_execution", "Needs execution"],
                        ["pending", "Pending"],
                        ["dismissed", "Dismissed"],
                      ] as const
                    ).map(([k, label]) => (
                      <Button
                        key={k}
                        type="button"
                        size="xs"
                        variant={findingFilter === k ? "secondary" : "ghost"}
                        onClick={() => setFindingFilter(k)}
                      >
                        {label}
                      </Button>
                    ))}
                  </div>
                )}
              </div>

              {unifiedFindings.length === 0 ? (
                <Hint>0 unified findings reported.</Hint>
              ) : (
                <>
                  <div className="flex flex-wrap items-center gap-1.5 text-xs">
                    <span className="font-medium">Validation:</span>
                    {validationCounts.map(([st, n]) => (
                      <Badge key={st} variant={workStateBadge(classifyWorkState(st)).variant}>
                        {humanize(st)} ×{n}
                      </Badge>
                    ))}
                    <span className="ml-2 font-medium">Remediation:</span>
                    {remediationCounts.map(([st, n]) => (
                      <Badge key={st} variant={workStateBadge(classifyWorkState(st)).variant}>
                        {humanize(st)} ×{n}
                      </Badge>
                    ))}
                  </div>
                  <ul className="grid gap-2 text-xs">
                    {filteredFindings.map((f, idx) => {
                      const key = clean(f.id) ?? clean(f.fingerprint) ?? `${clean(f.file) ?? "f"}-${idx}`;
                      const verdict = (f.id && verdictMap.get(f.id)) || (f.fingerprint && verdictMap.get(f.fingerprint)) || null;
                      const valState = clean(verdict?.state) ?? clean(f.validation_state);
                      const remState = clean(f.remediation_state);
                      const provenance = formatProvenance(f);
                      const fileLoc = clean(f.file)
                        ? `${f.file}${typeof f.line === "number" ? `:${f.line}` : ""}`
                        : null;
                      return (
                        <li key={key} className="bg-muted/30 grid gap-1.5 rounded-md border p-2.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            {clean(f.severity) ? <Badge variant={severityTone(f.severity)}>{f.severity}</Badge> : null}
                            {valState ? (
                              <Badge variant={workStateBadge(classifyWorkState(valState)).variant}>
                                validation: {humanize(valState)}
                              </Badge>
                            ) : null}
                            {remState ? (
                              <Badge variant={workStateBadge(classifyWorkState(remState)).variant}>
                                remediation: {humanize(remState)}
                              </Badge>
                            ) : null}
                            {typeof f.evidence_count === "number" ? (
                              <Badge variant="outline">{f.evidence_count} evidence</Badge>
                            ) : null}
                            {clean(f.fix_commit_sha) ? (
                              <code className="bg-muted rounded px-1.5 py-0.5 font-mono text-[11px]">
                                fix {f.fix_commit_sha!.slice(0, 7)}
                              </code>
                            ) : null}
                          </div>
                          <div className="flex flex-wrap items-baseline justify-between gap-2">
                            <span className="font-medium">{clean(f.title) ?? "Untitled finding"}</span>
                            {fileLoc ? <code className="text-muted-foreground font-mono text-[11px]">{fileLoc}</code> : null}
                          </div>
                          {provenance.length > 0 && (
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="text-muted-foreground text-[11px]">Provenance:</span>
                              {provenance.map((p) =>
                                p.sourceUrl ? (
                                  <a
                                    key={p.provider}
                                    href={p.sourceUrl}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="inline-flex items-center gap-1 underline hover:opacity-80"
                                  >
                                    {p.provider}
                                    <ExternalLink className="size-3" />
                                  </a>
                                ) : (
                                  <Badge key={p.provider} variant="outline">
                                    {p.provider}
                                  </Badge>
                                ),
                              )}
                            </div>
                          )}
                          {clean(f.evidence_summary) ? <p className="text-muted-foreground">{f.evidence_summary}</p> : null}
                          {verdict ? (
                            <div className="bg-card grid gap-1 rounded border p-2 text-[11px]">
                              <div className="text-muted-foreground">
                                <strong className="text-foreground">Verdict:</strong> {humanize(verdict.state)}
                                {clean(verdict.validator_model) ? ` (${verdict.validator_model})` : ""}
                              </div>
                              {clean(verdict.reasoning_summary) ? <p>{verdict.reasoning_summary}</p> : null}
                              {clean(verdict.needs_execution_reason) ? (
                                <p className="text-warning flex items-start gap-1">
                                  <AlertTriangle className="mt-0.5 size-3 shrink-0" />
                                  Needs execution: {verdict.needs_execution_reason}
                                </p>
                              ) : null}
                            </div>
                          ) : null}
                          {clean(f.suggested_repair) ? (
                            <details className="bg-card rounded border">
                              <summary className="cursor-pointer px-2 py-1 font-medium">Suggested repair</summary>
                              <pre className="overflow-x-auto px-2 pb-2 font-mono text-[11px] whitespace-pre-wrap">
                                {f.suggested_repair}
                              </pre>
                            </details>
                          ) : null}
                        </li>
                      );
                    })}
                    {filteredFindings.length === 0 ? <Hint>No findings match the selected filter.</Hint> : null}
                  </ul>
                </>
              )}
              {externalFindings.length > 0 && (
                <details className="bg-muted/20 rounded-md border text-xs">
                  <summary className="cursor-pointer px-3 py-2 font-medium">
                    External reviewer findings ({externalFindings.length})
                  </summary>
                  <ul className="grid gap-1.5 border-t p-2.5">
                    {externalFindings.map((ef, idx) => (
                      <li key={clean(ef.id) ?? `${ef.provider}-${idx}`} className="bg-card flex flex-wrap items-center gap-1.5 rounded border px-2.5 py-1.5">
                        <Badge variant="outline">{ef.provider}</Badge>
                        {clean(ef.severity) ? <Badge variant={severityTone(ef.severity)}>{ef.severity}</Badge> : null}
                        {clean(ef.file_path) ? (
                          <code className="font-mono text-[11px]">
                            {ef.file_path}
                            {typeof ef.line === "number" ? `:${ef.line}` : ""}
                          </code>
                        ) : null}
                        {clean(ef.summary) ? <span className="text-muted-foreground">{ef.summary}</span> : null}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </div>

            {/* Fixes, Sandbox Verification & CI Repair */}
            {(fixes.length > 0 || sandbox || ciRepair) && (
              <div className="grid gap-4 border-t pt-4 sm:grid-cols-2">
                {fixes.length > 0 && (
                  <div className="grid gap-1.5">
                    <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                      <Wrench className="size-4" /> Workflow fixes
                    </h3>
                    <ul className="grid gap-2 text-xs">
                      {fixes.map((fx) => (
                        <li key={fx.id} className="bg-muted/30 grid gap-1 rounded-md border p-2.5">
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <Badge variant={workStateBadge(classifyWorkState(fx.status)).variant}>{humanize(fx.status)}</Badge>
                              <Badge variant={fixVerdictTone(fx.verification_verdict)}>
                                verifier: {clean(fx.verification_verdict) ? humanize(fx.verification_verdict!) : "unverified"}
                              </Badge>
                            </div>
                            <code className="font-mono text-[11px]">{fx.id.slice(0, 10)}</code>
                          </div>
                          <div className="text-muted-foreground flex flex-wrap items-center gap-2 font-mono text-[11px]">
                            {clean(fx.branch) ? (
                              <span className="inline-flex items-center gap-1">
                                <GitBranch className="size-3" /> {fx.branch}
                              </span>
                            ) : null}
                            {clean(fx.commit_sha) ? <span>{fx.commit_sha!.slice(0, 8)}</span> : null}
                            {clean(fx.pr_url) ? (
                              <a href={fx.pr_url!} target="_blank" rel="noreferrer" className="ml-auto inline-flex items-center gap-1 underline">
                                Fix PR <ExternalLink className="size-3" />
                              </a>
                            ) : null}
                          </div>
                          {fx.verification_objections?.length ? (
                            <ul className="text-warning list-disc space-y-0.5 pl-4 text-[11px]">
                              {fx.verification_objections.map((o, i) => (
                                <li key={i}>{o}</li>
                              ))}
                            </ul>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {sandbox && (
                  <div className="grid gap-1.5">
                    <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                      <Terminal className="size-4" /> Sandbox verification
                    </h3>
                    {sandbox.available === false && !sandbox.last_result ? (
                      <InlineNotice variant="warning" title="Sandbox unavailable">
                        No sandbox execution provider is currently configured or available.
                      </InlineNotice>
                    ) : (
                      <div className="bg-muted/30 grid gap-1.5 rounded-md border p-2.5 text-xs">
                        {sandbox.last_result ? (
                          <>
                            <div className="flex flex-wrap items-center justify-between gap-2">
                              <span className="font-medium">{clean(sandbox.last_result.provider) ?? "Sandbox run"}</span>
                              <Badge variant={sandboxTone(sandbox.last_result.outcome, sandbox.last_result.exit_code)}>
                                {clean(sandbox.last_result.outcome) ? humanize(sandbox.last_result.outcome!) : "unknown"}
                              </Badge>
                            </div>
                            <div className="text-muted-foreground flex flex-wrap items-center gap-2 font-mono text-[11px]">
                              {clean(sandbox.last_result.commit_sha) ? <span>{sandbox.last_result.commit_sha!.slice(0, 8)}</span> : null}
                              {typeof sandbox.last_result.exit_code === "number" ? (
                                <span className={sandbox.last_result.exit_code !== 0 ? "text-destructive" : undefined}>
                                  exit {sandbox.last_result.exit_code}
                                </span>
                              ) : null}
                              {typeof sandbox.last_result.duration_s === "number" ? (
                                <span>{sandbox.last_result.duration_s.toFixed(1)}s</span>
                              ) : null}
                              {typeof sandbox.last_result.cleaned_up === "boolean" ? (
                                <Badge variant={sandbox.last_result.cleaned_up ? "outline" : "warning"}>
                                  {sandbox.last_result.cleaned_up ? "cleaned up" : "teardown pending"}
                                </Badge>
                              ) : null}
                            </div>
                          </>
                        ) : (
                          <Hint>Sandbox configured — no execution result recorded yet.</Hint>
                        )}
                      </div>
                    )}
                    {sandbox.providers && Object.keys(sandbox.providers).length > 0 && (
                      <ul className="grid gap-1 text-xs">
                        {Object.entries(sandbox.providers).map(([name, info]) => (
                          <li key={name} className="bg-card flex flex-wrap items-center justify-between gap-1.5 rounded border px-2.5 py-1.5 text-[11px]">
                            <span className="font-mono font-medium">{name}</span>
                            <span className="text-muted-foreground">
                              {info.available ? "configured" : info.operator_action ?? "unavailable"}
                            </span>
                          </li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}

                {ciRepair && (
                  <div className="grid gap-1.5 sm:col-span-2">
                    <h3 className="text-sm font-semibold">CI repair</h3>
                    <div className="bg-muted/30 grid gap-1.5 rounded-md border p-2.5 text-xs">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {clean(ciRepair.failure_class) ? <Badge variant="warning">{humanize(ciRepair.failure_class!)}</Badge> : null}
                        {typeof ciRepair.attributable_to_pr === "boolean" ? (
                          <Badge variant={ciRepair.attributable_to_pr ? "danger" : "outline"}>
                            {ciRepair.attributable_to_pr ? "attributable to PR" : "external / flaky"}
                          </Badge>
                        ) : null}
                        {typeof ciRepair.iteration === "number" ? (
                          <Badge variant="outline">
                            iteration {ciRepair.iteration}
                            {typeof ciRepair.max_iterations === "number" ? `/${ciRepair.max_iterations}` : ""}
                          </Badge>
                        ) : null}
                        {clean(ciRepair.action) ? <Badge variant="secondary">{humanize(ciRepair.action!)}</Badge> : null}
                      </div>
                      {clean(ciRepair.root_cause_summary) ? <p>{ciRepair.root_cause_summary}</p> : null}
                      {clean(ciRepair.reason) ? <p className="text-muted-foreground">{ciRepair.reason}</p> : null}
                    </div>
                  </div>
                )}
              </div>
            )}

            {/* Token & Cost Breakdown */}
            {budget && (
              <div className="grid gap-2 border-t pt-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                    <DollarSign className="size-4" /> Budget, tokens &amp; cost
                  </h3>
                  {clean(budget.mode) ? <Badge variant="outline">{budget.mode}</Badge> : null}
                </div>
                {costIncomplete && (
                  <InlineNotice variant="warning" title="Cost incomplete">
                    {unknownCostCalls > 0
                      ? `${unknownCostCalls} LLM ${unknownCostCalls === 1 ? "call" : "calls"} had unknown model pricing and ${unknownCostCalls === 1 ? "is" : "are"} excluded from known USD.`
                      : "One or more LLM calls could not be priced and are excluded from known USD."}
                  </InlineNotice>
                )}
                <div className="grid gap-2 sm:grid-cols-3">
                  <KV label="LLM calls" value={typeof budget.llm_calls === "number" ? budget.llm_calls.toLocaleString() : "Not reported"} />
                  <KV
                    label="Tokens (in / out)"
                    value={
                      typeof budget.input_tokens === "number" || typeof budget.output_tokens === "number"
                        ? `${(budget.input_tokens ?? 0).toLocaleString()} / ${(budget.output_tokens ?? 0).toLocaleString()}`
                        : "Not reported"
                    }
                  />
                  <KV
                    label="Known cost"
                    value={
                      typeof budget.known_cost_usd === "number"
                        ? `${formatUsd(budget.known_cost_usd)}${costIncomplete ? " (partial)" : ""}`
                        : "Not reported"
                    }
                  />
                  <KV
                    label="GitHub API calls"
                    value={typeof budget.github_api_requests === "number" ? budget.github_api_requests.toLocaleString() : "Not reported"}
                  />
                  <KV
                    label="Sandbox time"
                    value={typeof budget.sandbox_seconds === "number" ? `${budget.sandbox_seconds.toFixed(1)}s` : "Not reported"}
                  />
                  <KV label="Remaining" value={formatRemaining(budget.remaining) ?? "Not reported"} />
                </div>
              </div>
            )}

            {/* Merge Gate, Enforcement & Coverage */}
            <div className="grid gap-4 border-t pt-4 sm:grid-cols-2">
              <div className="grid gap-2">
                <h3 className="text-sm font-semibold">Merge gate &amp; enforcement</h3>
                {blockers.length > 0 ? (
                  <ul className="text-destructive list-disc space-y-1 pl-5 text-xs">
                    {blockers.slice(0, 10).map((b, i) => (
                      <li key={`${b.code ?? "b"}-${i}`}>
                        {clean(b.code) ? <code>{b.code}</code> : null}
                        {clean(b.code) && clean(b.text) ? " — " : ""}
                        {clean(b.text) ?? clean(b.code) ?? "Blocker reported"}
                      </li>
                    ))}
                  </ul>
                ) : (
                  <Hint>No blockers reported in the gate payload.</Hint>
                )}
                {incomplete.length > 0 && (
                  <div className="text-xs">
                    <p className="font-medium">Incomplete requirements</p>
                    <ul className="text-muted-foreground mt-1 list-disc space-y-0.5 pl-5">
                      {incomplete.map((item, i) => (
                        <li key={i}>{item}</li>
                      ))}
                    </ul>
                  </div>
                )}
                {effectiveEnforcement && (
                  <div className="bg-muted/30 grid gap-1.5 rounded-md border p-2.5 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-1.5">
                      <span className="font-medium">GitHub enforcement</span>
                      <Badge
                        variant={
                          effectiveEnforcement.error
                            ? "danger"
                            : effectiveEnforcement.enforcement_active
                              ? "secondary"
                              : "warning"
                        }
                      >
                        {effectiveEnforcement.error
                          ? "Check failed"
                          : effectiveEnforcement.enforcement_active
                            ? "Active"
                            : "Not enforced"}
                      </Badge>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {typeof effectiveEnforcement.check_required === "boolean" ? (
                        <Badge variant={effectiveEnforcement.check_required ? "secondary" : "warning"}>
                          check {effectiveEnforcement.check_required ? "required" : "optional"}
                        </Badge>
                      ) : null}
                      {typeof effectiveEnforcement.allows_admin_bypass === "boolean" ? (
                        <Badge variant={effectiveEnforcement.allows_admin_bypass ? "warning" : "outline"}>
                          {effectiveEnforcement.allows_admin_bypass ? "admin bypass allowed" : "admin bypass blocked"}
                        </Badge>
                      ) : null}
                    </div>
                    {clean(effectiveEnforcement.error) ? (
                      <p className="text-destructive">{effectiveEnforcement.error}</p>
                    ) : null}
                    {effectiveEnforcement.missing_requirements?.length ? (
                      <ul className="text-warning list-disc space-y-0.5 pl-4">
                        {effectiveEnforcement.missing_requirements.map((m, i) => (
                          <li key={i}>{m}</li>
                        ))}
                      </ul>
                    ) : null}
                    {effectiveEnforcement.recommended_actions?.length ? (
                      <ul className="text-muted-foreground list-disc space-y-0.5 pl-4">
                        {effectiveEnforcement.recommended_actions.map((a, i) => (
                          <li key={i}>{a}</li>
                        ))}
                      </ul>
                    ) : null}
                  </div>
                )}
              </div>

              <div className="grid gap-2">
                <h3 className="text-sm font-semibold">Coverage</h3>
                {gaps.length > 0 ? (
                  <InlineNotice variant="warning" title="Coverage gaps reported">
                    <ul className="mt-1 list-disc space-y-0.5 pl-4">
                      {gaps.map((g, i) => (
                        <li key={i}>{g}</li>
                      ))}
                    </ul>
                  </InlineNotice>
                ) : wf.coverage_complete === false ? (
                  <InlineNotice variant="warning">Coverage incomplete — no specific gaps listed.</InlineNotice>
                ) : wf.coverage_complete === true ? (
                  <InlineNotice variant="info">Coverage reported complete.</InlineNotice>
                ) : (
                  <InlineNotice variant="warning">Coverage unknown — not reported in workflow payload.</InlineNotice>
                )}
              </div>
            </div>

            {/* Workflow Timeline */}
            <div className="grid gap-2 border-t pt-4">
              <h3 className="text-sm font-semibold">Workflow timeline ({events.length})</h3>
              {events.length === 0 ? (
                <Hint>No workflow ledger events reported.</Hint>
              ) : (
                <ol className="grid gap-1.5 text-xs">
                  {events.map(({ ev, i }) => (
                    <li key={i} className="flex flex-wrap items-baseline gap-2">
                      <Badge variant="outline" className="font-mono">
                        {clean(ev.kind) ?? "event"}
                      </Badge>
                      <span className="text-muted-foreground font-mono text-[11px] tabular-nums">{formatEventTime(ev)}</span>
                      <span className="min-w-0 flex-1">{clean(ev.summary) ?? "No summary reported."}</span>
                    </li>
                  ))}
                </ol>
              )}
            </div>
          </div>
        ) : null}
      </Section>

      <Section
        title="Ask Repo Wiki"
        description="Answers from the backend's indexed module map, overview, and active repo memories (LLM-written when a provider is configured; keyword matches otherwise). Full file contents are not searched."
        footer={
          <ButtonRow className="w-full">
            <AsyncButton onClick={ask} disabled={asking || !repoOk || !question.trim()}>
              <MessageSquareText /> Ask
            </AsyncButton>
          </ButtonRow>
        }
      >
        <Field label="Question">
          <Input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="Where is merge readiness computed?"
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.repeat) {
                e.preventDefault();
                void ask();
              }
            }}
          />
        </Field>
        {answer ? (
          <div className="grid gap-2 text-sm">
            <p className="leading-relaxed whitespace-pre-wrap">{answer.answer}</p>
            {answer.references.length > 0 ? (
              <ul className="text-muted-foreground list-disc space-y-0.5 pl-5 text-xs">
                {answer.references.map((r) => (
                  <li key={r.label + r.detail}>
                    <strong>{r.label}</strong> — {r.detail}
                    {r.badge ? (
                      <Badge variant="outline" className="ml-1.5">
                        {r.badge}
                      </Badge>
                    ) : null}
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
      </Section>
    </Page>
  );
}
