import { describe, expect, it } from "vitest";
import type { VisualCheckpointEvidence } from "../lib/api";
import {
  COMPARE_MODES,
  FILTER_ALL,
  classificationTone,
  filterVisualCheckpoints,
  formatPixelDelta,
  formatPixelPercent,
  humanizeLabel,
  visualStatusTone,
} from "../lib/visual-changes-model";

const sampleCp = (overrides: Partial<VisualCheckpointEvidence> = {}): VisualCheckpointEvidence => ({
  evidence_id: "ev-1",
  scenario_id: "web:home",
  checkpoint_id: "home-initial",
  app_id: "web",
  route: "/",
  viewport: "desktop",
  width: 1440,
  height: 900,
  theme: "light",
  browser: "chromium",
  runtime_surface: "browser_web",
  changed_pixels: 120,
  total_pixels: 10000,
  changed_ratio: 0.012,
  changed_percent: 1.2,
  diff_threshold: 0.1,
  dimensions_match: true,
  classification: "EXPECTED_VISUAL_CHANGE",
  classification_reason: "Intentional change",
  masks_applied: [],
  assertions: [],
  browser_errors: [],
  baseline_sha: "a".repeat(40),
  candidate_sha: "b".repeat(40),
  comparison_strategy: "target_branch",
  fixture_version: "fixtures-v1",
  capture_plan_version: "v1",
  provider: "local",
  runner_version: "helios-visual-1.0.0",
  baseline_cache_hit: false,
  captured_at: "2026-12-14T00:00:00Z",
  ...overrides,
});

describe("visual-changes model helpers", () => {
  it("exposes all 5 required interactive comparison modes", () => {
    expect(COMPARE_MODES.map((m) => m.value)).toEqual([
      "side-by-side",
      "slider",
      "diff",
      "heatmap",
      "overlay",
    ]);
  });

  it("maps visual verification statuses to honest tones", () => {
    expect(visualStatusTone("PASSED")).toBe("success");
    expect(visualStatusTone("PASSED_WITH_CHANGES")).toBe("success");
    expect(visualStatusTone("FAILED")).toBe("danger");
    expect(visualStatusTone("APPROVAL_REQUIRED")).toBe("warning");
    expect(visualStatusTone("INCOMPLETE")).toBe("warning");
    expect(visualStatusTone("STALE")).toBe("warning");
    expect(visualStatusTone("PENDING")).toBe("info");
    expect(visualStatusTone("NOT_APPLICABLE")).toBe("neutral");
  });

  it("distinguishes expected visual changes from unexpected regressions", () => {
    expect(classificationTone("EXPECTED_VISUAL_CHANGE")).toBe("info");
    expect(classificationTone("NEWLY_INTRODUCED_UI")).toBe("info");
    expect(classificationTone("UNEXPECTED_VISUAL_CHANGE")).toBe("danger");
    expect(classificationTone("BASELINE_UNAVAILABLE")).toBe("warning");
    expect(classificationTone("INCOMPARABLE")).toBe("warning");
    expect(classificationTone("UNCHANGED")).toBe("neutral");
  });

  it("filters checkpoints by route, viewport, theme, scenario, and changed-only without colliding with route 'all'", () => {
    const items = [
      sampleCp({ evidence_id: "1", route: "/", viewport: "desktop", theme: "light", classification: "UNCHANGED" }),
      sampleCp({ evidence_id: "2", route: "/memory", viewport: "mobile", theme: "dark", scenario_id: "web:memory", classification: "EXPECTED_VISUAL_CHANGE" }),
      sampleCp({ evidence_id: "3", route: "/memory", viewport: "desktop", theme: "dark", scenario_id: "web:memory", classification: "UNEXPECTED_VISUAL_CHANGE" }),
      sampleCp({ evidence_id: "4", route: "all", viewport: "desktop", theme: "light", scenario_id: "web:all", classification: "EXPECTED_VISUAL_CHANGE" }),
    ];
    expect(
      filterVisualCheckpoints(items, { route: FILTER_ALL, viewport: FILTER_ALL, theme: FILTER_ALL, scenario: FILTER_ALL, changedOnly: true }).map((c) => c.evidence_id),
    ).toEqual(["2", "3", "4"]);
    expect(
      filterVisualCheckpoints(items, { route: "all", viewport: FILTER_ALL, theme: FILTER_ALL, scenario: FILTER_ALL, changedOnly: false }).map((c) => c.evidence_id),
    ).toEqual(["4"]);
    expect(
      filterVisualCheckpoints(items, { route: "/memory", viewport: "mobile", theme: "dark", scenario: "web:memory", changedOnly: false }).map((c) => c.evidence_id),
    ).toEqual(["2"]);
    expect(formatPixelDelta({ changed_percent: null, changed_pixels: null })).toBe("Unavailable");
    expect(formatPixelPercent(null)).toBe("N/A");
  });

  it("humanizes snake-case visual enums cleanly", () => {
    expect(humanizeLabel("EXPECTED_VISUAL_CHANGE")).toBe("Expected visual change");
    expect(humanizeLabel("APPROVAL_REQUIRED")).toBe("Approval required");
  });
});
