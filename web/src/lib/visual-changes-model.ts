/** Pure view-model helpers for the Helios Visual Changes dashboard (Node/Vitest safe). */
import type { VisualCheckpointEvidence } from "./api";

export type VisualTone = "neutral" | "accent" | "success" | "warning" | "danger" | "info";
export type CompareMode = "side-by-side" | "slider" | "diff" | "heatmap" | "overlay";

export const COMPARE_MODES: { value: CompareMode; label: string }[] = [
  { value: "side-by-side", label: "Side by side" },
  { value: "slider", label: "Slider" },
  { value: "diff", label: "Pixel diff" },
  { value: "heatmap", label: "Heatmap" },
  { value: "overlay", label: "Overlay" },
];

export function visualStatusTone(status: string | undefined): VisualTone {
  switch (status) {
    case "PASSED":
    case "PASSED_WITH_CHANGES":
      return "success";
    case "FAILED":
      return "danger";
    case "APPROVAL_REQUIRED":
    case "INCOMPLETE":
    case "STALE":
      return "warning";
    case "PENDING":
      return "info";
    default:
      return "neutral";
  }
}

export function classificationTone(cls: VisualCheckpointEvidence["classification"]): VisualTone {
  switch (cls) {
    case "UNCHANGED":
      return "neutral";
    case "EXPECTED_VISUAL_CHANGE":
    case "NEWLY_INTRODUCED_UI":
      return "info";
    case "UNEXPECTED_VISUAL_CHANGE":
    case "CANDIDATE_UNAVAILABLE":
      return "danger";
    case "REMOVED_UI":
    case "BASELINE_UNAVAILABLE":
    case "INCOMPARABLE":
    case "INCOMPLETE_VERIFICATION":
      return "warning";
    default:
      return "neutral";
  }
}

export function humanizeLabel(value: string): string {
  return value.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase());
}

export const FILTER_ALL = "";

export function formatPixelDelta(cp: {
  changed_percent: number | null | undefined;
  changed_pixels: number | null | undefined;
}): string {
  if (cp.changed_percent == null || cp.changed_pixels == null) {
    return "Unavailable";
  }
  return `${cp.changed_percent.toFixed(2)}% (${cp.changed_pixels.toLocaleString()} px)`;
}

export function formatPixelPercent(value: number | null | undefined): string {
  return value == null ? "N/A" : `${value.toFixed(2)}%`;
}

export function filterVisualCheckpoints(
  checkpoints: VisualCheckpointEvidence[],
  filters: {
    route: string;
    viewport: string;
    theme: string;
    scenario: string;
    changedOnly: boolean;
  },
): VisualCheckpointEvidence[] {
  return checkpoints.filter((cp) => {
    if (filters.route !== FILTER_ALL && cp.route !== filters.route) return false;
    if (filters.viewport !== FILTER_ALL && cp.viewport !== filters.viewport) return false;
    if (filters.theme !== FILTER_ALL && cp.theme !== filters.theme) return false;
    if (filters.scenario !== FILTER_ALL && cp.scenario_id !== filters.scenario) return false;
    if (filters.changedOnly && cp.classification === "UNCHANGED") return false;
    return true;
  });
}
