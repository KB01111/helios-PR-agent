# Helios Visual Intelligence & Automated UI Verification Engine

Helios Visual Verification transforms the existing PR Agent design-review add-on into a first-class, deterministic, fail-closed **Visual Intelligence & Automated UI Verification Engine** integrated directly into the Helios Autonomous Merge Intelligence Engine.

Every pull request that affects a user interface flows automatically through:

```
UI impact detection
  → trusted verification planning
  → isolated baseline & candidate builds (parallel + immutable baseline cache)
  → functional Playwright UI testing
  → before / after screenshots
  → deterministic Pixelmatch comparison + heatmap
  → axe-core accessibility diff
  → optional AI Visual Intelligence analysis
  → secure tenant-scoped artifact persistence
  → idempotent GitHub sticky PR report & `Helios / Visual Verification` check
  → Helios Visual Changes dashboard (Web + Desktop)
  → policy-based deterministic merge gate
```

---

## Architecture Overview

| Layer | Location | Responsibility |
| --- | --- | --- |
| **Typed Contracts** | `backend/design/visual/models.py` | Revision provenance, `VisualVerificationPlan`, `ScenarioSpec`, `CheckpointEvidence`, `AccessibilityDiff`, `VisualApproval`, `VisualVerificationReport` |
| **UI Impact Planner** | `backend/design/visual/planner.py` | Deterministic multi-framework & monorepo UI impact detection; reuses `design/config.py`, `workflow/impact.py`, `sandboxes/router.py`; never silently skips on truncated file lists |
| **Dual-Revision Runner** | `backend/design/visual/runner.py`, `playwright_engine.cjs` | Reproducible baseline vs candidate execution (`target_branch`, `merge_base`, `merge_candidate`), immutable baseline caching, bounded flaky retry, strict loopback-only network isolation |
| **Pixelmatch Engine** | `backend/design/visual/comparison.py` | Perceptual YIQ Pixelmatch diff & heatmap PNG generation, anti-aliasing detection, reviewed masks enforcement, dimension mismatch handling, PNG security validation |
| **Accessibility Diff** | `backend/design/visual/accessibility.py` | `axe-core` + keyboard/focus violation diffing separating newly introduced regressions from pre-existing debt (with explicit WCAG disclaimer) |
| **Secure Artifact Store** | `backend/design/visual/storage.py` | Content-addressed binary storage outside Redis (Local FS, Cloudflare R2 / S3 SigV4 HTTP, GitHub Actions, GitHub Branch); strict tenant isolation; private repos never leak public raw URLs; preserved metadata on expiry (HTTP 410) |
| **AI Visual Intelligence** | `backend/design/visual/analyzer.py` | High-signal view prioritization, prompt-injection neutralization, private-image privacy gate, `llm_router` + `BudgetLedger` + `FindingValidator` integration, graceful degradation |
| **GitHub Reporting** | `backend/design/visual/reporting.py` | Idempotent sticky PR comment + dedicated `Helios / Visual Verification` Check Run with honest conclusions |
| **TaskGraph & Repair** | `backend/design/visual/pipeline.py` | 10-node acyclic `TaskGraph` DAG (`visual_impact_analysis` … `visual_evidence_publication`), head/base SHA fencing & superseding, `RepairLoop` re-verification |
| **Merge Gate** | `backend/workflow/gate.py` | `off` / `advisory` (default) / `enforce` (fail-closed) visual gate integration + SHA/digest-bound human approvals |
| **API & Proxy** | `backend/main.py`, `web/worker/routes.ts`, `web/worker/index.ts` | Authenticated, tenant-isolated REST + binary PNG endpoints (`/repos/{owner}/{name}/pulls/{pr}/visual/*`) |
| **Dashboard UI** | `web/src/components/visual-changes.tsx`, `src/components/visual-changes-desktop.tsx` | Side-by-side, draggable slider, pixel diff, heatmap, overlay opacity, fullscreen zoom/pan, filters, historical heads, approval dialog, stale-response guards |

---

## Configuration & Trusted Policy Precedence

Configure visual verification under the typed `visual_verification` block in `.pragent.yaml` (see working Helios example in [docs/examples/pragent.visual.yaml](examples/pragent.visual.yaml)).

### Precedence & Security Rules

1. **Trusted policy precedence (dashboard override → base-branch `.pragent.yaml`).** A saved repository visual policy (`PUT /repos/{owner}/{name}/visual/config`) takes precedence over cached base-branch `.pragent.yaml`, which serves as the fallback when no saved dashboard policy exists. Helios NEVER loads repository configuration from the untrusted candidate PR head branch.
2. **Candidate PRs cannot weaken verification.** Unreviewed candidate masks and looser `diff_threshold` values are rejected by `enforce_trusted_masks()`. Candidate-authored tests cannot weaken required baseline assertions or determine merge eligibility.
3. **Backward-compatible defaults.** Existing installations default to `mode: advisory` (non-blocking). Setting `mode: enforce` opts into fail-closed merge gating.
4. **Private screenshot protection.**
   - Private repository artifacts NEVER receive public raw GitHub URLs; they are served strictly via authenticated, tenant-scoped endpoints (`Cache-Control: private, no-store`).
   - `vision.allow_private_images` defaults to `false`: private screenshots are withheld from external vision LLM providers unless explicitly authorized by repository policy.
5. **SHA-bound human approvals.** Approvals bind `(baseline_sha, head_sha, evidence_digest, policy_version)`. Any new head commit or base branch change automatically invalidates prior approvals.

---

## Local Developer Commands

### Run Backend Visual Engine, Security & Full Test Suites

```bash
# Visual verification + security regression tests
python -m pytest backend/tests/test_visual_verification.py backend/tests/test_visual_security.py -v

# Full backend suite
python -m pytest backend/tests -q
```

### Run Real Playwright UI Dogfooding & Collect Visual Evidence

```bash
# Install Playwright Chromium once (subshell keeps cwd at repository root)
(cd web && npx playwright install chromium)

# Run Helios Web Dashboard Playwright suite (Desktop 1440x900 + Mobile 390x844)
npm run test:ui:web

# Run Helios Desktop browser-rendered frontend Playwright suite
npm run test:ui:desktop

# Run both suites
npm run test:ui

# Inspect HTML reports
npm --prefix web run test:ui:report
npm run test:ui:report
```

Generated before/after/diff evidence from the real CSS change acceptance test is written to:
- `web/test-results/visual-evidence/chromium-desktop/{before.png,after.png,diff.png,manifest.json}`
- `web/test-results/visual-evidence/chromium-mobile/{before.png,after.png,diff.png,manifest.json}`

---

## CI Integration & Trusted Enforcement Path

`.github/workflows/ui-verification.yml` runs on UI-affecting pull requests with strict security separation:

- **Unprivileged execution:** `permissions: contents: read`, `persist-credentials: false`, zero production secrets or GitHub write tokens exposed to PR code.
- **Artifact preservation:** Uploads Playwright HTML reports, screenshots, diffs, and failure traces with `if: always()` (14-day retention).
- **Trusted enforcement path:** Operators enable `visual_verification.mode: enforce` via the Settings dashboard (`PUT /repos/{owner}/{name}/visual/config`, which takes precedence) or base-branch `.pragent.yaml` fallback, and configure branch protection / rulesets to require `Helios / Visual Verification` (published by the backend verification & approval paths and evaluated by the enforced merge gate; audited read-only by the Branch Protection Enforcement Assistant and never mutated without explicit `admin_authorized=True`).

---

## Infrastructure Prerequisites

| Capability | Prerequisite |
| --- | --- |
| Cloud sandbox visual capture | Connected `RevisionExecutor` wired into the verification pipeline **plus** `VERCEL_TOKEN` + `VERCEL_TEAM_ID` + `VERCEL_PROJECT_ID` (Vercel Sandbox) or `UPSTASH_BOX_API_KEY` (Upstash Box) |
| Object storage (recommended for production) | Cloudflare R2 or S3-compatible bucket: `HELIOS_R2_ENDPOINT`, `HELIOS_R2_BUCKET`, `HELIOS_R2_ACCESS_KEY_ID`, `HELIOS_R2_SECRET_ACCESS_KEY` (falls back to `HELIOS_VISUAL_ARTIFACT_DIR` local FS) |
| Authenticated artifact downloads | Standard tenant-scoped Bearer / Clerk session authentication on `GET /repos/{owner}/{name}/pulls/{pr_number}/visual/artifacts/{artifact_id}` (with optional HMAC signing helpers using `HELIOS_VISUAL_SIGNING_SECRET` / `BACKEND_API_TOKEN` for backend integrations) |
| Optional AI visual analysis | Configured LLM provider API key (`OPENROUTER_API_KEY`, etc.) with multimodal vision support |
| Local / CI Playwright execution | Node 22+, Playwright Chromium (`npx playwright install chromium`) |

---

## Remaining Limitations & Explicit Surface Boundaries

- **Mobile emulation vs real Safari / iOS:** Chromium mobile viewport emulation (`390×844`, `isMobile: true`, `hasTouch: true`) is explicitly labeled as Chromium mobile emulation — never as real Safari or native iOS verification. WebKit can be enabled via `browsers: [chromium, webkit]` where WebKit system dependencies are installed.
- **Desktop browser-rendered frontend vs native Tauri runtime:** Browser Playwright runs verify `desktop_browser_frontend` (React SPA routing, components, and UI state). Native Tauri/WebView IPC, Windows DPAPI vault, and OS-level APIs are explicitly reported as `desktop_tauri_native: not_tested_by_browser_runner`.
- **CodeSandbox browser execution:** Gated off by default (`HELIOS_CODESANDBOX_BROWSER_VERIFIED=1` required) until sandbox browser runtime, artifact extraction, and network isolation are verified in the target environment.
- **Automated accessibility scanning:** `axe-core` + keyboard/focus checks catch common regressions but do not establish comprehensive WCAG compliance; manual screen-reader and assistive-technology testing remains necessary for formal compliance audits.
- **Live cloud sandbox end-to-end capture:** Dual-revision cloud capture requires both live sandbox credentials and a connected `RevisionExecutor` in the API trigger path (`POST /repos/{owner}/{name}/pulls/{pr_number}/visual/verify` currently requires a connected executor and returns `INCOMPLETE` with infrastructure-unavailable status when none is wired); in local/CI environments, the dual-revision runner and Playwright engine execute directly against live local loopback servers (`127.0.0.1`).
