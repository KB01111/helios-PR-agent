/**
 * Helios Desktop Browser-Rendered Frontend Dogfooding Suite (Section 16).
 *
 * Runtime surface: `desktop_browser_frontend` (distinct from native Tauri/WebView).
 */
import { expect, test } from "@playwright/test";
import axe from "axe-core";

test.describe("Helios Desktop Frontend (desktop_browser_frontend)", () => {
  test("boots desktop UI, navigates to Workflow & Wiki Intelligence with Visual Changes section, and passes a11y check", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();

    // Navigate to Workflow & wiki tab
    await page.getByRole("button", { name: /Workflow & wiki/i }).click();
    await expect(page.getByText("Visual Changes & UI Verification")).toBeVisible();

    // Navigate to Settings tab
    await page.getByRole("button", { name: /^Settings$/i }).click();
    await expect(page.getByRole("heading", { name: /Settings/i }).first()).toBeVisible();

    // Run axe-core scan
    await page.addScriptTag({ content: axe.source });
    const critical = await page.evaluate(async () => {
      const win = window as unknown as { axe: { run: (doc: Document) => Promise<{ violations: Array<{ id: string; impact?: string }> }> } };
      const res = await win.axe.run(document);
      return res.violations.filter((v) => v.impact === "critical");
    });
    expect(critical).toEqual([]);
  });
});
