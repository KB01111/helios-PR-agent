/**
 * Helios Playwright UI Testing & Visual Capture Engine (Node/CommonJS).
 *
 * Executes declarative ScenarioSpec plans deterministically against a loopback
 * preview origin with:
 * - Role-based, accessible-name, label, text, and data-testid locators
 * - Real readiness waits (document.fonts.ready + layout rAF settle + readySelector)
 * - Browser console errors, uncaught page errors, and failed first-party HTTP capture
 *   (respecting expectedStatuses for intentional negative tests)
 * - Optional axe-core accessibility scanning + deterministic DOM fallback checks
 * - Strict loopback-only network isolation (blocks external SSRF/exfiltration)
 * - Multi-browser support (chromium, firefox, webkit)
 * - Explicit dimension/mask bounding-box extraction and named checkpoint PNGs
 */
const fs = require("node:fs/promises");
const path = require("node:path");
const playwright = require("playwright");

const MAX_PNG = 4 * 1024 * 1024; // 4 MiB per checkpoint

function resolveLocator(page, target) {
  if (!target || typeof target !== "string") return page.locator("body").first();
  const trimmed = target.trim();
  if (trimmed.startsWith("testid=")) {
    return page.getByTestId(trimmed.slice("testid=".length));
  }
  if (trimmed.startsWith("label=")) {
    return page.getByLabel(trimmed.slice("label=".length));
  }
  if (trimmed.startsWith("text=")) {
    return page.getByText(trimmed.slice("text=".length));
  }
  if (trimmed.startsWith("placeholder=")) {
    return page.getByPlaceholder(trimmed.slice("placeholder=".length));
  }
  if (trimmed.startsWith("role=")) {
    const body = trimmed.slice("role=".length);
    const match = /^([a-zA-Z]+)(?:\[name=['"](.+?)['"]\])?$/.exec(body);
    if (match) {
      const role = match[1];
      const name = match[2];
      return name ? page.getByRole(role, { name }) : page.getByRole(role);
    }
  }
  return page.locator(trimmed);
}

async function waitForStableRender(page, readySelector, timeoutMs = 10_000) {
  await page.locator(readySelector || "body").first().waitFor({ state: "visible", timeout: timeoutMs });
  await page.evaluate(async () => {
    if (document.fonts && document.fonts.ready) {
      try {
        await Promise.race([
          document.fonts.ready,
          new Promise((resolve) => setTimeout(resolve, 3000)),
        ]);
      } catch {}
    }
    await new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    );
  });
}

async function runAccessibilityScan(page) {
  // Prefer real axe-core when available in node_modules; fall back to deterministic DOM audit.
  let axeSource = null;
  try {
    const axePath = require.resolve("axe-core/axe.min.js");
    axeSource = await fs.readFile(axePath, "utf8");
  } catch {
    axeSource = null;
  }

  if (axeSource) {
    try {
      const hasAxe = await page.evaluate(() => typeof window.axe !== "undefined");
      if (!hasAxe) {
        await page.addScriptTag({ content: axeSource });
      }
      const result = await page.evaluate(async () => {
        const res = await window.axe.run(document, {
          runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "best-practice"] },
        });
        return {
          engine: "axe-core",
          violations: (res.violations || []).map((v) => ({
            id: v.id,
            impact: v.impact || "moderate",
            help: v.help || "",
            description: v.description || "",
            helpUrl: v.helpUrl || "",
            nodes: (v.nodes || []).slice(0, 10).map((n) => ({ target: n.target || [] })),
          })),
        };
      });
      return result;
    } catch {
      // Fall through to deterministic DOM audit
    }
  }

  // Deterministic DOM fallback checks (missing accessible names, form labels, landmarks, img alt)
  return page.evaluate(() => {
    const violations = [];
    const describe = (el) => {
      const id = el.id ? `#${el.id}` : "";
      const cls = typeof el.className === "string" && el.className.trim()
        ? "." + el.className.trim().split(/\s+/).slice(0, 2).join(".")
        : "";
      return `${el.tagName.toLowerCase()}${id}${cls}`;
    };

    const buttonsWithoutName = [];
    for (const btn of document.querySelectorAll("button, [role='button']")) {
      const style = window.getComputedStyle(btn);
      if (style.display === "none" || style.visibility === "hidden") continue;
      const text = (btn.textContent || "").trim();
      const label = (btn.getAttribute("aria-label") || btn.getAttribute("aria-labelledby") || btn.getAttribute("title") || "").trim();
      if (!text && !label) buttonsWithoutName.push({ target: [describe(btn)] });
    }
    if (buttonsWithoutName.length) {
      violations.push({
        id: "button-name",
        impact: "critical",
        help: "Buttons must have discernible text",
        description: "Ensures buttons have an accessible name.",
        nodes: buttonsWithoutName.slice(0, 10),
      });
    }

    const imgsWithoutAlt = [];
    for (const img of document.querySelectorAll("img")) {
      const alt = img.getAttribute("alt");
      const role = img.getAttribute("role");
      if (alt === null && role !== "presentation" && role !== "none") {
        imgsWithoutAlt.push({ target: [describe(img)] });
      }
    }
    if (imgsWithoutAlt.length) {
      violations.push({
        id: "image-alt",
        impact: "critical",
        help: "Images must have alternate text",
        description: "Ensures <img> elements have alternate text or a role of none/presentation.",
        nodes: imgsWithoutAlt.slice(0, 10),
      });
    }

    const unlabeledInputs = [];
    for (const input of document.querySelectorAll("input:not([type='hidden']), textarea, select")) {
      const style = window.getComputedStyle(input);
      if (style.display === "none" || style.visibility === "hidden") continue;
      const hasAria = !!(input.getAttribute("aria-label") || input.getAttribute("aria-labelledby"));
      const hasLabel = !!(input.id && document.querySelector(`label[for="${CSS.escape(input.id)}"]`)) || !!input.closest("label");
      if (!hasAria && !hasLabel) unlabeledInputs.push({ target: [describe(input)] });
    }
    if (unlabeledInputs.length) {
      violations.push({
        id: "label",
        impact: "critical",
        help: "Form elements must have labels",
        description: "Ensures every form element has a programmatic label.",
        nodes: unlabeledInputs.slice(0, 10),
      });
    }

    if (!document.querySelector("main, [role='main']")) {
      violations.push({
        id: "landmark-one-main",
        impact: "moderate",
        help: "Document should have one main landmark",
        description: "Ensures the document has a main landmark.",
        nodes: [{ target: ["body"] }],
      });
    }

    return { engine: "dom-fallback", violations };
  });
}

async function resolveMasks(page, masks) {
  const resolved = [];
  for (const mask of masks || []) {
    if (mask.selector) {
      try {
        const box = await page.locator(mask.selector).first().boundingBox({ timeout: 1500 });
        if (box && box.width > 0 && box.height > 0) {
          resolved.push({
            ...mask,
            x: Math.max(0, Math.floor(box.x)),
            y: Math.max(0, Math.floor(box.y)),
            width: Math.ceil(box.width),
            height: Math.ceil(box.height),
          });
        }
      } catch {
        // Mask selector absent on current view; skip silently
      }
    } else if (mask.x != null && mask.y != null && mask.width != null && mask.height != null) {
      resolved.push(mask);
    }
  }
  return resolved;
}

async function launchBrowser(browserName) {
  const name = (browserName || "chromium").toLowerCase();
  if (name === "firefox") {
    return playwright.firefox.launch({ headless: true });
  }
  if (name === "webkit") {
    return playwright.webkit.launch({ headless: true });
  }
  let executablePath = process.env.PR_DESIGN_CHROMIUM || undefined;
  if (!executablePath && process.env.VERCEL === "1") {
    try {
      const sparticuz = (await import("@sparticuz/chromium")).default;
      executablePath = await sparticuz.executablePath();
    } catch {}
  }
  return playwright.chromium.launch({
    headless: true,
    executablePath,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--font-render-hinting=none"],
  });
}

async function main() {
  const planFile = process.argv[2] || "visual-plan.json";
  const outputDir = process.argv[3] || ".";
  const plan = JSON.parse(await fs.readFile(planFile, "utf8"));
  const origin = plan.origin;
  const targets = Array.isArray(plan.targets) ? plan.targets : [];

  const byBrowser = new Map();
  for (const t of targets) {
    const b = (t.browser || "chromium").toLowerCase();
    if (!byBrowser.has(b)) byBrowser.set(b, []);
    byBrowser.get(b).push(t);
  }

  const results = [];
  for (const [browserName, browserTargets] of byBrowser.entries()) {
    let browser;
    try {
      browser = await launchBrowser(browserName);
    } catch (err) {
      for (const target of browserTargets) {
        results.push({
          target_id: target.target_id,
          scenario_id: target.scenario_id,
          outcome: "INFRA_FAILURE",
          failure_reason: `Failed to launch ${browserName}: ${err?.message || "browser unavailable"}`,
          checkpoints: [],
          assertions: [],
          browser_errors: [],
          accessibility: { engine: "axe-core", violations: [], scan_complete: false },
        });
      }
      continue;
    }

    try {
      for (const target of browserTargets) {
        const started = Date.now();
        const vp = target.viewport || { name: "desktop", width: 1440, height: 900, device_scale_factor: 1 };
        const context = await browser.newContext({
          viewport: { width: vp.width || 1440, height: vp.height || 900 },
          deviceScaleFactor: vp.device_scale_factor || 1,
          colorScheme: target.theme || "light",
          reducedMotion: "reduce",
          locale: plan.locale || "en-US",
          timezoneId: plan.timezone || "UTC",
          isMobile: Boolean(vp.is_mobile),
          hasTouch: Boolean(vp.has_touch),
          serviceWorkers: "block",
        });

        const browserErrors = [];
        const assertions = [];
        const checkpoints = [];
        let a11yResult = { engine: "axe-core", violations: [], scan_complete: false };
        let expectedStatuses = new Set(target.expected_error_statuses || []);
        let outcome = "PASSED";
        let failureReason = "";

        try {
          await context.route("**/*", (route) => {
            try {
              const reqUrl = new URL(route.request().url());
              if (reqUrl.origin === origin || reqUrl.protocol === "data:" || reqUrl.protocol === "blob:") {
                return route.continue();
              }
            } catch {}
            return route.abort();
          });

          const page = await context.newPage();
          page.on("pageerror", (err) => {
            browserErrors.push({
              kind: "page_error",
              message: String(err?.message || err),
              route: target.route || "/",
              intentional: false,
            });
          });
          page.on("console", (msg) => {
            if (msg.type() === "error") {
              browserErrors.push({
                kind: "console_error",
                message: msg.text().slice(0, 500),
                route: target.route || "/",
                intentional: false,
              });
            }
          });
          page.on("requestfailed", (req) => {
            try {
              const u = new URL(req.url());
              if (u.origin === origin) {
                browserErrors.push({
                  kind: "request_failed",
                  message: req.failure()?.errorText || "request failed",
                  url: req.url(),
                  route: target.route || "/",
                  intentional: false,
                });
              }
            } catch {}
          });
          page.on("response", (resp) => {
            try {
              const u = new URL(resp.url());
              if (u.origin === origin && resp.status() >= 400) {
                const intentional = expectedStatuses.has(resp.status());
                browserErrors.push({
                  kind: "http_error",
                  message: `HTTP ${resp.status()} for ${u.pathname}`,
                  url: resp.url(),
                  status_code: resp.status(),
                  route: target.route || "/",
                  intentional,
                });
              }
            } catch {}
          });

          const steps = Array.isArray(target.steps) && target.steps.length > 0
            ? target.steps
            : [
                { action: "navigate", route: target.route || "/" },
                { action: "wait_for", target: target.ready_selector || "body", state: "visible" },
                { action: "axe_scan", checkpoint_id: "default-a11y" },
                { action: "screenshot", checkpoint_id: "default" },
              ];

          for (let idx = 0; idx < steps.length; idx++) {
            const step = steps[idx];
            const timeout = step.timeout_ms || 10_000;
            const prevExpected = expectedStatuses;
            if (Array.isArray(step.expected_statuses) && step.expected_statuses.length > 0) {
              expectedStatuses = new Set([...expectedStatuses, ...step.expected_statuses]);
            }

            try {
              if (step.action === "navigate") {
                const dest = new URL(step.route || target.route || "/", origin);
                const resp = await page.goto(dest.href, { waitUntil: "domcontentloaded", timeout });
                if (resp && resp.status() === 404) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = "HTTP 404 route not found";
                  break;
                }
                if (!resp || resp.status() >= 500) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = resp ? `HTTP ${resp.status()}` : "navigation failed";
                  break;
                }
                await waitForStableRender(page, target.ready_selector || "body", timeout);
              } else if (step.action === "click") {
                await resolveLocator(page, step.target).first().click({ timeout });
              } else if (step.action === "fill") {
                await resolveLocator(page, step.target).first().fill(String(step.value || ""), { timeout });
              } else if (step.action === "select") {
                await resolveLocator(page, step.target).first().selectOption(String(step.value || ""), { timeout });
              } else if (step.action === "press") {
                if (step.target) {
                  await resolveLocator(page, step.target).first().press(String(step.value || "Enter"), { timeout });
                } else {
                  await page.keyboard.press(String(step.value || "Tab"));
                }
              } else if (step.action === "hover") {
                await resolveLocator(page, step.target).first().hover({ timeout });
              } else if (step.action === "scroll") {
                const deltaY = Number(step.value || 400);
                await page.mouse.wheel(0, Number.isFinite(deltaY) ? deltaY : 400);
              } else if (step.action === "open_dialog") {
                await resolveLocator(page, step.target).first().click({ timeout });
                await page.getByRole("dialog").first().waitFor({ state: "visible", timeout });
              } else if (step.action === "close_dialog") {
                if (step.target) {
                  await resolveLocator(page, step.target).first().click({ timeout });
                } else {
                  await page.keyboard.press("Escape");
                }
                await page.getByRole("dialog").first().waitFor({ state: "hidden", timeout });
              } else if (step.action === "wait_for") {
                await resolveLocator(page, step.target).first().waitFor({ state: step.state || "visible", timeout });
                await waitForStableRender(page, step.target || target.ready_selector || "body", timeout);
              } else if (step.action === "assert_visible") {
                const loc = resolveLocator(page, step.target).first();
                const visible = await loc.isVisible({ timeout }).catch(() => false);
                assertions.push({
                  assertion_id: `step-${idx}`,
                  description: `Element visible: ${step.target}`,
                  passed: visible,
                  expected: "visible",
                  actual: visible ? "visible" : "hidden",
                  locator: step.target || "",
                  error: visible ? "" : `Expected ${step.target} to be visible`,
                });
                if (!visible) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = `Assertion failed: ${step.target} not visible`;
                }
              } else if (step.action === "assert_text") {
                const loc = resolveLocator(page, step.target).first();
                const actual = ((await loc.textContent({ timeout }).catch(() => "")) || "").trim();
                const expected = String(step.value || "");
                const passed = actual.includes(expected);
                assertions.push({
                  assertion_id: `step-${idx}`,
                  description: `Text contains '${expected}'`,
                  passed,
                  expected,
                  actual: actual.slice(0, 200),
                  locator: step.target || "",
                  error: passed ? "" : `Expected '${expected}', got '${actual.slice(0, 100)}'`,
                });
                if (!passed) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = `Assertion failed: text '${expected}' not found in ${step.target}`;
                }
              } else if (step.action === "assert_state") {
                const loc = resolveLocator(page, step.target).first();
                let passed = false;
                if (step.state === "disabled") passed = await loc.isDisabled().catch(() => false);
                else if (step.state === "enabled") passed = await loc.isEnabled().catch(() => false);
                else if (step.state === "checked") passed = await loc.isChecked().catch(() => false);
                else if (step.state === "hidden") passed = await loc.isHidden().catch(() => false);
                else passed = await loc.isVisible().catch(() => false);
                assertions.push({
                  assertion_id: `step-${idx}`,
                  description: `State ${step.state} on ${step.target}`,
                  passed,
                  expected: step.state || "visible",
                  actual: passed ? (step.state || "visible") : "mismatch",
                  locator: step.target || "",
                  error: passed ? "" : `Element ${step.target} did not match state ${step.state}`,
                });
                if (!passed) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = `State assertion failed for ${step.target}`;
                }
              } else if (step.action === "assert_url") {
                const actualUrl = page.url();
                const expected = String(step.value || step.route || "");
                const passed = actualUrl.includes(expected);
                assertions.push({
                  assertion_id: `step-${idx}`,
                  description: `URL contains '${expected}'`,
                  passed,
                  expected,
                  actual: actualUrl,
                  error: passed ? "" : `Expected URL containing '${expected}', got '${actualUrl}'`,
                });
                if (!passed) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = `Navigation assertion failed: expected '${expected}', got '${actualUrl}'`;
                }
              } else if (step.action === "assert_focus") {
                const loc = resolveLocator(page, step.target).first();
                const focused = await loc.evaluate((el) => document.activeElement === el).catch(() => false);
                assertions.push({
                  assertion_id: `step-${idx}`,
                  description: `Focus on ${step.target}`,
                  passed: focused,
                  expected: "focused",
                  actual: focused ? "focused" : "not focused",
                  locator: step.target || "",
                  error: focused ? "" : `Expected focus on ${step.target}`,
                });
                if (!focused) {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = `Focus assertion failed on ${step.target}`;
                }
              } else if (step.action === "axe_scan") {
                const scan = await runAccessibilityScan(page);
                a11yResult = {
                  engine: scan.engine || "axe-core",
                  violations: scan.violations || [],
                  scan_complete: true,
                };
              } else if (step.action === "screenshot") {
                await waitForStableRender(page, target.ready_selector || "body", timeout);
                const cpId = step.checkpoint_id || `cp-${idx}`;
                const safeFile = `${target.target_id.replace(/[^a-zA-Z0-9_-]/g, "_")}_${cpId.replace(/[^a-zA-Z0-9_-]/g, "_")}.png`;
                const png = await page.screenshot({ animations: "disabled", caret: "hide", timeout });
                if (png.length <= MAX_PNG) {
                  await fs.writeFile(path.join(outputDir, safeFile), png);
                  const resolvedMasks = await resolveMasks(page, target.masks || []);
                  checkpoints.push({
                    checkpoint_id: cpId,
                    file: safeFile,
                    route: target.route || "/",
                    masks: resolvedMasks,
                  });
                } else {
                  outcome = "DETERMINISTIC_FAILURE";
                  failureReason = "screenshot exceeded size limit";
                }
              }
            } catch (stepErr) {
              const isTimeout = String(stepErr?.name || "").includes("Timeout");
              outcome = isTimeout ? "TIMED_OUT" : "DETERMINISTIC_FAILURE";
              failureReason = `Step ${idx} (${step.action}) failed: ${stepErr?.message || String(stepErr)}`.slice(0, 300);
              break;
            } finally {
              expectedStatuses = prevExpected;
            }
          }

          // Unintentional uncaught page errors fail functional correctness
          const fatalErrors = browserErrors.filter((e) => !e.intentional && e.kind === "page_error");
          if (fatalErrors.length > 0 && outcome === "PASSED") {
            outcome = "DETERMINISTIC_FAILURE";
            failureReason = `Uncaught page error: ${fatalErrors[0].message}`;
          }
        } finally {
          await context.close();
        }

        results.push({
          target_id: target.target_id,
          scenario_id: target.scenario_id,
          route: target.route || "/",
          viewport: vp.name || "desktop",
          width: vp.width || 1440,
          height: vp.height || 900,
          theme: target.theme || "light",
          browser: browserName,
          outcome,
          duration_ms: Date.now() - started,
          failure_reason: failureReason,
          checkpoints,
          assertions,
          browser_errors: browserErrors,
          accessibility: a11yResult,
        });
      }
    } finally {
      await browser.close();
    }
  }

  await fs.writeFile(path.join(outputDir, "visual-results.json"), JSON.stringify({ results }, null, 2));
}

main().catch((err) => {
  process.stderr.write(String(err?.stack || err) + "\n");
  process.exitCode = 1;
});
