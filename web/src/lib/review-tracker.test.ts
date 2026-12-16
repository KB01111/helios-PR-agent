import { afterEach, describe, expect, it, vi } from "vitest";
import type { Api, Run } from "./api";
import { activeReviewLabels, describeRun, isRunActive, summarizePipeline, trackReviewRun } from "./review-tracker";
const run = (over: Partial<Run>): Run => ({
  run_id: "rev-1", agent_id: "a", repo: "o/r", pr_number: 3, sha: "", action: "manual", status: "completed", created_at: "", ...over,
});

describe("describeRun", () => {
  it("reports findings", () => {
    expect(describeRun(run({ findings_count: 2 }), "o/r#3").text).toBe("Review of o/r#3 finished — 2 new findings");
    expect(describeRun(run({ findings_count: 0 }), "o/r#3").text).toContain("no new issues");
  });
  it("surfaces the failure reason", () => {
    const out = describeRun(run({ status: "failed", logs: ["router: x", "review_only: OPENROUTER_API_KEY missing — cannot call LLM."] }), "o/r#3");
    expect(out.tone).toBe("error");
    expect(out.text).toContain("OPENROUTER_API_KEY missing");
  });
});

describe("trackReviewRun", () => {
  afterEach(() => vi.useRealTimers());

  it("stops at the deadline even if a request is pending and ignores its late result", async () => {
    vi.useFakeTimers();
    let resolveRun!: (value: Run) => void;
    const pending = new Promise<Run>((resolve) => { resolveRun = resolve; });
    const api = { run: vi.fn(() => pending) } as unknown as Api;
    const toast = vi.fn();
    const settled = vi.fn();

    trackReviewRun(api, "rev-pending", "o/r#3", toast, settled);
    await vi.advanceTimersByTimeAsync(20 * 60 * 1000 - 1);
    expect(api.run).toHaveBeenCalledTimes(1);
    expect(toast).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(1);
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("Still waiting"), "error");
    expect(settled).toHaveBeenCalledTimes(1);

    resolveRun(run({ findings_count: 1 }));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(api.run).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledTimes(1);
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("offers to retry unpublished findings and tracks the new run", async () => {
    vi.useFakeTimers();
    const api = {
      run: vi.fn(async (id: string) => id === "rev-unpublished"
        ? run({ status: "completed_no_comment", findings_count: 2 })
        : run({ status: "completed_no_comment", findings_count: 0 })),
      review: vi.fn(async () => ({ run_id: "rev-retried" })),
    } as unknown as Api;
    const toast = vi.fn();
    trackReviewRun(api, "rev-unpublished", "o/r#3", toast, undefined, true);
    await vi.advanceTimersByTimeAsync(2000);
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("could not publish"), "error", expect.objectContaining({ label: "Retry review" }));

    await toast.mock.calls[0][2].run();
    expect(api.review).toHaveBeenCalledWith("o/r", 3, true);
    await vi.advanceTimersByTimeAsync(2000);
    expect(api.run).toHaveBeenLastCalledWith("rev-retried");
    expect(toast).toHaveBeenLastCalledWith(expect.stringContaining("no new issues"), "success");
  });

  it("keeps polling through fetch errors and announces the give-up", async () => {
    vi.useFakeTimers();
    const api = { run: vi.fn(async () => { throw new Error("down"); }) } as unknown as Api;
    const toast = vi.fn();
    const settled = vi.fn();
    trackReviewRun(api, "rev-err", "o/r#9", toast, settled);
    await vi.advanceTimersByTimeAsync(21 * 60 * 1000);
    expect((api.run as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(8);
    expect(toast).toHaveBeenCalledTimes(1);
    expect(settled).toHaveBeenCalledTimes(1);
  });

  it("polls until the run settles, then toasts once and refreshes", async () => {
    vi.useFakeTimers();
    const statuses = ["queued", "running", "completed"];
    const api = { run: vi.fn(async () => run({ status: statuses.shift() ?? "completed", findings_count: 1 })) } as unknown as Api;
    const toast = vi.fn();
    const settled = vi.fn();
    trackReviewRun(api, "rev-1", "o/r#3", toast, settled);
    trackReviewRun(api, "rev-1", "o/r#3", toast, settled); // duplicate watch is ignored
    await vi.advanceTimersByTimeAsync(30_000);
    expect(api.run).toHaveBeenCalledTimes(3);
    expect(toast).toHaveBeenCalledTimes(1);
    expect(settled).toHaveBeenCalledTimes(1);
  });
});

describe("active review labels", () => {
  afterEach(() => vi.useRealTimers());

  it("exposes the label while a review is watched and drops it when it settles", async () => {
    vi.useFakeTimers();
    let finish!: (value: Run) => void;
    const api = { run: vi.fn(() => new Promise<Run>((resolve) => { finish = resolve; })) } as unknown as Api;
    trackReviewRun(api, "rev-active", "o/r#12", vi.fn(), vi.fn());
    expect(activeReviewLabels()).toEqual(["o/r#12"]);
    await vi.advanceTimersByTimeAsync(2000);
    finish(run({ status: "completed", findings_count: 0 }));
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(2000);
    expect(activeReviewLabels()).toEqual([]);
  });
});

describe("isRunActive", () => {
  it("is true for queued, approved, and running, and false for terminal statuses", () => {
    expect(isRunActive("queued")).toBe(true);
    expect(isRunActive("approved")).toBe(true);
    expect(isRunActive("APPROVED")).toBe(true);
    expect(isRunActive("RUNNING")).toBe(true);
    expect(isRunActive("completed")).toBe(false);
    expect(isRunActive("completed_no_comment")).toBe(false);
    expect(isRunActive("failed")).toBe(false);
    expect(isRunActive(null)).toBe(false);
    expect(isRunActive(undefined)).toBe(false);
  });

  it("keeps polling through approved -> running -> completed", async () => {
    vi.useFakeTimers();
    const statuses = ["approved", "running", "completed"];
    const api = { run: vi.fn(async () => run({ status: statuses.shift() ?? "completed", findings_count: 0 })) } as unknown as Api;
    const toast = vi.fn();
    const settled = vi.fn();
    trackReviewRun(api, "rev-approved", "o/r#4", toast, settled);
    await vi.advanceTimersByTimeAsync(30_000);
    expect(api.run).toHaveBeenCalledTimes(3);
    expect(toast).toHaveBeenCalledTimes(1);
    expect(settled).toHaveBeenCalledTimes(1);
    vi.useRealTimers();
  });
});

describe("summarizePipeline", () => {
  it("counts every status and ignores absent payloads", () => {
    expect(summarizePipeline(null)).toEqual({ done: 0, total: 0, running: 0, failed: 0, degraded: 0, skipped: 0, pending: 0 });
    expect(summarizePipeline({ stages: [] })).toMatchObject({ total: 0, done: 0 });

    const summary = summarizePipeline({
      stages: [
        { id: "diff", label: "Diff & context", status: "done" },
        { id: "walkthrough", label: "Walkthrough", status: "degraded" },
        { id: "findings:1", label: "Findings batch 1", status: "done" },
        { id: "specialists:security_reviewer", label: "Security pass", status: "failed" },
        { id: "pre_merge_checks", label: "Pre-merge checks", status: "skipped" },
        { id: "publish", label: "Publish to GitHub", status: "running" },
      ],
    });
    expect(summary).toEqual({ done: 2, total: 6, running: 1, failed: 1, degraded: 1, skipped: 1, pending: 0 });
  });

  it("treats an unknown or missing status as pending rather than done", () => {
    const summary = summarizePipeline({
      stages: [
        { id: "diff", label: "Diff", status: "weird" },
        { id: "publish", label: "Publish" } as never,
      ],
    });
    expect(summary.done).toBe(0);
    expect(summary.total).toBe(2);
    expect(summary.pending).toBe(2);
  });
});
