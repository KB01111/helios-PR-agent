"""Repo-specific memory service: CRUD, scoped retrieval, dismissal learning,
repo bootstrap, merged-PR extraction, and Actions-lite Markdown export.

Storage layout (Redis via ``store.py``, JSON values):
- ``mem:{repo}:{id}``            one ``MemoryEntry`` (capped at 500 per repo)
- ``repo:{repo}:profile``        detected languages, frameworks, commands
- ``memdismiss:{repo}:{hash}``   dismissal counter per finding stem
- ``finding:{repo}:{pr}:{fp}``   per-PR finding state (updated on dismissal)
"""
from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import json
import logging
import math
import posixpath
import re
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]

from pydantic import ValidationError

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

try:  # cwd=backend
    import datamodel as dm
    import github_app
    import redaction
    import store
    from sandboxes.providers_review import _glob_matches
    from workflow.learning import strip_invisible_chars, unsafe_policy_reason
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import redaction  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import _glob_matches  # type: ignore[no-redef]
    from backend.workflow.learning import strip_invisible_chars, unsafe_policy_reason  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.memory")

GITHUB_API = "https://api.github.com"

BOOTSTRAP_FILES: tuple[str, ...] = (
    "CONTRIBUTING.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".editorconfig",
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
)

_MANIFEST_FILES = frozenset({"package.json", "pyproject.toml", "Cargo.toml"})
_MEM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_GLOB_META_RE = re.compile(r"([\[\*\?])")
_EDITORCONFIG_INT_RANGE_RE = re.compile(r"^([+-]?\d+)\.\.([+-]?\d+)$")
_MAX_EDITORCONFIG_GLOBS = 20
_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "this", "that", "from", "into", "when", "where",
    "have", "has", "had", "not", "are", "was", "were", "will", "can", "should",
    "would", "could", "all", "any", "but", "you", "your", "our", "use", "using",
    "def", "return", "import", "class", "const", "let", "var", "true", "false",
    "none", "null", "self", "else", "elif", "try", "except", "pass", "async",
    "await", "pub", "fn", "struct", "impl", "mod", "function", "export", "default",
})

_UPDATABLE_FIELDS = frozenset({"text", "scope_globs", "blocking", "status", "confidence", "kind"})

# Guidance signal patterns for bootstrap docs and merged-PR review comments.
_GUIDANCE_RE = re.compile(
    r"(?i)\b(?:"
    r"remember|always|never|must|avoid|prefer|convention|invariant|"
    r"do\s+not|don'?t|make\s+sure|be\s+sure|ensure\s+that|"
    r"please\s+(?:always|never|avoid|use|prefer|ensure|keep|add|check)|"
    r"in\s+this\s+repo(?:sitory)?|we\s+(?:always|never|prefer|use|avoid|require)|"
    r"going\s+forward|for\s+future|note\s+for\s+future|rule\s*:|"
    r"requires?\s+|forbidden|prohibited|deprecated"
    r")\b"
)
_REMEMBER_PREFIX_RE = re.compile(
    r"(?i)^(?:@\S+\s*[:, -]*\s*)?(?:remember|learn)\s*[:,-]?\s+"
)
_NOISE_COMMENT_RE = re.compile(
    r"(?i)^(?:lgtm|looks\s+good|thanks?(?:\s+you)?|done|fixed|nice|ship\s+it|\+1|approved|merged)[\s!.?]*$"
)
_SPECULATIVE_COMMENT_RE = re.compile(
    r"(?i)(?:\b(?:"
    r"maybe|perhaps|not\s+sure|i\s+wonder|might\s+want\s+to|could\s+maybe|"
    r"just\s+a\s+thought|probably|i\s+guess|might\s+be\s+worth|feel\s+free\s+to\s+ignore"
    r")\b|^(?:nit|optional|fyi|imo)\s*[:\-])"
)
_MARKDOWN_LINK_ONLY_RE = re.compile(r"^\[[^\]]+\]\([^)]+\)$")

_MAX_BOOTSTRAP_DOC_FACTS = 10
_MAX_MERGED_PR_LEARNINGS = 5
_DISMISS_COUNTER_TTL_S = 180 * 24 * 3600


def _safe_float(
    value: Any,
    default: float,
    *,
    lo: float | None = None,
    hi: float | None = None,
) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(out):
        return default
    if lo is not None and out < lo:
        out = lo
    if hi is not None and out > hi:
        out = hi
    return out


def _safe_int(value: Any, default: int = 0, *, lo: int | None = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        out = int(value)
    except (TypeError, ValueError):
        return default
    if lo is not None and out < lo:
        out = lo
    return out


def is_poisoned_memory_text(text: str | None) -> str | None:
    """Return a reason code when ``text`` contains prompt injection or an unsafe
    policy override (disabling security scans, bypassing verification/merge gates,
    blanket finding suppression, or system-prompt spoofing), else ``None``."""
    return unsafe_policy_reason(text)


def _clean_memory_text(text: str, *, redact: bool = True) -> str:
    cleaned = strip_invisible_chars(text)
    if redact:
        cleaned = redaction.redact_text(cleaned)
    return cleaned.strip()


def _is_near_duplicate_tokens(
    toks_a: set[str],
    toks_b: set[str],
    *,
    threshold: float = 0.85,
) -> bool:
    if not toks_a or not toks_b:
        return False
    union = toks_a | toks_b
    return (len(toks_a & toks_b) / len(union)) >= threshold


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(stamp: Any) -> datetime | None:
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _norm_path(path: str) -> str:
    return str(path or "").strip().replace("\\", "/")


def _norm_globs(globs: Any) -> list[str]:
    if not isinstance(globs, list):
        return ["**"]
    cleaned: list[str] = []
    for g in globs:
        s = _norm_path(str(g or ""))
        if s and s not in cleaned:
            cleaned.append(s)
    return cleaned[:20] if cleaned else ["**"]


def _norm_dedupe_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).lower()


def _escape_glob_literal(path: str) -> str:
    """Escape glob metacharacters so a repo file path matches only itself."""
    return _GLOB_META_RE.sub(r"[\1]", path)


def valid_memory_id(mem_id: Any) -> bool:
    """Return True when ``mem_id`` is a valid memory entry identifier."""
    return isinstance(mem_id, str) and bool(_MEM_ID_RE.fullmatch(mem_id))


_valid_mem_id = valid_memory_id


def _generate_mem_id(repo: str, *, existing_ids: set[str] | None = None) -> str:
    for _ in range(8):
        candidate = uuid.uuid4().hex[:10]
        if existing_ids is not None:
            if candidate not in existing_ids:
                return candidate
        elif store.rget(dm.memory_key(repo, candidate)) is None:
            return candidate
    return uuid.uuid4().hex[:16]


def _load_all_raw(repo: str) -> list[dict[str, Any]]:
    prefix = dm.memory_prefix(repo)
    keys = store.rkeys(f"{prefix}*")
    if not keys:
        return []
    entries: list[dict[str, Any]] = []
    for item in store.rget_json_many(keys):
        if (
            isinstance(item, dict)
            and valid_memory_id(item.get("id"))
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ):
            entries.append(item)
    return entries


def _eviction_key(item: dict[str, Any], *, protected: bool = False) -> tuple[Any, ...]:
    """Smaller tuple = evicted sooner.

    Non-blocking entries are evicted before blocking ones; archived before
    active/pending; unused entries before used ones; protection breaks ties
    only within the same retention priority tier; oldest / least recently
    used first.
    """
    is_blocking = 1 if (item.get("blocking") and item.get("status") != "archived") else 0
    status_rank = 0 if item.get("status") == "archived" else 1
    hits = _safe_int(item.get("hits"), 0)
    last_used = str(item.get("last_used") or "")
    used = 1 if (last_used or hits > 0) else 0
    is_protected = 1 if protected else 0
    created = str(item.get("created_at") or "")
    return (is_blocking, status_rank, used, is_protected, last_used, hits, created, str(item.get("id") or ""))


def _prune_entries_to_cap(
    repo: str,
    entries: list[dict[str, Any]],
    *,
    protect_ids: set[str] | None = None,
    collect_errors: list[str] | None = None,
) -> int:
    """Enforce ``MEMORY_MAX_ENTRIES_PER_REPO`` over ``entries`` in a single pass."""
    cap = max(1, int(dm.MEMORY_MAX_ENTRIES_PER_REPO))
    excess = len(entries) - cap
    if excess <= 0:
        return 0
    protected = protect_ids or set()
    candidates = sorted(
        entries,
        key=lambda e: _eviction_key(e, protected=str(e.get("id") or "") in protected),
    )
    victims = candidates[:excess]
    removed = 0
    for victim in victims:
        vid = str(victim.get("id") or "")
        if not vid:
            continue
        try:
            with store.key_lock(f"memlock:{repo.lower()}:{vid}"):
                if store.rdelete(dm.memory_key(repo, vid)) > 0:
                    removed += 1
        except Exception as exc:
            if collect_errors is None:
                raise
            log.warning("memory.prune: delete %s/%s failed (%s)", repo, vid, type(exc).__name__)
            collect_errors.append(f"prune {vid}: {type(exc).__name__}")
    return removed


def _prune_to_cap(repo: str, *, protect_id: str | None = None) -> int:
    """Enforce ``MEMORY_MAX_ENTRIES_PER_REPO`` by LRU-pruning oldest unused non-blocking entries."""
    entries = _load_all_raw(repo)
    protect_ids = {protect_id} if protect_id else None
    return _prune_entries_to_cap(repo, entries, protect_ids=protect_ids)


def _prepare_memory_entry(
    repo: str,
    entry: dm.MemoryEntry | dict[str, Any],
    *,
    existing_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Normalize and validate a memory entry without writing it to storage."""
    dm.memory_prefix(repo)
    if isinstance(entry, dm.MemoryEntry):
        data = entry.model_dump()
    elif isinstance(entry, dict):
        data = dict(entry)
    else:
        raise TypeError("entry must be a MemoryEntry or dict")

    if isinstance(data.get("text"), str):
        raw_text = strip_invisible_chars(data["text"]).strip()
        poison_raw = is_poisoned_memory_text(raw_text)
        if poison_raw:
            raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
        cleaned_text = _clean_memory_text(raw_text, redact=True)
        poison_clean = is_poisoned_memory_text(cleaned_text)
        if poison_clean:
            raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
        data["text"] = cleaned_text
    if "expires_at" in data and data["expires_at"] is not None:
        if _parse_iso(data["expires_at"]) is None:
            raise ValueError(f"invalid expires_at timestamp: {data['expires_at']!r}")
    if "scope_globs" in data:
        data["scope_globs"] = _norm_globs(data["scope_globs"])
    else:
        data["scope_globs"] = ["**"]

    supplied_id = str(data.get("id") or "").strip()
    if supplied_id:
        if not valid_memory_id(supplied_id):
            raise ValueError("invalid memory id")
        mem_id = supplied_id
    else:
        mem_id = _generate_mem_id(repo, existing_ids=existing_ids)
    data["id"] = mem_id

    if not data.get("created_at"):
        data["created_at"] = _now_iso()

    raw_dismissal_ids = data.get("_dismissal_ids")
    validated = dm.MemoryEntry.model_validate(data).model_dump()
    validated["scope_globs"] = _norm_globs(validated["scope_globs"])
    if isinstance(raw_dismissal_ids, list):
        cleaned_ids = [str(x) for x in raw_dismissal_ids if isinstance(x, str) and x][-64:]
        if cleaned_ids:
            validated["_dismissal_ids"] = cleaned_ids
    return validated


def _repo_lock_key(repo: str) -> str:
    return f"memrepolock:{repo.lower()}"


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def list_memories(
    repo: str,
    *,
    status: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List repo memories, optionally filtered by ``status`` and/or ``kind``."""
    entries = _load_all_raw(repo)
    if status is not None:
        entries = [e for e in entries if e.get("status") == status]
    if kind is not None:
        entries = [e for e in entries if e.get("kind") == kind]
    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id") or "")), reverse=True)
    return entries


def get_memory(repo: str, mem_id: str) -> dict[str, Any] | None:
    """Fetch a single memory entry by id, or ``None`` if absent."""
    # Always validate repo first.
    dm.memory_prefix(repo)
    if not valid_memory_id(mem_id):
        return None
    raw = store.rget_json(dm.memory_key(repo, mem_id))
    return raw if isinstance(raw, dict) else None


def add_memory(repo: str, entry: dm.MemoryEntry | dict[str, Any]) -> dict[str, Any]:
    """Create and persist a memory entry, enforcing the per-repo entry cap."""
    dm.memory_prefix(repo)
    with store.key_lock(_repo_lock_key(repo)):
        validated = _prepare_memory_entry(repo, entry)
        mem_id = validated["id"]
        store.rset_json(dm.memory_key(repo, mem_id), validated)
        entries = _load_all_raw(repo)
        cap = max(1, int(dm.MEMORY_MAX_ENTRIES_PER_REPO))
        excess = len(entries) - cap
        if excess > 0:
            victims = sorted(
                entries,
                key=lambda e: _eviction_key(e, protected=str(e.get("id") or "") == mem_id),
            )[:excess]
            victim_ids = {str(v.get("id") or "") for v in victims}
            if mem_id in victim_ids:
                store.rdelete(dm.memory_key(repo, mem_id))
                raise ValueError(
                    "Repository memory is at capacity; archive an existing rule before adding a new one."
                )
            for vid in victim_ids:
                if vid:
                    with store.key_lock(f"memlock:{repo.lower()}:{vid}"):
                        store.rdelete(dm.memory_key(repo, vid))
        return validated


def _update_memory_record(
    repo: str,
    mem_id: str,
    patch: dict[str, Any],
    *,
    append_dismissal_id: str | None = None,
) -> dict[str, Any] | None:
    """Apply mutable field updates atomically under the entry lock, preserving
    internal dismissal-idempotency metadata."""
    dm.memory_prefix(repo)
    if not valid_memory_id(mem_id):
        return None
    if not isinstance(patch, dict):
        raise TypeError("patch must be a dict")
    key = dm.memory_key(repo, mem_id)
    with store.key_lock(f"memlock:{repo.lower()}:{mem_id}"):
        existing = store.rget_json(key)
        if not isinstance(existing, dict):
            return None
        merged = dict(existing)
        for field_key, value in patch.items():
            if field_key not in _UPDATABLE_FIELDS:
                continue
            if field_key == "text" and isinstance(value, str):
                raw_text = strip_invisible_chars(value).strip()
                poison_raw = is_poisoned_memory_text(raw_text)
                if poison_raw:
                    raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
                cleaned_text = _clean_memory_text(raw_text, redact=True)
                poison_clean = is_poisoned_memory_text(cleaned_text)
                if poison_clean:
                    raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
                merged[field_key] = cleaned_text
            elif field_key == "scope_globs":
                merged[field_key] = _norm_globs(value)
            else:
                merged[field_key] = value
        validated = dm.MemoryEntry.model_validate(merged).model_dump()
        validated["scope_globs"] = _norm_globs(validated["scope_globs"])
        existing_dids = existing.get("_dismissal_ids")
        dids: list[str] = (
            [str(x) for x in existing_dids if isinstance(x, str) and x]
            if isinstance(existing_dids, list)
            else []
        )
        if append_dismissal_id and append_dismissal_id not in dids:
            dids.append(append_dismissal_id)
        if dids:
            validated["_dismissal_ids"] = dids[-64:]
        existing_mids = existing.get("_merged_ids")
        mids: list[str] = (
            [str(x) for x in existing_mids if isinstance(x, str) and x]
            if isinstance(existing_mids, list)
            else []
        )
        if mids:
            validated["_merged_ids"] = mids[-64:]
        store.rset_json(key, validated)
        return validated


def update_memory(repo: str, mem_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Safely update mutable fields (text, scope_globs, blocking, status, confidence, kind)."""
    return _update_memory_record(repo, mem_id, patch)


def delete_memory(repo: str, mem_id: str) -> bool:
    """Delete one memory entry. Returns ``True`` if a record was removed."""
    dm.memory_prefix(repo)
    if not valid_memory_id(mem_id):
        return False
    with store.key_lock(f"memlock:{repo.lower()}:{mem_id}"):
        return store.rdelete(dm.memory_key(repo, mem_id)) > 0


def approve_memory(repo: str, mem_id: str) -> dict[str, Any] | None:
    """Mark a pending/archived memory entry as ``active``."""
    return update_memory(repo, mem_id, {"status": "active"})


def export_memories(repo: str) -> list[dict[str, Any]]:
    """Export all memory entries for ``repo`` as plain JSON-serializable dicts."""
    return list_memories(repo)


def import_memories(repo: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """Import memory entries for ``repo``, skipping duplicates/invalid items and
    reporting storage/pruning failures separately."""
    dm.memory_prefix(repo)
    with store.key_lock(_repo_lock_key(repo)):
        existing = _load_all_raw(repo)
        all_entries = list(existing)
        seen_ids = {str(e.get("id") or "") for e in existing}
        seen_sigs = {
            (
                str(e.get("kind") or "learning"),
                _norm_dedupe_text(str(e.get("text") or "")),
                tuple(sorted(_norm_globs(e.get("scope_globs")))),
            )
            for e in existing
        }
        imported = 0
        skipped = 0
        failed = 0
        errors: list[str] = []
        imported_ids: set[str] = set()

        for idx, raw in enumerate(items or []):
            if not isinstance(raw, dict):
                skipped += 1
                continue
            raw_id = str(raw.get("id") or "").strip()
            if raw_id and raw_id in seen_ids:
                skipped += 1
                continue
            text = str(raw.get("text") or "").strip()
            kind = str(raw.get("kind") or "learning")
            globs = _norm_globs(raw.get("scope_globs"))
            sig = (kind, _norm_dedupe_text(text), tuple(sorted(globs)))
            if not text or sig in seen_sigs:
                skipped += 1
                continue
            try:
                prepared = _prepare_memory_entry(
                    repo,
                    {**raw, "text": text, "scope_globs": globs},
                    existing_ids=seen_ids,
                )
            except (ValueError, TypeError, ValidationError):
                skipped += 1
                continue
            try:
                store.rset_json(dm.memory_key(repo, prepared["id"]), prepared)
            except Exception as exc:
                log.warning("memory.import: write %s item %d failed (%s)", repo, idx, type(exc).__name__)
                failed += 1
                errors.append(f"item {idx}: {type(exc).__name__}")
                continue
            seen_ids.add(prepared["id"])
            seen_sigs.add(sig)
            all_entries.append(prepared)
            imported_ids.add(prepared["id"])
            imported += 1

        if imported > 0:
            prune_errors: list[str] = []
            _prune_entries_to_cap(
                repo,
                all_entries,
                protect_ids=imported_ids,
                collect_errors=prune_errors,
            )
            if prune_errors:
                failed += len(prune_errors)
                errors.extend(prune_errors)

    return {"imported": imported, "skipped": skipped, "failed": failed, "errors": errors}


def get_repo_profile(repo: str) -> dict[str, Any] | None:
    """Fetch the cached repository profile, or ``None`` if not bootstrapped."""
    raw = store.rget_json(dm.repo_profile_key(repo))
    return raw if isinstance(raw, dict) else None


def render_memory_markdown(repo: str) -> str:
    """Render active learnings, repo facts, dismissed patterns, and profile into
    ``.pr-agent/memory.md`` format for zero-host GitHub Actions-lite mode."""
    dm.memory_prefix(repo)
    now = datetime.now(timezone.utc)
    active = [
        m for m in list_memories(repo, status="active")
        if not _is_entry_expired(m, now=now)
        and not is_poisoned_memory_text(m.get("text"))
    ]
    profile = get_repo_profile(repo)

    lines: list[str] = [
        f"# PR Agent Repo Memory — `{repo}`",
        "",
        "<!-- Generated by PR Agent Control for Actions-lite mode (.pr-agent/memory.md). -->",
        "",
    ]

    if profile:
        prof_lines: list[str] = []
        langs = profile.get("languages") or []
        fws = profile.get("frameworks") or []
        tests = profile.get("test_commands") or []
        builds = profile.get("build_commands") or []
        lints = profile.get("lint_commands") or []
        if langs:
            prof_lines.append(f"- **Languages:** {', '.join(str(x) for x in langs)}")
        if fws:
            prof_lines.append(f"- **Frameworks:** {', '.join(str(x) for x in fws)}")
        if tests:
            prof_lines.append("- **Test commands:** " + ", ".join(f"`{c}`" for c in tests))
        if builds:
            prof_lines.append("- **Build commands:** " + ", ".join(f"`{c}`" for c in builds))
        if lints:
            prof_lines.append("- **Lint commands:** " + ", ".join(f"`{c}`" for c in lints))
        if prof_lines:
            lines.append("## Repository Profile")
            lines.extend(prof_lines)
            lines.append("")

    blocking = [m for m in active if m.get("blocking") and m.get("kind") != "dismissed_pattern"]
    learnings = [
        m for m in active
        if not m.get("blocking") and m.get("kind") in ("learning", "incident")
    ]
    facts = [m for m in active if not m.get("blocking") and m.get("kind") == "repo_fact"]
    dismissed = [m for m in active if m.get("kind") == "dismissed_pattern"]

    def _fmt(entry: dict[str, Any]) -> str:
        scope = ", ".join(f"`{g}`" for g in _norm_globs(entry.get("scope_globs")))
        tag = f"[{entry['id']}]"
        return f"- {tag} ({scope}) {entry['text']}"

    if blocking:
        lines.append("## Blocking Rules (Must Enforce)")
        lines.extend(_fmt(m) for m in blocking)
        lines.append("")

    if learnings:
        lines.append("## Repository Learnings & Conventions")
        lines.extend(_fmt(m) for m in learnings)
        lines.append("")

    if facts:
        lines.append("## Repository Facts")
        lines.extend(_fmt(m) for m in facts)
        lines.append("")

    if dismissed:
        lines.append("## Known False Positives (Do Not Flag)")
        lines.extend(_fmt(m) for m in dismissed)
        lines.append("")

    if not (blocking or learnings or facts or dismissed or profile):
        lines.append("_No active repo memories recorded yet._")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Scoped retrieval
# ---------------------------------------------------------------------------


def _extract_tokens(text: str) -> set[str]:
    if not text:
        return set()
    # Split camelCase too so `getUserToken` yields `user`, `token`.
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    raw = _TOKEN_RE.findall(spaced.lower())
    out: set[str] = set()
    for tok in raw:
        parts = [tok] + [p for p in tok.split("_") if len(p) >= 3]
        for p in parts:
            if len(p) >= 3 and p not in _STOPWORDS:
                out.add(p)
    return out


def _entry_matches_paths(entry: dict[str, Any], norm_paths: list[str]) -> tuple[bool, bool]:
    """Return ``(matched, specific_match)`` where ``specific_match`` is True when
    a non-wildcard glob (not ``**`` / ``*``) matched."""
    globs = _norm_globs(entry.get("scope_globs"))
    matched = False
    specific = False
    for g in globs:
        for p in norm_paths:
            if _glob_matches(p, g):
                matched = True
                if g not in ("**", "*"):
                    specific = True
                    return True, True
    return matched, specific


def _entry_char_cost(entry: dict[str, Any]) -> int:
    globs = ",".join(_norm_globs(entry.get("scope_globs")))
    return len(str(entry.get("text") or "")) + len(str(entry.get("id") or "")) + len(globs) + 24


def retrieve_for_diff(
    repo: str,
    changed_paths: list[str],
    diff_text: str = "",
    *,
    max_chars: int = 6000,
    include_org: bool = True,
) -> dict[str, Any]:
    """Select active memories matching ``changed_paths``, ranked by keyword
    overlap with ``diff_text``, confidence, blocking priority, and recency.

    Automatically inherits active org-wide shared memories for ``repo``'s owner
    when ``include_org`` is True. Enforces ``max_chars`` budget and increments
    ``hits`` + updates ``last_used`` on all returned entries.
    """
    dm.memory_prefix(repo)
    norm_paths = [_norm_path(p) for p in (changed_paths or []) if _norm_path(p)]
    if not norm_paths or max_chars <= 0:
        return {"rules": [], "dismissed": [], "used_ids": []}

    now = datetime.now(timezone.utc)
    repo_active = [
        e for e in list_memories(repo, status="active")
        if not _is_entry_expired(e, now=now)
        and not is_poisoned_memory_text(e.get("text"))
    ]
    active = list(repo_active)
    if include_org:
        org = repo.split("/", 1)[0]
        # Only a repository rule that actually applies to this diff overrides
        # the inherited organization rule; a same-text rule scoped elsewhere
        # must not suppress org coverage on the current paths.
        matching_repo_entries = [
            e for e in repo_active
            if _entry_matches_paths(e, norm_paths)[0]
        ]
        repo_texts = {
            _norm_dedupe_text(str(e.get("text") or ""))
            for e in matching_repo_entries
        }
        org_candidates: list[dict[str, Any]] = []
        for org_entry in list_org_memories(org, status="active"):
            if _is_entry_expired(org_entry, now=now) or is_poisoned_memory_text(org_entry.get("text")):
                continue
            if not _entry_matches_paths(org_entry, norm_paths)[0]:
                continue
            norm_text = _norm_dedupe_text(str(org_entry.get("text") or ""))
            if norm_text and norm_text not in repo_texts:
                tagged = dict(org_entry)
                tagged["inherited_org"] = org
                org_candidates.append(tagged)
        if org_candidates and matching_repo_entries:
            org_conflicts = detect_cross_scope_conflicts(matching_repo_entries, org_candidates)
            suppressed_org_ids = {
                str(c["higher_scope_entry"].get("id") or "") for c in org_conflicts
            }
            org_candidates = [
                e for e in org_candidates if str(e.get("id") or "") not in suppressed_org_ids
            ]
        active.extend(org_candidates)
    if not active:
        return {"rules": [], "dismissed": [], "used_ids": []}

    diff_tokens = _extract_tokens(diff_text) | _extract_tokens(" ".join(norm_paths))

    scored_rules: list[tuple[tuple[float, float, str, str], dict[str, Any]]] = []
    scored_dismissed: list[tuple[tuple[float, float, str, str], dict[str, Any]]] = []

    for entry in active:
        matched, specific = _entry_matches_paths(entry, norm_paths)
        if not matched:
            continue
        mem_tokens = _extract_tokens(str(entry.get("text") or ""))
        if mem_tokens and diff_tokens:
            overlap = len(mem_tokens & diff_tokens) / len(mem_tokens)
        else:
            overlap = 0.0
        confidence = _safe_float(entry.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0)
        blocking_bonus = 3.0 if entry.get("blocking") else 0.0
        specificity_bonus = 0.5 if specific else 0.0
        ref_dt = _parse_iso(entry.get("last_used")) or _parse_iso(entry.get("created_at"))
        if ref_dt is not None:
            age_days = max(0.0, (now - ref_dt).total_seconds() / 86400.0)
            recency = 1.0 / (1.0 + age_days / 30.0)
        else:
            recency = 0.25

        score = blocking_bonus + (overlap * 4.0) + (confidence * 2.0) + recency + specificity_bonus
        sort_key = (score, confidence, str(entry.get("created_at") or ""), str(entry.get("id") or ""))
        if entry.get("kind") == "dismissed_pattern":
            scored_dismissed.append((sort_key, entry))
        else:
            scored_rules.append((sort_key, entry))

    scored_rules.sort(key=lambda item: item[0], reverse=True)
    scored_dismissed.sort(key=lambda item: item[0], reverse=True)

    selected_rules: list[dict[str, Any]] = []
    selected_rule_sigs: list[tuple[str, str, set[str]]] = []
    reserved_dismissed: list[dict[str, Any]] = []
    overflow_dismissed: list[dict[str, Any]] = []
    skipped_dismissed: list[dict[str, Any]] = []
    used_chars = 0

    # Reserve up to 25% of budget for dismissed patterns when rules also exist so
    # false-positive suppressions are never starved by a large rule list.
    dismissed_cap = max_chars // 4 if scored_rules else max_chars
    if scored_dismissed:
        dismissed_used = 0
        for _, entry in scored_dismissed:
            cost = _entry_char_cost(entry)
            if dismissed_used + cost <= dismissed_cap and used_chars + cost <= max_chars:
                reserved_dismissed.append(entry)
                dismissed_used += cost
                used_chars += cost
            else:
                skipped_dismissed.append(entry)

    for _, entry in scored_rules:
        # Suppress near-duplicate lower-ranked rules of the same kind and polarity
        # to keep prompt token usage lean and non-repetitive.
        e_text = str(entry.get("text") or "")
        e_toks = _extract_tokens(e_text)
        e_kind = str(entry.get("kind") or "learning")
        e_pol = _rule_polarity(e_text)
        if any(
            skind == e_kind
            and spol == e_pol
            and _is_near_duplicate_tokens(e_toks, stoks, threshold=0.85)
            for skind, spol, stoks in selected_rule_sigs
        ):
            continue
        cost = _entry_char_cost(entry)
        if used_chars + cost <= max_chars:
            selected_rules.append(entry)
            selected_rule_sigs.append((e_kind, e_pol, e_toks))
            used_chars += cost

    # Fill any leftover budget with remaining dismissed patterns.
    for entry in skipped_dismissed:
        cost = _entry_char_cost(entry)
        if used_chars + cost <= max_chars:
            overflow_dismissed.append(entry)
            used_chars += cost

    now_iso = _now_iso()
    used_ids: list[str] = []
    persisted_rules: list[dict[str, Any]] = []
    persisted_dismissed: list[dict[str, Any]] = []
    deferred_dismissed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    budget = {"used": 0, "dismissed_used": 0, "max": max_chars}

    _record_retrieval_hits(
        repo,
        reserved_dismissed,
        norm_paths,
        now_iso,
        used_ids,
        rules_out=persisted_rules,
        dismissed_out=persisted_dismissed,
        budget=budget,
        dismissed_budget_cap=dismissed_cap,
        deferred_dismissed=deferred_dismissed,
        seen_ids=seen_ids,
    )
    _record_retrieval_hits(
        repo,
        selected_rules,
        norm_paths,
        now_iso,
        used_ids,
        rules_out=persisted_rules,
        dismissed_out=persisted_dismissed,
        budget=budget,
        dismissed_budget_cap=dismissed_cap,
        deferred_dismissed=deferred_dismissed,
        seen_ids=seen_ids,
    )
    if deferred_dismissed or overflow_dismissed:
        _record_retrieval_hits(
            repo,
            deferred_dismissed + overflow_dismissed,
            norm_paths,
            now_iso,
            used_ids,
            rules_out=persisted_rules,
            dismissed_out=persisted_dismissed,
            budget=budget,
            dismissed_budget_cap=None,
            seen_ids=seen_ids,
        )

    return {
        "rules": persisted_rules,
        "dismissed": persisted_dismissed,
        "used_ids": used_ids,
    }


def _record_retrieval_hits(
    repo: str,
    entries: list[dict[str, Any]],
    norm_paths: list[str],
    now_iso: str,
    used_ids: list[str],
    *,
    rules_out: list[dict[str, Any]],
    dismissed_out: list[dict[str, Any]],
    budget: dict[str, int],
    dismissed_budget_cap: int | None = None,
    deferred_dismissed: list[dict[str, Any]] | None = None,
    seen_ids: set[str] | None = None,
) -> None:
    """Persist ``hits`` + ``last_used`` on the latest active, in-scope stored
    records, classifying each by its current ``kind`` and charging its actual
    character cost against the shared ``budget``."""
    seen = seen_ids if seen_ids is not None else set()
    for entry in entries:
        mem_id = str(entry.get("id") or "")
        inherited_org = str(entry.get("inherited_org") or "").strip()
        seen_key = f"org:{inherited_org.lower()}:{mem_id}" if inherited_org else mem_id
        if not valid_memory_id(mem_id) or seen_key in seen:
            continue
        if inherited_org:
            key = dm.org_memory_key(inherited_org, mem_id)
            lock_key = f"orgmemlock:{inherited_org.lower()}:{mem_id}"
        else:
            key = dm.memory_key(repo, mem_id)
            lock_key = f"memlock:{repo.lower()}:{mem_id}"
        with store.key_lock(lock_key):
            latest = store.rget_json(key)
            if not isinstance(latest, dict) or latest.get("status") != "active":
                continue
            if _is_entry_expired(latest) or is_poisoned_memory_text(latest.get("text")):
                continue
            matched, _ = _entry_matches_paths(latest, norm_paths)
            if not matched:
                continue
            cost = _entry_char_cost(latest)
            if budget["used"] + cost > budget["max"]:
                continue
            is_dismissed = latest.get("kind") == "dismissed_pattern"
            if (
                is_dismissed
                and dismissed_budget_cap is not None
                and budget["dismissed_used"] + cost > dismissed_budget_cap
            ):
                if deferred_dismissed is not None:
                    deferred_item = dict(latest)
                    if inherited_org:
                        deferred_item["inherited_org"] = inherited_org
                    deferred_dismissed.append(deferred_item)
                continue
            updated = dict(latest)
            updated["hits"] = _safe_int(updated.get("hits"), 0) + 1
            updated["last_used"] = now_iso
            store.rset_json(key, updated)
            returned = dict(updated)
            if inherited_org:
                returned["inherited_org"] = inherited_org
            budget["used"] += cost
            if is_dismissed:
                budget["dismissed_used"] += cost
                dismissed_out.append(returned)
            else:
                rules_out.append(returned)
            seen.add(seen_key)
            used_ids.append(mem_id)


# ---------------------------------------------------------------------------
# Implicit dismissal learning
# ---------------------------------------------------------------------------


def _dismissal_scope_globs(file_path: str) -> list[str]:
    clean = _norm_path(file_path)
    if not clean:
        return ["**"]
    _, ext = posixpath.splitext(clean)
    if ext and len(ext) <= 12 and ext[1:].isalnum():
        return [f"**/*{ext}"]
    return ["**"]


def _read_dismiss_count(counter_key: str) -> int:
    raw = store.rget_json(counter_key)
    if isinstance(raw, dict):
        try:
            return max(0, int(raw.get("count") or 0))
        except (TypeError, ValueError):
            return 0
    if isinstance(raw, int) and not isinstance(raw, bool):
        return max(0, raw)
    if isinstance(raw, str):
        try:
            return max(0, int(raw))
        except ValueError:
            return 0
    return 0


_CLAIM_AND_INCR_DISMISS_LUA = (
    "local ttl = tonumber(ARGV[1]) "
    "local raw = redis.call('GET', KEYS[2]) "
    "if raw and string.match(raw, '^%s*{') then "
    "  local ok, obj = pcall(cjson.decode, raw) "
    "  local legacy = 0 "
    "  if ok and type(obj) == 'table' and obj['count'] ~= nil then "
    "    legacy = tonumber(obj['count']) or 0 "
    "  end "
    "  if legacy < 0 then legacy = 0 end "
    "  redis.call('SET', KEYS[2], tostring(math.floor(legacy)), 'EX', ttl) "
    "end "
    "if redis.call('SET', KEYS[1], '1', 'EX', ttl, 'NX') then "
    "  local n = redis.call('INCR', KEYS[2]) "
    "  redis.call('EXPIRE', KEYS[2], ttl) "
    "  return n "
    "end "
    "local cur = tonumber(redis.call('GET', KEYS[2])) or 0 "
    "if cur < 0 then cur = 0 end "
    "return cur"
)


def _increment_dismiss_count(counter_key: str) -> int:
    """Atomically increment the dismissal counter with TTL.

    Migrates legacy JSON-object counter values (``{"count": N, ...}``) to
    integer strings before incrementing.
    """
    raw = store.rget(counter_key)
    if raw is not None and raw.lstrip().startswith("{"):
        with store.key_lock(f"memdismissmig:{counter_key}"):
            rechecked = store.rget(counter_key)
            if rechecked is not None and rechecked.lstrip().startswith("{"):
                legacy_count = _read_dismiss_count(counter_key)
                store.rset(counter_key, str(legacy_count), ex=_DISMISS_COUNTER_TTL_S)
    return store.rincr(counter_key, 1, ex=_DISMISS_COUNTER_TTL_S)


def _claim_and_increment_dismiss_count(counter_key: str, counted_key: str, ttl_s: int) -> int:
    """Atomically claim ``counted_key`` and increment ``counter_key`` with TTL.

    Uses a single Redis-side Lua EVAL when Redis/Upstash is configured so the
    claim, counter increment, and TTL commit together and a committed increment
    can never have its claim deleted on a post-commit error. Falls back to an
    in-memory lock when running without Redis.
    """
    ttl = max(1, int(ttl_s))
    try:
        if store._REDIS is not None:
            return int(store._REDIS.eval(_CLAIM_AND_INCR_DISMISS_LUA, 2, counted_key, counter_key, str(ttl)))
        if store._SDK is not None and hasattr(store._SDK, "eval"):
            return int(
                store._SDK.eval(  # type: ignore[attr-defined]
                    _CLAIM_AND_INCR_DISMISS_LUA,
                    keys=[counted_key, counter_key],
                    args=[str(ttl)],
                )
            )
        if store._use_rest():
            return int(
                store._rest_cmd(  # type: ignore[arg-type]
                    "EVAL", _CLAIM_AND_INCR_DISMISS_LUA, "2", counted_key, counter_key, str(ttl)
                )
            )
    except Exception:
        if store.redis_configured():
            raise
    with store._MEM_LOCK:
        raw = store._mem_get(counter_key)
        if raw is not None and raw.lstrip().startswith("{"):
            legacy_count = _read_dismiss_count(counter_key)
            store._mem_set(counter_key, str(legacy_count), ex=ttl)
        if store._mem_get(counted_key) is not None:
            return _read_dismiss_count(counter_key)
        count = store.rincr(counter_key, 1, ex=ttl)
        store._mem_set(counted_key, "1", ex=ttl)
        return count


def record_finding_dismissal(
    repo: str,
    pr_number: int,
    fingerprint: str,
    *,
    finding: dict[str, Any] | None = None,
    reason: str = "",
    author: str = "",
) -> dict[str, Any]:
    """Mark a finding dismissed in Redis, atomically increment its stem counter
    (with TTL, idempotent per finding, retryable after partial failure), and
    create/boost a ``dismissed_pattern`` memory (immediately with an explicit
    ``reason``, or on the 2nd dismissal of the same stem)."""
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    pr_num = int(pr_number)
    if pr_num <= 0:
        raise ValueError("invalid pr_number")

    now_iso = _now_iso()
    raw_reason = _clean_memory_text(str(reason or ""), redact=True)
    poison_reason = is_poisoned_memory_text(raw_reason)
    if poison_reason:
        log.warning(
            "memory.dismissal: ignoring poisoned dismissal reason for %s#%d (%s)",
            repo,
            pr_num,
            poison_reason,
        )
        clean_reason = ""
    else:
        clean_reason = raw_reason
    clean_author = strip_invisible_chars(author).strip()
    has_valid_fp = bool(fingerprint and dm._FINGERPRINT_RE.fullmatch(fingerprint))

    claim_cm = (
        store.key_lock(f"memdismissclaim:{repo.lower()}:{pr_num}:{fingerprint}")
        if has_valid_fp
        else contextlib.nullcontext()
    )

    with claim_cm:
        finding_updated = False
        already_dismissed = False
        stored_finding: dict[str, Any] = {}
        fkey = ""

        if has_valid_fp:
            fkey = dm.finding_key(repo, pr_num, fingerprint)
            raw = store.rget_json(fkey)
            if isinstance(raw, dict):
                already_dismissed = raw.get("state") == "dismissed"
                stored_finding = dict(raw)
                stored_finding["state"] = "dismissed"
                if not already_dismissed or not stored_finding.get("dismissed_at"):
                    stored_finding["dismissed_at"] = now_iso
                if clean_reason:
                    stored_finding["dismissed_reason"] = clean_reason
                if clean_author:
                    stored_finding["dismissed_by"] = clean_author
                store.rset_json(fkey, stored_finding, ex=dm.FINDING_TTL_S)
                store.rset(dm.dirty_key(repo, pr_num), now_iso, ex=dm.DIRTY_TTL_S)
                finding_updated = True

        merged_finding: dict[str, Any] = {**stored_finding, **(finding if isinstance(finding, dict) else {})}
        category = str(merged_finding.get("category") or "").strip().lower()
        title = str(merged_finding.get("title") or "").strip()
        file_path = str(merged_finding.get("file") or merged_finding.get("path") or "").strip()

        title_stem = dm._title_stem(title) if title else ""
        if category and title_stem:
            stem = f"{category}:{title_stem}"
        elif title_stem:
            stem = title_stem
        elif category:
            stem = f"{category}:{fingerprint or dm._title_stem(clean_reason)}"
        else:
            stem = str(fingerprint or dm._title_stem(clean_reason) or "unknown")

        stem_hash = hashlib.sha256(stem.encode("utf-8")).hexdigest()[:16]
        counter_key = f"memdismiss:{repo.lower()}:{stem_hash}"
        counted_key = (
            f"memdismisscounted:{repo.lower()}:{pr_num}:{fingerprint}:{stem_hash}"
            if has_valid_fp
            else ""
        )
        done_key = (
            f"memdismissdone:{repo.lower()}:{pr_num}:{fingerprint}:{stem_hash}"
            if has_valid_fp
            else ""
        )

        dismissal_id = f"{pr_num}:{fingerprint}" if has_valid_fp else ""

        if has_valid_fp:
            if stored_finding.get("dismissal_counted"):
                count = _read_dismiss_count(counter_key)
            else:
                count = _claim_and_increment_dismiss_count(
                    counter_key, counted_key, _DISMISS_COUNTER_TTL_S
                )
                if finding_updated:
                    stored_finding["dismissal_counted"] = True
                    with contextlib.suppress(Exception):
                        store.rset_json(fkey, stored_finding, ex=dm.FINDING_TTL_S)
            already_completed = bool(stored_finding.get("dismissal_completed") or store.rget(done_key))
            needs_pattern_step = not already_completed
        else:
            count = _increment_dismiss_count(counter_key)
            needs_pattern_step = True

        mem_id = f"dp_{stem_hash[:12]}"
        pattern_created = False
        pattern_boosted = False
        memory_entry: dict[str, Any] | None = None

        with store.key_lock(f"memdismisspattern:{repo.lower()}:{stem_hash}"):
            existing = get_memory(repo, mem_id)
            memory_entry = existing

            if existing is not None:
                new_text = str(existing.get("text") or "")
                has_new_reason = bool(clean_reason and clean_reason.lower() not in new_text.lower())
                applied_ids = existing.get("_dismissal_ids")
                already_applied = bool(
                    dismissal_id and isinstance(applied_ids, list) and dismissal_id in applied_ids
                )
                if (needs_pattern_step and not already_applied) or has_new_reason:
                    new_conf = min(1.0, round(_safe_float(existing.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0) + 0.1, 3))
                    if has_new_reason:
                        candidate = f"{new_text}; {clean_reason}"
                        if len(candidate) <= dm.MEMORY_TEXT_MAX and not is_poisoned_memory_text(candidate):
                            new_text = candidate
                    merged_globs = _norm_globs(
                        list(existing.get("scope_globs") or []) + _dismissal_scope_globs(file_path)
                    )
                    # Preserve existing status (e.g. keep archived patterns archived until explicitly approved).
                    memory_entry = _update_memory_record(
                        repo,
                        mem_id,
                        {"text": new_text, "scope_globs": merged_globs, "confidence": new_conf},
                        append_dismissal_id=dismissal_id or None,
                    )
                    pattern_boosted = True
            elif clean_reason or (needs_pattern_step and count >= 2):
                if category and title:
                    base_text = f"Do not flag [{category}]: {title}"
                elif title:
                    base_text = f"Do not flag: {title}"
                else:
                    base_text = f"Do not flag finding pattern ({stem})"
                if clean_reason:
                    full_text = f"{base_text} — Reason: {clean_reason}"
                else:
                    full_text = f"{base_text} (dismissed {count} times)"
                full_text = _clean_memory_text(full_text, redact=True)[:dm.MEMORY_TEXT_MAX]
                if full_text and not is_poisoned_memory_text(full_text):
                    conf = 0.8 if clean_reason else min(1.0, round(0.7 + 0.1 * max(0, count - 2), 3))
                    new_entry: dict[str, Any] = {
                        "id": mem_id,
                        "kind": "dismissed_pattern",
                        "text": full_text,
                        "scope_globs": _dismissal_scope_globs(file_path),
                        "source": "dismissal",
                        "author": clean_author[:80] or None,
                        "confidence": conf,
                        "blocking": False,
                        "status": "active",
                    }
                    if dismissal_id:
                        new_entry["_dismissal_ids"] = [dismissal_id]
                    memory_entry = add_memory(repo, new_entry)
                    pattern_created = True

        if has_valid_fp:
            store.rset(done_key, now_iso, ex=_DISMISS_COUNTER_TTL_S)
            if finding_updated:
                stored_finding["dismissal_counted"] = True
                stored_finding["dismissal_completed"] = True
                store.rset_json(fkey, stored_finding, ex=dm.FINDING_TTL_S)

    return {
        "repo": repo.lower(),
        "pr_number": pr_num,
        "fingerprint": fingerprint,
        "finding_updated": finding_updated,
        "already_dismissed": already_dismissed,
        "stem": stem,
        "stem_hash": stem_hash,
        "dismissal_count": count,
        "pattern_created": pattern_created,
        "pattern_boosted": pattern_boosted,
        "memory": memory_entry,
    }


# ---------------------------------------------------------------------------
# Repo bootstrap from documentation & manifests
# ---------------------------------------------------------------------------


def _decode_github_content(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    raw_content = payload.get("content")
    if not isinstance(raw_content, str):
        return None
    encoding = str(payload.get("encoding") or "").lower()
    if encoding == "base64":
        try:
            return base64.b64decode(raw_content).decode("utf-8", errors="replace")
        except Exception:
            return None
    return raw_content


def _parse_toml_safe(text: str) -> dict[str, Any]:
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _add_unique(target: list[str], value: str) -> None:
    v = value.strip()
    if v and v not in target:
        target.append(v)


def _parse_package_json(
    text: str,
    languages: list[str],
    frameworks: list[str],
    test_cmds: list[str],
    build_cmds: list[str],
    lint_cmds: list[str],
) -> None:
    try:
        pkg = json.loads(text)
    except Exception:
        return
    if not isinstance(pkg, dict):
        return

    deps: dict[str, Any] = {}
    for bucket in ("dependencies", "devDependencies", "peerDependencies"):
        sub = pkg.get(bucket)
        if isinstance(sub, dict):
            deps.update(sub)
    dep_names = {k.lower() for k in deps}

    if "typescript" in dep_names:
        _add_unique(languages, "TypeScript")
    _add_unique(languages, "JavaScript")

    fw_map = (
        ("react", "React"),
        ("next", "Next.js"),
        ("vue", "Vue"),
        ("svelte", "Svelte"),
        ("@angular/core", "Angular"),
        ("express", "Express"),
        ("fastify", "Fastify"),
        ("@nestjs/core", "NestJS"),
        ("vite", "Vite"),
        ("tailwindcss", "Tailwind CSS"),
        ("@tauri-apps/api", "Tauri"),
        ("@tauri-apps/cli", "Tauri"),
        ("vitest", "Vitest"),
        ("jest", "Jest"),
        ("playwright", "Playwright"),
        ("@playwright/test", "Playwright"),
        ("prisma", "Prisma"),
        ("drizzle-orm", "Drizzle"),
        ("eslint", "ESLint"),
        ("prettier", "Prettier"),
    )
    for dep_key, label in fw_map:
        if dep_key in dep_names:
            _add_unique(frameworks, label)

    pm_raw = str(pkg.get("packageManager") or "").lower()
    if pm_raw.startswith("pnpm"):
        pm = "pnpm"
    elif pm_raw.startswith("yarn"):
        pm = "yarn"
    elif pm_raw.startswith("bun"):
        pm = "bun"
    else:
        pm = "npm"

    scripts = pkg.get("scripts")
    if isinstance(scripts, dict):
        if "test" in scripts and str(scripts["test"]).strip():
            _add_unique(test_cmds, f"{pm} test")
        if "build" in scripts and str(scripts["build"]).strip():
            _add_unique(build_cmds, f"{pm} run build")
        for lint_key in ("lint", "typecheck", "check"):
            if lint_key in scripts and str(scripts[lint_key]).strip():
                _add_unique(lint_cmds, f"{pm} run {lint_key}")


def _parse_pyproject_toml(
    text: str,
    languages: list[str],
    frameworks: list[str],
    test_cmds: list[str],
    build_cmds: list[str],
    lint_cmds: list[str],
) -> None:
    _add_unique(languages, "Python")
    data = _parse_toml_safe(text)
    lower = text.lower()

    dep_blob = [lower]
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    for dep in project.get("dependencies") or []:
        dep_blob.append(str(dep).lower())
    opt = project.get("optional-dependencies")
    if isinstance(opt, dict):
        for group in opt.values():
            if isinstance(group, list):
                dep_blob.extend(str(d).lower() for d in group)
    joined = "\n".join(dep_blob)

    py_fws = (
        ("fastapi", "FastAPI"),
        ("django", "Django"),
        ("flask", "Flask"),
        ("starlette", "Starlette"),
        ("pydantic", "Pydantic"),
        ("sqlalchemy", "SQLAlchemy"),
        ("pytest", "pytest"),
        ("ruff", "Ruff"),
        ("mypy", "mypy"),
        ("celery", "Celery"),
        ("httpx", "httpx"),
        ("typer", "Typer"),
    )
    for token, label in py_fws:
        if re.search(rf"\b{re.escape(token)}\b", joined):
            _add_unique(frameworks, label)

    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    if "pytest" in tool or "pytest" in joined:
        _add_unique(test_cmds, "pytest")
    if "ruff" in tool or re.search(r"\bruff\b", joined):
        _add_unique(lint_cmds, "ruff check")
    if "mypy" in tool or re.search(r"\bmypy\b", joined):
        _add_unique(lint_cmds, "mypy")

    build_sys = data.get("build-system") if isinstance(data.get("build-system"), dict) else {}
    if build_sys.get("build-backend"):
        _add_unique(build_cmds, "python -m build")


def _parse_cargo_toml(
    text: str,
    languages: list[str],
    frameworks: list[str],
    test_cmds: list[str],
    build_cmds: list[str],
    lint_cmds: list[str],
) -> None:
    _add_unique(languages, "Rust")
    data = _parse_toml_safe(text)

    dep_keys: set[str] = set()
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        sub = data.get(section)
        if isinstance(sub, dict):
            dep_keys.update(k.lower() for k in sub)
    ws = data.get("workspace")
    if isinstance(ws, dict) and isinstance(ws.get("dependencies"), dict):
        dep_keys.update(k.lower() for k in ws["dependencies"])

    lower = text.lower()
    rust_fws = (
        ("tauri", "Tauri"),
        ("tokio", "Tokio"),
        ("axum", "Axum"),
        ("actix-web", "Actix Web"),
        ("rocket", "Rocket"),
        ("serde", "Serde"),
        ("reqwest", "reqwest"),
        ("clap", "Clap"),
        ("sqlx", "SQLx"),
    )
    for key, label in rust_fws:
        if key in dep_keys or re.search(rf"(?m)^\s*{re.escape(key)}\s*=", lower):
            _add_unique(frameworks, label)

    _add_unique(test_cmds, "cargo test")
    _add_unique(build_cmds, "cargo build")
    _add_unique(lint_cmds, "cargo clippy")


def _expand_editorconfig_brace_inner(inner: str) -> list[str] | None:
    """Expand an EditorConfig ``{...}`` body into literal alternatives.

    Supports comma-separated alternatives and bounded integer ranges
    (e.g. ``{1..3}``). Returns ``None`` for invalid, reversed, or overly large
    ranges so callers skip unsupported sections instead of emitting broken globs.
    """
    stripped = inner.strip()
    if not stripped:
        return None
    if "," not in stripped and ".." in stripped:
        m = _EDITORCONFIG_INT_RANGE_RE.fullmatch(stripped)
        if not m:
            return None
        start, end = int(m.group(1)), int(m.group(2))
        if start > end or (end - start + 1) > _MAX_EDITORCONFIG_GLOBS:
            return None
        return [str(n) for n in range(start, end + 1)]

    out: list[str] = []
    for raw_part in stripped.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if ".." in part:
            m = _EDITORCONFIG_INT_RANGE_RE.fullmatch(part)
            if not m:
                return None
            start, end = int(m.group(1)), int(m.group(2))
            if start > end or (len(out) + (end - start + 1)) > _MAX_EDITORCONFIG_GLOBS:
                return None
            out.extend(str(n) for n in range(start, end + 1))
        else:
            out.append(part)
    return out or None


def _skip_editorconfig_char_class(pat: str, start: int) -> int | None:
    """Given ``pat[start] == '['``, return the index of the closing ``']'`` for
    an EditorConfig character class, or ``None`` if the bracket is unclosed."""
    n = len(pat)
    j = start + 1
    if j < n and pat[j] in ("!", "^"):
        j += 1
    if j < n and pat[j] == "]":
        j += 1
    while j < n:
        if pat[j] == "\\" and j + 1 < n:
            j += 2
            continue
        if pat[j] == "]":
            return j
        j += 1
    return None


def _find_editorconfig_brace(pat: str) -> tuple[int, int] | None:
    """Find the first innermost ``{...}`` brace pair outside ``[...]`` character
    classes and backslash escapes. Returns ``(open_idx, close_idx)`` or ``None``."""
    n = len(pat)
    i = 0
    open_idx: int | None = None
    while i < n:
        ch = pat[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "[":
            end_cls = _skip_editorconfig_char_class(pat, i)
            if end_cls is not None:
                i = end_cls + 1
                continue
            i += 1
            continue
        if ch == "{":
            open_idx = i
            i += 1
            continue
        if ch == "}" and open_idx is not None:
            if i > open_idx + 1:
                return open_idx, i
            open_idx = None
        i += 1
    return None


def _editorconfig_section_to_globs(section: str) -> list[str]:
    s = section.strip()
    if not s:
        return []
    if s in ("*", "**"):
        return ["**"]
    expanded = [s]
    while True:
        next_expanded: list[str] = []
        changed = False
        for pat in expanded:
            brace = _find_editorconfig_brace(pat)
            if brace is None:
                next_expanded.append(pat)
                continue
            start_idx, end_idx = brace
            changed = True
            alts = _expand_editorconfig_brace_inner(pat[start_idx + 1 : end_idx])
            if not alts:
                return []
            pre = pat[:start_idx]
            post = pat[end_idx + 1 :]
            for alt in alts:
                next_expanded.append(f"{pre}{alt}{post}")
                if len(next_expanded) > _MAX_EDITORCONFIG_GLOBS:
                    return []
        expanded = next_expanded
        if not changed:
            break
    return [g if "/" in g else f"**/{g}" for g in expanded]


def _extract_editorconfig_facts(text: str) -> list[tuple[str, list[str]]]:
    facts: list[tuple[str, list[str]]] = []
    cur_section: str | None = None
    cur_props: list[str] = []
    interesting = frozenset({
        "indent_style", "indent_size", "tab_width", "end_of_line",
        "max_line_length", "insert_final_newline", "trim_trailing_whitespace",
    })

    def _flush() -> None:
        if cur_section and cur_props:
            globs = _editorconfig_section_to_globs(cur_section)
            if not globs:
                return
            fact = f"EditorConfig [{cur_section}]: {', '.join(cur_props)}"
            facts.append((fact, globs))

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            _flush()
            cur_section = line[1:-1].strip()
            cur_props = []
            continue
        if "=" in line and cur_section is not None:
            k, v = [p.strip() for p in line.split("=", 1)]
            if k.lower() in interesting and v:
                cur_props.append(f"{k.lower()}={v}")
    _flush()
    return facts


def _extract_doc_facts(filename: str, text: str) -> list[tuple[str, list[str]]]:
    """Extract concise guidance bullet points/rules from Markdown docs."""
    facts: list[tuple[str, list[str]]] = []
    in_code_fence = False
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence or not stripped or stripped.startswith("#"):
            continue
        bullet = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", stripped).strip()
        if not bullet or len(bullet) < 18 or _MARKDOWN_LINK_ONLY_RE.fullmatch(bullet):
            continue
        is_bullet = bullet != stripped
        if not _GUIDANCE_RE.search(bullet) and not (is_bullet and len(bullet) <= 240):
            continue
        # Only keep non-bullet lines if they explicitly state a rule/convention.
        if not is_bullet and not _GUIDANCE_RE.search(bullet):
            continue
        cleaned = re.sub(r"\s+", " ", strip_invisible_chars(bullet))[:300].strip()
        if len(cleaned) < 18:
            continue
        if is_poisoned_memory_text(cleaned):
            log.warning("memory.bootstrap: skipping poisoned doc rule from %s", filename)
            continue
        facts.append((f"[{filename}] {cleaned}", ["**"]))
        if len(facts) >= _MAX_BOOTSTRAP_DOC_FACTS:
            break
    return facts


def _bootstrap_fact_origin(entry: dict[str, Any]) -> str | None:
    """Return the bootstrap source identifier for a bootstrap-owned ``repo_fact``."""
    if entry.get("source") != "bootstrap" or entry.get("kind") != "repo_fact":
        return None
    author = str(entry.get("author") or "").strip()
    if author.startswith("bootstrap:") and len(author) > len("bootstrap:"):
        return author.split(":", 1)[1]
    text = str(entry.get("text") or "").strip()
    for doc_name in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"):
        if text.startswith(f"[{doc_name}] "):
            return doc_name
    if text.startswith("EditorConfig ["):
        return ".editorconfig"
    if text.startswith("Repository tech stack — ") or text.startswith("Repository commands — "):
        return "manifests"
    return None


async def bootstrap_repo(
    repo: str,
    github_token: str | None = None,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Bootstrap repo profile and deduplicated ``repo_fact`` memories from
    standard repository docs & manifests via the GitHub Contents API.

    Distinguishes verified file absence (HTTP 404) from fetch failures so a
    transient GitHub outage never wipes the last valid profile or stale-prunes
    facts from unreadable sources. For sources that were read (or verified
    absent), stale bootstrap-owned facts no longer produced by that source are
    removed while manual memories are preserved.
    """
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")

    if github_token is None:
        token, _ = await github_app.token_for_repo(repo)
    else:
        token = github_token

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    fetched: dict[str, str] = {}
    absent: set[str] = set()
    fetch_errors: dict[str, str] = {}
    contents_access_confirmed = False
    client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=20.0)
    async with client_cm as http:
        # One root listing tells us which bootstrap files exist (and proves
        # Contents access), so absent files cost no request. If the listing
        # is unavailable, every file is requested as before.
        to_fetch: tuple[str, ...] = BOOTSTRAP_FILES
        try:
            listing = await http.get(f"{GITHUB_API}/repos/{repo}/contents", headers=headers)
            entries = listing.json() if listing.status_code == 200 else None
        except Exception as exc:
            log.debug("memory.bootstrap: root listing for %s failed (%s)", repo, type(exc).__name__)
            entries = None
        if isinstance(entries, list):
            present = {
                str(e.get("path") or e.get("name") or "")
                for e in entries
                if isinstance(e, dict) and e.get("type") == "file"
            }
            contents_access_confirmed = True
            # GitHub caps directory listings at 1,000 entries. At the cap,
            # fetch unlisted files individually before declaring them absent.
            if len(entries) < 1_000:
                absent.update(path for path in BOOTSTRAP_FILES if path not in present)
                to_fetch = tuple(path for path in BOOTSTRAP_FILES if path in present)
        for path in to_fetch:
            try:
                resp = await http.get(
                    f"{GITHUB_API}/repos/{repo}/contents/{path}",
                    headers=headers,
                )
            except Exception as exc:
                log.warning("memory.bootstrap: fetch %s/%s failed (%s)", repo, path, type(exc).__name__)
                fetch_errors[path] = type(exc).__name__
                continue
            if resp.status_code == 404:
                absent.add(path)
                continue
            if resp.status_code != 200:
                log.warning("memory.bootstrap: fetch %s/%s returned HTTP %s", repo, path, resp.status_code)
                fetch_errors[path] = f"http_{resp.status_code}"
                continue
            contents_access_confirmed = True
            try:
                decoded = _decode_github_content(resp.json())
            except Exception as exc:
                log.warning("memory.bootstrap: decode %s/%s failed (%s)", repo, path, type(exc).__name__)
                fetch_errors[path] = "decode_error"
                continue
            if decoded is None:
                fetch_errors[path] = "decode_error"
                continue
            fetched[path] = decoded

        # GitHub returns HTTP 404 for both missing files and inaccessible repos /
        # credentials lacking Contents access. When no file returned 200, probe
        # repository Contents access with the same credentials before treating
        # file-level 404s as verified absence.
        if absent and not contents_access_confirmed:
            access_err: str | None = None
            try:
                probe = await http.get(
                    f"{GITHUB_API}/repos/{repo}/contents",
                    headers=headers,
                )
                if probe.status_code == 200:
                    contents_access_confirmed = True
                else:
                    log.warning(
                        "memory.bootstrap: contents access probe for %s returned HTTP %s",
                        repo,
                        probe.status_code,
                    )
                    access_err = f"contents_access_http_{probe.status_code}"
            except Exception as exc:
                log.warning(
                    "memory.bootstrap: contents access probe for %s failed (%s)",
                    repo,
                    type(exc).__name__,
                )
                access_err = f"contents_access_{type(exc).__name__}"
            if not contents_access_confirmed:
                for path in sorted(absent):
                    fetch_errors[path] = access_err or "contents_access_unverified"
                absent.clear()

    languages: list[str] = []
    frameworks: list[str] = []
    test_cmds: list[str] = []
    build_cmds: list[str] = []
    lint_cmds: list[str] = []
    # (origin, text, scope_globs)
    candidate_facts: list[tuple[str, str, list[str]]] = []

    if "package.json" in fetched:
        _parse_package_json(fetched["package.json"], languages, frameworks, test_cmds, build_cmds, lint_cmds)
    if "pyproject.toml" in fetched:
        _parse_pyproject_toml(fetched["pyproject.toml"], languages, frameworks, test_cmds, build_cmds, lint_cmds)
    if "Cargo.toml" in fetched:
        _parse_cargo_toml(fetched["Cargo.toml"], languages, frameworks, test_cmds, build_cmds, lint_cmds)
    if ".editorconfig" in fetched:
        for fact_text, globs in _extract_editorconfig_facts(fetched[".editorconfig"]):
            candidate_facts.append((".editorconfig", fact_text, globs))
    for doc_name in ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"):
        if doc_name in fetched:
            for fact_text, globs in _extract_doc_facts(doc_name, fetched[doc_name]):
                candidate_facts.append((doc_name, fact_text, globs))

    existing_profile = get_repo_profile(repo)
    manifest_errors = [p for p in _MANIFEST_FILES if p in fetch_errors]
    profile_preserved = False
    profile: dict[str, Any] | None

    if manifest_errors:
        if existing_profile is not None:
            profile = existing_profile
            profile_preserved = True
        elif any(p in fetched for p in _MANIFEST_FILES):
            profile = {
                "repo": repo.lower(),
                "languages": languages,
                "frameworks": frameworks,
                "test_commands": test_cmds,
                "build_commands": build_cmds,
                "lint_commands": lint_cmds,
                "files_indexed": sorted(fetched),
                "bootstrapped_at": _now_iso(),
            }
            store.rset_json(dm.repo_profile_key(repo), profile)
        else:
            profile = None
    else:
        profile = {
            "repo": repo.lower(),
            "languages": languages,
            "frameworks": frameworks,
            "test_commands": test_cmds,
            "build_commands": build_cmds,
            "lint_commands": lint_cmds,
            "files_indexed": sorted(fetched),
            "bootstrapped_at": _now_iso(),
        }
        store.rset_json(dm.repo_profile_key(repo), profile)

    # Derive manifest summary facts only when manifests are authoritative or no prior profile existed.
    if not profile_preserved:
        if languages or frameworks:
            stack_parts: list[str] = []
            if languages:
                stack_parts.append("Languages: " + ", ".join(languages))
            if frameworks:
                stack_parts.append("Frameworks: " + ", ".join(frameworks))
            candidate_facts.insert(0, ("manifests", "Repository tech stack — " + "; ".join(stack_parts), ["**"]))

        if test_cmds or build_cmds or lint_cmds:
            cmd_parts: list[str] = []
            if test_cmds:
                cmd_parts.append("test: " + ", ".join(test_cmds))
            if build_cmds:
                cmd_parts.append("build: " + ", ".join(build_cmds))
            if lint_cmds:
                cmd_parts.append("lint: " + ", ".join(lint_cmds))
            candidate_facts.insert(
                1 if (languages or frameworks) else 0,
                ("manifests", "Repository commands — " + "; ".join(cmd_parts), ["**"]),
            )

    # Sources that were read (200) or verified absent (404) are authoritative:
    # obsolete bootstrap-owned facts from those sources should be removed.
    authoritative_sources: set[str] = set()
    for src_file in (".editorconfig", "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md"):
        if src_file in fetched or src_file in absent:
            authoritative_sources.add(src_file)
    if not manifest_errors:
        authoritative_sources.add("manifests")

    desired_by_origin: dict[str, set[tuple[str, tuple[str, ...]]]] = {}
    normalized_candidates: list[tuple[str, str, list[str], str]] = []
    for origin, raw_text, raw_globs in candidate_facts:
        bounded_text = raw_text[:dm.MEMORY_TEXT_MAX]
        norm_text = _norm_dedupe_text(bounded_text)
        norm_globs = _norm_globs(raw_globs)
        if not norm_text:
            continue
        desired_by_origin.setdefault(origin, set()).add((norm_text, tuple(sorted(norm_globs))))
        normalized_candidates.append((origin, bounded_text, norm_globs, norm_text))

    existing_entries = _load_all_raw(repo)
    removed = 0
    surviving_entries: list[dict[str, Any]] = []
    for entry in existing_entries:
        origin = _bootstrap_fact_origin(entry)
        if origin is not None and origin in authoritative_sources:
            sig = (
                _norm_dedupe_text(str(entry.get("text") or "")),
                tuple(sorted(_norm_globs(entry.get("scope_globs")))),
            )
            if sig not in desired_by_origin.get(origin, set()):
                eid = str(entry.get("id") or "")
                if eid and delete_memory(repo, eid):
                    removed += 1
                    continue
        surviving_entries.append(entry)

    existing_texts = {_norm_dedupe_text(str(e.get("text") or "")) for e in surviving_entries}
    created: list[dict[str, Any]] = []
    skipped = 0

    for origin, bounded_text, norm_globs, norm_text in normalized_candidates:
        if norm_text in existing_texts:
            skipped += 1
            continue
        existing_texts.add(norm_text)
        mem = add_memory(
            repo,
            {
                "kind": "repo_fact",
                "text": bounded_text,
                "scope_globs": norm_globs,
                "source": "bootstrap",
                "author": f"bootstrap:{origin}"[:80],
                "confidence": 0.85,
                "blocking": False,
                "status": "active",
            },
        )
        created.append(mem)

    return {
        "profile": profile,
        "created": created,
        "skipped": skipped,
        "removed": removed,
        "fetch_errors": fetch_errors,
        "partial": bool(fetch_errors),
        "ok": not bool(fetch_errors),
        "profile_preserved": profile_preserved,
    }


# ---------------------------------------------------------------------------
# Merged-PR candidate extraction
# ---------------------------------------------------------------------------


def _is_bot_item(item: dict[str, Any]) -> bool:
    if item.get("sender_is_bot"):
        return True
    user = item.get("user")
    if isinstance(user, dict):
        if str(user.get("type") or "").lower() == "bot":
            return True
        if str(user.get("login") or "").lower().endswith("[bot]"):
            return True
    author = str(item.get("author") or item.get("by") or "").lower()
    return author.endswith("[bot]")


def _clean_comment_guidance(raw_body: str) -> str:
    # Strip quoted reply lines and fenced code blocks before testing guidance patterns.
    lines: list[str] = []
    in_fence = False
    for line in strip_invisible_chars(raw_body).splitlines():
        s = line.strip()
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or not s or s.startswith(">"):
            continue
        lines.append(s)
    joined = re.sub(r"\s+", " ", " ".join(lines)).strip()
    if not joined or _NOISE_COMMENT_RE.fullmatch(joined):
        return ""
    if is_poisoned_memory_text(joined):
        return ""
    # Strip explicit `@pr-agent remember/learn` prefix if present.
    stripped = _REMEMBER_PREFIX_RE.sub("", joined).strip()
    if stripped != joined and len(stripped) >= 10:
        if is_poisoned_memory_text(stripped):
            return ""
        return stripped[:400]
    if not _GUIDANCE_RE.search(joined):
        return ""
    # Reject speculative/hedged comments so low-confidence chatter does not pollute memory.
    if _SPECULATIVE_COMMENT_RE.search(joined):
        return ""
    # Avoid capturing bare questions with no actionable rule.
    if joined.endswith("?") and "?" not in joined[:-1] and not re.search(r"(?i)\b(?:always|never|must|remember|do not|don'?t)\b", joined):
        return ""
    if len(joined) < 15:
        return ""
    return joined[:400]


def extract_learnings_from_merged_pr(
    repo: str,
    pr_number: int,
    activity_or_comments: list[dict[str, Any]],
    *,
    auto_approve: bool = False,
) -> list[dict[str, Any]]:
    """Extract deduplicated candidate learnings from human review guidance in a
    merged PR. Saved as ``status="active"`` if ``auto_approve`` else ``"pending"``."""
    if not dm.valid_repo(repo):
        raise ValueError("invalid repository name")
    if int(pr_number) <= 0:
        raise ValueError("invalid pr_number")

    existing_entries = _load_all_raw(repo)
    existing_texts = {_norm_dedupe_text(str(e.get("text") or "")) for e in existing_entries}
    existing_sigs: list[tuple[set[str], list[str], str]] = [
        (
            _extract_tokens(str(e.get("text") or "")),
            _norm_globs(e.get("scope_globs")),
            _rule_polarity(str(e.get("text") or "")),
        )
        for e in existing_entries
        if e.get("status") != "archived"
    ]
    active_blocking = [
        e for e in existing_entries
        if e.get("status") == "active" and e.get("blocking") and e.get("kind") != "dismissed_pattern"
    ]
    created: list[dict[str, Any]] = []
    status = "active" if auto_approve else "pending"

    for item in activity_or_comments or []:
        if len(created) >= _MAX_MERGED_PR_LEARNINGS:
            break
        if not isinstance(item, dict) or _is_bot_item(item):
            continue
        raw_body = str(item.get("body") or item.get("text") or item.get("comment") or "").strip()
        if not raw_body:
            continue
        cleaned = _clean_comment_guidance(raw_body)
        if not cleaned:
            continue
        norm = _norm_dedupe_text(cleaned)
        if norm in existing_texts:
            continue

        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        author = (strip_invisible_chars(item.get("author") or user.get("login") or item.get("by") or "").strip()[:80]) or None
        path = _norm_path(str(item.get("path") or item.get("file") or ""))
        scope_globs = [_escape_glob_literal(path)] if path else ["**"]

        cand_tokens = _extract_tokens(cleaned)
        cand_pol = _rule_polarity(cleaned)
        # Skip near-duplicates on overlapping scopes.
        if any(
            pol == cand_pol
            and _globs_can_overlap(globs, scope_globs)
            and _is_near_duplicate_tokens(cand_tokens, toks, threshold=0.80)
            for toks, globs, pol in existing_sigs
        ):
            continue
        # Never extract a PR comment that contradicts an active blocking rule.
        if active_blocking and detect_cross_scope_conflicts(
            active_blocking,
            [{"text": cleaned, "scope_globs": scope_globs, "kind": "learning", "status": status}],
        ):
            continue

        existing_texts.add(norm)
        existing_sigs.append((cand_tokens, scope_globs, cand_pol))

        mem = add_memory(
            repo,
            {
                "kind": "learning",
                "text": cleaned[:dm.MEMORY_TEXT_MAX],
                "scope_globs": scope_globs,
                "source": "merged_outcome",
                "author": author,
                "confidence": 0.75,
                "blocking": False,
                "status": status,
            },
        )
        created.append(mem)

    return created


# ---------------------------------------------------------------------------
# Org-wide shared memory (inherited by all repos under the same owner/org)
# ---------------------------------------------------------------------------


def _org_lock_key(org: str) -> str:
    return f"orgmemlock:{org.lower()}"


def _load_all_org_raw(org: str) -> list[dict[str, Any]]:
    prefix = dm.org_memory_prefix(org)
    keys = store.rkeys(f"{prefix}*")
    if not keys:
        return []
    entries: list[dict[str, Any]] = []
    for item in store.rget_json_many(keys):
        if (
            isinstance(item, dict)
            and valid_memory_id(item.get("id"))
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ):
            entries.append(item)
    return entries


def _generate_org_mem_id(org: str) -> str:
    for _ in range(8):
        candidate = uuid.uuid4().hex[:10]
        if store.rget(dm.org_memory_key(org, candidate)) is None:
            return candidate
    return uuid.uuid4().hex[:16]


def list_org_memories(
    org: str,
    *,
    status: str | None = None,
    kind: str | None = None,
) -> list[dict[str, Any]]:
    """List org-wide shared memories for ``org``."""
    entries = _load_all_org_raw(org)
    if status is not None:
        entries = [e for e in entries if e.get("status") == status]
    if kind is not None:
        entries = [e for e in entries if e.get("kind") == kind]
    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id") or "")), reverse=True)
    return entries


def get_org_memory(org: str, mem_id: str) -> dict[str, Any] | None:
    dm.org_memory_prefix(org)
    if not valid_memory_id(mem_id):
        return None
    raw = store.rget_json(dm.org_memory_key(org, mem_id))
    return raw if isinstance(raw, dict) else None


def add_org_memory(org: str, entry: dm.MemoryEntry | dict[str, Any]) -> dict[str, Any]:
    """Create and persist an org-wide shared memory entry."""
    dm.org_memory_prefix(org)
    with store.key_lock(_org_lock_key(org)):
        data = entry.model_dump() if isinstance(entry, dm.MemoryEntry) else dict(entry)
        if isinstance(data.get("text"), str):
            raw_text = strip_invisible_chars(data["text"]).strip()
            poison_raw = is_poisoned_memory_text(raw_text)
            if poison_raw:
                raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
            cleaned_text = _clean_memory_text(raw_text, redact=True)
            poison_clean = is_poisoned_memory_text(cleaned_text)
            if poison_clean:
                raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
            data["text"] = cleaned_text
        if "expires_at" in data and data["expires_at"] is not None:
            if _parse_iso(data["expires_at"]) is None:
                raise ValueError(f"invalid expires_at timestamp: {data['expires_at']!r}")
        data["scope_globs"] = _norm_globs(data.get("scope_globs"))
        supplied_id = str(data.get("id") or "").strip()
        if supplied_id:
            if not valid_memory_id(supplied_id):
                raise ValueError("invalid memory id")
            mem_id = supplied_id
        else:
            mem_id = _generate_org_mem_id(org)
        data["id"] = mem_id
        if not data.get("created_at"):
            data["created_at"] = _now_iso()
        validated = dm.MemoryEntry.model_validate(data).model_dump()
        validated["scope_globs"] = _norm_globs(validated["scope_globs"])
        store.rset_json(dm.org_memory_key(org, mem_id), validated)
        # Enforce cap
        all_entries = _load_all_org_raw(org)
        excess = len(all_entries) - max(1, int(dm.ORG_MEMORY_MAX_ENTRIES))
        if excess > 0:
            victims = sorted(
                all_entries,
                key=lambda e: _eviction_key(e, protected=str(e.get("id") or "") == mem_id),
            )[:excess]
            victim_ids = {str(v.get("id") or "") for v in victims}
            if mem_id in victim_ids:
                # Retention cannot make room for the new rule without evicting
                # it (for example, every existing rule is blocking). Reject the
                # create and leave the existing rules intact.
                store.rdelete(dm.org_memory_key(org, mem_id))
                raise ValueError(
                    "Organization memory is at capacity; archive an existing rule before adding a new one."
                )
            for vid in victim_ids:
                if vid:
                    with store.key_lock(f"orgmemlock:{org.lower()}:{vid}"):
                        store.rdelete(dm.org_memory_key(org, vid))
        return validated


def update_org_memory(org: str, mem_id: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    dm.org_memory_prefix(org)
    if not valid_memory_id(mem_id):
        return None
    key = dm.org_memory_key(org, mem_id)
    # All org writers take the org lock so a concurrent create cannot prune
    # this entry between the read and the write.
    with store.key_lock(_org_lock_key(org)):
        with store.key_lock(f"orgmemlock:{org.lower()}:{mem_id}"):
            existing = store.rget_json(key)
            if not isinstance(existing, dict):
                return None
            merged = dict(existing)
            for field_key, value in patch.items():
                if field_key not in _UPDATABLE_FIELDS:
                    continue
                if field_key == "text" and isinstance(value, str):
                    raw_text = strip_invisible_chars(value).strip()
                    poison_raw = is_poisoned_memory_text(raw_text)
                    if poison_raw:
                        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
                    cleaned_text = _clean_memory_text(raw_text, redact=True)
                    poison_clean = is_poisoned_memory_text(cleaned_text)
                    if poison_clean:
                        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
                    merged[field_key] = cleaned_text
                elif field_key == "scope_globs":
                    merged[field_key] = _norm_globs(value)
                else:
                    merged[field_key] = value
            validated = dm.MemoryEntry.model_validate(merged).model_dump()
            validated["scope_globs"] = _norm_globs(validated["scope_globs"])
            store.rset_json(key, validated)
            return validated


def delete_org_memory(org: str, mem_id: str) -> bool:
    dm.org_memory_prefix(org)
    if not valid_memory_id(mem_id):
        return False
    with store.key_lock(_org_lock_key(org)):
        with store.key_lock(f"orgmemlock:{org.lower()}:{mem_id}"):
            return store.rdelete(dm.org_memory_key(org, mem_id)) > 0


# ---------------------------------------------------------------------------
# Dry-run Recall Simulator (exact backend scoring without mutating hits)
# ---------------------------------------------------------------------------


def simulate_retrieval(
    repo: str,
    changed_paths: list[str],
    diff_text: str = "",
    *,
    max_chars: int = 6000,
    include_pending: bool = False,
    include_org: bool = True,
) -> dict[str, Any]:
    """Dry-run version of ``retrieve_for_diff`` returning per-entry score
    breakdowns, matched globs/keywords, and budget accounting without
    incrementing ``hits`` or updating ``last_used``."""
    dm.memory_prefix(repo)
    norm_paths = [_norm_path(p) for p in (changed_paths or []) if _norm_path(p)]
    # Live retrieval returns nothing without a changed path, so the simulator
    # must not invent keyword-only matches from a snippet alone.
    if not norm_paths or max_chars <= 0:
        return {
            "repo": repo,
            "matches": [],
            "used_chars": 0,
            "max_chars": max(0, int(max_chars)),
            "candidate_count": 0,
        }

    now = datetime.now(timezone.utc)
    statuses = {"active", "pending"} if include_pending else {"active"}
    repo_candidates = [
        e for e in _load_all_raw(repo)
        if e.get("status") in statuses
        and not _is_entry_expired(e, now=now)
        and not is_poisoned_memory_text(e.get("text"))
    ]
    candidates = list(repo_candidates)
    if include_org:
        org = repo.split("/", 1)[0]
        # Only active repository rules that apply to these paths override an
        # inherited org rule; pending or out-of-scope duplicates must not.
        matching_active_repo = [
            e for e in repo_candidates
            if e.get("status") == "active" and _entry_matches_paths(e, norm_paths)[0]
        ]
        repo_texts = {
            _norm_dedupe_text(str(e.get("text") or ""))
            for e in matching_active_repo
        }
        org_candidates: list[dict[str, Any]] = []
        for org_entry in list_org_memories(org, status="active"):
            if _is_entry_expired(org_entry, now=now) or is_poisoned_memory_text(org_entry.get("text")):
                continue
            if not _entry_matches_paths(org_entry, norm_paths)[0]:
                continue
            norm_text = _norm_dedupe_text(str(org_entry.get("text") or ""))
            if norm_text and norm_text not in repo_texts:
                tagged = dict(org_entry)
                tagged["inherited_org"] = org
                org_candidates.append(tagged)
        if org_candidates and matching_active_repo:
            org_conflicts = detect_cross_scope_conflicts(matching_active_repo, org_candidates)
            suppressed_org_ids = {
                str(c["higher_scope_entry"].get("id") or "") for c in org_conflicts
            }
            org_candidates = [
                e for e in org_candidates if str(e.get("id") or "") not in suppressed_org_ids
            ]
        candidates.extend(org_candidates)

    diff_tokens = _extract_tokens(diff_text) | _extract_tokens(" ".join(norm_paths))

    scored_rules: list[tuple[tuple[float, float, str, str], dict[str, Any]]] = []
    scored_dismissed: list[tuple[tuple[float, float, str, str], dict[str, Any]]] = []

    for entry in candidates:
        globs = _norm_globs(entry.get("scope_globs"))
        matched_globs: list[str] = []
        specific = False
        if norm_paths:
            for g in globs:
                if any(_glob_matches(p, g) for p in norm_paths):
                    matched_globs.append(g)
                    if g not in ("**", "*"):
                        specific = True
            if not matched_globs:
                continue
        mem_tokens = _extract_tokens(str(entry.get("text") or ""))
        overlap_tokens = sorted(mem_tokens & diff_tokens) if (mem_tokens and diff_tokens) else []
        if not norm_paths and not overlap_tokens:
            continue
        overlap = (len(overlap_tokens) / len(mem_tokens)) if mem_tokens else 0.0
        confidence = _safe_float(entry.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0)
        blocking_bonus = 3.0 if entry.get("blocking") else 0.0
        specificity_bonus = 0.5 if specific else 0.0
        ref_dt = _parse_iso(entry.get("last_used")) or _parse_iso(entry.get("created_at"))
        if ref_dt is not None:
            age_days = max(0.0, (now - ref_dt).total_seconds() / 86400.0)
            recency = 1.0 / (1.0 + age_days / 30.0)
        else:
            recency = 0.25

        score = blocking_bonus + (overlap * 4.0) + (confidence * 2.0) + recency + specificity_bonus
        cost = _entry_char_cost(entry)
        record = {
            "entry": entry,
            "score": round(score, 3),
            "matched_globs": matched_globs,
            "matched_keywords": overlap_tokens[:8],
            "specific_match": specific,
            "char_cost": cost,
            "inherited_org": entry.get("inherited_org"),
            "breakdown": {
                "blocking": round(blocking_bonus, 3),
                "keyword_overlap": round(overlap * 4.0, 3),
                "confidence": round(confidence * 2.0, 3),
                "recency": round(recency, 3),
                "specificity": round(specificity_bonus, 3),
            },
        }
        sort_key = (score, confidence, str(entry.get("created_at") or ""), str(entry.get("id") or ""))
        if entry.get("kind") == "dismissed_pattern":
            scored_dismissed.append((sort_key, record))
        else:
            scored_rules.append((sort_key, record))

    scored_rules.sort(key=lambda item: item[0], reverse=True)
    scored_dismissed.sort(key=lambda item: item[0], reverse=True)

    used_chars = 0
    dismissed_cap = max_chars // 4 if scored_rules else max_chars
    dismissed_used = 0
    results: list[dict[str, Any]] = []
    overflow_dismissed: list[dict[str, Any]] = []

    for _, rec in scored_dismissed:
        cost = rec["char_cost"]
        if dismissed_used + cost <= dismissed_cap and used_chars + cost <= max_chars:
            dismissed_used += cost
            used_chars += cost
            results.append({**rec, "included": True, "excluded_reason": None})
        else:
            overflow_dismissed.append(rec)

    for _, rec in scored_rules:
        cost = rec["char_cost"]
        if used_chars + cost <= max_chars:
            used_chars += cost
            results.append({**rec, "included": True, "excluded_reason": None})
        else:
            results.append({**rec, "included": False, "excluded_reason": "budget_exceeded"})

    for rec in overflow_dismissed:
        cost = rec["char_cost"]
        if used_chars + cost <= max_chars:
            used_chars += cost
            results.append({**rec, "included": True, "excluded_reason": None})
        else:
            results.append({**rec, "included": False, "excluded_reason": "budget_exceeded"})

    results.sort(key=lambda r: (1 if r["included"] else 0, r["score"]), reverse=True)
    return {
        "repo": repo,
        "matches": results,
        "used_chars": used_chars,
        "max_chars": max_chars,
        "candidate_count": len(candidates),
    }


# ---------------------------------------------------------------------------
# Memory Hygiene: duplicate detection, contradiction radar, merge, stale decay
# ---------------------------------------------------------------------------

_POSITIVE_POLARITY_RE = re.compile(
    r"(?i)\b(?:always|must|prefer|require|requires|use|enforce|ensure|keep|mandatory)\b"
)
_NEGATIVE_POLARITY_RE = re.compile(
    r"(?i)\b(?:never|avoid|do\s+not|must\s+not|don'?t|forbid|forbidden|prohibited|disallow|disallowed|ban|banned|no\s+longer)\b"
)
_POLARITY_STOPWORDS = frozenset({
    "always", "never", "must", "avoid", "prefer", "require", "requires",
    "enforce", "ensure", "keep", "mandatory", "forbid", "forbidden",
    "prohibited", "disallow", "disallowed", "banned", "longer", "dont",
    "rule", "rules", "convention", "conventions", "repo", "repository",
    "code", "codebase", "file", "files",
})


def _glob_segments(pattern: str) -> list[str]:
    return [seg for seg in _norm_path(pattern).split("/") if seg]


def _segments_can_overlap(a: str, b: str) -> bool:
    """Whether two single path segments (no ``/``) can match the same name."""
    if a == "**" or b == "**" or a == b:
        return True
    a_wild = any(ch in a for ch in "*?[")
    b_wild = any(ch in b for ch in "*?[")
    if a_wild and b_wild:
        _, ext_a = posixpath.splitext(a)
        _, ext_b = posixpath.splitext(b)
        if (
            ext_a
            and ext_b
            and not any(ch in ext_a + ext_b for ch in "*?[")
            and ext_a.lower() != ext_b.lower()
        ):
            return False
        return True
    if a_wild:
        return fnmatch.fnmatchcase(b, a)
    if b_wild:
        return fnmatch.fnmatchcase(a, b)
    return False


def _globs_can_overlap(globs_a: list[str], globs_b: list[str]) -> bool:
    """Conservative segment-aware check for whether two scope globs can match
    the same path. ``*`` only spans one path segment, so a prefix match alone
    (``src/*.py`` vs ``src/models/config.txt``) is not an overlap."""
    na = _norm_globs(globs_a)
    nb = _norm_globs(globs_b)
    if any(g in ("**", "*", "**/*") for g in na) or any(g in ("**", "*", "**/*") for g in nb):
        return True
    if set(na) & set(nb):
        return True
    for ga in na:
        seg_a = _glob_segments(ga)
        for gb in nb:
            seg_b = _glob_segments(gb)
            i = 0
            while i < len(seg_a) and i < len(seg_b):
                if not _segments_can_overlap(seg_a[i], seg_b[i]):
                    break
                if seg_a[i] == "**" or seg_b[i] == "**":
                    return True
                i += 1
            else:
                if i == len(seg_a) and i == len(seg_b):
                    return True
                if i == len(seg_a) and seg_a and seg_a[-1] == "**":
                    return True
                if i == len(seg_b) and seg_b and seg_b[-1] == "**":
                    return True
    return False


def _rule_polarity(text: str) -> str:
    has_pos = bool(_POSITIVE_POLARITY_RE.search(text))
    has_neg = bool(_NEGATIVE_POLARITY_RE.search(text))
    if has_neg and not has_pos:
        return "negative"
    if has_pos and not has_neg:
        return "positive"
    if has_neg and has_pos:
        # Check which appears first in the directive
        m_pos = _POSITIVE_POLARITY_RE.search(text)
        m_neg = _NEGATIVE_POLARITY_RE.search(text)
        if m_neg and m_pos:
            # "Must not ..." starts both directives at the same index;
            # the negative form must win that tie.
            return "negative" if m_neg.start() <= m_pos.start() else "positive"
    return "neutral"


def analyze_hygiene(
    repo: str,
    *,
    stale_days: int = 14,
    overlap_threshold: float = 0.45,
) -> dict[str, Any]:
    """Analyze repository memory health: duplicate/overlapping rules,
    contradictory directives on overlapping scopes, low-confidence entries,
    and stale zero-hit entries."""
    dm.memory_prefix(repo)
    non_archived = [e for e in list_memories(repo) if e.get("status") != "archived"]
    now = datetime.now(timezone.utc)

    tokens_by_id: dict[str, set[str]] = {}
    subject_tokens_by_id: dict[str, set[str]] = {}
    polarity_by_id: dict[str, str] = {}
    for entry in non_archived:
        eid = str(entry["id"])
        txt = str(entry.get("text") or "")
        toks = _extract_tokens(txt)
        tokens_by_id[eid] = toks
        subject_tokens_by_id[eid] = toks - _POLARITY_STOPWORDS
        polarity_by_id[eid] = _rule_polarity(txt)

    duplicate_pairs: list[dict[str, Any]] = []
    contradictions: list[dict[str, Any]] = []

    for i in range(len(non_archived)):
        a = non_archived[i]
        aid = str(a["id"])
        ta = tokens_by_id[aid]
        sa = subject_tokens_by_id[aid]
        pa = polarity_by_id[aid]
        for j in range(i + 1, len(non_archived)):
            b = non_archived[j]
            bid = str(b["id"])
            tb = tokens_by_id[bid]
            sb = subject_tokens_by_id[bid]
            pb = polarity_by_id[bid]

            union = ta | tb
            sim = (len(ta & tb) / len(union)) if union else 0.0
            scopes_overlap = _globs_can_overlap(a.get("scope_globs") or [], b.get("scope_globs") or [])

            if (
                scopes_overlap
                and pa != "neutral"
                and pb != "neutral"
                and pa != pb
                and a.get("kind") != "dismissed_pattern"
                and b.get("kind") != "dismissed_pattern"
            ):
                shared_subjects = sorted(sa & sb)
                if len(shared_subjects) >= 2:
                    contradictions.append({
                        "a": a,
                        "b": b,
                        "shared_topics": shared_subjects[:6],
                        "polarity_a": pa,
                        "polarity_b": pb,
                    })
                    continue

            if sim >= overlap_threshold:
                duplicate_pairs.append({
                    "a": a,
                    "b": b,
                    "similarity": round(sim * 100),
                    "shared_tokens": sorted(ta & tb)[:6],
                    "scopes_overlap": scopes_overlap,
                })

    duplicate_pairs.sort(key=lambda x: x["similarity"], reverse=True)
    contradictions.sort(key=lambda x: len(x["shared_topics"]), reverse=True)

    low_confidence = [
        e for e in non_archived if _safe_float(e.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0) < 0.60
    ]

    stale_entries: list[dict[str, Any]] = []
    for e in non_archived:
        hits = _safe_int(e.get("hits"), 0)
        ref_dt = _parse_iso(e.get("last_used")) or _parse_iso(e.get("created_at"))
        if ref_dt is None:
            continue
        age_days = (now - ref_dt).total_seconds() / 86400.0
        if (hits == 0 and age_days >= stale_days) or age_days >= stale_days * 3:
            stale_entries.append({**e, "age_days": round(age_days, 1)})

    penalty = (
        len(contradictions) * 15
        + len(duplicate_pairs) * 5
        + len(low_confidence) * 3
        + len(stale_entries) * 2
    )
    health_score = max(0, min(100, 100 - penalty))

    return {
        "repo": repo,
        "total_active_and_pending": len(non_archived),
        "health_score": health_score,
        "duplicate_pairs": duplicate_pairs[:12],
        "contradictions": contradictions[:12],
        "low_confidence": low_confidence[:20],
        "stale_entries": stale_entries[:20],
    }


def merge_memories(
    repo: str,
    keep_id: str,
    merge_ids: list[str],
    *,
    text: str | None = None,
    scope_globs: list[str] | None = None,
    blocking: bool | None = None,
    archive_merged: bool = True,
) -> dict[str, Any]:
    """Consolidate ``merge_ids`` into ``keep_id``, unioning scope globs,
    summing hit counts, keeping highest confidence & blocking flag, and
    archiving (or deleting) the merged duplicates."""
    dm.memory_prefix(repo)
    if not valid_memory_id(keep_id):
        raise ValueError("invalid keep_id")
    clean_merge_ids = list(dict.fromkeys(
        mid for mid in (merge_ids or [])
        if valid_memory_id(mid) and mid != keep_id
    ))
    if not clean_merge_ids:
        raise ValueError("merge_ids must contain at least one distinct valid memory id")

    with store.key_lock(_repo_lock_key(repo)):
        keep = store.rget_json(dm.memory_key(repo, keep_id))
        if not isinstance(keep, dict):
            raise KeyError("keep_id not found")

        merged_records: list[dict[str, Any]] = []
        for mid in clean_merge_ids:
            rec = store.rget_json(dm.memory_key(repo, mid))
            if isinstance(rec, dict):
                merged_records.append(rec)

        if not merged_records:
            raise KeyError("none of merge_ids were found")

        if keep.get("status") != "active" and any(
            rec.get("status") == "active" for rec in merged_records
        ):
            raise ValueError(
                "Cannot merge an active rule into a non-active target; keep the active rule instead."
            )

        if scope_globs is not None:
            explicit_globs: list[str] = []
            for g in scope_globs:
                norm_g = _norm_path(str(g or ""))
                if norm_g and norm_g not in explicit_globs:
                    explicit_globs.append(norm_g)
            if not explicit_globs:
                explicit_globs = ["**"]
            if len(explicit_globs) > 20:
                raise ValueError("scope_globs must contain 20 or fewer distinct globs")
            combined_globs = explicit_globs
        else:
            combined_globs = list(_norm_globs(keep.get("scope_globs")))

        applied_ids = {
            str(mid) for mid in (keep.get("_merged_ids") or [])
            if isinstance(mid, str) and mid
        }
        total_hits = _safe_int(keep.get("hits"), 0)
        max_conf = _safe_float(keep.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0)
        is_blocking = bool(keep.get("blocking")) if blocking is None else bool(blocking)
        latest_used = keep.get("last_used")

        for rec in merged_records:
            mid = str(rec.get("id") or "")
            # Replaying a merge after a partial archive failure must not add the
            # same source's hits again.
            if mid in applied_ids or rec.get("status") == "archived":
                continue
            if scope_globs is None:
                for g in _norm_globs(rec.get("scope_globs")):
                    if g not in combined_globs:
                        combined_globs.append(g)
            total_hits += _safe_int(rec.get("hits"), 0)
            max_conf = max(max_conf, _safe_float(rec.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0))
            if blocking is None and rec.get("blocking"):
                is_blocking = True
            rec_used = rec.get("last_used")
            if rec_used and (not latest_used or str(rec_used) > str(latest_used)):
                latest_used = rec_used

        if scope_globs is None and len(combined_globs) > 20:
            raise ValueError(
                "Merged scope would exceed 20 globs; pass an explicit scope_globs list of 20 or fewer."
            )

        updated = dict(keep)
        if text is not None and text.strip():
            raw_merge_text = strip_invisible_chars(text).strip()
            poison_raw = is_poisoned_memory_text(raw_merge_text)
            if poison_raw:
                raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
            cleaned_merge_text = _clean_memory_text(raw_merge_text, redact=True)[:dm.MEMORY_TEXT_MAX]
            poison_clean = is_poisoned_memory_text(cleaned_merge_text)
            if poison_clean:
                raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
            updated["text"] = cleaned_merge_text
        updated["scope_globs"] = _norm_globs(combined_globs)
        updated["hits"] = total_hits
        updated["confidence"] = round(min(1.0, max_conf), 3)
        updated["blocking"] = is_blocking
        updated["last_used"] = latest_used
        validated = dm.MemoryEntry.model_validate(updated).model_dump()
        validated["scope_globs"] = _norm_globs(validated["scope_globs"])
        merged_marker_ids = list(applied_ids)
        for rec in merged_records:
            mid = str(rec.get("id") or "")
            if mid and mid not in merged_marker_ids:
                merged_marker_ids.append(mid)
        if merged_marker_ids:
            validated["_merged_ids"] = merged_marker_ids[-64:]
        store.rset_json(dm.memory_key(repo, keep_id), validated)

        removed_ids: list[str] = []
        for rec in merged_records:
            mid = str(rec["id"])
            if archive_merged:
                archived = dict(rec)
                archived["status"] = "archived"
                store.rset_json(dm.memory_key(repo, mid), archived)
            else:
                store.rdelete(dm.memory_key(repo, mid))
            removed_ids.append(mid)

        return {
            "kept": validated,
            "merged_ids": removed_ids,
            "archived": archive_merged,
        }


def decay_stale_memories(
    repo: str,
    *,
    stale_days: int = 14,
    decay_step: float = 0.15,
    archive_below: float = 0.35,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Decay confidence of stale zero-hit non-blocking entries and archive
    those falling below ``archive_below``."""
    dm.memory_prefix(repo)
    now = datetime.now(timezone.utc)
    decayed: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []

    with store.key_lock(_repo_lock_key(repo)):
        entries = _load_all_raw(repo)
        for entry in entries:
            if entry.get("status") != "active":
                continue
            mem_id = str(entry.get("id") or "")
            if not mem_id:
                continue
            is_expired = _is_entry_expired(entry, now=now)
            if not is_expired:
                if entry.get("blocking"):
                    continue
                hits = _safe_int(entry.get("hits"), 0)
                ref_dt = _parse_iso(entry.get("last_used")) or _parse_iso(entry.get("created_at"))
                if ref_dt is None:
                    continue
                age_days = (now - ref_dt).total_seconds() / 86400.0
                if hits > 0 or age_days < stale_days:
                    continue
            else:
                hits = _safe_int(entry.get("hits"), 0)
            with store.key_lock(f"memlock:{repo.lower()}:{mem_id}"):
                latest = store.rget_json(dm.memory_key(repo, mem_id))
                if not isinstance(latest, dict) or latest.get("status") != "active":
                    continue
                if _is_entry_expired(latest, now=now):
                    updated = dict(latest)
                    updated["status"] = "archived"
                    if not dry_run:
                        store.rset_json(dm.memory_key(repo, mem_id), updated)
                    will_archive = True
                else:
                    if latest.get("blocking"):
                        continue
                    # A retrieval may have recorded a hit after the outer snapshot.
                    if _safe_int(latest.get("hits"), 0) != hits or latest.get("last_used") != entry.get("last_used"):
                        continue
                    old_conf = _safe_float(latest.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0)
                    new_conf = round(max(0.0, old_conf - abs(decay_step)), 3)
                    will_archive = new_conf < archive_below
                    updated = dict(latest)
                    updated["confidence"] = new_conf
                    if will_archive:
                        updated["status"] = "archived"
                    if not dry_run:
                        store.rset_json(dm.memory_key(repo, mem_id), updated)
            if will_archive:
                archived.append(updated)
            else:
                decayed.append(updated)

    return {
        "repo": repo,
        "dry_run": dry_run,
        "decayed_count": len(decayed),
        "archived_count": len(archived),
        "decayed": decayed,
        "archived": archived,
    }


# ---------------------------------------------------------------------------
# Cross-Repository Scoped Knowledge (Helios Section 18)
# ---------------------------------------------------------------------------

_BEYOND_REPO_SCOPES = frozenset({
    dm.MemoryScope.PROJECT.value,
    dm.MemoryScope.TENANT.value,
    dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value,
})

_SCOPE_ORDER: dict[str, int] = {
    dm.MemoryScope.WORKFLOW.value: 0,
    dm.MemoryScope.REPOSITORY.value: 1,
    dm.MemoryScope.PROJECT.value: 2,
    dm.MemoryScope.TENANT.value: 3,
    dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value: 4,
}

_GITHUB_REPO_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:/[^\s)\"'>]*)?",
    re.IGNORECASE,
)
_GITHUB_SSH_REMOTE_RE = re.compile(
    r"(?:ssh://)?git@github\.com[:/][A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?(?:/[^\s)\"'>]*)?",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_WIN_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z]:\\[^\s\"'`<>|,;]+|\\\\[A-Za-z0-9_.-]+\\[^\s\"'`<>|,;]+)"
)
_UNIX_ABS_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])/(?:"
    r"(?:Users|home|var|etc|opt|srv|tmp|root|mnt|Volumes|private|workspace|app|usr|data|media|proc|sys|bin|sbin|lib)/[^\s\"'`<>|,;]+"
    r"|[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/[^\s\"'`<>|,;]+"
    r"|[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,8}(?=[\s\"'`<>|,;.)\]]|$)"
    r")"
)
_OWNER_REPO_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])\b([A-Za-z0-9][A-Za-z0-9_.-]{1,38})/([A-Za-z0-9][A-Za-z0-9_.-]{1,99})\b(?![A-Za-z0-9_./:-])"
)
_COMMON_TECH_TOKENS = frozenset({
    "react", "vue", "angular", "svelte", "next", "nuxt", "python", "typescript",
    "javascript", "rust", "go", "java", "kotlin", "swift", "csharp", "cpp",
    "ruby", "php", "node", "deno", "bun", "docker", "kubernetes", "redis",
    "postgres", "mysql", "sqlite", "linux", "macos", "mac", "windows", "ios",
    "android", "get", "post", "put", "patch", "delete", "head", "options",
    "http", "https", "tcp", "udp", "grpc", "rest", "graphql", "json", "yaml",
    "toml", "xml", "html", "css", "scss", "sql", "nosql", "jwt", "oauth",
    "oidc", "saml", "tls", "ssl", "ssh", "cli", "api", "sdk", "ui", "ux",
    "ci", "cd", "cpu", "gpu", "ram", "disk", "ssd", "utc", "iso", "utf",
    "utf-8", "ascii", "ipv4", "ipv6", "true", "false", "yes", "no", "on",
    "off", "all", "none", "any", "null", "undefined", "read", "write", "sync",
    "async", "await", "dev", "prod", "staging", "test", "unit", "integration",
    "e2e", "client", "server", "frontend", "backend", "desktop", "mobile",
    "web", "public", "private", "internal", "external", "allow", "deny",
    "pass", "fail", "warn", "warning", "error", "info", "debug", "high",
    "medium", "low", "major", "minor", "min", "max", "old", "new", "before",
    "after", "left", "right", "top", "bottom", "start", "stop", "end", "open",
    "close", "push", "pull", "base", "light", "dark", "key", "value", "input",
    "output", "request", "response", "encode", "decode", "parent", "child",
    "src", "dst", "import", "export", "enable", "disable", "create", "update",
    "local", "remote", "alpha", "beta", "js", "ts",
})
_GENERIC_SLASH_PAIRS = frozenset({
    "ci/cd", "http/https", "tcp/ip", "read/write", "get/post", "true/false",
    "yes/no", "input/output", "client/server", "request/response", "sync/async",
    "utf-8/ascii", "json/yaml", "i/o", "n/a", "and/or", "pass/fail",
    "before/after", "old/new", "left/right", "light/dark", "cpu/memory",
    "min/max", "key/value", "parent/child", "src/dst", "encode/decode",
    "pack/unpack", "open/close", "push/pull", "base/head", "prod/staging",
    "dev/prod", "http/1.1", "http/2", "http/3", "oauth/2", "tls/1.2", "tls/1.3",
    "application/json", "application/xml", "application/octet-stream",
    "application/x-www-form-urlencoded", "multipart/form-data",
    "text/plain", "text/html", "text/css", "text/csv", "image/png", "image/jpeg",
    "image/svg+xml",
})
_GENERIC_DIR_LEFT = frozenset({
    "src", "lib", "app", "backend", "frontend", "tests", "test", "docs",
    "config", "scripts", "pkg", "cmd", "internal", "components", "services",
    "models", "utils", "api", "web", "db", "migrations",
})
_COMMON_CODE_EXTS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".cs", ".java",
    ".md", ".yml", ".yaml", ".json", ".toml", ".sql", ".css", ".html", ".txt",
})


def _norm_memory_scope(scope: str | dm.MemoryScope) -> str:
    val = scope.value if isinstance(scope, dm.MemoryScope) else str(scope or "").strip().lower()
    if val not in _SCOPE_ORDER:
        raise ValueError(f"invalid memory scope: {scope!r}")
    return val


def sanitize_knowledge_text(text: str, *, target_scope: str | dm.MemoryScope) -> str:
    """Sanitize knowledge text for ``target_scope``.

    Always strips invisible/control characters and applies
    ``redaction.redact_text``. When ``target_scope`` is beyond ``repository``
    (``project``, ``tenant``, ``approved_general_knowledge``), also strips
    emails, private ``owner/repo`` identifiers, GitHub repo URLs, and absolute
    local filesystem paths.
    """
    scope_val = _norm_memory_scope(target_scope)
    out = redaction.redact_text(strip_invisible_chars(text))

    if scope_val in _BEYOND_REPO_SCOPES:
        out = _GITHUB_REPO_URL_RE.sub("[REDACTED_REPO_URL]", out)
        out = _GITHUB_SSH_REMOTE_RE.sub("[REDACTED_REPO_URL]", out)
        out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
        out = _WIN_ABS_PATH_RE.sub("[REDACTED_PATH]", out)
        out = _UNIX_ABS_PATH_RE.sub("[REDACTED_PATH]", out)

        def _replace_owner_repo(m: re.Match[str]) -> str:
            left, right = m.group(1), m.group(2)
            pair = f"{left}/{right}".lower()
            if pair in _GENERIC_SLASH_PAIRS:
                return m.group(0)
            if left.lower() in _COMMON_TECH_TOKENS and right.lower() in _COMMON_TECH_TOKENS:
                return m.group(0)
            if left.lower() in ("application", "text", "image", "audio", "video", "multipart"):
                return m.group(0)
            if re.fullmatch(r"v?\d+(?:\.\d+)*", right.lower()):
                return m.group(0)
            _, ext = posixpath.splitext(right.lower())
            if left.lower() in _GENERIC_DIR_LEFT and ext in _COMMON_CODE_EXTS:
                return m.group(0)
            return "[REDACTED_REPO]"

        out = _OWNER_REPO_RE.sub(_replace_owner_repo, out)

    return out.strip()


def _is_entry_expired(entry: dict[str, Any], *, now: datetime | None = None) -> bool:
    exp = _parse_iso(entry.get("expires_at"))
    if exp is None:
        return False
    ref = now or datetime.now(timezone.utc)
    return exp <= ref


def _scoped_lock_key(scope_val: str, scope_id: str, tenant_id: str) -> str:
    prefix = dm.scoped_memory_prefix(scope_val, scope_id, tenant_id=tenant_id)
    return f"scmemlock:{prefix}"


def _generate_scoped_mem_id(scope_val: str, scope_id: str, tenant_id: str) -> str:
    for _ in range(8):
        candidate = uuid.uuid4().hex[:10]
        if store.rget(dm.scoped_memory_key(scope_val, scope_id, candidate, tenant_id=tenant_id)) is None:
            return candidate
    return uuid.uuid4().hex[:16]


def add_scoped_memory(
    scope: str | dm.MemoryScope,
    scope_id: str,
    text: str,
    *,
    tenant_id: str = "default",
    category: str = "convention",
    kind: dm.MemoryKind = "learning",
    scope_globs: list[str] | None = None,
    provenance: dict[str, Any] | None = None,
    expires_at: str | None = None,
    approved_by: str | None = None,
    author: str | None = None,
    confidence: float = 0.7,
    blocking: bool = False,
    status: str = "active",
    project_id: str | None = None,
    supersedes_id: str | None = None,
    version: int = 1,
    mem_id: str | None = None,
) -> dict[str, Any]:
    """Create and persist a scoped memory entry with mandatory redaction/sanitization."""
    scope_val = _norm_memory_scope(scope)
    if scope_val == dm.MemoryScope.TENANT.value and not scope_id:
        scope_id = tenant_id
    if scope_val == dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value:
        if not (approved_by and str(approved_by).strip()):
            raise ValueError("approved_general_knowledge requires a non-empty approved_by")
        if not scope_id:
            scope_id = "global"

    prefix = dm.scoped_memory_prefix(scope_val, scope_id, tenant_id=tenant_id)
    raw_cleaned = strip_invisible_chars(text).strip()
    poison_raw = is_poisoned_memory_text(raw_cleaned)
    if poison_raw:
        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
    sanitized_text = sanitize_knowledge_text(raw_cleaned, target_scope=scope_val)
    if not sanitized_text:
        raise ValueError("memory text must be non-empty")
    poison_sanitized = is_poisoned_memory_text(sanitized_text)
    if poison_sanitized:
        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_sanitized})")

    prov = dict(provenance or {})
    if category:
        prov.setdefault("category", str(category).strip())
    if approved_by and str(approved_by).strip():
        prov["approved_by"] = str(approved_by).strip()
        prov.setdefault("approved_at", _now_iso())

    if expires_at is not None and _parse_iso(expires_at) is None:
        raise ValueError(f"invalid expires_at timestamp: {expires_at!r}")

    eff_tenant = (
        "global"
        if scope_val == dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value
        else dm._t(tenant_id)
    )
    eff_project = project_id
    if scope_val == dm.MemoryScope.PROJECT.value and not eff_project:
        eff_project = str(scope_id).strip().lower()

    with store.key_lock(_scoped_lock_key(scope_val, scope_id, tenant_id)):
        if mem_id:
            if not valid_memory_id(mem_id):
                raise ValueError("invalid memory id")
            mid = mem_id
        else:
            mid = _generate_scoped_mem_id(scope_val, scope_id, tenant_id)

        payload: dict[str, Any] = {
            "id": mid,
            "kind": kind,
            "text": sanitized_text[:dm.MEMORY_TEXT_MAX],
            "scope_globs": _norm_globs(scope_globs if scope_globs is not None else ["**"]),
            "source": "manual",
            "author": (str(author).strip()[:80] if author else (str(approved_by).strip()[:80] if approved_by else None)),
            "confidence": confidence,
            "blocking": blocking,
            "status": status,
            "created_at": _now_iso(),
            "scope": scope_val,
            "tenant_id": eff_tenant,
            "project_id": eff_project,
            "version": max(1, int(version)),
            "supersedes_id": supersedes_id,
            "provenance": prov,
            "expires_at": expires_at,
            "sanitized": bool(scope_val in _BEYOND_REPO_SCOPES or sanitized_text != str(text or "").strip()),
        }
        validated = dm.MemoryEntry.model_validate(payload).model_dump()
        validated["scope_globs"] = _norm_globs(validated["scope_globs"])
        store.rset_json(f"{prefix}{mid}", validated)

        # Enforce per-scope entry cap (prune expired entries first, then LRU).
        cap = (
            max(1, int(dm.ORG_MEMORY_MAX_ENTRIES))
            if scope_val in _BEYOND_REPO_SCOPES
            else max(1, int(dm.MEMORY_MAX_ENTRIES_PER_REPO))
        )
        all_keys = store.rkeys(f"{prefix}*")
        if len(all_keys) > cap:
            now = datetime.now(timezone.utc)
            all_entries = [
                item for item in store.rget_json_many(all_keys)
                if isinstance(item, dict) and valid_memory_id(item.get("id"))
            ]
            # Evict expired entries first before touching active non-expired ones.
            excess = len(all_entries) - cap
            if excess > 0:
                expired_ids = [
                    str(e["id"]) for e in all_entries
                    if str(e["id"]) != mid and _is_entry_expired(e, now=now)
                ]
                for eid in expired_ids[:excess]:
                    store.rdelete(f"{prefix}{eid}")
                    excess -= 1
                if excess > 0:
                    surviving = [e for e in all_entries if str(e["id"]) not in set(expired_ids)]
                    victims = sorted(
                        surviving,
                        key=lambda e: _eviction_key(e, protected=str(e.get("id") or "") == mid),
                    )[:excess]
                    victim_ids = {str(v.get("id") or "") for v in victims}
                    if mid in victim_ids:
                        store.rdelete(f"{prefix}{mid}")
                        raise ValueError(
                            f"Scoped memory ({scope_val}) is at capacity; archive an existing rule before adding a new one."
                        )
                    for vid in victim_ids:
                        if vid:
                            store.rdelete(f"{prefix}{vid}")
        return validated


def get_scoped_memory(
    scope: str | dm.MemoryScope,
    scope_id: str,
    mem_id: str,
    *,
    tenant_id: str = "default",
) -> dict[str, Any] | None:
    scope_val = _norm_memory_scope(scope)
    dm.scoped_memory_prefix(scope_val, scope_id, tenant_id=tenant_id)
    if not valid_memory_id(mem_id):
        return None
    raw = store.rget_json(dm.scoped_memory_key(scope_val, scope_id, mem_id, tenant_id=tenant_id))
    return raw if isinstance(raw, dict) else None


def list_scoped_memories(
    scope: str | dm.MemoryScope,
    scope_id: str,
    *,
    tenant_id: str = "default",
    include_expired: bool = False,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """List scoped memories for ``(scope, scope_id, tenant_id)``."""
    scope_val = _norm_memory_scope(scope)
    if scope_val == dm.MemoryScope.TENANT.value and not scope_id:
        scope_id = tenant_id
    if scope_val == dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value and not scope_id:
        scope_id = "global"
    prefix = dm.scoped_memory_prefix(scope_val, scope_id, tenant_id=tenant_id)
    keys = store.rkeys(f"{prefix}*")
    if not keys:
        return []
    now = datetime.now(timezone.utc)
    entries: list[dict[str, Any]] = []
    for item in store.rget_json_many(keys):
        if not (isinstance(item, dict) and item.get("id") and item.get("text")):
            continue
        if not include_expired and _is_entry_expired(item, now=now):
            continue
        if status is not None and item.get("status") != status:
            continue
        entries.append(item)
    entries.sort(key=lambda e: (str(e.get("created_at") or ""), str(e.get("id") or "")), reverse=True)
    return entries


_SCOPED_UPDATABLE_FIELDS = _UPDATABLE_FIELDS | frozenset({"expires_at", "provenance"})


def update_scoped_memory(
    scope: str | dm.MemoryScope,
    scope_id: str,
    mem_id: str,
    patch: dict[str, Any],
    *,
    tenant_id: str = "default",
) -> dict[str, Any] | None:
    """Update a scoped memory entry, incrementing ``version`` and recording ``supersedes_id``."""
    scope_val = _norm_memory_scope(scope)
    if not valid_memory_id(mem_id):
        return None
    if not isinstance(patch, dict):
        raise TypeError("patch must be a dict")
    key = dm.scoped_memory_key(scope_val, scope_id, mem_id, tenant_id=tenant_id)
    with store.key_lock(_scoped_lock_key(scope_val, scope_id, tenant_id)):
        existing = store.rget_json(key)
        if not isinstance(existing, dict):
            return None
        merged = dict(existing)
        for field_key, value in patch.items():
            if field_key not in _SCOPED_UPDATABLE_FIELDS:
                continue
            if field_key == "text" and isinstance(value, str):
                raw_val = strip_invisible_chars(value).strip()
                poison_raw = is_poisoned_memory_text(raw_val)
                if poison_raw:
                    raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")
                cleaned_val = sanitize_knowledge_text(raw_val, target_scope=scope_val)[:dm.MEMORY_TEXT_MAX]
                poison_clean = is_poisoned_memory_text(cleaned_val)
                if poison_clean:
                    raise ValueError(f"unsafe or poisoned memory text rejected ({poison_clean})")
                merged["text"] = cleaned_val
                if scope_val in _BEYOND_REPO_SCOPES or merged["text"] != value.strip():
                    merged["sanitized"] = True
            elif field_key == "scope_globs":
                merged["scope_globs"] = _norm_globs(value)
            elif field_key == "provenance" and isinstance(value, dict):
                merged["provenance"] = {**(existing.get("provenance") or {}), **value}
            elif field_key == "expires_at":
                if value is not None and _parse_iso(value) is None:
                    raise ValueError(f"invalid expires_at timestamp: {value!r}")
                merged["expires_at"] = value
            else:
                merged[field_key] = value

        prev_version = int(existing.get("version") or 1)
        merged["version"] = prev_version + 1
        merged["supersedes_id"] = str(existing.get("id") or mem_id)
        validated = dm.MemoryEntry.model_validate(merged).model_dump()
        validated["scope_globs"] = _norm_globs(validated["scope_globs"])
        store.rset_json(key, validated)
        return validated


def delete_scoped_memory(
    scope: str | dm.MemoryScope,
    scope_id: str,
    mem_id: str,
    *,
    tenant_id: str = "default",
) -> bool:
    """Delete one scoped memory entry. Returns ``True`` if removed."""
    scope_val = _norm_memory_scope(scope)
    dm.scoped_memory_prefix(scope_val, scope_id, tenant_id=tenant_id)
    if not valid_memory_id(mem_id):
        return False
    with store.key_lock(_scoped_lock_key(scope_val, scope_id, tenant_id)):
        return store.rdelete(
            dm.scoped_memory_key(scope_val, scope_id, mem_id, tenant_id=tenant_id)
        ) > 0


def invalidate_scoped_memories_for_paths(
    scope: str | dm.MemoryScope,
    scope_id: str,
    changed_paths: list[str],
    *,
    tenant_id: str = "default",
    include_wildcards: bool = False,
    reason: str = "path_invalidated",
) -> list[dict[str, Any]]:
    """Archive active scoped memories whose path globs match ``changed_paths``.

    By default only invalidates entries with specific (non-``**``/``*``) globs
    so repo-wide rules are not cleared on unrelated file edits.
    """
    scope_val = _norm_memory_scope(scope)
    norm_paths = [_norm_path(p) for p in (changed_paths or []) if _norm_path(p)]
    if not norm_paths:
        return []

    invalidated: list[dict[str, Any]] = []
    entries = list_scoped_memories(
        scope_val, scope_id, tenant_id=tenant_id, include_expired=False, status="active"
    )
    for entry in entries:
        matched, specific = _entry_matches_paths(entry, norm_paths)
        if not matched or (not specific and not include_wildcards):
            continue
        updated = update_scoped_memory(
            scope_val,
            scope_id,
            str(entry["id"]),
            {
                "status": "archived",
                "provenance": {
                    "invalidated_at": _now_iso(),
                    "invalidation_reason": reason,
                    "invalidated_paths": norm_paths[:20],
                },
            },
            tenant_id=tenant_id,
        )
        if updated is not None:
            invalidated.append(updated)
    return invalidated


def detect_cross_scope_conflicts(
    repo_entries: list[dict[str, Any]],
    higher_scope_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Detect contradictory directives between repository-local entries and
    higher-scope (project / tenant / general) entries."""
    conflicts: list[dict[str, Any]] = []
    for repo_e in repo_entries or []:
        if repo_e.get("kind") == "dismissed_pattern" or repo_e.get("status") == "archived":
            continue
        r_text = str(repo_e.get("text") or "")
        r_pol = _rule_polarity(r_text)
        if r_pol == "neutral":
            continue
        r_subj = _extract_tokens(r_text) - _POLARITY_STOPWORDS
        r_globs = repo_e.get("scope_globs") or ["**"]

        for high_e in higher_scope_entries or []:
            if high_e.get("kind") == "dismissed_pattern" or high_e.get("status") == "archived":
                continue
            h_text = str(high_e.get("text") or "")
            h_pol = _rule_polarity(h_text)
            if h_pol == "neutral" or h_pol == r_pol:
                continue
            h_globs = high_e.get("scope_globs") or ["**"]
            if not _globs_can_overlap(r_globs, h_globs):
                continue
            shared = sorted(r_subj & (_extract_tokens(h_text) - _POLARITY_STOPWORDS))
            if len(shared) >= 2:
                conflicts.append({
                    "repo_entry": repo_e,
                    "higher_scope_entry": high_e,
                    "higher_scope": high_e.get("scope"),
                    "shared_topics": shared[:6],
                    "polarity_repo": r_pol,
                    "polarity_higher": h_pol,
                    "resolution": "repository_precedence",
                })
    return conflicts


def promote_memory(
    entry: dm.MemoryEntry | dict[str, Any],
    *,
    to_scope: str | dm.MemoryScope,
    target_scope_id: str,
    tenant_id: str = "default",
    approver: str | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Promote a memory entry to a wider scope with mandatory provenance,
    sanitization, and explicit approver enforcement for general knowledge."""
    data = entry.model_dump() if isinstance(entry, dm.MemoryEntry) else dict(entry)
    target_scope_val = _norm_memory_scope(to_scope)
    source_scope_val = _norm_memory_scope(data.get("scope") or dm.MemoryScope.REPOSITORY.value)

    if _SCOPE_ORDER[target_scope_val] < _SCOPE_ORDER[source_scope_val]:
        raise ValueError(
            f"cannot promote from {source_scope_val!r} to narrower scope {target_scope_val!r}"
        )

    merged_prov = {**(data.get("provenance") or {}), **(provenance or {})}
    non_empty_prov = {
        k: v for k, v in merged_prov.items()
        if v not in (None, "", [], {})
    }
    if not non_empty_prov:
        raise ValueError("promotion requires non-empty provenance")

    clean_approver = str(approver or "").strip()
    if (
        target_scope_val == dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value
        and not clean_approver
    ):
        raise ValueError(
            "explicit approver is required to promote to approved_general_knowledge"
        )

    raw_text = strip_invisible_chars(str(data.get("text") or "")).strip()
    if not raw_text:
        raise ValueError("cannot promote empty memory text")
    poison_raw = is_poisoned_memory_text(raw_text)
    if poison_raw:
        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_raw})")

    sanitized_text = sanitize_knowledge_text(raw_text, target_scope=target_scope_val)
    if not sanitized_text:
        raise ValueError("memory text is empty after sanitization")
    poison_sanitized = is_poisoned_memory_text(sanitized_text)
    if poison_sanitized:
        raise ValueError(f"unsafe or poisoned memory text rejected ({poison_sanitized})")

    def _sanitize_prov_value(val: Any) -> Any:
        if isinstance(val, str):
            return sanitize_knowledge_text(val, target_scope=target_scope_val)
        if isinstance(val, list):
            return [_sanitize_prov_value(v) for v in val]
        if isinstance(val, dict):
            return {k: _sanitize_prov_value(v) for k, v in val.items()}
        return val

    if target_scope_val in _BEYOND_REPO_SCOPES:
        merged_prov = {k: _sanitize_prov_value(v) for k, v in merged_prov.items()}
        if target_scope_val == dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value:
            for repo_key in ("source_repo", "repo", "repository"):
                merged_prov.pop(repo_key, None)

    merged_prov["promoted_from_scope"] = source_scope_val
    if data.get("id"):
        merged_prov["promoted_from_id"] = str(data["id"])
    merged_prov["promoted_at"] = _now_iso()
    if clean_approver:
        merged_prov["approved_by"] = clean_approver

    promoted = add_scoped_memory(
        target_scope_val,
        target_scope_id,
        sanitized_text,
        tenant_id=tenant_id,
        category=str(merged_prov.get("category") or "convention"),
        kind=data.get("kind") or "learning",
        scope_globs=data.get("scope_globs") or ["**"],
        provenance=merged_prov,
        expires_at=data.get("expires_at"),
        approved_by=clean_approver or None,
        author=clean_approver or data.get("author"),
        confidence=float(data.get("confidence", 0.7)),
        blocking=bool(data.get("blocking", False)),
        status="active",
        supersedes_id=str(data.get("id") or "") or None,
    )
    # Mark sanitized=True explicitly for promoted knowledge
    if not promoted.get("sanitized"):
        key = dm.scoped_memory_key(
            target_scope_val, target_scope_id, promoted["id"], tenant_id=tenant_id
        )
        promoted["sanitized"] = True
        store.rset_json(key, promoted)
    return promoted


def retrieve_scoped_knowledge(
    repo: str,
    diff_files: list[str],
    *,
    diff_text: str = "",
    tenant_id: str = "default",
    project_id: str | None = None,
    workflow_id: str | None = None,
    cross_repo_enabled: bool = False,
    include_general: bool = False,
    max_chars: int = 6000,
) -> dict[str, Any]:
    """Retrieve scoped knowledge matching ``diff_files``.

    - Cross-repository scopes (``project``, ``tenant``,
      ``approved_general_knowledge``) are **strictly opt-in**
      (``cross_repo_enabled=False`` by default).
    - Enforces strict tenant isolation: ``tenant_id`` partitions ``workflow``,
      ``repository``, ``project``, and ``tenant`` keys so Tenant A can never
      read Tenant B's knowledge.
    - Detects and surfaces cross-scope conflicts, preserving repository-local
      precedence.
    """
    dm.memory_prefix(repo)
    clean_tenant = dm._t(tenant_id)
    norm_paths = [_norm_path(p) for p in (diff_files or []) if _norm_path(p)]
    if not norm_paths or max_chars <= 0:
        return {
            "repo": repo.lower(),
            "tenant_id": clean_tenant,
            "cross_repo_enabled": bool(cross_repo_enabled),
            "include_general": bool(cross_repo_enabled and include_general),
            "entries": [],
            "by_scope": {},
            "conflicts": [],
            "used_ids": [],
        }

    now = datetime.now(timezone.utc)
    by_scope: dict[str, list[dict[str, Any]]] = {}

    def _filter_matching(items: list[dict[str, Any]], scope_name: str) -> list[dict[str, Any]]:
        matched_items: list[dict[str, Any]] = []
        for entry in items:
            if (
                entry.get("status") != "active"
                or _is_entry_expired(entry, now=now)
                or is_poisoned_memory_text(entry.get("text"))
            ):
                continue
            ok, _ = _entry_matches_paths(entry, norm_paths)
            if ok:
                tagged = dict(entry)
                tagged["scope"] = scope_name
                matched_items.append(tagged)
        return matched_items

    # 1. Workflow scope (tenant-isolated)
    if workflow_id:
        wf_entries = _filter_matching(
            list_scoped_memories(
                dm.MemoryScope.WORKFLOW, workflow_id, tenant_id=clean_tenant, status="active"
            ),
            dm.MemoryScope.WORKFLOW.value,
        )
        if wf_entries:
            by_scope[dm.MemoryScope.WORKFLOW.value] = wf_entries

    # 2. Repository scope (scoped store for this tenant + legacy default repo memories)
    repo_entries = _filter_matching(
        list_scoped_memories(
            dm.MemoryScope.REPOSITORY, repo, tenant_id=clean_tenant, status="active"
        ),
        dm.MemoryScope.REPOSITORY.value,
    )
    seen_repo_ids = {str(e.get("id") or "") for e in repo_entries}
    for legacy in _filter_matching(list_memories(repo, status="active"), dm.MemoryScope.REPOSITORY.value):
        entry_tenant = str(legacy.get("tenant_id") or "default").lower()
        if entry_tenant == clean_tenant and str(legacy.get("id") or "") not in seen_repo_ids:
            repo_entries.append(legacy)
            seen_repo_ids.add(str(legacy.get("id") or ""))
    if repo_entries:
        by_scope[dm.MemoryScope.REPOSITORY.value] = repo_entries

    higher_scope_entries: list[dict[str, Any]] = []
    if cross_repo_enabled:
        # 3. Project scope (tenant-isolated)
        if project_id:
            proj_entries = _filter_matching(
                list_scoped_memories(
                    dm.MemoryScope.PROJECT, project_id, tenant_id=clean_tenant, status="active"
                ),
                dm.MemoryScope.PROJECT.value,
            )
            if proj_entries:
                by_scope[dm.MemoryScope.PROJECT.value] = proj_entries
                higher_scope_entries.extend(proj_entries)

        # 4. Tenant scope (strictly isolated by tenant_id)
        tenant_entries = _filter_matching(
            list_scoped_memories(
                dm.MemoryScope.TENANT, clean_tenant, tenant_id=clean_tenant, status="active"
            ),
            dm.MemoryScope.TENANT.value,
        )
        if tenant_entries:
            by_scope[dm.MemoryScope.TENANT.value] = tenant_entries
            higher_scope_entries.extend(tenant_entries)

        # 5. Approved general knowledge (opt-in only; must carry approval provenance)
        if include_general:
            gen_prefix = f"scmem:global:{dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value}:"
            gen_keys = store.rkeys(f"{gen_prefix}*")
            gen_raw = [
                item for item in (store.rget_json_many(gen_keys) if gen_keys else [])
                if isinstance(item, dict)
                and valid_memory_id(item.get("id"))
                and isinstance(item.get("text"), str)
                and item["text"].strip()
                and str(item.get("tenant_id") or "global").lower() == "global"
                and isinstance(item.get("provenance"), dict)
                and bool(str(item["provenance"].get("approved_by") or "").strip())
            ]
            gen_entries = _filter_matching(
                gen_raw, dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value
            )
            if gen_entries:
                by_scope[dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value] = gen_entries
                higher_scope_entries.extend(gen_entries)

    def _higher_entry_key(entry: dict[str, Any]) -> tuple[str, str, str, str]:
        return (
            str(entry.get("scope") or ""),
            str(entry.get("tenant_id") or ""),
            str(entry.get("project_id") or ""),
            str(entry.get("id") or ""),
        )

    conflicts = detect_cross_scope_conflicts(repo_entries, higher_scope_entries)
    suppressed_higher_keys = {
        _higher_entry_key(c["higher_scope_entry"]) for c in conflicts
    }

    # Precedence order: workflow > repository > project > tenant > approved_general_knowledge
    diff_tokens = _extract_tokens(diff_text) | _extract_tokens(" ".join(norm_paths))
    ordered_scopes = (
        dm.MemoryScope.WORKFLOW.value,
        dm.MemoryScope.REPOSITORY.value,
        dm.MemoryScope.PROJECT.value,
        dm.MemoryScope.TENANT.value,
        dm.MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value,
    )
    selected: list[dict[str, Any]] = []
    seen_texts: set[str] = set()
    used_chars = 0

    for scope_name in ordered_scopes:
        scope_items = by_scope.get(scope_name) or []
        if not scope_items:
            continue

        def _rank(entry: dict[str, Any]) -> tuple[float, float, str]:
            toks = _extract_tokens(str(entry.get("text") or ""))
            overlap = (len(toks & diff_tokens) / len(toks)) if (toks and diff_tokens) else 0.0
            blocking_bonus = 3.0 if entry.get("blocking") else 0.0
            conf = _safe_float(entry.get("confidence", 0.7), 0.7, lo=0.0, hi=1.0)
            return (blocking_bonus + overlap * 4.0 + conf * 2.0, conf, str(entry.get("id") or ""))

        for entry in sorted(scope_items, key=_rank, reverse=True):
            if scope_name in _BEYOND_REPO_SCOPES and _higher_entry_key(entry) in suppressed_higher_keys:
                continue
            norm_t = _norm_dedupe_text(str(entry.get("text") or ""))
            if norm_t in seen_texts:
                continue
            cost = _entry_char_cost(entry)
            if used_chars + cost > max_chars:
                continue
            seen_texts.add(norm_t)
            used_chars += cost
            selected.append(entry)

    return {
        "repo": repo.lower(),
        "tenant_id": clean_tenant,
        "cross_repo_enabled": bool(cross_repo_enabled),
        "include_general": bool(cross_repo_enabled and include_general),
        "entries": selected,
        "by_scope": by_scope,
        "conflicts": conflicts,
        "used_ids": [str(e["id"]) for e in selected],
    }
