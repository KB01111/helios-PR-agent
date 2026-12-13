"""Workflow context manifest, event ledger and specialist selection.

Large artifacts (diffs, transcripts, raw tool output) are stored as *refs
only* (urls / ids / keys) in the manifest and ledger payloads -- never the
artifact bodies themselves.  Replay (``project``) uses recorded payloads
only and never recomputes anything, so a fresh projector over the same
backend reconstructs the same state.

This module is importable without ``store``/redis: the real store module is
only imported lazily when no backend is supplied.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, Field, model_validator

__all__ = [
    "IndexCoverage",
    "ContextManifest",
    "build_manifest",
    "compute_context_hash",
    "LedgerEvent",
    "LedgerBackend",
    "StoreProtocol",
    "InMemoryLedgerBackend",
    "StoreAdapter",
    "Ledger",
    "PRState",
    "Projector",
    "PRProjector",
    "LedgerProjector",
    "project",
    "manifest_key",
    "state_key",
    "event_key",
    "ledger_key",
    "persist_manifest",
    "load_manifest",
    "AgentTaskSpec",
    "AgentTaskResult",
    "select_specialists",
]

LEDGER_CAP = 500
MANIFEST_TTL_S = 14 * 24 * 3600
# Finding 12: dedupe markers and the ledger list share one TTL constant so
# a marker can never expire before the list it guards (and vice versa).
LEDGER_TTL_S = MANIFEST_TTL_S
PAYLOAD_STRING_CAP = 2000

# ---------------------------------------------------------------------------
# Keys (distinct wf* prefixes -- never prstate:/eval:, would collide)
# ---------------------------------------------------------------------------


SHADOW_FILES_GAP = "shadow manifest: changed files not enumerated at webhook ingress"


def manifest_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfmanifest:{str(repo).lower()}:{int(pr_number)}:{str(head_sha).lower()}"


def state_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfstate:{str(repo).lower()}:{int(pr_number)}:{str(head_sha).lower()}"


# The ledger list lives under wfstate: (one ordered list per PR head).
ledger_key = state_key


def event_key(repo: str, pr_number: int, head_sha: str, event_id: str) -> str:
    return f"wfevt:{str(repo).lower()}:{int(pr_number)}:{str(head_sha).lower()}:{event_id}"


# ---------------------------------------------------------------------------
# Index coverage + context manifest
# ---------------------------------------------------------------------------


class IndexCoverage(BaseModel):
    complete: bool
    indexed_files: int = 0
    total_files: int | None = None
    truncated: bool = False
    omitted: list[str] = Field(default_factory=list)


def _canonical_hash(data: dict) -> str:
    payload = {k: v for k, v in data.items() if k not in ("context_hash", "created_at")}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_context_hash(manifest: "ContextManifest") -> str:
    """Recompute the hash (hash and created_at excluded, keys sorted)."""
    return _canonical_hash(manifest.model_dump(mode="json"))


class ContextManifest(BaseModel):
    """Point-in-time, hash-stamped snapshot of everything a review may use.

    Large artifacts are referenced by id/url/key only (see module docstring);
    never embed diffs/transcripts here.
    """

    schema_version: str = "1"
    tenant_id: str | None = None
    repo: str
    pr_number: int
    base_sha: str
    head_sha: str
    merge_base_sha: str | None = None
    head_generation: int = 1
    candidate_merge_identity: str | None = None
    changed_files: list[Any] = Field(default_factory=list)
    changed_symbols: list[Any] = Field(default_factory=list)
    affected_dependencies: list[Any] = Field(default_factory=list)
    repository_contracts: list[Any] = Field(default_factory=list)
    relevant_code_references: list[Any] = Field(default_factory=list)
    linked_requirements: list[Any] = Field(default_factory=list)
    external_findings: list[Any] = Field(default_factory=list)
    internal_findings: list[Any] = Field(default_factory=list)
    verification_evidence: list[Any] = Field(default_factory=list)
    previous_fix_attempts: list[Any] = Field(default_factory=list)
    unresolved_questions: list[Any] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)
    policy_version: str = "workflow-v1"
    index_version: str = "1"
    context_hash: str = ""
    remaining_budget: dict | None = None
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    @model_validator(mode="after")
    def _defaults_and_hash(self) -> "ContextManifest":
        if not self.candidate_merge_identity and self.base_sha and self.head_sha:
            self.candidate_merge_identity = f"{self.base_sha}..{self.head_sha}"
        if not self.context_hash:
            self.context_hash = compute_context_hash(self)
        return self


def build_manifest(**kw: Any) -> ContextManifest:
    """Build a manifest, computing ``context_hash`` over canonical JSON.

    ``created_at`` is excluded from the hash so two builds over identical
    content are stable regardless of wall-clock time; changing any content
    field (e.g. ``head_sha``) changes the hash.
    """
    manifest = ContextManifest(**kw)
    manifest.context_hash = compute_context_hash(manifest)
    return manifest


# ---------------------------------------------------------------------------
# Ledger events
# ---------------------------------------------------------------------------


def _cap_payload_strings(payload: Any) -> tuple[Any, list[str]]:
    truncated: list[str] = []

    def walk(value: Any, path: str) -> Any:
        if isinstance(value, str) and len(value) > PAYLOAD_STRING_CAP:
            truncated.append(path)
            return value[:PAYLOAD_STRING_CAP]
        if isinstance(value, dict):
            return {k: walk(v, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v, f"{path}[{i}]") for i, v in enumerate(value)]
        return value

    capped = walk(payload, "")
    return capped, sorted(set(truncated))


class LedgerEvent(BaseModel):
    seq: int | None = None
    event_id: str
    kind: str
    payload: dict = Field(default_factory=dict)
    idempotency_key: str = ""
    at: float = Field(default_factory=time.time)

    @model_validator(mode="after")
    def _cap_payload(self) -> "LedgerEvent":
        capped, truncated = _cap_payload_strings(dict(self.payload or {}))
        if truncated:
            capped["_truncated"] = True
            capped["_truncated_keys"] = truncated
        self.payload = capped
        if not self.idempotency_key:
            self.idempotency_key = self.event_id
        return self


# ---------------------------------------------------------------------------
# Backend protocol + adapters over the actual store.py names
#
# backend/store.py exposes: rset(key, value, ex=None, nx=False),
# rget(key), rset_json/rget_json, rlpush_json_capped(key, obj, cap, ex=None)
# (LPUSH newest-first) and rlrange_json(key, start, stop).
# The protocol below is the minimal surface the ledger needs; adapters
# translate between it and whichever concrete backend is supplied.
# ---------------------------------------------------------------------------


@runtime_checkable
class LedgerBackend(Protocol):
    def nx_set(self, key: str, val: str, ttl: int | None = None) -> bool: ...
    def rpush_json_capped(self, key: str, obj: object, cap: int, ex: int | None = None) -> int: ...
    def lrange_json(self, key: str, start: int = 0, stop: int = -1) -> list: ...
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, val: str, ttl: int | None = None) -> None: ...


StoreProtocol = LedgerBackend


class InMemoryLedgerBackend:
    """In-process backend (tests / recovery). Lists are chronological."""

    def __init__(self) -> None:
        self._kv: dict[str, str] = {}
        self._lists: dict[str, list] = {}
        # Finding 9: locks make nx_set / push atomic wrt seq allocation.
        self._lock = threading.RLock()
        self._key_locks: dict[str, threading.RLock] = {}

    @contextmanager
    def lock(self, key: str):
        with self._lock:
            lk = self._key_locks.setdefault(key, threading.RLock())
        lk.acquire()
        try:
            yield True
        finally:
            lk.release()

    # kv surface
    def nx_set(self, key: str, val: str, ttl: int | None = None) -> bool:
        with self._lock:
            if key in self._kv:
                return False
            self._kv[key] = val
            return True

    def set(self, key: str, val: str, ttl: int | None = None) -> None:
        with self._lock:
            self._kv[key] = val

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._kv.get(key)

    def delete(self, key: str) -> bool:
        with self._lock:
            return self._kv.pop(key, None) is not None

    # aliases matching store.py names
    def rset(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx:
            return self.nx_set(key, value, ex)
        self.set(key, value, ex)
        return True

    def rget(self, key: str) -> str | None:
        return self.get(key)

    def rset_json(self, key: str, obj: object, ex: int | None = None, nx: bool = False) -> bool:
        return self.rset(key, json.dumps(obj, separators=(",", ":")), ex=ex, nx=nx)

    def rget_json(self, key: str) -> object | None:
        raw = self.get(key)
        return None if raw is None else json.loads(raw)

    # list surface (chronological; RPUSH semantics)
    def rpush_json_capped(self, key: str, obj: object, cap: int, ex: int | None = None) -> int:
        with self._lock:  # finding 9: atomic wrt Ledger seq allocation
            items = self._lists.setdefault(key, [])
            items.append(copy.deepcopy(obj))  # finding 8: detached on write
            if cap and len(items) > cap:
                del items[: len(items) - cap]
            return len(items)

    def lrange_json(self, key: str, start: int = 0, stop: int = -1) -> list:
        with self._lock:
            items = self._lists.get(key, [])
            end = None if stop == -1 else stop + 1
            # Finding 8: detached copies so caller mutation cannot corrupt.
            return copy.deepcopy(list(items[start:end]))

    def lrange(self, key: str, start: int = 0, stop: int = -1) -> list[str]:
        return [json.dumps(v, separators=(",", ":")) if not isinstance(v, str) else v
                for v in self.lrange_json(key, start, stop)]

    def rlrange_json(self, key: str, start: int = 0, stop: int = -1) -> list:
        # store.py rlrange is newest-first; mirror that for drop-in use.
        return list(reversed(self.lrange_json(key, start, stop)))

    def rlpush_json_capped(self, key: str, obj: object, cap: int, ex: int | None = None) -> int:
        with self._lock:
            items = self._lists.setdefault(key, [])
            items.insert(0, copy.deepcopy(obj))
            if cap and len(items) > cap:
                del items[cap:]
            return len(items)


class StoreAdapter:
    """Adapt the real ``backend/store.py`` module to the ledger protocol."""

    def __init__(self, store_module: Any = None) -> None:
        if store_module is None:
            import store as store_module  # lazy: keep module importable sans store
        self._store = store_module
        self._local_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.RLock()

    @contextmanager
    def lock(self, key: str):
        """Finding 9: delegate to store key_lock/lock when exposed, else
        fall back to a per-key thread lock (single-process correctness)."""
        for name in ("key_lock", "lock"):
            fn = getattr(self._store, name, None)
            if callable(fn):
                try:
                    with fn(key) as token:
                        yield token
                    return
                except TypeError:
                    break
        with self._locks_guard:
            lk = self._local_locks.setdefault(key, threading.RLock())
        lk.acquire()
        try:
            yield True
        finally:
            lk.release()

    def nx_set(self, key: str, val: str, ttl: int | None = None) -> bool:
        return bool(self._store.rset(key, val, ex=ttl, nx=True))

    def set(self, key: str, val: str, ttl: int | None = None) -> None:
        self._store.rset(key, val, ex=ttl)

    def get(self, key: str) -> str | None:
        return self._store.rget(key)

    def delete(self, key: str) -> bool:
        fn = getattr(self._store, "rdelete", None) or getattr(self._store, "delete", None)
        if callable(fn):
            return bool(fn(key))
        return False

    def rlpush_json_capped(self, key: str, obj: object, cap: int, ex: int | None = None) -> int:
        # store has no RPUSH variant; rlpush is newest-first (the ledger
        # detects the rl* name and reverses on read to restore order).
        return int(self._store.rlpush_json_capped(key, obj, cap, ex=ex))

    def lrange_json(self, key: str, start: int = 0, stop: int = -1) -> list:
        return list(self._store.rlrange_json(key, start, stop))


def _default_backend() -> Any:
    return StoreAdapter()


def _backend_nx_set(backend: Any, key: str, val: str, ttl: int | None) -> bool:
    if hasattr(backend, "nx_set"):
        return bool(backend.nx_set(key, val, ttl))
    if hasattr(backend, "rset"):
        return bool(backend.rset(key, val, ex=ttl, nx=True))
    if hasattr(backend, "set"):
        try:
            return bool(backend.set(key, val, ttl, nx=True))
        except TypeError:
            return bool(backend.set(key, val, nx=True))
    raise TypeError("backend provides no nx_set/rset/set")


def _backend_delete(backend: Any, key: str) -> bool:
    """Best-effort key release (used to un-burn an NX marker whose push failed)."""
    for name in ("delete", "rdelete", "rdel"):
        fn = getattr(backend, name, None)
        if callable(fn):
            try:
                return bool(fn(key))
            except TypeError:
                continue
    return False


def _backend_get(backend: Any, key: str) -> str | None:
    if hasattr(backend, "get"):
        val = backend.get(key)
    elif hasattr(backend, "rget"):
        val = backend.rget(key)
    elif hasattr(backend, "rget_json"):
        val = backend.rget_json(key)
        return None if val is None else (val if isinstance(val, str) else json.dumps(val))
    else:
        raise TypeError("backend provides no get/rget")
    return None if val is None else (val if isinstance(val, str) else str(val))


def _backend_set(backend: Any, key: str, val: str, ttl: int | None) -> None:
    if hasattr(backend, "set") and hasattr(backend, "nx_set"):
        backend.set(key, val, ttl)
    elif hasattr(backend, "rset"):
        backend.rset(key, val, ex=ttl)
    elif hasattr(backend, "set"):
        try:
            backend.set(key, val, ttl)
        except TypeError:
            backend.set(key, val)
    else:
        raise TypeError("backend provides no set/rset")


def _backend_lock(backend: Any, key: str):
    """Finding 9: backend lock context manager if one is exposed, else none.
    Guarded with try so lock-less backends keep working unlocked."""
    try:
        for name in ("lock", "key_lock"):
            fn = getattr(backend, name, None)
            if callable(fn):
                try:
                    cm = fn(key)
                except TypeError:
                    continue
                if hasattr(cm, "__enter__"):
                    return cm
            elif fn is not None and hasattr(fn, "__enter__"):
                return fn
    except Exception:
        return nullcontext()
    return nullcontext()


def _validate_manifest_generation(event: "LedgerEvent") -> None:
    """Finding 7: manifest_built generation must be a non-negative int."""
    if event.kind != "manifest_built":
        return
    payload = event.payload or {}
    for field in ("generation", "head_generation"):
        if field in payload and payload[field] is not None:
            gen = payload[field]
            if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
                raise ValueError(f"manifest_built {field} must be a non-negative int, got {gen!r}")


def _backend_push(backend: Any, key: str, obj: dict, cap: int, ex: int | None = LEDGER_TTL_S) -> bool:
    """Push one JSON event. Returns True if stored newest-first (LPUSH).
    Finding 12: list TTL == dedupe-marker TTL (same constant)."""
    if hasattr(backend, "rpush_json_capped"):
        try:
            backend.rpush_json_capped(key, obj, cap, ex=ex)
        except TypeError:
            try:
                backend.rpush_json_capped(key, obj, cap, ex)
            except TypeError:
                backend.rpush_json_capped(key, obj, cap)
        return False
    if hasattr(backend, "rlpush_json_capped"):
        try:
            backend.rlpush_json_capped(key, obj, cap, ex=ex)
        except TypeError:
            try:
                backend.rlpush_json_capped(key, obj, cap, ex)
            except TypeError:
                backend.rlpush_json_capped(key, obj, cap)
        return True
    if hasattr(backend, "rpush"):
        backend.rpush(key, json.dumps(obj))
        return False
    if hasattr(backend, "lpush"):
        backend.lpush(key, json.dumps(obj))
        return True
    # Fallback: plain list append on a dict-shaped backend attribute.
    for attr in ("_lists", "lists", "_data"):
        store = getattr(backend, attr, None)
        if isinstance(store, dict):
            items = store.setdefault(key, [])
            items.append(obj)
            if cap and len(items) > cap:
                del items[: len(items) - cap]
            return False
    raise TypeError("backend provides no capped-push method")


def _backend_range(backend: Any, key: str, newest_first: bool) -> list[dict]:
    raw: Any = None
    for name in ("lrange_json", "rlrange_json", "lrange", "rlrange", "list_range"):
        fn = getattr(backend, name, None)
        if callable(fn):
            raw = fn(key, 0, -1)
            newest_first = newest_first or name.startswith("rl")
            break
    if raw is None:
        for attr in ("_lists", "lists", "_data"):
            store = getattr(backend, attr, None)
            if isinstance(store, dict):
                raw = list(store.get(key, []))
                break
    if raw is None:
        raise TypeError("backend provides no list-range method")
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(copy.deepcopy(item))  # finding 8: detached rows
        elif isinstance(item, str):
            try:
                parsed = json.loads(item)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                out.append(parsed)
        elif item is not None:
            out.append(item)  # type: ignore[arg-type]
    if newest_first:
        out.reverse()
    return out


class Ledger:
    """Append-only, idempotent per-head event ledger over a minimal backend."""

    def __init__(self, backend: Any = None, *, cap: int = LEDGER_CAP) -> None:
        self.backend = backend if backend is not None else _default_backend()
        self.cap = cap

    # -- events ------------------------------------------------------------
    def events(self, repo: str, pr_number: int, head_sha: str) -> list[LedgerEvent]:
        key = state_key(repo, pr_number, head_sha)
        newest_first = hasattr(self.backend, "rlpush_json_capped") and not hasattr(
            self.backend, "rpush_json_capped"
        )
        try:
            rows = _backend_range(self.backend, key, newest_first)
        except TypeError:
            return []
        events: list[LedgerEvent] = []
        for row in rows:
            if isinstance(row, dict):
                try:
                    events.append(LedgerEvent(**row))
                except Exception:  # nosec B112 - skip malformed retained row
                    continue
        return events

    def append_event(
        self, repo: str, pr_number: int, head_sha: str, event: LedgerEvent
    ) -> tuple[LedgerEvent, bool]:
        """NX-dedupe on ``wfevt:...`` then append. Duplicate event_id returns
        ``(event, False)`` and appends nothing."""
        _validate_manifest_generation(event)  # finding 7 (before consuming NX marker)
        key = event_key(repo, pr_number, head_sha, event.event_id)
        lock_key = f"wfledgerlock:{repo}:{pr_number}:{head_sha}"
        # Finding 9: seq compute + push under the backend lock when available.
        with _backend_lock(self.backend, lock_key):
            if not _backend_nx_set(self.backend, key, "1", LEDGER_TTL_S):  # finding 12
                return event, False
            stored = event.model_copy(deep=True)
            if stored.seq is None:
                stored.seq = len(self.events(repo, pr_number, head_sha)) + 1
            try:
                _backend_push(self.backend, state_key(repo, pr_number, head_sha),
                              stored.model_dump(mode="json"), self.cap, ex=LEDGER_TTL_S)
            except Exception:
                # The NX marker is already consumed; release it best-effort so
                # a retry of the same event_id is not silently discarded.
                try:
                    _backend_delete(self.backend, key)
                except Exception:
                    pass  # nosec B110 - marker release is best-effort; original error propagates
                raise
            return stored, True

    # -- manifest persistence ---------------------------------------------
    def persist_manifest(self, manifest: ContextManifest) -> str:
        # Finding 11: reject a manifest mutated after build (hash mismatch).
        expected = compute_context_hash(manifest)
        if manifest.context_hash != expected:
            raise ValueError("manifest context_hash mismatch")
        key = manifest_key(manifest.repo, manifest.pr_number, manifest.head_sha)
        _backend_set(self.backend, key,
                     json.dumps(manifest.model_dump(mode="json"), sort_keys=True),
                     MANIFEST_TTL_S)
        return key

    save_manifest = persist_manifest

    def load_manifest(self, repo: str, pr_number: int, head_sha: str) -> ContextManifest:
        key = manifest_key(repo, pr_number, head_sha)
        raw = _backend_get(self.backend, key)
        if raw is None:
            raise KeyError(key)
        manifest = ContextManifest(**json.loads(raw))
        expected = compute_context_hash(manifest)
        if manifest.context_hash and manifest.context_hash != expected:
            raise ValueError("manifest context_hash mismatch")
        return manifest

    get_manifest = load_manifest

    # -- projection ---------------------------------------------------------
    def project(self, repo: str, pr_number: int, head_sha: str) -> "PRState":
        events = self.events(repo, pr_number, head_sha)
        # Finding 10 (chosen approach: projector seeding, not a synthetic
        # checkpoint event): if ledger trimming dropped every
        # manifest_built event, seed generation/hash from the persisted
        # manifest (which outlives the capped list) so a fresh projector
        # still yields them. This avoids idempotency hazards of synthetic
        # checkpoint events in the dedupe-NX space.
        seed = None
        if not any(ev.kind in ("manifest_built", "manifest_checkpoint") for ev in events):
            try:
                manifest = self.load_manifest(repo, pr_number, head_sha)
            except Exception:
                manifest = None
            if manifest is not None:
                seed = {"generation": manifest.head_generation,
                        "manifest_hash": manifest.context_hash,
                        "coverage_gaps": list(manifest.coverage_gaps or [])}
        return _project_events(repo, pr_number, head_sha, events, seed=seed)


# Module-level manifest persistence (backend-first, mirrors Ledger methods).
def persist_manifest(backend: Any, manifest: ContextManifest) -> str:
    return Ledger(backend).persist_manifest(manifest)


def load_manifest(backend: Any, repo: str, pr_number: int, head_sha: str) -> ContextManifest:
    return Ledger(backend).load_manifest(repo, pr_number, head_sha)


# ---------------------------------------------------------------------------
# Projection: deterministic fold of recorded payloads only (no recompute)
# ---------------------------------------------------------------------------


class PRState(BaseModel):
    repo: str
    pr_number: int
    head_sha: str
    generation: int = 1
    stage: str = "NEW"
    manifest_hash: str | None = None
    version: int = 0
    open_questions: list[str] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)
    event_count: int = 0
    updated_at: float = 0.0


def _project_events(
    repo: str, pr_number: int, head_sha: str, events: list[LedgerEvent], seed: dict | None = None
) -> PRState:
    """Fold events in seq/append order. Uses recorded payloads only --
    nothing is recomputed, so replay after restart/compaction is exact.
    ``seed`` (finding 10) pre-populates generation/hash when trimming
    dropped manifest_built events; later events still override it."""
    st = PRState(repo=repo, pr_number=int(pr_number), head_sha=head_sha)
    if seed:
        if seed.get("generation") is not None:
            st.generation = int(seed["generation"])
        if seed.get("manifest_hash"):
            st.manifest_hash = seed["manifest_hash"]
        if seed.get("coverage_gaps"):
            st.coverage_gaps = [str(x) for x in seed["coverage_gaps"]]
    for ev in events:
        p = ev.payload or {}
        kind = ev.kind
        if kind in ("manifest_built", "manifest_checkpoint"):
            st.stage = str(p.get("stage") or "MANIFEST_BUILT")
            st.manifest_hash = p.get("manifest_hash") or p.get("context_hash") or p.get("hash") or st.manifest_hash
            gen = p.get("generation", p.get("head_generation"))
            if gen is not None:
                st.generation = int(gen)
            if isinstance(p.get("coverage_gaps"), list):
                st.coverage_gaps = [str(x) for x in p["coverage_gaps"]]
        elif kind == "stage_changed":
            st.stage = str(p.get("stage") or p.get("to") or p.get("new_stage") or st.stage)
        elif kind == "question_opened":
            qid = p.get("question_id") or p.get("id") or p.get("question")
            if qid is not None and str(qid) not in st.open_questions:
                st.open_questions.append(str(qid))
        elif kind in ("question_resolved", "question_closed"):
            qid = p.get("question_id") or p.get("id") or p.get("question")
            if qid is not None:
                st.open_questions = [q for q in st.open_questions if q != str(qid)]
        elif kind == "coverage_gap_added":
            gap = p.get("gap") or p.get("coverage_gap")
            if gap is not None and str(gap) not in st.coverage_gaps:
                st.coverage_gaps.append(str(gap))
        if isinstance(p.get("coverage_gaps"), list) and kind != "manifest_built":
            st.coverage_gaps = [str(x) for x in p["coverage_gaps"]]
        st.event_count += 1
        st.version = int(ev.seq) if ev.seq is not None else st.event_count
        if ev.at:
            st.updated_at = float(ev.at)
    return st


class Projector:
    """Stateless projector; a new instance over the same backend replays
    the identical state (restart recovery)."""

    def __init__(self, backend: Any = None) -> None:
        self.backend = backend

    def project(
        self, repo: str, pr_number: int, head_sha: str, backend: Any = None
    ) -> PRState:
        use = backend if backend is not None else self.backend
        ledger = use if isinstance(use, Ledger) else Ledger(use)
        return ledger.project(repo, pr_number, head_sha)

    __call__ = project


PRProjector = Projector
LedgerProjector = Projector


def project(
    repo: str, pr_number: int, head_sha: str, backend: Any = None
) -> PRState:
    return Projector(backend).project(repo, pr_number, head_sha)


# ---------------------------------------------------------------------------
# Specialist handoffs (pure, deterministic; no LLM calls)
# ---------------------------------------------------------------------------


class AgentTaskSpec(BaseModel):
    task_id: str
    task_type: str
    head_sha: str
    context_hash: str
    objective: str = ""
    allowed_tools: list[str] = Field(default_factory=list)
    allowed_paths: list[str] = Field(default_factory=list)
    required_evidence: list[str] = Field(default_factory=list)
    expected_output_schema: Any = None
    dependencies: list[str] = Field(default_factory=list)
    deadline: Any = None
    budget: Any = None


class AgentTaskResult(BaseModel):
    task_id: str
    observed_head_sha: str = ""
    verdict: str = ""
    findings: list[Any] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    affected_symbols: list[str] = Field(default_factory=list)
    recommended_tests: list[str] = Field(default_factory=list)
    coverage_gaps: list[str] = Field(default_factory=list)
    unresolved_questions: list[Any] = Field(default_factory=list)
    completion_status: str = "completed"


_ROLE_ORDER = [
    "primary_reviewer",
    "impact",
    "security",
    "performance",
    "architecture",
    "concurrency",
    "data",
    "test",
    "design",
    "independent_verifier",
    "coding_agent",
]

_FLAG_ROLES: dict[str, set[str]] = {
    "security": {"security_sensitive", "security", "auth", "auth_change",
                 "crypto", "secrets", "permissions"},
    "performance": {"perf_sensitive", "performance", "perf", "hot_path"},
    "data": {"db_change", "database", "data", "migration", "schema_change", "sql"},
    "concurrency": {"concurrency", "threading", "async_change", "race", "locks"},
    "design": {"ui_change", "ui", "frontend", "design", "ux", "styles"},
    "architecture": {"architecture", "architecture_change", "refactor",
                     "cross_cutting", "design_change"},
    "test": {"test_change", "tests", "testing", "test_coverage", "test"},
    "impact": {"impact", "api_change", "public_api", "cross_file",
               "dependency_change", "shared_library", "breaking_change"},
    "coding_agent": {"coding", "coding_agent", "fix_required", "needs_fix",
                     "patch_required", "implementation"},
    "independent_verifier": {"high_risk", "critical_risk", "independent_verification",
                             "verify_independently", "independent_verifier"},
}


def select_specialists(risk_band: str, flags: Any = ()) -> list[str]:
    """Deterministic role selection. ``primary_reviewer`` always runs;
    high/critical risk always adds ``independent_verifier``."""
    band = str(risk_band or "").strip().lower()
    raw = flags or ()
    if isinstance(raw, str):
        raw = [raw]
    norm = {str(f).strip().lower() for f in raw}
    roles: set[str] = {"primary_reviewer"}
    for role, triggers in _FLAG_ROLES.items():
        if norm & triggers:
            roles.add(role)
    if band in ("high", "critical"):
        roles.add("independent_verifier")
    if band == "critical":
        roles.add("independent_verifier")
    return [r for r in _ROLE_ORDER if r in roles]
