import { describe, expect, it } from "vitest";
import {
  WORK_STATES,
  classifyWorkState,
  createStaleResponseGuard,
  fixVerificationTone,
  formatFindingProvenance,
  gateStatusTone,
  hasWorkflowData,
  inspectTaskNode,
  sandboxOutcomeTone,
  summarizeBudgetCost,
  summarizeFixVerification,
  workStateMeta,
} from "../lib/pr-intelligence-model";
import type { WorkflowTaskGraph } from "../lib/api";
import { canAccess, isAllowedRoute, timeoutFor } from "../../worker/routes";

describe("PrIntelligence honesty rules", () => {
  it("gives success tone ONLY to literal MERGE_READY gate status", () => {
    expect(gateStatusTone("MERGE_READY")).toBe("success");
    for (const nonSuccess of [
      "merge_ready",
      "REVIEW_ONLY",
      "review_only",
      "UNAVAILABLE",
      "unavailable",
      "STALE",
      "stale",
      "HUMAN_REQUIRED",
      "human_required",
      "COMPLETED",
      "PENDING",
      "BLOCKED",
      "NOT_READY",
      "NEEDS_WORK",
      "",
      null,
      undefined,
    ]) {
      expect(gateStatusTone(nonSuccess), `gate status "${String(nonSuccess)}" must not be success`).not.toBe("success");
    }
  });

  it("gives success tone ONLY to verified work state — never completed, review_only, unavailable, stale, or human_required", () => {
    for (const ws of WORK_STATES) {
      const meta = workStateMeta(ws);
      if (ws === "verified") {
        expect(meta.tone).toBe("success");
      } else {
        expect(meta.tone, `work state "${ws}" must not have success tone`).not.toBe("success");
      }
    }

    for (const nonVerified of [
      "completed",
      "review_only",
      "fixed",
      "passed",
      "approved",
      "unavailable",
      "stale",
      "human_required",
      "needs_execution",
      "planned",
      "running",
      "failed",
    ]) {
      const ws = classifyWorkState(nonVerified);
      expect(ws, `"${nonVerified}" must not classify as verified`).not.toBe("verified");
      expect(workStateMeta(ws).tone).not.toBe("success");
    }
  });

  it("sandboxOutcomeTone only marks genuine verified or zero-exit passed runs as success", () => {
    expect(sandboxOutcomeTone("verified", 0)).toBe("success");
    expect(sandboxOutcomeTone("verified")).toBe("success");
    expect(sandboxOutcomeTone("passed", 0)).toBe("success");

    expect(sandboxOutcomeTone("passed", null)).not.toBe("success");
    expect(sandboxOutcomeTone("passed", 1)).toBe("danger");
    expect(sandboxOutcomeTone("verified", 1)).toBe("danger");
    expect(sandboxOutcomeTone("review_only", 0)).not.toBe("success");
    expect(sandboxOutcomeTone("unavailable", null)).toBe("neutral");
    expect(sandboxOutcomeTone("failed", 2)).toBe("danger");
  });

  it("fixVerificationTone only marks verified fixes as success", () => {
    expect(fixVerificationTone("verified")).toBe("success");
    expect(fixVerificationTone("sandbox_verified")).toBe("success");
    expect(fixVerificationTone("fixed")).toBe("info");
    expect(fixVerificationTone("review_only")).toBe("info");
    expect(fixVerificationTone("partial")).toBe("warning");
    expect(fixVerificationTone("needs_execution")).toBe("warning");
    expect(fixVerificationTone("not_fixed")).toBe("danger");
    expect(fixVerificationTone("unverified")).toBe("neutral");
    expect(fixVerificationTone(null)).toBe("neutral");
  });
});

describe("8 canonical work-state classifications", () => {
  it.each([
    ["planned", "planned"],
    ["pending", "planned"],
    ["queued", "planned"],
    ["running", "running"],
    ["in_progress", "running"],
    ["completed", "completed"],
    ["review_only", "completed"],
    ["verified", "verified"],
    ["sandbox_verified", "verified"],
    ["failed", "failed"],
    ["cancelled", "failed"],
    ["unavailable", "unavailable"],
    ["unconfigured", "unavailable"],
    ["", "unavailable"],
    ["stale", "stale"],
    ["outdated", "stale"],
    ["human_required", "human_required"],
    ["needs_execution", "human_required"],
    ["blocked", "human_required"],
  ] as const)("maps %j -> %s", (raw, expected) => {
    expect(classifyWorkState(raw)).toBe(expected);
  });

  it("exposes metadata for every one of the 8 states", () => {
    expect(WORK_STATES).toHaveLength(8);
    for (const s of WORK_STATES) {
      const meta = workStateMeta(s);
      expect(meta.state).toBe(s);
      expect(meta.label.length).toBeGreaterThan(0);
      expect(meta.description.length).toBeGreaterThan(0);
    }
  });
});

describe("inspectTaskNode", () => {
  const graph: WorkflowTaskGraph = {
    task_id: "task-42",
    nodes: [
      {
        subtask_id: "collect",
        stage: "intake",
        assigned_agent: "external_collector",
        mission: "Collect external reviewer threads",
        status: "completed",
        dependencies: [],
        attempt_count: 1,
      },
      {
        subtask_id: "validate",
        stage: "validation",
        assigned_agent: "security_reviewer",
        mission: "Validate high-severity findings",
        status: "running",
        dependencies: ["collect", "missing_upstream"],
        attempt_count: 2,
        evidence_refs: ["src/auth.ts:44"],
      },
      {
        subtask_id: "verify_sandbox",
        stage: "verification",
        assigned_agent: "sandbox_verifier",
        mission: "Run test suite in isolated sandbox",
        status: "planned",
        dependencies: ["validate"],
      },
    ],
  };

  it("resolves dependencies, missing upstream deps, and downstream dependents", () => {
    const res = inspectTaskNode(graph, "validate");
    expect(res).not.toBeNull();
    expect(res!.workState).toBe("running");
    expect(res!.node.assigned_agent).toBe("security_reviewer");
    expect(res!.dependencies).toEqual([
      { subtask_id: "collect", found: true, status: "completed", workState: "completed" },
      { subtask_id: "missing_upstream", found: false, status: "unavailable", workState: "unavailable" },
    ]);
    expect(res!.dependents).toEqual([
      { subtask_id: "verify_sandbox", status: "planned", workState: "planned" },
    ]);
  });

  it("returns null for unknown subtask ID or missing graph", () => {
    expect(inspectTaskNode(graph, "does-not-exist")).toBeNull();
    expect(inspectTaskNode(null, "collect")).toBeNull();
  });
});

describe("formatFindingProvenance", () => {
  it("deduplicates multi-reviewer providers case-insensitively and retains source URLs", () => {
    const out = formatFindingProvenance({
      source_provider: "coderabbit",
      provenance: [
        { provider: "CodeRabbit", source_url: "https://github.com/o/r/pull/1#discussion_r1" },
        { provider: "copilot", source_url: null },
        { provider: "Copilot", source_url: "https://github.com/o/r/pull/1#discussion_r2" },
        { provider: "  ", source_url: null },
      ],
    });
    expect(out).toEqual([
      { provider: "CodeRabbit", sourceUrl: "https://github.com/o/r/pull/1#discussion_r1" },
      { provider: "copilot", sourceUrl: "https://github.com/o/r/pull/1#discussion_r2" },
    ]);
  });

  it("falls back to source_provider when provenance array is absent", () => {
    expect(formatFindingProvenance({ source_provider: "helios-security" })).toEqual([
      { provider: "helios-security", sourceUrl: null },
    ]);
  });
});

describe("summarizeBudgetCost", () => {
  it("emits an explicit incomplete-cost notice when unknown_cost_calls > 0", () => {
    const summary = summarizeBudgetCost({
      mode: "PRECISE",
      llm_calls: 7,
      input_tokens: 14_000,
      output_tokens: 2_500,
      known_cost_usd: 0.042,
      unknown_cost_calls: 2,
      cost_complete: false,
      github_api_requests: 19,
      sandbox_seconds: 12.4,
      remaining: "$0.95",
    });
    expect(summary.costComplete).toBe(false);
    expect(summary.unknownCostCalls).toBe(2);
    expect(summary.totalTokens).toBe(16_500);
    expect(summary.incompleteCostNotice).toContain("2 LLM calls");
    expect(summary.incompleteCostNotice).toContain("unknown model pricing");
  });

  it("reports complete cost with no warning when all calls are priced", () => {
    const summary = summarizeBudgetCost({
      mode: "BALANCED",
      llm_calls: 3,
      input_tokens: 4_000,
      output_tokens: 800,
      known_cost_usd: 0.015,
      unknown_cost_calls: 0,
      cost_complete: true,
    });
    expect(summary.costComplete).toBe(true);
    expect(summary.incompleteCostNotice).toBeNull();
    expect(summary.totalTokens).toBe(4_800);
  });
});

describe("createStaleResponseGuard", () => {
  it("discards out-of-order responses when switching PRs and aborts superseded requests", async () => {
    const guard = createStaleResponseGuard();
    const committed: string[] = [];

    let resolvePr1!: (val: string) => void;
    const pr1Promise = new Promise<string>((r) => {
      resolvePr1 = r;
    });
    let resolvePr2!: (val: string) => void;
    const pr2Promise = new Promise<string>((r) => {
      resolvePr2 = r;
    });

    const req1 = guard.begin("acme/api#1");
    const task1 = pr1Promise.then((val) => {
      if (guard.isCurrent(req1.token)) committed.push(val);
    });

    // User switches to PR #2 while PR #1 is still in flight
    const req2 = guard.begin("acme/api#2");
    expect(req1.signal.aborted).toBe(true);
    expect(req2.signal.aborted).toBe(false);

    const task2 = pr2Promise.then((val) => {
      if (guard.isCurrent(req2.token)) committed.push(val);
    });

    // PR #2 finishes first, then stale PR #1 resolves later
    resolvePr2("workflow-pr-2");
    await task2;
    resolvePr1("workflow-pr-1-stale");
    await task1;

    expect(committed).toEqual(["workflow-pr-2"]);

    // Invalidation aborts active request and rejects late responses
    guard.invalidate();
    expect(req2.signal.aborted).toBe(true);
    expect(guard.isCurrent(req2.token)).toBe(false);
  });
});

describe("hasWorkflowData", () => {
  it("returns false for empty object and true when new Helios fields are populated", () => {
    expect(hasWorkflowData({})).toBe(false);
    expect(hasWorkflowData({ sandbox_verification: { available: false } })).toBe(true);
    expect(hasWorkflowData({ task_graph: { task_id: "t1", nodes: [{ subtask_id: "n1", assigned_agent: "a", status: "planned", dependencies: [] }] } })).toBe(true);
    expect(hasWorkflowData({ ci_repair: { failure_class: "lint" } })).toBe(true);
    expect(hasWorkflowData({ enforcement: { checked: true, enforcement_active: false } })).toBe(true);
  });
});

describe("Worker proxy routes for Helios workflow & operator endpoints", () => {
  it.each([
    ["POST", "/repos/octo/api/pulls/12/workflow/reconcile"],
    ["POST", "/repos/octo/api/pulls/12/workflow/retry"],
    ["POST", "/repos/octo/api/pulls/12/workflow/cancel"],
    ["POST", "/repos/octo/api/pulls/12/workflow/verify"],
    ["POST", "/repos/octo/api/pulls/12/workflow/budget"],
    ["GET", "/repos/octo/api/merge-gate/enforcement"],
    ["POST", "/sandboxes/smoke-test"],
    ["GET", "/workflow/reputation"],
    ["GET", "/workflow/learning"],
    ["POST", "/workflow/learning/learn_42/approve"],
    ["POST", "/workflow/learning/learn_42/rollback"],
    ["GET", "/tenancy/installations"],
    ["POST", "/tenancy/installations/bind"],
    ["POST", "/tenancy/migrate-legacy"],
  ])("allows %s %s", (method, path) => {
    expect(isAllowedRoute(method, path)).toBe(true);
  });

  it("still blocks raw POST /repos/octo/api/pulls/12/workflow", () => {
    expect(isAllowedRoute("POST", "/repos/octo/api/pulls/12/workflow")).toBe(false);
  });

  it("enforces role permissions on new operator and admin routes", () => {
    expect(canAccess("viewer", "POST", "/repos/octo/api/pulls/12/workflow/reconcile")).toBe(false);
    expect(canAccess("member", "POST", "/repos/octo/api/pulls/12/workflow/reconcile")).toBe(true);
    expect(canAccess("member", "POST", "/repos/octo/api/pulls/12/workflow/budget")).toBe(true);
    expect(canAccess("member", "POST", "/sandboxes/smoke-test")).toBe(false);
    expect(canAccess("member", "POST", "/workflow/learning/learn_1/approve")).toBe(false);
    expect(canAccess("member", "POST", "/workflow/learning/learn_1/rollback")).toBe(false);
    expect(canAccess("member", "POST", "/tenancy/installations/bind")).toBe(false);
    expect(canAccess("member", "POST", "/tenancy/migrate-legacy")).toBe(false);
    expect(canAccess("admin", "POST", "/sandboxes/smoke-test")).toBe(true);
    expect(canAccess("admin", "POST", "/workflow/learning/learn_1/approve")).toBe(true);
    expect(timeoutFor("/repos/octo/api/pulls/12/workflow/verify")).toBe(120_000);
    expect(timeoutFor("/sandboxes/smoke-test")).toBe(120_000);
  });
});

describe("PR #58 review model regressions", () => {
  it("classifies dead_letter subtasks as failed", () => {
    expect(classifyWorkState("dead_letter")).toBe("failed");
    expect(classifyWorkState("deadletter")).toBe("failed");
  });

  it("never reports failed or smoke-only sandbox probes as green success", () => {
    expect(sandboxOutcomeTone("passed", 0, { ok: false, cleanedUp: false })).toBe("danger");
    expect(sandboxOutcomeTone("passed", 0, { ok: true, cleanedUp: false })).toBe("danger");
    expect(sandboxOutcomeTone("passed", 0, { ok: true, cleanedUp: true, smokeOnly: true })).toBe("info");
    expect(sandboxOutcomeTone("passed", 0, { ok: true, cleanedUp: true, smokeOnly: false })).toBe("success");
  });

  it("summarizes per-file fix verification records honestly", () => {
    const partial = summarizeFixVerification({
      id: "fix-1",
      status: "completed",
      iterations: 2,
      verification: [
        { file: "a.py", verdict: "verified", confidence: 0.9, objections: [], attempts: 1 },
        { file: "b.py", verdict: "partial", confidence: 0.4, objections: ["breaks edge case"], attempts: 2 },
      ],
    });
    expect(partial.overallVerdict).toBe("partial");
    expect(partial.iterations).toBe(2);
    expect(partial.files).toHaveLength(2);
    expect(partial.files[1]?.objections).toEqual(["breaks edge case"]);

    const legacy = summarizeFixVerification({
      id: "fix-2",
      status: "completed",
      verification_verdict: "verified",
      verification_objections: ["minor note"],
    });
    expect(legacy.overallVerdict).toBe("verified");
    expect(legacy.legacyObjections).toEqual(["minor note"]);

    const empty = summarizeFixVerification({ id: "fix-3", status: "completed" });
    expect(empty.overallVerdict).toBeNull();
  });
});
