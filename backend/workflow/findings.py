"""Unified findings: confidence normalisation, dedupe and resolution gates.

Pure/additive -- nothing here is wired into the review pipeline.
"""
from __future__ import annotations

import hashlib
import math
import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

try:  # backend/ on sys.path (test layout)
    import datamodel as dm
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import datamodel as dm  # type: ignore

__all__ = [
    "Evidence",
    "EvidenceKind",
    "ValidationState",
    "RemediationState",
    "normalize_confidence",
    "confidence_for_finding_model",
    "root_cause_key",
    "UnifiedFinding",
    "unify",
    "can_mark_resolved",
    "transition_remediation",
    "SEVERITY_ORDER",
]

class EvidenceKind(StrEnum):
    LLM = "llm"
    TOOL = "tool"
    EXTERNAL_REVIEW = "external_review"
    CHECK = "check"
    TEST_RUN = "test_run"
    PERF = "perf"
    HUMAN = "human"
    SCANNER = "scanner"
    # Canonical Helios validator evidence kinds
    STATIC_ANALYSIS = "static_analysis"
    EXECUTION = "execution"
    CI = "ci"
    TEST = "test"
    LLM_REVIEW = "llm_review"


class Evidence(BaseModel):
    model_config = ConfigDict(extra="allow")

    evidence_id: str
    kind: EvidenceKind
    source: str
    head_sha: str
    file: str | None = None
    summary: str = ""
    url: str | None = None
    confidence: float | None = None
    external_id: str | None = None


class ValidationState(StrEnum):
    UNVERIFIED = "UNVERIFIED"
    CORROBORATED = "CORROBORATED"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    FALSE_POSITIVE = "FALSE_POSITIVE"
    NEEDS_EXECUTION = "NEEDS_EXECUTION"
    NEEDS_HUMAN_REVIEW = "NEEDS_HUMAN_REVIEW"
    UNCERTAIN = "UNCERTAIN"
    DUPLICATE = "DUPLICATE"
    STALE = "STALE"


class RemediationState(StrEnum):
    OPEN = "OPEN"
    FIX_PLANNED = "FIX_PLANNED"
    PATCH_APPLIED = "PATCH_APPLIED"
    LOCAL_VERIFIED = "LOCAL_VERIFIED"
    PUSHED = "PUSHED"
    CI_VERIFIED = "CI_VERIFIED"
    INDEPENDENTLY_VERIFIED = "INDEPENDENTLY_VERIFIED"
    RESOLVED = "RESOLVED"


# Lower is more severe (mirrors pipeline.py _SEVERITY_ORDER style plus aliases).
SEVERITY_ORDER: dict[str, int] = {
    "critical": 0, "blocker": 0, "highest": 0,
    "major": 1, "high": 1,
    "minor": 2, "medium": 2, "normal": 2,
    "nit": 3, "low": 3, "info": 3, "trivial": 3,
}

_POSITIVE_VERDICTS = {"confirmed", "valid", "true", "accept", "accepted", "real", "yes"}
_NEGATIVE_VERDICTS = {"rejected", "invalid", "false", "dismiss", "dismissed",
                      "not_a_bug", "false_positive", "no", "refuted"}


def _severity_index(severity: Any) -> int:
    return SEVERITY_ORDER.get(str(severity or "").strip().lower(), 9)


def _safe_line(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Confidence
# ---------------------------------------------------------------------------


def normalize_confidence(v: Any, *, source: str = "llm") -> float | None:
    """Normalise a confidence value to 0..1, or ``None`` when unknown.

    None / bool / non-numeric / non-finite => ``None`` (unknown -- NEVER a
    fabricated 0.75-style default). Finite numerics are clamped to 0..1.
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except (ValueError, AttributeError):
            return None
    if isinstance(v, int) and not isinstance(v, bool):
        # Clamp huge ints without float() (float(10**309) raises OverflowError).
        if v > 1:
            return 1.0
        if v < 0:
            return 0.0
        return float(v)
    if not isinstance(v, (int, float)):
        return None
    f = float(v)
    if not math.isfinite(f):
        return None
    return min(1.0, max(0.0, f))


def confidence_for_finding_model(v: Any) -> float:
    """Confidence for the non-nullable ``dm.Finding.confidence`` field.

    ``None`` (or any unusable value) maps to the 0.5 sentinel. This is a
    storage sentinel only -- callers must flag "unknown" separately; it is
    NOT a real confidence estimate.
    """
    n = normalize_confidence(v)
    return 0.5 if n is None else n


# ---------------------------------------------------------------------------
# Root-cause identity
# ---------------------------------------------------------------------------


def _get(obj: Any, *names: str) -> Any:
    for name in names:
        if isinstance(obj, dict):
            if obj.get(name) is not None:
                return obj.get(name)
        elif hasattr(obj, name):
            val = getattr(obj, name)
            if val is not None:
                return val
    return None


def _title_stem(title: Any) -> str:
    words = re.findall(r"[a-z0-9]+", str(title or "").lower())
    return " ".join(words[:8])


def root_cause_key(finding_like: Any) -> str:
    """Stable key for "the same underlying defect".

    Reuses ``dm.finding_fingerprint(file, span, category, title)`` when those
    fields are present; otherwise sha256 over normalised
    file+symbol+category(+title stem/line). Different category/title on the
    same line therefore yields a different key (never merged).
    """
    file = str(_get(finding_like, "file", "path") or "")
    category = str(_get(finding_like, "category") or "")
    title = str(_get(finding_like, "title") or "")
    span = _get(finding_like, "code_span", "span", "snippet", "code")
    symbol = str(_get(finding_like, "symbol", "affected_symbol") or "")
    start = _get(finding_like, "start_line", "line")
    end = _get(finding_like, "end_line") or start

    if file and category and title and span:
        return dm.finding_fingerprint(file, str(span), category, title)
    fingerprint = _get(finding_like, "fingerprint", "root_cause_key")
    if fingerprint:
        return str(fingerprint)
    stem = _title_stem(title)
    # Include line(s) whenever present: spanless findings with the same
    # title/file/category at different lines are different defects.
    line_part = f"{start}-{end}" if start is not None else ""
    basis = "\x1f".join((file.strip(), symbol.strip(), category.strip(), stem, line_part))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Unified findings
# ---------------------------------------------------------------------------


class UnifiedFinding(BaseModel):
    root_cause_key: str
    fingerprint: str = ""
    title: str = ""
    file: str = ""
    category: str = ""
    severity: str = ""
    confidence: float | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    validation_state: ValidationState = ValidationState.UNVERIFIED
    remediation_state: RemediationState = RemediationState.OPEN
    conflict: bool = False
    finding: dict = Field(default_factory=dict)
    start_line: int | None = None
    stale_evidence_ids: list[str] = Field(default_factory=list)


_EVIDENCE_KINDS = {k.value for k in EvidenceKind}


def _to_dict(item: Any) -> dict:
    if isinstance(item, dict):
        return dict(item)
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    if hasattr(item, "__dict__"):
        return dict(vars(item))
    return {"value": item}


def _verdicts_of(d: dict) -> set[str]:
    out: set[str] = set()
    verdict = d.get("verdict")
    if verdict is not None:
        out.add(str(verdict).strip().lower())
    vs = d.get("validation_state")
    if vs is not None:
        out.add(str(getattr(vs, "value", vs)).strip().lower())
    for key in ("confirmed", "is_valid", "accepted"):
        if d.get(key) is True:
            out.add("confirmed")
        elif d.get(key) is False:
            out.add("rejected")
    return {v for v in out if v}


def _match_evidence(ev: Evidence, key: str, file: str) -> bool:
    return _evidence_match_strength(ev, key, file) is not None


def _evidence_match_strength(ev: Evidence, key: str, file: str) -> str | None:
    """``"exact"`` when evidence carries this finding's fingerprint/root key,
    ``"file"`` for a same-file-only (weak) match, else None. Only exact
    matches may confirm a finding; same-file evidence merely corroborates."""
    for attr in ("fingerprint", "finding_fingerprint", "root_cause_key"):
        val = getattr(ev, attr, None)
        if val is not None:
            return "exact" if str(val) == key else None
    if ev.file is not None:
        return "file" if ev.file == file else None
    return None


_POSITIVE_OUTCOMES = {
    "passed", "pass", "success", "succeeded", "ok",
    "confirmed", "reproduced", "detected",
}
_LEGACY_ABSENT_OUTCOME_KINDS = frozenset({"check", "test_run"})


def _evidence_confirms(ev: Evidence) -> bool:
    """Supporting-outcome gate for confirmation.

    A check/test_run whose ``outcome`` is present but not a positive pass
    (not_executed/not_run/skipped/unknown/failed/...) corroborates at
    most; it never confirms. Absent outcome keeps legacy behaviour ONLY for
    ``check`` and ``test_run``; newer confirmation kinds (``static_analysis``,
    ``execution``, ``ci``, ``test``) require an explicit supporting outcome.
    """
    outcome = getattr(ev, "outcome", None)
    if outcome is None and isinstance(ev, dict):
        outcome = ev.get("outcome")
    if outcome is None:
        kind = getattr(ev, "kind", None)
        if kind is None and isinstance(ev, dict):
            kind = ev.get("kind")
        return str(getattr(kind, "value", kind) or "").strip().lower() in _LEGACY_ABSENT_OUTCOME_KINDS
    return str(getattr(outcome, "value", outcome)).strip().lower() in _POSITIVE_OUTCOMES


def unify(
    findings: Any,
    evidence: Any = (),
    *,
    head_sha: str | None = None,
) -> list[UnifiedFinding]:
    """Group findings by root cause and merge corroborating evidence.

    Same defect from two agents => ONE UnifiedFinding with all sources and
    evidence preserved. Materially different severity (>1 step) or
    contradictory verdicts => ``conflict`` with UNCERTAIN. >=2 distinct
    evidence kinds (fresh at this head) corroborate; CONFIRMED requires a
    fresh test_run/check evidence. Evidence at a mismatched head is stale:
    preserved in ``stale_evidence_ids`` but excluded from corroboration.
    Sorted severity desc, then file/line (pipeline pattern).
    """
    items = [_to_dict(f) for f in (findings or [])]
    evs: list[Evidence] = []
    for e in evidence or ():
        evs.append(e if isinstance(e, Evidence) else Evidence(**_to_dict(e)))

    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for d in items:
        k = root_cause_key(d)
        if k not in groups:
            groups[k] = []
            order.append(k)
        groups[k].append(d)

    unified: list[UnifiedFinding] = []
    for key in order:
        members = groups[key]
        # Members stamped with a different head than the known head are
        # stale: excluded from representative choice and conflict
        # detection (still kept in the group / sources).
        def _is_stale_member(d: dict) -> bool:
            mh = d.get("head_sha")
            return bool(head_sha) and mh is not None and str(mh) != str(head_sha)

        current_members = [d for d in members if not _is_stale_member(d)]
        eligible = current_members or members
        # Representative: most severe first, then pipeline-style tie-breaks.
        rep = min(
            eligible,
            key=lambda d: (
                _severity_index(d.get("severity")),
                1 if d.get("source") == "tool" else 0,
                d.get("file") or d.get("path") or "",
                _safe_line(d.get("start_line") if d.get("start_line") is not None else d.get("line")) or 0,
            ),
        )
        file = str(rep.get("file") or rep.get("path") or "")

        # Conflict detection (current-head members only, when any exist).
        sev_idx = [_severity_index(d.get("severity")) for d in eligible
                   if str(d.get("severity") or "").strip()]
        severity_conflict = bool(sev_idx) and (max(sev_idx) - min(sev_idx) > 1)
        all_verdicts: set[str] = set()
        for d in eligible:
            all_verdicts |= _verdicts_of(d)
        verdict_conflict = bool(all_verdicts & _POSITIVE_VERDICTS) and bool(
            all_verdicts & _NEGATIVE_VERDICTS
        )
        conflict = severity_conflict or verdict_conflict

        # Sources: distinct, first-seen order.
        sources: list[str] = []
        for d in members:
            s = d.get("source")
            if s and str(s) not in sources:
                sources.append(str(s))

        effective_head = head_sha or rep.get("head_sha") or next(
            (str(d["head_sha"]) for d in members if d.get("head_sha")), None
        )
        head_known = effective_head is not None

        # Dedupe evidence_ids preferring a fresh exact record over a stale
        # record carrying the same id (e.g. re-reported at the new head).
        def _ev_rank(ev: Evidence) -> tuple[int, int]:
            is_fresh = 1 if (head_known and str(ev.head_sha) == str(effective_head)) else 0
            is_exact = 1 if _evidence_match_strength(ev, key, file) == "exact" else 0
            return (is_fresh, is_exact)

        matched_all = [ev for ev in evs if _match_evidence(ev, key, file)]
        best_by_id: dict[str, Evidence] = {}
        for ev in matched_all:
            cur = best_by_id.get(ev.evidence_id)
            if cur is None or _ev_rank(ev) > _ev_rank(cur):
                best_by_id[ev.evidence_id] = ev
        matched = [best_by_id[ev.evidence_id] for ev in matched_all
                   if best_by_id[ev.evidence_id] is ev]
        # Freshness requires a known head that matches: with no known head,
        # matched evidence is corroboration only, never "fresh"/CONFIRMED.
        fresh = [ev for ev in matched
                 if head_known and str(ev.head_sha) == str(effective_head)]
        stale = [ev for ev in matched if ev not in fresh] if head_known else []
        for ev in fresh:
            if ev.source and ev.source not in sources:
                sources.append(str(ev.source))

        corroborating = fresh if head_known else matched
        kinds: set[str] = {str(ev.kind) for ev in corroborating}
        corroborating_members = (
            [
                d for d in members
                if d.get("head_sha") is None or str(d.get("head_sha")) == str(effective_head)
            ]
            if head_known
            else members
        )
        for d in corroborating_members:
            s = str(d.get("source") or "")
            if s in _EVIDENCE_KINDS:
                kinds.add(s)

        fresh_exact = [
            ev for ev in fresh if _evidence_match_strength(ev, key, file) == "exact"
        ]
        if conflict:
            state = ValidationState.UNCERTAIN
        elif any(
            ev.kind in ("test_run", "check", "static_analysis", "execution", "ci", "test")
            and _evidence_confirms(ev)
            for ev in fresh_exact
        ):
            state = ValidationState.CONFIRMED
        elif len(kinds) >= 2:
            state = ValidationState.CORROBORATED
        elif head_known and matched and not fresh:
            state = ValidationState.STALE
        else:
            state = ValidationState.UNVERIFIED

        confidence = normalize_confidence(rep.get("confidence"), source=str(rep.get("source") or "llm"))
        if confidence is None:
            for d in eligible + members:
                confidence = normalize_confidence(d.get("confidence"), source=str(d.get("source") or "llm"))
                if confidence is not None:
                    break

        def _rem_of(d: dict) -> RemediationState | None:
            r = d.get("remediation_state")
            if not r:
                return None
            try:
                return RemediationState(str(getattr(r, "value", r)))
            except ValueError:
                return None

        remediation = _rem_of(rep) or RemediationState.OPEN
        if remediation == RemediationState.RESOLVED:
            # Never restore RESOLVED from member input on its own word: it
            # stands only when the unified state is CONFIRMED and some
            # member was CI/independently verified (can_mark_resolved on
            # that member at this validation state). Otherwise coerce to
            # a prior non-resolved member state, else OPEN.
            verified_member = any(
                _rem_of(d) in (RemediationState.CI_VERIFIED,
                               RemediationState.INDEPENDENTLY_VERIFIED)
                for d in members
            )
            restorable = state == ValidationState.CONFIRMED and verified_member
            if not restorable:
                remediation = next(
                    (r for d in members
                     if (r := _rem_of(d)) is not None and r != RemediationState.RESOLVED),
                    RemediationState.OPEN,
                )

        start_line = _safe_line(rep.get("start_line") if rep.get("start_line") is not None else rep.get("line"))
        unified.append(UnifiedFinding(
            root_cause_key=key,
            fingerprint=str(rep.get("fingerprint") or key),
            title=str(rep.get("title") or ""),
            file=file,
            category=str(rep.get("category") or ""),
            severity=str(rep.get("severity") or ""),
            confidence=confidence,
            evidence_ids=[ev.evidence_id for ev in matched],
            sources=sources,
            validation_state=state,
            remediation_state=remediation,
            conflict=conflict,
            finding=dict(rep),
            start_line=start_line,
            stale_evidence_ids=[ev.evidence_id for ev in stale],
        ))

    unified.sort(key=lambda f: (
        _severity_index(f.severity),
        f.file,
        f.start_line if f.start_line is not None else 0,
        f.root_cause_key,
    ))
    return unified


# ---------------------------------------------------------------------------
# Resolution gate
# ---------------------------------------------------------------------------


def _state_value(s: Any) -> str:
    return str(getattr(s, "value", s))


def can_mark_resolved(f: Any) -> bool:
    """True only for CI/independently verified + CONFIRMED findings."""
    if isinstance(f, dict):
        rem, val = f.get("remediation_state"), f.get("validation_state")
    else:
        rem, val = getattr(f, "remediation_state", None), getattr(f, "validation_state", None)
    return (
        _state_value(rem) in (RemediationState.CI_VERIFIED.value,
                              RemediationState.INDEPENDENTLY_VERIFIED.value)
        and _state_value(val) == ValidationState.CONFIRMED.value
    )


def transition_remediation(f: Any, to: Any):
    """Move ``f`` to remediation state ``to`` (mutates and returns ``f``).

    PATCH_APPLIED/PUSHED findings can never jump straight to RESOLVED here:
    RESOLVED requires ``can_mark_resolved`` (CI_VERIFIED or
    INDEPENDENTLY_VERIFIED remediation plus CONFIRMED validation).
    """
    try:
        target = RemediationState(str(getattr(to, "value", to)))
    except ValueError:
        raise ValueError(f"unknown remediation state: {to!r}") from None
    if target == RemediationState.RESOLVED and not can_mark_resolved(f):
        raise ValueError(
            "cannot mark resolved: requires CI_VERIFIED/INDEPENDENTLY_VERIFIED "
            "remediation and CONFIRMED validation"
        )
    if isinstance(f, dict):
        f["remediation_state"] = target
    else:
        f.remediation_state = target
    return f
