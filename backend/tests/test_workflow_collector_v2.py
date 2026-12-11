"""Collector v2 behaviour: windows, providers, metadata, events, dedupe, quota.

Standalone-module tests with a fake clock/sleep — no real waiting.
"""

import asyncio

from workflow import collector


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
    kw.setdefault("poll_interval_s", 10)
    return asyncio.run(
        collector.collect(fetcher, now=clock.now, sleep=clock.sleep, **kw)
    )


# ---------------------------------------------------------------------------
# Windows + absolute cap
# ---------------------------------------------------------------------------

def test_window_table_v2_and_absolute_default():
    expected = {
        "low": (90, 45, 300),
        "normal": (90, 45, 300),
        "high": (90, 45, 900),
        "critical": (90, 45, 900),
    }
    for risk, (init, quiet, mx) in expected.items():
        w = collector.window_for_risk(risk)
        assert (w.risk, w.initial_wait_s, w.quiet_period_s, w.max_wait_s) == (risk, init, quiet, mx)
        assert w.absolute_max_s == 1200
    assert collector.ABSOLUTE_MAX_WAIT_S == 1200
    custom = collector.CollectionWindow(risk="low", initial_wait_s=1, quiet_period_s=2, max_wait_s=5000)
    assert custom.absolute_max_s == 1200


def test_collect_timeout_at_min_of_max_and_absolute_cap(monkeypatch):
    # A window whose max_wait_s exceeds the absolute cap must still stop
    # at the cap (never wait beyond 1200s), even with a never-terminal,
    # always-new fetcher (so neither quiet nor all_terminal can fire).
    monkeypatch.setattr(collector.WINDOWS["low"], "max_wait_s", 5000)
    clock = FakeClock()
    counter = {"n": 0}

    async def fetcher():
        counter["n"] += 1
        raw = {
            "id": 2000 + counter["n"],
            "user": {"login": "coderabbitai[bot]"},
            "body": f"finding {counter['n']}",
            "commit_id": "h1",
        }
        return [raw], {"coderabbit": "IN_PROGRESS"}

    result = _collect(fetcher, clock, poll_interval_s=100)
    assert result.decided_by == "timeout"
    assert result.window.max_wait_s == 5000
    assert clock.t == 1200  # min(5000, 1200), not 5000
    assert result.providers["coderabbit"] == collector.ProviderState.TIMED_OUT
    assert result.complete is False


def test_collect_timeout_at_window_max_when_below_cap():
    clock = FakeClock()
    counter = {"n": 0}

    async def fetcher():
        counter["n"] += 1
        raw = {
            "id": 3000 + counter["n"],
            "user": {"login": "coderabbitai[bot]"},
            "body": f"finding {counter['n']}",
            "commit_id": "h1",
        }
        return [raw], {"coderabbit": "IN_PROGRESS"}

    result = _collect(fetcher, clock, risk="high", poll_interval_s=100)
    assert result.decided_by == "timeout"
    assert clock.t == 900  # min(900, 1200)


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------

def test_detect_qlty_and_entelligence():
    assert collector.detect_provider("qlty[bot]") == "qlty"
    assert collector.detect_provider("QltyCI[bot]") == "qlty"
    assert collector.detect_provider("entelligence[bot]") == "entelligence"
    assert collector.detect_provider("EntelligenceAI[bot]") == "entelligence"
    assert collector.detect_provider("entelligenceai[bot]") == "entelligence"
    assert collector.detect_provider("EntelligenceAI") == "entelligence"


# ---------------------------------------------------------------------------
# Deterministic metadata parsing
# ---------------------------------------------------------------------------

METADATA_BODY = (
    "<details><summary>Potential null deref</summary>\n"
    "<!-- severity: high -->\n"
    "<!-- rule_id=R123 -->\n"
    "**Severity:** Critical\n"
    "Category: Security\n"
    "- [ ] add null check\n"
    "- [ ] add regression test\n"
    "See src/auth.py:42 and backend/workflow/collector.py#L10\n"
    "</details>"
)


def test_parse_provider_metadata_extracts_all_shapes():
    meta = collector.parse_provider_metadata("qlty", METADATA_BODY)
    assert meta["severity_raw"] == "Critical"
    assert meta["category"] == "Security"
    assert meta["summary_title"] == "Potential null deref"
    assert meta["checkboxes"] == ["add null check", "add regression test"]
    assert meta["file_mentions"] == ["src/auth.py:42", "backend/workflow/collector.py#L10"]
    assert meta["html_markers"] == {"severity": "high", "rule_id": "R123"}


def test_parse_provider_metadata_plain_lines_and_empty():
    meta = collector.parse_provider_metadata("qodo", "Severity: minor\nCategory: Style\n")
    assert meta == {"severity_raw": "minor", "category": "Style"}
    assert collector.parse_provider_metadata("qodo", "nothing structured here") == {}
    assert collector.parse_provider_metadata("qodo", None) == {}
    assert collector.parse_provider_metadata("qodo", "") == {}


def test_normalize_fills_severity_and_file_from_metadata():
    raw = {
        "id": 777,
        "user": {"login": "qltysh[bot]"},
        "body": "**Severity:** High\nCategory: Bug\nsee src/auth.py:42\n- [ ] fix it",
        "commit_id": "h1",
    }
    f = collector.normalize_review(raw)
    assert f.provider == "qlty"
    assert f.severity == "high"  # first recognized token, lowercased
    assert f.file == "src/auth.py"
    assert f.line_range == {"start": 42, "end": 42}
    assert any(e.startswith("metadata:") for e in f.evidence)
    assert "category" in [e for e in f.evidence if e.startswith("metadata:")][0]


def test_normalize_unrecognized_metadata_severity_stays_none():
    raw = {
        "id": 778,
        "user": {"login": "qodo-ci[bot]"},
        "body": "Severity: banana\nno file here",
        "commit_id": "h1",
    }
    f = collector.normalize_review(raw)
    assert f.severity is None


def test_normalize_reads_action():
    raw = {
        "id": 779,
        "user": {"login": "coderabbitai[bot]"},
        "body": "hello",
        "action": "submitted",
        "commit_id": "h1",
    }
    assert collector.normalize_review(raw).action == "submitted"


# ---------------------------------------------------------------------------
# Edited / deleted events
# ---------------------------------------------------------------------------

ORIGINAL = {
    "id": 111,
    "user": {"login": "coderabbitai[bot]"},
    "body": "original body",
    "html_url": "https://github.com/o/r/pull/1#pullrequestreview-111",
    "commit_id": "h1",
}


def test_apply_review_event_edited_preserves_evidence_and_ids():
    existing = collector.normalize_review(ORIGINAL)
    edited_raw = {
        "id": 111,
        "user": {"login": "coderabbitai[bot]"},
        "body": "edited body",
        "action": "edited",
        "commit_id": "h2",
    }
    out = collector.apply_review_event(existing, edited_raw)
    assert out.action == "edited"
    assert out.external_review_id == 111
    assert "original body" in out.evidence
    assert "edited body" in out.evidence
    assert "edited" in out.evidence

    # Edited payload without ids/login keeps the original external ids.
    minimal = collector.apply_review_event(existing, {"action": "edited", "body": "again"})
    assert minimal.external_review_id == 111
    assert minimal.provider == "coderabbit"
    assert "original body" in minimal.evidence and "edited" in minimal.evidence


def test_apply_review_event_deleted_marks_deleted():
    existing = collector.normalize_review(ORIGINAL)
    out = collector.apply_review_event(existing, {"id": 111, "action": "deleted"})
    assert out.validation_status == "DELETED"
    assert out.action == "deleted"
    assert out.provider == "coderabbit"
    assert out.evidence == existing.evidence
    # Original untouched (copy semantics).
    assert existing.validation_status == "UNVERIFIED"


def test_apply_review_event_other_actions_normalize():
    out = collector.apply_review_event(None, dict(ORIGINAL, action="created"))
    assert out.action == "created"
    assert out.validation_status == "UNVERIFIED"
    assert out.evidence == ["original body"]


# ---------------------------------------------------------------------------
# Dedupe (keep-last) + duplicates_dropped in collect()
# ---------------------------------------------------------------------------

def test_collect_dedupes_by_id_keeping_last_and_counts():
    clock = FakeClock()
    v1 = {
        "id": 555,
        "user": {"login": "coderabbitai[bot]"},
        "body": "first version",
        "commit_id": "h1",
    }
    v2 = dict(v1, body="second version", action="edited", commit_id="h2")
    fetcher = SeqFetcher([
        ([v1], {"coderabbit": "IN_PROGRESS"}),
        ([v2], {"coderabbit": "COMPLETED"}),
    ])
    result = _collect(fetcher, clock)
    assert result.decided_by == "all_terminal"
    assert len(result.findings) == 1
    assert result.findings[0].evidence[0] == "second version"  # keep-last
    assert result.findings[0].action == "edited"
    assert result.duplicates_dropped == 1


# ---------------------------------------------------------------------------
# Quota: RATE_LIMITED is incomplete
# ---------------------------------------------------------------------------

def test_collect_rate_limited_provider_is_incomplete():
    clock = FakeClock()
    fetcher = SeqFetcher([([], {"qodo": "RATE_LIMITED"})])
    result = _collect(fetcher, clock)
    assert result.complete is False
    assert result.incomplete_sources == ["qodo"]
    assert result.providers["qodo"] == collector.ProviderState.RATE_LIMITED
    assert result.decided_by == "quiet"  # never silently treated as done


# ---------------------------------------------------------------------------
# CodeRabbit findings 1,2,4,5,6 + deadline (finding 3)
# ---------------------------------------------------------------------------

def test_unknown_provider_state_is_nonterminal_incomplete():
    clock = FakeClock()
    fetcher = SeqFetcher([([], {"coderabbit": "unknown"})])
    result = _collect(fetcher, clock)
    assert collector._coerce_state("unknown") == collector.ProviderState.IN_PROGRESS
    assert result.providers["coderabbit"] == collector.ProviderState.IN_PROGRESS
    assert result.complete is False
    assert result.incomplete_sources == ["coderabbit"]


def test_review_and_comment_ids_do_not_collide():
    clock = FakeClock()
    review = {"id": 42, "user": {"login": "coderabbitai[bot]"}, "body": "review body",
              "commit_id": "h1"}
    comment = {"id": 42, "user": {"login": "coderabbitai[bot]"}, "body": "comment body",
               "path": "app.py", "line": 3, "commit_id": "h1"}
    fetcher = SeqFetcher([([review, comment], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock)
    assert len(result.findings) == 2  # same numeric id, different kind


def test_collect_keeps_newest_revision_not_last_row():
    clock = FakeClock()
    newer = {"id": 556, "user": {"login": "coderabbitai[bot]"}, "body": "newer version",
             "commit_id": "h1", "submitted_at": "2026-01-02T00:00:00Z"}
    older = dict(newer, body="older version", submitted_at="2026-01-01T00:00:00Z")
    fetcher = SeqFetcher([([newer], {"coderabbit": "IN_PROGRESS"}),
                          ([older], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock)
    assert len(result.findings) == 1
    assert result.findings[0].evidence[0] == "newer version"
    assert result.duplicates_dropped == 1


def test_edit_beyond_200_chars_is_not_discarded():
    clock = FakeClock()
    prefix = "x" * 250
    v1 = {"id": 557, "user": {"login": "coderabbitai[bot]"}, "body": prefix + " first",
          "commit_id": "h1"}
    v2 = dict(v1, body=prefix + " second changed tail")
    fetcher = SeqFetcher([([v1], {"coderabbit": "IN_PROGRESS"}),
                          ([v2], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock)
    assert len(result.findings) == 1
    assert result.findings[0].evidence[0].endswith("second changed tail")


def test_metadata_only_edit_severity_change_is_not_discarded():
    clock = FakeClock()
    v1 = {"id": 558, "user": {"login": "coderabbitai[bot]"}, "body": "same body",
          "severity": "minor", "commit_id": "h1"}
    v2 = dict(v1, severity="critical")
    fetcher = SeqFetcher([([v1], {"coderabbit": "IN_PROGRESS"}),
                          ([v2], {"coderabbit": "COMPLETED"})])
    result = _collect(fetcher, clock)
    assert len(result.findings) == 1
    assert result.findings[0].severity == "critical"


def test_line_range_only_from_mention_of_same_file():
    raw = {"id": 559, "user": {"login": "qodo-ci[bot]"}, "path": "src/auth.py",
           "body": "see other.py:99 and src/auth.py:42", "commit_id": "h1"}
    f = collector.normalize_review(raw)
    assert f.file == "src/auth.py"
    assert f.line_range == {"start": 42, "end": 42}  # not other.py:99


def test_hanging_fetcher_is_bounded_by_deadline(monkeypatch):
    monkeypatch.setattr(collector.WINDOWS["low"], "max_wait_s", 0.2)

    async def hanging():
        await asyncio.sleep(5)
        return [], {"coderabbit": "IN_PROGRESS"}

    result = asyncio.run(collector.collect(
        hanging, risk="low", poll_interval_s=0.05, expected_providers=["coderabbit"]))
    assert result.decided_by == "timeout"
    assert result.providers["coderabbit"] == collector.ProviderState.TIMED_OUT
    assert result.complete is False
    assert result.incomplete_sources == ["coderabbit"]
