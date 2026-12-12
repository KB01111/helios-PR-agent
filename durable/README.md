# Pi Durable worker

Crash-safe delivery of PR Agent runs, built on [Pi Durable](https://earendil.com/posts/pi-durable/)
(`@earendil-works/pi-durable`).

## Why

The backend queues review runs in an in-memory thread pool. A restart or deploy loses every queued
run, and the reaper then marks them failed. With this worker, each run is a durable task stored in
SQLite. If the backend, the worker, or the host restarts, the task resumes and keeps going until the
run is finished.

## What it does and does not do

- It owns **delivery**. For each run it repeatedly calls the backend's
  `POST /internal/durable/runs/{id}/ensure` until the run is terminal, sleeping between checks and
  backing off when the backend is unreachable.
- It does **not** run the review. The pipeline stays in the Python backend, so no LLM call, key or
  prompt lives here, and the worker costs nothing per run.
- `ensure` is idempotent and lease-based. The lease is taken before the run is queued and renewed
  while it waits and while it runs, so a replayed phase does not start a second review. Each claim
  has its own token: a holder that went silent for longer than `DURABLE_RUN_LEASE_S` (default 120 s)
  can neither renew over nor release its successor's lease. A crashed run is picked up again within
  that window. In the rare case of such a takeover the old execution is not stopped, only fenced
  out of the lease, so the safe assumption is at-least-once delivery with at most one live lease.
<!-- coderabbit-ai-generated:v1 -->

<!-- coderabbit-ai-generated-section:v1:f81dc8ff6c1d55383e3ba8844f77b89bbd2b202b4ca058f91e313e182e8ac0a6 -->

- A replay can reuse completed LLM work if its checkpoint write succeeded and the checkpoint is still
  available (checkpoints expire after 24 h). Walkthroughs and findings batches for unsampled reviews
  use run-scoped keys, so only the same run can reuse their checkpoints. Sampled findings batches use
  a shared key that omits the run id, so a new run can reuse successfully checkpointed findings when
  the batch inputs match. Missing checkpoints require the work to be repeated. Reviews started from the
  dashboard go through the same worker as webhook reviews.

<!-- /coderabbit-ai-generated:v1 -->

- It is bounded, not infinite. The worker stops delivering a run after the deadline
  (`PI_DURABLE_MAX_AGE_S` on the backend, default 6 h) or after 12 consecutive failed attempts to
  reach the backend. In both cases it tells the backend to mark the run failed, and retries that
  notification until it is accepted.
- If the worker is unreachable when a run is queued, the backend falls back to its in-process pool
  instead of dropping the run. Leave `PI_DURABLE_URL` unset to turn the whole feature off.

## Always-correct configuration

- **One-file deploy:** `deploy/docker-compose.yml` runs Redis, the backend and this worker with every
  cross-service value *derived*: `REDIS_URL`, `PI_DURABLE_URL`, `BACKEND_URL`, and the shared
  `PI_DURABLE_TOKEN` are declared once. You supply `REDIS_PASSWORD`, `PI_DURABLE_TOKEN` and
  `BACKEND_API_TOKEN` (`openssl rand -hex 24` each); compose refuses to start without them, because
  the backend is published and would otherwise treat every request as authenticated. Redis is not
  published. A working review deployment also needs your GitHub and LLM settings in `deploy/.env`.
- **Self-checking:** the worker verifies at boot, then every 30 s, that it can reach the backend and
  that the token is accepted, and logs the exact problem. `GET /healthz` reports `backend: ok |
  unauthorized | unreachable`. The backend's `GET /config/status` has a `doctor` section that detects
  a wrong URL or token, an unreachable worker, a missing or dead Redis, and half-configured durable
  settings, each with a fix. The same report is logged at backend startup.
- **No duplicated settings:** the run deadline (`PI_DURABLE_MAX_AGE_S`) lives only on the backend and
  is sent with each job.

## Run it

```bash
cd durable
npm ci
PI_DURABLE_TOKEN=... BACKEND_URL=http://localhost:8000 npm start
```

`npm start` loads `durable/.env` if it exists (copy `.env.example`). Then set `PI_DURABLE_URL=http://localhost:8787` and the same `PI_DURABLE_TOKEN` on the backend.

Needs Node 22.19+ (runs the TypeScript directly, no build step). In a container, mount a
persistent volume at `/data`: the SQLite file there is the durable state. Keep **one** worker
instance per database file.

## API (bearer `PI_DURABLE_TOKEN`)

| Route | Purpose |
|---|---|
| `GET /healthz` | liveness (no auth) |
| `POST /v1/runs` `{run_id}` | enqueue a run; a repeat for a live run is a no-op |
| `POST /v1/runs/{id}/cancel` | stop delivering a run (the backend run is left alone) |
| `GET /v1/stats` | live / sleeping / running job counts |

`@earendil-works/pi-durable` is marked experimental by its authors and its API can change between
releases, so the version is pinned in `package-lock.json`. Upgrade it deliberately and run
`npm test`.

## Tests

```bash
npm run typecheck && npm test
```

The restart test closes the worker mid-job, reopens the same SQLite file and checks the job
finishes on the new process.
