import { describe, expect, it, vi } from "vitest";
import {
  isAlreadyPresent,
  linesFromFileContent,
  newFileLinesFromAnnotatedDiff,
  partitionNoOpFindings,
} from "../src/review/grounding";
import { evaluateMergeGate } from "../src/review/merge-gate";
import { renderFileContext, verifyFindingsAdversarially } from "../src/review/verifier";
import { annotateDiffWithLineNumbers } from "../src/robin/diff-annotate";
import { ReviewParser, type StructuredReview } from "../src/robin/review-parser";

/**
 * Regression fixtures for the false positives PR Guardian posted on KB01111/helios#55
 * ("Configure Code workspace from Quick Access"). The maintainer rejected 4 of 6 comments because the
 * code, or the PR description, already answered them.
 */

const TILER_RS = [
  "/// Opens the Code workspace.",
  "pub fn open_code_workspace(&mut self, display: DisplayId) -> Result<(), TileError> {",
  "    let roles = self.code_roles();",
  "    // Windows of every role's app are gathered first, including those on other displays.",
  "    let windows = self.gather_roles(&roles, display);",
  "    let plan = self.plan_tiles(&roles, &windows, display);",
  "    self.apply_plan(plan)",
  "}",
  "",
  "/// Shows the roles as one line of text.",
  "pub fn roles_text(roles: &[Role]) -> String {",
  "    roles.iter().map(|r| r.label()).collect::<Vec<_>>().join(\", \")",
  "}",
  "",
  "const APP_LIST_LIMIT: usize = 60; // only limits the list before you type; the saved app is always listed",
].join("\n");

const SETTINGS_RS = [
  "pub fn save_workspace(&mut self, next: Settings) {",
  "    let previous = std::mem::replace(&mut self.settings, next);",
  "    if let Err(err) = self.persist() {",
  "        self.settings = previous; // rolled back before the event below",
  "        self.save_error = Some(err.to_string());",
  "    }",
  "    self.emit(Event::SettingsRefreshed); // the top bar shows \"Could not save\" from this event",
  "}",
].join("\n");

const FILES: Record<string, string> = {
  "native/shell/src/tiler.rs": TILER_RS,
  "native/shell/src/store.rs": SETTINGS_RS,
};

const DIFF = [
  "diff --git a/native/shell/src/tiler.rs b/native/shell/src/tiler.rs",
  "--- a/native/shell/src/tiler.rs",
  "+++ b/native/shell/src/tiler.rs",
  "@@ -0,0 +1,15 @@",
  ...TILER_RS.split("\n").map((l) => `+${l}`),
].join("\n");
const ANNOTATED = annotateDiffWithLineNumbers(DIFF);

const PR = {
  title: "Configure Code workspace from Quick Access",
  body:
    "Choose the Code workspace's editor, browser and AI app from Helios Desktop. This uses only the existing " +
    "`codeEditor` / `codeBrowser` / `codeAi` fields. There is no new tiler or workspace engine.",
};

const loadFile = async (path: string) => FILES[path] ?? null;

function finding(overrides: Record<string, unknown>) {
  return {
    file: "native/shell/src/tiler.rs",
    line: 5,
    category: "correctness",
    confidence: "high",
    evidenceLevel: "STATICALLY_VERIFIED",
    evidence: "plan_tiles is called before gather_roles",
    mergeBlocking: true,
    description: "x",
    recommendation: "y",
    ...overrides,
  };
}

function review(sections: Partial<Record<"high" | "medium" | "low" | "suggestions", unknown[]>>): StructuredReview {
  return ReviewParser.parse(JSON.stringify({ summary: "s", high: [], medium: [], low: [], suggestions: [], ...sections }));
}

describe("grounding: suggested change already in the file", () => {
  const lines = linesFromFileContent(TILER_RS);

  it("recognises code that is already present, ignoring whitespace and blank lines", () => {
    const suggestion =
      "let windows = self.gather_roles(&roles, display);\n\n   let plan = self.plan_tiles(&roles, &windows, display);";
    expect(isAlreadyPresent(suggestion, lines, 5)).toBe(true);
  });

  it("does not match different code", () => {
    expect(isAlreadyPresent("let plan = self.plan_tiles(&roles, &[], display);", lines, 5)).toBe(false);
    expect(isAlreadyPresent("let plan = self.plan_tiles(&roles, &windows, display);\nself.log(plan);", lines, 5)).toBe(false);
  });

  it("ignores replacements too short to be meaningful", () => {
    expect(isAlreadyPresent("}", lines, 8)).toBe(false);
    expect(isAlreadyPresent("", lines, 8)).toBe(false);
  });

  it("only counts matches near the finding", () => {
    const far = Array.from({ length: 200 }, (_, i) => `// filler line ${i}`);
    far[190] = "let value = compute_the_thing(argument_one, argument_two);";
    const view = linesFromFileContent(far.join("\n"));
    expect(isAlreadyPresent("let value = compute_the_thing(argument_one, argument_two);", view, 5)).toBe(false);
    expect(isAlreadyPresent("let value = compute_the_thing(argument_one, argument_two);", view, 188)).toBe(true);
  });

  it("reads new-file lines back out of the annotated diff", () => {
    const byFile = newFileLinesFromAnnotatedDiff(ANNOTATED);
    const tiler = byFile.get("native/shell/src/tiler.rs");
    expect(tiler?.get(5)).toBe("    let windows = self.gather_roles(&roles, display);");
    expect(tiler?.get(6)).toBe("    let plan = self.plan_tiles(&roles, &windows, display);");
  });

  it("splits no-op findings from real ones", () => {
    const parsed = review({
      high: [
        finding({
          suggestion: "    let windows = self.gather_roles(&roles, display);\n    let plan = self.plan_tiles(&roles, &windows, display);",
          startLine: 5,
          line: 6,
        }),
        finding({ description: "different", suggestion: "    let plan = self.plan_tiles_v2(&roles, display);" }),
      ],
    });
    const { kept, noOps } = partitionNoOpFindings(parsed.high, () => lines);
    expect(noOps).toHaveLength(1);
    expect(noOps[0].reason).toMatch(/identical to code already at/);
    expect(kept).toHaveLength(1);
    expect(kept[0].description).toBe("different");
  });
});

describe("verifier on the PR #55 false positives", () => {
  it("drops the 'tile plan before gather' HIGH without spending a model call, because the suggested fix is the existing code", async () => {
    const parsed = review({
      high: [
        finding({
          description: "The tile plan is computed before windows are gathered from other displays.",
          suggestion:
            "    let windows = self.gather_roles(&roles, display);\n    let plan = self.plan_tiles(&roles, &windows, display);",
          startLine: 5,
          line: 6,
        }),
      ],
    });
    const llm = { chatCompletion: vi.fn() };

    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });
    expect(llm.chatCompletion).not.toHaveBeenCalled();
    expect(result.review.high).toHaveLength(0);
    expect(result.pruned[0].verdict).toBe("NO_OP");
    expect(evaluateMergeGate(result.review, true).verdict).toBe("PASS");
  });

  it("shows the verifier the real file and the PR scope, and drops what it refutes", async () => {
    const parsed = review({
      high: [
        finding({
          file: "native/shell/src/tiler.rs",
          description: "The tile plan is computed before windows are gathered.",
          evidence: "plan_tiles runs before gather_roles",
        }),
      ],
      medium: [
        finding({
          file: "native/shell/src/store.rs",
          line: 4,
          mergeBlocking: false,
          description: "A failed save still sends a refresh event.",
          evidence: "emit(SettingsRefreshed) after a failed persist",
        }),
      ],
      low: [
        finding({
          file: "native/shell/src/tiler.rs",
          line: 15,
          description: "Let users change the 45-second wait for slow apps with a new setting.",
          evidence: "const WAIT",
        }),
      ],
      suggestions: [
        finding({
          file: "native/shell/src/tiler.rs",
          line: 11,
          description: "roles_text has no doc comment.",
          evidence: "pub fn roles_text",
        }),
      ],
    });

    const llm = {
      chatCompletion: vi.fn().mockResolvedValue({
        content: JSON.stringify({
          verdicts: [
            { id: 0, verdict: "REFUTED", reason: "tiler.rs:5 gathers before tiler.rs:6 plans." },
            { id: 1, verdict: "REFUTED", reason: "store.rs:4 restores settings before the event at store.rs:7." },
            { id: 2, verdict: "REFUTED", reason: "A new setting is outside the PR's stated scope." },
            { id: 3, verdict: "REFUTED", reason: "tiler.rs:10 already documents roles_text." },
          ],
        }),
      }),
    };

    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });

    // Everything was refuted, so nothing is posted and the gate passes.
    expect(result.prunedCount).toBe(4);
    expect(result.review.high).toHaveLength(0);
    expect(result.review.medium).toHaveLength(0);
    expect(result.review.low).toHaveLength(0);
    expect(result.review.suggestions).toHaveLength(0);
    expect(evaluateMergeGate(result.review, true).verdict).toBe("PASS");

    // The verifier is judged against the real files (not only diff hunks) and told the PR scope.
    const [system, payload] = llm.chatCompletion.mock.calls[0] as [string, string];
    expect(system).toMatch(/identical/i);
    expect(system).toMatch(/beyond what the PR description says/i);
    expect(payload).toContain("full file at PR head");
    expect(payload).toContain("self.settings = previous; // rolled back before the event below");
    expect(payload).toContain("/// Shows the roles as one line of text.");
    expect(payload).toContain("uses only the existing");
  });

  it("treats a finding the verifier gave no verdict for as UNVERIFIABLE and drops it", async () => {
    const parsed = review({ high: [finding({ description: "a" }), finding({ description: "b", line: 7 })] });
    const llm = {
      chatCompletion: vi.fn().mockResolvedValue({
        content: JSON.stringify({ verdicts: [{ id: 0, verdict: "CONFIRMED", reason: "tiler.rs:5 shows it." }] }),
      }),
    };
    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });
    expect(result.review.high.map((f) => f.description)).toEqual(["a"]);
    expect(result.pruned[0]).toMatchObject({ verdict: "UNVERIFIABLE" });
  });

  it("keeps findings unverified (and unable to block) when the verifier call fails", async () => {
    const parsed = review({ high: [finding({ description: "a" })] });
    const llm = { chatCompletion: vi.fn().mockRejectedValue(new Error("HTTP 429")) };
    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });

    expect(result.verifierAvailable).toBe(false);
    expect(result.unverifiedCount).toBe(1);
    expect(result.review.high).toHaveLength(1);
    expect(result.review.high[0].verified).toBe(false);
    const gate = evaluateMergeGate(result.review, true);
    expect(gate.verdict).toBe("REVIEW");
    expect(gate.githubReviewEvent).toBe("COMMENT");
  });

  it("keeps findings unverified when the verifier answers with something unparseable", async () => {
    const parsed = review({ high: [finding({ description: "a" })] });
    const llm = { chatCompletion: vi.fn().mockResolvedValue({ content: "I think they are all fine." }) };
    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });
    expect(result.verifierAvailable).toBe(false);
    expect(result.review.high[0].verified).toBe(false);
  });

  it("falls back to the diff, and says so, when the head file cannot be loaded", async () => {
    const parsed = review({ high: [finding({ description: "a" })] });
    const llm = {
      chatCompletion: vi.fn().mockResolvedValue({ content: JSON.stringify({ verdicts: [{ id: 0, verdict: "UNVERIFIABLE", reason: "no file" }] }) }),
    };
    const failing = async () => {
      throw new Error("HTTP 404");
    };
    await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile: failing });
    const payload = llm.chatCompletion.mock.calls[0][1] as string;
    expect(payload).toContain("the full file is NOT available");
    expect(payload).toContain("gather_roles");
  });

  it("honours a verifier downgrade of mergeBlocking", async () => {
    const parsed = review({ high: [finding({ description: "a" })] });
    const llm = {
      chatCompletion: vi.fn().mockResolvedValue({
        content: JSON.stringify({ verdicts: [{ id: 0, verdict: "CONFIRMED", mergeBlocking: false, reason: "tiler.rs:5 is real but minor." }] }),
      }),
    };
    const result = await verifyFindingsAdversarially(llm, parsed, ANNOTATED, { pr: PR, loadFile });
    expect(result.review.high[0].mergeBlocking).toBe(false);
    expect(evaluateMergeGate(result.review, true).verdict).toBe("REVIEW");
  });

  it("audits findings in batches with batch-local ids", async () => {
    const many = Array.from({ length: 7 }, (_, i) => finding({ description: `finding ${i}`, line: 5 + (i % 3) }));
    const llm = {
      chatCompletion: vi.fn().mockImplementation(async (_system: string, payload: string) => {
        const ids = [...payload.matchAll(/"id": (\d+)/g)].map((m) => Number(m[1]));
        return { content: JSON.stringify({ verdicts: ids.map((id) => ({ id, verdict: "CONFIRMED", reason: "ok" })) }) };
      }),
    };
    const result = await verifyFindingsAdversarially(llm, review({ high: many }), ANNOTATED, { pr: PR, loadFile, batchSize: 3 });
    expect(llm.chatCompletion).toHaveBeenCalledTimes(3);
    expect(result.review.high).toHaveLength(7);
    expect(result.review.high.every((f) => f.verified === true)).toBe(true);
  });
});

describe("renderFileContext", () => {
  it("renders the whole file when it fits and windows when it does not", () => {
    const small = renderFileContext("a.rs", "one\ntwo", [1], 1_000);
    expect(small).toContain("full file at PR head");
    expect(small).toContain("    2| two");

    const big = Array.from({ length: 2_000 }, (_, i) => `line ${i + 1}`).join("\n");
    const windowed = renderFileContext("big.rs", big, [100, 1_500], 5_000);
    expect(windowed).toContain("windows of the file at PR head");
    expect(windowed).toContain("  100| line 100");
    expect(windowed).toContain(" 1500| line 1500");
    expect(windowed).not.toContain("  800| line 800");
  });
});
