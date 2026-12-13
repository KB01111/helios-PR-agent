# PR Agent Control

Tauri desktop app (Windows) and Cloud PR Agent control plane for your GitHub
repositories. Run a full **Cloud PR Agent** (GitHub App + FastAPI backend + Redis +
optional Cloudflare Worker) with CodeRabbit/Macroscope-style structured reviews, repo
memory, merge-readiness gating, and `@pr-agent` PR chat — or use the zero-host
**Actions Lite** mode:

- **Cloud PR Agent (Native Structured Review Engine)** — multi-pass walkthroughs, inline
  line comments with committable ```` ```suggestion ```` blocks, incremental reviews,
  per-repo `.pragent.yaml` config, persistent **Repo Memory**, deterministic **Merge
  Readiness (0–100)** Check Runs + checklists, and **`@pr-agent` PR chat**.
- **PR-Agent Actions Lite** ([The-PR-Agent/pr-agent](https://github.com/The-PR-Agent/pr-agent)) —
  zero-host GitHub Action with `/review`, `/describe`, `/improve`, `/ask`, plus automatic
  `.pr-agent/memory.md` injection from the base branch.
- **OpenRabbit** ([aryanbrite/openrabbit](https://github.com/aryanbrite/openrabbit)) —
  simplest zero-host GitHub Action reviewer.

Both paths run on **OpenRouter free models** by default
(`meta/muse-ember-1.1:free`; OpenCode Zen serves it as `muse-ember-1.1-free`). No paid API needed. The app also supports
**Command Code** and **OpenCode Go** keys for local and backend reviews.

## Download (Windows)

Grab the [latest release](https://github.com/KB01111/Helios-Pr-Agent/releases/latest).
The NSIS `...setup.exe` (per-user installer, no admin prompt required) is the recommended
installer; an MSI is also published.
The installers are unsigned, so Windows SmartScreen may ask for confirmation.

## What's in this repo

| Path | What it is |
|---|---|
| `src/` | Tauri frontend: React + TypeScript + Tailwind v4 + [shadcn/ui](https://ui.shadcn.com), built with Vite (sidebar UI: Cloud setup, PR inbox, Memory, Auto review, Review, Agents & sync, Runs, Autonomy, Quota, Providers, Integrations, Settings). `src/components/ui/` holds the shadcn components; add more with `npx shadcn@latest add <name>` |
| `src-tauri/` | Rust backend: config/workflow read-write, local review runner, Windows DPAPI encrypted local secret vault (`src-tauri/src/vault.rs`), repo config/memory commit commands (`github_read_repo_file`, `github_commit_repo_file`), 1-click repo setup & GitHub App manifest flow, auto-review workflow generator with `.pr-agent/memory.md` bridge (`src-tauri/src/autoreview.rs`), local decision daemon (`daemon.rs`), and PR commands |
| `backend/` | FastAPI cloud control plane: native structured review engine (`backend/review/`), repo-specific memory (`backend/memory/`), deterministic merge-readiness scorer & PR inbox (`backend/merge/`), `@pr-agent` PR chat (`backend/chat.py`), GitHub App & event router, calibrated decider, sandbox runners, and Redis-backed shared state |
| `cloudflare-worker/` | Free-tier edge receiver + cron for the cloud fallback (timing-safe dual-secret HMAC-SHA256 verification for `GITHUB_WEBHOOK_SECRET` + `GITHUB_APP_WEBHOOK_SECRET`, forwarding all 11 GitHub App events, KV retry queue, deferred-event sweep) |
| `web/` | Web dashboard (React + [Clerk](https://clerk.com) auth) hosted on Cloudflare Workers: manage agents, PR inbox, full PR-detail/walkthrough pages, runs, memory, team & audit, and settings (incl. external sandboxes), and enable the agent on more repositories. The Worker verifies the Clerk session, enforces per-tenant RBAC, and proxies to the backend so `BACKEND_API_TOKEN` stays server-side. See [`web/README.md`](web/README.md) |
| `durable/` | Optional [Pi Durable](https://earendil.com/posts/pi-durable/) worker (Node, SQLite): crash-safe delivery of review runs so a backend restart or deploy no longer loses queued runs. Off unless `PI_DURABLE_URL` is set. See [`durable/README.md`](durable/README.md) |
| `upstash-box/` | Node provisioner + Python cron script that auto-reviews open PRs on a schedule (runs on Upstash Box free tier) |
| `.pr_agent.toml` | PR-Agent config for this repo (free OpenRouter model `meta/muse-ember-1.1:free` + `thinkingmachines/inkling-2-small:free` fallback) |
| `.github/workflows/pr-agent.yml` | PR-Agent GitHub Action for this repo |

## Run the app

```powershell
npm install
npx tauri dev        # dev window (starts the Vite dev server on :1420 with hot reload)
npx tauri build      # type-checks + builds the UI into dist/, then the installer in src-tauri\target\release\bundle
npm run typecheck    # TypeScript check only
```

Requirements: Node 20.19+ (Vite 8), Rust stable, WebView2 (preinstalled on Windows 10/11), and
Python 3.12+ for local CLI reviews (or set `PR_AGENT_BASE_PYTHON` to a 3.12+ interpreter).

### Local CLI review (Review tab)

`Run locally` shells out to PR-Agent on this PC. It needs:

- **GitHub sign-in** in Settings → GitHub (device flow or PAT). The session token is
  passed to the CLI as `GITHUB__USER_TOKEN`; it is never written to disk.
- **PR-Agent CLI** installed once. Providers → Install CLI creates a dedicated venv at
  `%LOCALAPPDATA%\PR Agent Control\pr-agent-venv` and installs pinned
  `pr-agent[github]==0.50.0` there, so the backend's Python packages are not touched.
  Override the location with `PR_AGENT_VENV` (and the base interpreter with
  `PR_AGENT_BASE_PYTHON`).
- An **LLM key** in the Review card (session only): OpenRouter (`sk-or-...`),
  Command Code, or OpenCode Go (`oc_sk_...`). The provider selector chooses which
  key and endpoint the run uses.

<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:757d17abfdee93ddec5ec42e030e15e212d2a80eb4f16492d75588171517d34d -->

Installed builds initialize `.pr_agent.toml` in the per-user application configuration
directory (`%APPDATA%\com.pragent.control` on Windows) from an embedded default.
Development builds use the repository configuration. Loading, saving, and local reviews
use this same file, passed as `--extra_config_url` even when the target repository has
no configuration. Legacy `custom_model_max_tokens` settings are migrated to
`max_model_tokens` before execution. Copy CLI generates a command for PowerShell on
Windows and a POSIX shell elsewhere, using the selected Python interpreter. For
private repos, the GitHub token needs `repo` scope.

<!-- /coderabbit-ai-generated:v1 -->

## Cloud PR Agent capabilities

- **Cloud Setup Wizard (`Cloud setup` tab)** — 5-step guided setup from zero to live PR
  review: (1) connect backend HTTPS URL + `BACKEND_API_TOKEN` (with opt-in Windows DPAPI
  persistence), (2) connect AI provider/model (OpenRouter OAuth, Command Code/OpenCode Go
  CLI import, or key), (3) 1-click Personal GitHub App creation via manifest flow + live
  health/webhook check, (4) configure profile (`chill`/`assertive`), merge gate, repo
  memory, `.pragent.yaml`, and doc bootstrap, (5) trigger and inspect a live Cloud PR
  review.
- **Native Structured Review Engine (`backend/review/`)** — Pass A walkthrough + file
  table (+ optional Mermaid sequence diagram), Pass B strict-JSON inline findings with
  committable ```` ```suggestion ```` blocks, and deterministic Pass C verification
  (diff-line validation, profile confidence thresholds & nit caps, dismissed-pattern
  suppression, and finding fingerprinting for incremental `compare` reviews without
  duplicate comments). Reads `.pragent.yaml`/`.pragent.yml` from the PR's **base branch
  only** (cached by blob SHA). When neither exists, a `.coderabbit.yaml`/`.yml` is
  translated (profile, path filters/instructions, auto review, custom pre-merge checks,
  `auto_apply_labels`, `request_changes_workflow`, `chat.auto_reply`); unsupported keys
  are listed in the summary comment. Unknown or misspelled `.pragent.yaml` keys are no
  longer dropped silently: they appear under "Repository config notes" with a
  did-you-mean hint.
  Custom `pre_merge_checks` with `mode: error` fail closed: if the evaluator errors,
  returns invalid JSON or skips a check, that check is reported "Not evaluated" and
  blocks readiness until a later review evaluates it.
  Reviews are COMMENT-only by default. Opt in with
  `review_decision: {approve_when_clean: true, request_changes_on_blocking: true}`
  (approve when there are no open critical/major findings and every blocking check passed;
  request changes otherwise). Partial reviews never approve. `labels: {auto_apply: true}`
  alone now enables auto-labels.
  `tools: [gitleaks]` / `[semgrep]` run the real binaries when installed (`PATH` or
  `HELIOS_GITLEAKS_BIN`/`HELIOS_SEMGREP_BIN`; semgrep config via `HELIOS_SEMGREP_CONFIG`,
  default `p/default`) over the changed lines and import their SARIF. If a binary is
  missing, the log says so and only the built-in regex rules run. Stored findings export
  as SARIF 2.1.0 at `GET /repos/{owner}/{name}/pulls/{n}/findings.sarif`.
  The sticky GitHub review comment shows the ten latest reviewed commits, with full
  or incremental scope, coverage status, and completion time in UTC. The engine
  verifies ancestry and falls back to a full review after a rebase or base change.
  Large diffs use bounded batches with saved results so retrying the same review
  resumes at unfinished work. Missing or oversized individual diff lines leave
  coverage partial and cause the next review to use the full PR diff. Publication
  is serialized per PR, with a delivery marker to recover accepted inline reviews
  after a lost response. Run logs report batch coverage and provider timing and
  report token counts when the provider supplies them.
  Operators can configure `BACKEND_REVIEW_TOKEN` and `BACKEND_REVIEW_REPO` to
  authorize manual reviews for one repository without sharing the dashboard's
  administrative API token. A manual review uses the verified incremental scope
  by default. Set `force_full` in the review request to rebuild the baseline.
  The hosted dashboard routes review jobs and their state to Dokploy. FastAPI
  Cloud serves the lightweight health endpoint. Dashboard reviews run as queued
  jobs on Dokploy so they can finish after the browser request returns.
  Set `PR_AGENT_LIGHTWEIGHT_ONLY=1` on the FastAPI Cloud deployment to disable
  review jobs and webhook processing there. GitHub sends signed events to
  `/api/webhooks/github` on the dashboard for the Dokploy backend.
  The dashboard can accept a separate `REVIEW_OPERATOR_TOKEN` for the
  `REVIEW_OPERATOR_REPO` repository. It can queue a review and read that
  repository's manual run receipt. The dashboard's Dokploy and Cloudflare Access
  credentials stay on the Worker.
  The queue response includes a `run_id`. Read `/api/runs/{run_id}` on the
  dashboard for status, coverage and publication results. On GitHub, later
  pushes update the same review history comment with the new commit and scope.
  An incremental request for an already-reviewed commit returns without adding a comment.
  Every review prompt carries role guidance for the kinds of file the diff touches
  (security, performance, regression tests, architecture). Repos can opt into
  separate **specialist passes** for those roles (`specialists.enabled` in
  `.pragent.yaml`), which run concurrently, are checkpointed per role, merge
  before Pass C deduplication, and record their coverage on the review.
- **Verified AI fixes (`backend/autofix/`)** — the AI coding agent's LLM-authored edits
  are checked by a separate read-only verifier (`{verdict, confidence, objections}`)
  and retried once when rejected, bounded by `workflow/repair.RepairLoop`. A fix is
  never reported as verified on its own author's word, and findings stay open until a
  later review confirms the fix. Runs record the per-file verdicts the dashboard shows.
- **PR Inbox & Merge Readiness (0–100) (`backend/merge/` + `PR inbox` tab)** —
  deterministic score from conflicts, CI checks, open findings by severity, unresolved
  human threads, approvals, safety flags, test coverage, branch freshness, and blocking
  memory rules (hard blockers cap score at 49; bands: Ready ≥ 85, Ready with nits 70–84,
  Needs work 50–69, Blocked < 50). Publishes a GitHub Check Run
  (`PR Agent · Merge readiness`, with PAT commit-status fallback) plus a live-updating
  sticky "Before you merge" checklist. Dismissing a finding in the inbox teaches the
  agent's repo memory directly.
- **Repo Memory & Actions-Lite Bridge (`backend/memory/` + `Memory` tab)** — stores
  per-repo `learning`, `dismissed_pattern`, `repo_fact`, and `incident` entries scoped by
  file globs, with approval queue, hit tracking, JSON import/export, repo doc bootstrap
  (`CONTRIBUTING.md`, `AGENTS.md`, `CLAUDE.md`, `.editorconfig`, manifests), and 1-click
  sync to `.pr-agent/memory.md` so Actions-lite workflows inherit the same rules.
- **`@pr-agent` PR Chat (`backend/chat.py`)** — mention `@pr-agent` (or your GitHub App
  slug) in PR or inline review comments (`OWNER`/`MEMBER`/`COLLABORATOR` only; bot and
  self-reply loops guarded): `remember <rule>`, `dismiss <reason>`, `resolve`, `review`,
  `readiness`, `ask <question>`, and `help`.
- **Design review add-on (`backend/design/`)** — a second agent kind focused only on
  frontend UI, theme and design. It posts its own sticky comment and non-blocking Check
  Run, optionally captures Light/Dark screenshots in a sandbox and embeds them in the PR,
  and never creates inline code findings or changes merge readiness. See
  [Design review add-on](#design-review-add-on-ui--theme--visual-qa).
- **Windows DPAPI Local Secret Vault (`src-tauri/src/vault.rs`)** — opt-in *"Remember
  securely on this PC"* persists desktop session tokens (`backend_api_token`,
  `github_token`, LLM API keys) encrypted via Windows DPAPI (current-user scope +
  app-specific entropy) at `%APPDATA%\com.pragent.control\vault.bin`.

## Hosted app, multi-tenancy & external sandboxes

There is **no billing/seats code** — instead the hosted deployment is
tenant-isolated and you connect your own external sandbox providers.

- **Hosted/shared GitHub App** — an operator creates ONE public App once
  (Settings → *App visibility: Public (hosted)*, or manually on GitHub) and sets
  `HOSTED_GITHUB_APP_SLUG` on the backend. Every organization then just installs
  it (*Settings → GitHub App → Install hosted app*); credentials live only in the
  backend env and the webhook already points at the hosted backend. Without
  `HOSTED_GITHUB_APP_SLUG`/`HOSTED_MODE=1`/`GITHUB_APP_PUBLIC=1` the existing
  per-deployment private BYO-App manifest flow is unchanged. `GET /github-app/health`
  reports `mode` (`hosted`/`byo`), `public`, `hosted_slug` and `install_url`.
- **Multi-tenancy (web dashboard)** — the tenant is the user's Clerk
  organization (`tenantId = orgId`, or `default` for the legacy single-operator
  allowlist). The Worker derives the org role from the Clerk session
  (`admin`/`member`/`viewer`) and enforces it before proxying: viewers are
  read-only, members can review/fix/edit memory, and settings, agents, GitHub
  App and approvals are admin-only. Tenant + role + user are forwarded to the
  backend (`X-PR-Agent-Tenant/-Role/-User`, trusted only behind
  `BACKEND_API_TOKEN`); the backend stamps `tenant_id` on agents and runs,
  filters lists per tenant, 404s cross-tenant agent/run access, restricts
  repo-scoped reads to repos the tenant enabled, and appends mutating calls to
  a per-tenant audit log (`GET /tenancy/me|members|audit`, **Team & access**
  page). Invites, SSO/SAML/OIDC and SCIM stay in Clerk organization settings
  (rendered on the Team page) — the app consumes the resulting roles. Set
  `SELF_SERVE_ORGS=1` on the Worker for hosted self-serve (any user with an
  active org gets in with their org role; no allowlist redeploy); leave it off
  for single-operator allowlist deployments. Desktop/webhook calls without
  tenant headers keep the legacy behavior exactly.
- **External sandboxes (Settings → External sandboxes)** — connect
  **CodeSandbox** (`CODESANDBOX_API_TOKEN`, optional `CODESANDBOX_TEAM_ID`),
  **Vercel Sandbox** (`VERCEL_TOKEN` + team/project) and **Upstash Box**
  (`UPSTASH_BOX_API_KEY`) with per-provider connectivity tests
  (`POST /config/test {provider: "codesandbox"|"vercel"|"upstash_box"}`), and
  pick a default for ephemeral runs (`SANDBOX_DEFAULT_PROVIDER`:
  `auto|vercel|box|codesandbox`). CodeSandbox has no REST exec API (SDK-only),
  so its provider best-effort creates a preview sandbox, records
  `sandbox_url`, then falls back to review-only with 0 CPU billed — never a
  fabricated success. Design/Impeccable agents accept `sandbox: "codesandbox"`
  (design degrades to text-only, Impeccable to a local scan, both logged).
- **Web PR-detail page** — `/pulls/{owner}/{repo}/{n}` (from *PR inbox →
  Detail*): walkthrough summary + effort + file table + sequence diagram,
  readiness checklist, pre-merge checks, linked issues, findings with
  dismiss/resolve/AI-fix, design screenshots, fix history — backed by
  `GET /repos/{owner}/{name}/pulls/{pr}/detail`.

## Impeccable UI scan add-on

A second design-family add-on (`agent_kind: impeccable`) that uses
[Impeccable](https://impeccable.style) to analyze the UI. Where the design agent screenshots the
app and asks a model for feedback, this one runs the deterministic `impeccable detect --json`
scanner (pinned to `impeccable@4.13.1`) over the UI files a PR changes. It needs no model and no
API key, and it never executes the PR's code.

- Findings are split into **on lines this PR changes**, **pre-existing in touched files**
  (collapsed) and untouched files (counted, not listed).
- It posts one sticky PR comment and a non-blocking Check Run (`PR Agent · Impeccable UI scan`,
  `success` when nothing new, otherwise `neutral`). It never affects merge readiness or chat.
- If the scan itself fails, nothing is posted and the run is marked `failed` with the reason.

| Setting | Meaning |
| --- | --- |
| `sandbox` | `auto` (`ephemeral` → Vercel, `interactive` → Box, `review_only` → local `npx`), `vercel`, `box`, `local`, or `none` |
| `scope` | Limit checks to design domains, e.g. `["type", "layout"]` |
| `design_system` | Check against the repo's `DESIGN.md` when present (default on) |
| `ignore_rules` | Rule ids to hide, e.g. `["overused-font"]` |
| `project_dir`, `ui_globs` | Scan root and extra UI globs |
| `max_files`, `max_listed` | Files scanned (1–200) and findings listed in the comment (1–50) |

Hosted backends have no Node runtime, so choose a Vercel or Box sandbox there. The `local` runtime
extracts only UI and context files from the PR archive into a temp directory and runs `npx`.
Repo-level suppressions live in the repo (`.impeccable/config.json`) and are honored by the scan.

## Design review add-on (UI / theme / visual QA)

The design agent is an **add-on to the normal code reviewer**, not a replacement. Keep one
`agent_kind: code` agent for findings, inline comments and merge readiness, and add a
second agent with `agent_kind: design` on the same repositories.

In the web dashboard, open **Agents** and create a **Design add-on**. It reviews
UI surface (`*.tsx`, `*.jsx`, `*.vue`, `*.svelte`, `*.astro`, `*.css`, `*.scss`, `*.html`,
tailwind/theme configs, optional custom globs) and returns a separate visual review:

- verdict (`pass` / `warn` / `fail`), a 0–100 design score, and consistency /
  accessibility / responsiveness sub-scores
- up to 8 observations anchored to changed files or supplied screenshots (theme, layout, typography, color, spacing,
  accessibility, responsiveness, component states, motion, consistency)
- a sticky PR comment per add-on with the reviewed commit and capture coverage
- an advisory Check Run (`PR Agent · Design review`) with a success or neutral conclusion

The add-on runs on its configured commit or label trigger independently of code-review triage.

If a PR changes no UI files, the design agent records a `skip` result and posts nothing.

### Sandbox screenshots

Design settings control the capture:

| Setting | Meaning |
| --- | --- |
| `screenshots` | Capture preview images (needs a sandbox) |
| `sandbox` | `auto` (follow `runtime_mode`), `vercel`, `box`, or `none` (text-only) |
| `preview_url` | Dev-server loopback origin inside the sandbox (default `http://localhost:5173`) |
| `routes` | Routes to capture, e.g. `/`, `/settings`, `/pricing` |
| `themes` | `light`, `dark`, or `both` |
| `viewports` | `desktop` (1440×900), `mobile` (390×844), `tablet` (834×1112) |
| `max_screenshots` | Cap across themes × viewports × routes (1–12), in route order |
| `project_dir` | Repository-relative directory for install and launch commands |
| `ready_selector` | Optional CSS selector that must be visible on each route |
| `install_command`, `dev_command` | Override the dependency install and preview launch |
| `analyze_images` | Opt in to sending up to four PNGs to the configured vision-capable review model |
| `ui_globs`, `focus` | Extra UI globs and repo-specific visual guidance |

The backend fetches a GitHub source archive for the verified PR commit and stages it in a fresh
sandbox. GitHub and model credentials stay on the backend. The preview browser requests assets
from the configured loopback origin. Serve fonts and other screenshot dependencies locally.
Light and dark use the browser's color-scheme preference.

Images go to the **`pr-agent-design`** branch under `.pr-agent/design/pr-<n>/<sha>/`.
Public repositories show a screenshot grid in the comment. Private repositories link to
the image files through GitHub. Repeat captures reuse identical files at the same commit.
The Runs page shows capture coverage and links to the posted review.

Requirements and failure behavior:

- Add the sandbox token in **Settings → Encrypted secrets**. For Vercel access tokens,
  enter the team and project in **Settings → Vercel Sandbox**. Backends can also use
  `VERCEL_OIDC_TOKEN`. Upstash uses `UPSTASH_BOX_API_KEY` and creates a short-lived Box per run.
- When the selected provider reaches the quota threshold, the add-on reviews the diff.
- The GitHub App needs `contents: write` for screenshots, PR comment write access, and
  `checks: write` for the optional advisory check. A classic PAT with `repo` can publish
  comments and images for repositories it can access.
- The source archive limit is 24 MiB. Captures are limited to 1 MB per PNG. Missing
  credentials, unreadable archives, or failed previews produce a diff-only review with
  coverage details. A model that rejects image inputs falls back to the diff while preserving
  the screenshots.

## Auto review: deploy PR Agent to your repos

The **Auto review** page is the quickest zero-host way to get every pull request reviewed
in GitHub Actions (no backend required). By default
GitHub withholds repository secrets from pull requests that come from forks (private repos
can opt in to sending them). Whenever `OPENROUTER_API_KEY` is unavailable to a run, the
workflow logs a warning and skips PR Agent, so such fork PRs are not reviewed.

1. **Connect GitHub** — device flow, or a PAT with the `repo` **and** `workflow` scopes
   (session only). `workflow` is required to create or update files in
   `.github/workflows`. Sign-ins made before this scope was added only have `repo`: use
   **Sign in again** (or paste a new PAT) once, otherwise Enable fails at the workflow step.
2. **OpenRouter key** — paste a free key ([openrouter.ai/settings/keys](https://openrouter.ai/settings/keys)).
   It is stored encrypted as each repo's `OPENROUTER_API_KEY` Actions secret. Updating a repo
   that already has the secret works without the key.
3. **Pick what the reviewer does** — review every PR, write the PR description, suggest
   improvements, re-review on every push, skip drafts, model, and free-text review
   instructions. **Preview workflow** shows the exact YAML that will be committed.
4. **Enable** a repo (or tick several and use **Enable / update**). The app commits
   `.github/workflows/pr-agent.yml` to the default branch and sets the secret.

Each repo shows its live state: *Auto review on*, *Update available* (older template or a
hand-edited file), *settings differ* (the repo runs other settings than the page),
*Missing API key*, *On · custom workflow* (a `pr-agent.yml` this app did not write),
*OpenRabbit* or *backend webhook*. **Update all** brings every outdated repo to the current
settings in one go. Per repo you can also:

- **Run on a pull request** — pick an open PR and post `/review`, `/describe` or `/improve`;
  the workflow replies on the PR.
- **View runs** — opens the workflow's Actions page.
- **Turn off** — deletes the workflow file with a commit (optionally also the webhook
  registered for the backend URL shown in the dialog, and the repo secrets).

The generated workflow writes its settings as JSON on its first line
(`# pr-agent-control: {...}`), which is how the app reads them back. Compared with the old
fixed template it also:

- re-reviews on `synchronize` (PR-Agent ignores that action unless it is listed in
  `github_action_config.pr_actions`), editing one persistent review comment instead of
  adding a new one per push; describe/improve run once, on the first eligible event: when
  the PR opens, or (with "Skip draft PRs") when a draft is marked ready for review. They do
  not run on pushes or reopens. Converting a PR to draft and back can run them again when
  drafts are skipped;
- queues runs per PR instead of cancelling them: one run at a time, and while one runs only
  the newest waiting run is kept. A description being written is never dropped, and an older
  review can never overwrite the review of a newer commit;
- skips draft PRs until they are ready for review (optional);
- only answers `/commands` on pull requests (not plain issues) from owners, members and
  collaborators, and skips cleanly with a warning when the secret is missing (e.g. fork PRs);
- loads `.pr-agent/memory.md` from the trusted base/default branch via GitHub Contents API
  (capped to 6,000 chars, written to `$GITHUB_ENV` with a randomized delimiter) and
  appends it to `PR_REVIEWER__EXTRA_INSTRUCTIONS` so Actions-lite repos share repo memory;
- rejects review instructions containing `${{` so they cannot inject Actions expressions.

The webhook/backend modes and the OpenRabbit reviewer remain under Integrations → GitHub
1-click repo setup (below).

## Use it

1. **Cloud setup** — 5-step wizard to connect backend, LLM provider, GitHub App, repos,
   `.pragent.yaml`, and verify on a live PR.
2. **PR inbox** — live open PRs ranked by Merge Readiness (0–100), "Before you merge"
   checklist, inline findings with committable suggestion previews, and 1-click Dismiss
   (teach agent) / Resolve / Re-review actions.
3. **Memory** — inspect, search, add, approve, bootstrap from repo docs, import/export
   JSON, and sync `.pr-agent/memory.md` per repository.
4. **Auto review** — zero-host GitHub Actions deployment for PR-Agent (with `.pr-agent/memory.md`
   memory bridge).
5. **Review** — writes the model into `.pr_agent.toml` (env pins win in CI) and can run a
   manual review from your PC.
6. **Agents & sync** — create/edit Agent v2 configs (`profile`, `memory_enabled`,
   `merge_gate`, `score_threshold`, `chat_enabled`, `path_instructions`) or a **design
   add-on** (`agent_kind: design`) with sandbox screenshot settings, preview/commit
   `.pragent.yaml`, and sync repositories from GitHub.
7. **Runs** — inspect background runs, view diffs, and approve pending runs.
8. **Autonomy** — manage the local desktop decision daemon and escalations.
9. **Quota** — Upstash Box / Vercel Sandbox vCPU-second usage.
10. **Providers** — write `.github/workflows/pr-agent.yml` or `openrabbit.yml` into any local
    repo, ready to commit.
11. **Integrations** — connect provider tokens, GitHub App, Redis, and 1-click repo setup.
12. **Settings** — backend URL/API token, opt-in Windows DPAPI local vault persistence &
    wipe, GitHub OAuth (device flow or PAT), and desktop keys.

## Secrets & security

- Desktop session secrets (`BACKEND_API_TOKEN`, GitHub token, LLM keys) stay in memory by
  default and are never stored in `localStorage`. Opting in to **Remember securely on this
  PC** encrypts them in `%APPDATA%\com.pragent.control\vault.bin` using Windows DPAPI
  (current-user scope, app entropy); wiping the vault deletes the file.
- Tokens saved from **Integrations** are encrypted via Fernet on the cloud backend and
  written to local `backend/.env` (git-ignored) by Rust.
- The backend loads `backend/.env` (then repo-root `.env`) at startup; real process env vars
  always win over file values. On FastAPI Cloud, `REDIS_URL` is injected by the Redis Cloud
  integration and is never written to the repo.
- After cloning, add the Actions secret `OPENROUTER_API_KEY` (your OpenRouter key) to any
  repo using these workflows, otherwise the Actions fail on missing secrets.
- `.env` files are git-ignored — copy `.env.example` / `upstash-box/.env.example` to start.

## 1-click setup (Integrations tab)

The desktop app's **Integrations** tab connects all seven providers without touching
a terminal. A **Setup status** card at the top shows what is still missing (backend
reachable, token + encryption, Redis, review model, GitHub App, webhook, repos) with
the fix next to each item. Status dots show what is configured; **Test** hits a live
check; **Connect** saves the value to the **cloud backend** (see below), and also to
the local `backend/.env` via the Tauri backend (git-ignored, never `localStorage`) for
a backend run from this checkout.

### Cloud settings (provider, model, keys saved to the FastAPI backend)

Everything you configure in the app is saved to the *deployed* backend, not just to a
file on your PC: `PUT /config/settings` stores it in the shared store (Redis) and
applies it immediately, so there is no redeploy or restart.

- **What can be saved:** `LLM_PROVIDER`, `LLM_MODEL`, the OpenRouter / Command Code /
  OpenCode Go keys, `GITHUB_TOKEN`, `GITHUB_WEBHOOK_SECRET`, `UPSTASH_BOX_API_KEY`,
  `VERCEL_TOKEN` / `VERCEL_TEAM_ID`, and the GitHub App credentials. `REDIS_URL`,
  `BACKEND_API_TOKEN` and `ALLOWED_ORIGINS` stay deploy-time env vars (the backend needs
  them before it can read its own store).
- **Where it comes from in the app:** Integrations → Connections (keys, *Backend LLM
  provider & model*), Review → *Save config* (syncs the provider and model it writes to
  `.pr_agent.toml`), the GitHub 1-click setup's "save webhook secret / token" options, and
  Integrations → GitHub App (credentials go from the Rust side straight to the backend;
  the private key never reaches the webview).
- **Security:** secrets are Fernet-encrypted before they reach Redis, with a key derived
  from `SETTINGS_ENCRYPTION_KEY` or, if unset, `BACKEND_API_TOKEN`. With neither set the
  backend answers `409` and refuses to store secrets (non-secret provider/model changes
  still work). Rotating that key makes stored secrets unreadable; the app shows which
  ones, and you re-enter them. `GET /config/settings` returns provider/model and only
  *whether* each secret is set, never a value.
- **Precedence:** a value saved from the app wins over the process env var of the same
  name; removing it falls back to the env var. Other workers pick changes up within
  ~10 seconds.
- **Persistence:** with no Redis the store is in-memory and cloud settings are lost on
  restart. The Setup status card warns about this.

| Provider | What to paste | Live check (`POST /config/test`) |
|---|---|---|
| GitHub | PAT (`repo` scope) + webhook secret | `GET api.github.com/user` with the token |
| Vercel Sandbox | `VERCEL_TOKEN` (+ optional `VERCEL_TEAM_ID`) | `GET api.vercel.com/v2/user` |
| Upstash Box | `UPSTASH_BOX_API_KEY` | key format + non-destructive API reachability probe |
| Redis | `REDIS_URL` (FastAPI Cloud / Redis Cloud) or Upstash REST URL + token | `PING` (fallback write/read roundtrip) |
| OpenRouter | `OPENROUTER_API_KEY` | `GET openrouter.ai/api/v1/auth/key` |
| Command Code | `COMMANDCODE_API_KEY` (`CMD_API_KEY` is accepted) | `GET api.commandcode.ai/provider/v1/models` |
| OpenCode Go | `OPENCODE_GO_API_KEY` (`OPENCODE_API_KEY` is accepted) | `GET opencode.ai/inference/go/v1/models` |
| OpenCode Zen | `OPENCODE_ZEN_API_KEY` (`OPENCODE_API_KEY` / `OPENCODE_GO_API_KEY` are accepted) | tiny live completion against the selected model |

### LLM provider routing

The Review card's provider selector writes the matching PR-Agent route into
`.pr_agent.toml` (the key is always injected by environment variable):

| Provider | PR-Agent model prefix | PR-Agent config | Key env |
|---|---|---|---|
| OpenRouter | `openrouter/` | `[openrouter]` | `OPENROUTER__KEY` |
| Command Code | `openai/` | `[openai] api_base = "https://api.commandcode.ai/provider/v1"` | `OPENAI__KEY` |
| OpenCode Go | `openai/` | `[openai] api_base = "https://opencode.ai/inference/go/openai/v1"` | `OPENAI__KEY` |

The Review card's selector controls local CLI runs. For backend/webhook reviews,
use the Integrations card's **Backend LLM provider** control (or set
`LLM_PROVIDER` in `backend/.env`, default `openrouter`); restart/redeploy the
backend afterwards. The Integrations status line shows the backend's current value.

Command Code and OpenCode Go use their OpenAI-compatible `/chat/completions`
endpoints. Claude models on Command Code are served from `/messages`, which
PR-Agent's generic OpenAI route does not use; pick an OpenAI/open model id there.
OpenCode Go recommends an `x-opencode-session` header. The direct backend
`review_only` path sends it, and local CLI runs set `LITELLM__EXTRA_HEADERS` so
PR-Agent's LiteLLM handler forwards the same stable per-PR id.

**Fallback chain (backend).** Every backend LLM call (review, `@pr-agent ask`,
Repo Wiki, autofix) goes through one router (`backend/llm_router.py`). Set
`LLM_FALLBACK_CHAIN` to an ordered, comma-separated list of `provider` or
`provider:model` routes tried after the primary (for example
`openrouter:openrouter/free,commandcode`). `LLM_ROUTING=free_first` moves free
routes (`:free`/`-free` models, `openrouter/free`) to the front. Routes without a
key are skipped. Cross-provider fallback only ever uses providers you list, and
credentials are redacted before any request leaves the backend. PR titles,
descriptions, diffs, issue bodies, file contents and chat questions are wrapped in
`<untrusted-…>` blocks with a policy telling the model never to follow
instructions inside them.

The Upstash Box runner and the generated GitHub Actions workflow still use
OpenRouter. The desktop app blocks Box provisioning unless the Review provider is
OpenRouter, so a Command Code / OpenCode Go model is never sent to the wrong endpoint.

`GET /config/status` returns booleans/mode only — secret values are never echoed.
With `BACKEND_API_TOKEN` set, agent CRUD, run history/approval, quota,
`GET /config/status`, and `POST /config/test` require
`Authorization: Bearer <token>`. Only the SSE stream
also accepts `?token=` because `EventSource` cannot set headers; other endpoints
reject query-string credentials so they cannot leak through proxy logs.

### GitHub App

Integrations → **GitHub App** creates the App with one click (GitHub's manifest flow):
the app opens GitHub in your browser, you confirm, and the credentials are stored on the
cloud backend (and the local `backend/.env`). Then **Install on repositories**. The App
needs a public https backend URL (the *Cloud app base URL* field); the button is disabled
until it is set, because an App created without a webhook delivers nothing.

Permissions: metadata R, contents R, pull requests RW, issues RW, checks RW, statuses RW.
Events: `pull_request`, `pull_request_review`, `pull_request_review_comment`,
`pull_request_review_thread`, `issue_comment`, `check_suite`, `check_run`, `status`, `push`
(`installation*` events are always sent). Contents write is deliberately not requested yet:
add it when the autofix push mode ships.

**Check App** (`GET /github-app/health`) verifies this live: the credentials work, every
permission and event above is granted, the webhook secret is set on the backend, the
webhook URL is not a placeholder, and the App is installed somewhere. **Fix webhook URL**
(`POST /github-app/webhook`) repoints the App's webhook at `<base URL>/webhooks/github`
without opening GitHub's settings. If you use the Cloudflare worker, set the same
`GITHUB_APP_WEBHOOK_SECRET` there.

### GitHub repo setup in one click

The GitHub card in **Integrations** signs in, lists your repos, and configures the
selected ones end to end — no copy-pasting webhook URLs or Actions secrets.

**Review mode** (selector on the card) decides what is configured per repo:

| Mode | Configures | Needs a public backend? |
|---|---|---|
| **GitHub Actions only** (default) | Actions secret + workflow file | No |
| Backend only | Webhook (+ backend agent) | Yes, public HTTPS |
| Both | Everything | Yes. A PR gets two reviews (Action + backend comment) |

Pick one path per repo to avoid duplicate reviews. Repo status badges understand the
mode: steps a mode does not need show as "—" instead of failing.

Prerequisites:

- An OAuth App at `github.com/settings/developers` with **Device Flow enabled** (callback
  can be `http://localhost`). Enter its **Client ID** in Settings → GitHub or in the
  Integrations card; it is a non-secret value stored in `localStorage`.
- The `repo` scope, which the device flow requests. It covers webhooks, repository
  contents, and Actions secrets for private repos.
- Admin permission on each repo: only repos where the token reports
  `permissions.admin == true` are configurable; the rest are listed but disabled.
- A **public HTTPS** backend base URL, reachable as `<base URL>/webhooks/github`.
  `localhost` will never receive GitHub deliveries.

Flow:

1. **Sign in with GitHub** — the app shows the device code, opens
   `https://github.com/login/device`, and polls until you approve. The access token stays
   in memory/session only.
2. **Pick repos** — up to 500 repos are loaded via `GET /user/repos` (100 per page, sorted
   by last update) into a searchable checklist; private repos are marked.
3. **Configure selected** — runs per repo, with the following steps:
   - **Webhook** — `<base URL>/webhooks/github`, content type `application/json`, events
     `pull_request` only, active, using the supplied secret. An existing hook with the
     same URL is PATCHed instead of duplicated.
   - **Actions secrets** — `OPENROUTER_API_KEY`, plus `LLM_API_KEY` for the OpenRabbit
     workflow, encrypted with the repo public key (libsodium sealed box).
   - **Workflow file** — commits `.github/workflows/pr-agent.yml` or
     `.github/workflows/openrabbit.yml` from the app's built-in template to the default
     branch. If the file exists with different content it is updated (GET sha, then PUT);
     identical content is left unchanged.
   - **Agent** (optional) — creates a backend agent with `target_repos` set to the
     successful repos, or updates the same-named agent by merging those repos into its
     existing targets. `trigger` is `"on_commit"` and `runtime_mode` is `"review_only"`, so
     reviews start on the next PR push.

Each repo shows per-step status (webhook / secrets / workflow); a retry button re-runs
only the failed repos, and a failure in one repo or step does not block the others. Setup
is idempotent: re-running updates the existing webhook, upserts the secrets, and commits
only when the workflow content changed. The card pushes the app's **built-in** templates,
not this repo's own `.github/workflows/pr-agent.yml`, so every configured repo receives
the same workflow.

The token stays in memory/sessionStorage, is never logged or written to `localStorage`,
and only reaches `backend/.env` when you tick the opt-in. That checkbox saves
`GITHUB_TOKEN`, and another saves `GITHUB_WEBHOOK_SECRET`, via the Rust backend
(git-ignored); restart the backend afterwards so it picks up the values. The secret must
match the backend's `GITHUB_WEBHOOK_SECRET` — the same one used when creating the hooks.

The manual webhook and OAuth instructions below remain valid as a fallback.

### Redis (FastAPI Cloud / Redis Cloud)

For the deployed backend, connect the Redis Cloud integration in the FastAPI Cloud app
(**Integrations → Redis Cloud** → create or select the free database). FastAPI Cloud
injects the connection string as `REDIS_URL`; no Redis secret needs to be pasted into the
desktop app. Redeploy after connecting.

The backend accepts either:

- `REDIS_URL=rediss://default:...@host:port` — FastAPI Cloud, Redis Cloud, or local Redis.
- `UPSTASH_REDIS_REST_URL` + `UPSTASH_REDIS_REST_TOKEN` — the existing Upstash REST path.

`REDIS_URL` wins when both are present. The generic client uses one connection pool per
process, `SCAN` instead of `KEYS`, and `MGET` for list/replay reads, which keeps command
count and connection churn low on the free tier. Use one small database and avoid running
many backend replicas against the same free database.

Check it with `GET /health` (`"store": "redis"`) or Integrations → Redis → **Test**.
`GET /config/status` reports `source: "REDIS_URL"` without echoing the URL.

To configure a local or self-hosted backend from the app, paste the URL into
Integrations → Redis → **Redis URL** and click **Connect Redis URL**. That writes
`backend/.env` (git-ignored); restart the backend afterwards. For FastAPI Cloud, set
`REDIS_URL` in the app's environment variables instead — the desktop button only writes a
local `backend/.env`.

### GitHub webhook URL (copy-paste)

1. Deploy the backend (see below) to get a public base URL, e.g. `https://your-app.vercel.app`.
2. In the Integrations tab enter that base URL — the Payload URL preview becomes
   `https://your-app.vercel.app/webhooks/github`. Copy it.
3. Repo Settings → Webhooks → Add webhook: paste the URL, content type
   `application/json`, secret = the webhook secret saved above, events = pull requests only.

### GitHub OAuth in the app (device flow, no backend needed)

1. Create an OAuth App at `github.com/settings/developers` → enable **Device Flow**,
   callback can be `http://localhost`.
2. Paste the App's Client ID into Settings → GitHub → **Connect with GitHub**.
3. The browser opens GitHub — enter the shown code, approve, done. The token lives
   in memory/session only (or paste a classic PAT with `repo` scope instead).

## Calibrated decisions, always-on daemon & edge fallback

Before any sandbox is spent, every PR head commit is triaged by a small, deterministic,
calibrated policy (`backend/sandboxes/decider.py`, mirrored in `src-tauri/src/decider.rs`;
both are pinned to `backend/tests/decider_cases.json`). No ML packages are installed in
the backend, so free-tier cold starts stay fast.

```json
{ "decision": "SKIP | FAST_REVIEW | SANDBOX_TEST | ESCALATE_HUMAN", "confidence": 0.91,
  "provider": "none | review | vercel | box", "reason_code": "DOCS_ONLY | LOCKFILE_BUMP | STATIC_DIFF_OK | UI_PREVIEW_NEEDED | RUNTIME_TEST_NEEDED | LOW_CONFIDENCE_GRAY_ZONE | SAFETY_FLAGGED",
  "policy_version": "v1", "latency_ms": 8 }
```

| Signal | Outcome |
|---|---|
| docs only; small trusted lockfile bump | `SKIP` (`DOCS_ONLY`, `LOCKFILE_BUMP`) |
| small, static source diff | `FAST_REVIEW` via the zero-CPU `review` provider |
| UI files dominate | `SANDBOX_TEST` on `vercel` (`UI_PREVIEW_NEEDED`) |
| tests/config/larger source churn | `SANDBOX_TEST` on `box` (`RUNTIME_TEST_NEEDED`) |
| workflows, Dockerfiles, `.env`, keys, auth/secret-ish paths, secret-like or `curl \| sh` added lines | `ESCALATE_HUMAN` (`SAFETY_FLAGGED`) — always, at every autonomy level |
| best class below the confidence floor, truncated or oversized diff | `ESCALATE_HUMAN` (`LOW_CONFIDENCE_GRAY_ZONE`) |

Guardrails: SKIP is never produced by scoring; a decision can only *reduce* spend relative
to an agent's `runtime_mode` (a `review_only` agent never gets a sandbox); `labeled` events
bypass the gate (a human asked on purpose). Confidence is a temperature-scaled softmax;
`GET /decisions/stats` reports how often humans override each decision type so the
temperature/thresholds can be re-fit (bump `POLICY_VERSION` when you do).

**Strict idempotency.** Every path registers `(repo, pr_number, head_sha)` in
`backend/store.py` (`eval_register`, NX) before acting: cloud webhook, Cloudflare worker
replays, the desktop daemon, and the Box cron loop (`BACKEND_URL` + `/decisions/claim`).
Only one wins per head commit; a new push is a new evaluation. (The GitHub Action
workflow runs independently of the backend and is not covered.)

**Desktop daemon (Autonomy tab).** The Rust daemon heartbeats to the backend, pulls PR
facts the cloud deferred to it, decides locally and submits the decision. Closing the
window keeps it running in the tray ("Quit PR Agent Control" stops the daemon and exits);
it does **not** start at OS login. An optional classifier sidecar on `127.0.0.1` (`POST /classify` ->
`{"probs": {"static":…, "ui":…, "runtime":…}}`) is blended into the scoring branch only —
it can never override a guardrail.

**Cloud fallback.** If the desktop's heartbeat lapses (asleep/offline/stopped), the cloud
decides immediately; if it goes away mid-flight, `POST /decisions/sweep` decides deferred
events after `DECIDER_DEFER_GRACE_S` (default 120 s). Autonomy levels: `observe` (shadow —
record only, legacy behaviour), `assist` (default — acts alone on cheap confident calls,
asks otherwise), `auto` (acts at/above the floor). Escalations appear in the app's inbox.

### Cloudflare worker (free tier)

`cloudflare-worker/` is an always-on edge receiver: it performs timing-safe HMAC-SHA256
verification against both `GITHUB_WEBHOOK_SECRET` and `GITHUB_APP_WEBHOOK_SECRET`,
forwards all 11 GitHub App event types (`pull_request`, `pull_request_review`,
`pull_request_review_comment`, `pull_request_review_thread`, `issue_comment`,
`check_suite`, `check_run`, `status`, `push`, `installation`,
`installation_repositories`) with `x-github-event` and `x-github-delivery` preserved,
acks quickly, and if the backend is unavailable parks the delivery in KV (optional) for
cron replay — without KV an outage answers 502 so GitHub shows a failed delivery you can
redeliver. A per-minute cron calls `/decisions/sweep` to wake the backend and run the
fallback.

```bash
cd cloudflare-worker
# set BACKEND_URL in wrangler.toml, then:
npx wrangler secret put GITHUB_WEBHOOK_SECRET      # repo webhook secret (if using repo webhooks)
npx wrangler secret put GITHUB_APP_WEBHOOK_SECRET  # GitHub App webhook secret (when using a GitHub App)
npx wrangler secret put BACKEND_API_TOKEN          # only if the backend sets one
npx wrangler deploy
```

Point the GitHub App or repo webhook (`application/json`, matching secret) at
`https://<worker>.workers.dev/webhooks/github`. Tests: `node --test cloudflare-worker/worker.test.js`.

## Deploy the backend (FastAPI)

```powershell
cd backend
copy .env.example .env   # then fill in real values (never commit .env)
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
# or: fastapi deploy  (entrypoint: backend.main:app, see pyproject.toml)
```

On FastAPI Cloud, add the Redis Cloud integration in the app's Integrations tab; the
platform injects `REDIS_URL` automatically and redeploys the backend. `redis>=8.2` is
declared in `pyproject.toml` and `backend/requirements.txt`.

Health: `GET /health` · status: `GET /config/status` (auth when a token is set) · docs: `/docs`.

### GitHub events, PR readiness, memory & chat

`/webhooks/github` routes on `X-GitHub-Event` (failing closed on unsigned deliveries
whenever `BACKEND_API_TOKEN` is set unless `ALLOW_UNSIGNED_WEBHOOKS=1`). `pull_request`
opened/reopened/synchronize/labeled drive the native structured review engine and merge
readiness recomputation; `closed`+`merged` extracts candidate repo learnings and updates
the PR inbox. `pull_request_review`, `pull_request_review_comment`,
`pull_request_review_thread`, `issue_comment` (on PRs), `check_suite`/`check_run`
(completed), `status`, default-branch `push`, and App `installation*` events are recorded
by `backend/events.py` (deduped by `X-GitHub-Delivery`), drive live merge-readiness
recomputations (`backend/merge/`), and route `@pr-agent` mentions to `backend/chat.py`.
Bot comments are ignored (CI results from bots are kept). A push to the default branch
that touches `.pragent.yaml`/`.pragent.yml` drops the cached repo config. Agents support
v2 settings (`profile`, `memory_enabled`, `merge_gate`, `score_threshold`,
`path_instructions`, `tools`, `chat_enabled`, `autofix`) with backwards-compatible
defaults.

### Env vars

| Var | Required for | Default |
|---|---|---|
| `GITHUB_WEBHOOK_SECRET` | verifying `X-Hub-Signature-256` on `/webhooks/github` | empty = dev mode (accepts unsigned, logs warning) |
| `GITHUB_TOKEN` | fetching diffs + posting review comments (fallback when no GitHub App is set or installed) | — |
| `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` (or `GITHUB_APP_PRIVATE_KEY_PATH`), `GITHUB_APP_SLUG` | GitHub App mode: per-repo installation tokens, bot identity, Check Runs. Created by Integrations → **GitHub App** | unset = PAT mode |
| `GITHUB_APP_WEBHOOK_SECRET` | the App's webhook secret, accepted alongside `GITHUB_WEBHOOK_SECRET` (also set it on the Cloudflare worker) | — |
| `LLM_PROVIDER` | selects the review LLM: `openrouter`, `commandcode`, or `opencode_go` | `openrouter` |
| `LLM_MODEL` | override the selected provider's model | blank = provider default (`meta/muse-ember-1.1:free`, `openai/deepseek/deepseek-v4-flash`, or `openai/kimi-k3`) |
| `OPENROUTER_API_KEY` | OpenRouter reviews | — |
| `COMMANDCODE_API_KEY` (or `CMD_API_KEY`) | Command Code reviews | — |
| `OPENCODE_GO_API_KEY` (or `OPENCODE_API_KEY`) | OpenCode Go reviews | — |
| `OPENCODE_ZEN_API_KEY` (or `OPENCODE_API_KEY`) | OpenCode Zen reviews, e.g. free `muse-ember-1.1-free` (called via the Responses API) | — |
| `REDIS_URL` **or** `UPSTASH_REDIS_REST_URL` / `UPSTASH_REDIS_REST_TOKEN` | shared state (agents, runs, quota). `REDIS_URL` wins when both are set; FastAPI Cloud injects it from the Redis Cloud integration | unset = in-memory fallback |
| `UPSTASH_BOX_API_KEY` | interactive (warm-box) runs | — |
| `VERCEL_TOKEN` (or `VERCEL_API_TOKEN`), `VERCEL_TEAM_ID` | ephemeral sandbox runs | — |
| `CODESANDBOX_API_TOKEN` (alias `CODESANDBOX_TOKEN`), `CODESANDBOX_TEAM_ID`, `CODESANDBOX_API_BASE` | CodeSandbox preview sandboxes (best-effort create + review fallback; no REST exec) | — |
| `SANDBOX_DEFAULT_PROVIDER` | preferred sandbox for ephemeral runs: `auto` \| `vercel` \| `box` \| `codesandbox` \| `review_only` | `auto` |
| `HOSTED_GITHUB_APP_SLUG` / `HOSTED_MODE=1` / `GITHUB_APP_PUBLIC=1` | hosted/shared public GitHub App mode (one operator App every org installs) | unset = BYO private App |
| `BACKEND_API_TOKEN` | Bearer auth on agent/run/quota/config + `/config/test` + `/config/settings` + `/github-app/*` endpoints. Also the default key for encrypting secrets saved from the app | empty = open (local dev only; secrets cannot be saved from the app) |
| `SETTINGS_ENCRYPTION_KEY` | Optional separate secret for encrypting settings saved from the app (so rotating the API token does not orphan them) | falls back to `BACKEND_API_TOKEN` |
| `ALLOWED_ORIGINS` | CORS allowlist, comma-separated. Desktop dev: `tauri://localhost,http://tauri.localhost,http://localhost:1420`. Browsers need their origin listed. Most app calls go through the Rust proxy, but the live SSE stream opens directly from the webview and needs its origin here | `[]` (no cross-origin; set `*` only for local dev) |
| `DECIDER_ENABLED` / `DECIDER_DEFER_GRACE_S` | calibrated decision layer on/off; seconds to wait for the desktop daemon before the cloud decides | `1` / `120` |
| `REVIEW_DIFF_MAX_CHARS` | diff budget for backend `review_only` reviews. Large files share it fairly; lockfiles/binaries are dropped; a new push updates the previous review comment instead of adding another | `60000` |
| `REVIEW_CONCURRENCY` | max simultaneous LLM calls per review. The walkthrough, findings batches and pre-merge checks run in parallel up to this limit; set `1` for strictly sequential calls on a rate-limited free tier | `3` |
| `REVIEW_WALKTHROUGH_MAX_CHARS` | diff budget for the walkthrough pass only (it needs the shape of the change, not every hunk); findings still use `REVIEW_DIFF_MAX_CHARS` | `24000` |
| `QUOTA_LIMIT` | vCPU-seconds per provider per month | `18000` |
| `PORT` / `LOG_LEVEL` | server | `8000` / `INFO` |

Production checklist: set `BACKEND_API_TOKEN` (long random), set `ALLOWED_ORIGINS`
to your exact origins, set `GITHUB_WEBHOOK_SECRET` (and `GITHUB_APP_WEBHOOK_SECRET`
for deployments using a GitHub App), connect the Redis Cloud integration
(or set `REDIS_URL` / Upstash REST vars), and never commit `.env` (files are git-ignored;
CI uses Actions secrets instead).
