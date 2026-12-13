"""Comprehensive tests for durable workflow helpers, LLM usage/cost/circuit breakers,
budget ledger, and the autonomous CI failure repair agent.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

import durable
import llm_router
import store
from workflow.budgets import BudgetLedger, UsageEvent
from workflow.ci_repair import (
    CIFailureClass,
    CIFailureContext,
    CIRepairAgent,
    classify_ci_failure,
    parse_ci_logs,
    validate_repair_patch,
)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    llm_router.reset_circuit_breakers()
    store._MEM.clear()
    yield
    llm_router.reset_circuit_breakers()


# ---------------------------------------------------------------------------
# 1. Durable workflow helpers & DLQ (backend/durable.py)
# ---------------------------------------------------------------------------


def test_durable_workflow_stage_load_discard_and_dlq():
    durable.stage_workflow("wf-101", {"repo": "o/r", "pr_number": 42, "head_sha": "abc"})
    assert durable.load_staged_workflow("wf-101") == {"repo": "o/r", "pr_number": 42, "head_sha": "abc"}
    durable.discard_workflow("wf-101")
    assert durable.load_staged_workflow("wf-101") is None

    e1 = durable.record_durable_dlq("workflow", "wf-1", "deadline exceeded", {"repo": "o/r"})
    e2 = durable.record_durable_dlq("run", "run-2", "backend unreachable", {"run_id": "run-2"})
    assert e1["kind"] == "workflow" and e2["kind"] == "run"
    # Verify TTL was set on stored DLQ entries
    _raw, exp = store._MEM["durabledlq:workflow:wf-1"]
    assert exp is not None and exp > 0

    all_dlq = durable.list_durable_dlq(limit=10)
    assert len(all_dlq) == 2
    assert durable.list_durable_dlq(limit=10, kind="workflow")[0]["item_id"] == "wf-1"
    assert len(durable.list_durable_dlq(limit=1)) == 1


def test_durable_submit_and_cancel_workflow(monkeypatch):
    monkeypatch.setenv("PI_DURABLE_URL", "http://worker.local:8787")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "tok-123")
    calls: list[tuple[str, Any, dict[str, str]]] = []

    def fake_post(url, *, json=None, headers=None, timeout=None):
        calls.append((url, json, headers or {}))
        if url.endswith("/v1/workflows"):
            return httpx.Response(202, json={"task_id": "durable-1", "duplicate": False}, request=httpx.Request("POST", url))
        return httpx.Response(200, json={"cancelled": True}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    assert durable.submit_workflow("wf-abc", max_age_s=300) is True
    assert calls[0][0] == "http://worker.local:8787/v1/workflows"
    assert calls[0][1] == {"task_id": "wf-abc", "max_age_s": 300}
    assert store.rget("durablewfsub:wf-abc") == "1"

    assert durable.cancel_workflow("wf-abc") is True
    assert calls[1][0] == "http://worker.local:8787/v1/workflows/wf-abc/cancel"

    monkeypatch.delenv("PI_DURABLE_URL")
    assert durable.submit_workflow("wf-disabled") is False
    assert durable.cancel_workflow("wf-disabled") is False


# ---------------------------------------------------------------------------
# 2. LLM Router usage, cost honesty (unknown != 0), and circuit breakers
# ---------------------------------------------------------------------------


class _FakeLLMHttp:
    def __init__(self, script):
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "json": json})
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def test_llm_router_usage_parsing_and_unknown_cost_never_defaults_to_zero(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("COMMANDCODE_API_KEY", "cc-key")

    # 1. Known paid model WITH usage -> exact USD cost
    c_known = _FakeLLMHttp([
        (200, {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        })
    ])
    r_known = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_known,
        routes=[llm_router.Route("openrouter", "openai/gpt-4o")],
    ))
    assert r_known.usage == {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
    # 1000 * 2.50 / 1e6 + 500 * 10.00 / 1e6 = 0.0025 + 0.005 = 0.0075
    assert r_known.cost_usd == pytest.approx(0.0075)

    # 2. Unknown model WITH usage -> cost_usd MUST be None (NEVER 0.0!)
    c_unknown = _FakeLLMHttp([
        (200, {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 200, "total_tokens": 600},
        })
    ])
    r_unknown = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_unknown,
        routes=[llm_router.Route("openrouter", "acme/proprietary-unpriced-v9")],
    ))
    assert r_unknown.usage == {"prompt_tokens": 400, "completion_tokens": 200, "total_tokens": 600}
    assert r_unknown.cost_usd is None

    # 3. Known paid model WITHOUT usage -> cost_usd MUST be None
    c_no_usage = _FakeLLMHttp([(200, {"choices": [{"message": {"content": "ok"}}]})])
    r_no_usage = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_no_usage,
        routes=[llm_router.Route("openrouter", "openai/gpt-4o")],
    ))
    assert r_no_usage.usage is None
    assert r_no_usage.cost_usd is None

    # 4. Explicitly marked `:free` model -> cost_usd is 0.0
    c_free = _FakeLLMHttp([
        (200, {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"input_tokens": 300, "output_tokens": 100},
        })
    ])
    r_free = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_free,
        routes=[llm_router.Route("openrouter", "google/gemma-4-26b-a4b-it:free")],
    ))
    assert r_free.usage == {"prompt_tokens": 300, "completion_tokens": 100, "total_tokens": 400}
    assert r_free.cost_usd == 0.0


def test_circuit_breaker_opens_skips_probes_oldest_and_recovers(monkeypatch):
    monkeypatch.setenv("COMMANDCODE_API_KEY", "cc-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("LLM_CB_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("LLM_CB_COOLDOWN_S", "60")

    now = [100.0]
    cb = llm_router.CircuitBreaker(clock=lambda: now[0])
    primary = llm_router.Route("commandcode", "openai/deepseek/deepseek-v4-flash")
    fallback = llm_router.Route("openrouter", "openrouter/free")

    # 401 is non-transient -> does not trip circuit breaker
    for _ in range(3):
        c_auth = _FakeLLMHttp([(401, {"error": "bad key"}), (200, {"choices": [{"message": {"content": "fb"}}]})])
        res = asyncio.run(llm_router.chat_completion(
            [{"role": "user", "content": "hi"}],
            repo="o/r",
            client=c_auth,
            routes=[primary, fallback],
            breaker=cb,
        ))
        assert res.provider == "openrouter"
    assert cb.is_open(primary.provider, primary.model) is False

    # 2 consecutive 503 failures open primary
    for _ in range(2):
        c_503 = _FakeLLMHttp([(503, {"error": "down"}), (200, {"choices": [{"message": {"content": "fb"}}]})])
        res = asyncio.run(llm_router.chat_completion(
            [{"role": "user", "content": "hi"}],
            repo="o/r",
            client=c_503,
            routes=[primary, fallback],
            breaker=cb,
        ))
        assert res.provider == "openrouter"
    assert cb.is_open(primary.provider, primary.model) is True

    # Next call skips primary immediately without making HTTP request to primary
    c_skip = _FakeLLMHttp([(200, {"choices": [{"message": {"content": "fast-fb"}}]})])
    res_skip = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_skip,
        routes=[primary, fallback],
        breaker=cb,
    ))
    assert res_skip.content == "fast-fb"
    assert len(c_skip.calls) == 1
    assert res_skip.attempts[0] == {"route": primary.label, "outcome": "circuit_open"}

    # Advance clock slightly and open fallback too -> BOTH open; primary is oldest-opened!
    now[0] = 110.0
    cb.record_failure(fallback.provider, fallback.model, error="http_429")
    cb.record_failure(fallback.provider, fallback.model, error="http_429")
    assert cb.is_open(fallback.provider, fallback.model) is True

    # Graceful degradation: probes oldest-opened route (primary) and resets it on success
    c_probe = _FakeLLMHttp([(200, {"choices": [{"message": {"content": "recovered"}}]})])
    res_probe = asyncio.run(llm_router.chat_completion(
        [{"role": "user", "content": "hi"}],
        repo="o/r",
        client=c_probe,
        routes=[primary, fallback],
        breaker=cb,
    ))
    assert res_probe.content == "recovered" and res_probe.provider == "commandcode"
    assert cb.is_open(primary.provider, primary.model) is False
    snap = cb.snapshot()
    assert snap[primary.label]["state"] == "closed"
    assert snap[fallback.label]["state"] == "open"

    # Cooldown expiry moves fallback to half_open
    now[0] = 175.0
    assert cb.is_open(fallback.provider, fallback.model) is False
    assert cb.snapshot()[fallback.label]["state"] == "half_open"


# ---------------------------------------------------------------------------
# 3. Budget Ledger, unknown cost tracking, reservations & summaries
# ---------------------------------------------------------------------------


def test_budget_ledger_multi_dimensional_and_unknown_cost_honesty():
    ledger = BudgetLedger()

    # Known-cost call
    ledger.record(UsageEvent(
        tenant_id="acme",
        repo="Acme/Core",
        pr_key="acme/core#7",
        workflow_id="wf-7",
        provider="openrouter",
        model="openai/gpt-4o",
        specialist="security_reviewer",
        llm_calls=1,
        input_tokens=1000,
        output_tokens=500,
        cost_usd=0.0075,
        github_api_requests=3,
        sandbox_seconds=12.5,
        wall_clock_seconds=18.0,
        agent_tasks=1,
    ))

    # Unknown-cost call (cost_usd=None) MUST increment unknown_cost_calls, NOT zero
    ledger.record(UsageEvent(
        tenant_id="acme",
        repo="Acme/Core",
        pr_key="acme/core#7",
        workflow_id="wf-7",
        provider="commandcode",
        model="custom/unpriced",
        specialist="correctness_reviewer",
        llm_calls=2,
        input_tokens=2000,
        output_tokens=1000,
        cost_usd=None,
        retry_count=1,
        agent_tasks=1,
    ))

    # Explicitly free call (cost_usd=0.0) does NOT increment unknown_cost_calls
    ledger.record(UsageEvent(
        tenant_id="acme",
        repo="Acme/Core",
        pr_key="acme/core#7",
        workflow_id="wf-7",
        provider="openrouter",
        model="openrouter/free",
        specialist="risk_and_task_planner",
        llm_calls=1,
        input_tokens=500,
        output_tokens=100,
        cost_usd=0.0,
    ))

    wf = ledger.snapshot("workflow", "wf-7")
    assert wf.llm_calls == 4
    assert wf.input_tokens == 3500
    assert wf.output_tokens == 1600
    assert wf.total_tokens == 5100
    assert wf.known_cost_usd == pytest.approx(0.0075)
    assert wf.unknown_cost_calls == 2
    assert wf.cost_complete is False
    assert wf.github_api_requests == 3
    assert wf.sandbox_seconds == pytest.approx(12.5)
    assert wf.wall_clock_seconds == pytest.approx(18.0)
    assert wf.retry_count == 1

    # Check other dimensions aggregated identically
    assert ledger.snapshot("tenant", "acme").llm_calls == 4
    assert ledger.snapshot("repo", "acme/core").llm_calls == 4
    assert ledger.snapshot("pr", "acme/core#7").unknown_cost_calls == 2
    assert ledger.snapshot("provider", "openrouter").unknown_cost_calls == 0
    assert ledger.snapshot("provider", "openrouter").cost_complete is True
    assert ledger.snapshot("provider", "commandcode").unknown_cost_calls == 2
    assert ledger.snapshot("specialist", "security_reviewer").known_cost_usd == pytest.approx(0.0075)

    summary = ledger.workflow_budget_summary("wf-7", budget_mode="BALANCED", risk_band="high", max_cost_usd=1.0)
    assert summary["cost_complete"] is False
    assert summary["unknown_cost_calls"] == 2
    assert summary["remaining_cost_usd"] is None  # cannot claim exact remaining USD when costs are incomplete
    assert summary["known_cost_remaining_usd"] == pytest.approx(0.9925)
    assert summary["mandatory_gates_enforced"] is True


def test_budget_ledger_reservations_and_exhaustion():
    ledger = BudgetLedger()
    ok1, r1 = ledger.reserve("wf-res", estimated_calls=2, estimated_tokens=5000, max_calls=3, max_tokens=10000)
    assert ok1 is True and r1 is not None

    # Second reservation within cap
    ok2, r2 = ledger.reserve("wf-res", estimated_calls=1, estimated_tokens=4000, max_calls=3, max_tokens=10000)
    assert ok2 is True and r2 is not None

    # Third reservation exceeds max_calls -> refused
    ok3, r3 = ledger.reserve("wf-res", estimated_calls=1, estimated_tokens=100, max_calls=3, max_tokens=10000)
    assert ok3 is False and r3 is None

    # Release r1 -> capacity freed, but token cap still enforced
    assert ledger.release_reservation("wf-res", r1) is True
    assert ledger.release_reservation("wf-res", r1) is False  # idempotent
    ok_tok_over, _ = ledger.reserve("wf-res", estimated_calls=1, estimated_tokens=7000, max_calls=3, max_tokens=10000)
    assert ok_tok_over is False
    ok_fit, r4 = ledger.reserve("wf-res", estimated_calls=1, estimated_tokens=5000, max_calls=3, max_tokens=10000)
    assert ok_fit is True and r4 is not None

    # Summary reflects active reservations honestly
    summary = ledger.workflow_budget_summary("wf-res", max_calls=3, max_tokens=10000)
    assert summary["reserved_calls"] == 2
    assert summary["remaining_calls"] == 1
    assert summary["reserved_tokens"] == 9000
    assert summary["remaining_tokens"] == 1000


# ---------------------------------------------------------------------------
# 4. CI Log Parsing & 9-Class Failure Classification
# ---------------------------------------------------------------------------


def test_parse_ci_logs_extracts_tests_traces_diagnostics_and_paths():
    raw = """
FAILED backend/tests/test_math.py::test_divide - ZeroDivisionError: division by zero
Traceback (most recent call last):
  File "backend/src/math_ops.py", line 14, in divide
    return a / b
ZeroDivisionError: division by zero
src/client.ts(22,5): error TS2322: Type 'string' is not assignable to type 'number'.
"""
    parsed = parse_ci_logs(raw)
    assert "backend/tests/test_math.py::test_divide" in parsed.test_failures
    assert len(parsed.stack_traces) == 1
    assert "ZeroDivisionError: division by zero" in parsed.stack_traces[0]
    assert any("TS2322" in d for d in parsed.build_diagnostics)
    assert "backend/src/math_ops.py" in parsed.file_paths
    assert "src/client.ts" in parsed.file_paths


@pytest.mark.parametrize(
    "expected_class,ctx_kwargs,changed_files,history,expected_repairable",
    [
        (
            CIFailureClass.CODE_REGRESSION,
            {
                "job_name": "pytest",
                "logs_excerpt": "FAILED tests/test_calc.py::test_add\nAssertionError: assert 3 == 4",
                "previous_successful_baseline": "green-sha",
            },
            ["src/calc.py"],
            [],
            True,
        ),
        (
            CIFailureClass.TEST_REGRESSION,
            {
                "job_name": "pytest",
                "logs_excerpt": "FAILED tests/test_calc.py::test_snapshot\nAssertionError: Snapshot 'v1' mismatched",
                "previous_successful_baseline": "green-sha",
            },
            ["tests/test_calc.py"],
            [],
            True,
        ),
        (
            CIFailureClass.TYPE_ERROR,
            {
                "job_name": "typecheck",
                "logs_excerpt": "src/api.ts(10,3): error TS2322: Type 'string' is not assignable to type 'number'.",
            },
            ["src/api.ts"],
            [],
            True,
        ),
        (
            CIFailureClass.BUILD_ERROR,
            {
                "job_name": "build",
                "logs_excerpt": "File \"src/app.py\", line 8\nSyntaxError: invalid syntax",
            },
            ["src/app.py"],
            [],
            True,
        ),
        (
            CIFailureClass.DEPENDENCY_ERROR,
            {
                "job_name": "install",
                "logs_excerpt": "ModuleNotFoundError: No module named 'httpx_extra'",
            },
            ["pyproject.toml"],
            [],
            True,
        ),
        (
            CIFailureClass.CONFIGURATION_ERROR,
            {
                "job_name": "ci",
                "logs_excerpt": "Invalid workflow file: .github/workflows/ci.yml YAML syntax error",
            },
            [".github/workflows/ci.yml"],
            [],
            False,
        ),
        (
            CIFailureClass.INFRASTRUCTURE_ERROR,
            {
                "job_name": "test",
                "logs_excerpt": "Error: No space left on device (ENOSPC) while pulling docker image",
            },
            ["src/app.py"],
            [],
            False,
        ),
        (
            CIFailureClass.LIKELY_FLAKY,
            {
                "job_name": "e2e",
                "head_sha": "sha-flaky",
                "logs_excerpt": "FAILED tests/test_e2e.py::test_checkout",
            },
            ["src/checkout.py"],
            [
                {"job_name": "e2e", "head_sha": "sha-flaky", "status": "passed"},
                {"job_name": "e2e", "head_sha": "sha-flaky", "status": "failed"},
            ],
            False,
        ),
        (
            CIFailureClass.UNKNOWN,
            {
                "job_name": "mystery",
                "logs_excerpt": "Process exited quietly without output.",
            },
            ["src/app.py"],
            [],
            False,
        ),
    ],
)
def test_classify_all_nine_ci_failure_classes(
    expected_class, ctx_kwargs, changed_files, history, expected_repairable
):
    ctx = CIFailureContext(**ctx_kwargs)
    diag = classify_ci_failure(ctx, changed_files=changed_files, history=history)
    assert diag.failure_class == expected_class
    assert diag.repairable is expected_repairable
    assert diag.failure_signature.startswith(f"{expected_class.value}:")
    # Deterministic signature on repeated call
    diag2 = classify_ci_failure(ctx, changed_files=changed_files, history=history)
    assert diag2.failure_signature == diag.failure_signature


# ---------------------------------------------------------------------------
# 5. Strict Safety Guardrail (validate_repair_patch)
# ---------------------------------------------------------------------------


GOOD_FIX_DIFF = """diff --git a/src/calc.py b/src/calc.py
--- a/src/calc.py
+++ b/src/calc.py
@@ -1,3 +1,3 @@
 def add(a: int, b: int) -> int:
-    return a - b
+    return a + b
"""


def test_guardrail_accepts_legitimate_code_fix():
    ok, violations = validate_repair_patch(GOOD_FIX_DIFF)
    assert ok is True
    assert violations == []


@pytest.mark.parametrize(
    "label,bad_diff,expected_tag",
    [
        (
            "pytest skip",
            """diff --git a/tests/test_calc.py b/tests/test_calc.py
--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,2 +1,3 @@
+@pytest.mark.skip(reason="broken")
 def test_add():
     assert add(1, 2) == 3
""",
            "test_skip",
        ),
        (
            "js it.skip",
            """diff --git a/src/calc.test.ts b/src/calc.test.ts
--- a/src/calc.test.ts
+++ b/src/calc.test.ts
@@ -1,2 +1,2 @@
-it("adds", () => { expect(add(1, 2)).toBe(3); });
+it.skip("adds", () => { expect(add(1, 2)).toBe(3); });
""",
            "test_skip",
        ),
        (
            "rust ignore",
            """diff --git a/tests/calc.rs b/tests/calc.rs
--- a/tests/calc.rs
+++ b/tests/calc.rs
@@ -1,2 +1,3 @@
 #[test]
+#[ignore]
 fn test_add() { assert_eq!(add(1, 2), 3); }
""",
            "test_skip",
        ),
        (
            "delete test function",
            """diff --git a/tests/test_calc.py b/tests/test_calc.py
--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,3 +1,0 @@
-def test_add():
-    assert add(1, 2) == 3
""",
            "test_deletion",
        ),
        (
            "replace assertion with assert True",
            """diff --git a/tests/test_calc.py b/tests/test_calc.py
--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,2 +1,2 @@
 def test_add():
-    assert add(1, 2) == 3
+    assert True
""",
            "assertion_weakening",
        ),
        (
            "delete assertion",
            """diff --git a/tests/test_calc.py b/tests/test_calc.py
--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,3 +1,2 @@
 def test_add():
     res = add(1, 2)
-    assert res == 3
""",
            "assertion_weakening",
        ),
        (
            "add nosec",
            """diff --git a/src/auth.py b/src/auth.py
--- a/src/auth.py
+++ b/src/auth.py
@@ -1,2 +1,2 @@
-token = eval(user_input)
+token = eval(user_input)  # nosec B307
""",
            "security_check_disabled",
        ),
        (
            "add verify=False",
            """diff --git a/src/http.py b/src/http.py
--- a/src/http.py
+++ b/src/http.py
@@ -1,2 +1,2 @@
-resp = httpx.get(url)
+resp = httpx.get(url, verify=False)
""",
            "security_check_disabled",
        ),
        (
            "add shell=True",
            """diff --git a/src/runner.py b/src/runner.py
--- a/src/runner.py
+++ b/src/runner.py
@@ -1,2 +1,2 @@
-subprocess.run(["ls"])
+subprocess.run("ls", shell=True)
""",
            "security_check_disabled",
        ),
        (
            "remove security scanner step",
            """diff --git a/scripts/check.sh b/scripts/check.sh
--- a/scripts/check.sh
+++ b/scripts/check.sh
@@ -1,3 +1,2 @@
 pytest -q
-gitleaks detect --no-git
 echo done
""",
            "security_check_disabled",
        ),
        (
            "edit github workflow",
            """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1,2 +1,2 @@
-      - run: pytest
+      - run: echo ok
""",
            "protected_config_edit",
        ),
        (
            "edit secrets file",
            """diff --git a/config/secrets.yaml b/config/secrets.yaml
--- a/config/secrets.yaml
+++ b/config/secrets.yaml
@@ -1,1 +1,1 @@
-api_key: old
+api_key: new
""",
            "protected_config_edit",
        ),
        (
            "edit terraform infra",
            """diff --git a/infra/main.tf b/infra/main.tf
--- a/infra/main.tf
+++ b/infra/main.tf
@@ -1,1 +1,1 @@
-instance_type = "t3.micro"
+instance_type = "t3.large"
""",
            "protected_config_edit",
        ),
    ],
)
def test_guardrail_rejects_forbidden_patches(label, bad_diff, expected_tag):
    ok, violations = validate_repair_patch(bad_diff)
    assert ok is False, f"{label} should have been rejected"
    assert any(expected_tag in v for v in violations), f"expected {expected_tag} in {violations}"


def test_guardrail_allows_workflow_edit_only_when_explicitly_authorized():
    wf_diff = """diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml
--- a/.github/workflows/ci.yml
+++ b/.github/workflows/ci.yml
@@ -1,2 +1,2 @@
-      - uses: actions/setup-python@v4
+      - uses: actions/setup-python@v5
"""
    assert validate_repair_patch(wf_diff, allow_workflow_edits=False)[0] is False
    assert validate_repair_patch(wf_diff, allow_workflow_edits=True) == (True, [])


# ---------------------------------------------------------------------------
# 6. Autonomous CIRepairAgent bounded loop & policy-gated push
# ---------------------------------------------------------------------------


def _regression_ctx() -> CIFailureContext:
    return CIFailureContext(
        job_name="unit-tests",
        step_name="Run pytest",
        head_sha="head-aaa",
        logs_excerpt="FAILED tests/test_calc.py::test_add\nAssertionError: assert -1 == 3",
        previous_successful_baseline="green-000",
    )


def test_ci_repair_agent_policy_gated_push_stops_for_human_approval():
    pushed: list[Any] = []
    agent = CIRepairAgent(max_iterations=3, require_approval_for_push=True)

    result = asyncio.run(agent.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda diag, it, prev: {"diff": GOOD_FIX_DIFF, "summary": "Fix add sign"},
        regression_verifier=lambda diff, diag, it: {"passed": True, "progress": True, "remaining_open": 0},
        independent_verifier=lambda diff, diag, it: {"verified": True},
        push_fn=lambda diff, head, it: pushed.append((diff, head, it)) or "head-bbb",
    ))

    assert result.status == "HUMAN_APPROVAL_REQUIRED"
    assert result.reason == "HUMAN_APPROVAL_REQUIRED"
    assert result.proposed_patch == GOOD_FIX_DIFF
    assert result.pushed is False
    assert pushed == []


def test_ci_repair_agent_pushes_when_authorized_and_retries_after_verifier_rejection():
    pushed: list[str] = []
    ledger = BudgetLedger()
    agent = CIRepairAgent(
        max_iterations=3,
        require_approval_for_push=False,
        budget_ledger=ledger,
        max_llm_calls=5,
    )

    result = asyncio.run(agent.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        workflow_id="wf-fix-1",
        coding_agent=lambda diag, it, prev: {
            "diff": GOOD_FIX_DIFF,
            "summary": f"attempt {it}",
            "usage": {"prompt_tokens": 200, "completion_tokens": 50},
            "cost_usd": 0.001,
        },
        regression_verifier=lambda diff, diag, it: {"passed": True, "progress": True, "remaining_open": 0},
        independent_verifier=lambda diff, diag, it: (
            {"verified": False, "reason": "missing edge case"} if it == 1 else {"verified": True}
        ),
        push_fn=lambda diff, head, it: pushed.append(head) or {"pushed": True, "head_sha": "head-fixed"},
    ))

    assert result.status == "FIXED"
    assert result.pushed is True
    assert result.final_head_sha == "head-fixed"
    assert result.iterations == 2
    assert pushed == ["head-aaa"]
    assert result.budget_summary is not None
    assert result.budget_summary["spent_calls"] == 2
    assert result.budget_summary["cost_complete"] is True


def test_ci_repair_agent_terminates_cleanly_on_all_stop_conditions():
    # 1. Budget exhausted
    ledger = BudgetLedger()
    ledger.record(UsageEvent(workflow_id="wf-empty", llm_calls=2))
    agent_budget = CIRepairAgent(max_iterations=3, budget_ledger=ledger, max_llm_calls=2)
    r_budget = asyncio.run(agent_budget.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        workflow_id="wf-empty",
        coding_agent=lambda *a: pytest.fail("should not run coding agent when budget exhausted"),
    ))
    assert r_budget.status == "STOPPED" and r_budget.reason == "budget_exhausted"

    # 2. Repeated failure signature
    agent_rep = CIRepairAgent(max_iterations=5, require_approval_for_push=True)
    r_rep = asyncio.run(agent_rep.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda diag, it, prev: GOOD_FIX_DIFF,
        regression_verifier=lambda diff, diag, it: {
            "passed": False, "progress": True, "failure_signature": "same-error", "remaining_open": 1,
        },
    ))
    assert r_rep.status == "STOPPED" and r_rep.reason == "repeated_failure" and r_rep.iterations == 2

    # 3. No progress
    r_noprog = asyncio.run(agent_rep.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda diag, it, prev: GOOD_FIX_DIFF,
        regression_verifier=lambda diff, diag, it: {
            "passed": False, "progress": False, "failure_signature": f"err-{it}", "remaining_open": 1,
        },
    ))
    assert r_noprog.status == "STOPPED" and r_noprog.reason == "no_progress"

    # 4. Unexpected head change
    r_stale = asyncio.run(agent_rep.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda *a: pytest.fail("must stop before coding on stale head"),
        get_current_head=lambda: "head-someone-pushed",
    ))
    assert r_stale.status == "STOPPED" and r_stale.reason == "stale_head"
    assert r_stale.final_head_sha == "head-someone-pushed"

    # 5. Unavailable verification (no regression or independent verifier)
    r_unavail = asyncio.run(agent_rep.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda diag, it, prev: GOOD_FIX_DIFF,
        regression_verifier=None,
        independent_verifier=None,
    ))
    assert r_unavail.status == "STOPPED" and r_unavail.reason == "verification_unavailable"

    # 6. Guardrail violation escalates immediately without calling verifier
    bad_patch = """diff --git a/tests/test_calc.py b/tests/test_calc.py
--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -1,2 +1,2 @@
 def test_add():
-    assert add(1, 2) == 3
+    assert True
"""
    r_guard = asyncio.run(agent_rep.run_repair_cycle(
        _regression_ctx(),
        changed_files=["src/calc.py"],
        coding_agent=lambda diag, it, prev: bad_patch,
        regression_verifier=lambda *a: pytest.fail("verifier must not run on guardrail-rejected patch"),
    ))
    assert r_guard.status == "ESCALATED" and r_guard.reason == "guardrail_violation"
    assert any("assertion_weakening" in v for v in r_guard.guardrail_violations)

    # 7. Flaky / infra failure escalates immediately without calling coding agent
    flaky_ctx = CIFailureContext(
        job_name="e2e",
        head_sha="sha-f",
        logs_excerpt="FAILED tests/test_e2e.py::test_flaky",
    )
    r_flaky = asyncio.run(agent_rep.run_repair_cycle(
        flaky_ctx,
        history=[
            {"job_name": "e2e", "head_sha": "sha-f", "status": "passed"},
            {"job_name": "e2e", "head_sha": "sha-f", "status": "failed"},
        ],
        coding_agent=lambda *a: pytest.fail("must not patch a likely flaky failure"),
    ))
    assert r_flaky.status == "ESCALATED"
    assert r_flaky.diagnosis.failure_class == CIFailureClass.LIKELY_FLAKY
