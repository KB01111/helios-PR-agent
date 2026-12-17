"""Regression cases for low-value review comments seen on a real Rust PR.

Each one was posted even though a reviewer judged it useless:
- "Acquire/Release race analysis" that concluded there was no bug.
- "Hard-coded pixel thresholds" (a minor maintainability nit on a chill profile).
- "refresh doesn't cancel previous work" with no reachable wrong result.
- "Source files changed without corresponding test updates" on a PR whose
  tests live inline in ``#[cfg(test)] mod tests``.
"""

from __future__ import annotations

import pytest

from merge import compute_readiness, signals
from review.diff import parse_unified_diff
from review.pipeline import (
    is_low_value_finding,
    is_non_actionable_finding,
    select_finding_batch,
    verify_and_filter_findings,
)
from review.publisher import format_inline_comment
from sandboxes import decider

DIFF = """diff --git a/src/ui/top_bar.rs b/src/ui/top_bar.rs
--- a/src/ui/top_bar.rs
+++ b/src/ui/top_bar.rs
@@ -734,3 +734,4 @@ fn layout(width: f32) -> Layout {
     let compact = width < 640.0;
-    let tiny = width < 380.0;
+    let tiny = width < 360.0;
+    let gap = if compact { 4.0 } else { 8.0 };
 }
"""

EVIDENCE = "let tiny = width < 360.0;"


def _finding(**kw):
    base = {
        "file": "src/ui/top_bar.rs", "start_line": 736, "end_line": 736, "side": "RIGHT",
        "severity": "major", "category": "bug", "title": "Compact layout breaks", "confidence": 0.9,
        "body": "Layout overlaps at 370px.", "evidence": EVIDENCE,
        "failure_scenario": "window width 370px -> buttons overlap the title",
    }
    base.update(kw)
    return base


def _run(findings, profile="chill"):
    stats: dict[str, int] = {}
    kept = verify_and_filter_findings(
        findings, parse_unified_diff(DIFF), profile=profile, require_evidence=True, stats=stats,
    )
    return [f["title"] for f in kept], stats


def test_chill_drops_minor_maintainability_nits_like_hard_coded_thresholds():
    titles, stats = _run([
        _finding(title="Hard-coded pixel thresholds", severity="minor", category="maintainability",
                 failure_scenario=None),
        _finding(title="Real bug"),
    ])
    assert titles == ["Real bug"]
    assert stats["dropped_low_value"] == 1
    # Assertive still lets polish through.
    titles, _ = _run([_finding(title="Hard-coded pixel thresholds", severity="minor",
                               category="maintainability")], profile="assertive")
    assert titles == ["Hard-coded pixel thresholds"]


def test_findings_concluding_no_bug_are_dropped():
    titles, stats = _run([
        _finding(title="No bug", body="This is correct as written.", failure_scenario=None),
        _finding(title="No change needed", body="Not a bug.", failure_scenario=None),
        _finding(title="Real bug"),
    ], profile="assertive")
    assert titles == ["Real bug"]
    assert stats["dropped_non_actionable"] == 2


def test_defect_findings_without_a_trigger_are_dropped():
    titles, stats = _run([
        _finding(title="refresh does not cancel previous work", category="perf", severity="minor",
                 failure_scenario="", confidence=0.75),
        _finding(title="Real bug"),
    ], profile="assertive")
    assert titles == ["Real bug"]
    assert stats["dropped_no_scenario"] == 1


def test_non_actionable_regex_does_not_hit_real_defects():
    assert not is_non_actionable_finding(_finding(body="Returns None when the list is empty, which crashes."))
    assert not is_non_actionable_finding(_finding(source="tool", body="no change needed"))
    assert is_non_actionable_finding(
        _finding(title="No issue here", body="This looks fine as implemented.", failure_scenario=None)
    )


@pytest.mark.parametrize("overrides", [
    {"body": "This works as intended at 640px, but overlaps at 370px.", "failure_scenario": None},
    {"body": "This works as intended.", "failure_scenario": None},
    {"title": "Works as intended", "body": "The buttons overlap the title at 370px."},
    {"title": "Works as intended", "body": "No change needed."},
])
def test_pass_c_keeps_mixed_claims_for_fact_check(overrides):
    finding = _finding(**overrides)
    titles, stats = _run([finding])
    assert titles == [finding["title"]]
    assert stats["dropped_non_actionable"] == 0


def test_batch_selection_rechecks_profile_after_fact_check_downgrade():
    titles, _ = _run([_finding(title="Overstated")], profile="chill")
    assert titles == ["Overstated"]
    kept = verify_and_filter_findings(
        [_finding(title="Overstated", category="maintainability")],
        parse_unified_diff(DIFF), profile="chill", require_evidence=True, defer_batch_selection=True,
    )
    kept[0]["severity"] = "minor"  # what Pass D does on an overstated claim
    stats: dict[str, int] = {}
    assert select_finding_batch(kept, profile="chill", stats=stats, fact_checked=True) == []
    assert stats["dropped_low_value"] == 1
    assert not is_low_value_finding({**kept[0], "source": "tool"}, "chill")


def test_inline_comment_shows_the_trigger():
    text = format_inline_comment(_finding())
    assert "**When it breaks:** window width 370px -> buttons overlap the title" in text


# ---------------------------------------------------------------------------
# "Source files changed without corresponding test updates"
# ---------------------------------------------------------------------------


def _files(*items):
    return [{"filename": name, "patch": patch} for name, patch in items]


def test_rust_inline_tests_count_as_test_updates():
    patch = (
        "@@ -370,6 +370,14 @@ mod tests {\n"
        "     use super::*;\n"
        "+    #[test]\n"
        "+    fn partial_list_message() {}\n"
    )
    _, untested = signals._analyze_diff_files("feat", _files(("src/files.rs", patch)))
    assert untested is False

    # Edits inside an existing test module (hunk header names the scope).
    scoped = "@@ -400,3 +400,3 @@ mod tests {\n-        assert_eq!(a, 1);\n+        assert_eq!(a, 2);\n"
    assert signals._analyze_diff_files("x", _files(("src/quick.rs", scoped)))[1] is False

    cfg_test = "@@ -1,1 +1,4 @@\n+#[cfg(test)]\n+mod tests {\n+}\n"
    assert signals._analyze_diff_files("x", _files(("src/lib.rs", cfg_test)))[1] is False


def test_rust_change_without_tests_is_still_flagged():
    patch = "@@ -10,2 +10,2 @@ fn refresh(&mut self) {\n-    self.load();\n+    self.load_async();\n"
    _, untested = signals._analyze_diff_files("x", _files(("src/files.rs", patch)))
    assert untested is True


@pytest.mark.parametrize(("path", "test_patch"), [
    ("src/calc.zig", '@@ -1,0 +1,2 @@\n+test "sum" {\n+}\n'),
    ("src/calc.d", "@@ -1,0 +1,2 @@\n+unittest {\n+}\n"),
])
def test_zig_and_d_inline_tests_prevent_readiness_deduction(path, test_patch):
    def report(patch):
        _, untested = signals._analyze_diff_files("feat", _files((path, patch)))
        return compute_readiness(
            "acme/widget", 42, "abc123", signals.MergeSignals(source_changed_without_tests=untested)
        )

    with_tests = report(test_patch)
    without_tests = report("@@ -1 +1 @@\n-const x = 1;\n+const x = 2;\n")
    assert with_tests.score - without_tests.score == 8
    assert "untested_source" not in {item.code for item in with_tests.items}
    assert "untested_source" in {item.code for item in without_tests.items}


@pytest.mark.parametrize(("path", "patch", "untested"), [
    ("src/calc.rs", "@@ -1,6 +1,6 @@\n #[test]\n fn sum() {\n"
     "     let brace = \"}\";\n-    assert_eq!(sum(), 1);\n+    assert_eq!(sum(), 2);\n }\n", False),
    ("src/calc.rs", "@@ -1,5 +1,5 @@\n #[test]\n fn sum() {}\n fn calc() {\n"
     "-    work(1);\n+    work(2);\n }\n", True),
    ("src/calc.rs", "@@ -1,6 +1,6 @@\n #[test]\n fn sum() {\n     check();\n }\n"
     " fn calc() {\n-    work(1);\n+    work(2);\n", True),
    ("src/calc.py", '@@ -1,5 +1,5 @@\n     """Add numbers.\n     >>> add(1, 2)\n'
     '-    2\n+    3\n     """\n     return 3\n', False),
    ("src/calc.py", '@@ -1,5 +1,5 @@\n     """Add numbers.\n     >>> add(1, 2)\n'
     '     3\n     """\n-    return 2\n+    return 3\n', True),
])
def test_inline_context_stays_within_the_test(path, patch, untested):
    assert signals._analyze_diff_files("feat", _files((path, patch)))[1] is untested


def test_rust_without_patch_is_unknown_not_untested():
    _, untested = signals._analyze_diff_files("x", [{"filename": "src/files.rs"}])
    assert untested is False
    # Other languages keep tests in separate files, so the path check still applies.
    _, untested = signals._analyze_diff_files("x", [{"filename": "src/app.py"}])
    assert untested is True


def test_test_file_naming_conventions():
    for path in (
        "src/FooTest.java", "app/src/test/kotlin/BarSpec.kt", "Tests/WidgetTests.cs",
        "src/files/tests.rs", "src/files_tests.rs", "e2e/login.spec.ts", "e2e/flow.ts",
        "tests/conftest.py", "pkg/handler_test.go",
    ):
        assert decider._kind(path) == "test", path
    for path in ("src/Contest.java", "src/latest.rs", "src/attestation.py", "src/Testimony.cs"):
        assert decider._kind(path) != "test", path
