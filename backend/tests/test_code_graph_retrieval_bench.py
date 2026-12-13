"""Tests for P1 Symbol-Based Code Graph, Hierarchical Context Retrieval, and HeliosBench."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from workflow import code_graph, evalbench
from workflow.code_graph import BlobIndexCache, CodeGraph
from workflow.context import (
    IndexCoverage,
    InMemoryLedgerBackend,
    blob_key,
    blob_sha,
    build_manifest,
    cache_blob,
    load_blob,
    load_manifest,
    persist_manifest,
)
from workflow.impact import analyze_impact
from workflow.retrieval import TIER_PRIORITY, ContextRetriever, ContextTier

# ---------------------------------------------------------------------------
# 1. Incremental blob caching & ContextManifest coverage/blob helpers
# ---------------------------------------------------------------------------


def test_context_blob_cache_and_manifest_coverage():
    backend = InMemoryLedgerBackend()
    body = "def authenticate(token: str) -> bool:\n    return bool(token)\n"
    sha = cache_blob(backend, body)
    assert sha == blob_sha(body)  # nosec B101
    assert blob_key(sha) == f"wfblob:{sha}"  # nosec B101
    assert load_blob(backend, sha) == body  # nosec B101
    assert load_blob(backend, "0" * 64) is None  # nosec B101

    # Explicit coverage preserved through persist/load + hash check
    cov = IndexCoverage(complete=True, indexed_files=3, total_files=3)
    m = build_manifest(
        repo="KB01111/PR-Agent",
        pr_number=57,
        base_sha="aaa111",
        head_sha="bbb222",
        changed_files=["app.py"],
        coverage=cov,
    )
    assert m.coverage == cov  # nosec B101
    persist_manifest(backend, m)
    loaded = load_manifest(backend, "KB01111/PR-Agent", 57, "bbb222")
    assert loaded.coverage == cov  # nosec B101

    # Derived coverage when coverage_gaps provided without explicit coverage
    m_gap = build_manifest(
        repo="KB01111/PR-Agent",
        pr_number=58,
        base_sha="aaa111",
        head_sha="ccc333",
        changed_files=["app.py"],
        coverage_gaps=["vendor/legacy.go"],
    )
    assert m_gap.coverage is not None  # nosec B101
    assert m_gap.coverage.complete is False  # nosec B101
    assert m_gap.coverage.omitted == ["vendor/legacy.go"]  # nosec B101

    # Default coverage remains None when neither coverage nor gaps are given
    m_plain = build_manifest(
        repo="KB01111/PR-Agent",
        pr_number=59,
        base_sha="aaa111",
        head_sha="ddd444",
        changed_files=["app.py"],
    )
    assert m_plain.coverage is None  # nosec B101


def test_code_graph_incremental_blob_cache_never_reindexes_unchanged(monkeypatch):
    parse_calls: list[str] = []
    real_index = code_graph.index_file_content

    def spy_index(content: str, language: str, *, sha: str | None = None):
        parse_calls.append(language)
        return real_index(content, language, sha=sha)

    monkeypatch.setattr(code_graph, "index_file_content", spy_index)

    backend = InMemoryLedgerBackend()
    graph = CodeGraph(backend=backend)
    files = {
        "a.py": "def alpha():\n    return 1\n",
        "b.py": "from a import alpha\n\ndef beta():\n    return alpha()\n",
    }

    first = graph.update_files(files)
    assert first["updated"] == 2  # nosec B101
    assert first["cache_misses"] == 2  # nosec B101
    assert len(parse_calls) == 2  # nosec B101

    # Second update with identical files: zero parses, 2 cache hits
    second = graph.update_files(files)
    assert second["unchanged"] == 2  # nosec B101
    assert second["updated"] == 0  # nosec B101
    assert second["cache_hits"] == 2  # nosec B101
    assert second["cache_misses"] == 0  # nosec B101
    assert len(parse_calls) == 2  # nosec B101

    # Modify only b.py -> only b.py re-parsed
    files_v2 = dict(files, **{"b.py": "from a import alpha\n\ndef beta():\n    return alpha() + 1\n"})
    third = graph.update_files(files_v2)
    assert third["unchanged"] == 1  # nosec B101
    assert third["updated"] == 1  # nosec B101
    assert len(parse_calls) == 3  # nosec B101

    # Fresh CodeGraph sharing the same persistent backend hits cache with 0 parses
    graph2 = CodeGraph(cache=BlobIndexCache(backend=backend))
    fourth = graph2.update_files(files_v2)
    assert fourth["cache_hits"] == 2  # nosec B101
    assert fourth["cache_misses"] == 0  # nosec B101
    assert len(parse_calls) == 3  # nosec B101


# ---------------------------------------------------------------------------
# 2. Multi-language CodeGraph queries (Python, TS, Rust, C#, C++, Unknown)
# ---------------------------------------------------------------------------


def test_code_graph_python_precise_queries():
    files = {
        "core/base.py": (
            "__all__ = ['StorageBackend', 'compute_token']\n"
            "class StorageBackend:\n"
            "    def read(self, key: str) -> str:\n"
            "        return ''\n\n"
            "def compute_token(user: str) -> str:\n"
            "    return user\n"
        ),
        "core/redis_store.py": (
            "from core.base import StorageBackend, compute_token\n\n"
            "class RedisStorage(StorageBackend):\n"
            "    def read(self, key: str) -> str:\n"
            "        return compute_token(key)\n"
        ),
        "api/routes.py": (
            "from core.redis_store import RedisStorage\n\n"
            "def handle_request(k: str) -> str:\n"
            "    return RedisStorage().read(k)\n"
        ),
        "tests/test_base.py": (
            "from core.base import compute_token\n\n"
            "def test_compute_token():\n"
            "    assert compute_token('u') == 'u'\n"
        ),
    }
    g = CodeGraph()
    g.update_files(files)

    cov = g.coverage_summary()
    assert cov["precise_files"] == 4  # nosec B101
    assert cov["heuristic_files"] == 0  # nosec B101
    assert cov["unknown_files"] == 0  # nosec B101
    assert cov["complete"] is True  # nosec B101

    consumers = g.consumers_of("compute_token")
    consumer_files = {c["file"] for c in consumers}
    assert {"core/redis_store.py", "tests/test_base.py"} <= consumer_files  # nosec B101
    assert all(c["precision"] == "precise" for c in consumers)  # nosec B101

    deps = g.interface_dependents("StorageBackend")
    assert len(deps) == 1  # nosec B101
    assert deps[0]["symbol"] == "RedisStorage"  # nosec B101
    assert deps[0]["file"] == "core/redis_store.py"  # nosec B101

    assert g.tests_covering("core/base.py") == ["tests/test_base.py"]  # nosec B101

    impact = g.downstream_impact(["core/base.py"])
    assert impact["scope"] == "transitive"  # nosec B101
    assert "core/redis_store.py" in impact["direct_dependents"]  # nosec B101
    assert "api/routes.py" in impact["transitive_dependents"]  # nosec B101
    assert "StorageBackend" in impact["affected_symbols"]  # nosec B101
    assert "tests/test_base.py" in impact["matched_tests"]  # nosec B101


def test_code_graph_typescript_rust_csharp_cpp_queries():
    files = {
        # TypeScript
        "web/contracts.ts": (
            "export interface ReviewRunner {\n"
            "  run(id: string): Promise<void>;\n"
            "}\n"
            "export type Verdict = 'allow' | 'block';\n"
            "export function formatVerdict(v: Verdict): string { return v; }\n"
        ),
        "web/runner.ts": (
            "import { ReviewRunner, formatVerdict } from './contracts';\n"
            "export class LocalRunner implements ReviewRunner {\n"
            "  async run(id: string) { formatVerdict('allow'); }\n"
            "}\n"
        ),
        "web/runner.test.ts": (
            "import { LocalRunner } from './runner';\n"
            "describe('LocalRunner', () => {\n"
            "  it('runs cleanly', () => { new LocalRunner(); });\n"
            "});\n"
        ),
        # Rust
        "crates/engine/src/traits.rs": (
            "pub trait Evaluator {\n"
            "    fn evaluate(&self) -> bool;\n"
            "}\n"
            "pub fn score_gate() -> i32 { 1 }\n"
        ),
        "crates/engine/src/gate.rs": (
            "use crate::traits::{Evaluator, score_gate};\n"
            "pub struct StrictGate;\n"
            "impl Evaluator for StrictGate {\n"
            "    fn evaluate(&self) -> bool { score_gate() > 0 }\n"
            "}\n"
            "#[test]\n"
            "fn test_strict_gate() {\n"
            "    assert!(score_gate() == 1);\n"
            "}\n"
        ),
        # C#
        "dotnet/Core/IReviewer.cs": (
            "namespace Helios.Core;\n"
            "public interface IReviewer {\n"
            "    bool Review(string diff);\n"
            "}\n"
            "public record FindingRecord(string Id);\n"
        ),
        "dotnet/Core/SecurityReviewer.cs": (
            "using Helios.Core;\n"
            "public class SecurityReviewer : IReviewer {\n"
            "    public bool Review(string diff) { return true; }\n"
            "}\n"
        ),
        "dotnet/Tests/SecurityReviewerTests.cs": (
            "using Helios.Core;\n"
            "public class SecurityReviewerTests {\n"
            "    [Fact]\n"
            "    public void ReviewsDiff() { var r = new SecurityReviewer(); r.Review(''); }\n"
            "}\n"
        ),
        # C / C++
        "native/parser.hpp": (
            "namespace helios {\n"
            "class BaseParser {\n"
            "public:\n"
            "    virtual int parse() = 0;\n"
            "};\n"
            "}\n"
        ),
        "native/fast_parser.cpp": (
            '#include "parser.hpp"\n'
            "class FastParser : public BaseParser {\n"
            "public:\n"
            "    int parse() { return 42; }\n"
            "};\n"
            "int run_fast_parser() { FastParser p; return p.parse(); }\n"
        ),
        "native/parser_test.cpp": (
            '#include "parser.hpp"\n'
            "TEST(ParserSuite, RunsFast) { run_fast_parser(); }\n"
        ),
    }
    g = CodeGraph()
    g.update_files(files)

    cov = g.coverage_summary()
    assert cov["precise_files"] == 0  # nosec B101
    assert cov["heuristic_files"] == len(files)  # nosec B101
    assert cov["unknown_files"] == 0  # nosec B101
    assert cov["complete"] is True  # nosec B101

    # TypeScript
    ts_deps = g.interface_dependents("ReviewRunner")
    assert [d["symbol"] for d in ts_deps] == ["LocalRunner"]  # nosec B101
    assert "web/runner.ts" in {c["file"] for c in g.consumers_of("formatVerdict")}  # nosec B101
    assert "web/runner.test.ts" in g.tests_covering("web/runner.ts")  # nosec B101

    # Rust
    rs_deps = g.interface_dependents("Evaluator")
    assert [d["symbol"] for d in rs_deps] == ["StrictGate"]  # nosec B101
    assert "crates/engine/src/gate.rs" in {c["file"] for c in g.consumers_of("score_gate")}  # nosec B101
    assert "crates/engine/src/gate.rs" in g.tests_covering("crates/engine/src/traits.rs")  # nosec B101

    # C#
    cs_deps = g.interface_dependents("IReviewer")
    assert [d["symbol"] for d in cs_deps] == ["SecurityReviewer"]  # nosec B101
    assert "dotnet/Tests/SecurityReviewerTests.cs" in g.tests_covering("dotnet/Core/SecurityReviewer.cs")  # nosec B101

    # C++
    cpp_deps = g.interface_dependents("BaseParser")
    assert [d["symbol"] for d in cpp_deps] == ["FastParser"]  # nosec B101
    assert "native/parser_test.cpp" in g.tests_covering("native/fast_parser.cpp")  # nosec B101


def test_code_graph_unknown_coverage_and_sensitive_surfaces():
    files = {
        "backend/auth/tokens.py": "def verify_token(t: str) -> bool:\n    return bool(t)\n",
        "backend/db/migrations/002.sql": "ALTER TABLE users ADD COLUMN role TEXT;",
        "backend/sandboxes/runner.py": "import subprocess\ndef run_command(c):\n    return c\n",
        "backend/api/router.py": "from backend.auth.tokens import verify_token\ndef route(t):\n    return verify_token(t)\n",
        "services/worker.go": "package main\nfunc main() {}\n",
    }
    g = CodeGraph()
    g.update_files(files)

    cov = g.coverage_summary()
    assert cov["precise_files"] == 3  # nosec B101
    assert cov["unknown_files"] == 2  # nosec B101
    assert cov["complete"] is False  # nosec B101
    assert "services/worker.go" in cov["unknown_paths"]  # nosec B101

    # Because unknown_files > 0, downstream_impact MUST report scope == "unknown"
    impact = g.downstream_impact(["backend/auth/tokens.py"])
    assert impact["scope"] == "unknown"  # nosec B101

    surfaces = g.touches_sensitive_surface(files.keys())
    assert "backend/auth/tokens.py" in surfaces["authentication"]  # nosec B101
    assert "backend/db/migrations/002.sql" in surfaces["persistence"]  # nosec B101
    assert "backend/sandboxes/runner.py" in surfaces["execution"]  # nosec B101
    assert "backend/api/router.py" in surfaces["public_api"]  # nosec B101


def test_code_graph_isolated_scope_syntax_error_and_removal():
    g = CodeGraph()
    g.update_files({
        "leaf.py": "def standalone() -> int:\n    return 7\n",
        "other.py": "def unrelated() -> int:\n    return 2\n",
    })
    iso = g.downstream_impact(["leaf.py"])
    assert iso["scope"] == "isolated"  # nosec B101
    assert iso["direct_dependents"] == []  # nosec B101
    assert iso["transitive_dependents"] == []  # nosec B101

    # SyntaxError in Python drops precision to "unknown" and marks coverage incomplete
    g.update_files({"broken.py": "def oops(:\n    pass\n"})
    cov = g.coverage_summary()
    assert cov["complete"] is False  # nosec B101
    assert cov["unknown_files"] == 1  # nosec B101
    assert "broken.py" in cov["parse_errors"]  # nosec B101
    assert g.downstream_impact(["leaf.py"])["scope"] == "unknown"  # nosec B101

    # Removing the broken file restores complete coverage
    res = g.update_files({"leaf.py": "def standalone() -> int:\n    return 7\n"}, remove_missing=True)
    assert res["removed"] == 2  # nosec B101
    assert g.coverage_summary()["complete"] is True  # nosec B101


def test_impact_analyze_supports_rust_csharp_cpp_and_keeps_go_unknown():
    rust_files = {
        "src/traits.rs": "pub trait Gate { fn check(&self) -> bool; }\npub fn helper() -> i32 { 1 }\n",
        "src/gate.rs": "use crate::traits::{Gate, helper};\npub struct G;\nimpl Gate for G { fn check(&self) -> bool { helper() > 0 } }\n",
        "src/gate_test.rs": "use crate::gate::G;\n#[test]\nfn test_g() {}\n",
    }
    # Default strict mode: extracts symbols/imports/tests, keeps complete=False (honest heuristic warning)
    strict = analyze_impact(rust_files, changed_paths=["src/traits.rs"])
    by_path = {f.path: f for f in strict.files}
    assert "Gate" in by_path["src/traits.rs"].symbols  # nosec B101
    assert by_path["src/traits.rs"].precision == "heuristic"  # nosec B101
    assert strict.coverage.complete is False  # nosec B101

    # Opt-in heuristic mode: resolves Rust cross-file importers
    heur = analyze_impact(rust_files, changed_paths=["src/traits.rs"], allow_heuristic_languages=True)
    by_path_h = {f.path: f for f in heur.files}
    assert heur.coverage.complete is True  # nosec B101
    assert "src/gate.rs" in by_path_h["src/traits.rs"].importers_direct  # nosec B101

    # Unknown extension (.go) ALWAYS marks complete=False even with allow_heuristic_languages=True
    with_go = dict(rust_files, **{"cmd/main.go": "package main\nfunc main() {}\n"})
    go_rep = analyze_impact(with_go, changed_paths=["src/traits.rs"], allow_heuristic_languages=True)
    assert go_rep.coverage.complete is False  # nosec B101
    assert any("unsupported file kind" in w for w in go_rep.warnings)  # nosec B101


# ---------------------------------------------------------------------------
# 3. 10-tier Hierarchical Context Retrieval & Shared Manifest Caching
# ---------------------------------------------------------------------------


def test_hierarchical_retrieval_10_tiers_budget_and_shared_cache():
    assert len(TIER_PRIORITY) == 10  # nosec B101
    assert TIER_PRIORITY[0] == ContextTier.CHANGED_LINES  # nosec B101
    assert TIER_PRIORITY[-1] == ContextTier.ARCHITECTURAL_DECISIONS  # nosec B101

    file_texts = {
        "backend/auth.py": (
            "class AuthProvider:\n"
            "    def verify(self, token: str) -> bool:\n"
            "        return bool(token)\n"
        ),
        "backend/deps.py": "def decode_jwt(raw: str) -> str:\n    return raw\n",
        "backend/service.py": (
            "from backend.auth import AuthProvider\n"
            "class OAuthProvider(AuthProvider):\n"
            "    def verify(self, token: str) -> bool:\n"
            "        return len(token) > 3\n"
            "def call_auth(t: str) -> bool:\n"
            "    return AuthProvider().verify(t)\n"
        ),
        "tests/test_auth.py": (
            "from backend.auth import AuthProvider\n"
            "def test_verify():\n"
            "    assert AuthProvider().verify('tok')\n"
        ),
    }
    # Add import from auth.py -> deps.py so Tier 3 (DIRECT_DEPENDENCIES) fires too
    file_texts["backend/auth.py"] = (
        "from backend.deps import decode_jwt\n" + file_texts["backend/auth.py"]
    )
    manifest = build_manifest(
        repo="KB01111/PR-Agent",
        pr_number=99,
        base_sha="base111",
        head_sha="head222",
        changed_files=["backend/auth.py"],
        changed_symbols=["AuthProvider", "verify"],
    )

    backend = InMemoryLedgerBackend()
    retriever = ContextRetriever(backend=backend, default_char_budget=20_000)

    bundle = retriever.retrieve(
        manifest,
        profile="security",
        diffs={"backend/auth.py": "@@ -1,3 +1,4 @@\n+from backend.deps import decode_jwt\n"},
        file_texts=file_texts,
        repo_instructions={"AGENTS.md": "Always fail closed on auth errors."},
        historical_findings=[{"title": "Prior token bypass", "body": "Empty tokens must fail."}],
        wiki_sections={"Auth Architecture": "Token verification flows through AuthProvider."},
        architectural_decisions={"ADR-001": "All auth checks must be tenant-scoped."},
    )
    assert bundle.cache_hit is False  # nosec B101
    assert bundle.used_chars <= bundle.char_budget  # nosec B101
    assert bundle.coverage_complete is True  # nosec B101
    assert retriever.build_count == 1  # nosec B101

    # All 10 tiers present and ordered monotonically by priority 1..10
    priorities = [s.priority for s in bundle.sections]
    assert priorities == sorted(priorities)  # nosec B101
    present_tiers = {s.tier for s in bundle.sections}
    assert present_tiers == set(TIER_PRIORITY)  # nosec B101

    # Immutable bundle cannot be mutated by specialists
    with pytest.raises(ValidationError):
        bundle.used_chars = 0  # type: ignore[misc]

    # Second specialist requesting same (manifest_hash, profile) reuses cached bundle
    cached = retriever.retrieve(manifest, profile="security", file_texts=file_texts)
    assert cached.cache_hit is True  # nosec B101
    assert retriever.build_count == 1  # nosec B101
    assert cached.sections == bundle.sections  # nosec B101

    # A separate retriever instance backed by the same store also hits the shared cache
    retriever2 = ContextRetriever(backend=backend, default_char_budget=20_000)
    cached2 = retriever2.retrieve(manifest, profile="security")
    assert cached2.cache_hit is True  # nosec B101
    assert retriever2.build_count == 0  # nosec B101

    # Tight char budget preserves highest-priority tiers and records omitted tiers
    tight = retriever.retrieve(
        manifest,
        profile="security",
        char_budget=260,
        diffs={"backend/auth.py": "@@ -1,3 +1,4 @@\n+from backend.deps import decode_jwt\n"},
        file_texts=file_texts,
        repo_instructions={"AGENTS.md": "A" * 400},
        wiki_sections={"Wiki": "B" * 400},
        architectural_decisions={"ADR": "C" * 400},
    )
    assert tight.used_chars <= 260  # nosec B101
    assert tight.sections[0].tier == ContextTier.CHANGED_LINES  # nosec B101
    assert any(m.startswith("budget_omitted_tier:") for m in tight.missing_evidence)  # nosec B101

    # Expansion policy checks
    assert retriever.should_expand_retrieval("high", tight, {"chars": 8000}) is True  # nosec B101
    assert retriever.should_expand_retrieval("critical", tight, {"chars": 0}) is False  # nosec B101
    assert retriever.should_expand_retrieval("high", bundle, {"chars": 8000}) is False  # nosec B101
    assert retriever.should_expand_retrieval("low", tight, {"chars": 8000}) is False  # nosec B101


# ---------------------------------------------------------------------------
# 4. HeliosBench Real Evaluation Framework
# ---------------------------------------------------------------------------


def test_historical_fixtures_loading_and_holdout_isolation():
    dev = evalbench.load_historical_fixtures()
    dev_prs = {f.pr_number for f in dev}
    assert {38, 40, 42, 49, 52, 55, 56} <= dev_prs  # nosec B101
    assert all(not f.holdout and f.split == "dev" for f in dev)  # nosec B101

    all_fixtures = evalbench.load_historical_fixtures(include_holdout=True)
    holdout = [f for f in all_fixtures if f.holdout or f.split == "holdout"]
    assert len(holdout) >= 3  # nosec B101
    assert len(all_fixtures) == len(dev) + len(holdout)  # nosec B101

    # Verify every fixture has real 40-char git SHAs, files, and independent ground truth
    for fx in all_fixtures:
        assert len(fx.base_sha) == 40  # nosec B101
        assert len(fx.head_sha) == 40  # nosec B101
        assert fx.base_sha != fx.head_sha  # nosec B101
        assert fx.files  # nosec B101
        assert fx.expected_defects  # nosec B101
        assert "independently_verified" in fx.ground_truth_source  # nosec B101


def test_wilson_ci_and_uncertainty_reporting():
    assert evalbench.wilson_ci(0, 0) == (None, None)  # nosec B101
    lo, hi = evalbench.wilson_ci(8, 10)
    assert lo is not None and hi is not None  # nosec B101
    assert 0.45 < lo < 0.8 < hi < 0.96  # nosec B101
    lo1, hi1 = evalbench.wilson_ci(10, 10)
    assert lo1 is not None and hi1 == 1.0 and lo1 < 1.0  # nosec B101
    with pytest.raises(ValueError):
        evalbench.wilson_ci(11, 10)


def test_evaluate_suite_metrics_and_sample_size_warning():
    fixtures = evalbench.load_historical_fixtures()
    # Predict all critical defects + 1 false positive + 1 duplicate
    predictions: dict[str, dict[str, list[str]]] = {}
    outcomes: dict[str, dict] = {}
    for fx in fixtures:
        crit_keys = [d.defect_key for d in fx.expected_defects if d.severity == "critical"]
        found = list(crit_keys)
        dups: list[str] = []
        if fx.pr_number == 42:
            found.append("fp_pytest_bandit_b101_assert")
            dups.append("short_credential_redaction_bypass")
        predictions[fx.fixture_id] = {"found_keys": found, "duplicate_keys": dups}
        outcomes[fx.fixture_id] = {
            "fixture_id": fx.fixture_id,
            "repair_attempted": True,
            "repair_succeeded": fx.pr_number != 55,
            "regression_introduced": fx.pr_number == 55,
            "verification_attempted": True,
            "verification_succeeded": True,
            "cost_usd": 0.15,
            "time_to_merge_readiness_s": 42.0,
            "api_calls": 6,
            "sandbox_seconds": 12.5,
        }

    metrics = evalbench.evaluate_suite(fixtures, predictions, outcomes=outcomes)
    assert metrics.sample_size == len(fixtures)  # nosec B101
    assert metrics.sample_size < 20  # nosec B101
    assert metrics.sample_size_warning is not None  # nosec B101
    assert metrics.critical_defect_recall == 1.0  # nosec B101
    assert metrics.critical_defect_recall_ci[0] is not None  # nosec B101
    assert metrics.false_positives == 1  # nosec B101
    assert metrics.duplicates == 1  # nosec B101
    assert metrics.precision is not None and 0.0 < metrics.precision < 1.0  # nosec B101
    assert metrics.precision_ci[0] is not None and metrics.precision_ci[1] is not None  # nosec B101
    assert metrics.false_positive_rate == pytest.approx(1.0 - metrics.precision)  # nosec B101
    assert metrics.duplicate_finding_rate is not None and metrics.duplicate_finding_rate > 0.0  # nosec B101
    assert metrics.repair_success_rate == pytest.approx((len(fixtures) - 1) / len(fixtures))  # nosec B101
    assert metrics.regression_introduction_rate == pytest.approx(1 / len(fixtures))  # nosec B101
    assert metrics.verification_success_rate == 1.0  # nosec B101
    assert metrics.cost_per_confirmed_finding is not None and metrics.cost_per_confirmed_finding > 0.0  # nosec B101
    assert metrics.cost_per_successful_repair is not None and metrics.cost_per_successful_repair > 0.0  # nosec B101
    assert metrics.time_to_merge_readiness_s == pytest.approx(42.0)  # nosec B101
    assert metrics.api_calls == 6 * len(fixtures)  # nosec B101
    assert metrics.sandbox_seconds == pytest.approx(12.5 * len(fixtures))  # nosec B101

    # No warning when n >= 20
    big_suite = [
        fx.model_copy(update={"fixture_id": f"{fx.fixture_id}-copy-{i}"})
        for i in range(3)
        for fx in fixtures
    ]
    assert len(big_suite) >= 20  # nosec B101
    big_metrics = evalbench.evaluate_suite(big_suite, {})
    assert big_metrics.sample_size_warning is None  # nosec B101
    assert big_metrics.precision is None  # nosec B101
    assert big_metrics.cost_per_confirmed_finding is None  # nosec B101


def test_compare_configurations_deterministic_ci_regression():
    fixtures = evalbench.load_historical_fixtures()
    all_expected = {
        fx.fixture_id: [d.defect_key for d in fx.expected_defects]
        for fx in fixtures
    }
    critical_only = {
        fx.fixture_id: [d.defect_key for d in fx.expected_defects if d.severity == "critical"]
        for fx in fixtures
    }
    noisy_external = {
        fx.fixture_id: (
            [fx.expected_defects[0].defect_key] + list(fx.known_false_positives)
        )
        for fx in fixtures
    }

    config_runs = {
        "external_only": {"predictions": noisy_external},
        "helios_native": {"predictions": critical_only},
        "helios_plus_external": {
            "predictions": {
                fid: list(set(all_expected[fid]) | set(noisy_external[fid][:2]))
                for fid in all_expected
            }
        },
        "helios_specialist_validation": {"predictions": all_expected},
        "helios_full_autonomous": {
            "predictions": all_expected,
            "outcomes": {
                fx.fixture_id: {
                    "fixture_id": fx.fixture_id,
                    "repair_attempted": True,
                    "repair_succeeded": True,
                    "verification_attempted": True,
                    "verification_succeeded": True,
                    "cost_usd": 0.12,
                    "time_to_merge_readiness_s": 35.0,
                    "api_calls": 5,
                    "sandbox_seconds": 10.0,
                }
                for fx in fixtures
            },
        },
    }

    comparison = evalbench.compare_configurations(fixtures, config_runs)
    assert comparison["missing_configurations"] == []  # nosec B101
    assert comparison["baseline"] == "external_only"  # nosec B101
    assert comparison["sample_size_warning"] is not None  # nosec B101

    # Full autonomous and specialist validation achieve top precision & recall
    full_m = comparison["configurations"]["helios_full_autonomous"]
    ext_m = comparison["configurations"]["external_only"]
    assert full_m.precision == 1.0 and full_m.recall == 1.0  # nosec B101
    assert ext_m.precision is not None and ext_m.precision < full_m.precision  # nosec B101
    assert comparison["deltas_vs_baseline"]["helios_full_autonomous"]["precision"] > 0  # nosec B101
    assert comparison["ranking_by_f1"][0] in (  # nosec B101
        "helios_full_autonomous",
        "helios_specialist_validation",
    )
