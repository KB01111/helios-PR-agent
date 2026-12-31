"""Comprehensive unit & golden tests for the Phase 1 Native Structured Review Engine (`backend/review/`)."""
from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest

import datamodel as dm
import store
from review import (
    DiffFetchError,
    RepoConfig,
    budget_diff_by_risk,
    call_llm,
    extract_json,
    fetch_incremental_diff,
    find_finding_by_comment_id,
    findings_index_key,
    format_inline_comment,
    generate_findings,
    generate_walkthrough,
    get_last_reviewed_sha,
    list_pr_findings,
    load_repo_config,
    mark_outdated_findings,
    merge_agent_and_repo_config,
    parse_pragent_yaml,
    parse_unified_diff,
    pr_last_reviewed_key,
    publish_review,
    render_pragent_yaml,
    render_summary_comment,
    run_specialist_pass,
    run_structured_review,
    save_pr_findings,
    set_finding_state,
    set_last_reviewed_sha,
    should_auto_review,
    strip_code_fences,
    verify_and_filter_findings,
)
from sandboxes.providers_review import OPENROUTER_FALLBACK_MODEL, review_marker


# ---------------------------------------------------------------------------
# Sample diffs & fake HTTP helpers
# ---------------------------------------------------------------------------

SAMPLE_DIFF = """\
diff --git a/backend/auth.py b/backend/auth.py
index 1111111..2222222 100644
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -10,6 +10,8 @@ def verify_token(token: str) -> bool:
     if not token:
         return False
-    expected = get_secret()
-    return token == expected
+    expected = get_secret()
+    query = f"SELECT * FROM tokens WHERE val = '{token}'"
+    db.execute(query)
+    return token == expected
 
 def helper():
@@ -40,2 +42,3 @@ def helper():
     x = 1
+    y = x + 1
     return x
diff --git a/src/new_file.py b/src/new_file.py
new file mode 100644
--- /dev/null
+++ b/src/new_file.py
@@ -0,0 +1,4 @@
+def greet(name):
+    if not name:
+        return "hi"
+    return f"hello {name}"
diff --git a/old_removed.py b/old_removed.py
deleted file mode 100644
--- a/old_removed.py
+++ /dev/null
@@ -1,3 +0,0 @@
-def legacy():
-    return 42
-
"""


class _FakeResp:
    def __init__(self, status_code: int, data: Any = None, text: str = ""):
        self.status_code = status_code
        self._data = data
        if text:
            self.text = text
        elif isinstance(data, (dict, list)):
            self.text = json.dumps(data)
        else:
            self.text = str(data or "")

    def json(self) -> Any:
        if self._data is not None:
            return self._data
        return json.loads(self.text)


class _MockGitHubClient:
    """Scriptable async HTTP mock capturing every request for assertions."""

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None

    async def get(self, url: str, headers: dict | None = None, params: dict | None = None):
        req = {"method": "GET", "url": url, "headers": dict(headers or {}), "params": dict(params or {})}
        self.requests.append(req)
        response = self._handler("GET", url, headers or {}, params or {}, None)
        if ("/compare/" in url and (headers or {}).get("Accept") == "application/vnd.github+json"
                and response.status_code == 200 and response.text.startswith("diff --git")):
            baseline = url.rsplit("/", 1)[-1].split("...")[0]
            return _FakeResp(200, {"status": "ahead", "merge_base_commit": {"sha": baseline}})
        return response

    async def post(self, url: str, headers: dict | None = None, json: Any = None):
        req = {"method": "POST", "url": url, "headers": dict(headers or {}), "json": json}
        self.requests.append(req)
        return self._handler("POST", url, headers or {}, {}, json)

    async def patch(self, url: str, headers: dict | None = None, json: Any = None):
        req = {"method": "PATCH", "url": url, "headers": dict(headers or {}), "json": json}
        self.requests.append(req)
        return self._handler("PATCH", url, headers or {}, {}, json)


def _file_diff(path: str, n_lines: int, prefix: str = "val") -> str:
    body = "".join(f"+{prefix}_{i} = {i}\n" for i in range(n_lines))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{n_lines} @@\n"
        f"{body}"
    )


# ---------------------------------------------------------------------------
# 1. Diff parsing, line mapping, incremental fetch & risk budgeting
# ---------------------------------------------------------------------------


def test_parse_unified_diff_line_sets_and_code_lookup():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    assert parsed.paths == ["backend/auth.py", "src/new_file.py", "old_removed.py"]

    auth = parsed.get_file("backend/auth.py")
    assert auth is not None
    assert auth.status == "modified"
    assert auth.additions == 5
    assert auth.deletions == 2
    assert len(auth.hunks) == 2
    assert auth.hunks[0].section_header == "def verify_token(token: str) -> bool:"

    # Hunk 1 right lines: 10(ctx), 11(ctx), 12(add), 13(add), 14(add), 15(add), 16(ctx), 17(ctx)
    assert {10, 11, 12, 13, 14, 15, 16, 17}.issubset(auth.right_lines)
    assert {12, 13, 14, 15}.issubset(auth.added_lines)
    # Hunk 1 left lines: 10(ctx), 11(ctx), 12(del), 13(del), 14(ctx), 15(ctx)
    assert {10, 11, 12, 13, 14, 15}.issubset(auth.left_lines)
    assert auth.deleted_lines == {12, 13}
    assert "SELECT * FROM tokens" in auth.right_code[13]
    assert "return token == expected" in auth.left_code[13]
    # Hunk 2 right lines: 42(ctx), 43(add), 44(ctx)
    assert 43 in auth.added_lines
    assert 30 not in auth.right_lines
    assert auth.code_span(13, 14, "RIGHT") == (
        "    query = f\"SELECT * FROM tokens WHERE val = '{token}'\"\n    db.execute(query)"
    )
    assert parsed.get_file("./b/backend/auth.py") is None  # odd double prefix not matched
    assert parsed.get_file("b/backend/auth.py") is auth
    assert parsed.has_line("backend/auth.py", 13, "RIGHT") is True
    assert parsed.has_line("backend/auth.py", 999, "RIGHT") is False

    new_f = parsed.get_file("src/new_file.py")
    assert new_f is not None and new_f.status == "added"
    assert new_f.right_lines == {1, 2, 3, 4}
    assert new_f.left_lines == set()

    del_f = parsed.get_file("old_removed.py")
    assert del_f is not None and del_f.status == "deleted"
    assert del_f.left_lines == {1, 2, 3}
    assert del_f.right_lines == set()


def test_parse_unified_diff_no_newline_single_line_hunk_and_binary():
    diff = (
        "diff --git a/a.py b/a.py\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1 +1 @@\n"
        "-old\n"
        "\\ No newline at end of file\n"
        "+new\n"
        "\\ No newline at end of file\n"
        "diff --git a/logo.png b/logo.png\n"
        "Binary files a/logo.png and b/logo.png differ\n"
        "diff --git a/old_name.py b/new_name.py\n"
        "rename from old_name.py\n"
        "rename to new_name.py\n"
        "@@ -1,1 +1,2 @@\n"
        " keep\n"
        "+added\n"
    )
    parsed = parse_unified_diff(diff)
    a = parsed.get_file("a.py")
    assert a is not None
    assert a.left_lines == {1} and a.right_lines == {1}
    assert a.left_code[1] == "old" and a.right_code[1] == "new"

    logo = parsed.get_file("logo.png")
    assert logo is not None and logo.is_binary is True

    ren = parsed.get_file("new_name.py")
    assert ren is not None and ren.status == "renamed" and ren.old_path == "old_name.py"
    assert ren.added_lines == {2}
    assert "[R2] +added" in ren.render_numbered()


def test_fetch_incremental_diff_compare_and_fallbacks():
    inc_diff = _file_diff("src/app.py", 3)
    full_diff = _file_diff("src/full.py", 4)

    # 1. Incremental happy path
    def ok_compare(method, url, headers, params, body):
        assert "/compare/aaa1111...bbb2222" in url
        if headers["Accept"] == "application/vnd.github+json":
            return _FakeResp(200, {"status": "ahead", "merge_base_commit": {"sha": "aaa1111"}})
        assert headers["Accept"] == "application/vnd.github.diff"
        return _FakeResp(200, text=inc_diff)

    client = _MockGitHubClient(ok_compare)
    res = asyncio.run(fetch_incremental_diff(client, "o/r", 7, "base000", "bbb2222", "aaa1111", "tok"))
    assert res.is_incremental is True
    assert res.incremental_from == "aaa1111"
    assert res.diff == inc_diff

    # 2. Same head SHA short-circuits cleanly
    res_same = asyncio.run(fetch_incremental_diff(client, "o/r", 7, "base000", "aaa1111", "aaa1111", "tok"))
    assert res_same.is_incremental is True and res_same.diff == ""

    # 3. Compare returns 404 (force push) -> falls back to full PR diff
    def compare_404(method, url, headers, params, body):
        if "/compare/" in url:
            return _FakeResp(404, {"message": "Not Found"})
        if url.endswith("/pulls/7"):
            return _FakeResp(200, text=full_diff)
        raise AssertionError(url)

    client2 = _MockGitHubClient(compare_404)
    res2 = asyncio.run(fetch_incremental_diff(client2, "o/r", 7, "base000", "bbb2222", "deadbeef", "tok"))
    assert res2.is_incremental is False
    assert res2.diverged
    assert res2.incremental_from is None
    assert res2.diff == full_diff
    assert any("falling back to full PR diff" in n for n in res2.notes)

    def diverged(method, url, headers, params, body):
        if "/compare/" in url:
            assert headers["Accept"] == "application/vnd.github+json"
            return _FakeResp(200, {"status": "diverged", "merge_base_commit": {"sha": "base000"}})
        return _FakeResp(200, text=full_diff)

    rebased = asyncio.run(fetch_incremental_diff(
        _MockGitHubClient(diverged), "o/r", 7, "base000", "bbb2222", "aaa1111", "tok"
    ))
    assert rebased.diverged and not rebased.is_incremental and rebased.diff == full_diff

    # 4. Full PR diff returns 406 -> falls back to PR files patches
    def pr_406(method, url, headers, params, body):
        if url.endswith("/pulls/7"):
            return _FakeResp(406, {"message": "too large"})
        if url.endswith("/pulls/7/files"):
            return _FakeResp(200, [{"filename": "src/big.py", "patch": "@@ -1,1 +1,2 @@\n a\n+b"}])
        raise AssertionError(url)

    client3 = _MockGitHubClient(pr_406)
    res3 = asyncio.run(fetch_incremental_diff(client3, "o/r", 7, "base000", "bbb2222", None, "tok"))
    assert res3.is_incremental is False
    assert "src/big.py" in res3.diff
    assert any("406" in n for n in res3.notes)

    # 5. Full PR diff fails with 500 -> raises DiffFetchError
    client4 = _MockGitHubClient(lambda *a: _FakeResp(500, {"message": "err"}))
    with pytest.raises(DiffFetchError):
        asyncio.run(fetch_incremental_diff(client4, "o/r", 7, "base000", "bbb2222", None, "tok"))


@pytest.mark.parametrize("compare_status", [200, 406])
def test_pinned_review_uses_commit_comparison_for_full_diff(compare_status):
    base, head, last = "b" * 40, "a" * 40, "c" * 40
    diff = _file_diff("src/app.py", 3)

    def handle(method, url, headers, params, body):
        if url.endswith(f"/compare/{last}...{head}"):
            return _FakeResp(404)
        assert url.endswith(f"/compare/{base}...{head}")  # nosec B101
        return _FakeResp(compare_status, text=diff)

    client = _MockGitHubClient(handle)
    if compare_status == 406:
        with pytest.raises(DiffFetchError, match="pinned diff fetch failed"):
            asyncio.run(fetch_incremental_diff(client, "o/r", 7, base, head, last, "tok", pin_head=True))
    else:
        result = asyncio.run(fetch_incremental_diff(client, "o/r", 7, base, head, last, "tok", pin_head=True))
        assert result.diff == diff and not result.is_incremental  # nosec B101


def test_budget_diff_by_risk_prioritizes_security_and_source_over_tests_docs_and_drops_lockfiles():
    diff = (
        _file_diff("package-lock.json", 120)
        + _file_diff("README.md", 60, prefix="doc")
        + _file_diff("tests/test_app.py", 60, prefix="tst")
        + _file_diff("backend/service.py", 15, prefix="src")
        + _file_diff("backend/auth.py", 15, prefix="auth")
    )
    parsed = parse_unified_diff(diff)
    budget = 950
    text, notes = budget_diff_by_risk(parsed, budget)
    assert len(text) <= budget
    # Lockfile always dropped
    assert "package-lock.json" not in text
    assert any("package-lock.json" in n for n in notes)
    # High-risk auth + source files kept ahead of docs/tests
    assert "backend/auth.py" in text
    assert "backend/service.py" in text
    assert text.index("backend/auth.py") < text.index("backend/service.py")
    # Docs dropped when budget is tight
    assert "README.md" not in text

    # Path filters include/exclude
    filtered_text, fnotes = budget_diff_by_risk(
        parsed,
        50_000,
        path_filters={"include": ["backend/**"], "exclude": ["**/service.py"]},
    )
    assert "backend/auth.py" in filtered_text
    assert "backend/service.py" not in filtered_text
    assert "README.md" not in filtered_text
    assert any("path_filters" in n for n in fnotes)


# ---------------------------------------------------------------------------
# 2. `.pragent.yaml` parser (PyYAML + pure-Python), base-branch loader & merge
# ---------------------------------------------------------------------------

COMPLEX_YAML = """\
# Repo configuration
profile: assertive # strict mode
merge_gate: required
score_threshold: 90
path_filters:
  include:
    - "backend/**"
    - "src/**"
  exclude:
    - "**/generated/**"
path_instructions:
  - path: "src-tauri/**"
    instructions: |-
      Always return Result<T, AppError>.
      Never call unwrap() in production code.
  - path: "backend/**"
    instructions: "Validate all external inputs: never trust #headers"
auto_review:
  drafts: true
  base_branches: [main, "release/*"]
  ignore_title_keywords: ["WIP", "DO NOT MERGE"]
memory:
  enabled: true
  auto_approve: true
chat:
  enabled: false
labels:
  enabled: true
  auto_apply: true
pre_merge_checks:
  - name: "Changelog updated"
    mode: error
    instructions: "Public API changes must update CHANGELOG.md"
tools: [ruff, gitleaks]
"""


@pytest.mark.parametrize("use_pyyaml", [True, False])
def test_parse_pragent_yaml_both_engines_match(use_pyyaml):
    cfg = parse_pragent_yaml(COMPLEX_YAML, use_pyyaml=use_pyyaml)
    assert cfg.profile == "assertive"
    assert cfg.merge_gate == "required"
    assert cfg.score_threshold == 90
    assert cfg.path_filters.include == ["backend/**", "src/**"]
    assert cfg.path_filters.exclude == ["**/generated/**"]
    assert len(cfg.path_instructions) == 2
    assert cfg.path_instructions[0].path == "src-tauri/**"
    assert "Always return Result<T, AppError>." in cfg.path_instructions[0].instructions
    assert "Never call unwrap()" in cfg.path_instructions[0].instructions
    assert cfg.path_instructions[1].instructions == "Validate all external inputs: never trust #headers"
    assert cfg.auto_review.drafts is True
    assert cfg.auto_review.base_branches == ["main", "release/*"]
    assert cfg.auto_review.ignore_title_keywords == ["WIP", "DO NOT MERGE"]
    assert cfg.memory.enabled is True and cfg.memory.auto_approve is True
    assert cfg.chat.enabled is False
    assert cfg.labels.enabled is True and cfg.labels.auto_apply is True
    assert len(cfg.pre_merge_checks) == 1
    assert cfg.pre_merge_checks[0].mode == "error"
    assert cfg.tools == ["ruff", "gitleaks"]


def test_render_pragent_yaml_round_trip():
    original = parse_pragent_yaml(COMPLEX_YAML, use_pyyaml=False)
    rendered = render_pragent_yaml(original)
    rt_pyyaml = parse_pragent_yaml(rendered, use_pyyaml=True)
    rt_pure = parse_pragent_yaml(rendered, use_pyyaml=False)
    assert rt_pyyaml.model_dump() == original.model_dump()
    assert rt_pure.model_dump() == original.model_dump()


def test_parse_pragent_yaml_supports_coderabbit_reviews_nesting_and_bang_filters():
    yaml_text = """\
reviews:
  profile: assertive
  path_filters:
    - "!dist/**"
    - "src/**"
"""
    cfg = parse_pragent_yaml(yaml_text, use_pyyaml=False)
    assert cfg.profile == "assertive"
    assert cfg.path_filters.include == ["src/**"]
    assert cfg.path_filters.exclude == ["dist/**"]


def test_load_repo_config_fetches_base_branch_only_and_caches_by_blob_sha():
    yaml_v1 = "profile: assertive\nscore_threshold: 92\n"
    yaml_v2 = "profile: chill\nscore_threshold: 75\n"
    state = {"version": 1}

    def handler(method, url, headers, params, body):
        # Security invariant: MUST always query base_ref ("main"), never head branch
        assert params.get("ref") == "main"
        if url.endswith("/contents/.pragent.yaml"):
            if state["version"] == 1:
                if headers.get("If-None-Match") == '"sha_blob_1"':
                    return _FakeResp(304)
                return _FakeResp(
                    200,
                    {
                        "sha": "sha_blob_1",
                        "content": base64.b64encode(yaml_v1.encode()).decode(),
                        "encoding": "base64",
                    },
                )
            return _FakeResp(
                200,
                {
                    "sha": "sha_blob_2",
                    "content": base64.b64encode(yaml_v2.encode()).decode(),
                    "encoding": "base64",
                },
            )
        return _FakeResp(404)

    client = _MockGitHubClient(handler)
    # 1st fetch: misses cache, parses & caches under datamodel.repo_config_key
    cfg1 = asyncio.run(load_repo_config("Acme/Repo", "main", "ghp_tok", client=client))
    assert cfg1.profile == "assertive" and cfg1.score_threshold == 92
    cached = store.rget_json(dm.repo_config_key("Acme/Repo"))
    assert isinstance(cached, dict) and cached["sha"] == "sha_blob_1"

    # 2nd fetch: sends If-None-Match and hits 304 cache
    cfg2 = asyncio.run(load_repo_config("Acme/Repo", "main", "ghp_tok", client=client))
    assert cfg2.profile == "assertive" and cfg2.score_threshold == 92
    assert client.requests[-1]["headers"].get("If-None-Match") == '"sha_blob_1"'

    # 3rd fetch: blob SHA changed on base branch -> refreshes cache
    state["version"] = 2
    cfg3 = asyncio.run(load_repo_config("Acme/Repo", "main", "ghp_tok", client=client))
    assert cfg3.profile == "chill" and cfg3.score_threshold == 75
    assert store.rget_json(dm.repo_config_key("Acme/Repo"))["sha"] == "sha_blob_2"


def test_load_repo_config_falls_back_to_yml_and_handles_invalid_yaml():
    def handler(method, url, headers, params, body):
        if url.endswith("/contents/.pragent.yaml"):
            return _FakeResp(404)
        if url.endswith("/contents/.pragent.yml"):
            return _FakeResp(
                200,
                {
                    "sha": "yml_sha",
                    "content": base64.b64encode(b"merge_gate: required\n").decode(),
                },
            )
        return _FakeResp(404)

    cfg = asyncio.run(load_repo_config("o/r", "main", "tok", client=_MockGitHubClient(handler)))
    assert cfg.merge_gate == "required"

    # Malformed config -> safe default, never raises
    bad_client = _MockGitHubClient(
        lambda *a: _FakeResp(200, {"sha": "bad", "content": base64.b64encode(b"profile: INVALID_MODE\n").decode()})
    )
    cfg_bad = asyncio.run(load_repo_config("o/r", "main", "tok", client=bad_client))
    assert cfg_bad.profile == "chill"

    # Unsafe base ref -> no HTTP calls made
    spy = _MockGitHubClient(lambda *a: (_ for _ in ()).throw(AssertionError("should not call")))
    cfg_unsafe = asyncio.run(load_repo_config("o/r", "--evil", "tok", client=spy))
    assert cfg_unsafe.profile == "chill" and not spy.requests


def test_merge_agent_and_repo_config_and_auto_review_filters():
    agent = {
        "id": "agent-1",
        "name": "Reviewer",
        "profile": "assertive",
        "merge_gate": "required",
        "score_threshold": 80,
        "memory_enabled": False,
        "chat_enabled": True,
        "path_instructions": [{"path": "backend/**", "instructions": "Check auth"}],
        "tools": ["ruff"],
    }
    # Absent repo config keeps agent v2 values
    m0 = merge_agent_and_repo_config(agent, None)
    assert m0["profile"] == "assertive"
    assert m0["merge_gate"] == "required"
    assert m0["score_threshold"] == 80
    assert m0["memory_enabled"] is False

    # Partial repo config overrides only explicitly set fields and combines path_instructions
    rc = parse_pragent_yaml(
        "score_threshold: 95\n"
        "memory:\n  auto_approve: true\n"
        "path_instructions:\n"
        "  - path: backend/**\n    instructions: Check auth\n"
        "  - path: src/**\n    instructions: No any\n"
        "tools: [gitleaks]\n",
        use_pyyaml=False,
    )
    m1 = merge_agent_and_repo_config(agent, rc)
    assert m1["profile"] == "assertive"  # inherited from agent
    assert m1["merge_gate"] == "required"  # inherited from agent
    assert m1["score_threshold"] == 95  # overridden by repo config
    assert m1["memory_enabled"] is False  # memory.enabled was NOT explicitly set in yaml
    assert m1["memory"]["auto_approve"] is True
    assert len(m1["path_instructions"]) == 2  # deduplicated union
    assert m1["tools"] == ["ruff", "gitleaks"]

    # Auto-review gating
    m2 = merge_agent_and_repo_config(
        agent,
        RepoConfig.model_validate(
            {"auto_review": {"drafts": False, "base_branches": ["main"], "ignore_title_keywords": ["WIP"]}}
        ),
    )
    assert should_auto_review({"draft": True, "base_ref": "main", "title": "Feat"}, m2)[0] is False
    assert should_auto_review({"draft": False, "base_ref": "dev", "title": "Feat"}, m2)[0] is False
    assert should_auto_review({"draft": False, "base_ref": "main", "title": "[wip] stuff"}, m2)[0] is False
    assert should_auto_review({"draft": False, "base_ref": "main", "title": "Fix bug"}, m2)[0] is True


def test_specialists_config_defaults_off_round_trips_and_renders():
    # Default: focused passes are off, and the merged config says so explicitly.
    assert RepoConfig().specialists.enabled is False
    assert merge_agent_and_repo_config({"id": "a"}, None)["specialists"] == {
        "enabled": False,
        "max_passes": 2,
        "roles": [],
    }

    rc = parse_pragent_yaml(
        "specialists:\n  enabled: true\n  max_passes: 3\n  roles: [security_reviewer]\n",
        use_pyyaml=False,
    )
    assert rc.specialists.enabled is True
    assert rc.specialists.max_passes == 3
    assert merge_agent_and_repo_config({"id": "a"}, rc)["specialists"]["roles"] == ["security_reviewer"]

    rendered = render_pragent_yaml(rc)
    assert "specialists:" in rendered
    assert "enabled: true" in rendered
    assert "max_passes: 3" in rendered

    # Out-of-range values are clamped to [0, 3].
    clamped = RepoConfig.model_validate({"specialists": {"max_passes": 99}})
    assert clamped.specialists.max_passes == 3


# ---------------------------------------------------------------------------
# 3. JSON extraction, Pass A retry/fallback, Pass B prompt & Pass C verification
# ---------------------------------------------------------------------------


def test_extract_json_and_strip_code_fences():
    assert extract_json('{"a": 1}') == {"a": 1}
    assert extract_json('Here is the JSON:\n```json\n{"a": 1, "b": [1, 2,],}\n```\nThanks!') == {"a": 1, "b": [1, 2]}
    assert extract_json('Prefix prose {"msg": "brace } inside string", "ok": true} suffix') == {
        "msg": "brace } inside string",
        "ok": True,
    }
    assert extract_json("not json at all") is None

    fenced = "```suggestion\n    if token:\n        return hmac.compare_digest(token, expected)\n```"
    assert strip_code_fences(fenced) == "    if token:\n        return hmac.compare_digest(token, expected)"
    assert strip_code_fences("```python\nreturn 1\n```") == "return 1"
    assert strip_code_fences("   \n  ") is None


def test_pass_a_walkthrough_retry_and_markdown_fallback():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    pr_meta = {"repo": "o/r", "pr_number": 12, "title": "Auth update"}

    # 1. Retry succeeds on 2nd attempt
    responses = iter([
        "Sorry, let me think about this PR...",
        '```json\n{"summary": "Updates token check and adds greet helper.", "effort": 3, '
        '"file_table": [{"file": "backend/auth.py", "change_summary": "Adds DB query"}], '
        '"sequence_diagram": "```mermaid\\nsequenceDiagram\\nA->>B: verify\\n```"}\n```',
    ])
    calls: list[list[dict[str, str]]] = []

    async def mock_llm(messages, json_mode):
        calls.append(messages)
        return next(responses)

    wt = asyncio.run(generate_walkthrough(parsed, pr_meta, llm_call=mock_llm))
    assert len(calls) == 2
    assert wt["summary"] == "Updates token check and adds greet helper."
    assert wt["effort"] == 3
    assert wt["sequence_diagram"] == "sequenceDiagram\nA->>B: verify"
    assert wt["file_table"][0]["file"] == "backend/auth.py"

    # 2. Both attempts return plain markdown -> falls back cleanly without raising
    async def bad_llm(messages, json_mode):
        return "Plain markdown summary of the changes."

    logs: list[str] = []
    wt_fb = asyncio.run(generate_walkthrough(parsed, pr_meta, llm_call=bad_llm, logs=logs))
    assert wt_fb["summary"] == "Plain markdown summary of the changes."
    assert 1 <= wt_fb["effort"] <= 5
    assert len(wt_fb["file_table"]) == 3
    assert wt_fb["sequence_diagram"] is None
    assert any("falling back to markdown" in line for line in logs)


def test_pass_b_injects_path_instructions_and_memories_and_retries():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    pr_meta = {"repo": "o/r", "pr_number": 12, "title": "Auth update", "sha": "abc1234"}
    captured_prompts: list[str] = []
    replies = iter([
        "Not JSON",
        json.dumps({
            "findings": [
                {
                    "file": "backend/auth.py",
                    "start_line": 13,
                    "end_line": 14,
                    "side": "RIGHT",
                    "severity": "high",  # alias -> critical
                    "category": "vuln",  # alias -> security
                    "title": "SQL injection in token lookup",
                    "body": "Interpolating token directly into SQL enables injection.",
                    "suggestion_patch": "```python\n    db.execute('SELECT * FROM tokens WHERE val = %s', (token,))\n```",
                    "confidence": 0.95,
                    "learning_ids": ["#mem42"],
                }
            ]
        }),
    ])

    async def mock_llm(messages, json_mode):
        captured_prompts.append(messages[0]["content"] + "\n" + messages[1]["content"])
        return next(replies)

    cfg = {
        "profile": "assertive",
        "path_instructions": [
            {"path": "backend/**", "instructions": "Always use parameterized SQL"},
            {"path": "docs/**", "instructions": "Unrelated docs instruction"},
        ],
    }
    memories = {
        "rules": [{"id": "mem42", "text": "Never build SQL queries with f-strings", "blocking": True}],
        "dismissed": [{"text": "Prefer single quotes"}],
    }

    findings = asyncio.run(
        generate_findings(parsed, pr_meta, config=cfg, memories=memories, llm_call=mock_llm)
    )
    assert len(captured_prompts) == 2
    prompt0 = captured_prompts[0]
    assert "Always use parameterized SQL" in prompt0
    assert "Unrelated docs instruction" not in prompt0
    assert "[#mem42] [BLOCKING] Never build SQL queries with f-strings" in prompt0
    assert "Prefer single quotes" in prompt0
    assert "[R13] +    query = f\"SELECT * FROM tokens" in prompt0

    assert len(findings) == 1
    assert isinstance(findings[0], dm.Finding)
    assert findings[0].severity == "critical"
    assert findings[0].category == "security"
    assert findings[0].learning_ids == ["mem42"]


# ---------------------------------------------------------------------------
# Specialist role guidance / opt-in focused passes
# ---------------------------------------------------------------------------


def _focus_prompt(parsed, focus, *, focused=False):
    captured: list[str] = []

    async def mock_llm(messages, _json_mode):
        captured.append(messages[0]["content"])
        return json.dumps({"findings": []})

    asyncio.run(
        generate_findings(
            parsed,
            {"repo": "o/r", "pr_number": 1},
            focus=focus,
            focused=focused,
            llm_call=mock_llm,
        )
    )
    return captured[0]


def test_pass_b_focus_block_names_roles_and_renders_in_priority_order():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    prompt = _focus_prompt(parsed, ["performance_reviewer", "security_reviewer"])
    # The general pass carries *guidance*, not a focused pass, so the two
    # headers stay distinguishable in logs and prompts.
    assert "Role guidance for this diff: security_reviewer, performance_reviewer" in prompt
    assert "Specialist review:" not in prompt
    # Only the requested roles' guidance is present.
    assert "Security focus:" in prompt and "Performance focus:" in prompt
    assert "Regression focus:" not in prompt


def test_pass_b_focused_pass_uses_the_specialist_header():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    prompt = _focus_prompt(parsed, ["security_reviewer"], focused=True)
    assert "Specialist review: security_reviewer" in prompt
    assert "Role guidance for this diff:" not in prompt


def test_pass_b_without_focus_has_no_role_block():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    prompt = _focus_prompt(parsed, None)
    assert "Specialist review:" not in prompt
    assert "Role guidance for this diff:" not in prompt


def test_plan_for_diff_is_opt_in_and_reports_the_guidance_roles(monkeypatch):
    from review import specialists as review_specialists

    monkeypatch.delenv("REVIEW_SPECIALIST_PASSES", raising=False)
    off = review_specialists.plan_for_diff(
        paths=["backend/auth.py"], merged_config={"specialists": {"enabled": False}}
    )
    assert off["roles"] == []  # nosec B101
    assert off["focus"] == ["security_reviewer"]  # guidance is free, passes are not

    on = review_specialists.plan_for_diff(
        paths=["backend/auth.py"],
        merged_config={"specialists": {"enabled": True, "max_passes": 2}},
    )
    assert on["roles"] == ["security_reviewer"]  # nosec B101
    assert on["risk_band"] == "high"  # nosec B101


def test_plan_for_diff_env_kill_switch_wins_over_repo_config(monkeypatch):
    from review import specialists as review_specialists

    monkeypatch.setenv("REVIEW_SPECIALIST_PASSES", "0")
    plan = review_specialists.plan_for_diff(
        paths=["backend/auth.py"],
        merged_config={"specialists": {"enabled": True, "max_passes": 2}},
    )
    assert plan["roles"] == []  # nosec B101


def test_run_specialist_pass_rejects_unknown_role():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    with pytest.raises(ValueError):
        asyncio.run(
            run_specialist_pass(
                "not_a_role", parsed, {"repo": "o/r", "pr_number": 1},
                budgeted_diff="", llm_call=lambda *a: None,
            )
        )


def _specialist_review(
    monkeypatch,
    enabled: bool,
    fail_security: bool = False,
    general_duplicate: bool = False,
):
    """End-to-end review whose fake LLM answers each specialist pass distinctly.

    Focused passes are opted in through `.pragent.yaml` -- the real switch -- so
    this exercises base-branch config loading too.
    """
    monkeypatch.delenv("REVIEW_SPECIALIST_PASSES", raising=False)
    head = "c" * 40
    repo = "acme/spec"
    cfg_yaml = b"specialists:\n  enabled: true\n  max_passes: 2\n"
    diff = """\
diff --git a/backend/auth.py b/backend/auth.py
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -1,3 +1,4 @@
+import os
 def verify_token(token):
-    return True
+    return token == os.environ.get("TOKEN")
"""
    calls: list[str] = []

    def gh(method, url, headers, params, body=None):
        if url.endswith("/contents/.pragent.yaml"):
            if not enabled:
                return _FakeResp(404)
            return _FakeResp(200, {"sha": "cfgspec", "content": base64.b64encode(cfg_yaml).decode()})
        if url.endswith("/pulls/51") and (headers or {}).get("Accept") == "application/vnd.github.diff":
            return _FakeResp(200, text=diff)
        if url.endswith("/pulls/51"):
            return _FakeResp(200, {
                "number": 51, "title": "Token check", "body": "", "state": "open", "draft": False,
                "head": {"sha": head, "ref": "feat", "repo": {"full_name": repo}},
                "base": {"sha": "b" * 40, "ref": "main"},
                "user": {"login": "dev"}, "html_url": f"https://github.com/{repo}/pull/51",
            })
        if "/compare/" in url:
            return _FakeResp(404)
        if method == "GET" and url.endswith("/issues/51/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/pulls/51/reviews"):
            return _FakeResp(201, {"id": 1})
        if method == "GET" and "/check-runs" in url:
            return _FakeResp(200, {"total_count": 0, "check_runs": []})
        if method == "POST" and url.endswith("/check-runs"):
            return _FakeResp(201, {"id": 5})
        if "pulls/51/files" in url:
            return _FakeResp(200, [])
        return _FakeResp(200, [])

    async def llm(messages, _json_mode):
        system = messages[0]["content"]
        if "PR walkthrough" in system:
            return json.dumps({"summary": "Token check.", "effort": 1, "file_table": [], "sequence_diagram": None})
        marker = "Specialist review: "
        if marker in system:
            # A focused pass, not the general one: the marker only appears at
            # the head of a specialist prompt (docs/HELIOS_WORKFLOW.md).
            role = system.split(marker, 1)[1].split("\n", 1)[0].split(",", 1)[0].strip()
            calls.append(role)
            if fail_security and role == "security_reviewer":
                raise RuntimeError("provider unavailable")
            return json.dumps({"findings": [{
                "file": "backend/auth.py", "start_line": 3, "end_line": 3, "side": "RIGHT",
                "severity": "major", "category": "security",
                "title": "env token comparison" if general_duplicate else f"env token comparison ({role})",
                "body": "Compare secrets in constant time.",
                "confidence": 0.9, "learning_ids": [],
            }]})
        if general_duplicate:
            return json.dumps({"findings": [{
                "file": "backend/auth.py", "start_line": 3, "end_line": 3, "side": "RIGHT",
                "severity": "major", "category": "security",
                "title": "env token comparison",
                "body": "Compare secrets in constant time.",
                "confidence": 0.9, "learning_ids": [],
            }]})
        return json.dumps({"findings": []})

    result = asyncio.run(
        run_structured_review(
            {"id": "reviewer"},
            {"repo": repo, "pr_number": 51, "sha": head, "base_ref": "main",
             "base_sha": "b" * 40, "github_token": "tok"},
            github_client=_MockGitHubClient(gh),
            llm_call=llm,
        )
    )
    return result, calls


def test_review_runs_no_specialist_pass_unless_the_repo_opts_in(monkeypatch):
    result, calls = _specialist_review(monkeypatch, enabled=False)
    assert calls == []  # nosec B101
    report = result["specialists"]
    assert report["enabled"] is False  # nosec B101
    # Guidance is free, so the general pass still carries the security block.
    assert report["focus_roles"] == ["security_reviewer"]  # nosec B101
    assert report["roles_skipped"] == ["security_reviewer"]  # nosec B101


def test_review_merges_and_dedupes_specialist_findings(monkeypatch):
    result, calls = _specialist_review(monkeypatch, enabled=True)
    assert calls == ["security_reviewer"]  # nosec B101
    report = result["specialists"]
    assert report["enabled"] is True  # nosec B101
    assert report["roles_run"] == ["security_reviewer"]  # nosec B101
    assert report["roles_failed"] == []  # nosec B101
    assert report["findings_added"] == 1  # nosec B101
    # The specialist finding reaches the published review exactly once.
    titles = [f["title"] for f in result["new_findings"]]
    assert titles.count("env token comparison (security_reviewer)") == 1  # nosec B101

    # When both general and focused passes emit the identical finding, Pass C deduplicates to one.
    store._MEM.clear()
    dedup_res, dedup_calls = _specialist_review(monkeypatch, enabled=True, general_duplicate=True)
    assert dedup_calls == ["security_reviewer"]  # nosec B101
    dedup_titles = [f["title"] for f in dedup_res["new_findings"]]
    assert dedup_titles.count("env token comparison") == 1  # nosec B101


def test_failing_specialist_pass_degrades_honestly(monkeypatch):
    result, calls = _specialist_review(monkeypatch, enabled=True, fail_security=True)
    assert calls == ["security_reviewer"]  # nosec B101
    assert result["status"] in ("completed", "completed_no_comment")  # nosec B101
    report = result["specialists"]
    assert report["roles_run"] == []  # nosec B101
    assert report["roles_failed"] == ["security_reviewer"]  # nosec B101
    assert any("partial specialist coverage" in line for line in result["logs"])  # nosec B101


def test_pass_c_verifier_hallucinations_fences_profiles_dismissals_and_fingerprints():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    auth = parsed.get_file("backend/auth.py")
    assert auth is not None

    # Pre-existing open finding on src/new_file.py:2 that should be deduped
    existing_span = parsed.get_file("src/new_file.py").code_span(2, 2, "RIGHT")
    existing_fp = dm.finding_fingerprint("src/new_file.py", existing_span, "maintainability", "Empty name check")
    existing_findings = [
        {"fingerprint": existing_fp, "state": "open", "file": "src/new_file.py"},
        # Outdated finding should NOT block a fresh finding
        {
            "fingerprint": dm.finding_fingerprint("backend/auth.py", auth.code_span(13, 14, "RIGHT"), "security", "SQL injection"),
            "state": "outdated",
            "file": "backend/auth.py",
        },
    ]

    raw_findings = [
        # 1. Valid critical finding with fenced suggestion_patch
        {
            "file": "backend/auth.py",
            "start_line": 13,
            "end_line": 14,
            "side": "RIGHT",
            "severity": "critical",
            "category": "security",
            "title": "SQL injection",
            "body": "Use parameterized queries.",
            "suggestion_patch": "```suggestion\n    db.execute('SELECT * FROM tokens WHERE val = %s', (token,))\n```",
            "confidence": 0.96,
            "learning_ids": ["mem42"],
        },
        # 2. Hallucinated file not in diff -> dropped
        {
            "file": "backend/nonexistent.py",
            "start_line": 1,
            "end_line": 1,
            "side": "RIGHT",
            "severity": "major",
            "category": "bug",
            "title": "Ghost bug",
            "body": "Not in diff.",
            "confidence": 0.99,
        },
        # 3. Hallucinated line far outside diff hunks -> dropped
        {
            "file": "backend/auth.py",
            "start_line": 250,
            "end_line": 250,
            "side": "RIGHT",
            "severity": "major",
            "category": "bug",
            "title": "Out of hunk line",
            "body": "Line 250 does not exist in diff.",
            "confidence": 0.95,
        },
        # 4. Out-of-diff line WITH suggestion_patch (off by 1 from line 44 -> 45):
        #    MUST be dropped rather than snapping suggestion onto the wrong line!
        {
            "file": "backend/auth.py",
            "start_line": 45,
            "end_line": 45,
            "side": "RIGHT",
            "severity": "minor",
            "category": "bug",
            "title": "Bad suggestion line",
            "body": "Wrong target.",
            "suggestion_patch": "    return y",
            "confidence": 0.9,
        },
        # 5. Low confidence for chill (0.60 < 0.70), passes assertive (>= 0.50)
        {
            "file": "backend/auth.py",
            "start_line": 15,
            "end_line": 15,
            "side": "RIGHT",
            "severity": "major",
            "category": "security",
            "title": "Use constant-time comparison",
            "body": "Use hmac.compare_digest.",
            "confidence": 0.60,
        },
        # 6. Matches dismissed pattern -> suppressed
        {
            "file": "src/new_file.py",
            "start_line": 1,
            "end_line": 1,
            "side": "RIGHT",
            "severity": "minor",
            "category": "docs",
            "title": "Missing docstring on greet",
            "body": "Add a docstring explaining greet.",
            "confidence": 0.9,
        },
        # 7. Duplicate of already-open finding -> deduped
        {
            "file": "src/new_file.py",
            "start_line": 2,
            "end_line": 2,
            "side": "RIGHT",
            "severity": "minor",
            "category": "maintainability",
            "title": "Empty name check",
            "body": "Repeated finding.",
            "confidence": 0.85,
        },
        # 8-10. Three nits (chill caps at 2, assertive keeps up to 6)
        {
            "file": "src/new_file.py",
            "start_line": 3,
            "end_line": 3,
            "side": "RIGHT",
            "severity": "nit",
            "category": "maintainability",
            "title": "Nit one",
            "body": "Small nit 1.",
            "confidence": 0.91,
        },
        {
            "file": "src/new_file.py",
            "start_line": 4,
            "end_line": 4,
            "side": "RIGHT",
            "severity": "nit",
            "category": "maintainability",
            "title": "Nit two",
            "body": "Small nit 2.",
            "confidence": 0.88,
        },
        {
            "file": "backend/auth.py",
            "start_line": 43,
            "end_line": 43,
            "side": "RIGHT",
            "severity": "nit",
            "category": "maintainability",
            "title": "Nit three unused y",
            "body": "Small nit 3.",
            "confidence": 0.72,
        },
    ]

    memories = {
        "dismissed": [
            {"text": "Ignore missing docstrings", "scope_globs": ["src/**"]},
        ]
    }

    chill_stats: dict[str, int] = {}
    chill_kept = verify_and_filter_findings(
        raw_findings,
        parsed,
        profile="chill",
        memories=memories,
        existing_findings=existing_findings,
        stats=chill_stats,
    )
    assert [f["title"] for f in chill_kept] == ["SQL injection", "Nit one", "Nit two"]
    # Fence stripped cleanly while preserving 4-space indentation
    assert chill_kept[0]["suggestion_patch"] == "    db.execute('SELECT * FROM tokens WHERE val = %s', (token,))"
    assert chill_kept[0]["fingerprint"]
    assert chill_stats["dropped_out_of_diff"] == 3
    assert chill_stats["dropped_low_confidence"] == 1
    assert chill_stats["dropped_dismissed"] == 1
    assert chill_stats["dropped_duplicate"] == 1
    assert chill_stats["dropped_nit_cap"] == 1

    # Assertive keeps the 0.60-confidence major AND all 3 nits (cap 6)
    assertive_kept = verify_and_filter_findings(
        raw_findings,
        parsed,
        profile="assertive",
        memories=memories,
        existing_findings=existing_findings,
    )
    titles = [f["title"] for f in assertive_kept]
    assert "Use constant-time comparison" in titles
    assert "Nit three unused y" in titles
    assert "Missing docstring on greet" not in titles  # still suppressed by dismissed memory


def test_pass_c_flips_deleted_line_side_and_clamps_cross_hunk_span():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    # Deleted line 2 in old_removed.py accidentally tagged side=RIGHT -> flipped to LEFT
    # Multi-line span crossing from line 10 (hunk 1) to line 43 (hunk 2) -> clamped inside hunk 2
    raw = [
        {
            "file": "old_removed.py",
            "start_line": 2,
            "end_line": 2,
            "side": "RIGHT",
            "severity": "major",
            "category": "bug",
            "title": "Removed legacy entrypoint",
            "body": "Callers still import legacy().",
            "confidence": 0.9,
        },
        {
            "file": "backend/auth.py",
            "start_line": 10,
            "end_line": 43,
            "side": "RIGHT",
            "severity": "major",
            "category": "bug",
            "title": "Unused variable y",
            "body": "y is never returned.",
            "confidence": 0.9,
        },
    ]
    kept = verify_and_filter_findings(raw, parsed, profile="chill")
    assert len(kept) == 2
    by_title = {f["title"]: f for f in kept}
    assert by_title["Removed legacy entrypoint"]["side"] == "LEFT"
    # Clamped into hunk 2 valid lines (42..43)
    assert by_title["Unused variable y"]["start_line"] == 42
    assert by_title["Unused variable y"]["end_line"] == 43


def test_call_llm_openrouter_fallback_on_429(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-secret-token")
    monkeypatch.setenv("LLM_MODEL", "vendor/primary-model:free")

    models_seen: list[str] = []

    def handler(method, url, headers, params, body):
        models_seen.append(body["model"])
        if body["model"] != OPENROUTER_FALLBACK_MODEL:
            return _FakeResp(429, {"error": {"message": "rate limited"}})
        return _FakeResp(200, {"choices": [{"message": {"content": '{"ok": true}'}}]})

    logs: list[str] = []
    out = asyncio.run(
        call_llm(
            [{"role": "user", "content": "hi"}],
            repo="o/r",
            pr_number=1,
            client=_MockGitHubClient(handler),
            logs=logs,
        )
    )
    assert out == '{"ok": true}'
    assert models_seen == ["vendor/primary-model:free", OPENROUTER_FALLBACK_MODEL]
    assert any(OPENROUTER_FALLBACK_MODEL in line for line in logs)


# ---------------------------------------------------------------------------
# 4. Publisher, inline suggestions, Redis lifecycle & HTTP 422 fallback
# ---------------------------------------------------------------------------


def test_inline_and_summary_rendering():
    finding = {
        "file": "backend/auth.py",
        "start_line": 13,
        "end_line": 14,
        "side": "RIGHT",
        "severity": "critical",
        "category": "security",
        "title": "SQL injection",
        "body": "Use parameterized query.",
        "suggestion_patch": "    db.execute('SELECT 1', (token,))",
        "learning_ids": ["42", "99"],
        "fingerprint": "0123456789abcdef0123456789abcdef",
    }
    inline = format_inline_comment(finding)
    assert "```suggestion\n    db.execute('SELECT 1', (token,))\n```" in inline
    assert "_Based on repo learning #42_" in inline
    assert "_Based on repo learning #99_" in inline
    assert "<!-- pr-agent-finding:0123456789abcdef0123456789abcdef -->" in inline

    # Suggestion patch containing triple backticks safely upgrades to 4-backtick fence
    nested = format_inline_comment({**finding, "suggestion_patch": 'doc = """```md\nhi\n```"""'})
    assert "````suggestion\n" in nested

    wt = {
        "summary": "Hardens auth token check.",
        "effort": 3,
        "file_table": [{"file": "backend/auth.py", "change_summary": "Token check"}],
        "sequence_diagram": "sequenceDiagram\nClient->>API: verify",
    }
    summary = render_summary_comment(
        wt,
        [finding],
        agent_key="rev-1",
        agent_name="Code Reviewer",
        head_sha="bbbb2222999",
        incremental_from="aaaa1111888",
        applied_learnings=[{"id": "42", "text": "Never use f-strings in SQL"}],
    )
    assert summary.startswith(review_marker("rev-1"))
    assert "Effort:**" in summary and "3/5" in summary
    assert "`aaaa111..bbbb222`" in summary
    assert "```mermaid\nsequenceDiagram\nClient->>API: verify\n```" in summary
    assert "| `backend/auth.py` | Token check |" in summary
    assert "`backend/auth.py:13-14`" in summary
    assert "**#42**: Never use f-strings in SQL" in summary


def test_redis_finding_lifecycle_and_outdated_marking():
    fp1 = dm.finding_fingerprint("a.py", "x = 1", "bug", "Bug one")
    fp2 = dm.finding_fingerprint("b.py", "y = 2", "major", "Bug two")
    save_pr_findings(
        "Acme/Repo",
        5,
        [
            {"fingerprint": fp1, "file": "a.py", "start_line": 10, "end_line": 12, "severity": "major", "category": "bug", "title": "Bug one"},
            {"fingerprint": fp2, "file": "b.py", "start_line": 5, "end_line": 5, "severity": "minor", "category": "style", "title": "Bug two"},
        ],
        head_sha="sha111",
    )
    assert store.rget_json(findings_index_key("Acme/Repo", 5)) == [fp1, fp2]
    assert len(list_pr_findings("Acme/Repo", 5)) == 2

    # Changing line 11 in a.py marks fp1 outdated, leaves fp2 open
    outdated = mark_outdated_findings("Acme/Repo", 5, {"a.py": {11, 12}})
    assert outdated == [fp1]
    assert [f["fingerprint"] for f in list_pr_findings("Acme/Repo", 5, state="open")] == [fp2]
    assert [f["fingerprint"] for f in list_pr_findings("Acme/Repo", 5, state="outdated")] == [fp1]

    # Set finding state to dismissed
    updated = set_finding_state("Acme/Repo", 5, fp2, "dismissed", reason="intentional", by="alice")
    assert updated is not None and updated["state"] == "dismissed" and updated["state_reason"] == "intentional"
    with pytest.raises(ValueError):
        set_finding_state("Acme/Repo", 5, fp2, "bogus")

    # Last reviewed SHA bookmark
    set_last_reviewed_sha("Acme/Repo", 5, "sha222")
    assert get_last_reviewed_sha("Acme/Repo", 5) == "sha222"
    assert store.rget(pr_last_reviewed_key("Acme/Repo", 5)) == "sha222"


def test_publish_review_records_comment_ids_and_handles_422_fallback():
    fp = dm.finding_fingerprint("backend/auth.py", "db.execute(query)", "security", "SQL injection")
    finding = {
        "fingerprint": fp,
        "file": "backend/auth.py",
        "start_line": 13,
        "end_line": 14,
        "side": "RIGHT",
        "severity": "critical",
        "category": "security",
        "title": "SQL injection",
        "body": "Use bind parameters.",
        "suggestion_patch": "    db.execute('SELECT 1', (token,))",
        "learning_ids": ["42"],
    }
    save_pr_findings("o/r", 9, [finding], head_sha="head999")
    wt = {"summary": "Auth change", "effort": 2, "file_table": [], "sequence_diagram": None}

    # Case 1: Happy path records inline comment IDs on stored findings
    def ok_handler(method, url, headers, params, body):
        if method == "POST" and url.endswith("/pulls/9/reviews"):
            assert body["event"] == "COMMENT"
            assert body["commit_id"] == "head999"
            assert body["comments"][0]["start_line"] == 13
            assert body["comments"][0]["line"] == 14
            return _FakeResp(201, {"id": 7001})
        if method == "GET" and url.endswith("/pulls/9/reviews/7001/comments"):
            return _FakeResp(
                200,
                [{
                    "id": 9001,
                    "path": "backend/auth.py",
                    "line": 14,
                    "side": "RIGHT",
                    "body": format_inline_comment(finding),
                    "html_url": "https://github.com/o/r/pull/9#discussion_r9001",
                }],
            )
        if method == "GET" and url.endswith("/issues/9/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/issues/9/comments"):
            return _FakeResp(201, {"id": 8001})
        raise AssertionError((method, url))

    res = asyncio.run(
        publish_review(
            "o/r", 9, "head999", wt, [finding],
            agent_key="ag1", agent_name="PR Bot", github_token="tok",
            client=_MockGitHubClient(ok_handler),
        )
    )
    assert res["review_posted"] is True
    assert res["pr_comment_posted"] is True
    assert res["inline_fallback"] is False
    found = find_finding_by_comment_id("o/r", 9, 9001)
    assert found is not None and found["fingerprint"] == fp
    assert found["url"] == "https://github.com/o/r/pull/9#discussion_r9001"

    # Case 2: GitHub returns 422 on inline comments -> retries single-line, then moves into sticky summary
    review_attempts: list[dict] = []
    posted_summary_bodies: list[str] = []

    def handler_422(method, url, headers, params, body):
        if method == "POST" and url.endswith("/pulls/9/reviews"):
            review_attempts.append(body)
            return _FakeResp(422, {"message": "Line could not be resolved"})
        if method == "GET" and url.endswith("/issues/9/comments"):
            return _FakeResp(200, [{"id": 8001, "body": f"{review_marker('ag1')}\nold summary"}])
        if method == "PATCH" and url.endswith("/issues/comments/8001"):
            posted_summary_bodies.append(body["body"])
            return _FakeResp(200, {"id": 8001})
        raise AssertionError((method, url))

    res_422 = asyncio.run(
        publish_review(
            "o/r", 9, "head999", wt, [finding],
            agent_key="ag1", agent_name="PR Bot", github_token="tok",
            client=_MockGitHubClient(handler_422),
        )
    )
    assert len(review_attempts) == 2  # multi-line attempt + single-line retry
    assert "start_line" in review_attempts[0]["comments"][0]
    assert "start_line" not in review_attempts[1]["comments"][0]
    assert res_422["review_posted"] is False
    assert res_422["inline_fallback"] is True
    assert res_422["fallback_count"] == 1
    assert res_422["pr_comment_posted"] is True
    assert len(posted_summary_bodies) == 1
    assert "Unplaced inline findings" in posted_summary_bodies[0]
    assert "```suggestion" in posted_summary_bodies[0]
    assert "_Based on repo learning #42_" in posted_summary_bodies[0]


# ---------------------------------------------------------------------------
# 5. End-to-end golden test: Incremental review & dedupe across two pushes
# ---------------------------------------------------------------------------


def test_run_structured_review_incremental_dedupe_across_two_pushes():
    push1_diff = """\
diff --git a/backend/auth.py b/backend/auth.py
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -10,2 +10,4 @@ def check(token):
     if not token:
         return False
+    db.execute(f"SELECT '{token}'")
+    return token == SECRET
"""
    # Push 2 fixes line 12 (SQLi) and adds a new bug in backend/billing.py,
    # while line 13 in auth.py stays unchanged (open finding must NOT be re-posted!).
    push2_inc_diff = """\
diff --git a/backend/auth.py b/backend/auth.py
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -10,4 +10,4 @@ def check(token):
     if not token:
         return False
-    db.execute(f"SELECT '{token}'")
+    db.execute("SELECT %s", (token,))
     return token == SECRET
diff --git a/backend/billing.py b/backend/billing.py
new file mode 100644
--- /dev/null
+++ b/backend/billing.py
@@ -0,0 +1,3 @@
+def charge(amount):
+    assert amount > 0
+    return amount * 100
"""
    push2_full_diff = """\
diff --git a/backend/auth.py b/backend/auth.py
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -10,2 +10,4 @@ def check(token):
     if not token:
         return False
+    db.execute("SELECT %s", (token,))
+    return token == SECRET
diff --git a/backend/billing.py b/backend/billing.py
new file mode 100644
--- /dev/null
+++ b/backend/billing.py
@@ -0,0 +1,3 @@
+def charge(amount):
+    assert amount > 0
+    return amount * 100
"""
    repo_yaml = "profile: assertive\nscore_threshold: 88\n"
    posted_reviews: list[dict] = []
    issue_comments: list[dict] = []
    next_id = {"n": 100}
    cur_diff = {"text": push1_diff}

    def gh_handler(method, url, headers, params, body):
        if method == "GET" and url.endswith("/contents/.pragent.yaml"):
            assert params.get("ref") == "main"
            return _FakeResp(200, {"sha": "cfgsha1", "content": base64.b64encode(repo_yaml.encode()).decode()})
        if method == "GET" and url.endswith("/pulls/42") and headers.get("Accept") == "application/vnd.github.diff":
            return _FakeResp(200, text=cur_diff["text"])
        if method == "GET" and "/compare/aaa1111_push1...bbb2222_push2" in url:
            return _FakeResp(200, text=push2_inc_diff)
        if method == "POST" and url.endswith("/pulls/42/reviews"):
            next_id["n"] += 1
            rid = next_id["n"]
            posted_reviews.append(body)
            return _FakeResp(201, {"id": rid})
        if method == "GET" and "/pulls/42/reviews/" in url and url.endswith("/comments"):
            last_rev = posted_reviews[-1]
            return _FakeResp(
                200,
                [
                    {
                        "id": 5000 + i,
                        "path": c["path"],
                        "line": c["line"],
                        "side": c["side"],
                        "body": c["body"],
                        "html_url": f"https://github.com/acme/app/pull/42#discussion_r{5000 + i}",
                    }
                    for i, c in enumerate(last_rev["comments"])
                ],
            )
        if method == "GET" and url.endswith("/issues/42/comments"):
            return _FakeResp(200, list(issue_comments))
        if method == "POST" and url.endswith("/issues/42/comments"):
            next_id["n"] += 1
            rec = {"id": next_id["n"], "body": body["body"]}
            issue_comments.append(rec)
            return _FakeResp(201, rec)
        if method == "PATCH" and "/issues/comments/" in url:
            cid = int(url.rsplit("/", 1)[-1])
            for c in issue_comments:
                if c["id"] == cid:
                    c["body"] = body["body"]
                    return _FakeResp(200, c)
            return _FakeResp(404)
        raise AssertionError((method, url, headers, params))

    gh = _MockGitHubClient(gh_handler)
    agent = {"id": "cloud-rev", "name": "Cloud Reviewer", "profile": "chill"}
    memories = {
        "rules": [{"id": "rule7", "text": "Use hmac.compare_digest for secrets", "blocking": True}],
        "dismissed": [],
    }

    # --- Push 1 ---
    p1_replies = iter([
        json.dumps({
            "summary": "Adds token DB lookup and secret check.",
            "effort": 2,
            "file_table": [{"file": "backend/auth.py", "change_summary": "Checks token"}],
            "sequence_diagram": None,
        }),
        json.dumps({
            "findings": [
                {
                    "file": "backend/auth.py",
                    "start_line": 12,
                    "end_line": 12,
                    "side": "RIGHT",
                    "severity": "critical",
                    "category": "security",
                    "title": "SQL injection in check",
                    "body": "Parameterize SQL query.",
                    "suggestion_patch": '    db.execute("SELECT %s", (token,))',
                    "confidence": 0.95,
                },
                {
                    "file": "backend/auth.py",
                    "start_line": 13,
                    "end_line": 13,
                    "side": "RIGHT",
                    "severity": "major",
                    "category": "security",
                    "title": "Timing leak in token compare",
                    "body": "Use constant-time comparison.",
                    "confidence": 0.9,
                    "learning_ids": ["rule7"],
                },
            ]
        }),
    ])

    async def llm_p1(messages, json_mode):
        return next(p1_replies)

    res1 = asyncio.run(
        run_structured_review(
            agent,
            {
                "repo": "acme/app",
                "pr_number": 42,
                "sha": "aaa1111_push1",
                "base_ref": "main",
                "base_sha": "base000",
                "title": "Add token verification",
                "action": "opened",
                "github_token": "tok",
            },
            memories=memories,
            github_client=gh,
            llm_call=llm_p1,
        )
    )
    assert res1["provider"] == "review_only"
    assert res1["status"] == "completed"
    assert res1["cpu_seconds"] == 0.0
    assert res1["review_posted"] is True
    assert res1["pr_comment_posted"] is True
    assert res1["last_reviewed_sha"] == "aaa1111_push1"
    assert len(res1["new_findings"]) == 2
    assert len(res1["findings"]) == 2
    assert len(posted_reviews) == 1
    assert len(issue_comments) == 1
    assert "_Based on repo learning #rule7_" in posted_reviews[0]["comments"][1]["body"]

    # --- Push 2 (incremental) ---
    cur_diff["text"] = push2_full_diff
    # LLM re-emits the unchanged timing-leak finding on line 13 + a genuinely new finding in billing.py
    p2_replies = iter([
        json.dumps({
            "summary": "Fixes SQL injection and adds billing charge helper.",
            "effort": 2,
            "file_table": [
                {"file": "backend/auth.py", "change_summary": "Parameterized SQL"},
                {"file": "backend/billing.py", "change_summary": "Added charge()"},
            ],
            "sequence_diagram": None,
        }),
        json.dumps({
            "findings": [
                {
                    "file": "backend/auth.py",
                    "start_line": 13,
                    "end_line": 13,
                    "side": "RIGHT",
                    "severity": "major",
                    "category": "security",
                    "title": "Timing leak in token compare",
                    "body": "Use constant-time comparison.",
                    "confidence": 0.9,
                    "learning_ids": ["rule7"],
                },
                {
                    "file": "backend/billing.py",
                    "start_line": 2,
                    "end_line": 2,
                    "side": "RIGHT",
                    "severity": "major",
                    "category": "bug",
                    "title": "Avoid assert for runtime validation",
                    "body": "Python -O strips assert statements.",
                    "suggestion_patch": "    if amount <= 0:\n        raise ValueError('amount must be positive')",
                    "confidence": 0.92,
                },
            ]
        }),
    ])

    async def llm_p2(messages, json_mode):
        return next(p2_replies)

    res2 = asyncio.run(
        run_structured_review(
            agent,
            {
                "repo": "acme/app",
                "pr_number": 42,
                "sha": "bbb2222_push2",
                "base_ref": "main",
                "base_sha": "base000",
                "title": "Add token verification",
                "action": "synchronize",
                "github_token": "tok",
            },
            memories=memories,
            github_client=gh,
            llm_call=llm_p2,
        )
    )
    assert res2["status"] == "completed"
    assert res2["last_reviewed_sha"] == "bbb2222_push2"
    # Old SQLi finding (line 12) was marked outdated!
    outdated = list_pr_findings("acme/app", 42, state="outdated")
    assert len(outdated) == 1 and outdated[0]["title"] == "SQL injection in check"
    # Unchanged timing-leak finding was deduped (NOT re-posted inline!), only billing.py finding is new!
    assert [f["title"] for f in res2["new_findings"]] == ["Avoid assert for runtime validation"]
    assert len(posted_reviews) == 2
    assert len(posted_reviews[1]["comments"]) == 1
    assert posted_reviews[1]["comments"][0]["path"] == "backend/billing.py"
    # All currently open findings = carried-over timing leak + new billing finding
    assert sorted(f["title"] for f in res2["findings"]) == [
        "Avoid assert for runtime validation",
        "Timing leak in token compare",
    ]
    # Sticky summary comment was PATCHed in place (still 1 sticky comment!) with exact incremental range
    assert len(issue_comments) == 1
    summary = issue_comments[0]["body"]
    assert "`aaa1111..bbb2222`" in summary
    assert "| Full review completed | `aaa1111`" in summary
    assert "| Incremental review completed | `bbb2222`" in summary
    assert summary.index("| Incremental review completed") < summary.index("| Full review completed")


def test_partial_review_uses_full_pr_on_next_push(monkeypatch):
    from review import publisher

    calls = []
    comments = []
    diff = _file_diff("src/app.py", 4, prefix="x" * 250)

    def gh_handler(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith("/pulls/46") or "/compare/" in url:
            calls.append(url)
            return _FakeResp(200, text=diff)
        if method == "GET" and url.endswith("/issues/46/comments"):
            return _FakeResp(200, comments)
        if method in ("POST", "PATCH") and "/issues/" in url:
            comments[:] = [{"id": 1, "body": body["body"]}]
            return _FakeResp(201 if method == "POST" else 200, comments[0])
        raise AssertionError((method, url))

    gh = _MockGitHubClient(gh_handler)

    def review(head, budget, *, force_full=False):
        monkeypatch.setattr(publisher, "diff_budget", lambda: budget)
        async def llm(messages, json_mode):
            return json.dumps({"summary": "Change reviewed.", "effort": 1, "findings": []})

        return asyncio.run(run_structured_review(
            {"id": "reviewer"},
            {"repo": "o/r", "pr_number": 46, "sha": head, "base_ref": "main", "github_token": "tok"},
            force_full=force_full,
            github_client=gh,
            llm_call=llm,
        ))

    assert review("aaa1111", 200)["status"] == "completed"
    assert "| Full review partial | `aaa1111`" in comments[0]["body"]
    assert review("bbb2222", 100000)["status"] == "completed"
    assert calls[-1].endswith("/pulls/46")
    assert "| Full review completed | `bbb2222`" in comments[0]["body"]
    assert review("ccc3333", 100000)["status"] == "completed"
    assert calls[-1].endswith("/compare/bbb2222...ccc3333")
    assert "| Incremental review completed | `ccc3333`" in comments[0]["body"]

    # A full re-review of the same head replaces its history row.
    assert review("ccc3333", 100000, force_full=True)["status"] == "completed"
    assert comments[0]["body"].count("<!-- head:ccc3333 -->") == 1
    assert "| Full review completed | `ccc3333`" in comments[0]["body"]


def test_large_review_reuses_completed_batch_after_provider_failure(monkeypatch):
    from review import publisher

    monkeypatch.setattr(publisher, "diff_budget", lambda: 250)
    diff = _file_diff("src/app.py", 35)
    prompts = []
    fail = True

    def github(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith("/pulls/47"):
            return _FakeResp(200, text=diff)
        return _FakeResp(200, []) if method == "GET" else _FakeResp(201, {"id": 47})

    async def llm(messages, _):
        prompt = messages[-1]["content"]
        if "Line-numbered diff:" in prompt:
            prompts.append(prompt)
            if fail and len(prompts) == 2:
                raise RuntimeError("provider unavailable")
        return json.dumps({"summary": "Reviewed", "findings": []})

    async def run():
        return await run_structured_review(
            {"id": "reviewer"},
            {"repo": "o/r", "pr_number": 47, "sha": "abc123", "base_ref": "main", "github_token": "tok"},
            github_client=_MockGitHubClient(github), llm_call=llm,
        )

    assert asyncio.run(run())["status"] == "failed"
    # Batches run concurrently: the one that failed is retried, every other finished batch is reused.
    first_run = list(prompts)
    failed_batch = first_run[1]
    assert len(first_run) >= 2
    fail = False
    completed = asyncio.run(run())
    assert completed["status"] == "completed"
    assert prompts[len(first_run):] == [failed_batch]
    assert "[R35]" in "".join(first_run)
    assert any(f"reused={len(first_run) - 1} " in line for line in completed["logs"])


@pytest.mark.parametrize("renamed", [False, True])
def test_base_sha_change_retires_left_anchors_at_same_head(renamed):
    repo, pr, head = "o/r", 49, "abc123"
    set_last_reviewed_sha(repo, pr, head, base_ref="main", base_sha="oldbase")
    findings = [
        {"fingerprint": dm.finding_fingerprint("src/app.py", side, "bug", side),
         "file": "src/app.py", "start_line": 1, "end_line": 1, "side": side, "title": side}
        for side in ("LEFT", "RIGHT")
    ]
    save_pr_findings(repo, pr, findings, head_sha=head)

    def github(method, url, headers, params, body):
        assert "/compare/" not in url
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith("/pulls/49"):
            diff = _file_diff("src/app.py", 4)
            if renamed:
                diff = diff.replace("b/src/app.py", "b/src/renamed.py")
            return _FakeResp(200, text=diff)
        return _FakeResp(200, []) if method == "GET" else _FakeResp(201, {"id": 49})

    async def llm(*_):
        return json.dumps({"summary": "Reviewed after base advance.", "findings": []})

    result = asyncio.run(run_structured_review(
        {"id": "reviewer"},
        {"repo": repo, "pr_number": pr, "sha": head, "base_ref": "main",
         "base_sha": "newbase", "github_token": "tok"},
        github_client=_MockGitHubClient(github), llm_call=llm,
    ))
    assert result["status"] == "completed"
    assert [finding["side"] for finding in result["findings"]] == ["RIGHT"]
    assert [finding["side"] for finding in list_pr_findings(repo, pr, state="outdated")] == ["LEFT"]
    expected_path = "src/renamed.py" if renamed else "src/app.py"
    assert result["findings"][0]["file"] == expected_path
    assert [finding["file"] for finding in list_pr_findings(repo, pr, state="open")] == [expected_path]


@pytest.mark.parametrize("accepted", [True, False])
def test_inline_publish_retains_findings_after_lost_post_response(accepted):
    import httpx

    published = []
    finding = {"file": "src/app.py", "start_line": 1, "end_line": 1, "title": "Handle empty input",
               "fingerprint": "finding-one"}
    new_finding = {**finding, "title": "Handle null input", "fingerprint": "finding-two"}

    def github(method, url, headers, params, body):
        if url.endswith("/pulls/48/reviews"):
            if method == "POST":
                published.append({"id": 1, "commit_id": body["commit_id"], "body": body["body"]})
                raise httpx.ReadTimeout("Lost response")
            return _FakeResp(200, published if accepted else [])
        if method == "GET":
            return _FakeResp(200, [])
        return _FakeResp(201, {"id": 2})

    async def send(findings):
        return await publish_review(
            "o/r", 48, "abc123", {"summary": "Reviewed"}, findings,
            agent_key="reviewer", agent_name="Reviewer", github_token="tok",
            delivery_key="test-review-48", client=_MockGitHubClient(github),
        )

    with pytest.raises(httpx.ReadTimeout):
        asyncio.run(send([finding]))
    result = asyncio.run(send([new_finding]))
    assert len(published) == 1
    assert result["review_id"] == (1 if accepted else None) and result["pr_comment_posted"]
    assert result["fallback_count"] == (1 if accepted else 2)
    assert {item["fingerprint"] for item in result["findings"]} == {"finding-one", "finding-two"}


def test_publish_review_multiline_422_succeeds_on_single_line_retry():
    fp = dm.finding_fingerprint("backend/auth.py", "db.execute(query)", "security", "SQL injection")
    finding = {
        "fingerprint": fp,
        "file": "backend/auth.py",
        "start_line": 13,
        "end_line": 14,
        "side": "RIGHT",
        "severity": "critical",
        "category": "security",
        "title": "SQL injection",
        "body": "Use bind parameters.",
    }
    save_pr_findings("o/r", 15, [finding], head_sha="h15")
    wt = {"summary": "Fix", "effort": 1, "file_table": [], "sequence_diagram": None}
    attempts: list[dict] = []

    def handler(method, url, headers, params, body):
        if method == "POST" and url.endswith("/pulls/15/reviews"):
            attempts.append(body)
            if "start_line" in body["comments"][0]:
                return _FakeResp(422, {"message": "multi-line span invalid"})
            return _FakeResp(201, {"id": 333})
        if method == "GET" and url.endswith("/pulls/15/reviews/333/comments"):
            return _FakeResp(200, [{"id": 444, "path": "backend/auth.py", "line": 14, "side": "RIGHT", "body": format_inline_comment(finding)}])
        if method == "GET" and url.endswith("/issues/15/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/issues/15/comments"):
            return _FakeResp(201, {"id": 555})
        raise AssertionError((method, url))

    res = asyncio.run(
        publish_review(
            "o/r", 15, "h15", wt, [finding],
            agent_key="a", agent_name="Bot", github_token="tok",
            client=_MockGitHubClient(handler),
        )
    )
    assert len(attempts) == 2
    assert "start_line" in attempts[0]["comments"][0]
    assert "start_line" not in attempts[1]["comments"][0]
    assert res["review_posted"] is True
    assert res["inline_fallback"] is False
    assert find_finding_by_comment_id("o/r", 15, 444)["fingerprint"] == fp


def test_pass_c_dismissed_scope_globs_and_stored_dismissed_dedupe():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    auth = parsed.get_file("backend/auth.py")
    fp_dismissed = dm.finding_fingerprint("backend/auth.py", auth.code_span(43, 43, "RIGHT"), "style", "Unused y")
    raw = [
        {
            "file": "backend/auth.py",
            "start_line": 13,
            "end_line": 13,
            "side": "RIGHT",
            "severity": "major",
            "category": "docs",
            "title": "Missing docstring on verify_token",
            "body": "Add docstring.",
            "confidence": 0.9,
        },
        {
            "file": "backend/auth.py",
            "start_line": 43,
            "end_line": 43,
            "side": "RIGHT",
            "severity": "minor",
            "category": "style",
            "title": "Unused y",
            "body": "Remove unused y.",
            "confidence": 0.9,
        },
    ]
    # Dismissed pattern scoped ONLY to `src/**` must NOT suppress `backend/auth.py`!
    kept = verify_and_filter_findings(
        raw,
        parsed,
        profile="chill",
        memories={"dismissed": [{"text": "Ignore missing docstrings", "scope_globs": ["src/**"]}]},
        existing_findings=[{"fingerprint": fp_dismissed, "state": "dismissed"}],
    )
    assert [f["title"] for f in kept] == ["Missing docstring on verify_token"]


def test_run_structured_review_draft_skip_force_full_and_validation_errors():
    # Invalid repo fails cleanly
    bad = asyncio.run(run_structured_review({"id": "a"}, {"repo": "../evil", "pr_number": 1}, llm_call=lambda *a: None))
    assert bad["status"] == "failed"

    # Draft PR skipped by auto_review.drafts=false
    def draft_gh(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        raise AssertionError(url)

    skipped = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 3,
                "sha": "abc1111",
                "base_ref": "main",
                "draft": True,
                "action": "opened",
                "github_token": "tok",
            },
            github_client=_MockGitHubClient(draft_gh),
            llm_call=lambda *a: (_ for _ in ()).throw(AssertionError("LLM must not be called")),
        )
    )
    assert skipped["status"] == "skipped"

    # force_full=True bypasses incremental compare even when last_reviewed_sha is set
    set_last_reviewed_sha("o/r", 3, "prev999")
    seen_urls: list[str] = []

    def full_gh(method, url, headers, params, body):
        seen_urls.append(url)
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith("/pulls/3") and headers.get("Accept") == "application/vnd.github.diff":
            return _FakeResp(200, text=_file_diff("src/app.py", 3))
        if url.endswith("/issues/3/comments") and method == "GET":
            return _FakeResp(200, [])
        if url.endswith("/issues/3/comments") and method == "POST":
            return _FakeResp(201, {"id": 1})
        raise AssertionError((method, url))

    replies = iter([
        json.dumps({"summary": "Clean change.", "effort": 1, "file_table": [], "sequence_diagram": None}),
        json.dumps({"findings": []}),
    ])

    async def empty_llm(messages, json_mode):
        return next(replies)

    forced = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 3,
                "sha": "head222",
                "base_ref": "main",
                "draft": True,
                "action": "synchronize",
                "github_token": "tok",
            },
            force_full=True,
            github_client=_MockGitHubClient(full_gh),
            llm_call=empty_llm,
        )
    )
    assert forced["status"] == "completed"
    assert forced["last_reviewed_sha"] == "head222"
    assert not any("/compare/" in u for u in seen_urls)
    assert any(u.endswith("/pulls/3") for u in seen_urls)


def test_yaml_escapes_off_boolean_duplicate_keys_and_unset_export():
    # Single-pass double-quoted escape decoding round-trips literal \n vs real newline
    y_esc = 'path_instructions:\n  - path: "src/**"\n    instructions: "literal \\\\n and real \\nline"\n'
    cfg_pure = parse_pragent_yaml(y_esc, use_pyyaml=False)
    assert cfg_pure.path_instructions[0].instructions == "literal \\n and real \nline"

    # merge_gate: off stays string "off" while auto_review.enabled: false is bool False in subset parser
    y_off = "merge_gate: off\nauto_review:\n  enabled: false\n"
    cfg_off_pure = parse_pragent_yaml(y_off, use_pyyaml=False)
    assert cfg_off_pure.merge_gate == "off"
    assert cfg_off_pure.auto_review.enabled is False

    # Duplicate keys are rejected in subset parser (including flow and sequence mappings)
    dup_block = "profile: chill\nprofile: assertive\n"
    dup_flow = "memory: {enabled: true, enabled: false}\n"
    dup_seq = "path_instructions:\n  - path: src/**\n    path: lib/**\n    instructions: hi\n"
    for sample in (dup_block, dup_flow, dup_seq):
        with pytest.raises(ValueError, match="duplicate"):
            parse_pragent_yaml(sample, use_pyyaml=False)

    # Empty unset RepoConfig export re-imports cleanly WITHOUT PyYAML
    empty_exported = render_pragent_yaml(RepoConfig())
    assert parse_pragent_yaml(empty_exported, use_pyyaml=False) == RepoConfig()

    # Explicitly require PyYAML before running the use_pyyaml=True assertions
    pytest.importorskip("yaml")

    cfg_py = parse_pragent_yaml(y_esc, use_pyyaml=True)
    assert cfg_py.path_instructions[0].instructions == cfg_pure.path_instructions[0].instructions

    cfg_off_py = parse_pragent_yaml(y_off, use_pyyaml=True)
    assert cfg_off_py.merge_gate == "off"
    assert cfg_off_py.auto_review.enabled is False

    for sample in (dup_block, dup_flow, dup_seq):
        with pytest.raises(ValueError, match="duplicate"):
            parse_pragent_yaml(sample, use_pyyaml=True)

    # Valid YAML merge (<<) with explicit override loads properly under PyYAML
    y_merge = (
        "x_defaults: &ar_defaults\n"
        "  enabled: true\n"
        "  drafts: true\n"
        "auto_review:\n"
        "  <<: *ar_defaults\n"
        "  enabled: false\n"
    )
    cfg_merge = parse_pragent_yaml(y_merge, use_pyyaml=True)
    assert cfg_merge.auto_review.enabled is False
    assert cfg_merge.auto_review.drafts is True

    # Negative control: duplicate explicit keys alongside a merge are still rejected
    y_merge_dup = (
        "x_defaults: &ar_defaults\n"
        "  enabled: true\n"
        "auto_review:\n"
        "  <<: *ar_defaults\n"
        "  enabled: false\n"
        "  enabled: true\n"
    )
    with pytest.raises(ValueError, match="duplicate"):
        parse_pragent_yaml(y_merge_dup, use_pyyaml=True)

    # Export preserves inherited settings (omits unset fields) while keeping explicit chill
    partial = parse_pragent_yaml("memory:\n  enabled: false\n", use_pyyaml=True)
    exported = render_pragent_yaml(partial)
    assert "profile:" not in exported
    reimported = parse_pragent_yaml(exported, use_pyyaml=True)
    merged = merge_agent_and_repo_config({"profile": "assertive"}, reimported)
    assert merged["profile"] == "assertive"
    assert merged["memory_enabled"] is False

    explicit_chill = parse_pragent_yaml("profile: chill\n", use_pyyaml=True)
    assert "profile: chill" in render_pragent_yaml(explicit_chill)


def test_diff_canonical_paths_path_filter_fallback_min_slice_and_line_shift():
    from review.diff import _MIN_FILE_SLICE, select_budgeted_files
    # a/foo must NOT overwrite foo
    diff_a = (
        "diff --git a/foo b/foo\n--- a/foo\n+++ b/foo\n@@ -1,1 +1,2 @@\n root\n+root2\n"
        "diff --git a/a/foo b/a/foo\n--- a/a/foo\n+++ b/a/foo\n@@ -1,1 +1,2 @@\n nested\n+nested2\n"
    )
    parsed = parse_unified_diff(diff_a)
    assert parsed.get_file("foo").right_code[2] == "root2"
    assert parsed.get_file("a/foo").right_code[2] == "nested2"

    # Excluded lockfile-only PR must NOT leak into noisy fallback
    lock_diff = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        "--- a/package-lock.json\n+++ b/package-lock.json\n@@ -1,1 +1,2 @@\n {}\n+{\"a\":1}\n"
    )
    sel, _ = select_budgeted_files(
        parse_unified_diff(lock_diff), 1000, path_filters={"exclude": ["package-lock.json"]}
    )
    assert sel == []

    # Noisy-file fallback preserves numbered per-file chunks paired with each DiffFile
    two_locks = (
        "diff --git a/package-lock.json b/package-lock.json\n"
        "--- a/package-lock.json\n+++ b/package-lock.json\n@@ -1,1 +1,2 @@\n {}\n+{\"a\":1}\n"
        "diff --git a/yarn.lock b/yarn.lock\n"
        "--- a/yarn.lock\n+++ b/yarn.lock\n@@ -1,1 +1,2 @@\n old\n+new\n"
    )
    sel_noisy, _ = select_budgeted_files(parse_unified_diff(two_locks), 2000, numbered=True)
    assert [df.path for df, _ in sel_noisy] == ["package-lock.json", "yarn.lock"]
    assert "[R2] +{\"a\":1}" in sel_noisy[0][1]
    assert "[R2] +new" in sel_noisy[1][1]

    # Complete small chunk fits even when remaining < _MIN_FILE_SLICE (120) — must enter allocator!
    big_src = _file_diff("src/big.py", 12)
    tiny_doc = "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1 +1 @@\n+x\n"
    overflow_doc = _file_diff("z.md", 15, prefix="doc")
    combo = parse_unified_diff(big_src + tiny_doc + overflow_doc)
    budget = len(big_src) + len(tiny_doc) + 5  # remaining after big_src is < 120 but >= len(tiny_doc)
    assert len(big_src) + len(tiny_doc) + len(overflow_doc) > budget
    assert (budget - len(big_src)) < _MIN_FILE_SLICE
    sel2, _ = select_budgeted_files(combo, budget)
    sel2_map = {df.path: chunk for df, chunk in sel2}
    assert sel2_map.get("a.md") == tiny_doc
    assert "z.md" not in sel2_map

    # Line-shift remapping: inserting 10 lines above line 100 shifts finding to line 110
    shift_diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -1,1 +1,11 @@\n top\n" + "".join(f"+ins{i}\n" for i in range(10))
    )
    df_shift = parse_unified_diff(shift_diff).get_file("app.py")
    was_mod, new_lo, new_hi = df_shift.span_modified_or_remapped(100, 100, "RIGHT")
    assert was_mod is False and new_lo == 110 and new_hi == 110

    # Context-bearing hunk (old_count > 0) inserting inside a multi-line span invalidates it,
    # while inserting strictly above the span only shifts it.
    ctx_ins_diff = (
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -8,6 +8,7 @@\n"
        " l8\n l9\n l10\n+inserted\n l11\n l12\n l13\n"
    )
    df_ctx = parse_unified_diff(ctx_ins_diff).get_file("app.py")
    assert df_ctx.span_modified_or_remapped(10, 12, "RIGHT")[0] is True
    assert df_ctx.span_modified_or_remapped(11, 13, "RIGHT") == (False, 12, 14)

    # LEFT finding uses merge-base coordinates: unrelated prior-head edit at same line number preserves it
    push_delta = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -12,1 +12,1 @@\n-prior_head_line12\n+new_head_line12\n"
    ).get_file("app.py")
    pr_still_del = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -11,3 +11,2 @@\n ctx\n-merge_base_deleted_12\n ctx\n"
    ).get_file("app.py")
    pr_reverted = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -20,1 +20,2 @@\n other\n+added\n"
    ).get_file("app.py")
    assert push_delta.span_modified_or_remapped(12, 12, "LEFT") == (False, 12, 12)
    assert push_delta.span_modified_or_remapped(12, 12, "LEFT", pr_file=pr_still_del) == (False, 12, 12)
    assert push_delta.span_modified_or_remapped(12, 12, "LEFT", pr_file=pr_reverted)[0] is True


def test_pipeline_scoped_dismissal_nan_confidence_suggestion_clear_and_pass_b_error():
    from review.pipeline import LLMCallError, _coerce_finding, _format_dismissed_hints, _validate_and_align_location

    # Scoped dismissal includes path scope in Pass B prompt
    hint = _format_dismissed_hints({"dismissed": [{"text": "Avoid assert", "scope_globs": ["tests/**"]}]})
    assert "tests/**" in hint

    # Non-finite confidence is rejected instead of clamping to 1.0
    for bad_conf in ("NaN", float("nan"), float("inf"), float("-inf")):
        assert _coerce_finding({
            "file": "a.py", "start_line": 1, "end_line": 1, "title": "T", "confidence": bad_conf
        }) is None

    # Shortening multiline range clears even a 1-line suggestion patch
    df = parse_unified_diff(SAMPLE_DIFF).get_file("backend/auth.py")
    aligned = _validate_and_align_location(df, 1, 13, "RIGHT", "    fixed_one_line()")
    assert aligned is not None and aligned[3] is None

    # Pass B raises LLMCallError when all repair attempts return empty/invalid content
    async def bad_llm(messages, json_mode):
        return ""

    with pytest.raises(LLMCallError):
        asyncio.run(generate_findings(parse_unified_diff(SAMPLE_DIFF), {"repo": "o/r", "pr_number": 1}, llm_call=bad_llm))


def test_pass_c_left_endpoint_requires_pr_diff_deletion():
    # Incremental diff deletes line 5 ("keep_me"), while full PR diff only has line 5 as context
    inc_diff = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -4,3 +4,2 @@\n ctx4\n-keep_me\n ctx6\n"
    )
    pr_diff_ctx_only = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -4,3 +4,4 @@\n ctx4\n keep_me\n+added\n ctx6\n"
    )
    pr_diff_deleted = parse_unified_diff(
        "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n"
        "@@ -4,3 +4,2 @@\n ctx4\n-keep_me\n ctx6\n"
    )
    raw = [{
        "file": "app.py",
        "start_line": 5,
        "end_line": 5,
        "side": "LEFT",
        "severity": "major",
        "category": "bug",
        "title": "Removed guard",
        "body": "Guard was removed.",
        "confidence": 0.9,
    }]
    kept_ctx = verify_and_filter_findings(raw, inc_diff, anchor_diff=pr_diff_ctx_only, profile="assertive")
    assert kept_ctx == []
    kept_del = verify_and_filter_findings(raw, inc_diff, anchor_diff=pr_diff_deleted, profile="assertive")
    assert len(kept_del) == 1


def test_reconciliation_exact_paths_renames_and_overlapping_run_guards():
    from review.publisher import commit_staged_finding_updates, stage_finding_updates

    # 1. Exact path lookup: modifying foo.py must NOT touch a stored finding on a/foo.py
    delta_root_only = parse_unified_diff(
        "diff --git a/foo.py b/foo.py\n--- a/foo.py\n+++ b/foo.py\n"
        "@@ -1,1 +1,1 @@\n-old\n+new\n"
    )
    stored_nested = [{
        "fingerprint": "fp_nested_a",
        "file": "a/foo.py",
        "start_line": 1,
        "end_line": 1,
        "side": "RIGHT",
        "state": "open",
        "head_sha": "sha1",
    }]
    staged, outdated, remaps = stage_finding_updates(stored_nested, delta_root_only)
    assert outdated == [] and remaps == {}
    assert staged[0]["state"] == "open" and staged[0]["file"] == "a/foo.py"

    # 2. Renamed file: surviving line updates path while preserving fingerprint; deleted line -> outdated
    rename_diff = parse_unified_diff(
        "diff --git a/old_mod.py b/new_mod.py\n"
        "rename from old_mod.py\n"
        "rename to new_mod.py\n"
        "@@ -1,3 +1,4 @@\n"
        "+header\n"
        " line1\n"
        "-line2_deleted\n"
        "+line2_replaced\n"
        " line3\n"
    )
    fp_survive = dm.finding_fingerprint("old_mod.py", "line3", "bug", "Survives rename")
    fp_deleted = dm.finding_fingerprint("old_mod.py", "line2_deleted", "bug", "Deleted in rename")
    save_pr_findings(
        "o/r",
        10,
        [
            {
                "fingerprint": fp_survive,
                "file": "old_mod.py",
                "start_line": 3,
                "end_line": 3,
                "side": "RIGHT",
                "state": "open",
                "title": "Survives rename",
            },
            {
                "fingerprint": fp_deleted,
                "file": "old_mod.py",
                "start_line": 2,
                "end_line": 2,
                "side": "RIGHT",
                "state": "open",
                "title": "Deleted in rename",
            },
        ],
        head_sha="sha1",
    )
    staged_ren, outdated_ren, remaps_ren = stage_finding_updates(
        list_pr_findings("o/r", 10), rename_diff
    )
    assert outdated_ren == [fp_deleted]
    assert fp_survive in remaps_ren
    assert remaps_ren[fp_survive]["file"] == "new_mod.py"
    assert remaps_ren[fp_survive]["start_line"] == 4
    commit_staged_finding_updates("o/r", 10, outdated_ren, remaps_ren, head_sha="sha2")
    open_after = list_pr_findings("o/r", 10, state="open")
    assert len(open_after) == 1
    assert open_after[0]["fingerprint"] == fp_survive
    assert open_after[0]["file"] == "new_mod.py"
    assert open_after[0]["start_line"] == 4
    assert len(list_pr_findings("o/r", 10, state="outdated")) == 1

    # 3. Overlapping-run guard: stale remap with old head_sha/span is skipped, and stale bookmark CAS is rejected
    stale_remap = {
        fp_survive: {
            "file": "old_mod.py",
            "start_line": 99,
            "end_line": 99,
            "expected_file": "old_mod.py",
            "expected_start_line": 3,
            "expected_end_line": 3,
            "expected_head_sha": "sha1",
        }
    }
    commit_staged_finding_updates("o/r", 10, [], stale_remap, head_sha="sha1b")
    still_new = list_pr_findings("o/r", 10, state="open")[0]
    assert still_new["file"] == "new_mod.py" and still_new["start_line"] == 4 and still_new["head_sha"] == "sha2"

    set_last_reviewed_sha("o/r", 10, "sha2")
    assert set_last_reviewed_sha("o/r", 10, "sha1b", expected_sha="sha1") is False
    assert get_last_reviewed_sha("o/r", 10) == "sha2"
    assert set_last_reviewed_sha("o/r", 10, "sha3", expected_sha="sha2") is True
    assert get_last_reviewed_sha("o/r", 10) == "sha3"


def test_publisher_reconciliation_checkpoint_no_diff_guards_anchor_fallback_missing_sha_and_partial_delivery(monkeypatch):
    import httpx as _httpx

    # 1. Unreconciled finding revision: full diff with open findings & failing compare retains prior SHA
    set_last_reviewed_sha("o/r", 21, "sha_old")
    save_pr_findings(
        "o/r",
        21,
        [{
            "fingerprint": dm.finding_fingerprint("app.py", "code", "bug", "Existing open"),
            "file": "app.py",
            "start_line": 2,
            "end_line": 2,
            "side": "RIGHT",
            "state": "open",
            "title": "Existing open",
        }],
        head_sha="sha_old",
    )

    def unrec_gh(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if "/compare/" in url:
            return _FakeResp(503, {"message": "Unavailable"})
        if method == "GET" and url.endswith("/pulls/21"):
            return _FakeResp(200, text=_file_diff("app.py", 2))
        if method == "GET" and url.endswith("/issues/21/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/issues/21/comments"):
            return _FakeResp(201, {"id": 100})
        raise AssertionError((method, url))

    walkthrough_21 = json.dumps({"summary": "ok", "effort": 1, "file_table": [], "sequence_diagram": None})
    findings_21 = json.dumps({"findings": []})

    async def llm_21(messages, _json_mode):
        # Pass A and Pass B run concurrently; answer by prompt type, not call order.
        system = messages[0]["content"]
        if "PR walkthrough" in system:
            return walkthrough_21
        if '"findings": [' in system:
            return findings_21
        return json.dumps({"verdicts": []})
    res_unrec = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 21,
                "sha": "sha_new",
                "base_ref": "main",
                "action": "synchronize",
                "github_token": "tok",
            },
            github_client=_MockGitHubClient(unrec_gh),
            llm_call=llm_21,
        )
    )
    assert res_unrec["status"] == "completed"
    assert res_unrec["last_reviewed_sha"] == "sha_old"
    assert get_last_reviewed_sha("o/r", 21) == "sha_old"

    # 2. Filtered no-diff review commits staged finding transitions BEFORE advancing bookmark
    set_last_reviewed_sha("o/r", 22, "sha_a")
    save_pr_findings(
        "o/r",
        22,
        [{
            "fingerprint": dm.finding_fingerprint("docs/a.md", "old", "bug", "Doc issue"),
            "file": "docs/a.md",
            "start_line": 1,
            "end_line": 1,
            "side": "RIGHT",
            "state": "open",
            "title": "Doc issue",
        }],
        head_sha="sha_a",
    )
    doc_change_diff = (
        "diff --git a/docs/a.md b/docs/a.md\n--- a/docs/a.md\n+++ b/docs/a.md\n"
        "@@ -1,1 +1,1 @@\n-old\n+new\n"
    )
    cfg_yaml_b64 = base64.b64encode(b"path_filters:\n  exclude:\n    - 'docs/**'\n").decode()

    def filtered_gh(method, url, headers, params, body):
        if "/contents/.pragent.yaml" in url:
            return _FakeResp(200, {"sha": "blob22", "content": cfg_yaml_b64})
        if "/compare/sha_a...sha_b" in url:
            return _FakeResp(200, text=doc_change_diff)
        raise AssertionError((method, url))

    res_filt = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 22,
                "sha": "sha_b",
                "base_ref": "main",
                "action": "synchronize",
                "github_token": "tok",
            },
            github_client=_MockGitHubClient(filtered_gh),
            llm_call=lambda *a: (_ for _ in ()).throw(AssertionError("LLM should not run")),
        )
    )
    assert res_filt["status"] == "completed_no_comment"
    assert res_filt["last_reviewed_sha"] == "sha_b"
    assert list_pr_findings("o/r", 22, state="open") == []
    assert len(list_pr_findings("o/r", 22, state="outdated")) == 1

    # 3. No-diff path verifies PR head via _verify_pr_head when github_client is None (rejects moved head)
    set_last_reviewed_sha("o/r", 23, "sha_1")

    def moved_no_diff_gh(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if "/compare/sha_1...sha_2" in url:
            return _FakeResp(200, text="")
        if method == "GET" and url.endswith("/pulls/23"):
            if "application/vnd.github.diff" in headers.get("Accept", ""):
                return _FakeResp(200, text="")
            return _FakeResp(200, {"head": {"sha": "sha_3_newer"}})
        raise AssertionError((method, url, headers))

    monkeypatch.setattr(_httpx, "AsyncClient", lambda *a, **kw: _MockGitHubClient(moved_no_diff_gh))
    res_moved = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 23,
                "sha": "sha_2",
                "base_ref": "main",
                "action": "synchronize",
                "github_token": "tok",
            },
            llm_call=lambda *a: (_ for _ in ()).throw(AssertionError("LLM should not run")),
        )
    )
    assert res_moved["status"] == "completed_no_comment"
    assert res_moved.get("stale_head") is True
    assert res_moved["last_reviewed_sha"] == "sha_1"
    assert get_last_reviewed_sha("o/r", 23) == "sha_1"

    # 4. Failed full PR diff fetch during incremental review keeps findings in summary (no inline POST)
    set_last_reviewed_sha("o/r", 24, "sha_p1")
    inc_24 = _file_diff("src/x.py", 2)
    posted_inline_24: list[Any] = []
    posted_summary_24: list[str] = []

    def anchor_fail_gh(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if "/compare/sha_p1...sha_p2" in url:
            return _FakeResp(200, text=inc_24)
        if method == "GET" and url.endswith("/pulls/24"):
            return _FakeResp(500, {"message": "boom"})
        if method == "POST" and url.endswith("/pulls/24/reviews"):
            posted_inline_24.append(body)
            return _FakeResp(201, {"id": 999})
        if method == "GET" and url.endswith("/issues/24/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/issues/24/comments"):
            posted_summary_24.append(body["body"])
            return _FakeResp(201, {"id": 500})
        raise AssertionError((method, url))

    walkthrough_24 = json.dumps({"summary": "inc", "effort": 1, "file_table": [], "sequence_diagram": None})
    findings_24 = json.dumps({
        "findings": [{
            "file": "src/x.py",
            "start_line": 2,
            "end_line": 2,
            "side": "RIGHT",
            "severity": "major",
            "category": "bug",
            "title": "Unvalidated incremental finding",
            "body": "Keep in summary only.",
            "confidence": 0.9,
        }]
    })

    async def llm_24(messages, _json_mode):
        # Pass A and Pass B run concurrently; answer by prompt type, not call order.
        system = messages[0]["content"]
        if "PR walkthrough" in system:
            return walkthrough_24
        if '"findings": [' in system:
            return findings_24
        return json.dumps({"verdicts": []})
    res_24 = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 24,
                "sha": "sha_p2",
                "base_ref": "main",
                "action": "synchronize",
                "github_token": "tok",
            },
            github_client=_MockGitHubClient(anchor_fail_gh),
            llm_call=llm_24,
        )
    )
    assert res_24["status"] == "completed"
    assert res_24["review_posted"] is False
    assert res_24["pr_comment_posted"] is True
    assert posted_inline_24 == []
    assert any("Unvalidated incremental finding" in b for b in posted_summary_24)

    # 5. Missing head_sha (even after hydration) returns retryable failure without posting or saving
    def missing_sha_gh(method, url, headers, params, body):
        if method == "GET" and url.endswith("/pulls/25"):
            return _FakeResp(500, {"message": "err"})
        raise AssertionError((method, url))

    res_25 = asyncio.run(
        run_structured_review(
            {"id": "a", "name": "Bot"},
            {
                "repo": "o/r",
                "pr_number": 25,
                "base_ref": "main",
                "action": "opened",
                "github_token": "tok",
            },
            github_client=_MockGitHubClient(missing_sha_gh),
            llm_call=lambda *a: (_ for _ in ()).throw(AssertionError("LLM should not run")),
        )
    )
    assert res_25["status"] == "failed"
    assert list_pr_findings("o/r", 25) == []

    # 6. publish_review preserves partial success when summary PATCH raises after inline review accepted
    finding_26 = {
        "fingerprint": dm.finding_fingerprint("src/x.py", "x", "bug", "Inline accepted"),
        "file": "src/x.py",
        "start_line": 2,
        "end_line": 2,
        "side": "RIGHT",
        "severity": "major",
        "category": "bug",
        "title": "Inline accepted",
        "body": "Body",
    }

    def patch_raises_gh(method, url, headers, params, body):
        if method == "POST" and url.endswith("/pulls/26/reviews"):
            return _FakeResp(201, {"id": 777, "comments": []})
        if method == "GET" and url.endswith("/issues/26/comments"):
            return _FakeResp(200, [{"id": 88, "body": review_marker("a") + "\nold"}])
        if method == "PATCH" and url.endswith("/issues/comments/88"):
            raise RuntimeError("transient patch timeout")
        raise AssertionError((method, url))

    pub_26 = asyncio.run(
        publish_review(
            "o/r",
            26,
            "sha26",
            {"summary": "s", "effort": 1, "file_table": []},
            [finding_26],
            agent_key="a",
            agent_name="Bot",
            github_token="tok",
            client=_MockGitHubClient(patch_raises_gh),
        )
    )
    assert pub_26["review_posted"] is True
    assert pub_26["pr_comment_posted"] is False
    assert pub_26.get("summary_error") == "RuntimeError"

    # Failure before inline acceptance still propagates so findings stay eligible for retry
    def pre_inline_raises_gh(method, url, headers, params, body):
        if method == "POST" and url.endswith("/pulls/27/reviews"):
            return _FakeResp(500, {"message": "err"})
        if method == "GET" and url.endswith("/issues/27/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/issues/27/comments"):
            raise RuntimeError("summary post boom")
        raise AssertionError((method, url))

    with pytest.raises(RuntimeError, match="summary post boom"):
        asyncio.run(
            publish_review(
                "o/r",
                27,
                "sha27",
                {"summary": "s", "effort": 1, "file_table": []},
                [finding_26],
                agent_key="a",
                agent_name="Bot",
                github_token="tok",
                client=_MockGitHubClient(pre_inline_raises_gh),
            )
        )





# ---------------------------------------------------------------------------
# Concurrent passes, non-fatal walkthrough, replay-safe checkpoints
# ---------------------------------------------------------------------------


def _small_review_env(monkeypatch, pr: int, diff: str):
    def github(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith(f"/pulls/{pr}"):
            return _FakeResp(200, text=diff)
        return _FakeResp(200, []) if method == "GET" else _FakeResp(201, {"id": pr})

    return _MockGitHubClient(github)


def _review(pr: int, gh, llm, **ctx):
    return asyncio.run(run_structured_review(
        {"id": "reviewer"},
        {"repo": "o/r", "pr_number": pr, "sha": "abc123", "base_ref": "main", "github_token": "tok", **ctx},
        github_client=gh, llm_call=llm,
    ))


@pytest.mark.parametrize(("verdict", "kept_source"), [
    ("CONFIRMED", "llm"),
    ("REFUTED", "tool"),
    ("UNVERIFIABLE", "tool"),
    (None, "tool"),
])
def test_publisher_only_replaces_scanner_hit_with_confirmed_finding(monkeypatch, verdict, kept_source):
    gh = _small_review_env(monkeypatch, 60, _file_diff("src/app.py", 3))
    finding = {
        "file": "src/app.py", "start_line": 1, "end_line": 1, "side": "RIGHT",
        "severity": "major", "category": "bug", "title": "LLM finding",
        "body": "Possible defect on line 1", "confidence": 0.95,
    }
    tool_hit = dm.Finding(**{**finding, "title": "Scanner finding", "source": "tool"})
    monkeypatch.setattr(publisher_module(), "_deterministic_tool_findings", lambda *a, **kw: [tool_hit])
    checked = False

    async def llm(messages, _):
        nonlocal checked
        system = messages[0]["content"]
        if "PR walkthrough" in system:
            return json.dumps({"summary": "ok", "effort": 1})
        if "skeptical senior engineer" in system:
            checked = True
            return json.dumps({"verdicts": [{"id": 0, "verdict": verdict}]} if verdict else {})
        return json.dumps({"findings": [finding]})

    result = _review(60, gh, llm)
    assert checked
    assert result["status"] == "completed"
    assert [item["source"] for item in result["new_findings"]] == [kept_source]


def test_walkthrough_and_findings_run_concurrently(monkeypatch):
    gh = _small_review_env(monkeypatch, 60, _file_diff("src/app.py", 3))
    in_flight = 0
    peak = 0

    async def llm(messages, _):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return json.dumps({"summary": "ok", "effort": 1, "findings": []})

    assert _review(60, gh, llm)["status"] == "completed"
    assert peak >= 2

    monkeypatch.setenv("REVIEW_CONCURRENCY", "1")
    peak = 0
    assert _review(60, gh, llm, sha="def456")["status"] == "completed"
    assert peak == 1


def test_walkthrough_failure_does_not_block_findings(monkeypatch):
    gh = _small_review_env(monkeypatch, 61, _file_diff("src/app.py", 3))

    async def llm(messages, _):
        if "PR walkthrough" in messages[0]["content"]:
            raise RuntimeError("summary model down")
        return json.dumps({"findings": []})

    result = _review(61, gh, llm)
    assert result["status"] == "completed"
    assert "AI summary was unavailable" in result["walkthrough"]["summary"]
    assert any("Pass A walkthrough unavailable" in line for line in result["logs"])


def test_findings_failure_still_fails_the_review(monkeypatch):
    gh = _small_review_env(monkeypatch, 62, _file_diff("src/app.py", 3))

    async def llm(messages, _):
        if "PR walkthrough" in messages[0]["content"]:
            return json.dumps({"summary": "ok", "effort": 1})
        raise RuntimeError("findings model down")

    assert _review(62, gh, llm)["status"] == "failed"


def test_replayed_run_reuses_checkpoints_but_a_new_run_reanalyses(monkeypatch):
    diff = _file_diff("src/app.py", 3)
    github_down = True

    def github(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith("/pulls/63"):
            return _FakeResp(200, text=diff)
        if method == "GET":
            return _FakeResp(200, [])
        return _FakeResp(500, {"message": "down"}) if github_down else _FakeResp(201, {"id": 63})

    gh = _MockGitHubClient(github)
    calls: list[str] = []

    async def llm(messages, _):
        calls.append("A" if "PR walkthrough" in messages[0]["content"] else "B")
        return json.dumps({"summary": "ok", "effort": 1, "findings": []})

    # Analysis succeeds but delivery fails, like a crash right before publishing.
    assert _review(63, gh, llm, run_id="run-1")["status"] == "completed_no_comment"
    assert sorted(calls) == ["A", "B"]

    # A durable replay of the same run must not pay for the LLM again.
    calls.clear()
    assert _review(63, gh, llm, run_id="run-1")["status"] == "completed_no_comment"
    assert calls == []

    # A different run (e.g. the user clicks Review again) analyses afresh.
    assert _review(63, gh, llm, run_id="run-2")["status"] == "completed_no_comment"
    assert sorted(calls) == ["A", "B"]

    # Once GitHub is back the replay delivers from the checkpoint.
    github_down = False
    calls.clear()
    assert _review(63, gh, llm, run_id="run-2")["status"] == "completed"
    assert calls == []


def test_walkthrough_gets_a_smaller_diff_than_findings(monkeypatch):
    monkeypatch.setenv("REVIEW_WALKTHROUGH_MAX_CHARS", "2000")
    monkeypatch.setattr(publisher_module(), "diff_budget", lambda: 60000)
    gh = _small_review_env(monkeypatch, 64, _file_diff("src/big.py", 800))
    sizes: dict[str, int] = {}

    async def llm(messages, _):
        kind = "A" if "PR walkthrough" in messages[0]["content"] else "B"
        sizes[kind] = len(messages[-1]["content"])
        return json.dumps({"summary": "ok", "effort": 1, "findings": []})

    assert _review(64, gh, llm)["status"] == "completed"
    assert sizes["A"] < sizes["B"]
    assert sizes["A"] < 3500


def publisher_module():
    from review import publisher

    return publisher


# ---------------------------------------------------------------------------
# Phase-0: unknown confidence, mandatory secret scan, LLM redaction wiring
# ---------------------------------------------------------------------------


def test_missing_and_unparseable_confidence_is_unknown_not_high():
    from review.pipeline import _coerce_finding

    base = {"file": "a.py", "start_line": 1, "end_line": 1, "title": "T"}
    # Missing / None / unparseable -> documented 0.0 unknown sentinel
    # (Finding.confidence is a required float, so None is not representable).
    for raw in (
        dict(base),
        {**base, "confidence": None},
        {**base, "confidence": "high"},
        {**base, "confidence": ""},
    ):
        coerced = _coerce_finding(raw)
        assert coerced is not None and coerced.confidence == 0.0  # nosec B101
    # Non-finite confidence is still rejected outright.
    for bad in (float("nan"), float("inf"), float("-inf"), "NaN", "inf"):
        assert _coerce_finding({**base, "confidence": bad}) is None  # nosec B101
    # A numeric string still parses normally.
    coerced = _coerce_finding({**base, "confidence": "0.9"})
    assert coerced is not None and coerced.confidence == 0.9  # nosec B101


def test_unknown_confidence_fails_profiler_floors_and_counts_dropped():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    raw = [
        {
            "file": "backend/auth.py", "start_line": 13, "end_line": 13,
            "severity": "major", "category": "bug",
            "title": "Missing confidence finding", "body": "No confidence field.",
        },
        {
            "file": "backend/auth.py", "start_line": 14, "end_line": 14,
            "severity": "major", "category": "bug",
            "title": "Unparseable confidence finding", "body": "Bad confidence.",
            "confidence": "very-sure",
        },
        {
            "file": "backend/auth.py", "start_line": 15, "end_line": 15,
            "severity": "major", "category": "security",
            "title": "Known confidence finding", "body": "Explicit confidence.",
            "confidence": 0.9,
        },
    ]
    for profile in ("chill", "assertive"):
        stats: dict[str, int] = {}
        kept = verify_and_filter_findings(raw, parsed, profile=profile, stats=stats)
        # Unknown (0.0 sentinel) does not silently pass as the old 0.75
        # default in either profile, and does not crash the assertive path.
        assert [f["title"] for f in kept] == ["Known confidence finding"]  # nosec B101
        assert stats["dropped_low_confidence"] == 2  # nosec B101


def test_secret_scan_runs_even_when_agent_tools_empty(monkeypatch):
    diff_text = (
        "diff --git a/app/service.py b/app/service.py\n"
        "--- a/app/service.py\n"
        "+++ b/app/service.py\n"
        "@@ -1,2 +1,4 @@\n"
        "+import yaml\n"
        "+    AWS_KEY = \"AKIA1234567890ABCDEF\"\n"
        "+    cfg = yaml.load(raw)\n"
        "+    return cfg\n"
    )
    gh = _small_review_env(monkeypatch, 65, diff_text)

    async def llm(messages, _):
        return json.dumps({"summary": "ok", "effort": 1, "findings": []})

    # _review's agent is {"id": "reviewer"} -> tools=[] (API/UI default).
    result = _review(65, gh, llm)
    assert result["status"] == "completed"  # nosec B101
    assert result["merged_config"]["tools"] == []  # nosec B101
    titles = [f["title"] for f in result["new_findings"]]
    # Mandatory secret rules fire regardless of tools...
    assert "Possible hardcoded AWS access key ID" in titles  # nosec B101
    # ...while the full (non-secret) rule set stays tool-gated.
    assert "Unsafe yaml.load() without SafeLoader" not in titles  # nosec B101


def test_call_llm_redacts_credentials_before_dispatch():
    captured: list[Any] = []

    async def fake_llm(messages, json_mode):
        captured.append(messages)
        return "{}"

    aws_key = "AKIA1234567890ABCDEF"
    messages = [
        {"role": "system", "content": "Review this diff."},
        {
            "role": "user",
            "content": (
                f'Diff:\n+    AWS_KEY = "{aws_key}"\n'
                "+    return x + 1  # normal code stays unchanged\n"
            ),
        },
    ]
    out = asyncio.run(
        call_llm(messages, repo="o/r", pr_number=1, llm_call=fake_llm)
    )
    assert out == "{}"  # nosec B101
    sent = captured[0][-1]["content"]
    assert aws_key not in sent  # nosec B101
    assert "[REDACTED]" in sent  # nosec B101
    assert "return x + 1" in sent  # nosec B101


def test_huge_int_confidence_and_effort_do_not_overflow():
    from review.pipeline import _coerce_finding, _normalize_walkthrough

    base = {"file": "a.py", "start_line": 1, "end_line": 1, "title": "T"}
    coerced = _coerce_finding({**base, "confidence": 10**400})
    assert coerced is not None and coerced.confidence == 0.0  # nosec B101

    walkthrough = _normalize_walkthrough(
        {"summary": "s", "effort": 10**400}, parse_unified_diff(SAMPLE_DIFF)
    )
    assert walkthrough is not None and 1 <= walkthrough["effort"] <= 5  # nosec B101

    parsed = parse_unified_diff(SAMPLE_DIFF)
    raw = [
        {
            "file": "backend/auth.py", "start_line": 13, "end_line": 13,
            "severity": "major", "category": "bug",
            "title": "Huge confidence finding", "body": "Overflow-safe.",
            "confidence": 10**400,
        },
        {
            "file": "backend/auth.py", "start_line": 15, "end_line": 15,
            "severity": "major", "category": "security",
            "title": "Known confidence finding", "body": "Explicit confidence.",
            "confidence": 0.9,
        },
    ]
    stats: dict[str, int] = {}
    kept = verify_and_filter_findings(raw, parsed, profile="assertive", stats=stats)
    assert [f["title"] for f in kept] == ["Known confidence finding"]  # nosec B101
    assert stats["dropped_low_confidence"] == 1  # nosec B101


def test_call_llm_redacts_multipart_list_content_but_not_images():
    captured: list[Any] = []

    async def fake_llm(messages, json_mode):
        captured.append(messages)
        return "{}"

    aws_key = "AKIA1234567890ABCDEF"
    image_part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAABBBB"}}
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f'password = "supersecretvalue123" key {aws_key}'},
                image_part,
                f"string part {aws_key}",
                {"type": "text", "content": {"text": f"nested {aws_key}"}},
            ],
        }
    ]
    out = asyncio.run(call_llm(messages, repo="o/r", pr_number=1, llm_call=fake_llm))
    assert out == "{}"  # nosec B101
    sent = captured[0][-1]["content"]
    assert aws_key not in json.dumps(sent)  # nosec B101
    assert "supersecretvalue123" not in json.dumps(sent)  # nosec B101
    assert "[REDACTED]" in sent[0]["text"]  # nosec B101
    assert sent[1] == image_part  # image part untouched  # nosec B101
    assert "[REDACTED]" in sent[2]  # nosec B101
    assert "[REDACTED]" in sent[3]["content"]["text"]  # nosec B101


def test_finding_with_redacted_suggestion_patch_is_dropped():
    parsed = parse_unified_diff(SAMPLE_DIFF)
    raw = [
        {
            "file": "backend/auth.py", "start_line": 13, "end_line": 13,
            "severity": "major", "category": "security",
            "title": "Redacted patch finding", "body": "Placeholder patch.",
            "suggestion_patch": 'password = "[REDACTED]"',
            "confidence": 0.9,
        },
        {
            "file": "backend/auth.py", "start_line": 15, "end_line": 15,
            "severity": "major", "category": "security",
            "title": "Clean patch finding", "body": "Real patch.",
            "suggestion_patch": "    return token == expected  # verified",
            "confidence": 0.9,
        },
    ]
    stats: dict[str, int] = {}
    kept = verify_and_filter_findings(raw, parsed, profile="assertive", stats=stats)
    assert [f["title"] for f in kept] == ["Clean patch finding"]  # nosec B101
    assert kept[0]["suggestion_patch"] == "    return token == expected  # verified"  # nosec B101
    assert stats["dropped_low_confidence"] == 1  # nosec B101
