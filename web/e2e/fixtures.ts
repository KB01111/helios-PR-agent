/**
 * Deterministic synthetic fixtures and controlled `/api/*` router for Helios E2E dogfooding.
 * Generates real PNG images + deterministic pixelmatch diff PNGs in memory so
 * the Visual Changes gallery renders genuine images without external network calls.
 */
import type { Page } from "@playwright/test";
import pixelmatch from "pixelmatch";
import { PNG } from "pngjs";

export function makeSyntheticScreenshot(
  width: number,
  height: number,
  variant: "before" | "after" | "mobile-before" | "mobile-after",
): Buffer {
  const png = new PNG({ width, height });
  const isAfter = variant === "after" || variant === "mobile-after";
  const bg = isAfter ? [15, 23, 42] : [248, 250, 252];
  const header = isAfter ? [39, 72, 214] : [30, 64, 175];
  const card = isAfter ? [30, 41, 59] : [255, 255, 255];
  const accent = isAfter ? [16, 185, 129] : [79, 123, 255];

  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const idx = (width * y + x) << 2;
      let rgb = bg;
      if (y < 52) {
        rgb = header;
      } else if (x >= 24 && x < width - 24 && y >= 76 && y < height - 24) {
        rgb = card;
      }
      // Accent action button region (shifts slightly in `after` to create a clear diff)
      const btnX = isAfter ? 48 : 36;
      const btnY = isAfter ? 110 : 104;
      if (x >= btnX && x < btnX + 120 && y >= btnY && y < btnY + 34) {
        rgb = accent;
      }
      png.data[idx] = rgb[0];
      png.data[idx + 1] = rgb[1];
      png.data[idx + 2] = rgb[2];
      png.data[idx + 3] = 255;
    }
  }
  return PNG.sync.write(png);
}

export function makeDiffPng(beforeBuf: Buffer, afterBuf: Buffer): { diffBuf: Buffer; changedPixels: number } {
  const b = PNG.sync.read(beforeBuf);
  const a = PNG.sync.read(afterBuf);
  const diff = new PNG({ width: b.width, height: b.height });
  const changedPixels = pixelmatch(b.data, a.data, diff.data, b.width, b.height, { threshold: 0.1 });
  return { diffBuf: PNG.sync.write(diff), changedPixels };
}

const DESKTOP_BEFORE = makeSyntheticScreenshot(480, 300, "before");
const DESKTOP_AFTER = makeSyntheticScreenshot(480, 300, "after");
const DESKTOP_DIFF = makeDiffPng(DESKTOP_BEFORE, DESKTOP_AFTER);

const MOBILE_BEFORE = makeSyntheticScreenshot(260, 420, "mobile-before");
const MOBILE_AFTER = makeSyntheticScreenshot(260, 420, "mobile-after");
const MOBILE_DIFF = makeDiffPng(MOBILE_BEFORE, MOBILE_AFTER);

export const ARTIFACT_BLOBS: Record<string, Buffer> = {
  "va-desktop-before": DESKTOP_BEFORE,
  "va-desktop-after": DESKTOP_AFTER,
  "va-desktop-diff": DESKTOP_DIFF.diffBuf,
  "va-desktop-heat": DESKTOP_DIFF.diffBuf,
  "va-mobile-before": MOBILE_BEFORE,
  "va-mobile-after": MOBILE_AFTER,
  "va-mobile-diff": MOBILE_DIFF.diffBuf,
  "va-mobile-heat": MOBILE_DIFF.diffBuf,
};

export const MOCK_VISUAL_RESPONSE = {
  repo: "acme/helios-web",
  pr_number: 42,
  report: {
    report_id: "visrep-e2e-42",
    tenant_id: "org_e2e_helios",
    repo: "acme/helios-web",
    pr_number: 42,
    revision: {
      repo: "acme/helios-web",
      target_branch: "main",
      base_sha: "1111111111111111111111111111111111111111",
      head_sha: "2222222222222222222222222222222222222222",
      comparison_strategy: "target_branch",
    },
    policy_mode: "enforce",
    policy_version: "visual-policy-v1",
    status: "APPROVAL_REQUIRED",
    plan_digest: "plan-digest-e2e-42",
    evidence_digest: "evdigest-e2e-42-abcdef",
    coverage: {
      required_planned: 2,
      required_completed: 2,
      optional_planned: 0,
      optional_completed: 0,
      baseline_cache_hits: 1,
      missing_reasons: [],
      incomplete_file_list: false,
      budget_exceeded: false,
      provider_unavailable: false,
      surface_coverage: {
        browser_web: "verified",
      },
    },
    checkpoints: [
      {
        evidence_id: "evcp-desktop-home",
        scenario_id: "web:dashboard",
        checkpoint_id: "dashboard-header",
        app_id: "web",
        route: "/",
        viewport: "desktop",
        width: 1440,
        height: 900,
        theme: "light",
        browser: "chromium",
        runtime_surface: "browser_web",
        before_artifact: {
          artifact_id: "va-desktop-before",
          kind: "before",
          content_hash: "aaaa111122223333",
          mime_type: "image/png",
          byte_size: DESKTOP_BEFORE.length,
          width: 480,
          height: 300,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:dashboard",
          checkpoint_id: "dashboard-header",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-desktop-before",
          private_repo: true,
          expired: false,
        },
        after_artifact: {
          artifact_id: "va-desktop-after",
          kind: "after",
          content_hash: "bbbb111122223333",
          mime_type: "image/png",
          byte_size: DESKTOP_AFTER.length,
          width: 480,
          height: 300,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:dashboard",
          checkpoint_id: "dashboard-header",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-desktop-after",
          private_repo: true,
          expired: false,
        },
        diff_artifact: {
          artifact_id: "va-desktop-diff",
          kind: "diff",
          content_hash: "cccc111122223333",
          mime_type: "image/png",
          byte_size: DESKTOP_DIFF.diffBuf.length,
          width: 480,
          height: 300,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:dashboard",
          checkpoint_id: "dashboard-header",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-desktop-diff",
          private_repo: true,
          expired: false,
        },
        heatmap_artifact: {
          artifact_id: "va-desktop-heat",
          kind: "heatmap",
          content_hash: "dddd111122223333",
          mime_type: "image/png",
          byte_size: DESKTOP_DIFF.diffBuf.length,
          width: 480,
          height: 300,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:dashboard",
          checkpoint_id: "dashboard-header",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-desktop-heat",
          private_repo: true,
          expired: false,
        },
        changed_pixels: DESKTOP_DIFF.changedPixels,
        total_pixels: 480 * 300,
        changed_ratio: Number((DESKTOP_DIFF.changedPixels / (480 * 300)).toFixed(4)),
        changed_percent: Number(((DESKTOP_DIFF.changedPixels / (480 * 300)) * 100).toFixed(2)),
        diff_threshold: 0.1,
        dimensions_match: true,
        classification: "EXPECTED_VISUAL_CHANGE",
        classification_reason: "Intentional header & CTA color refresh with passing functional and a11y checks.",
        masks_applied: [
          { id: "mask-ts", selector: "[data-visual-mask='timestamp']", reason: "Relative timestamps vary across captures", reviewed_in_base: true },
        ],
        assertions: [
          { assertion_id: "a1", description: "Header navigation visible", passed: true },
        ],
        browser_errors: [],
        baseline_sha: "1111111111111111111111111111111111111111",
        candidate_sha: "2222222222222222222222222222222222222222",
        comparison_strategy: "target_branch",
        fixture_version: "fixtures-v1",
        capture_plan_version: "v1",
        provider: "local",
        runner_version: "helios-visual-1.0.0",
        baseline_cache_hit: true,
        captured_at: "2026-12-14T00:00:00Z",
      },
      {
        evidence_id: "evcp-mobile-memory",
        scenario_id: "web:memory",
        checkpoint_id: "memory-picker",
        app_id: "web",
        route: "/memory",
        viewport: "mobile",
        width: 390,
        height: 844,
        theme: "dark",
        browser: "chromium",
        runtime_surface: "browser_web",
        before_artifact: {
          artifact_id: "va-mobile-before",
          kind: "before",
          content_hash: "eeee111122223333",
          mime_type: "image/png",
          byte_size: MOBILE_BEFORE.length,
          width: 260,
          height: 420,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:memory",
          checkpoint_id: "memory-picker",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-mobile-before",
          private_repo: true,
          expired: false,
        },
        after_artifact: {
          artifact_id: "va-mobile-after",
          kind: "after",
          content_hash: "ffff111122223333",
          mime_type: "image/png",
          byte_size: MOBILE_AFTER.length,
          width: 260,
          height: 420,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:memory",
          checkpoint_id: "memory-picker",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-mobile-after",
          private_repo: true,
          expired: false,
        },
        diff_artifact: {
          artifact_id: "va-mobile-diff",
          kind: "diff",
          content_hash: "7777111122223333",
          mime_type: "image/png",
          byte_size: MOBILE_DIFF.diffBuf.length,
          width: 260,
          height: 420,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:memory",
          checkpoint_id: "memory-picker",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-mobile-diff",
          private_repo: true,
          expired: false,
        },
        heatmap_artifact: {
          artifact_id: "va-mobile-heat",
          kind: "heatmap",
          content_hash: "8888111122223333",
          mime_type: "image/png",
          byte_size: MOBILE_DIFF.diffBuf.length,
          width: 260,
          height: 420,
          repo: "acme/helios-web",
          pr_number: 42,
          baseline_sha: "1111111111111111111111111111111111111111",
          head_sha: "2222222222222222222222222222222222222222",
          scenario_id: "web:memory",
          checkpoint_id: "memory-picker",
          storage_backend: "local",
          public_url: "",
          authenticated_path: "/repos/acme/helios-web/pulls/42/visual/artifacts/va-mobile-heat",
          private_repo: true,
          expired: false,
        },
        changed_pixels: MOBILE_DIFF.changedPixels,
        total_pixels: 260 * 420,
        changed_ratio: Number((MOBILE_DIFF.changedPixels / (260 * 420)).toFixed(4)),
        changed_percent: Number(((MOBILE_DIFF.changedPixels / (260 * 420)) * 100).toFixed(2)),
        diff_threshold: 0.1,
        dimensions_match: true,
        classification: "UNCHANGED",
        classification_reason: "Layout preserved across mobile viewport.",
        masks_applied: [],
        assertions: [],
        browser_errors: [],
        baseline_sha: "1111111111111111111111111111111111111111",
        candidate_sha: "2222222222222222222222222222222222222222",
        comparison_strategy: "target_branch",
        fixture_version: "fixtures-v1",
        capture_plan_version: "v1",
        provider: "local",
        runner_version: "helios-visual-1.0.0",
        baseline_cache_hit: false,
        captured_at: "2026-12-14T00:00:00Z",
      },
    ],
    scenario_results: [
      {
        scenario_id: "web:dashboard",
        scenario_name: "Web App — /",
        app_id: "web",
        route: "/",
        viewport: "desktop",
        theme: "light",
        browser: "chromium",
        runtime_surface: "browser_web",
        trusted: true,
        outcome: "PASSED",
        attempts: 1,
        duration_ms: 420,
        assertions: [{ assertion_id: "a1", description: "Header visible", passed: true }],
        browser_errors: [],
        failure_reason: "",
      },
      {
        scenario_id: "web:memory",
        scenario_name: "Web App — /memory",
        app_id: "web",
        route: "/memory",
        viewport: "mobile",
        theme: "dark",
        browser: "chromium",
        runtime_surface: "browser_web",
        trusted: true,
        outcome: "PASSED",
        attempts: 1,
        duration_ms: 390,
        assertions: [],
        browser_errors: [],
        failure_reason: "",
      },
    ],
    accessibility: {
      scan_complete: true,
      scanner_engine: "axe-core",
      new_violations: [],
      preexisting_violations: [
        {
          rule_id: "region",
          impact: "moderate",
          help: "All page content should be contained by landmarks",
          description: "Pre-existing debt",
          targets: ["footer"],
          route: "/",
          viewport: "desktop",
          theme: "light",
          source: "axe-core",
          fingerprint: "preexist-1",
        },
      ],
      resolved_violations: [],
      keyboard_checks_passed: 3,
      keyboard_checks_failed: 0,
      blocking_new_violations: 0,
      notes: ["1 pre-existing accessibility violation recorded as non-blocking debt."],
      wcag_disclaimer:
        "Automated accessibility scanning (axe-core + keyboard/focus checks) catches common regressions but does not establish comprehensive WCAG compliance.",
    },
    browser_errors: [],
    findings: [],
    ai_analysis: {
      available: true,
      vision_used: true,
      verdict: "pass",
      summary: "Header palette and CTA alignment match the stated visual refresh PR intent with zero layout clipping.",
      matches_pr_intent: true,
      intent_assessment: "Visual delta aligns with the PR description.",
      layout_coherence: "Typography scale and spacing remain consistent.",
      responsive_assessment: "Desktop 1440×900 and mobile 390×844 render cleanly.",
      clipping_or_overlap: [],
      unexpected_changes: [],
      deterministic_confirmed: [],
      advisory_observations: [
        { severity: "low", area: "spacing", checkpoint_id: "dashboard-header", message: "Consider increasing vertical padding slightly on mobile header." },
      ],
      wins: ["High contrast primary CTA"],
      images_analyzed: 2,
      score: 94,
      scores: { consistency: 95, accessibility: 94, responsiveness: 93 },
    },
    approvals: [],
    resource_usage: {
      wall_clock_seconds: 3.4,
      sandbox_seconds: 2.1,
      screenshots_captured: 4,
      baseline_cache_hits: 1,
      deduplicated_artifacts: 1,
      llm_calls: 1,
      llm_images_sent: 2,
    },
    created_at: "2026-12-14T00:00:00Z",
    updated_at: "2026-12-14T00:00:00Z",
  },
  history: [
    {
      head_sha: "2222222222222222222222222222222222222222",
      baseline_sha: "1111111111111111111111111111111111111111",
      report_id: "visrep-e2e-42",
      status: "APPROVAL_REQUIRED",
      policy_mode: "enforce",
      evidence_digest: "evdigest-e2e-42-abcdef",
      checkpoints_count: 2,
      blocking_count: 0,
      updated_at: "2026-12-14T00:00:00Z",
    },
    {
      head_sha: "0000000000000000000000000000000000000009",
      baseline_sha: "1111111111111111111111111111111111111111",
      report_id: "visrep-e2e-42-old",
      status: "STALE",
      policy_mode: "enforce",
      evidence_digest: "evdigest-e2e-42-old",
      checkpoints_count: 2,
      blocking_count: 1,
      updated_at: "2026-12-13T22:00:00Z",
    },
  ],
  config: {
    enabled: true,
    mode: "enforce",
    comparison_strategy: "target_branch",
    routes: ["/", "/memory"],
    viewports: ["desktop", "mobile"],
    themes: "both",
    browsers: ["chromium"],
    max_screenshots: 12,
  },
};

export interface MockApiOptions {
  visualMode?: "normal" | "empty" | "forbidden" | "expired" | "error";
  inboxEmpty?: boolean;
  overviewError?: boolean;
}

export async function installMockApi(page: Page, options: MockApiOptions = {}) {
  let approved = false;
  const enabledRepos = new Set(["acme/helios-web", "acme/payments-api"]);

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const path = url.pathname.replace(/^\/api/, "");
    const method = req.method();

    const json = (body: unknown, status = 200) =>
      route.fulfill({
        status,
        contentType: "application/json",
        body: JSON.stringify(body),
      });

    if (path === "/public-config") {
      return json({ clerkPublishableKey: "pk_test_helios_e2e_synthetic" });
    }
    if (path === "/me") {
      return json({
        userId: "user_e2e_helios",
        orgId: "org_e2e_helios",
        tenantId: "org_e2e_helios",
        role: "admin",
        selfServe: false,
        authorized: true,
        backends: [{ id: "primary", label: "Primary", ready: true, url: "http://127.0.0.1:4173" }],
        defaultBackend: "primary",
        webhookBase: "https://helios.example.test/api",
      });
    }
    if (path === "/health") {
      return json({ status: "ok", redis: true, app_configured: true });
    }
    if (path === "/config/status") {
      return json({
        settings: { persistent: true, encryption: true, cloud_keys: ["LLM_PROVIDER"], errors: [] },
        github: {
          webhook_secret_set: true,
          token_set: true,
          app_configured: true,
          app_webhook_secret_set: true,
          app_slug: "helios-pr-agent",
          auth_mode: "app",
        },
        redis: { configured: true, mode: "upstash" },
        openrouter: { configured: true },
        commandcode: { configured: false },
        opencode_go: { configured: false },
        opencode_zen: { configured: false },
        llm_provider: "openrouter",
        model: "meta/muse-ember-1.1:free",
        auth_required: true,
      });
    }
    if (path === "/config/settings") {
      return json({
        persistent: true,
        encryption: true,
        values: {
          LLM_PROVIDER: "openrouter",
          LLM_MODEL: "meta/muse-ember-1.1:free",
          GITHUB_APP_ID: "12345",
          GITHUB_APP_SLUG: "helios-pr-agent",
          SANDBOX_DEFAULT_PROVIDER: "vercel",
        },
        cloud_keys: ["LLM_PROVIDER", "SANDBOX_DEFAULT_PROVIDER"],
        secrets: {
          OPENROUTER_API_KEY: { set: true, cloud: true },
          VERCEL_TOKEN: { set: true, cloud: true },
        },
        errors: [],
      });
    }
    if (path === "/github-app/health") {
      return json({
        configured: true,
        slug: "helios-pr-agent",
        name: "Helios PR Agent",
        html_url: "https://github.com/apps/helios-pr-agent",
        webhook_url: "https://helios.example.test/api/webhooks/github",
        installations: [{ id: 1, account: "acme", repository_selection: "selected", suspended: false }],
        problems: [],
        ok: true,
      });
    }
    if (path === "/github-app/repositories") {
      return json({
        configured: true,
        problems: [],
        repositories: [
          { full_name: "acme/helios-web", private: true, archived: false, default_branch: "main", html_url: "https://github.com/acme/helios-web", installation_id: 1, account: "acme" },
          { full_name: "acme/payments-api", private: true, archived: false, default_branch: "main", html_url: "https://github.com/acme/payments-api", installation_id: 1, account: "acme" },
          { full_name: "acme/design-tokens", private: false, archived: false, default_branch: "main", html_url: "https://github.com/acme/design-tokens", installation_id: 1, account: "acme" },
        ],
        install_url: "https://github.com/apps/helios-pr-agent/installations/new",
      });
    }
    if (path === "/agents" && method === "GET") {
      return json([
        {
          id: "agent-default",
          name: "Default Helios Reviewer",
          system_prompt: "",
          agent_kind: "code",
          trigger: "on_commit",
          trigger_label: null,
          profile: "chill",
          memory_enabled: true,
          merge_gate: "advisory",
          score_threshold: 85,
          path_instructions: [],
          tools: [],
          chat_enabled: true,
          autofix: "suggest",
          target_repos: [...enabledRepos],
          runtime_mode: "ephemeral",
        },
      ]);
    }
    if (path.startsWith("/agents/") && method === "PUT") {
      const body = req.postDataJSON() as { target_repos?: string[] };
      for (const r of body.target_repos ?? []) enabledRepos.add(r);
      return json({ id: "agent-default", name: "Default Helios Reviewer", target_repos: [...enabledRepos] });
    }
    if (path === "/analytics") {
      if (options.overviewError) return json({ detail: "Synthetic analytics backend failure" }, 500);
      return json({
        repo: null,
        prs: {
          total: 12,
          open: 4,
          merged: 8,
          avg_score: 91,
          bands: { ready: 2, ready_with_nits: 1, needs_work: 1, blocked: 0 },
        },
        findings: {
          total: 27,
          by_severity: { critical: 0, major: 4, minor: 15, nit: 8 },
          by_category: { bug: 5, style: 12, security: 2, perf: 8 },
          by_state: { open: 6, resolved: 18, dismissed: 3, outdated: 0 },
          by_source: { llm: 18, tool: 7, memory: 2 },
          signal_rate: 0.89,
        },
        memory: {
          total: 6,
          by_status: { active: 5, pending: 1, archived: 0 },
          by_kind: { learning: 4, dismissed_pattern: 1, repo_fact: 1, incident: 0 },
          top_learnings: [],
        },
        runs: { total: 18, completed: 16, failed: 1, queued: 0, running: 1 },
        history: [],
      });
    }
    if (path === "/quota") {
      return json({
        vercel_sandbox: { used: 1200, limit: 18000, remaining: 16800 },
        upstash_box: { used: 400, limit: 18000, remaining: 17600 },
      });
    }
    if (path === "/runs") {
      return json([
        {
          run_id: "run-101",
          agent_id: "agent-default",
          repo: "acme/helios-web",
          pr_number: 42,
          sha: "2222222222222222222222222222222222222222",
          action: "synchronize",
          status: "completed",
          created_at: "2026-12-14T00:00:00Z",
          provider: "vercel_sandbox",
        },
      ]);
    }
    if (path === "/prs/inbox") {
      if (options.inboxEmpty) return json({ items: [] });
      return json({
        items: [
          {
            repo: "acme/helios-web",
            pr_number: 42,
            title: "feat(ui): visual refresh for dashboard header and memory picker",
            url: "https://github.com/acme/helios-web/pull/42",
            author: "alex-dev",
            score: 92,
            band: "ready",
            blockers_count: 0,
            top_blockers: [],
            findings_counts: { critical: 0, major: 0, minor: 1, nit: 0 },
            updated_at: "2026-12-14T00:00:00Z",
            merge_gate: "advisory",
            score_threshold: 85,
          },
        ],
      });
    }
    if (path === "/repos/acme/helios-web/pulls/42/detail") {
      return json({
        repo: "acme/helios-web",
        pr_number: 42,
        pr: {
          title: "feat(ui): visual refresh for dashboard header and memory picker",
          author: "alex-dev",
          state: "open",
          draft: false,
          head_ref: "feat/ui-refresh",
          base_ref: "main",
          head_sha: "2222222222222222222222222222222222222222",
          url: "https://github.com/acme/helios-web/pull/42",
          updated_at: "2026-12-14T00:00:00Z",
        },
        readiness: {
          report: {
            score: 92,
            band: "ready",
            head_sha: "2222222222222222222222222222222222222222",
            computed_at: "2026-12-14T00:00:00Z",
            items: [{ code: "visual", kind: "should_fix", text: "Approve intentional header visual changes", done: approved }],
          },
          findings: [
            {
              fingerprint: "fp-ui-1",
              file: "web/src/components/header.tsx",
              start_line: 24,
              end_line: 28,
              severity: "minor",
              category: "style",
              title: "Header spacing token mismatch",
              body: "Use design token gap-3 instead of fixed 14px.",
              state: "open",
              confidence: 0.88,
            },
          ],
          pre_merge_checks: [{ name: "Helios / Visual Verification", passed: approved, mode: "error", detail: "2/2 views captured" }],
          linked_issues: [],
        },
        walkthrough: {
          summary: "Updates header contrast tokens and responsive padding across desktop and mobile.",
          effort_score: 2,
          highlights: ["Updated primary header palette", "Verified keyboard focus on repo picker"],
        },
        latest_design_run: null,
        fixes: [
          {
            run_id: "fix-1",
            status: "completed",
            mode: "suggest",
            created_at: "2026-12-14T00:00:00Z",
            verification: [{ file: "web/src/components/header.tsx", verdict: "verified", confidence: 0.92, objections: [] }],
          },
        ],
        activity: [],
      });
    }
    if (path === "/repos/acme/helios-web/pulls/42/fixes") {
      return json({
        repo: "acme/helios-web",
        pr_number: 42,
        items: [
          {
            run_id: "fix-1",
            status: "completed",
            mode: "suggest",
            created_at: "2026-12-14T00:00:00Z",
            verification: [{ file: "web/src/components/header.tsx", verdict: "verified", confidence: 0.92, objections: [] }],
          },
        ],
      });
    }
    if (path === "/repos/acme/helios-web/pulls/42/workflow") {
      return json({
        stage: "RECONCILING",
        head_sha: "2222222222222222222222222222222222222222",
        base_sha: "1111111111111111111111111111111111111111",
        status: "running",
        risk_band: "normal",
        coverage_complete: true,
        coverage_gaps: [],
        task_graph: {
          task_id: "wf:acme/helios-web:42",
          nodes: [
            { subtask_id: "visual_impact_analysis", stage: "ANALYZING_IMPACT", assigned_agent: "visual_impact_planner", status: "COMPLETED", dependencies: [] },
            { subtask_id: "baseline_ui_execution", stage: "VERIFYING_FIX", assigned_agent: "dual_revision_runner", status: "COMPLETED", dependencies: ["visual_impact_analysis"] },
            { subtask_id: "candidate_ui_execution", stage: "VERIFYING_FIX", assigned_agent: "dual_revision_runner", status: "COMPLETED", dependencies: ["visual_impact_analysis"] },
            { subtask_id: "visual_comparison", stage: "VERIFYING_FIX", assigned_agent: "pixelmatch_engine", status: "VERIFIED", dependencies: ["baseline_ui_execution", "candidate_ui_execution"] },
          ],
          edges: [
            { from: "visual_impact_analysis", to: "baseline_ui_execution" },
            { from: "visual_impact_analysis", to: "candidate_ui_execution" },
            { from: "baseline_ui_execution", to: "visual_comparison" },
            { from: "candidate_ui_execution", to: "visual_comparison" },
          ],
        },
        gate: {
          status: approved ? "MERGE_READY" : "HUMAN_APPROVAL_REQUIRED",
          blockers: approved ? [] : [{ code: "visual_approval_required", text: "Visual changes require authorized human approval" }],
          incomplete: [],
        },
        gate_mode: "enforce",
        events: [{ kind: "visual_comparison", at: "2026-12-14T00:00:00Z", summary: "2/2 visual checkpoints compared" }],
        budget: { mode: "BALANCED", llm_calls: 2, input_tokens: 4200, output_tokens: 900, known_cost_usd: 0.014, unknown_cost_calls: 0, cost_complete: true },
      });
    }
    if (path === "/repos/acme/helios-web/pulls/42/visual" && method === "GET") {
      if (options.visualMode === "forbidden") return json({ detail: "Cross-tenant visual artifact access denied" }, 403);
      if (options.visualMode === "error") return json({ detail: "Visual store unavailable" }, 500);
      if (options.visualMode === "empty") return json({ repo: "acme/helios-web", pr_number: 42, report: null, history: [], config: MOCK_VISUAL_RESPONSE.config });

      const cloned = structuredClone(MOCK_VISUAL_RESPONSE);
      if (approved) {
        cloned.report.status = "PASSED_WITH_CHANGES";
        cloned.report.approvals = [
          {
            approval_id: "vappr-e2e-1",
            repo: "acme/helios-web",
            pr_number: 42,
            baseline_sha: cloned.report.revision.base_sha,
            head_sha: cloned.report.revision.head_sha,
            evidence_digest: cloned.report.evidence_digest,
            policy_version: "visual-policy-v1",
            approved_by: "user_e2e_helios",
            reason: "Verified redesign",
            approved_at: "2026-12-14T00:05:00Z",
          },
        ];
      }
      if (options.visualMode === "expired") {
        cloned.report.checkpoints[0].before_artifact.expired = true;
      }
      if (url.searchParams.get("head_sha") === "0000000000000000000000000000000000000009") {
        cloned.report.revision.head_sha = "0000000000000000000000000000000000000009";
        cloned.report.status = "STALE";
      }
      return json(cloned);
    }
    if (path === "/repos/acme/helios-web/pulls/42/visual/approve" && method === "POST") {
      approved = true;
      const cloned = structuredClone(MOCK_VISUAL_RESPONSE);
      cloned.report.status = "PASSED_WITH_CHANGES";
      return json({ ok: true, report: cloned.report });
    }
    if (path === "/repos/acme/helios-web/pulls/42/visual/verify" && method === "POST") {
      return json({ ok: true, report: MOCK_VISUAL_RESPONSE.report });
    }
    if (path.startsWith("/repos/acme/helios-web/pulls/42/visual/artifacts/")) {
      const id = path.split("/").pop() || "";
      if (options.visualMode === "expired" && id === "va-desktop-before") {
        return json({ detail: "Visual artifact binary has expired", expired: true }, 410);
      }
      const buf = ARTIFACT_BLOBS[id];
      if (!buf) return json({ detail: "Not found" }, 404);
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        headers: { "Cache-Control": "private, no-store" },
        body: buf,
      });
    }
    if (path.endsWith("/visual/config") && method === "GET") {
      return json({ repo: "acme/helios-web", config: MOCK_VISUAL_RESPONSE.config });
    }
    if (path.endsWith("/visual/config") && method === "PUT") {
      const body = req.postDataJSON() as { config?: unknown };
      return json({ repo: "acme/helios-web", config: body?.config ?? MOCK_VISUAL_RESPONSE.config });
    }
    if (path.includes("/memory")) {
      if (path.endsWith("/hygiene")) {
        return json({ stale_count: 0, duplicate_groups: [], total: 2 });
      }
      return json({
        repo: "acme/helios-web",
        items: [
          {
            id: "mem-1",
            kind: "learning",
            text: "Always verify keyboard focus restoration when closing dialogs.",
            scope_globs: ["web/src/**"],
            confidence: 0.92,
            blocking: false,
            status: "active",
            hits: 5,
            created_at: "2026-12-10T00:00:00Z",
          },
        ],
      });
    }
    return json({});
  });
}
