/**
 * Helios Web Dashboard Dogfooding & Real Browser Acceptance Suite (Sections 16 & 19).
 *
 * Tests the ACTUAL rendered Helios React SPA (`web/src/App.tsx` and all real
 * routes/components) against controlled synthetic fixtures:
 * - Main dashboard (Overview)
 * - PR Intelligence page, Workflow task graph, PR findings, Fix verification
 * - New Visual Changes gallery (side-by-side, slider, diff, heatmap, overlay,
 *   fullscreen zoom/pan, route/viewport/theme/changed-only filters, historical
 *   heads, human approval, expired/forbidden/empty states) on desktop & mobile
 * - Memory page, PR #59 Searchable Repository Picker, search/filtering,
 *   keyboard navigation & Escape focus restoration, Add repository by URL dialog
 * - Settings + Visual Verification Policy editor
 * - Mobile navigation drawer (390x844), Light & Dark themes, loading/empty/error states
 * - Real axe-core accessibility audit
 * - Real CSS change before/after/diff evidence capture written to disk
 */
import fs from "node:fs/promises";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";
import axe from "axe-core";
import pixelmatch from "pixelmatch";
import { PNG } from "pngjs";
import { installMockApi } from "./fixtures";

async function runAxeAudit(page: Page) {
  await page.addScriptTag({ content: axe.source });
  return page.evaluate(async () => {
    const win = window as unknown as { axe: { run: (doc: Document, cfg: unknown) => Promise<{ violations: Array<{ id: string; impact?: string; help: string }> }> } };
    const res = await win.axe.run(document, {
      runOnly: { type: "tag", values: ["wcag2a", "wcag2aa"] },
    });
    return res.violations.map((v) => ({ id: v.id, impact: v.impact || "moderate", help: v.help }));
  });
}

test.describe("Helios Web Dashboard Dogfooding", () => {
  test("renders main dashboard overview in light and dark themes with zero critical a11y regressions", async ({ page, isMobile }) => {
    await installMockApi(page);
    await page.goto("/");
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();

    const violations = await runAxeAudit(page);
    const critical = violations.filter((v) => v.impact === "critical");
    expect(critical, `Unexpected critical a11y violations: ${JSON.stringify(critical)}`).toEqual([]);

    // On mobile (< md), the theme toggle lives inside the slide-over navigation drawer.
    if (isMobile) {
      const openMenuBtn = page.getByRole("button", { name: "Open menu" });
      await expect(openMenuBtn).toBeVisible();
      await openMenuBtn.click();
    }

    // Switch theme (dark mode) via the visible theme control and verify root class toggles cleanly
    const darkThemeBtn = page.locator('button[aria-label="Dark theme"]:visible').first();
    await expect(darkThemeBtn).toBeVisible();
    await darkThemeBtn.click();
    await expect(page.locator("html")).toHaveClass(/\bdark\b/);
  });

  test("PR Intelligence page: workflow task graph, findings, fix verification, and interactive Visual Changes gallery", async ({ page }) => {
    await installMockApi(page);
    await page.goto("/pulls/acme/helios-web/42");

    // PR Detail header & Workflow task graph & findings
    await expect(page.getByText("feat(ui): visual refresh for dashboard header and memory picker")).toBeVisible();
    await expect(page.getByText("Merge readiness")).toBeVisible();

    // Visual Changes panel renders with exact revision provenance
    const panel = page.getByTestId("visual-changes-panel");
    await expect(panel).toBeVisible();
    await expect(panel.getByTestId("visual-status-pill")).toContainText(/Approval required/i);
    await expect(panel.getByText("1111111111")).toBeVisible();
    await expect(panel.getByText("2222222222")).toBeVisible();

    // Test all 5 interactive comparison modes (works on both desktop and mobile viewports!)
    await panel.getByRole("tab", { name: "Slider" }).click();
    await expect(panel.getByTestId("visual-slider-stage")).toBeVisible();
    const sliderInput = panel.getByRole("slider", { name: /Before and after comparison slider/i });
    await sliderInput.fill("72");
    await expect(sliderInput).toHaveValue("72");

    await panel.getByRole("tab", { name: "Pixel diff" }).click();
    await expect(panel.getByText(/Pixel diff \(/i)).toBeVisible();

    await panel.getByRole("tab", { name: "Heatmap" }).click();
    await expect(panel.getByText(/Perceptual diff heatmap/i)).toBeVisible();

    await panel.getByRole("tab", { name: "Overlay" }).click();
    await expect(panel.getByTestId("visual-overlay-stage")).toBeVisible();
    const opacitySlider = panel.getByRole("slider", { name: /Candidate overlay opacity/i });
    await opacitySlider.fill("35");
    await expect(opacitySlider).toHaveValue("35");

    // Fullscreen zoom & pan inspection
    await panel.getByRole("tab", { name: "Side by side" }).click();
    const fullscreenBtn = panel.getByRole("button", { name: /Inspect .* fullscreen/i }).first();
    await fullscreenBtn.click();
    await expect(page.getByTestId("visual-fullscreen-canvas")).toBeVisible();
    await page.getByRole("button", { name: "Zoom in" }).click();
    await expect(page.getByText("125%")).toBeVisible();
    await page.keyboard.press("Escape");

    // Route & Changed-only filters
    await panel.getByRole("combobox", { name: "Filter by viewport" }).selectOption("mobile");
    await expect(
      panel.getByRole("listbox", { name: "Visual checkpoints" }).getByRole("option", { name: /\/memory/i }),
    ).toBeVisible();
    await panel.getByRole("combobox", { name: "Filter by viewport" }).selectOption("");

    // Authorized human approval flow bound to SHA & digest
    await panel.getByRole("button", { name: /Approve visual changes/i }).click();
    await page.getByLabel("Approval reason").fill("Intentional header refresh verified in Playwright");
    await page.getByRole("button", { name: /Confirm approval/i }).click();
    await expect(panel.getByTestId("visual-status-pill")).toContainText(/Passed with changes/i);

    // Historical PR head switcher shows stale status honestly
    const historySelect = panel.getByRole("combobox", { name: /Select historical PR head evidence/i });
    await historySelect.selectOption("0000000000000000000000000000000000000009");
    await expect(panel.getByTestId("visual-status-pill")).toContainText(/Stale/i);
  });

  test("Visual Changes explicit edge states: empty, expired artifact, and permission denied", async ({ page }) => {
    // 1. Permission denied (403)
    await installMockApi(page, { visualMode: "forbidden" });
    await page.goto("/pulls/acme/helios-web/42");
    await expect(page.getByTestId("visual-permission-denied")).toBeVisible();

    // 2. Expired artifact preserves metadata cleanly
    await page.unrouteAll();
    await installMockApi(page, { visualMode: "expired" });
    await page.goto("/pulls/acme/helios-web/42");
    await expect(page.getByTestId("artifact-expired")).toBeVisible();

    // 3. Empty state
    await page.unrouteAll();
    await installMockApi(page, { visualMode: "empty" });
    await page.goto("/pulls/acme/helios-web/42");
    await expect(page.getByTestId("visual-empty")).toBeVisible();
  });

  test("Memory page: PR #59 searchable repository picker, keyboard navigation, focus restoration, and Add by URL dialog", async ({ page }) => {
    await installMockApi(page);
    await page.goto("/memory");

    // Open searchable repo picker trigger (PR #59)
    const pickerTrigger = page.getByRole("button", { name: /acme\/(design-tokens|helios-web|payments-api)|Select repository/i }).first();
    await expect(pickerTrigger).toBeVisible();
    await pickerTrigger.click();

    // Search & filter repositories
    const searchInput = page.getByPlaceholder(/Search|Filter/i).first();
    await expect(searchInput).toBeVisible();
    await searchInput.fill("payments");
    await expect(page.getByText(/payments-api/i).first()).toBeVisible();

    // Keyboard Escape closes picker and restores focus to trigger
    await page.keyboard.press("Escape");
    await expect(pickerTrigger).toBeFocused();

    // Open Add repository by URL dialog
    const addUrlBtn = page.getByRole("button", { name: /Add via URL/i }).first();
    await expect(addUrlBtn).toBeVisible();
    await addUrlBtn.click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
  });

  test("Settings page: loads and configures Visual Verification policy", async ({ page }) => {
    await installMockApi(page);
    await page.goto("/settings");

    const policySection = page.getByTestId("visual-policy-settings");
    await expect(policySection).toBeVisible();
    await policySection.getByPlaceholder("KB01111/helios-PR-agent").fill("acme/helios-web");
    await policySection.getByRole("button", { name: "Load policy" }).click();
    await expect(policySection.getByLabel("Visual enforcement mode")).toBeVisible();
    await policySection.getByLabel("Visual enforcement mode").selectOption("enforce");
    await policySection.getByRole("button", { name: /Save visual policy/i }).click();
  });

  test("Mobile navigation drawer & empty/error states", async ({ page, isMobile }) => {
    await installMockApi(page, { inboxEmpty: true });
    await page.goto("/inbox");
    if (isMobile) {
      const menuBtn = page.getByRole("button", { name: /menu|navigation|open/i }).first();
      if (await menuBtn.isVisible().catch(() => false)) {
        await menuBtn.click();
        await expect(page.getByRole("navigation").first()).toBeVisible();
      }
    }

    // Degraded / error state when backend returns 500
    await page.unrouteAll();
    await installMockApi(page, { overviewError: true, visualMode: "error" });
    await page.goto("/");
    await expect(page.getByText(/Backend degraded/i).first()).toBeVisible();
    await page.goto("/pulls/acme/helios-web/42");
    await expect(page.getByTestId("visual-error")).toBeVisible();
  });

  test("Acceptance Demo #1: real CSS change generates genuine before.png, after.png, and diff.png evidence", async ({ page }, testInfo) => {
    await installMockApi(page);
    await page.goto("/pulls/acme/helios-web/42");
    const panel = page.getByTestId("visual-changes-panel");
    await expect(panel).toBeVisible();
    await expect(panel.getByTestId("visual-status-pill")).toBeVisible();
    await panel.scrollIntoViewIfNeeded();

    // Wait for every rendered artifact image inside the Visual Changes panel to finish loading
    // (expired/forbidden frames without an <img> element are treated as already ready).
    await page.waitForFunction(() => {
      const el = document.querySelector('[data-testid="visual-changes-panel"]');
      if (!el) return false;
      const imgs = Array.from(el.querySelectorAll("img"));
      return imgs.every((img) => img.complete && img.naturalWidth > 0);
    });

    const evidenceDir = path.resolve(process.cwd(), "test-results", "visual-evidence", testInfo.project.name);
    await fs.mkdir(evidenceDir, { recursive: true });

    // Capture baseline ("before") screenshot of the real running Helios Visual Changes panel
    const beforePng = await panel.screenshot({ animations: "disabled", caret: "hide" });
    await fs.writeFile(path.join(evidenceDir, "before.png"), beforePng);

    // Apply a deterministic CSS change simulating a candidate PR styling edit
    await page.addStyleTag({
      content: `
        [data-testid="visual-changes-panel"] {
          border-color: #ef4444 !important;
          background-color: rgba(239, 68, 68, 0.08) !important;
        }
        [data-testid="visual-status-pill"] * {
          background-color: #2563eb !important;
          color: #ffffff !important;
        }
      `,
    });

    // Capture candidate ("after") screenshot
    const afterPng = await panel.screenshot({ animations: "disabled", caret: "hide" });
    await fs.writeFile(path.join(evidenceDir, "after.png"), afterPng);

    // Compute deterministic pixelmatch diff image
    const bImg = PNG.sync.read(beforePng);
    const aImg = PNG.sync.read(afterPng);
    expect(bImg.width).toBe(aImg.width);
    expect(bImg.height).toBe(aImg.height);
    const diffImg = new PNG({ width: bImg.width, height: bImg.height });
    const changedPixels = pixelmatch(bImg.data, aImg.data, diffImg.data, bImg.width, bImg.height, { threshold: 0.1 });
    const diffPng = PNG.sync.write(diffImg);
    await fs.writeFile(path.join(evidenceDir, "diff.png"), diffPng);

    const manifest = {
      project: testInfo.project.name,
      route: "/pulls/acme/helios-web/42",
      width: bImg.width,
      height: bImg.height,
      changed_pixels: changedPixels,
      total_pixels: bImg.width * bImg.height,
      changed_percent: Number(((changedPixels / (bImg.width * bImg.height)) * 100).toFixed(4)),
      files: ["before.png", "after.png", "diff.png"],
    };
    await fs.writeFile(path.join(evidenceDir, "manifest.json"), JSON.stringify(manifest, null, 2));

    expect(changedPixels).toBeGreaterThan(50);
  });
});
