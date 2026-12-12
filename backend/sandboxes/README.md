# Hybrid Cloud Sandbox Router

Routes each PR agent run to the cheapest provider with quota headroom.

## Routing table

| `runtime_mode` | Primary provider  | Notes                              |
|----------------|-------------------|------------------------------------|
| `interactive`  | `upstash_box`     | Warm box per repo, 1h idle free    |
| `ephemeral`    | `vercel_sandbox`  | One-shot sandbox, torn down after  |
| `review_only`  | `review_only`     | No sandbox, 0 CPU-sec, just a PR comment |

## Quota failover

- Key: `quota:{provider}:YYYY-MM` (UTC month), limit **18000** CPU-sec (5h) each.
- Threshold: **90%** (16200). When the requested provider is at/over threshold,
  the router fails over to the other provider.
- Both providers ≥ 90% → `review_only` (0 CPU).
- After each run the router increments the serving provider's quota key
  (via `store.incr_quota(provider, seconds)`, raw Redis `INCRBYFLOAT`, or
  in-memory counters when `store is None`).
- Any provider exception → fallback to `ReviewOnlyProvider` (unless already
  `review_only`, which returns `failed`).
- Design agents (`agent_kind: design`) use `backend/design/` for an independent
  visual review and fall back to the UI diff when capture fails.

## Design agents

`runtime_mode` still selects the capture provider, but the design add-on does
not run the code-review pipeline. It posts one sticky design comment plus a
non-blocking Check Run, and optionally captures screenshots:

- `design.sandbox`: `auto` (follow `runtime_mode`), `vercel`, `box`, or `none`.
- Captures run in a fresh sandbox from an archive of the verified PR head.
- The `pr-agent-design` branch hosts captured files. The comment embeds public
  images and links to private images on GitHub.
- Capture and model coverage are reported in the sticky comment and run record.

## Return shape

`{provider, status, logs: list[str], diff: str, cpu_seconds: float, pr_comment_posted: bool}`

Design runs additionally return `design_review`, `design_coverage`,
`design_comment_url`, `screenshots`, and `sandbox_provider` when available.

## Env vars

- `GITHUB_TOKEN` — diff fetch + comment post (review path).
- `LLM_PROVIDER` (`openrouter` default, `commandcode`, `opencode_go`, `opencode_zen`) and
  `LLM_MODEL` — review generation. `LLM_MODEL` blank uses the provider default.
- `OPENROUTER_API_KEY`, or `COMMANDCODE_API_KEY` (`CMD_API_KEY`), or
  `OPENCODE_GO_API_KEY` (`OPENCODE_API_KEY`) — key for the selected provider.
- `UPSTASH_BOX_API_KEY` — warm-box exec (else graceful review fallback).
- `VERCEL_TOKEN` (`VERCEL_API_TOKEN` accepted), `VERCEL_TEAM_ID?`, `VERCEL_PROJECT_ID?`.

## CodeSandbox cloud execution (opt-in)

`CodeSandboxProvider` only does real cloud execution when
`HELIOS_CODESANDBOX_EXEC=1`. It then drives `providers_codesandbox_cloud.py`
(`CodeSandboxCloudBackend`), which spawns `codesandbox_exec.mjs` under Node
and talks JSON-lines to the `@codesandbox/sdk` helper. The sandbox is
created with `sdk.sandboxes.create()` (**`privacy: "private"`** — the SDK
default public-hosts would expose any listener the test command starts),
the PR repo is cloned at the checked-out ref inside the VM,
`pr_context["test_command"]` (string) runs when provided, and the sandbox
is deleted in a `finally` block. A verified test run still runs the review
path; the execution dict is attached and the result stays
`completed_fallback` with the real cloud `cpu_seconds`. Any
failure/unavailable outcome (missing token/node/helper, helper error, or a
frozen workspace that refuses to start a VM) falls back to the honest
review-only path with `cpu_seconds=0.0` — never a fake success. Without a
`test_command` no sandbox is provisioned at all (checkout alone is not
execution evidence).

- `CODESANDBOX_API_TOKEN`, `CODESANDBOX_TOKEN`, or `CSB_API_KEY` —
  CodeSandbox API key (passed to the helper only via the `CSB_API_KEY` env
  var, never in argv/logs). Any of the three marks the provider configured
  in the router.
- `SANDBOX_DEFAULT_PROVIDER=codesandbox` — ephemeral runs prefer
  CodeSandbox (chain: codesandbox → vercel_sandbox → review_only, skipping
  providers at/over the 90% quota cutoff); in `auto` routing CodeSandbox is
  also used when Vercel has no token but a CodeSandbox key (`CSB_API_KEY`
  included) is configured.
- `HELIOS_CODESANDBOX_EXEC=1` — enable the real cloud exec path (default off);
  also settable via the Settings UI (plain `0`/`1` setting; the persisted
  Settings value in Redis wins over this process env).
- `HELIOS_CODESANDBOX_HELPER` — override the helper path (default:
  `codesandbox_exec.mjs` beside the backend).
- `HELIOS_NODE_BIN` — override the Node binary (default: `node` on PATH).
- `HELIOS_CODESANDBOX_ENV_*` — forwarded to the helper. Vars prefixed
  `HELIOS_CODESANDBOX_ENV_NODE_` map to `NODE_*` in the child (e.g.
  `HELIOS_CODESANDBOX_ENV_NODE_EXTRA_CA_CERTS` → `NODE_EXTRA_CA_CERTS`, which
  Node itself reads); other prefixed vars are forwarded as-is.
- Requires Node with `@codesandbox/sdk` resolvable from the helper location:
  the Docker image bundles both (`nodejs`/`npm` via apt and `npm ci --omit=dev`
  in this directory at build time, verified with `test -d node_modules/@codesandbox/sdk`).
  For local (non-Docker) runs, run `npm ci` in this directory
  (`backend/sandboxes/`) to install the pinned lockfile dependencies
  (`@codesandbox/sdk` `^2.4.2`).

### Sandbox deletion is best-effort

Deletion runs in a `finally` block but is best-effort: when the remote
delete is not confirmed, `destroy_workspace()` returns `False`, the
provider logs `codesandbox: sandbox deletion unconfirmed (id retained for
retry)`, and the workspace id is retained (in backend state and the run
logs, e.g. the checkout log line) for a later retry by id. It is cleared
only on a confirmed delete or a not-found/gone error. To clean up manually,
delete the sandbox by that id via the SDK (`sdk.sandboxes.delete(id)`) or
the CodeSandbox dashboard.

## Manual (dashboard) runs & operator checklist

- A **queued** dashboard/preview review respects the agent's `runtime_mode`:
  `ephemeral`/`interactive` runs go external via this router; a **sync
  (non-queued) API review stays structured `review_only`**. The
  `test_command` used for external exec is server-derived from the repo
  profile's first `test_command` — never taken from a webhook body.
- The Box generic provider now uses an ephemeral `AsyncEphemeralBox` via the
  SDK (mirroring design capture); the Vercel generic provider uses
  `test_command` when present.

Operator checklist (these steps cannot be done in the repo — do them on the
live deployment):

- [ ] On the **Dokploy/operations backend**: set a provider token
  (`VERCEL_TOKEN`, or `UPSTASH_BOX_API_KEY`, or a CodeSandbox alias —
  `CODESANDBOX_API_TOKEN`/`CODESANDBOX_TOKEN`/`CSB_API_KEY`), set
  `SANDBOX_DEFAULT_PROVIDER` explicitly, and `HELIOS_CODESANDBOX_EXEC=1` if
  using CodeSandbox (or set it in the Settings UI).
- [ ] Redeploy the backend image (so the bundled Node + `@codesandbox/sdk`
  are present), then verify **Settings → Test** per provider and
  `GET /config/status` (the doctor reports `codesandbox_exec_disabled` /
  node / SDK problems with the exact fix for each).
- [ ] Worker secrets `DOKPLOY_ACCESS_CLIENT_ID`/`DOKPLOY_ACCESS_CLIENT_SECRET`
  + `BACKUP_BACKEND_API_TOKEN` must match the Cloudflare Access app in front
  of the pr-agent-backup host; a mismatch shows up as a Worker `502`
  "backend redirected (HTTP 302)" (the Worker converts upstream 3xx to 502
  rather than forwarding the redirect).
- [ ] Clear any CodeSandbox workspace spending-limit / frozen state at
  codesandbox.io (a frozen workspace refuses to start a VM).
- [ ] GitHub webhook ingress is
  `https://dashboard.kbhelios.dpdns.org/api/webhooks/github` (not the
  `helios-pr-agent-edge.you.workers.dev` placeholder).
- [ ] Sandbox secrets saved in the Settings UI land on the backend they were
  saved against — primary ≠ backup Redis, so save them on the operations
  backend the dashboard Worker routes to.
