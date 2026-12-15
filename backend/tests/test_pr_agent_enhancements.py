"""Tests for enhanced PR Agent features:
- Deterministic static & security diff scanner (`review/scanner.py`)
- Custom pre-merge checks & linked-issue evaluation (`review/pipeline.py`, `review/publisher.py`, `merge/signals.py`)
- Expanded `@pr-agent` chat commands (`describe`, `tests`, `security`)
- `GET /analytics` & `GET /repos/{owner}/{name}/pulls` API endpoints
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import chat  # noqa: E402
import datamodel as dm  # noqa: E402
import main  # noqa: E402
import store  # noqa: E402
from merge import score as merge_score  # noqa: E402
from merge import signals as merge_signals  # noqa: E402
from review import pipeline, publisher, scanner  # noqa: E402
from review.diff import parse_unified_diff  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_auth(monkeypatch):
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    yield


# ---------------------------------------------------------------------------
# 1. Static & Security Diff Scanner
# ---------------------------------------------------------------------------


def test_scanner_detects_secrets_sql_yaml_and_breakpoint():
    diff_text = """diff --git a/app/service.py b/app/service.py
--- a/app/service.py
+++ b/app/service.py
@@ -1,3 +1,11 @@
+import yaml
+import subprocess
+
+def load_cfg(raw, user_id, cur):
+    AWS_KEY = "AKIA1234567890ABCDEF"
+    cfg = yaml.load(raw)
+    cur.execute(f"SELECT * FROM users WHERE id = {user_id}")
+    subprocess.run("echo " + user_id, shell=True)
+    breakpoint()
+    return cfg
"""
    parsed = parse_unified_diff(diff_text)
    hits = scanner.scan_parsed_diff(parsed)
    titles = {h.title for h in hits}

    assert "Possible hardcoded AWS access key ID" in titles
    assert "Unsafe yaml.load() without SafeLoader" in titles
    assert "Potential SQL injection via string formatting" in titles
    assert "Subprocess invoked with shell=True" in titles
    assert "Debug breakpoint left in code" in titles

    yaml_hit = next(h for h in hits if "yaml.load" in h.title)
    assert yaml_hit.source == "tool"
    assert yaml_hit.suggestion_patch == "    cfg = yaml.safe_load(raw)"
    assert yaml_hit.start_line == 6


def test_scanner_skips_placeholders_comments_and_test_files():
    diff_text = """diff --git a/tests/test_auth.py b/tests/test_auth.py
--- a/tests/test_auth.py
+++ b/tests/test_auth.py
@@ -1,2 +1,5 @@
+def test_dummy():
+    # AWS_KEY = "AKIA1234567890ABCDEF"
+    api_key = "example_placeholder_key_1234567890"
+    return api_key
"""
    parsed = parse_unified_diff(diff_text)
    hits = scanner.scan_parsed_diff(parsed)
    assert hits == []


def test_pass_c_dedupes_llm_finding_overlapping_tool_finding():
    diff_text = """diff --git a/app/cfg.py b/app/cfg.py
--- a/app/cfg.py
+++ b/app/cfg.py
@@ -1,2 +1,4 @@
+import yaml
+def parse(s):
+    return yaml.load(s)
"""
    parsed = parse_unified_diff(diff_text)
    tool_hits = scanner.scan_parsed_diff(parsed)
    assert len(tool_hits) == 1

    llm_dup = dm.Finding(
        file="app/cfg.py",
        start_line=3,
        end_line=3,
        side="RIGHT",
        severity="major",
        category="security",
        title="Insecure YAML deserialization",
        body="Use safe_load",
        confidence=0.85,
        source="llm",
    )
    stats: dict[str, int] = {}
    verified = pipeline.verify_and_filter_findings(
        [*tool_hits, llm_dup], parsed, profile="chill", stats=stats
    )
    assert len(verified) == 1
    assert verified[0]["source"] == "llm"
    assert stats["dropped_duplicate"] == 1

    # And when LLM misses the issue, the deterministic tool finding is still kept
    verified_tool_only = pipeline.verify_and_filter_findings(
        tool_hits, parsed, profile="chill"
    )
    assert len(verified_tool_only) == 1
    assert verified_tool_only[0]["source"] == "tool"


# ---------------------------------------------------------------------------
# 2. Custom Pre-Merge Checks & Linked-Issue Evaluation
# ---------------------------------------------------------------------------


def test_extract_linked_issue_numbers():
    nums = pipeline.extract_linked_issue_numbers(
        "fix: handle retries (Fixes #42)",
        "Closes #42, resolves #108, and also Fix #7.",
    )
    assert nums == [42, 108, 7]


@pytest.mark.anyio
@pytest.mark.parametrize("reply", [
    {},
    {"checks": [{"name": "Review", "passed": "false", "detail": ""}], "linked_issues": 3},
    {"checks": [{"name": "Review", "passed": True, "detail": ""}],
     "linked_issues": [{"number": 42, "addressed": "unknown", "evidence": ""}]},
])
async def test_pre_merge_evaluation_requires_valid_results_for_every_item(reply):
    async def fake_llm(messages, json_mode):
        return json.dumps(reply)

    out = await pipeline.evaluate_pre_merge_checks(
        parse_unified_diff(""),
        {"repo": "octo/api", "pr_number": 7},
        checks=[{"name": "Review"}],
        linked_issues=[{"number": 42}],
        llm_call=fake_llm,
    )
    assert out["status"] == "failed"
    assert "linked issue assessment" in out["reason"]
    assert out["linked_issues"] == []


@pytest.mark.anyio
async def test_evaluate_pre_merge_checks_and_merge_signals_integration():
    diff_text = """diff --git a/api/routes.py b/api/routes.py
--- a/api/routes.py
+++ b/api/routes.py
@@ -1,2 +1,4 @@
+def new_endpoint():
+    return {"ok": True}
"""
    parsed = parse_unified_diff(diff_text)

    async def fake_llm(messages, json_mode):
        return json.dumps({
            "checks": [
                {"name": "Update CHANGELOG", "passed": False, "detail": "CHANGELOG.md was not updated."},
                {"name": "No debug prints", "passed": True, "detail": "No debug statements found."},
            ],
            "linked_issues": [
                {"number": 42, "addressed": "yes", "evidence": "Added new_endpoint() as requested."},
            ],
        })

    out = await pipeline.evaluate_pre_merge_checks(
        parsed,
        {"repo": "octo/api", "pr_number": 7, "title": "Add endpoint", "body": "Fixes #42"},
        checks=[
            {"name": "Update CHANGELOG", "instructions": "Public API changes update CHANGELOG.md", "mode": "error"},
            {"name": "No debug prints", "instructions": "No print() left behind", "mode": "warning"},
        ],
        linked_issues=[{"number": 42, "title": "Add health endpoint", "body": "Need /health", "html_url": "https://github.com/octo/api/issues/42"}],
        llm_call=fake_llm,
    )
    assert out["status"] == "done"
    assert len(out["checks"]) == 2
    assert out["checks"][0]["passed"] is False
    assert out["checks"][0]["mode"] == "error"
    assert out["linked_issues"][0]["addressed"] == "yes"

    # Persist and verify merge signals picks up the failed error check automatically
    publisher.save_custom_check_results(
        "octo/api",
        7,
        "abc1234",
        checks=out["checks"],
        linked_issues=out["linked_issues"],
    )
    _, sigs = await merge_signals.collect_signals(
        "octo/api",
        7,
        github_token="",
        pr_data={"head": {"sha": "abc1234"}, "base": {"ref": "main"}, "title": "Add endpoint", "body": "Long enough PR description for readiness."},
        diff_files=[{"filename": "api/routes.py"}],
    )
    assert len(sigs.custom_check_failures) == 1
    assert sigs.custom_check_failures[0]["name"] == "Update CHANGELOG"

    report = merge_score.compute_readiness("octo/api", 7, "abc1234", sigs)
    assert report.band == "blocked"
    assert any(it.code == "custom_error" and "Update CHANGELOG" in it.text for it in report.items)

    # Render summary comment includes both tables
    md = publisher.render_summary_comment(
        {"summary": "Added endpoint", "effort": 2, "file_table": []},
        [],
        agent_key="a1",
        agent_name="PR Agent",
        pre_merge_checks=out["checks"],
        linked_issues=out["linked_issues"],
    )
    assert "### Pre-merge checks" in md
    assert "Update CHANGELOG" in md
    assert "### Linked issues assessment" in md
    assert "#42 Add health endpoint" in md


# ---------------------------------------------------------------------------
# 3. Expanded @pr-agent Chat Commands
# ---------------------------------------------------------------------------


def test_parse_new_chat_commands():
    assert chat.parse_agent_command("@pr-agent describe") == ("describe", "")
    assert chat.parse_agent_command("@pr-agent summary apply") == ("describe", "apply")
    assert chat.parse_agent_command("@pr-agent tests auth edge cases") == ("tests", "auth edge cases")
    assert chat.parse_agent_command("@pr-agent security") == ("security", "")
    assert chat.parse_agent_command("@pr-agent audit sql") == ("security", "sql")


@pytest.mark.anyio
async def test_chat_describe_apply_and_security(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    posted_replies: list[dict[str, Any]] = []
    patched_prs: list[dict[str, Any]] = []

    diff_body = """diff --git a/app/db.py b/app/db.py
--- a/app/db.py
+++ b/app/db.py
@@ -1,1 +1,3 @@
+def fetch(cur, uid):
+    return cur.execute(f"SELECT * FROM users WHERE id = {uid}")
"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "openrouter.ai" in url:
            return httpx.Response(200, json={"choices": [{"message": {"content": "### Summary\nAdds user fetch query."}}]})
        if request.method == "GET" and url.endswith("/repos/octo/api/pulls/5"):
            if "diff" in request.headers.get("accept", ""):
                return httpx.Response(200, text=diff_body)
            return httpx.Response(200, json={"title": "Add db fetch"})
        if request.method == "PATCH" and url.endswith("/repos/octo/api/pulls/5"):
            patched_prs.append(json.loads(request.content.decode()))
            return httpx.Response(200, json={"id": 5})
        if request.method == "POST" and url.endswith("/issues/5/comments"):
            posted_replies.append(json.loads(request.content.decode()))
            return httpx.Response(201, json={"id": 99})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res_desc = await chat.handle_pr_mention(
            "octo/api",
            5,
            body="@pr-agent describe apply",
            author="alice",
            association="OWNER",
            github_token="ghp_fake",
            client=client,
        )
        assert res_desc["command"] == "describe"
        assert res_desc["describe"]["applied"] is True
        assert len(patched_prs) == 1

        res_sec = await chat.handle_pr_mention(
            "octo/api",
            5,
            body="@pr-agent security",
            author="alice",
            association="OWNER",
            github_token="ghp_fake",
            client=client,
        )
        assert res_sec["command"] == "security"
        assert res_sec["security"]["static_findings_count"] >= 1
        assert "SQL injection" in res_sec["reply"]


# ---------------------------------------------------------------------------
# 4. Analytics & Open PR List Endpoints
# ---------------------------------------------------------------------------


def test_analytics_endpoint_aggregates_store_state():
    # Seed findings, inbox PR, memory, and runs
    publisher.save_pr_findings(
        "octo/api",
        10,
        [
            {"file": "a.py", "start_line": 1, "end_line": 1, "severity": "critical", "category": "security", "title": "SQLi", "source": "tool", "state": "open"},
            {"file": "b.py", "start_line": 2, "end_line": 2, "severity": "major", "category": "bug", "title": "Null deref", "source": "llm", "state": "resolved"},
            {"file": "c.py", "start_line": 3, "end_line": 3, "severity": "nit", "category": "style", "title": "Spacing", "source": "llm", "state": "dismissed"},
        ],
    )
    store.rset_json(
        "prinbox:octo/api:10",
        {
            "repo": "octo/api",
            "pr_number": 10,
            "title": "Demo PR",
            "state": "open",
            "score": 49,
            "band": "blocked",
            "blockers_count": 1,
            "updated_at": "2026-12-01T00:00:00Z",
        },
    )
    store.rset_json(
        dm.memory_key("octo/api", "m1"),
        {"id": "m1", "kind": "learning", "text": "Use parameterized queries", "status": "active", "hits": 4, "blocking": True},
    )
    store.rset_json(
        "run:r1",
        {"run_id": "r1", "repo": "octo/api", "pr_number": 10, "status": "completed"},
    )

    tc = TestClient(main.app)
    resp = tc.get("/analytics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["prs"]["total"] == 1
    assert data["prs"]["open"] == 1
    assert data["prs"]["avg_score"] == 49.0
    assert data["prs"]["bands"]["blocked"] == 1
    assert data["findings"]["total"] == 3
    assert data["findings"]["by_severity"]["critical"] == 1
    assert data["findings"]["by_source"]["tool"] == 1
    assert data["findings"]["by_state"]["dismissed"] == 1
    # 2 actionable (open+resolved) / 3 total = 66.7%
    assert data["findings"]["signal_rate"] == 66.7
    assert data["memory"]["by_status"]["active"] == 1
    assert data["memory"]["top_learnings"][0]["hits"] == 4
    assert data["runs"]["completed"] == 1


def test_review_operator_token_is_scoped_to_one_repository(monkeypatch):
    monkeypatch.setenv("BACKEND_API_TOKEN", "admin-test-token")
    monkeypatch.setenv("BACKEND_REVIEW_TOKEN", "review-test-token")
    monkeypatch.setenv("BACKEND_REVIEW_REPO", "owner/allowed")
    monkeypatch.setattr(main.runtime_settings, "refresh", lambda: None)

    review_calls = []

    async def review(repo, pr_number, *, force_full, run_id=None):
        review_calls.append((repo, pr_number, force_full, run_id))
        return {"repo": repo, "pr_number": pr_number}

    monkeypatch.setattr(main, "_run_manual_review_for_pr", review)
    # Queued reviews now dispatch via enqueue_dispatch/SandboxRouter (unified
    # with durable delivery) instead of the in-process manual-review task.
    dispatched = []

    def fake_enqueue(cfg, pr_job, run_id):
        dispatched.append((dict(cfg), dict(pr_job), run_id))
        return False

    monkeypatch.setattr(main, "enqueue_dispatch", fake_enqueue)

    async def fake_head_meta(repo, pr_number, fallback_title):
        return ("d" * 40, "feature", "")

    monkeypatch.setattr(main, "_fetch_pr_head_meta", fake_head_meta)
    monkeypatch.setattr(main, "_repo_test_command", lambda repo: "pytest -q")
    client = TestClient(main.app)
    operator = {"Authorization": "Bearer review-test-token"}
    admin = {"Authorization": "Bearer admin-test-token"}
    assert client.post("/repos/Owner/Allowed/pulls/3/review", headers=operator).status_code == 200
    assert client.post("/repos/Owner/Other/pulls/3/review", headers=operator).status_code == 401
    assert client.get("/github-app/health", headers=operator).status_code == 401
    assert client.post("/repos/Owner/Other/pulls/3/review", headers=admin).status_code == 200
    queued = client.post(
        "/repos/Owner/Allowed/pulls/3/review", headers=operator, json={"queued": True, "force_full": True}
    ).json()
    assert queued["status"] == "queued"
    assert queued["durable"] is False  # nosec B101
    assert len(review_calls) == 2  # sync calls only; queued no longer uses the manual-review task  # nosec B101
    assert dispatched[-1][2] == queued["run_id"]  # nosec B101
    assert dispatched[-1][1] == {  # nosec B101
        "repo": "Owner/Allowed", "pr_number": 3, "sha": "d" * 40,
        "action": "manual", "force_full": True, "test_command": "pytest -q",
    }


def test_lightweight_runtime_serves_health_without_accepting_review_work(monkeypatch):
    monkeypatch.setenv("PR_AGENT_LIGHTWEIGHT_ONLY", "1")
    with TestClient(main.app) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/repos/Owner/Allowed/pulls/3/review").status_code == 503
        assert client.post("/webhooks/github").status_code == 503


def test_installation_webhooks_do_not_auto_add_repos_but_clean_up_removed(monkeypatch):
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(main, "GITHUB_WEBHOOK_SECRET", "")
    tc = TestClient(main.app)

    # 1. App installation created -> caches installation IDs without auto-adding repos to agents
    r1 = tc.post(
        "/webhooks/github",
        headers={"X-GitHub-Event": "installation", "X-GitHub-Delivery": "auto-inst-1"},
        json={
            "action": "created",
            "installation": {"id": 99},
            "repositories": [{"full_name": "acme/api"}, {"full_name": "acme/web"}],
        },
    )
    assert r1.status_code == 202
    assert tc.get("/agents").json() == []
    assert store.rget("ghinst:acme/api") == "99"

    # 2. User explicitly adds acme/api and acme/web to an agent
    created = tc.post("/agents", json={"name": "My Reviewer", "target_repos": ["acme/api", "acme/web"]})
    assert created.status_code == 200

    # 3. installation_repositories adds acme/cli (NOT auto-added) and removes acme/web (cleaned up)
    r2 = tc.post(
        "/webhooks/github",
        headers={"X-GitHub-Event": "installation_repositories", "X-GitHub-Delivery": "auto-inst-2"},
        json={
            "action": "added",
            "installation": {"id": 99},
            "repositories_added": [{"full_name": "acme/cli"}],
            "repositories_removed": [{"full_name": "acme/web"}],
        },
    )
    assert r2.status_code == 202
    agents_after = tc.get("/agents").json()
    assert agents_after[0]["target_repos"] == ["acme/api"]


# ---------------------------------------------------------------------------
# 5. Phase-0: mandatory secret scan (tools=[]) & credential redaction
# ---------------------------------------------------------------------------


def test_deterministic_scan_secret_rules_run_with_empty_tools():
    diff_text = """diff --git a/app/service.py b/app/service.py
--- a/app/service.py
+++ b/app/service.py
@@ -1,3 +1,6 @@
+import yaml
+def load_cfg(raw):
+    AWS_KEY = "AKIA1234567890ABCDEF"
+    cfg = yaml.load(raw)
+    return cfg
"""
    parsed = parse_unified_diff(diff_text)

    # API/UI-created agents default to tools=[]: secret rules are mandatory,
    # the full rule set is still tool-gated.
    secret_only = publisher._deterministic_tool_findings(parsed, configured_tools=[])
    secret_titles = {h.title for h in secret_only}
    assert "Possible hardcoded AWS access key ID" in secret_titles  # nosec B101
    assert all(h.source == "tool" for h in secret_only)  # nosec B101
    assert "Unsafe yaml.load() without SafeLoader" not in secret_titles  # nosec B101

    full = publisher._deterministic_tool_findings(parsed, configured_tools=["security"])
    full_titles = {h.title for h in full}
    assert "Possible hardcoded AWS access key ID" in full_titles  # nosec B101
    assert "Unsafe yaml.load() without SafeLoader" in full_titles  # nosec B101


def test_deterministic_scan_secrets_not_starved_by_full_scan_cap():
    # With a scan tool configured, enough earlier non-secret hits must not
    # fill the 25-hit cap and hide a secret in a later file.
    def _yaml_file(name: str) -> str:
        lines = "".join("+" + f"    cfg{i} = yaml.load(raw{i})\n" for i in range(12))
        return (
            f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"
            f"@@ -0,0 +1,12 @@\n{lines}"
        )

    secret_file = (  # nosec B105 - fake AWS key inside a synthetic diff fixture
        "diff --git a/d.py b/d.py\n--- a/d.py\n+++ b/d.py\n"
        '@@ -0,0 +1,1 @@\n+AWS_KEY = "AKIA1234567890ABCDEF"\n'
    )
    diff_text = "".join(_yaml_file(n) for n in ("a.py", "b.py", "c.py")) + secret_file
    parsed = parse_unified_diff(diff_text)
    full = publisher._deterministic_tool_findings(parsed, configured_tools=["security"])
    titles = {h.title for h in full}
    assert "Possible hardcoded AWS access key ID" in titles  # nosec B101
    assert len(full) <= 25  # nosec B101


def test_redact_text_redacts_credentials_and_preserves_normal_code():
    import redaction

    aws_key = "AKIA1234567890ABCDEF"
    gh_token = "ghp_" + "A1b2" * 10
    text = (
        f'AWS_KEY = "{aws_key}"\n'
        f'GITHUB_TOKEN = "{gh_token}"\n'
        'api_key = "super-secret-value-123456"\n'
        'password: "hunter2-hunter2"\n'
        "Authorization: Bearer abcdef0123456789.token-value\n"
        "OpenAI key sk-" + "Ab3dEf7h" * 4 + " end\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIsecretmaterial\n-----END RSA PRIVATE KEY-----\n"
        "def add(a, b):\n    return a + b\n"
        "token = os.environ['API_TOKEN']\n"
        "expected = get_secret(); return token == expected\n"
    )
    out = redaction.redact_text(text)
    for secret in (aws_key, gh_token, "super-secret-value-123456", "hunter2-hunter2",
                   "abcdef0123456789.token-value", "Ab3dEf7h" * 4, "MIIsecretmaterial"):
        assert secret not in out  # nosec B101
    assert "[REDACTED]" in out  # nosec B101
    # Normal code is unchanged.
    assert "def add(a, b):\n    return a + b\n" in out  # nosec B101
    assert "token = os.environ['API_TOKEN']" in out  # nosec B101
    assert "return token == expected" in out  # nosec B101
    assert redaction.redact_text("") == ""  # nosec B101
    assert redaction.redact_text(None) == ""  # type: ignore[arg-type]  # nosec B101


def test_redact_text_quoted_credential_keys():
    import redaction

    # JSON / dict / YAML forms: quoted key, single or double quotes, spaces
    # around the colon — only the inner value is replaced, structure kept.
    cases = [
        ('{"password": "my-secret-pass-123"}', "my-secret-pass-123", '"password": "[REDACTED]"'),
        ("{'api_key': 'api-secret-value-123'}", "api-secret-value-123", "'api_key': '[REDACTED]'"),
        ('"token" : "tok-secret-value-123"', "tok-secret-value-123", '"token" : "[REDACTED]"'),
        ("password: plain-secret-12345\n", "plain-secret-12345", "password: [REDACTED]"),
        # Short values assigned to credential keys are still secrets.
        ('password = "x9!"\n', "x9!", 'password = "[REDACTED]"'),
        ('{"token": "ab12"}', "ab12", '"token": "[REDACTED]"'),
        ("password: a1b2\n", "a1b2", "password: [REDACTED]"),
    ]
    for text, secret, expected in cases:
        out = redaction.redact_text(text)
        assert secret not in out, text  # nosec B101
        assert expected in out, (text, out)  # nosec B101

    # Env lookups, function calls and == comparisons are left unchanged.
    for unchanged in (
        "pwd = get_password()\n",
        "password = get_password()\n",
        'if password == "x":\n    pass\n',
        'token = os.environ["API_TOKEN"]\n',
        "return token == expected\n",
        # Keys merely containing a credential word are not credentials.
        'token_type: "bearer"\n',
        'password_hint: "enter-a-long-hint-here"\n',
        'mode = "fast"\n',
    ):
        assert redaction.redact_text(unchanged) == unchanged  # nosec B101


def test_autofix_rejects_edits_containing_redacted_placeholder():
    from autofix import service as autofix_service

    assert autofix_service._contains_redacted_marker('x = "[REDACTED]"')  # nosec B101
    assert not autofix_service._contains_redacted_marker("x = 1")  # nosec B101

    content = "x = 1\ny = 2\n"
    updated, count = autofix_service.apply_text_edits(
        content,
        [
            {"old_text": "x = 1", "new_text": 'x = "[REDACTED]"'},
            {"old_text": "y = 2", "new_text": "y = 3"},
            {"old_text": 'password = "[REDACTED]"', "new_text": "password = 'changed'"},
        ],
    )
    # Only the clean edit applies; placeholder edits are skipped.
    assert count == 1  # nosec B101
    assert updated == "x = 1\ny = 3\n"  # nosec B101

    # Line-suggestion path rejects placeholder patches too.
    assert autofix_service.apply_line_suggestion(content, 1, 1, 'x = "[REDACTED]"') is None  # nosec B101

    # Numbered-context helper omits placeholder lines (keeping the number).
    numbered = autofix_service._omit_redacted_lines(
        '1: x = 1\n2: password = "[REDACTED]"\nplain [REDACTED] line'
    )
    assert "[REDACTED" not in numbered  # nosec B101
    assert "1: x = 1" in numbered  # nosec B101
    assert "2: [redacted line omitted]" in numbered  # nosec B101
    assert "[redacted line omitted]" in numbered  # nosec B101


@pytest.mark.anyio
async def test_pre_merge_error_checks_fail_closed_on_evaluator_failure():
    parsed = parse_unified_diff(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,2 @@\n+x = 1\n"
    )
    checks = [
        {"name": "Blocking", "instructions": "must hold", "mode": "error"},
        {"name": "Advisory", "instructions": "nice to have", "mode": "warning"},
    ]

    async def boom(messages, json_mode):
        raise RuntimeError("provider down")

    out = await pipeline.evaluate_pre_merge_checks(
        parsed, {"repo": "o/r", "pr_number": 1}, checks=checks, llm_call=boom
    )
    by_name = {c["name"]: c for c in out["checks"]}
    assert by_name["Blocking"]["passed"] is False and by_name["Blocking"]["evaluated"] is False
    assert by_name["Advisory"]["passed"] is None

    async def garbage(messages, json_mode):
        return "not json at all"

    out = await pipeline.evaluate_pre_merge_checks(
        parsed, {"repo": "o/r", "pr_number": 1}, checks=checks, llm_call=garbage
    )
    assert {c["name"]: c["passed"] for c in out["checks"]} == {"Blocking": False, "Advisory": None}

    async def omits(messages, json_mode):
        # Omits the blocking check and returns a string verdict for the other.
        return json.dumps({"checks": [{"name": "Advisory", "passed": "false"}]})

    out = await pipeline.evaluate_pre_merge_checks(
        parsed, {"repo": "o/r", "pr_number": 1}, checks=checks, llm_call=omits
    )
    assert {c["name"]: c["passed"] for c in out["checks"]} == {"Blocking": False, "Advisory": False}
