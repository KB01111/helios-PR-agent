"""Grounding + fact-check guards against false review claims, and informational CI checks.

The review cases mirror false comments seen on a real PR: a "scale is not
clamped" claim on code that calls ``.min(1.)``, and claims quoting code that
is not in the diff.
"""

from __future__ import annotations

import asyncio
import json

from merge import signals
from review import factcheck
from review.diff import parse_unified_diff
from review.pipeline import extract_json, verify_and_filter_findings
from workflow import collector

DIFF = """diff --git a/src/live.rs b/src/live.rs
--- a/src/live.rs
+++ b/src/live.rs
@@ -94,3 +94,4 @@ fn texture_size(w: f32, h: f32) -> (u32, u32) {
     let budget = MAX_PIXELS as f32;
-    let scale = (budget / (w * h)).sqrt();
+    let scale = (budget / (w * h)).sqrt().min(1.);
+    ((w * scale) as u32, (h * scale) as u32)
 }
"""


def _finding(**kw):
    base = {
        "file": "src/live.rs", "start_line": 95, "end_line": 95, "side": "RIGHT",
        "severity": "major", "category": "bug", "title": "Texture upscales small images",
        "body": "scale is not clamped so small wallpapers are upscaled", "confidence": 0.9,
        "failure_scenario": "a 100x100 image -> scale > 1 -> texture is upscaled",
    }
    base.update(kw)
    return base


def test_evidence_must_appear_in_the_diff():
    df = parse_unified_diff(DIFF).get_file("src/live.rs")
    assert factcheck.evidence_supported(df, "let scale = (budget / (w * h)).sqrt().min(1.);")
    assert factcheck.evidence_supported(df, "[R95] +    let scale = (budget / (w * h)).sqrt().min(1.);")
    # Invented code, too-short fragments and empty quotes are not grounding.
    assert not factcheck.evidence_supported(df, "let scale = budget.sqrt();")
    assert not factcheck.evidence_supported(df, "min(")
    assert not factcheck.evidence_supported(df, "")


def test_exact_short_lines_can_support_a_quote():
    diff = DIFF.replace("    let budget = MAX_PIXELS as f32;", " -123").replace(
        "+    ((w * scale) as u32, (h * scale) as u32)", "+b = 2",
    )
    df = parse_unified_diff(diff).get_file("src/live.rs")
    assert factcheck.evidence_supported(df, "-123\nb = 2\n}")
    assert not factcheck.evidence_supported(df, "-123\n}")
    assert not factcheck.evidence_supported(df, "b = 2\nlet scale = (budget / (w * h)).sqrt().min(1.);\nmin(")


def test_pass_c_grounds_llm_evidence_in_redacted_diff():
    parsed = parse_unified_diff(DIFF.replace(
        "+    let scale = (budget / (w * h)).sqrt().min(1.);",
        '+    password = "example_value"',
    ))
    kept = verify_and_filter_findings(
        [
            _finding(title="Redacted evidence", evidence='[R95] +    password = "[REDACTED]"'),
            _finding(title="Raw evidence", evidence='password = "example_value"'),
            _finding(title="Scanner evidence", source="tool", category="security", evidence='password = "example_value"'),
        ],
        parsed, require_evidence=True,
    )
    assert [f["title"] for f in kept] == ["Redacted evidence", "Scanner evidence"]


def test_pass_c_drops_findings_quoting_code_not_in_diff():
    parsed = parse_unified_diff(DIFF)
    stats: dict[str, int] = {}
    kept = verify_and_filter_findings(
        [
            _finding(evidence="let scale = (budget / (w * h)).sqrt();  // no clamp"),
            _finding(title="Grounded", evidence="let scale = (budget / (w * h)).sqrt().min(1.);"),
            _finding(title="Tool hit", source="tool", start_line=96, end_line=96, evidence="nonexistent code here"),
        ],
        parsed, profile="assertive", require_evidence=True, stats=stats,
    )
    assert [f["title"] for f in kept] == ["Grounded", "Tool hit"]
    assert stats["dropped_ungrounded"] == 1


def _run_fc(findings, verdicts, contents=None, raise_exc=False):
    seen: list[str] = []

    async def llm(messages):
        seen.append(messages[-1]["content"])
        if raise_exc:
            raise RuntimeError("provider down")
        return json.dumps({"verdicts": verdicts})

    stats: dict[str, int] = {}
    out = asyncio.run(factcheck.fact_check_findings(
        findings, parse_unified_diff(DIFF), llm=llm, extract_json=extract_json,
        file_contents=contents, stats=stats,
    ))
    return out, stats, seen


def test_fact_check_receives_the_full_accepted_failure_scenario():
    scenario = "Given " + "the previous retry failed and " * 30 + "the final lookup returns None."
    kept = verify_and_filter_findings(
        [_finding(failure_scenario=scenario)], parse_unified_diff(DIFF), profile="assertive",
    )
    assert 600 < len(kept[0]["failure_scenario"]) <= 1000
    _, _, seen = _run_fc(kept, [{"id": 0, "verdict": "REFUTED"}])
    assert f"claimed trigger: {scenario}\n" in seen[0]


def test_fact_check_keeps_only_confirmed_llm_findings():
    findings = [
        _finding(title="Unclamped scale"),
        _finding(title="Real bug"),
        _finding(title="Depends on GPUI internals"),
        _finding(title="Scanner", source="tool"),
    ]
    out, stats, seen = _run_fc(findings, [
        {"id": 0, "verdict": "REFUTED", "reason": "line 95 calls .min(1.)"},
        {"id": 1, "verdict": "CONFIRMED", "reason": "line 96 truncates"},
        {"id": 2, "verdict": "UNVERIFIABLE", "reason": "library behaviour not shown"},
    ], contents={"src/live.rs": "fn a() {}\nlet scale = x.min(1.);\n"})
    assert [f["title"] for f in out] == ["Real bug", "Scanner"]
    assert out[0]["fact_check"] == "line 96 truncates"
    assert stats["dropped_refuted"] == 1 and stats["dropped_unverifiable"] == 1
    # The verifier sees the real head file, not just the finding's description.
    assert "Full file at PR head" in seen[0] and "x.min(1.)" in seen[0]


def test_fact_check_missing_verdict_is_not_confirmation():
    out, stats, _ = _run_fc([_finding(title="A"), _finding(title="B")],
                            [{"id": 0, "verdict": "CONFIRMED", "reason": "ok"}])
    assert [f["title"] for f in out] == ["A"]
    assert stats["dropped_unverifiable"] == 1


def test_fact_check_fails_open_when_verifier_is_down():
    out, stats, _ = _run_fc([_finding()], [], raise_exc=True)
    assert len(out) == 1 and stats["fact_check_errors"] == 1


def test_fact_check_outage_only_keeps_serious_findings():
    out, stats, _ = _run_fc(
        [_finding(title="Crash", severity="critical"), _finding(title="Nit", severity="minor")],
        [], raise_exc=True,
    )
    assert [f["title"] for f in out] == ["Crash"]
    assert stats["dropped_unverified_on_error"] == 1


def test_fact_check_downgrades_overstated_severity_but_never_upgrades():
    out, stats, seen = _run_fc(
        [_finding(title="Stale UI after refresh", severity="major", category="perf"),
         _finding(title="Truncation", severity="minor")],
        [{"id": 0, "verdict": "CONFIRMED", "severity": "minor", "reason": "only wasted I/O, UI uses latest"},
         {"id": 1, "verdict": "CONFIRMED", "severity": "critical", "reason": "real"}],
    )
    assert [f["severity"] for f in out] == ["minor", "minor"]
    assert stats["downgraded"] == 1
    # The verifier sees the claimed trigger, so it can test reachability.
    assert "claimed trigger: a 100x100 image" in seen[0]


def test_qlty_usage_status_is_not_pending_ci():
    failing, pending = signals._classify_checks(
        [{"name": "qlty check", "status": "completed", "conclusion": "success"}],
        [
            {"context": "qlty usage", "state": "pending"},
            {"context": "ci/build", "state": "pending"},
        ],
    )
    assert failing == []
    assert [p["name"] for p in pending] == ["ci/build"]
    assert signals.is_informational_check("Qlty Usage")
    assert signals.is_informational_check("qlty/usage")
    assert not signals.is_informational_check("qlty check")


def test_informational_checks_are_configurable(monkeypatch):
    monkeypatch.setenv("MERGE_INFORMATIONAL_CHECKS", " , Vendor  QUOTA, other, ")
    _, pending = signals._classify_checks(
        [{"name": " vendor\tquota ", "status": "in_progress"}], [],
    )
    assert pending == []
    assert not signals.is_informational_check("  ")


def test_informational_checks_do_not_count_as_passed(monkeypatch):
    monkeypatch.setenv("MERGE_INFORMATIONAL_CHECKS", "Vendor quota")
    runs = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in ("qlty usage", "vendor  quota", "ci/build")
    ]
    statuses = [
        {"context": context, "state": "success"}
        for context in ("qlty usage", "Vendor\tQuota", "ci/test", "CI/test")
    ]
    assert signals._count_passed_checks(runs, statuses) == 2


def test_collector_resolves_qlty_usage_status():
    f = collector._normalize_commit_status({"context": "qlty usage", "state": "pending", "id": 7})
    assert f.resolution_state == "RESOLVED"


def test_left_side_findings_are_judged_against_the_diff_not_head_file():
    df = parse_unified_diff(DIFF).get_file("src/live.rs")
    left = factcheck._code_context({"side": "LEFT", "start_line": 96, "end_line": 96}, df, "fn a() {}\n")
    right = factcheck._code_context({"side": "RIGHT", "start_line": 96, "end_line": 96}, df, "fn a() {}\n")
    assert "Diff hunks only" in left and "Full file at PR head" in right


def test_fetch_head_files_runs_in_parallel_and_respects_deadline():
    import time

    class Resp:
        def __init__(self, code, text=""):
            self.status_code, self.text = code, text

    class Client:
        async def get(self, url, **kw):
            if "slow" in url:
                await asyncio.sleep(5)
            await asyncio.sleep(0.2)
            return Resp(200, "code here")

    t0 = time.monotonic()
    out = asyncio.run(factcheck.fetch_head_files(
        Client(), "o/r", ["a.py", "b.py", "c.py", "d.py", "slow.py"], "sha", "tok", timeout_s=1.0,
    ))
    assert set(out) == {"a.py", "b.py", "c.py", "d.py"}
    assert time.monotonic() - t0 < 2.5


def test_quota_exhausted_check_run_is_not_a_failing_ci():
    quota = {
        "name": "qlty check", "status": "completed", "conclusion": "failure",
        "output": {"title": "Qlty did not run", "summary": "Qlty did not run because you are out of minutes."},
    }
    real = {
        "name": "ci/build", "status": "completed", "conclusion": "failure",
        "output": {"title": "Build failed", "summary": "2 tests failed"},
    }
    failing, pending = signals._classify_checks([quota, real], [])
    assert [f["name"] for f in failing] == ["ci/build"]
    assert pending == []
