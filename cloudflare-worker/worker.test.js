// Run with: node --test cloudflare-worker/
import test from "node:test";
import assert from "node:assert/strict";
import worker, {
  FORWARDED_EVENTS,
  runCron,
  verifySignature,
  verifyAnySignature,
  deliver,
  replayParked,
  skipReason,
} from "./worker.js";

const SECRET = "whsec_test";
const baseEnv = { GITHUB_WEBHOOK_SECRET: SECRET, BACKEND_URL: "https://backend.example.com", RETRY_DELAYS_MS: "0,0,0" };

async function sign(body, secret = SECRET) {
  const key = await crypto.subtle.importKey("raw", new TextEncoder().encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(body)));
  return "sha256=" + [...mac].map((b) => b.toString(16).padStart(2, "0")).join("");
}

const prBody = (over = {}) =>
  JSON.stringify({
    action: "opened",
    pull_request: { number: 7, head: { sha: "a".repeat(40), ref: "feat" } },
    repository: { full_name: "o/r" },
    sender: { type: "User" },
    ...over,
  });

async function post(body, { event = "pull_request", signature, env = baseEnv, delivery = "d-1" } = {}) {
  const pending = [];
  const request = new Request("https://edge.example.com/webhooks/github", {
    method: "POST",
    body,
    headers: {
      "x-github-event": event,
      "x-github-delivery": delivery,
      "x-hub-signature-256": signature ?? (await sign(body)),
    },
  });
  const response = await worker.fetch(request, env, { waitUntil: (p) => pending.push(p) });
  await Promise.all(pending);
  return response;
}

function stubFetch(handler) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return handler(String(url), init, calls.length);
  };
  return { calls, restore: () => (globalThis.fetch = original) };
}

function fakeKv() {
  const store = new Map();
  return {
    store,
    writes: 0,
    lists: 0,
    put: async function (k, v) { this.writes++; store.set(k, v); },
    get: async (k, type) => (store.has(k) ? (type === "json" ? JSON.parse(store.get(k)) : store.get(k)) : null),
    delete: async (k) => void store.delete(k),
    list: async function ({ prefix, limit, cursor }) {
      this.lists++;
      const all = [...store.keys()].filter((k) => k.startsWith(prefix)).sort();
      const from = Number(cursor || 0);
      const page = all.slice(from, from + limit);
      const complete = from + limit >= all.length;
      return { keys: page.map((name) => ({ name })), list_complete: complete, cursor: complete ? undefined : String(from + limit) };
    },
  };
}

test("rejects a bad or missing signature without forwarding", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.equal((await post(prBody(), { signature: "sha256=" + "0".repeat(64) })).status, 401);
    assert.equal((await post(prBody(), { signature: "nonsense" })).status, 401);
    assert.equal((await post(prBody(), { signature: await sign(prBody(), "other-secret") })).status, 401);
    assert.equal(f.calls.length, 0);
  } finally {
    f.restore();
  }
});

test("verifySignature is false for malformed headers", async () => {
  const raw = new TextEncoder().encode("x");
  assert.equal(await verifySignature(SECRET, raw, ""), false);
  assert.equal(await verifySignature(SECRET, raw, "sha256=zz"), false);
  assert.equal(await verifySignature("", raw, await sign("x")), false);
  assert.equal(await verifySignature(SECRET, raw, await sign("x")), true);
});

test("ping, unknown events, uninteresting actions and own-bot comments are acknowledged without forwarding", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.equal((await post("{}", { event: "ping" })).status, 200);
    assert.deepEqual(await (await post("{}", { event: "star" })).json(), { skipped: "star" });
    const push = JSON.stringify({ ref: "refs/heads/feat", repository: { full_name: "o/r", default_branch: "main" } });
    assert.deepEqual(await (await post(push, { event: "push" })).json(), { skipped: "not-default-branch" });
    const issue = JSON.stringify({ action: "created", issue: { number: 3 }, sender: { type: "User" } });
    assert.deepEqual(await (await post(issue, { event: "issue_comment" })).json(), { skipped: "not-a-pull-request" });
    // Only Helios's OWN bot is dropped at the edge (recursive-loop guard); external
    // reviewer bots are forwarded for backend collection (see dedicated test below).
    const ownBotComment = JSON.stringify({
      action: "created",
      issue: { number: 3, pull_request: {} },
      sender: { type: "Bot", login: "pr-agent[bot]" },
    });
    assert.deepEqual(await (await post(ownBotComment, { event: "issue_comment" })).json(), { skipped: "own_bot" });
    const suite = JSON.stringify({ action: "requested", check_suite: {}, repository: { full_name: "o/r" } });
    assert.deepEqual(await (await post(suite, { event: "check_suite" })).json(), { skipped: "requested" });
    assert.equal((await post("not json")).status, 400);
    assert.equal(f.calls.length, 0);
  } finally {
    f.restore();
  }
});

test("activity events (closed PRs, bot PRs, reviews, CI, default-branch pushes) are forwarded", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.equal((await post(prBody({ action: "closed" }), { delivery: "c1" })).status, 202);
    assert.equal((await post(prBody({ sender: { type: "Bot" } }), { delivery: "c2" })).status, 202);
    const review = JSON.stringify({ action: "submitted", pull_request: { number: 7 }, sender: { type: "User" } });
    assert.equal((await post(review, { event: "pull_request_review", delivery: "c3" })).status, 202);
    const suite = JSON.stringify({ action: "completed", check_suite: { pull_requests: [] }, sender: { type: "Bot" } });
    assert.equal((await post(suite, { event: "check_suite", delivery: "c4" })).status, 202);
    const push = JSON.stringify({ ref: "refs/heads/main", repository: { full_name: "o/r", default_branch: "main" } });
    assert.equal((await post(push, { event: "push", delivery: "c5" })).status, 202);
    assert.deepEqual(f.calls.map((c) => c.init.headers["x-github-event"]), [
      "pull_request", "pull_request", "pull_request_review", "check_suite", "push",
    ]);
  } finally {
    f.restore();
  }
});

test("a valid pull_request is acked fast and forwarded verbatim with its signature", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const body = prBody();
    const resp = await post(body);
    assert.equal(resp.status, 202);
    assert.equal(f.calls.length, 1);
    const { url, init } = f.calls[0];
    assert.equal(url, "https://backend.example.com/webhooks/github");
    assert.equal(init.body, body);
    assert.equal(init.headers["x-hub-signature-256"], await sign(body));
    assert.equal(init.headers["x-github-event"], "pull_request");
    assert.equal(init.headers["x-github-delivery"], "d-1");
  } finally {
    f.restore();
  }
});

test("a retryable failure is parked before acking; 4xx is dropped; without KV it is a visible 502", async () => {
  const kv = fakeKv();
  let f = stubFetch(() => new Response("{}", { status: 503 }));
  try {
    assert.equal((await post(prBody(), { env: { ...baseEnv, PENDING: kv }, delivery: "p1" })).status, 202);
    assert.equal(f.calls.length, 1); // one inline attempt only: GitHub times out at 10 s
    assert.deepEqual([...kv.store.keys()], ["pending:p1"]);
    assert.equal((await post(prBody(), { delivery: "p2" })).status, 502);
  } finally {
    f.restore();
  }
  f = stubFetch(() => new Response("{}", { status: 409 })); // another handler holds the claim
  try {
    assert.equal((await post(prBody(), { env: { ...baseEnv, PENDING: kv }, delivery: "p3" })).status, 202);
    assert.ok(kv.store.has("pending:p3"));
  } finally {
    f.restore();
  }
  f = stubFetch(() => new Response("{}", { status: 400 }));
  try {
    assert.equal((await post(prBody(), { env: { ...baseEnv, PENDING: kv }, delivery: "p4" })).status, 202);
    assert.equal(kv.store.has("pending:p4"), false);
  } finally {
    f.restore();
  }
});

test("if parking itself fails the webhook fails visibly", async () => {
  const kv = { ...fakeKv(), put: async () => { throw new Error("KV write limit"); } };
  const f = stubFetch(() => new Response("{}", { status: 503 }));
  try {
    assert.equal((await post(prBody(), { env: { ...baseEnv, PENDING: kv } })).status, 502);
  } finally {
    f.restore();
  }
});

test("parks deliveries in KV when the backend is down, then the cron replays them", async () => {
  const kv = fakeKv();
  const env = { ...baseEnv, PENDING: kv };
  let f = stubFetch(() => {
    throw new TypeError("offline");
  });
  try {
    await post(prBody(), { env, delivery: "parked-1" });
    assert.equal(f.calls.length, 1);
    assert.deepEqual([...kv.store.keys()], ["pending:parked-1"]);
  } finally {
    f.restore();
  }
  f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const out = await runCron({ ...env, BACKEND_API_TOKEN: "tok" }, 5 * 60000);
    assert.deepEqual(out, { replayed: 1, swept: true });
    assert.equal(kv.store.size, 0);
    const sweep = f.calls.find((c) => c.url.endsWith("/decisions/sweep"));
    assert.equal(sweep.init.method, "POST");
    assert.equal(sweep.init.headers.authorization, "Bearer tok");
  } finally {
    f.restore();
  }
});

test("cron skips KV replay off-minutes but always sweeps", async () => {
  const kv = fakeKv();
  await kv.put("pending:x", JSON.stringify({ body: "{}", event: "pull_request", delivery: "x", signature: "s" }));
  const f = stubFetch(() => new Response("{}", { status: 200 }));
  try {
    const out = await runCron({ ...baseEnv, PENDING: kv }, 3 * 60000);
    assert.deepEqual(out, { replayed: 0, swept: true });
    assert.equal(kv.store.size, 1);
    assert.equal(f.calls.length, 1);
  } finally {
    f.restore();
  }
});

test("insecure or missing BACKEND_URL never forwards", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.equal((await post(prBody(), { env: { ...baseEnv, BACKEND_URL: "http://backend.example.com" } })).status, 500);
    assert.equal((await post(prBody(), { env: { GITHUB_WEBHOOK_SECRET: SECRET } })).status, 500);
    assert.equal(await deliver({ BACKEND_URL: "ftp://x", RETRY_DELAYS_MS: "0" }, { event: "e", delivery: "d", signature: "s", body: "{}" }), "dropped");
    assert.equal(f.calls.length, 0);
  } finally {
    f.restore();
  }
});

test("health and unknown routes", async () => {
  assert.equal((await worker.fetch(new Request("https://e/health"), baseEnv, {})).status, 200);
  assert.equal((await worker.fetch(new Request("https://e/nope"), baseEnv, {})).status, 404);
});

test("replay rotates through a backlog bigger than one batch", async () => {
  const kv = fakeKv();
  for (let i = 0; i < 25; i++) {
    await kv.put(`pending:${String(i).padStart(2, "0")}`, JSON.stringify({ body: "{}", event: "pull_request", delivery: `d${i}`, signature: "s" }));
  }
  const tried = new Set();
  const f = stubFetch((url, init) => {
    tried.add(init.headers["x-github-delivery"]);
    return new Response("{}", { status: 503 }); // backend still down: nothing is removed
  });
  try {
    for (let slot = 0; slot < 3; slot++) await replayParked({ ...baseEnv, PENDING: kv }, slot);
    assert.equal(tried.size, 25); // every parked delivery got a turn, not just the first ten
    assert.equal(kv.store.size, 25);
  } finally {
    f.restore();
  }
});

test("a body without Content-Length is cut off at the size limit before any buffering or forwarding", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const big = new Uint8Array(3 * 1024 * 1024);
    const stream = new ReadableStream({ start(c) { c.enqueue(big); c.close(); } });
    const request = new Request("https://edge.example.com/webhooks/github", {
      method: "POST", body: stream, duplex: "half",
      headers: { "x-github-event": "pull_request", "x-hub-signature-256": "sha256=" + "0".repeat(64) },
    });
    const resp = await worker.fetch(request, baseEnv, { waitUntil() {} });
    assert.equal(resp.status, 413);
    assert.equal(f.calls.length, 0);
  } finally {
    f.restore();
  }
});

test("each forward attempt is bounded by a timeout signal", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    await post(prBody());
    assert.ok(f.calls[0].init.signal instanceof AbortSignal);
  } finally {
    f.restore();
  }
});

test("a stalled backend is aborted by the timeout and the delivery is parked", async () => {
  const kv = fakeKv();
  const f = stubFetch((url, init) => new Promise((_resolve, reject) => {
    init.signal.addEventListener("abort", () => reject(init.signal.reason)); // never answers
  }));
  try {
    const started = Date.now();
    const resp = await post(prBody(), { env: { ...baseEnv, PENDING: kv, FORWARD_TIMEOUT_MS: "25" }, delivery: "stall-1" });
    assert.equal(resp.status, 202);
    assert.ok(Date.now() - started < 2000);
    assert.ok(kv.store.has("pending:stall-1"));
  } finally {
    f.restore();
  }
});

test("replay reaches a backlog larger than one KV page within the list-call budget", async () => {
  const kv = fakeKv();
  const total = 1500; // more than one 1000-key page
  for (let i = 0; i < total; i++) {
    await kv.put(`pending:${String(i).padStart(5, "0")}`, JSON.stringify({ body: "{}", event: "pull_request", delivery: `d${i}`, signature: "s" }));
  }
  const parkWrites = kv.writes;
  const tried = new Set();
  const f = stubFetch((url, init) => {
    tried.add(init.headers["x-github-delivery"]);
    return new Response("{}", { status: 503 });
  });
  try {
    const slots = total / 10;
    for (let slot = 0; slot < slots; slot++) await replayParked({ ...baseEnv, PENDING: kv }, slot);
    assert.equal(tried.size, total); // everything, including keys past the first page
    assert.equal(kv.writes, parkWrites); // no KV writes while the backend is down
    assert.ok(kv.lists <= 2 * slots); // at most two list() calls per run
  } finally {
    f.restore();
  }
});

test("a small backlog costs exactly one list() call per replay", async () => {
  const kv = fakeKv();
  await kv.put("pending:a", JSON.stringify({ body: "{}", event: "pull_request", delivery: "a", signature: "s" }));
  const f = stubFetch(() => new Response("{}", { status: 503 }));
  try {
    await replayParked({ ...baseEnv, PENDING: kv }, 1);
    assert.equal(kv.lists, 1);
  } finally {
    f.restore();
  }
});

test("deliveries signed with the GitHub App secret are accepted when configured", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const body = prBody();
    const appSigned = await sign(body, "app-secret");
    assert.equal((await post(body, { signature: appSigned })).status, 401);
    const env = { ...baseEnv, GITHUB_APP_WEBHOOK_SECRET: "app-secret" };
    assert.equal((await post(body, { signature: appSigned, env })).status, 202);
    assert.equal((await post(body, { env })).status, 202); // repo secret still works
    assert.equal((await post(body, { signature: await sign(body, "wrong-secret"), env })).status, 401);
    const appOnlyEnv = { GITHUB_APP_WEBHOOK_SECRET: "app-secret", BACKEND_URL: baseEnv.BACKEND_URL };
    assert.equal((await post(body, { signature: appSigned, env: appOnlyEnv })).status, 202);
    assert.equal((await post(body, { signature: await sign(body, SECRET), env: appOnlyEnv })).status, 401);
    // Whitespace-only secrets count as unconfigured (500).
    assert.equal(
      (await post(body, { env: { GITHUB_WEBHOOK_SECRET: "   ", GITHUB_APP_WEBHOOK_SECRET: "", BACKEND_URL: baseEnv.BACKEND_URL } })).status,
      500
    );
  } finally {
    f.restore();
  }
});

test("verifyAnySignature validates both secrets and rejects malformed/short digests", async () => {
  const raw = new TextEncoder().encode("payload");
  const repoSig = await sign("payload", "repo-sec");
  const appSig = await sign("payload", "app-sec");
  const otherSig = await sign("payload", "other-sec");
  const dualEnv = { GITHUB_WEBHOOK_SECRET: "repo-sec", GITHUB_APP_WEBHOOK_SECRET: "app-sec" };

  assert.equal(await verifyAnySignature(dualEnv, raw, repoSig), true);
  assert.equal(await verifyAnySignature(dualEnv, raw, appSig), true);
  assert.equal(await verifyAnySignature(dualEnv, raw, otherSig), false);
  assert.equal(await verifyAnySignature(dualEnv, raw, "sha256=abcd"), false);
  assert.equal(await verifySignature("   ", raw, repoSig), false);
});

test("all 11 GitHub App events are forwarded with x-github-event and x-github-delivery preserved", async () => {
  const expectedEvents = [
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_review_thread",
    "issue_comment",
    "check_suite",
    "check_run",
    "status",
    "push",
    "installation",
    "installation_repositories",
  ];
  assert.deepEqual([...FORWARDED_EVENTS].sort(), [...expectedEvents].sort());

  const appSecret = "app-secret-all-events";
  const env = { ...baseEnv, GITHUB_APP_WEBHOOK_SECRET: appSecret };
  const samples = [
    ["pull_request", prBody({ action: "synchronize" }), "del-pr"],
    ["pull_request_review", JSON.stringify({ action: "submitted", pull_request: { number: 7 }, sender: { type: "User" } }), "del-rev"],
    ["pull_request_review_comment", JSON.stringify({ action: "created", comment: { body: "@pr-agent explain" }, pull_request: { number: 7 }, sender: { type: "User" } }), "del-rev-cmt"],
    ["pull_request_review_thread", JSON.stringify({ action: "resolved", thread: { node_id: "t1" }, pull_request: { number: 7 }, sender: { type: "User" } }), "del-thread"],
    ["issue_comment", JSON.stringify({ action: "created", issue: { number: 7, pull_request: { url: "https://api.github.com/repos/o/r/pulls/7" } }, comment: { body: "@pr-agent review" }, sender: { type: "User" } }), "del-issue-cmt"],
    ["check_suite", JSON.stringify({ action: "completed", check_suite: { conclusion: "success" }, sender: { type: "Bot" } }), "del-cs"],
    ["check_run", JSON.stringify({ action: "completed", check_run: { name: "ci", conclusion: "failure" }, sender: { type: "Bot" } }), "del-cr"],
    ["status", JSON.stringify({ sha: "a".repeat(40), state: "success", context: "ci/build", sender: { type: "Bot" } }), "del-status"],
    ["push", JSON.stringify({ ref: "refs/heads/main", repository: { full_name: "o/r", default_branch: "main" } }), "del-push"],
    ["installation", JSON.stringify({ action: "created", installation: { id: 42 }, sender: { type: "User" } }), "del-inst"],
    ["installation_repositories", JSON.stringify({ action: "added", installation: { id: 42 }, repositories_added: [{ full_name: "o/r" }], sender: { type: "User" } }), "del-inst-repos"],
  ];

  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    for (const [event, body, delivery] of samples) {
      const signature = await sign(body, appSecret);
      const resp = await post(body, { event, delivery, signature, env });
      assert.equal(resp.status, 202, `expected 202 for ${event}`);
    }
    assert.equal(f.calls.length, samples.length);
    for (let i = 0; i < samples.length; i++) {
      const [event, body, delivery] = samples[i];
      const { init } = f.calls[i];
      assert.equal(init.headers["x-github-event"], event);
      assert.equal(init.headers["x-github-delivery"], delivery);
      assert.equal(init.headers["x-hub-signature-256"], await sign(body, appSecret));
      assert.equal(init.body, body);
    }
  } finally {
    f.restore();
  }
});

test("external bot review comments are forwarded (tagged) and non-completed check_runs are still skipped", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const botRevComment = JSON.stringify({
      action: "created",
      comment: { body: "automated" },
      pull_request: { number: 7 },
      sender: { type: "Bot" },
    });
    assert.equal((await post(botRevComment, { event: "pull_request_review_comment", delivery: "brc1" })).status, 202);
    const botReview = JSON.stringify({
      action: "submitted",
      pull_request: { number: 7 },
      sender: { type: "Bot" },
    });
    assert.equal((await post(botReview, { event: "pull_request_review", delivery: "brc2" })).status, 202);
    const pendingCheckRun = JSON.stringify({
      action: "in_progress",
      check_run: { name: "ci" },
      sender: { type: "Bot" },
    });
    assert.deepEqual(await (await post(pendingCheckRun, { event: "check_run" })).json(), { skipped: "in_progress" });
    assert.deepEqual(f.calls.map((c) => c.init.headers["x-helios-external-reviewer"]), ["bot-collect", "bot-collect"]);
  } finally {
    f.restore();
  }
});

test("external reviewer bots are forwarded with x-helios-external-reviewer: bot-collect; humans are untagged", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    // CodeRabbit review comment.
    const coderabbit = JSON.stringify({
      action: "created",
      comment: { body: "nit: ..." },
      pull_request: { number: 7 },
      sender: { type: "Bot", login: "coderabbitai[bot]" },
    });
    assert.equal((await post(coderabbit, { event: "pull_request_review_comment", delivery: "ext1" })).status, 202);
    // CodeAnt issue comment on a PR (issue_comment requires issue.pull_request).
    const codeant = JSON.stringify({
      action: "created",
      issue: { number: 7, pull_request: { url: "https://api.github.com/repos/o/r/pulls/7" } },
      comment: { body: "@pr-agent review" },
      sender: { type: "Bot", login: "codeant-ai[bot]" },
    });
    assert.equal((await post(codeant, { event: "issue_comment", delivery: "ext2" })).status, 202);
    // Generic "[bot]" login even without type: "Bot".
    const generic = JSON.stringify({
      action: "submitted",
      pull_request: { number: 7 },
      sender: { login: "some-reviewer[bot]" },
    });
    assert.equal((await post(generic, { event: "pull_request_review", delivery: "ext3" })).status, 202);
    // Human comment: forwarded unchanged, no reviewer tag.
    const human = JSON.stringify({
      action: "created",
      issue: { number: 7, pull_request: { url: "https://api.github.com/repos/o/r/pulls/7" } },
      comment: { body: "@pr-agent review" },
      sender: { type: "User", login: "octocat" },
    });
    assert.equal((await post(human, { event: "issue_comment", delivery: "ext4" })).status, 202);
    assert.deepEqual(f.calls.map((c) => c.init.headers["x-github-delivery"]), ["ext1", "ext2", "ext3", "ext4"]);
    assert.deepEqual(f.calls.map((c) => c.init.headers["x-helios-external-reviewer"]), [
      "bot-collect",
      "bot-collect",
      "bot-collect",
      undefined,
    ]);
    // skipReason agrees: external bots forward (null) on conversational events.
    assert.equal(skipReason("issue_comment", JSON.parse(codeant)), null);
    assert.equal(skipReason("pull_request_review_comment", JSON.parse(coderabbit)), null);
  } finally {
    f.restore();
  }
});

test("own bot (default pr-agent[bot], case-insensitive) is dropped on every event type; HELIOS_BOT_LOGINS overrides", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const ownComment = JSON.stringify({
      action: "created",
      issue: { number: 7, pull_request: {} },
      sender: { type: "Bot", login: "PR-AGENT[BOT]" },
    });
    assert.deepEqual(await (await post(ownComment, { event: "issue_comment", delivery: "own1" })).json(), { skipped: "own_bot" });
    // Own pull_request and own completed check_run are dropped too (forward-all-except-own).
    assert.deepEqual(
      await (await post(prBody({ sender: { type: "Bot", login: "pr-agent[bot]" } }), { delivery: "own2" })).json(),
      { skipped: "own_bot" }
    );
    const ownCheck = JSON.stringify({
      action: "completed",
      check_run: { name: "ci", conclusion: "success" },
      sender: { type: "Bot", login: "pr-agent[bot]" },
    });
    assert.deepEqual(await (await post(ownCheck, { event: "check_run", delivery: "own3" })).json(), { skipped: "own_bot" });
    assert.equal(f.calls.length, 0);
    // Custom HELIOS_BOT_LOGINS replaces the default and matches case-insensitively.
    const env = { ...baseEnv, HELIOS_BOT_LOGINS: "MyApp[bot], other[bot]" };
    const customOwn = JSON.stringify({
      action: "created",
      issue: { number: 7, pull_request: {} },
      sender: { type: "Bot", login: "myapp[bot]" },
    });
    assert.deepEqual(await (await post(customOwn, { event: "issue_comment", env, delivery: "own4" })).json(), { skipped: "own_bot" });
    // With the override set, pr-agent[bot] is no longer own => forwarded + tagged.
    const nowExternal = JSON.stringify({
      action: "created",
      issue: { number: 7, pull_request: {} },
      sender: { type: "Bot", login: "pr-agent[bot]" },
    });
    assert.equal((await post(nowExternal, { event: "issue_comment", env, delivery: "own5" })).status, 202);
    assert.equal(f.calls.length, 1);
    assert.equal(f.calls[0].init.headers["x-helios-external-reviewer"], "bot-collect");
    assert.equal(skipReason("issue_comment", JSON.parse(customOwn), env), "own_bot");
    assert.equal(skipReason("issue_comment", JSON.parse(customOwn)), null);
  } finally {
    f.restore();
  }
});

test("external bot pull_request and completed check_run are forwarded without the reviewer tag", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.equal(
      (await post(prBody({ sender: { type: "Bot", login: "dependabot[bot]" } }), { delivery: "botpr1" })).status,
      202
    );
    const checkRun = JSON.stringify({
      action: "completed",
      check_run: { name: "ci", conclusion: "failure" },
      sender: { type: "Bot", login: "github-actions[bot]" },
    });
    assert.equal((await post(checkRun, { event: "check_run", delivery: "botcr1" })).status, 202);
    assert.deepEqual(f.calls.map((c) => c.init.headers["x-helios-external-reviewer"]), [undefined, undefined]);
    // Structural drops still apply to external bots (non-PR issue_comment).
    const notPr = JSON.stringify({
      action: "created",
      issue: { number: 3 },
      sender: { type: "Bot", login: "coderabbitai[bot]" },
    });
    assert.deepEqual(await (await post(notPr, { event: "issue_comment", delivery: "botnc1" })).json(), {
      skipped: "not-a-pull-request",
    });
    assert.equal(f.calls.length, 2);
  } finally {
    f.restore();
  }
});

test("a parked external bot delivery keeps its bot-collect tag when replayed (parking path unaffected)", async () => {
  const kv = fakeKv();
  const env = { ...baseEnv, PENDING: kv };
  const body = JSON.stringify({
    action: "created",
    comment: { body: "reviewed" },
    pull_request: { number: 7 },
    sender: { type: "Bot", login: "sourcery-ai[bot]" },
  });
  let f = stubFetch(() => new Response("{}", { status: 503 }));
  try {
    assert.equal((await post(body, { event: "pull_request_review_comment", env, delivery: "park-bot1" })).status, 202);
    assert.ok(kv.store.has("pending:park-bot1"));
    assert.equal(JSON.parse(kv.store.get("pending:park-bot1")).externalReviewer, true);
  } finally {
    f.restore();
  }
  f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    assert.deepEqual(await runCron(env, 5 * 60000), { replayed: 1, swept: true });
    const replay = f.calls.find((c) => c.init.headers["x-github-delivery"] === "park-bot1");
    assert.equal(replay.init.headers["x-helios-external-reviewer"], "bot-collect");
    assert.equal(replay.init.body, body);
    assert.equal(kv.store.size, 0);
  } finally {
    f.restore();
  }
});

test("installation events require GITHUB_APP_WEBHOOK_SECRET and reject repo-secret signatures", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const instBody = JSON.stringify({ action: "created", installation: { id: 99 }, repositories: [{ full_name: "victim/repo" }] });
    const repoSig = await sign(instBody, SECRET);
    const appSecret = "app-secret-only";
    const dualEnv = { ...baseEnv, GITHUB_APP_WEBHOOK_SECRET: appSecret };
    // Signed with repo secret -> rejected even when app secret is configured
    assert.equal((await post(instBody, { event: "installation", signature: repoSig, env: dualEnv })).status, 401);
    assert.equal((await post(instBody, { event: "installation_repositories", signature: repoSig, env: dualEnv })).status, 401);
    // Signed with repo secret when app secret is absent -> rejected
    assert.equal((await post(instBody, { event: "installation", signature: repoSig, env: baseEnv })).status, 401);
    assert.equal(f.calls.length, 0);
    // Signed with app secret -> accepted
    const appSig = await sign(instBody, appSecret);
    assert.equal((await post(instBody, { event: "installation", signature: appSig, env: dualEnv })).status, 202);
    assert.equal(f.calls.length, 1);
  } finally {
    f.restore();
  }
});

test("rejects BACKEND_URL with embedded credentials, query, or hash and uses redirect: manual", async () => {
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    for (const badUrl of [
      "https://user:pass@backend.example.com",
      "https://backend.example.com?foo=bar",
      "https://backend.example.com#frag",
    ]) {
      assert.equal((await post(prBody(), { env: { ...baseEnv, BACKEND_URL: badUrl } })).status, 500);
    }
    assert.equal(f.calls.length, 0);

    // Valid BACKEND_URL sets redirect: "manual" on both webhook forward and sweep.
    assert.equal((await post(prBody(), { env: { ...baseEnv, FORWARD_TIMEOUT_MS: "-50" } })).status, 202);
    assert.equal(f.calls[0].init.redirect, "manual");

    const cronRes = await runCron({ ...baseEnv, BACKEND_API_TOKEN: "   ", SWEEP_TIMEOUT_MS: "NaN" }, 1 * 60000);
    assert.equal(cronRes.swept, true);
    const sweepCall = f.calls.find((c) => c.url.endsWith("/decisions/sweep"));
    assert.equal(sweepCall.init.redirect, "manual");
    assert.equal(sweepCall.init.headers.authorization, undefined);
  } finally {
    f.restore();
  }
});

test("sanitizes unsafe x-github-delivery headers before forwarding or parking", async () => {
  const kv = fakeKv();
  const f = stubFetch(() => new Response("{}", { status: 503 }));
  try {
    const resp = await post(prBody(), {
      env: { ...baseEnv, PENDING: kv },
      delivery: "../evil/" + "x".repeat(300),
    });
    assert.equal(resp.status, 202);
    const body = await resp.json();
    assert.match(body.delivery, /^[0-9a-f-]{36}$/i);
    assert.ok(kv.store.has(`pending:${body.delivery}`));
  } finally {
    f.restore();
  }
});

test("corrupt or malformed KV entries are cleaned up without blocking remaining replays or sweep", async () => {
  const kv = fakeKv();
  await kv.put("pending:01-corrupt", "{not valid json");
  await kv.put("pending:02-malformed", JSON.stringify({ event: "pull_request" }));
  await kv.put(
    "pending:03-valid",
    JSON.stringify({ body: "{}", event: "pull_request", delivery: "d-ok", signature: "sha256=abc" }),
  );
  const f = stubFetch(() => new Response("{}", { status: 202 }));
  try {
    const res = await replayParked({ ...baseEnv, PENDING: kv }, 0);
    assert.equal(res.replayed, 1);
    assert.equal(kv.store.size, 0);
  } finally {
    f.restore();
  }

  // Even if KV list() throws during cron, sweepBackend still runs.
  const brokenKv = {
    ...fakeKv(),
    list: async () => { throw new Error("KV unavailable"); },
  };
  const f2 = stubFetch(() => new Response("{}", { status: 200 }));
  try {
    const out = await runCron({ ...baseEnv, PENDING: brokenKv }, 5 * 60000);
    assert.deepEqual(out, { replayed: 0, swept: true });
    assert.equal(f2.calls.length, 1);
  } finally {
    f2.restore();
  }
});
