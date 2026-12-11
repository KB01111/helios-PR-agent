"""Context hardening (CodeRabbit findings 7-12): generation validation,
detached ledger rows, atomic seq, projector seeding after trim, persist
hash check, and dedupe/list TTL alignment."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from workflow.context import (
    LEDGER_TTL_S,
    MANIFEST_TTL_S,
    InMemoryLedgerBackend,
    Ledger,
    LedgerEvent,
    Projector,
    build_manifest,
    state_key,
)

REPO = "owner/repo"


def _evt(event_id, kind, payload=None, at=1.0):
    return LedgerEvent(event_id=event_id, kind=kind, payload=payload or {}, at=at)


def _manifest(**over):
    kw = dict(repo=REPO, pr_number=7, base_sha="aaa111", head_sha="bbb222",
              changed_files=["app.py"])
    kw.update(over)
    return build_manifest(**kw)


# Finding 7 ---------------------------------------------------------------

@pytest.mark.parametrize("bad", ["2", -1, True, 2.5])
def test_manifest_built_generation_must_be_nonnegative_int(bad):
    ledger = Ledger(InMemoryLedgerBackend())
    with pytest.raises(ValueError):
        ledger.append_event(REPO, 7, "bbb222",
                            _evt("e1", "manifest_built", {"generation": bad}))
    # Rejected event must not consume the idempotency marker.
    stored, created = ledger.append_event(
        REPO, 7, "bbb222", _evt("e1", "manifest_built", {"generation": 2}))
    assert created and stored.seq == 1  # nosec B101


def test_manifest_built_valid_generation_accepted():
    ledger = Ledger(InMemoryLedgerBackend())
    _stored, created = ledger.append_event(
        REPO, 7, "bbb222", _evt("e1", "manifest_built", {"generation": 0}))
    assert created  # nosec B101


# Finding 8 ---------------------------------------------------------------

def test_range_reads_return_detached_copies():
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    ledger.append_event(REPO, 7, "bbb222",
                        _evt("e1", "note", {"nested": {"x": 1}}))
    key = state_key(REPO, 7, "bbb222")
    rows = backend.lrange_json(key)
    rows[0]["payload"]["nested"]["x"] = 999
    rows[0]["payload"]["injected"] = True
    fresh = backend.lrange_json(key)
    assert fresh[0]["payload"]["nested"]["x"] == 1  # nosec B101
    assert "injected" not in fresh[0]["payload"]  # nosec B101
    # Mutating Ledger.events results must not corrupt stored events either.
    evs = ledger.events(REPO, 7, "bbb222")
    evs[0].payload["nested"]["x"] = 555
    assert ledger.events(REPO, 7, "bbb222")[0].payload["nested"]["x"] == 1  # nosec B101


# Finding 9 ---------------------------------------------------------------

def test_seq_unique_under_concurrent_appends():
    ledger = Ledger(InMemoryLedgerBackend())

    def append(i):
        return ledger.append_event(REPO, 7, "bbb222",
                                   _evt(f"e{i}", "note", {"i": i}))

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(append, range(20)))
    assert all(created for _ev, created in results)  # nosec B101
    seqs = sorted(ev.seq for ev, _created in results)
    assert seqs == list(range(1, 21))  # nosec B101
    assert len(ledger.events(REPO, 7, "bbb222")) == 20  # nosec B101


# Finding 10 --------------------------------------------------------------

def test_projector_seeds_generation_and_hash_after_trim():
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    manifest = _manifest(head_generation=4)
    ledger.persist_manifest(manifest)
    # Simulate trimming: only note events remain in the capped list.
    ledger.append_event(REPO, 7, "bbb222", _evt("n1", "note", {"text": "hi"}))
    state = Projector(backend).project(REPO, 7, "bbb222")
    assert state.generation == 4  # nosec B101
    assert state.manifest_hash == manifest.context_hash  # nosec B101


def test_manifest_built_event_wins_over_seed():
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    ledger.persist_manifest(_manifest(head_generation=4))
    ledger.append_event(REPO, 7, "bbb222",
                        _evt("e1", "manifest_built",
                             {"generation": 9, "manifest_hash": "abc"}))
    state = Projector(backend).project(REPO, 7, "bbb222")
    assert state.generation == 9  # nosec B101
    assert state.manifest_hash == "abc"  # nosec B101


# Finding 11 --------------------------------------------------------------

def test_persist_manifest_rejects_hash_mismatch():
    ledger = Ledger(InMemoryLedgerBackend())
    manifest = _manifest()
    manifest.head_sha = "tampered-after-build"  # caller mutation post-build
    with pytest.raises(ValueError):
        ledger.persist_manifest(manifest)


# Finding 12 --------------------------------------------------------------

def test_dedupe_marker_ttl_equals_list_ttl():
    assert LEDGER_TTL_S == MANIFEST_TTL_S  # nosec B101


def test_append_event_push_failure_releases_nx_marker_for_retry():
    # If the list push fails after the NX marker is written, the marker must
    # be released so a retry of the same event_id is not silently discarded.
    backend = InMemoryLedgerBackend()
    ledger = Ledger(backend)
    event = LedgerEvent(event_id="evt-retry", kind="note", idempotency_key="evt-retry", payload={"x": 1})

    original_push = backend.rpush_json_capped

    def failing_push(*args, **kwargs):
        raise RuntimeError("push boom")

    backend.rpush_json_capped = failing_push  # type: ignore[method-assign]
    try:
        try:
            ledger.append_event(REPO, 3, "bbb222", event)
            raise AssertionError("append_event should have raised")  # nosec B101
        except RuntimeError:
            pass
    finally:
        backend.rpush_json_capped = original_push  # type: ignore[method-assign]

    stored, created = ledger.append_event(REPO, 3, "bbb222", event)
    assert created is True  # nosec B101
    assert [e.event_id for e in ledger.events(REPO, 3, "bbb222")] == ["evt-retry"]  # nosec B101
