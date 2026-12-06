import { describe, expect, it, vi } from "vitest";
import type { Api, Run } from "./api";
import { describeRun, trackReviewRun } from "./review-tracker";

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
    vi.useRealTimers();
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
    vi.useRealTimers();
  });
});
