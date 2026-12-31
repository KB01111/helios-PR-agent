"""Focused regression tests for backend hot-path performance optimizations."""
from __future__ import annotations

import asyncio
import json

import main
import tenancy
from review import factcheck, publisher
from review.diff import file_risk_score, parse_unified_diff
from review.pipeline import extract_json

DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,3 @@
 x = 1
+y = 2
 z = 3
"""


def test_tenant_path_allowed_reads_agents_only_for_scoped_paths(monkeypatch):
    calls = {"n": 0}

    def fake_visible(ctx):
        calls["n"] += 1
        return [{"id": "a1", "tenant_id": "org_a", "target_repos": ["acme/x"]}]

    monkeypatch.setattr(main, "_visible_agents_sync", fake_visible)
    ctx = tenancy.TenantContext(tenant_id="org_a", role="admin", user_id="u1", legacy=False)

    assert main._tenant_path_allowed(ctx, "/tenancy/me") is True  # nosec B101
    assert calls["n"] == 0  # nosec B101

    assert main._tenant_path_allowed(ctx, "/repos/acme/x/pulls/1/readiness") is True  # nosec B101
    assert calls["n"] == 1  # nosec B101

    cache: dict = {}
    assert main._tenant_path_allowed(ctx, "/repos/acme/x/memory", agent_cache=cache) is True  # nosec B101
    assert calls["n"] == 2  # nosec B101
    assert cache["agents"][0]["id"] == "a1"  # nosec B101
    assert main._tenant_path_allowed(ctx, "/repos/acme/x/memory", agent_cache=cache) is True  # nosec B101
    assert calls["n"] == 2  # nosec B101


def test_diff_risk_and_numbered_rendering_are_cached():
    df = parse_unified_diff(DIFF).files[0]
    assert df._risk_score is None and df._noisy is None and df._numbered is None  # nosec B101

    first_score = file_risk_score(df)
    assert file_risk_score(df) == first_score  # nosec B101
    assert df._risk_score == first_score and df._noisy is False  # nosec B101

    first_render = df.render_numbered()
    assert df.render_numbered() is first_render  # nosec B101
    assert df._numbered is first_render  # nosec B101


def test_fetch_linked_issues_runs_concurrently_and_preserves_order():
    active = 0
    peak = 0

    class _Resp:
        def __init__(self, number: int) -> None:
            self.status_code = 200
            self._number = number

        def json(self) -> dict:
            return {"number": self._number}

    class _Client:
        async def get(self, url: str, headers=None):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return _Resp(int(url.rsplit("/", 1)[1]))

    out, missing = asyncio.run(publisher._fetch_linked_issues(_Client(), "acme/x", [3, 1, 2], "tok"))
    assert [item["number"] for item in out] == [3, 1, 2]  # nosec B101
    assert missing == []  # nosec B101
    assert peak > 1  # nosec B101


def test_fact_check_batches_run_concurrently():
    findings = [
        {
            "file": "src/app.py", "start_line": 2, "end_line": 2, "side": "RIGHT",
            "severity": "major", "category": "bug", "title": f"Finding {i}",
            "body": "claim", "confidence": 0.9,
        }
        for i in range(11)
    ]
    active = 0
    peak = 0

    async def llm(messages):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return json.dumps({
            "verdicts": [{"id": i, "verdict": "CONFIRMED", "reason": "ok"} for i in range(10)]
        })

    stats: dict[str, int] = {}
    out = asyncio.run(factcheck.fact_check_findings(
        findings, parse_unified_diff(DIFF), llm=llm, extract_json=extract_json, stats=stats,
    ))
    assert len(out) == 11  # nosec B101
    assert stats["fact_checked"] == 11  # nosec B101
    assert peak > 1  # nosec B101
