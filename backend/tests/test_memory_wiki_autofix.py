"""Tests for Repo Memory improvements, opt-in Repo Wiki indexing, and AI Coding Agent Fixes."""
from __future__ import annotations

import asyncio
import base64
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import autofix  # noqa: E402
import autofix.service as autofix_service  # noqa: E402
import chat  # noqa: E402
import datamodel as dm  # noqa: E402
import main as backend_main  # noqa: E402
import memory  # noqa: E402
import store  # noqa: E402
import wiki  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    store._MEM.clear()
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("COMMANDCODE_API_KEY", raising=False)
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    yield
    store._MEM.clear()


# ---------------------------------------------------------------------------
# 1. Repo Memory Improvements: Org Inheritance, Recall Simulation, Hygiene, Merge, Decay
# ---------------------------------------------------------------------------


def test_org_memory_crud_and_inheritance():
    org_rule = memory.add_org_memory(
        "acme",
        {
            "kind": "learning",
            "text": "Never log raw OAuth tokens in auth middleware.",
            "scope_globs": ["**/auth/**"],
            "blocking": True,
            "confidence": 0.95,
        },
    )
    assert org_rule["id"]
    assert len(memory.list_org_memories("acme")) == 1

    # Repo in the same org automatically inherits org_rule during retrieval
    res = memory.retrieve_for_diff(
        "acme/api",
        ["src/auth/middleware.ts"],
        "logger.info(oauthToken)",
    )
    assert len(res["rules"]) == 1
    assert res["rules"][0]["id"] == org_rule["id"]
    assert res["rules"][0]["inherited_org"] == "acme"
    assert res["rules"][0]["hits"] == 1

    # Repo in a different org does NOT inherit acme's org rule
    other = memory.retrieve_for_diff("other/api", ["src/auth/middleware.ts"], "oauthToken")
    assert other["rules"] == []

    # Update & delete org memory
    updated = memory.update_org_memory("acme", org_rule["id"], {"confidence": 0.88})
    assert updated is not None and updated["confidence"] == 0.88
    assert memory.delete_org_memory("acme", org_rule["id"]) is True
    assert memory.list_org_memories("acme") == []


def test_simulate_retrieval_dry_run_does_not_mutate_hits():
    m1 = memory.add_memory(
        "acme/web",
        {
            "kind": "learning",
            "text": "Always sanitize HTML before dangerouslySetInnerHTML in React components.",
            "scope_globs": ["src/components/**"],
            "blocking": True,
            "confidence": 0.9,
        },
    )
    sim = memory.simulate_retrieval(
        "acme/web",
        ["src/components/Markdown.tsx"],
        "dangerouslySetInnerHTML={{ __html: sanitize(body) }}",
    )
    assert len(sim["matches"]) == 1
    assert sim["matches"][0]["included"] is True
    assert sim["matches"][0]["specific_match"] is True
    assert "sanitize" in sim["matches"][0]["matched_keywords"]
    assert sim["used_chars"] > 0

    # Dry-run MUST NOT increment hits
    fresh = memory.get_memory("acme/web", m1["id"])
    assert fresh is not None and fresh["hits"] == 0


def test_hygiene_contradictions_duplicates_merge_and_decay():
    old_ts = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    a = memory.add_memory(
        "acme/service",
        {
            "kind": "learning",
            "text": "Always use parameterized queries for PostgreSQL database lookups.",
            "scope_globs": ["backend/db/**"],
            "hits": 4,
            "confidence": 0.85,
        },
    )
    b = memory.add_memory(
        "acme/service",
        {
            "kind": "learning",
            "text": "Always use parameterized queries for database PostgreSQL lookups.",
            "scope_globs": ["backend/models/**"],
            "hits": 2,
            "confidence": 0.92,
            "blocking": True,
        },
    )
    # Contradicting pair
    memory.add_memory(
        "acme/service",
        {
            "kind": "learning",
            "text": "Always enable verbose debug logging in payment handlers.",
            "scope_globs": ["backend/payments/**"],
            "confidence": 0.8,
        },
    )
    memory.add_memory(
        "acme/service",
        {
            "kind": "learning",
            "text": "Never enable verbose debug logging in payment handlers.",
            "scope_globs": ["backend/payments/**"],
            "confidence": 0.8,
        },
    )
    # Stale zero-hit entry
    stale = memory.add_memory(
        "acme/service",
        {
            "kind": "repo_fact",
            "text": "Legacy webpack config lives in build/webpack.old.js.",
            "scope_globs": ["build/**"],
            "confidence": 0.45,
            "created_at": old_ts,
        },
    )

    report = memory.analyze_hygiene("acme/service", stale_days=14)
    assert len(report["duplicate_pairs"]) >= 1
    assert len(report["contradictions"]) >= 1
    assert any(e["id"] == stale["id"] for e in report["stale_entries"])
    assert report["health_score"] < 100

    # Merge b into a
    merged = memory.merge_memories("acme/service", a["id"], [b["id"]], archive_merged=True)
    assert merged["kept"]["hits"] == 6
    assert merged["kept"]["blocking"] is True
    assert merged["kept"]["confidence"] == 0.92
    assert set(merged["kept"]["scope_globs"]) == {"backend/db/**", "backend/models/**"}
    b_after = memory.get_memory("acme/service", b["id"])
    assert b_after is not None and b_after["status"] == "archived"

    # Decay stale entry (0.45 - 0.15 = 0.30 < 0.35 -> archived)
    dec = memory.decay_stale_memories("acme/service", stale_days=14, decay_step=0.15, archive_below=0.35)
    assert dec["archived_count"] == 1
    stale_after = memory.get_memory("acme/service", stale["id"])
    assert stale_after is not None and stale_after["status"] == "archived"


# ---------------------------------------------------------------------------
# 2. Repo Wiki: Strict Per-Repo Manual Opt-In & Indexing
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_wiki_strict_opt_in_and_indexing():
    repo = "acme/platform"

    # Strictly disabled by default
    state = wiki.get_wiki_state(repo)
    assert state["settings"]["enabled"] is False
    assert state["index"] is None

    # Indexing and Q&A refuse when disabled
    with pytest.raises(PermissionError):
        await wiki.index_repo(repo, token="ghs_test")
    with pytest.raises(PermissionError):
        await wiki.ask_wiki(repo, "How is auth structured?")

    # Manually enable Repo Wiki for this repo
    updated = wiki.update_wiki_settings(repo, {"enabled": True, "auto_update_on_merge": True})
    assert updated["enabled"] is True
    assert updated["enabled_at"]

    # Mock GitHub API for indexing
    readme_b64 = base64.b64encode(b"# Platform\nCore platform API and web UI.").decode()
    pkg_b64 = base64.b64encode(
        json.dumps({"scripts": {"test": "vitest", "build": "vite build", "lint": "eslint ."}}).encode()
    ).decode()

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/repos/{repo}":
            return httpx.Response(200, json={"default_branch": "main", "description": "Acme platform", "topics": ["python", "react"]})
        if path == f"/repos/{repo}/git/trees/main":
            return httpx.Response(
                200,
                json={
                    "sha": "abc1234567890",
                    "truncated": False,
                    "tree": [
                        {"path": "README.md", "type": "blob"},
                        {"path": "package.json", "type": "blob"},
                        {"path": "backend/main.py", "type": "blob"},
                        {"path": "backend/auth.py", "type": "blob"},
                        {"path": "web/src/App.tsx", "type": "blob"},
                        {"path": "web/src/index.ts", "type": "blob"},
                        {"path": "dist/bundle.js", "type": "blob"},  # ignored!
                    ],
                },
            )
        if path == f"/repos/{repo}/contents/README.md":
            return httpx.Response(200, json={"encoding": "base64", "content": readme_b64})
        if path == f"/repos/{repo}/contents/package.json":
            return httpx.Response(200, json={"encoding": "base64", "content": pkg_b64})
        return httpx.Response(404, json={"message": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http:
        idx = await wiki.index_repo(repo, token="ghs_test", client=http)

    assert idx["status"] == "ready"
    assert idx["branch"] == "main"
    assert idx["indexed_sha"] == "abc1234567890"
    assert idx["file_count"] == 6  # dist/bundle.js excluded
    assert idx["ignored_count"] == 1
    mod_ids = {m["id"] for m in idx["modules"]}
    assert "backend" in mod_ids
    assert "web" in mod_ids
    assert "npm run test" in idx["pages"]["getting_started"]["commands"]["test"]

    # Grounded Q&A works after indexing
    qa = await wiki.ask_wiki(repo, "Where is the backend module?")
    assert qa["indexed"] is True
    assert any("backend" in r["label"].lower() for r in qa["references"])

    # Disabling blocks indexing again
    wiki.update_wiki_settings(repo, {"enabled": False})
    with pytest.raises(PermissionError):
        await wiki.index_repo(repo, token="ghs_test")

    assert wiki.clear_wiki_index(repo) is True
    assert wiki.get_wiki_index(repo) is None


# ---------------------------------------------------------------------------
# 3. AI Coding Agent Fixes (Preview, Stacked PR, Push, Fork Guard, @pr-agent fix)
# ---------------------------------------------------------------------------


def test_apply_line_suggestion_and_text_edits():
    src = "def add(a, b):\n    return a - b\n"
    patched = autofix.apply_line_suggestion(src, 2, 2, "    return a + b")
    assert patched == "def add(a, b):\n    return a + b\n"

    updated, count = autofix.apply_text_edits(
        src,
        [{"old_text": "return a - b", "new_text": "return a + b"}],
    )
    assert count == 1
    assert "return a + b" in updated

    # Ambiguous anchor (appears twice) is safely skipped
    dup = "x = 1\nx = 1\n"
    unchanged, cnt = autofix.apply_text_edits(dup, [{"old_text": "x = 1", "new_text": "x = 2"}])
    assert cnt == 0
    assert unchanged == dup


def test_unified_diff_marks_missing_final_newline():
    diff = autofix_service._unified_diff("app.py", "before", "after")
    assert "-before\n" in diff
    assert "+after\n" in diff
    assert "\\ No newline at end of file" in diff
    assert "-before+after" not in diff


def test_autofix_rejects_ambiguous_fingerprint_prefix():
    repo = "acme/app"
    pr_num = 43
    fp1 = "a" * 32
    fp2 = "a" * 31 + "b"
    for fp in (fp1, fp2):
        store.rset_json(
            dm.finding_key(repo, pr_num, fp),
            {
                "fingerprint": fp,
                "file": "app.py",
                "start_line": 1,
                "end_line": 1,
                "severity": "critical",
                "category": "bug",
                "title": "Issue",
                "state": "open",
            },
        )
    res = asyncio.run(
        autofix.run_pr_fix(repo, pr_num, fingerprints=["a" * 12], mode="preview", token="ghs_test")
    )
    assert res["status"] == "failed"
    assert "Ambiguous fingerprint prefix" in (res.get("error") or "")
    assert not res.get("files_changed")


@pytest.mark.anyio
async def test_autofix_preview_stacked_push_and_fork_guard():
    repo = "acme/app"
    pr_num = 42
    fp = dm.finding_fingerprint("app.py", "return a - b", "bug", "Wrong arithmetic operator")
    store.rset_json(
        dm.finding_key(repo, pr_num, fp),
        {
            "fingerprint": fp,
            "file": "app.py",
            "start_line": 2,
            "end_line": 2,
            "severity": "critical",
            "category": "bug",
            "title": "Wrong arithmetic operator",
            "body": "Should add instead of subtract.",
            "suggestion_patch": "    return a + b",
            "state": "open",
        },
    )

    file_b64 = base64.b64encode(b"def add(a, b):\n    return a - b\n").decode()
    created_refs: list[dict] = []
    created_prs: list[dict] = []
    seen_auth_headers: list[str] = []

    def _make_handler(is_fork: bool = False):
        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            method = request.method
            # Regression (token shadowing): the fp-selection loop variable
            # must never rebind the GitHub token sent as Bearer.
            seen_auth_headers.append(request.headers.get("authorization", ""))
            if method == "GET" and path == f"/repos/{repo}/pulls/{pr_num}":
                return httpx.Response(
                    200,
                    json={
                        "number": pr_num,
                        "title": "Add helper",
                        "head": {
                            "sha": "headsha1234",
                            "ref": "feat/add",
                            "repo": {"full_name": "external-fork/app" if is_fork else repo},
                        },
                        "base": {"ref": "main"},
                    },
                )
            if method == "GET" and path == f"/repos/{repo}/contents/app.py":
                return httpx.Response(200, json={"encoding": "base64", "content": file_b64})
            if method == "GET" and path == f"/repos/{repo}/git/commits/headsha1234":
                return httpx.Response(200, json={"tree": {"sha": "treesha1"}})
            if method == "POST" and path == f"/repos/{repo}/git/blobs":
                return httpx.Response(201, json={"sha": "blobsha1"})
            if method == "POST" and path == f"/repos/{repo}/git/trees":
                return httpx.Response(201, json={"sha": "newtreesha1"})
            if method == "POST" and path == f"/repos/{repo}/git/commits":
                return httpx.Response(201, json={"sha": "newcommitsha99"})
            if method == "POST" and path == f"/repos/{repo}/git/refs":
                body = json.loads(request.content.decode())
                created_refs.append(body)
                return httpx.Response(201, json={"ref": body["ref"]})
            if method == "POST" and path == f"/repos/{repo}/pulls":
                body = json.loads(request.content.decode())
                created_prs.append(body)
                return httpx.Response(201, json={"number": 43, "html_url": f"https://github.com/{repo}/pull/43"})
            if method == "PATCH" and path == f"/repos/{repo}/git/refs/heads/feat/add":
                return httpx.Response(200, json={"ref": "refs/heads/feat/add"})
            return httpx.Response(404, json={"message": f"unhandled {method} {path}"})
        return _handler

    # 1. Fork PR refuses stacked/push
    async with httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(is_fork=True))) as http:
        fork_res = await autofix.run_pr_fix(
            repo, pr_num, fingerprints=[fp], mode="stacked", token="ghs_test", client=http
        )
    assert fork_res["status"] == "failed"
    assert "fork" in (fork_res.get("error") or "").lower()

    # 2. Preview mode produces verified diff without mutating GitHub
    async with httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(is_fork=False))) as http:
        prev_res = await autofix.run_pr_fix(
            repo, pr_num, fingerprints=[fp], mode="preview", token="ghs_test", client=http
        )
    assert prev_res["status"] == "preview"
    assert "-    return a - b" in prev_res["diff"]
    assert "+    return a + b" in prev_res["diff"]
    assert created_prs == []

    # 3. Stacked mode creates branch, commits, and opens a stacked PR, but the
    # original finding stays open until that PR is merged and re-reviewed.
    async with httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(is_fork=False))) as http:
        stk_res = await autofix.run_pr_fix(
            repo, pr_num, scope="all-critical", mode="stacked", token="ghs_test", client=http
        )
    assert stk_res["status"] == "completed"
    assert stk_res["commit_sha"] == "newcommitsha99"
    assert stk_res["pr_url"] == f"https://github.com/{repo}/pull/43"
    assert len(created_refs) == 1
    assert created_prs[0]["base"] == "feat/add"

    # Finding remains open because the fix is not on the PR head yet.
    f_after = store.rget_json(dm.finding_key(repo, pr_num, fp))
    assert f_after is not None and f_after["state"] == "open"
    assert "fix_commit_sha" not in f_after

    # 4. Prefix selection path (unique fingerprint prefix) also sends the
    #    real GitHub token, not the prefix, as the Bearer credential.
    async with httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(is_fork=False))) as http:
        prefix_res = await autofix.run_pr_fix(
            repo, pr_num, fingerprints=[fp[:12]], mode="preview", token="ghs_test", client=http  # nosec B106
        )
    assert prefix_res["status"] == "preview"  # nosec B101

    # Every request so far (exact-fingerprint fork/preview runs above, the
    # all-critical stacked run, and this prefix run) used the real token.
    assert seen_auth_headers, "expected captured Authorization headers"  # nosec B101
    assert all(h == "Bearer ghs_test" for h in seen_auth_headers), seen_auth_headers  # nosec B101

    # 5. Push mode: a pushed patch is applied != resolved, so the finding
    #    must stay open (fix metadata recorded) until the next review
    #    verifies it.
    async with httpx.AsyncClient(transport=httpx.MockTransport(_make_handler(is_fork=False))) as http:
        push_res = await autofix.run_pr_fix(
            repo, pr_num, fingerprints=[fp], mode="push", token="ghs_test", client=http  # nosec B106
        )
    assert push_res["status"] == "completed"  # nosec B101
    f_pushed = store.rget_json(dm.finding_key(repo, pr_num, fp))
    assert f_pushed is not None  # nosec B101
    assert f_pushed["state"] == "open"  # patch applied != resolved  # nosec B101
    assert "resolved_at" not in f_pushed  # nosec B101
    assert f_pushed["fix_commit_sha"] == "newcommitsha99"  # nosec B101
    assert all(h == "Bearer ghs_test" for h in seen_auth_headers), seen_auth_headers  # nosec B101

    # Fix runs are persisted and listable
    runs = autofix.list_fix_runs(repo, pr_num)
    assert len(runs) == 5  # nosec B101


def test_chat_parse_fix_command():
    assert chat.parse_agent_command("@pr-agent fix all-critical") == ("fix", "all-critical")
    assert chat.parse_agent_command("@pr-agent autofix") == ("fix", "")
    assert chat.parse_agent_command("@pr-agent fix-it handle null input") == ("fix", "handle null input")


# ---------------------------------------------------------------------------
# 4. FastAPI HTTP Route Smoke Tests
# ---------------------------------------------------------------------------


def test_http_routes_memory_wiki_fixes():
    client = TestClient(backend_main.app)

    # Org memory HTTP CRUD
    r = client.post("/orgs/acme/memory", json={"text": "Use UTC timestamps everywhere", "blocking": True})
    assert r.status_code == 200
    org_id = r.json()["id"]
    assert len(client.get("/orgs/acme/memory").json()["items"]) == 1

    # Repo memory recall & hygiene HTTP routes
    r2 = client.post("/repos/acme/api/memory/recall", json={"changed_paths": ["src/time.py"], "diff_text": "utc"})
    assert r2.status_code == 200
    assert len(r2.json()["matches"]) == 1
    assert r2.json()["matches"][0]["inherited_org"] == "acme"

    hyg = client.get("/repos/acme/api/memory/hygiene")
    assert hyg.status_code == 200
    assert hyg.json()["health_score"] == 100

    # Repo Wiki HTTP opt-in guard (409 when disabled)
    w0 = client.get("/repos/acme/api/wiki")
    assert w0.status_code == 200
    assert w0.json()["settings"]["enabled"] is False

    idx_blocked = client.post("/repos/acme/api/wiki/index", json={"force": False})
    assert idx_blocked.status_code == 409

    ask_blocked = client.post("/repos/acme/api/wiki/ask", json={"question": "What does this repo do?"})
    assert ask_blocked.status_code == 409

    w_en = client.put("/repos/acme/api/wiki/settings", json={"enabled": True, "auto_update_on_merge": False})
    assert w_en.status_code == 200
    assert w_en.json()["settings"]["enabled"] is True

    # Pull fixes list route
    fx = client.get("/repos/acme/api/pulls/1/fixes")
    assert fx.status_code == 200
    assert fx.json()["items"] == []

    # Cleanup org memory via HTTP
    assert client.delete(f"/orgs/acme/memory/{org_id}").status_code == 200
