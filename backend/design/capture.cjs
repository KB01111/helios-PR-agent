const fs = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require("playwright");

async function main() {
  const { origin, readySelector, views } = JSON.parse(await fs.readFile("plan.json", "utf8"));
  const serverChromium = process.env.PR_DESIGN_CHROMIUM
    ? null
    : (await import("@sparticuz/chromium")).default;
  const browser = await chromium.launch({
    executablePath: process.env.PR_DESIGN_CHROMIUM || await serverChromium.executablePath(),
    args: ["--no-sandbox", "--disable-dev-shm-usage"],
  });
  const results = [];
  try {
    for (const view of views) {
      const { name, route, theme, viewport, width, height } = view;
      const context = await browser.newContext({
        viewport: { width, height },
        colorScheme: theme,
        reducedMotion: "reduce",
        isMobile: viewport === "mobile",
        hasTouch: viewport === "mobile" || viewport === "tablet",
        serviceWorkers: "block",
      });
      let reason = "navigation failed";
      try {
        await context.route("**/*", (request) => {
          const target = new URL(request.request().url());
          return target.origin === origin ? request.continue() : request.abort();
        });
        const page = await context.newPage();
        if (typeof name !== "string" || !name || path.basename(name) !== name || name.includes("..")) {
          results.push({ name: String(name || ""), reason: "screenshot failed" });
          continue;
        }
        const target = new URL(route, origin);
        if (target.origin !== origin) {
          results.push({ name, reason: "preview redirected" });
          continue;
        }
        const response = await page.goto(target.href, { waitUntil: "load", timeout: 10_000 });
        if (!response?.ok()) {
          results.push({ name, reason: response ? "HTTP " + response.status() : reason });
          continue;
        }
        if (page.url() !== target.href) {
          results.push({ name, reason: "preview redirected" });
          continue;
        }
        reason = "preview never became ready";
        await page.locator(readySelector || "body").first().waitFor({ state: "visible", timeout: 5_000 });
        if (page.url() !== target.href) {
          results.push({ name, reason: "preview redirected" });
          continue;
        }
        let redirected = false;
        page.on("framenavigated", (frame) => {
          if (frame === page.mainFrame() && frame.url() !== target.href) redirected = true;
        });
        reason = "screenshot failed";
        const png = await page.screenshot({ animations: "disabled", caret: "hide", timeout: 5_000 });
        if (redirected || page.url() !== target.href) {
          results.push({ name, reason: "preview redirected" });
          continue;
        }
        if (png.length > 1_000_000) {
          results.push({ name, reason: "screenshot exceeded size limit" });
          continue;
        }
        await fs.writeFile(name, png);
        results.push({ name });
      } catch {
        results.push({ name, reason });
      } finally {
        try {
          await fs.writeFile("results.tmp", JSON.stringify(results));
          await fs.rename("results.tmp", "results.json");
        } finally {
          await context.close();
        }
      }
    }
  } finally {
    await browser.close();
  }
}

main().catch(() => { process.exitCode = 1; });
