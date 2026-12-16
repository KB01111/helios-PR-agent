"""Workflow specialists / repair loop / reviewer memory / evalbench.

Standalone-module tests: all four modules must import without store/redis
or LLM calls. Expected/found data is supplied by the tests themselves --
no bench results are fabricated by the modules under test.
"""

import inspect

import pytest

from workflow import evalbench, repair, reviewer_memory, specialists


# ---------------------------------------------------------------------------
# specialists
# ---------------------------------------------------------------------------

def test_role_table_names_and_descriptions():
    assert list(specialists.ROLES) == [  # nosec B101
        "review_aggregator",
        "finding_validator",
        "risk_and_task_planner",
        "correctness_reviewer",
        "architecture_reviewer",
        "security_reviewer",
        "performance_reviewer",
        "test_and_regression_agent",
        "coding_agent",
        "independent_fix_verifier",
        "learning_agent",
    ]
    assert set(specialists.ROLE_DESCRIPTIONS) == set(specialists.ROLES)  # nosec B101
    assert all(desc.strip() for desc in specialists.ROLE_DESCRIPTIONS.values())  # nosec B101


def test_select_roles_always_planner_and_correctness_in_table_order():
    roles = specialists.select_roles(risk_band="low")
    assert roles == ["risk_and_task_planner", "correctness_reviewer"]  # nosec B101


def test_select_roles_external_conflicts_and_high_risk():
    roles = specialists.select_roles(
        risk_band="high", has_external_findings=True, has_conflicts=True
    )
    assert roles[:3] == ["review_aggregator", "finding_validator", "risk_and_task_planner"]  # nosec B101
    # high risk alone also activates the validator
    assert "finding_validator" in specialists.select_roles(risk_band="critical")  # nosec B101
    assert "finding_validator" in specialists.select_roles(  # nosec B101
        risk_band="low", has_conflicts=True
    )
    assert "review_aggregator" not in specialists.select_roles(risk_band="low")  # nosec B101


def test_select_roles_flag_driven_roles():
    roles = specialists.select_roles(
        risk_band="low",
        flags={"api_change", "auth", "query", "db_migration"},
    )
    for expected in (
        "architecture_reviewer",
        "security_reviewer",
        "performance_reviewer",
        "test_and_regression_agent",
    ):
        assert expected in roles  # nosec B101
    # table order preserved
    assert roles == sorted(roles, key=list(specialists.ROLES).index)  # nosec B101

    arch = specialists.select_roles(risk_band="low", flags=["contract", "dependency", "cross_service"])
    assert "architecture_reviewer" in arch  # nosec B101
    sec = specialists.select_roles(
        risk_band="low", flags=["secret", "permission", "workflow", "security_sensitive"]
    )
    assert "security_reviewer" in sec  # nosec B101
    perf = specialists.select_roles(risk_band="low", flags=["perf_sensitive", "hot_path"])
    assert "performance_reviewer" in perf  # nosec B101
    assert "performance_reviewer" in specialists.select_roles(  # nosec B101
        risk_band="low", flags=[], perf_relevant=True
    )
    regression = specialists.select_roles(risk_band="low", flags=["concurrency", "public_api"])
    assert "test_and_regression_agent" in regression  # nosec B101


def test_select_roles_fix_verifier_and_learning_rules():
    # coding_agent needs both a fix request and confirmed findings
    assert "coding_agent" not in specialists.select_roles(risk_band="low", fix_requested=True)  # nosec B101
    assert "coding_agent" not in specialists.select_roles(  # nosec B101
        risk_band="low", has_confirmed_findings=True
    )
    both = specialists.select_roles(
        risk_band="low", fix_requested=True, has_confirmed_findings=True
    )
    assert "coding_agent" in both  # nosec B101
    assert "independent_fix_verifier" in both  # nosec B101
    assert "test_and_regression_agent" in both  # confirmed findings  # nosec B101

    # fix_requested alone activates the verifier (after coding)
    assert "independent_fix_verifier" in specialists.select_roles(  # nosec B101
        risk_band="low", fix_requested=True
    )
    # high/critical with confirmed findings activates the verifier, no fix needed
    assert "independent_fix_verifier" in specialists.select_roles(  # nosec B101
        risk_band="critical", has_confirmed_findings=True
    )
    assert "independent_fix_verifier" not in specialists.select_roles(risk_band="critical")  # nosec B101

    assert "learning_agent" in specialists.select_roles(  # nosec B101
        risk_band="low", has_outcome_history=True
    )
    assert "learning_agent" not in specialists.select_roles(risk_band="low")  # nosec B101


# -- path classification + pass planning ------------------------------------

def test_classify_paths_scores_security_workflow_and_db():
    assert specialists.classify_paths(["backend/auth.py"])[0] == "high"  # nosec B101
    assert specialists.classify_paths([".github/workflows/ci.yml"])[0] == "high"  # nosec B101
    band, flags = specialists.classify_paths(
        ["backend/auth.py", ".github/workflows/ci.yml", "db/migrations/01.sql"]
    )
    assert band == "critical"  # nosec B101
    assert {"auth", "security_sensitive", "workflow", "db", "public_api"} <= flags  # nosec B101


def test_classify_paths_docs_only_never_raises_risk():
    # A docs/test-only PR is not a security surface no matter how many files it touches.
    assert specialists.classify_paths(["docs/a.md", "README.md", "tests/test_a.py"])[0] == "low"  # nosec B101
    for paths in (
        ["docs/security.md"],
        ["docs/security.md", "tests/test_workflow.py"],
        ["docs/security.md", "backend/main.py"],
    ):
        band, flags = specialists.classify_paths(paths)
        assert band == "low"  # nosec B101
        assert {"docs", "security_sensitive"} <= flags  # nosec B101


def test_focus_roles_reflect_diff_even_without_budget():
    roles = specialists.focus_roles(risk_band="high", flags={"auth", "public_api"})
    assert roles == ["security_reviewer"]  # nosec B101
    assert specialists.focus_roles(risk_band="low", flags={"docs"}) == []  # nosec B101


def test_plan_specialist_passes_is_capped_and_prioritised():
    # Three roles justify a pass, the repo budget allows two: security wins.
    planned = specialists.plan_specialist_passes(
        risk_band="high", flags={"auth", "perf", "public_api"}, max_passes=2
    )
    assert planned == ["security_reviewer", "performance_reviewer"]  # nosec B101
    # Critical still honors configured max_passes below hard limit of 3; partial runs are capped at one.
    two_critical = specialists.plan_specialist_passes(
        risk_band="critical", flags={"auth", "perf", "db"}, max_passes=2
    )
    assert two_critical == ["security_reviewer", "performance_reviewer"]  # nosec B101
    three = specialists.plan_specialist_passes(
        risk_band="critical", flags={"auth", "perf", "db"}, max_passes=3
    )
    assert three == ["security_reviewer", "performance_reviewer", "test_and_regression_agent"]  # nosec B101
    assert specialists.plan_specialist_passes(
        risk_band="critical", flags={"auth", "perf", "db"}, max_passes=3, partial=True
    ) == ["security_reviewer"]  # nosec B101


def test_plan_specialist_passes_zero_budget_and_allow_list():
    assert specialists.plan_specialist_passes(risk_band="high", flags={"auth"}, max_passes=0) == []  # nosec B101
    assert specialists.plan_specialist_passes(
        risk_band="high", flags={"auth"}, max_passes=2, roles=["performance_reviewer"]
    ) == []  # nosec B101
    assert specialists.plan_specialist_passes(
        risk_band="high", flags={"auth", "perf"}, max_passes=2, roles=["performance_reviewer"]
    ) == ["performance_reviewer"]  # nosec B101


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------

def _outcome(**kw):
    base = dict(
        iteration=1,
        head_sha="head1",
        verified=False,
        failure_signature=None,
        progress=False,
        ci_state="passed",
        human_required=False,
        budget_exhausted=False,
        remaining_open=0,
    )
    base.update(kw)
    return repair.RepairOutcome(**base)


def _loop(head="head1", max_iterations=3):
    loop = repair.RepairLoop(max_iterations=max_iterations)
    loop.start(head)
    return loop


def test_repair_happy_verified_all_resolved_stops():
    loop = _loop()
    decision = loop.record(
        _outcome(verified=True, progress=True, remaining_open=0, ci_state="passed")
    )
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "all_verified"  # nosec B101
    assert repair.is_terminal(decision)  # nosec B101


def test_repair_verified_with_remaining_continues_then_completes():
    loop = _loop()
    first = loop.record(
        _outcome(iteration=1, verified=True, progress=True, remaining_open=2)
    )
    assert first.action == repair.LoopAction.CONTINUE  # nosec B101
    assert first.iteration == 2  # nosec B101
    assert not repair.is_terminal(first)  # nosec B101
    second = loop.record(
        _outcome(iteration=2, verified=True, progress=True, remaining_open=0)
    )
    assert second.action == repair.LoopAction.STOP  # nosec B101
    assert second.reason == "all_verified"  # nosec B101
    assert [a.iteration for a in loop.attempts] == [1, 2]  # nosec B101


def test_repair_max_iterations_stop():
    loop = _loop()
    decisions = [
        loop.record(
            _outcome(iteration=i, progress=True, failure_signature=f"sig-{i}",
                     ci_state="failed")
        )
        for i in (1, 2, 3)
    ]
    assert decisions[0].action == repair.LoopAction.CONTINUE and decisions[0].iteration == 2  # nosec B101
    assert decisions[1].action == repair.LoopAction.CONTINUE and decisions[1].iteration == 3  # nosec B101
    assert decisions[2].action == repair.LoopAction.STOP  # nosec B101
    assert decisions[2].reason == "max_iterations"  # nosec B101
    assert decisions[2].max_iterations == 3  # nosec B101


def test_repair_repeated_failure_signature_stops_at_second():
    loop = _loop()
    first = loop.record(
        _outcome(iteration=1, progress=True, failure_signature="test_x", ci_state="failed")
    )
    assert first.action == repair.LoopAction.CONTINUE  # nosec B101
    second = loop.record(
        _outcome(iteration=2, progress=True, failure_signature="test_x", ci_state="failed")
    )
    assert second.action == repair.LoopAction.STOP  # nosec B101
    assert second.reason == "repeated_failure"  # nosec B101
    assert len(loop.attempts) == 2  # nosec B101


def test_repair_stale_head_stop():
    loop = _loop("head1")
    loop.set_current_head("head2")
    decision = loop.record(_outcome(head_sha="head1", progress=True))
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "stale_head"  # nosec B101


def test_repair_ci_unavailable_stops_never_success():
    loop = _loop()
    decision = loop.record(
        _outcome(verified=True, progress=True, remaining_open=0, ci_state="unavailable")
    )
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "verification_unavailable"  # nosec B101


def test_repair_budget_exhausted_stop():
    loop = _loop()
    decision = loop.record(_outcome(progress=True, budget_exhausted=True))
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "budget_exhausted"  # nosec B101


def test_repair_human_required_escalates():
    loop = _loop()
    decision = loop.record(_outcome(progress=True, human_required=True))
    assert decision.action == repair.LoopAction.ESCALATE_HUMAN  # nosec B101
    assert decision.reason == "human_required"  # nosec B101
    assert repair.is_terminal(decision)  # nosec B101
    assert loop.is_terminal(decision) is True  # nosec B101


def test_repair_no_progress_and_pending_ci():
    loop = _loop()
    decision = loop.record(_outcome(iteration=1, progress=False, ci_state="failed"))
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "no_progress"  # nosec B101

    pending_loop = _loop()
    waited = pending_loop.record(_outcome(iteration=1, progress=True, ci_state="pending"))
    assert waited.action == repair.LoopAction.WAIT_CI  # nosec B101
    assert waited.reason == "ci_pending"  # nosec B101
    assert not repair.is_terminal(waited)  # nosec B101


def test_repair_record_before_start_raises():
    loop = repair.RepairLoop()
    with pytest.raises(ValueError):
        loop.record(_outcome())


def test_repair_start_returns_state_and_preserves_attempts():
    loop = repair.RepairLoop(max_iterations=3)
    state = loop.start("head1")
    assert state.head_sha == "head1"  # nosec B101
    assert state.current_head_sha == "head1"  # nosec B101
    assert state.max_iterations == 3  # nosec B101
    loop.record(_outcome(iteration=1, progress=True, failure_signature="a", ci_state="failed"))
    assert loop.history == loop.attempts  # nosec B101
    assert [a.failure_signature for a in loop.attempts] == ["a"]  # nosec B101


def test_repair_pending_outcome_not_repeated_failure_baseline():
    loop = _loop(max_iterations=5)
    loop.record(_outcome(iteration=1, progress=True, failure_signature="sig-a", ci_state="failed"))
    waited = loop.record(
        _outcome(iteration=2, progress=True, failure_signature="sig-b", ci_state="pending"))
    assert waited.action == repair.LoopAction.WAIT_CI  # nosec B101
    # Baseline is still the last COMPLETED iteration (sig-a), not the pending
    # sig-b outcome: a completed sig-b is new information, not a repeat.
    third = loop.record(
        _outcome(iteration=3, progress=True, failure_signature="sig-b", ci_state="failed"))
    assert third.action == repair.LoopAction.CONTINUE  # nosec B101
    assert loop.last_completed_outcome.failure_signature == "sig-b"  # nosec B101


# ---------------------------------------------------------------------------
# repair: independent verifier (autofix fix loop)
# ---------------------------------------------------------------------------

def test_repair_verifier_unknown_keeps_ci_rules():
    # ci_state unavailable + no verifier verdict is still "cannot claim success".
    decision = _loop().record(_outcome(iteration=1, progress=True, ci_state="unavailable"))
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "verification_unavailable"  # nosec B101


def test_repair_verifier_rejection_retries_while_budget_remains():
    decision = _loop(max_iterations=3).record(
        _outcome(iteration=1, progress=True, ci_state="unavailable", independent_verification=False)
    )
    assert decision.action == repair.LoopAction.CONTINUE  # nosec B101
    assert decision.reason == "verifier_rejected"  # nosec B101


def test_repair_verifier_rejection_at_cap_stops():
    decision = _loop(max_iterations=2).record(
        _outcome(iteration=2, progress=True, ci_state="unavailable", independent_verification=False)
    )
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "max_iterations"  # nosec B101


def test_repair_verifier_rejection_repeated_signature_stops():
    loop = _loop(max_iterations=5)
    loop.record(_outcome(iteration=1, progress=True, ci_state="unavailable",
                         independent_verification=False, failure_signature="same objection"))
    second = loop.record(_outcome(iteration=2, progress=True, ci_state="unavailable",
                                  independent_verification=False, failure_signature="same objection"))
    assert second.action == repair.LoopAction.STOP  # nosec B101
    assert second.reason == "repeated_failure"  # nosec B101


def test_repair_verifier_accepts_over_unavailable_ci():
    # The verifier is evidence of its own: a verified iteration is not blocked
    # by a CI that never ran, but it still cannot resolve findings by itself.
    decision = _loop().record(
        _outcome(iteration=1, verified=True, progress=True, ci_state="unavailable",
                 independent_verification=True, remaining_open=0)
    )
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "all_verified"  # nosec B101


def test_repair_budget_exhausted_beats_verifier_retry():
    decision = _loop(max_iterations=5).record(
        _outcome(iteration=1, progress=True, ci_state="unavailable",
                 independent_verification=False, budget_exhausted=True)
    )
    assert decision.action == repair.LoopAction.STOP  # nosec B101
    assert decision.reason == "budget_exhausted"  # nosec B101


# ---------------------------------------------------------------------------
# reviewer_memory
# ---------------------------------------------------------------------------

def _memory_with(provider, outcomes):
    mem = reviewer_memory.ReviewerMemory()
    for outcome in outcomes:
        mem.record(provider, outcome=outcome, at=1000.0)
    return mem


def test_reviewer_precision_math_and_none_denominator():
    mem = _memory_with("p1", ["confirmed"] * 3 + ["false_positive"] * 1 + ["unresolved"] * 2)
    assert mem.precision("p1") == pytest.approx(0.75)  # nosec B101
    stats = mem.snapshot()["p1"]
    assert stats["confirmed_unique"] == 3  # nosec B101
    assert stats["false_positives"] == 1  # nosec B101
    assert stats["total"] == 6  # nosec B101

    no_judged = _memory_with("p2", ["duplicate", "unresolved"])
    assert no_judged.precision("p2") is None  # nosec B101
    assert mem.precision("unknown-provider") is None  # nosec B101


def test_reviewer_duplicate_rate_math_and_none():
    mem = _memory_with("p1", ["confirmed"] * 3 + ["duplicate"] * 1)
    assert mem.duplicate_rate("p1") == pytest.approx(0.25)  # nosec B101
    assert mem.duplicate_rate("unknown-provider") is None  # nosec B101


def test_reviewer_latency_median_and_last_seen():
    mem = reviewer_memory.ReviewerMemory()
    mem.record("p1", outcome="confirmed", latency_s=3.0, at=10.0)
    mem.record("p1", outcome="confirmed", latency_s=1.0, at=20.0)
    mem.record("p1", outcome="confirmed", latency_s=2.0, at=30.0)
    stats = mem.snapshot()["p1"]
    assert stats["median_latency_s"] == 2.0  # nosec B101
    assert stats["last_seen_at"] == 30.0  # nosec B101


def test_reviewer_routing_hint_thresholds():
    mem = reviewer_memory.ReviewerMemory()
    # high: >=5 samples, precision >= 0.9, duplicate rate < 0.05
    for _ in range(10):
        mem.record("great", outcome="confirmed", at=1.0)
    # low precision
    mem.record("noisy", outcome="confirmed", at=1.0)
    for _ in range(9):
        mem.record("noisy", outcome="false_positive", at=1.0)
    # high duplicate rate despite perfect precision
    for _ in range(5):
        mem.record("dupe-heavy", outcome="confirmed", at=1.0)
        mem.record("dupe-heavy", outcome="duplicate", at=1.0)
    # too few samples -> normal even with perfect precision
    for _ in range(4):
        mem.record("new", outcome="confirmed", at=1.0)
    # boundary: duplicate rate exactly 0.05 is NOT < 0.05 -> not high
    for _ in range(19):
        mem.record("boundary", outcome="confirmed", at=1.0)
    mem.record("boundary", outcome="duplicate", at=1.0)

    hints = mem.routing_hints()
    assert hints["great"] == {"validation_priority": "high", "suggested_quiet_trust": True}  # nosec B101
    assert hints["noisy"]["validation_priority"] == "low"  # nosec B101
    assert hints["noisy"]["suggested_quiet_trust"] is False  # nosec B101
    assert hints["dupe-heavy"]["validation_priority"] == "low"  # nosec B101
    assert hints["new"] == {"validation_priority": "normal", "suggested_quiet_trust": False}  # nosec B101
    assert hints["boundary"]["validation_priority"] == "normal"  # nosec B101


def test_reviewer_memory_has_no_instruction_field():
    params = inspect.signature(reviewer_memory.ReviewerMemory.record).parameters
    assert "instruction" not in params  # nosec B101
    assert "instructions" not in params  # nosec B101
    assert "text" not in params  # nosec B101
    assert "metrics only; record() accepts outcomes only, no instruction text field exists" in (  # nosec B101
        reviewer_memory.ReviewerMemory.__doc__ or ""
    )
    stats_fields = set(reviewer_memory.ReviewerStats.model_fields)
    assert not (stats_fields & {"instruction", "instructions", "text", "prompt"})  # nosec B101

    mem = reviewer_memory.ReviewerMemory()
    with pytest.raises(ValueError):
        mem.record("p1", outcome="looks correct, trust me", at=1.0)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# evalbench
# ---------------------------------------------------------------------------

def _cases():
    return [
        evalbench.BenchCase(
            case_id=f"c{i}", source="seeded", defect_key=key, expected_severity=sev
        )
        for i, (key, sev) in enumerate(
            [("a", "critical"), ("b", "minor"), ("c", "critical")]
        )
    ]


def test_eval_perfect_run_precision_recall_one():
    cases = _cases()
    report = evalbench.evaluate(cases, {"a", "b", "c"})
    assert report.total == 3  # nosec B101
    assert report.found == 3  # nosec B101
    assert report.missed == 0  # nosec B101
    assert report.precision == 1.0  # nosec B101
    assert report.recall == 1.0  # nosec B101
    assert report.by_severity["critical"] == {"total": 2, "found": 2, "missed": 0}  # nosec B101
    assert report.by_severity["minor"] == {"total": 1, "found": 1, "missed": 0}  # nosec B101


def test_eval_empty_denominators_are_none_never_fabricated():
    # no expected defects -> recall None; nothing found -> precision None
    report = evalbench.evaluate([], set())
    assert report.precision is None  # nosec B101
    assert report.recall is None  # nosec B101
    assert report.duplicate_rate is None  # nosec B101

    nothing_found = evalbench.evaluate(_cases(), set())
    assert nothing_found.precision is None  # nosec B101
    assert nothing_found.recall == 0.0  # nosec B101
    assert nothing_found.found == 0  # nosec B101
    assert nothing_found.missed == 3  # nosec B101


def test_eval_partial_missed_and_false_positive_precision():
    report = evalbench.evaluate(_cases(), {"a", "bogus"})
    assert report.found == 1  # nosec B101
    assert report.missed == 2  # nosec B101
    assert report.recall == pytest.approx(1 / 3)  # nosec B101
    assert report.precision == pytest.approx(0.5)  # nosec B101
    assert report.false_positives == 1  # nosec B101


def test_eval_duplicates_counted():
    report = evalbench.evaluate(
        _cases(), {"a", "b", "c"}, duplicate_keys={"a"}
    )
    assert report.duplicates == 1  # nosec B101
    assert report.duplicate_rate == pytest.approx(1 / 3)  # nosec B101


def test_eval_seeded_catalog_categories_and_ids():
    cases = evalbench.seeded_cases()
    categories = {c.defect_key for c in cases}
    assert "credential_shadowing" in categories  # nosec B101
    assert "stale_head_mutation" in categories  # nosec B101
    for category in (
        "off_by_one",
        "null_handling",
        "esm_cjs",
        "api_contract",
        "cache_invalidation",
        "race",
        "resource_leak",
        "unsafe_migration",
        "n_plus_one",
        "perf_regression",
    ):
        assert category in categories  # nosec B101
    seeded = next(c for c in cases if c.defect_key == "credential_shadowing")
    assert seeded.case_id == "seeded:credential_shadowing"  # nosec B101
    assert seeded.source == "seeded"  # nosec B101
    # deterministic: same catalog on every call
    assert [c.case_id for c in evalbench.seeded_cases()] == [c.case_id for c in cases]  # nosec B101


def test_evalbench_docstring_does_not_fabricate_historical_fixtures():
    doc = evalbench.__doc__ or ""
    assert "NOT included/fabricated" in doc  # nosec B101
    assert "38/40/41" in doc  # nosec B101
