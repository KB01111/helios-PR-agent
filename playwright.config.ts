import { defineConfig, devices } from "@playwright/test";

/**
 * Playwright configuration for Helios Desktop browser-rendered frontend (`src/`).
 *
 * NOTE: This verifies the `desktop_browser_frontend` surface in Chromium.
 * Native Tauri/WebView IPC and OS-level APIs are explicitly reported as NOT tested
 * by this browser runner.
 */
export default defineConfig({
  testDir: "./e2e",
  testMatch: "**/*.spec.ts",
  timeout: 45_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  retries: process.env.CI ? 1 : 0,
  reporter: [
    ["list"],
    ["html", { outputFolder: "playwright-report-desktop", open: "never" }],
  ],
  use: {
    baseURL: "http://127.0.0.1:4174",
    trace: "retain-on-failure",
    screenshot: "on",
    locale: "en-US",
    timezoneId: "UTC",
    reducedMotion: "reduce",
  },
  projects: [
    {
      name: "desktop-browser-frontend",
      use: {
        ...devices["Desktop Chrome"],
        viewport: { width: 1440, height: 900 },
      },
    },
  ],
  webServer: {
    command: "npx vite --port 4174 --host 127.0.0.1",
    url: "http://127.0.0.1:4174",
    reuseExistingServer: !process.env.CI,
    timeout: 60_000,
  },
});
