"""Workflow Taskmaster / collector / gate / verification behaviour.

Standalone-module tests: taskmaster, collector, gate and verification must
import without any sibling workflow package modules. No real waiting
anywhere — the collector tests inject a fake clock/sleep.
"""

import asyncio
import hashlib
import inspect
import math
import os
import subprocess  # nosec B404 - standalone-import subprocess test below
import sys
from pathlib import Path

import pytest

from workflow import collector, gate, taskmaster, verification


# ---------------------------------------------------------------------------
# Taskmaster
# ---------------------------------------------------------------------------

def _tm():
    return taskmaster.TaskMaster(taskmaster.InMemoryBackend())


def test_ensure_task_is_idempotent_and_deterministic():
    tm = _tm()
    rec, created = tm.ensure_task("owner/repo", 7, "abc123", manifest_hash="m1")
    again, created2 = tm.ensure_task("owner/repo", 7, "abc123", manifest_hash="mOTHER")
    assert created is True and created2 is False  # nosec B101
    assert again.task_id == rec.task_id == "wf:owner/repo:7:abc123"  # nosec B101
    assert again.version == rec.version == 1  # nosec B101
    assert again.stage == taskmaster.Stage.NEW  # nosec B101
    assert again.manifest_hash == "m1"  # replay returns existing unchanged  # nosec B101
    assert again.generation == 1  # nosec B101
    assert len(again.eval_id) == 16  # nosec B101


def test_eval_id_matches_store_algorithm():
    store = pytest.importorskip("store")
    tm = _tm()
    rec, _ = tm.ensure_task("Owner/Repo", 3, "ABC")
    assert rec.eval_id == store.eval_id("Owner/Repo", 3, "ABC")  # nosec B101
    # Independently: sha256("owner/repo|3|abc")[:16]
    expect = hashlib.sha256(b"owner/repo|3|abc").hexdigest()[:16]
    assert rec.eval_id == expect  # nosec B101


def test_valid_transition_chain_and_skip():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1")
    rec = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=1, reason="snap")
    assert rec.stage == taskmaster.Stage.SNAPSHOTTING and rec.version == 2  # nosec B101
    # Skipping BUILDING_CONTEXT/ANALYZING_IMPACT is allowed.
    rec = tm.transition(rec.task_id, "REVIEWING", expected_version=2)
    assert rec.stage == taskmaster.Stage.REVIEWING and rec.version == 3  # nosec B101
    assert [h["to"] for h in rec.history] == ["NEW", "SNAPSHOTTING", "REVIEWING"]  # nosec B101
    assert rec.history[1]["reason"] == "snap"  # nosec B101


def test_invalid_transition_returns_conflict():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1")
    out = tm.transition(rec.task_id, taskmaster.Stage.MERGE_READY, expected_version=1)
    assert isinstance(out, dict) and out["conflict"] == "invalid_transition"  # nosec B101
    assert tm.get_task(rec.task_id).stage == taskmaster.Stage.NEW  # unchanged  # nosec B101


def test_superseded_is_terminal():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1")
    rec = tm.transition(rec.task_id, taskmaster.Stage.SUPERSEDED, expected_version=1)
    assert rec.stage == taskmaster.Stage.SUPERSEDED  # nosec B101
    out = tm.transition(rec.task_id, taskmaster.Stage.NEW, expected_version=rec.version)
    assert isinstance(out, dict) and out["conflict"] == "invalid_transition"  # nosec B101


def test_version_conflict():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1")
    out = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=99)
    assert isinstance(out, dict) and out["conflict"] == "version_conflict"  # nosec B101
    assert out["current_version"] == 1  # nosec B101


def test_lease_fencing():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1")
    token = tm.acquire_lease(rec.task_id, "worker-a")
    assert isinstance(token, str) and len(token) == 32  # nosec B101
    held = tm.get_task(rec.task_id)
    assert held.lease_owner == "worker-a" and held.version == 2  # nosec B101
    # Second acquire while held -> conflict dict.
    second = tm.acquire_lease(rec.task_id, "worker-b")
    assert isinstance(second, dict) and second["conflict"] == "lease_conflict"  # nosec B101
    # Transition without/with wrong token -> fenced.
    out = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=2)
    assert out["conflict"] == "lease_conflict"  # nosec B101
    out = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=2, lease_token="bogus")  # nosec B106
    assert out["conflict"] == "lease_conflict"  # nosec B101
    # Correct token works.
    rec = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=2, lease_token=token)
    assert rec.stage == taskmaster.Stage.SNAPSHOTTING  # nosec B101
    # Wrong-token release fails; right-token release succeeds.
    assert tm.release_lease(rec.task_id, "bogus") is False  # nosec B101
    assert tm.release_lease(rec.task_id, token) is True  # nosec B101
    assert tm.get_task(rec.task_id).lease_token is None  # nosec B101


def test_supersede_on_new_head_bumps_generation():
    tm = _tm()
    old, _ = tm.ensure_task("o/r", 1, "h1")
    old = tm.transition(old.task_id, taskmaster.Stage.REVIEWING, expected_version=1)
    sup = tm.supersede_on_new_head("o/r", 1, "h2")
    assert sup is not None  # nosec B101
    assert sup.task_id == old.task_id  # nosec B101
    assert sup.stage == taskmaster.Stage.SUPERSEDED  # nosec B101
    new_id = taskmaster.TaskMaster.task_id_for("o/r", 1, "h2")
    assert sup.superseded_by == new_id  # nosec B101
    new = tm.get_task(new_id)
    assert new.stage == taskmaster.Stage.NEW  # nosec B101
    assert new.generation == old.generation + 1  # nosec B101
    # Superseded task is no longer pending; the new one is.
    pending_ids = {t.task_id for t in tm.pending_tasks()}
    assert old.task_id not in pending_ids and new_id in pending_ids  # nosec B101
    # Same head again: no predecessor to supersede.
    assert tm.supersede_on_new_head("o/r", 1, "h2") is None  # nosec B101


def test_claim_delivery_dedupes():
    tm = _tm()
    assert tm.claim_delivery("d-1") is True  # nosec B101
    assert tm.claim_delivery("d-1") is False  # nosec B101
    assert tm.claim_delivery("d-2") is True  # nosec B101


def test_budget_table_mandatory_gates_always_on():
    modes = list(taskmaster.BudgetMode)
    risks = ["low", "normal", "high", "critical"]
    for mode in modes:
        for risk in risks:
            cfg = taskmaster.budget_for(mode, risk)
            assert cfg.mandatory_gates_enforced is True  # nosec B101
    # Monotonic spend: ultra > precise > balanced > budget (at normal risk).
    sizes = [taskmaster.budget_for(m, "normal").max_agent_tasks for m in modes]
    assert sizes == sorted(sizes) and sizes[-1] > sizes[0]  # nosec B101
    diffs = [taskmaster.budget_for(m, "normal").diff_char_budget for m in modes]
    assert diffs == sorted(diffs) and diffs[-1] > diffs[0]  # nosec B101
    # Sandbox disallowed only for BUDGET + low.
    assert taskmaster.budget_for("BUDGET", "low").sandbox_allowed is False  # nosec B101
    assert taskmaster.budget_for("BUDGET", "normal").sandbox_allowed is True  # nosec B101
    assert taskmaster.budget_for("ULTRA", "low").sandbox_allowed is True  # nosec B101
    # High/critical risk always full verification, even on BUDGET.
    assert taskmaster.budget_for("BUDGET", "critical").verification_level == "full"  # nosec B101


def test_remaining_budget_honest_arithmetic():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 1, "h1", budget_mode="BALANCED")
    budget = taskmaster.budget_for("BALANCED", "normal")
    rem = taskmaster.remaining_budget(rec, {"agent_tasks": 1, "diff_chars": 10_000}, budget)
    assert rem["remaining_agent_tasks"] == budget.max_agent_tasks - 1  # nosec B101
    assert rem["remaining_diff_chars"] == budget.diff_char_budget - 10_000  # nosec B101
    assert rem["exhausted"] is False  # nosec B101
    over = taskmaster.remaining_budget(rec, {"agent_tasks": 99, "diff_chars": 0}, budget)
    assert over["remaining_agent_tasks"] == budget.max_agent_tasks - 99  # negative, honest  # nosec B101
    assert over["exhausted"] is True  # nosec B101
    assert over["mandatory_gates_enforced"] is True  # nosec B101


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------

CODERABBIT_REVIEW = {
    "id": 111,
    "user": {"login": "coderabbitai[bot]"},
    "body": "Potential  issue:\nthis can deadlock.",
    "html_url": "https://github.com/o/r/pull/1#pullrequestreview-111",
    "state": "COMMENTED",
    "commit_id": "head1",
}
CODEANT_COMMENT = {
    "id": 222,
    "pull_request_review_id": 99,
    "user": {"login": "codeant-ai[bot]"},
    "body": "auth check missing",
    "path": "src/auth.py",
    "line": 42,
    "start_line": 40,
    "html_url": "https://github.com/o/r/pull/1#discussion_r222",
    "commit_id": "head1",
    "severity": "major",
}
OWN_REVIEW = {
    "id": 333,
    "user": {"login": "pra-agent[bot]"},
    "body": "our own review",
    "html_url": "https://github.com/o/r/pull/1#pullrequestreview-333",
    "commit_id": "head1",
}


def test_window_table_exact():
    expected = {"low": (90, 45, 300), "normal": (90, 45, 300), "high": (90, 45, 900), "critical": (90, 45, 900)}
    for risk, (init, quiet, mx) in expected.items():
        w = collector.window_for_risk(risk)
        assert (w.risk, w.initial_wait_s, w.quiet_period_s, w.max_wait_s) == (risk, init, quiet, mx)  # nosec B101
        assert w.absolute_max_s == 1200 == collector.ABSOLUTE_MAX_WAIT_S  # nosec B101
    assert collector.window_for_risk("bogus").risk == "normal"  # nosec B101


def test_sanitize_external_text():
    assert collector.sanitize_external_text("  a\n\n b\t c ") == "a b c"  # nosec B101
    assert collector.sanitize_external_text(None) is None  # nosec B101
    assert len(collector.sanitize_external_text("x " * 3000)) == 2000  # nosec B101


def test_detect_provider():
    assert collector.detect_provider("coderabbitai[bot]") == "coderabbit"  # nosec B101
    assert collector.detect_provider("codeant-ai[bot]") == "codeant"  # nosec B101
    assert collector.detect_provider("Copilot[bot]") == "github_copilot"  # nosec B101
    assert collector.detect_provider("sourcery-ai[bot]") == "sourcery"  # nosec B101
    assert collector.detect_provider("qodo-ci[bot]") == "qodo"  # nosec B101
    assert collector.detect_provider("entelligence[bot]") == "entelligence"  # nosec B101
    assert collector.detect_provider("random-bot[bot]") == "generic_bot"  # nosec B101
    assert collector.detect_provider("alice") == "human"  # nosec B101
    assert collector.detect_provider("") == "human"  # nosec B101


def test_normalize_coderabbit_review():
    f = collector.normalize_review(CODERABBIT_REVIEW)
    assert f.provider == "coderabbit"  # nosec B101
    assert f.external_review_id == 111  # nosec B101
    assert f.observed_head_sha == "head1"  # nosec B101
    assert f.source_url.endswith("#pullrequestreview-111")  # nosec B101
    assert f.untrusted is True and f.validation_status == "UNVERIFIED"  # nosec B101
    assert f.evidence == ["Potential issue: this can deadlock."]  # nosec B101


def test_normalize_codeant_comment():
    f = collector.normalize_review(CODEANT_COMMENT)
    assert f.provider == "codeant"  # nosec B101
    assert f.external_comment_id == 222  # nosec B101
    assert f.external_review_id == 99  # nosec B101
    assert f.file == "src/auth.py"  # nosec B101
    assert f.line_range == {"start": 40, "end": 42}  # nosec B101
    assert f.severity == "major"  # nosec B101


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    async def sleep(self, seconds):
        self.t += seconds


class SeqFetcher:
    """Returns queued responses; the last one repeats forever."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    async def __call__(self):
        self.calls += 1
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


def _collect(fetcher, clock, **kw):
    kw.setdefault("risk", "low")
    return asyncio.run(
        collector.collect(fetcher, now=clock.now, sleep=clock.sleep, poll_interval_s=10, **kw)
    )


def test_collect_quiet_finish_excludes_own_reviews():
    clock = FakeClock()
    fetcher = SeqFetcher([
        ([CODERABBIT_REVIEW, OWN_REVIEW], {"coderabbit": "IN_PROGRESS"}),
        ([], {"coderabbit": "IN_PROGRESS"}),
    ])
    result = _collect(fetcher, clock, own_logins={"pra-agent[bot]"})
    assert result.decided_by == "quiet"  # nosec B101
    assert [f.provider for f in result.findings] == ["coderabbit"]  # own bot excluded  # nosec B101
    assert result.complete is False  # coderabbit never went terminal  # nosec B101
    assert result.incomplete_sources == ["coderabbit"]  # nosec B101


def test_collect_all_terminal_and_dedupes_repeated_findings():
    clock = FakeClock()
    fetcher = SeqFetcher([([CODERABBIT_REVIEW], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock)
    assert result.decided_by == "all_terminal"  # nosec B101
    assert result.complete is True  # nosec B101
    assert result.incomplete_sources == []  # nosec B101
    assert len(result.findings) == 1  # same raw review polled repeatedly -> deduped  # nosec B101


def test_collect_timeout_marks_expected_timed_out():
    clock = FakeClock()
    counter = {"n": 0}

    async def fetcher():
        counter["n"] += 1
        raw = dict(CODERABBIT_REVIEW)
        raw["id"] = 1000 + counter["n"]
        raw["body"] = f"finding {counter['n']}"  # always new: quiet never fires
        return [raw], {"coderabbit": "EXPECTED"}

    result = _collect(fetcher, clock)
    assert result.decided_by == "timeout"  # nosec B101
    assert result.providers["coderabbit"] == collector.ProviderState.TIMED_OUT  # nosec B101
    assert result.complete is False  # nosec B101
    assert result.incomplete_sources == ["coderabbit"]  # nosec B101
    assert len(result.findings) >= 3  # nosec B101


def test_collect_no_providers():
    clock = FakeClock()
    fetcher = SeqFetcher([([], None)])
    result = _collect(fetcher, clock)
    assert result.decided_by == "no_providers"  # nosec B101
    assert result.findings == []  # nosec B101
    # Nothing configured/observed is not a completed collection.
    assert result.complete is False  # nosec B101


def test_collect_stale_head_flagged_and_needs_revalidation():
    clock = FakeClock()
    critical = dict(CODERABBIT_REVIEW, commit_id="oldhead", severity="critical")
    fetcher = SeqFetcher([([critical], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock, current_head="newhead")
    assert len(result.findings) == 1  # nosec B101
    assert any(e.startswith("stale:") for e in result.findings[0].evidence)  # nosec B101
    assert result.needs_revalidation is True  # nosec B101


def test_late_blocking_finding_needs_revalidation():
    blocking = collector.ExternalFinding(provider="coderabbit", severity="high")
    label, needs = collector.classify_late_finding(blocking, "newhead")
    assert label == "LATE" and needs is True  # nosec B101
    minor = collector.ExternalFinding(provider="coderabbit", severity="minor")
    assert collector.classify_late_finding(minor, "newhead") == ("LATE", False)  # nosec B101


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

def test_gate_signature_has_no_score():
    params = inspect.signature(gate.evaluate_gate).parameters
    assert "score" not in params  # nosec B101


def test_gate_merge_ready_when_clean():
    d = gate.evaluate_gate(head_sha="a", current_head_sha="a", verification_level="full")
    assert d.status == gate.GateStatus.MERGE_READY  # nosec B101
    assert d.blockers == [] and d.policy_version == "gate-v1"  # nosec B101
    # Defaults alone can never be MERGE_READY (verification unknown fails closed).
    assert gate.evaluate_gate(head_sha="a", current_head_sha="a").status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101


def test_gate_stale_beats_everything():
    d = gate.evaluate_gate(
        head_sha="a", current_head_sha="b", failing_checks=["ci"], pending_checks=["x"],
    )
    assert d.status == gate.GateStatus.STALE  # nosec B101
    assert any(b.code == "stale_head" for b in d.blockers)  # nosec B101


def test_gate_blocked_beats_pending_ci():
    assert gate.evaluate_gate(head_sha="a", failing_checks=["ci"]).status == gate.GateStatus.BLOCKED  # nosec B101
    assert gate.evaluate_gate(head_sha="a", has_conflicts=True).status == gate.GateStatus.BLOCKED  # nosec B101
    assert gate.evaluate_gate(head_sha="a", changes_requested=1).status == gate.GateStatus.BLOCKED  # nosec B101
    d = gate.evaluate_gate(head_sha="a", open_blockers=[{"severity": "critical", "name": "rce"}])
    assert d.status == gate.GateStatus.BLOCKED  # nosec B101
    d = gate.evaluate_gate(head_sha="a", failing_checks=["ci"], pending_checks=["lint"])
    assert d.status == gate.GateStatus.BLOCKED  # hard blocker beats waiting  # nosec B101
    assert gate.evaluate_gate(head_sha="a", unknown_confidence_blockers=1).status == gate.GateStatus.BLOCKED  # nosec B101


def test_gate_waiting_for_ci():
    d = gate.evaluate_gate(head_sha="a", pending_checks=["ci"])
    assert d.status == gate.GateStatus.WAITING_FOR_CI  # nosec B101


def test_gate_waiting_for_review():
    assert gate.evaluate_gate(head_sha="a", collection_complete=False).status == gate.GateStatus.WAITING_FOR_REVIEW  # nosec B101
    d = gate.evaluate_gate(head_sha="a", approvals_on_head=1, required_approvals=2)
    assert d.status == gate.GateStatus.WAITING_FOR_REVIEW  # nosec B101
    d = gate.evaluate_gate(head_sha="a", unresolved_threads=2, required_threads_resolved=True)
    assert d.status == gate.GateStatus.WAITING_FOR_REVIEW  # nosec B101


def test_gate_incomplete_is_never_ready():
    d = gate.evaluate_gate(head_sha="a", incomplete_signals=["sbom"])
    assert d.status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101
    assert "sbom" in d.incomplete  # nosec B101
    assert gate.evaluate_gate(head_sha="a", manifest_complete=False).status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101
    assert gate.evaluate_gate(head_sha="a", verification_level="none").status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101
    assert gate.evaluate_gate(head_sha="a", verification_evidence_ok=False).status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101


def test_gate_safety_requires_human_unless_hard_blocked():
    assert gate.evaluate_gate(head_sha="a", safety_flagged=True, verification_level="full").status == gate.GateStatus.HUMAN_APPROVAL_REQUIRED  # nosec B101
    d = gate.evaluate_gate(head_sha="a", safety_flagged=True, safety_approved=True, verification_level="full")
    assert d.status == gate.GateStatus.MERGE_READY  # nosec B101
    assert d.warnings  # approved-but-flagged is surfaced  # nosec B101
    # Hard blockers still beat the human-approval state.
    d = gate.evaluate_gate(head_sha="a", safety_flagged=True, failing_checks=["ci"])
    assert d.status == gate.GateStatus.BLOCKED  # nosec B101
    # Verification-incomplete outranks human-required in the precedence chain.
    d = gate.evaluate_gate(head_sha="a", safety_flagged=True, incomplete_signals=["x"])
    assert d.status == gate.GateStatus.VERIFICATION_INCOMPLETE  # nosec B101


def test_gate_soft_blockers_are_not_ready():
    assert gate.evaluate_gate(head_sha="a", open_blockers=["fix typo"], verification_level="full").status == gate.GateStatus.NOT_READY  # nosec B101
    assert gate.evaluate_gate(head_sha="a", unresolved_threads=1, verification_level="full").status == gate.GateStatus.NOT_READY  # nosec B101


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------

def test_plan_categories_for_auth_db_perf():
    plan = verification.plan_verification({"auth", "db_migration", "perf_sensitive"}, risk_band="normal")
    assert {"permissions", "migration", "benchmarks"} <= set(plan.required_categories)  # nosec B101
    assert plan.level == "targeted"  # nosec B101
    assert len(plan.commands) == len(plan.required_categories)  # nosec B101


def test_plan_logic_shared_api_race_flags():
    assert {"unit", "types"} <= set(verification.plan_verification({"logic"}, risk_band="low").required_categories)  # nosec B101
    assert "dependent" in verification.plan_verification({"shared_utilities"}, risk_band="low").required_categories  # nosec B101
    assert "contract" in verification.plan_verification({"public_api"}, risk_band="low").required_categories  # nosec B101
    assert "race" in verification.plan_verification({"race_condition"}, risk_band="low").required_categories  # nosec B101
    assert "security" in verification.plan_verification({"dependency_update"}, risk_band="low").required_categories  # nosec B101


def test_plan_escalates_full_for_high_risk():
    plan = verification.plan_verification({"logic"}, risk_band="high", budget_verification_level="targeted")
    assert plan.level == "full"  # nosec B101
    plan = verification.plan_verification({"logic"}, risk_band="critical")
    assert plan.level == "full"  # nosec B101
    plan = verification.plan_verification(set(), risk_band="low")
    assert plan.required_categories == ["unit"]  # baseline when no flags  # nosec B101


def test_classify_flaky_deterministic_and_other_outcomes():
    V = verification.TestOutcomeClass
    flaky = [{"outcome": "passed"}, {"outcome": "failed"}]
    assert verification.classify_test_outcome(flaky) == V.LIKELY_FLAKY  # nosec B101
    assert verification.classify_test_outcome([{"outcome": "failed"}] * 2) == V.DETERMINISTIC_FAILURE  # nosec B101
    assert verification.classify_test_outcome([{"outcome": "passed"}]) == V.PASSED  # nosec B101
    infra = [{"outcome": "failed", "infra": True}, {"outcome": "passed"}]
    assert verification.classify_test_outcome(infra) == V.INFRA_FAILURE  # nosec B101
    assert verification.classify_test_outcome([{"outcome": "timeout"}]) == V.TIMED_OUT  # nosec B101
    assert verification.classify_test_outcome([]) == V.NOT_EXECUTED  # nosec B101
    assert verification.classify_test_outcome([{"outcome": "mystery"}]) == V.UNKNOWN  # nosec B101
    assert verification.classify_test_outcome([{"exit_code": 1}, {"exit_code": 0}]) == V.LIKELY_FLAKY  # nosec B101


def test_perf_regressed_and_improved():
    base = [100.0, 102.0, 98.0, 101.0, 99.0]
    slow = [150.0, 152.0, 148.0, 151.0, 149.0]
    fast = [50.0, 52.0, 48.0, 51.0, 49.0]
    reg = verification.compare_perf(base, slow)
    assert reg.verdict == "regressed" and reg.deltas["median_pct"] > 10.0  # nosec B101
    imp = verification.compare_perf(base, fast)
    assert imp.verdict == "improved" and imp.deltas["median_pct"] < -10.0  # nosec B101
    assert imp.median_baseline == 100.0 and imp.sample_counts == {"baseline": 5, "candidate": 5}  # nosec B101
    # Same comparison via PerfSamples objects (each carries only its own side).
    via_samples = verification.compare_perf(
        verification.PerfSamples(baseline_ms=base),
        verification.PerfSamples(candidate_ms=slow),
    )
    assert via_samples.verdict == "regressed"  # nosec B101


def test_perf_not_measured_and_inconclusive_cases():
    assert verification.compare_perf([], []).verdict == "not_measured"  # nosec B101
    assert verification.compare_perf([100.0], [100.0, 101.0, 102.0]).verdict == "inconclusive"  # nosec B101
    # Within threshold band: no claim either way.
    near = [104.0, 105.0, 106.0, 105.0, 104.0]
    assert verification.compare_perf([100.0, 101.0, 99.0, 100.0, 101.0], near).verdict == "inconclusive"  # nosec B101
    # High-variance candidate: IQR/median > 0.5 -> inconclusive.
    wild = [50.0, 100.0, 150.0, 200.0, 1000.0]
    tight = [100.0, 101.0, 99.0, 100.0, 101.0]
    assert verification.compare_perf(tight, wild).verdict == "inconclusive"  # nosec B101
    # Warmup dropping can shrink a side below the minimum sample count.
    dropped = verification.compare_perf(tight, tight, warmup_dropped=4)
    assert dropped.verdict == "inconclusive" and dropped.sample_counts == {"baseline": 1, "candidate": 1}  # nosec B101


def test_supersede_out_of_order_redelivery_does_not_corrupt_current_head():
    # ensure_task alone returns the SUPERSEDED base record for an old head
    # and must not move the wfhead pointer off the current head2 task.
    tm = taskmaster.TaskMaster(taskmaster.InMemoryBackend())
    tm.supersede_on_new_head("o/r", 7, "head1")
    tm.supersede_on_new_head("o/r", 7, "head2")
    current = tm.ensure_task("o/r", 7, "head2")[0]
    assert current.stage is taskmaster.Stage.NEW  # nosec B101
    stale = tm.ensure_task("o/r", 7, "head1")[0]
    assert stale.stage is taskmaster.Stage.SUPERSEDED  # nosec B101
    assert tm.ensure_task("o/r", 7, "head2")[0].stage is taskmaster.Stage.NEW  # nosec B101
    pointer = tm.backend.get("wfhead:o/r:7")
    assert pointer is not None and "head2" in pointer  # nosec B101


# ---------------------------------------------------------------------------
# CodeRabbit follow-ups: gate allowlist, repo casing, storage refusal,
# A->B->A replacement, pointer recovery, standalone import, verification.
# ---------------------------------------------------------------------------

def test_gate_verification_level_allowlist():
    for bad in ("unknown", "", "garbage", "FULLY"):
        d = gate.evaluate_gate(head_sha="a", verification_level=bad)
        assert d.status == gate.GateStatus.VERIFICATION_INCOMPLETE, bad  # nosec B101
        assert any(b.code == "verification_unknown" for b in d.blockers), bad  # nosec B101
    for good in ("full", "targeted", "FULL", " Targeted "):
        d = gate.evaluate_gate(head_sha="a", verification_level=good)
        assert d.status == gate.GateStatus.MERGE_READY, good  # nosec B101


def test_taskmaster_repo_case_normalized():
    tm = _tm()
    rec, created = tm.ensure_task("Owner/Repo", 7, "head1")
    assert created is True  # nosec B101
    assert rec.task_id == "wf:owner/repo:7:head1"  # nosec B101
    again, created2 = tm.ensure_task("owner/repo", 7, "head1")
    assert created2 is False and again.task_id == rec.task_id  # nosec B101
    assert taskmaster.TaskMaster.task_id_for("OWNER/REPO", 7, "head1") == rec.task_id  # nosec B101
    assert tm.backend.get("wfhead:owner/repo:7") is not None  # nosec B101
    assert tm.current_task("OWNER/Repo", 7).task_id == rec.task_id  # nosec B101


class _RefusingBackend(taskmaster.InMemoryBackend):
    def set(self, key, value):
        return False


def test_taskmaster_backend_refusal_honored():
    tm = taskmaster.TaskMaster(_RefusingBackend())
    rec, _created = tm.ensure_task("o/r", 1, "h1")  # nx_set path still works
    assert tm.acquire_lease(rec.task_id, "worker") is None  # nosec B101
    out = tm.transition(rec.task_id, taskmaster.Stage.SNAPSHOTTING, expected_version=1)
    assert isinstance(out, dict) and out["conflict"] == "storage_error"  # nosec B101
    stored = tm.get_task(rec.task_id)
    assert stored.stage == taskmaster.Stage.NEW and stored.version == 1  # nosec B101


def test_supersede_passes_manifest_hash_and_aba_mints_replacement():
    tm = _tm()
    tm.supersede_on_new_head("o/r", 9, "headA", manifest_hash="mh-a")
    tm.supersede_on_new_head("o/r", 9, "headB", manifest_hash="mh-b")
    head_b = tm.current_task("o/r", 9)
    assert head_b.head_sha == "headB" and head_b.manifest_hash == "mh-b"  # nosec B101
    # Return to headA: base record is SUPERSEDED, so a #gen replacement is minted.
    sup = tm.supersede_on_new_head("o/r", 9, "headA", manifest_hash="mh-a2")
    assert sup is not None and sup.task_id == head_b.task_id  # nosec B101
    assert sup.stage == taskmaster.Stage.SUPERSEDED  # nosec B101
    replacement = tm.current_task("o/r", 9)
    base_id = taskmaster.TaskMaster.task_id_for("o/r", 9, "headA")
    assert replacement.task_id == f"{base_id}#gen3"  # nosec B101
    assert replacement.stage == taskmaster.Stage.NEW  # nosec B101
    assert replacement.generation == 3  # nosec B101
    assert replacement.head_sha == "headA"  # nosec B101
    assert sup.superseded_by == replacement.task_id  # nosec B101


def test_pointer_recovery_on_ensure_retry():
    tm = _tm()
    rec, _ = tm.ensure_task("o/r", 5, "h1")
    # Simulate a crash after task creation but before the pointer write.
    tm.backend._data.pop("wfhead:o/r:5", None)
    assert tm.current_task("o/r", 5) is None  # nosec B101
    again, created = tm.ensure_task("o/r", 5, "h1")
    assert created is False and again.task_id == rec.task_id  # nosec B101
    assert tm.current_task("o/r", 5).task_id == rec.task_id  # nosec B101
    # Pointer naming a missing record is also repaired (>= generation).
    tm.backend.set("wfhead:o/r:5", '{"task_id": "wf:o/r:5:missing", "head_sha": "h1", "generation": 1}')
    tm.ensure_task("o/r", 5, "h1")
    assert tm.current_task("o/r", 5).task_id == rec.task_id  # nosec B101


def test_standalone_import_isolation_subprocess(tmp_path):
    wf_dir = Path(__file__).resolve().parent.parent / "workflow"
    code = (
        "import importlib.util, sys\n"
        "def load(name, path):\n"
        "    spec = importlib.util.spec_from_file_location(name, path)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    sys.modules[name] = mod\n"
        "    spec.loader.exec_module(mod)\n"
        "    return mod\n"
        "tm = load('wf_taskmaster_iso', sys.argv[1])\n"
        "gate = load('wf_gate_iso', sys.argv[2])\n"
        "ver = load('wf_verification_iso', sys.argv[3])\n"
        "assert hasattr(tm, 'TaskMaster') and hasattr(gate, 'evaluate_gate')\n"
        "assert hasattr(ver, 'compare_perf')\n"
        "print('ok')\n"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    out = subprocess.run(  # nosec B603 - sys.executable with fixed -c snippet in a temp cwd
        [sys.executable, "-c", code,
         str(wf_dir / "taskmaster.py"), str(wf_dir / "gate.py"), str(wf_dir / "verification.py")],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr  # nosec B101
    assert "ok" in out.stdout  # nosec B101


def test_classify_unknown_never_discarded_before_pass():
    V = verification.TestOutcomeClass
    assert verification.classify_test_outcome(  # nosec B101
        [{"outcome": "passed"}, {"outcome": "mystery"}]) == V.UNKNOWN
    assert verification.classify_test_outcome(  # nosec B101
        [{"outcome": "passed"}, {"outcome": "passed"}, {}]) == V.UNKNOWN
    # All known runs failed: deterministic failure still wins over unknown.
    assert verification.classify_test_outcome(  # nosec B101
        [{"outcome": "failed"}, {"outcome": "mystery"}]) == V.DETERMINISTIC_FAILURE


def test_perf_nonfinite_samples_inconclusive():
    base = [100.0, 101.0, 99.0, 100.0, 101.0]
    for bad in ([math.inf] * 5, [float("nan")] * 5, [100.0, 101.0, 10 ** 309, 100.0, 101.0]):
        out = verification.compare_perf(base, bad)
        assert out.verdict == "inconclusive"  # nosec B101
        assert out.deltas == {}  # nosec B101
        assert "non-finite" in out.rationale  # nosec B101
