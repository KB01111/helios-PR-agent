"""Workflow context/findings/impact: manifest hash, ledger dedupe+replay,
finding unification/confidence/resolution gates, impact + coverage, specialists."""
from __future__ import annotations

import pytest

from workflow import impact, specialists
from workflow.context import (
    InMemoryLedgerBackend,
    Ledger,
    LedgerEvent,
    Projector,
    build_manifest,
    load_manifest,
    persist_manifest,
)
from workflow.findings import (
    Evidence,
    RemediationState,
    ValidationState,
    can_mark_resolved,
    confidence_for_finding_model,
    normalize_confidence,
    root_cause_key,
    transition_remediation,
    unify,
)
from workflow.impact import analyze_impact

REPO = "owner/repo"


def _manifest(**over):
    kw = dict(repo=REPO, pr_number=7, base_sha="aaa111", head_sha="bbb222",
              changed_files=["app.py"])
    kw.update(over)
    return build_manifest(**kw)


# -- manifest ---------------------------------------------------------------

def test_manifest_hash_stable_and_changes_with_head():
    a, b = _manifest(), _manifest()
    assert a.context_hash == b.context_hash  # nosec B101
    assert a.candidate_merge_identity == "aaa111..bbb222"  # nosec B101
    c = _manifest(head_sha="ccc333")
    assert c.context_hash != a.context_hash  # nosec B101


def test_manifest_persist_load_and_hash_check():
    backend = InMemoryLedgerBackend()
    m = _manifest()
    persist_manifest(backend, m)
    assert load_manifest(backend, REPO, 7, "bbb222").context_hash == m.context_hash  # nosec B101
    # Tamper with the stored payload -> hash mismatch on load.
    key = f"wfmanifest:{REPO}:7:bbb222"
    raw = backend.get(key).replace("bbb222", "deadbe")
    backend.set(key, raw)
    with pytest.raises(ValueError):
        load_manifest(backend, REPO, 7, "bbb222")


# -- ledger -----------------------------------------------------------------

def _evt(event_id, kind, payload=None, at=1.0):
    return LedgerEvent(event_id=event_id, kind=kind, payload=payload or {}, at=at)


def test_ledger_dedupe_duplicate_event_id():
    ledger = Ledger(InMemoryLedgerBackend())
    ev = _evt("e1", "stage_changed", {"stage": "REVIEWING"})
    stored, created = ledger.append_event(REPO, 7, "bbb222", ev)
    assert created and stored.seq == 1  # nosec B101
    _again, created2 = ledger.append_event(REPO, 7, "bbb222", ev)
    assert not created2  # nosec B101
    assert len(ledger.events(REPO, 7, "bbb222")) == 1  # nosec B101
    # dedupe keys use the wfevt: prefix, never eval:/prstate:
    assert any(k.startswith("wfevt:") for k in ledger.backend._kv)  # nosec B101


def test_ledger_payload_string_capped():
    ev = _evt("big", "note", {"text": "x" * 5000})
    assert len(ev.payload["text"]) == 2000  # nosec B101
    assert ev.payload["_truncated"] is True  # nosec B101


def test_project_reconstructs_after_restart_with_open_question():
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    m = _manifest()
    ledger.append_event(REPO, 7, "bbb222", _evt("e1", "manifest_built", {
        "stage": "CONTEXT_BUILT", "manifest_hash": m.context_hash,
        "generation": 2, "coverage_gaps": ["tests/"]}, at=1.0))
    ledger.append_event(REPO, 7, "bbb222", _evt("e2", "question_opened",
                                                 {"question_id": "q1", "text": "why?"}, at=2.0))
    ledger.append_event(REPO, 7, "bbb222", _evt("e3", "stage_changed",
                                                 {"stage": "REVIEWING"}, at=3.0))
    before = Projector(backend).project(REPO, 7, "bbb222")
    # "Restart": brand-new projector + ledger over the same backend. The open
    # question survives because projection reads recorded payloads only.
    after = Projector(backend).project(REPO, 7, "bbb222")
    assert before == after  # nosec B101
    assert Projector(backend).project(REPO, 7, "bbb222") == Ledger(backend).project(REPO, 7, "bbb222")  # nosec B101
    assert after.stage == "REVIEWING"  # nosec B101
    assert after.manifest_hash == m.context_hash  # nosec B101
    assert after.generation == 2  # nosec B101
    assert after.open_questions == ["q1"]  # nosec B101
    assert after.coverage_gaps == ["tests/"]  # nosec B101
    assert after.event_count == 3  # nosec B101


def test_project_question_resolved_removes_it():
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    ledger.append_event(REPO, 7, "h", _evt("e1", "question_opened", {"question_id": "q1"}))
    ledger.append_event(REPO, 7, "h", _evt("e2", "question_resolved", {"question_id": "q1"}))
    assert Projector(backend).project(REPO, 7, "h").open_questions == []  # nosec B101


# -- findings ---------------------------------------------------------------

def _finding(**over):
    d = dict(file="app.py", start_line=10, end_line=12, severity="major",
             category="bug", title="Null deref on config", body="boom",
             code_span="cfg.value", confidence=0.8, source="llm")
    d.update(over)
    return d


def test_unify_same_defect_two_agents_merges():
    out = unify([_finding(), _finding(source="tool", confidence=0.9)])
    assert len(out) == 1  # nosec B101
    assert set(out[0].sources) == {"llm", "tool"}  # nosec B101
    assert out[0].validation_state == ValidationState.CORROBORATED  # nosec B101


def test_unify_different_defect_same_line_not_merged():
    a = _finding()
    b = _finding(category="security", title="Hardcoded secret in config")
    out = unify([a, b])
    assert len(out) == 2  # nosec B101


def test_unify_conflict_on_severity_gap_and_verdicts():
    out = unify([_finding(severity="critical"), _finding(severity="nit", source="tool")])
    assert len(out) == 1 and out[0].conflict  # nosec B101
    assert out[0].validation_state == ValidationState.UNCERTAIN  # nosec B101

    out2 = unify([_finding(verdict="confirmed"), _finding(source="tool", verdict="rejected")])
    assert out2[0].conflict and out2[0].validation_state == ValidationState.UNCERTAIN  # nosec B101


def test_unify_test_run_evidence_confirms_only_at_same_head():
    # Exact (fingerprint-matched) fresh test evidence confirms.
    ev = Evidence(evidence_id="ev1", kind="test_run", source="ci",
                  head_sha="bbb222", file="app.py", summary="repro fails",
                  fingerprint=root_cause_key(_finding()))
    out = unify([_finding()], [ev], head_sha="bbb222")
    assert out[0].validation_state == ValidationState.CONFIRMED  # nosec B101
    assert out[0].evidence_ids == ["ev1"]  # nosec B101
    # Same-file-only evidence is weaker: corroborates, never confirms.
    ev_file_only = Evidence(evidence_id="ev2", kind="test_run", source="ci",
                            head_sha="bbb222", file="app.py", summary="some test in file")
    out2 = unify([_finding()], [ev_file_only], head_sha="bbb222")
    assert out2[0].validation_state == ValidationState.CORROBORATED  # nosec B101


def test_unify_stale_head_evidence_excluded_from_corroboration():
    ev = Evidence(evidence_id="ev-old", kind="test_run", source="ci",
                  head_sha="oldsha", file="app.py", summary="old repro")
    out = unify([_finding()], [ev], head_sha="bbb222")
    assert out[0].validation_state != ValidationState.CONFIRMED  # nosec B101
    assert out[0].validation_state == ValidationState.STALE  # nosec B101
    assert out[0].stale_evidence_ids == ["ev-old"]  # nosec B101


@pytest.mark.parametrize("bad", [None, "bad", True, False, float("nan"), float("inf")])
def test_normalize_confidence_unknown_is_none(bad):
    assert normalize_confidence(bad) is None  # nosec B101


def test_normalize_confidence_clamps_and_passes_through():
    assert normalize_confidence(1.7) == 1.0  # nosec B101
    assert normalize_confidence(-0.5) == 0.0  # nosec B101
    assert normalize_confidence(0.42) == 0.42  # nosec B101
    # sentinel only for the non-nullable dm.Finding field
    assert confidence_for_finding_model(None) == 0.5  # nosec B101
    assert confidence_for_finding_model(0.9) == 0.9  # nosec B101


def test_can_mark_resolved_gate_and_failed_repair_not_resolved():
    f = unify([_finding()])[0]
    assert not can_mark_resolved(f)  # nosec B101
    with pytest.raises(ValueError):
        transition_remediation(f, RemediationState.RESOLVED)
    # Unsuccessful repair: patch applied after failed test evidence.
    transition_remediation(f, RemediationState.PATCH_APPLIED)
    assert not can_mark_resolved(f)  # nosec B101
    with pytest.raises(ValueError):
        transition_remediation(f, RemediationState.RESOLVED)
    # Only CI-verified + CONFIRMED may resolve.
    f.validation_state = ValidationState.CONFIRMED
    transition_remediation(f, RemediationState.CI_VERIFIED)
    assert can_mark_resolved(f)  # nosec B101
    transition_remediation(f, RemediationState.RESOLVED)
    assert f.remediation_state == RemediationState.RESOLVED  # nosec B101


# -- impact -----------------------------------------------------------------

PY_TEXTS = {
    "main.py": "def helper():\n    return 1\n",
    "app.py": "from main import helper\n\ndef run():\n    return helper()\n",
    "test_app.py": "from app import run\n\ndef test_run():\n    assert run() == 1\n",
}


def test_impact_python_cross_file_and_transitive_importers():
    report = analyze_impact(PY_TEXTS, changed_paths=["main.py"])
    by_path = {f.path: f for f in report.files}
    assert report.coverage.complete  # nosec B101
    assert by_path["main.py"].importers_direct == ["app.py"]  # nosec B101
    assert set(by_path["main.py"].importers_transitive) == {"app.py", "test_app.py"}  # nosec B101
    assert "test_app.py" in by_path["main.py"].matched_tests  # nosec B101
    assert 0 <= report.risk_score <= 100  # nosec B101
    assert report.risk_band in ("low", "normal", "high", "critical")  # nosec B101
    assert "main.py" in report.summary["what_changed"]  # nosec B101


def test_impact_coverage_incomplete_for_unsupported_file():
    texts = dict(PY_TEXTS)
    texts["lib.rs"] = "fn main() {}"
    report = analyze_impact(texts, changed_paths=["main.py"], total_files=len(texts))
    assert not report.coverage.complete  # nosec B101
    assert any("coverage incomplete" in w for w in report.warnings)  # nosec B101
    by_path = {f.path: f for f in report.files}
    # Never claim "no importers" when coverage is incomplete.
    assert by_path["main.py"].importers_direct == []  # nosec B101
    assert "unknown" in report.summary["consumers"]  # nosec B101


def test_impact_coverage_incomplete_when_total_exceeds_indexed():
    report = analyze_impact(PY_TEXTS, changed_paths=["main.py"], total_files=99)
    assert not report.coverage.complete  # nosec B101
    assert any("coverage incomplete" in w for w in report.warnings)  # nosec B101


# -- specialists --------------------------------------------------------------
# Role selection is owned by ``workflow.specialists.select_roles``; its cases
# live in test_workflow_repair_memory_eval.py. Here we cover the context-side
# helpers that the pipeline calls: path classification + pass planning.

def test_classify_paths_docs_and_tests_stay_low():
    assert specialists.classify_paths(["docs/readme.md", "tests/test_a.py"]) == ("low", {"docs", "test"})  # nosec B101
    assert specialists.classify_paths([]) == ("low", set())  # nosec B101


def test_classify_paths_security_source_is_high_and_flags_carry_public_api():
    band, flags = specialists.classify_paths(["backend/auth.py"])
    assert band == "high"  # nosec B101
    assert {"auth", "security_sensitive", "public_api"} <= flags  # nosec B101


def test_classify_paths_workflow_and_db_combine_to_critical():
    band, flags = specialists.classify_paths([
        ".github/workflows/ci.yml",
        "backend/db/migrations/001_init.sql",
    ])
    assert band == "critical"  # nosec B101
    assert {"workflow", "db"} <= flags  # nosec B101


def test_classify_path_test_prefixed_workflow_retains_workflow_classification():
    kind, flags = impact.classify_path(".github/workflows/test_deploy.yml")
    assert kind == "workflow"  # nosec B101
    assert "workflow" in flags and "test" not in flags  # nosec B101
    band, path_flags = specialists.classify_paths([".github/workflows/test_deploy.yml"])
    assert band == "high"  # nosec B101
    assert "workflow" in path_flags and "test" not in path_flags  # nosec B101


# -- CodeRabbit follow-ups: findings ------------------------------------------

def test_normalize_confidence_huge_int_no_overflow():
    assert normalize_confidence(10 ** 309) == 1.0  # nosec B101
    assert normalize_confidence(-(10 ** 309)) == 0.0  # nosec B101
    assert normalize_confidence("1e999") is None  # inf string stays unknown  # nosec B101


def test_root_cause_key_spanless_includes_line():
    a = dict(file="app.py", category="bug", title="Null deref on config", start_line=10)
    b = dict(a, start_line=99)
    assert root_cause_key(a) != root_cause_key(b)  # nosec B101
    assert len(unify([a, b])) == 2  # nosec B101


def test_unify_stale_member_excluded_from_rep_and_conflict():
    current = _finding(head_sha="bbb222", severity="major", verdict="confirmed")
    stale = _finding(head_sha="oldsha", severity="critical", verdict="rejected", source="tool")
    out = unify([stale, current], head_sha="bbb222")
    assert len(out) == 1  # nosec B101
    assert not out[0].conflict  # stale member's verdict/severity ignored  # nosec B101
    assert out[0].validation_state != ValidationState.UNCERTAIN  # nosec B101
    assert out[0].finding.get("head_sha") == "bbb222"  # rep is current-head member  # nosec B101
    assert out[0].severity == "major"  # nosec B101
    assert set(out[0].sources) == {"llm", "tool"}  # stale source still listed  # nosec B101


def test_unify_duplicate_evidence_id_prefers_fresh():
    fp = root_cause_key(_finding())
    stale_ev = Evidence(evidence_id="dup", kind="check", source="ci",
                        head_sha="oldsha", file="app.py", fingerprint=fp)
    fresh_ev = Evidence(evidence_id="dup", kind="test_run", source="ci",
                        head_sha="bbb222", file="app.py", fingerprint=fp)
    out = unify([_finding()], [stale_ev, fresh_ev], head_sha="bbb222")
    assert out[0].evidence_ids == ["dup"]  # once, the fresh record  # nosec B101
    assert out[0].validation_state == ValidationState.CONFIRMED  # nosec B101
    assert out[0].stale_evidence_ids == []  # nosec B101


def test_unify_unknown_head_never_confirms():
    fp = root_cause_key(_finding())
    ev = Evidence(evidence_id="evX", kind="test_run", source="ci",
                  head_sha="whatever", file="app.py", fingerprint=fp)
    out = unify([_finding(source="primary")], [ev])  # no head known anywhere
    assert out[0].validation_state != ValidationState.CONFIRMED  # nosec B101
    assert out[0].validation_state == ValidationState.UNVERIFIED  # nosec B101
    ev2 = Evidence(evidence_id="evY", kind="llm", source="reviewer",
                   head_sha="whatever", file="app.py", fingerprint=fp)
    out2 = unify([_finding(source="primary")], [ev, ev2])
    assert out2[0].validation_state == ValidationState.CORROBORATED  # nosec B101


def test_unify_outcome_blocks_confirmation():
    fp = root_cause_key(_finding())
    for outcome in ("not_executed", "not_run", "skipped", "unknown", "failed"):
        ev = Evidence(evidence_id="evO", kind="test_run", source="ci",
                      head_sha="bbb222", file="app.py", fingerprint=fp, outcome=outcome)
        out = unify([_finding()], [ev], head_sha="bbb222")
        assert out[0].validation_state != ValidationState.CONFIRMED, outcome  # nosec B101
    ev_ok = Evidence(evidence_id="evO", kind="test_run", source="ci",
                     head_sha="bbb222", file="app.py", fingerprint=fp, outcome="passed")
    assert unify([_finding()], [ev_ok], head_sha="bbb222")[0].validation_state == ValidationState.CONFIRMED  # nosec B101


def test_unify_resolved_remediation_not_restored_without_evidence():
    out = unify([_finding(remediation_state="RESOLVED")])
    assert out[0].remediation_state == RemediationState.OPEN  # nosec B101
    # A prior non-resolved member state is used instead of OPEN.
    out2 = unify([_finding(severity="critical", remediation_state="RESOLVED"),
                  _finding(remediation_state="PATCH_APPLIED")])
    assert out2[0].remediation_state == RemediationState.PATCH_APPLIED  # nosec B101


# -- CodeRabbit follow-ups: impact --------------------------------------------

def test_impact_truncated_flag():
    report = analyze_impact(PY_TEXTS, changed_paths=["main.py"], total_files=99)
    assert report.coverage.truncated is True  # nosec B101
    assert report.coverage.complete is False  # nosec B101
    ok = analyze_impact(PY_TEXTS, changed_paths=["main.py"])
    assert ok.coverage.truncated is False  # nosec B101


def test_impact_transitive_cap_list_but_full_count_in_summary():
    texts = {"base.py": "def f():\n    return 1\n"}
    for i in range(25):
        texts[f"mod{i:02d}.py"] = "from base import f\n\ndef g():\n    return f()\n"
    report = analyze_impact(texts, changed_paths=["base.py"])
    by_path = {f.path: f for f in report.files}
    assert len(by_path["base.py"].importers_transitive) == 20  # stored list capped  # nosec B101
    # Summary (full fan-out) names all 25 importers.
    for i in range(25):
        assert f"mod{i:02d}.py" in report.summary["consumers"]  # nosec B101


def test_impact_relative_python_import_only_package():
    texts = {
        "api.py": "def top():\n    return 1\n",
        "pkg/api.py": "def f():\n    return 2\n",
        "pkg/mod.py": "from .api import f\n\ndef g():\n    return f()\n",
        "pkg/mod2.py": "from . import api\n\ndef h():\n    return api.f()\n",
    }
    report = analyze_impact(texts, changed_paths=["pkg/api.py"])
    by_path = {f.path: f for f in report.files}
    assert set(by_path["pkg/api.py"].importers_direct) == {"pkg/mod.py", "pkg/mod2.py"}  # nosec B101
    assert by_path["api.py"].importers_direct == []  # no absolute-target leak  # nosec B101


def test_impact_ts_alias_longest_suffix_and_tie_warning():
    texts = {
        "src/b/client.ts": "export function client() { return 1; }\n",
        "src/other/client.ts": "export function client() { return 2; }\n",
        "src/main.ts": "import { client } from '@/b/client';\nclient();\n",
    }
    report = analyze_impact(texts, changed_paths=["src/b/client.ts"])
    by_path = {f.path: f for f in report.files}
    assert by_path["src/b/client.ts"].importers_direct == ["src/main.ts"]  # nosec B101
    assert by_path["src/other/client.ts"].importers_direct == []  # nosec B101

    tie_texts = {
        "a/client.ts": "export function client() { return 1; }\n",
        "b/client.ts": "export function client() { return 2; }\n",
        "main.ts": "import { client } from '@/client';\nclient();\n",
    }
    tie = analyze_impact(tie_texts, changed_paths=["a/client.ts"])
    tie_by = {f.path: f for f in tie.files}
    assert tie_by["a/client.ts"].importers_direct == ["main.ts"]  # sorted-first  # nosec B101
    assert tie_by["b/client.ts"].importers_direct == []  # nosec B101
    assert any("ambiguous import" in w for w in tie.warnings)  # nosec B101
