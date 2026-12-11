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
- `LLM_PROVIDER` (`openrouter` default, `commandcode`, `opencode_go`) and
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
created with `sdk.sandboxes.create()`, the PR repo is cloned at the
checked-out ref inside the VM, `pr_context["test_command"]` (string) runs when
provided, and the sandbox is deleted in a `finally` block. Any
failure/unavailable outcome (missing token/node/helper, helper error, or a
frozen workspace that refuses to start a VM) falls back to the honest
review-only path with `cpu_seconds=0.0` — never a fake success.

- `CODESANDBOX_API_TOKEN` or `CSB_API_KEY` — CodeSandbox API key (passed to
  the helper only via the `CSB_API_KEY` env var, never in argv/logs).
- `HELIOS_CODESANDBOX_EXEC=1` — enable the real cloud exec path (default off).
- `HELIOS_CODESANDBOX_HELPER` — override the helper path (default:
  `codesandbox_exec.mjs` beside the backend).
- `HELIOS_NODE_BIN` — override the Node binary (default: `node` on PATH).
- Requires Node with `@codesandbox/sdk` resolvable from the helper location.
