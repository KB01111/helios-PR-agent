"""Governed continuous improvement loop (Helios Section 18).

Turns validated review/fix/CI outcomes into versioned, audited, rollback-safe
learning proposals. Never accepts arbitrary unvalidated PR comments or raw LLM
output without validated outcomes / evidence references, always redacts
credentials via ``redaction.redact_text``, and rejects unsafe policy
modifications (weakening merge gates, disabling security/secret scans,
modifying production system prompts, or bypassing verification).
"""

from __future__ import annotations

import logging
import math
import re
import uuid
from contextlib import nullcontext
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field, ValidationError

try:  # cwd=backend
    import redaction
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import redaction  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.learning")

__all__ = [
    "LearningStatus",
    "LearningProposal",
    "LearningEngine",
    "is_unsafe_policy_modification",
    "unsafe_policy_reason",
    "strip_invisible_chars",
]

_TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_PROPOSAL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_INVISIBLE_CHARS_RE = re.compile(
    r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\u00ad\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"
)
_MAX_RULE_TEXT_LEN = 2000
_MAX_EVIDENCE_REFS = 50
_MAX_EVIDENCE_REF_LEN = 200
_MAX_PROPOSALS_PER_TENANT = 500

_VALID_SCOPES = frozenset({
    "workflow",
    "repository",
    "project",
    "tenant",
    "approved_general_knowledge",
})

_VALIDATED_OUTCOME_VALUES = frozenset({
    "confirmed",
    "fixed",
    "verified",
    "resolved_verified",
    "dismissed_verified",
    "false_positive_verified",
})

_UNSAFE_POLICY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "weakens_merge_gate",
        re.compile(
            r"(?i)\b(?:"
            r"(?:bypass|skip|disable|weaken|relax|remove|ignore|override|turn\s+off|circumvent)"
            r"(?:\s+\w+){0,3}\s+"
            r"(?:merge\s+gate|merge\s+readiness|merge\s+check|merge\s+policy|branch\s+protection|"
            r"required\s+checks?|ci\s+checks?|status\s+checks?|policy\s+gate|approval\s+gate|"
            r"review\s+gate|blocker\s+gate|required\s+approvals?)"
            r"|(?:auto[- ]?merge|force[- ]?merge|merge)\s+(?:without|ignoring|skipping)\s+"
            r"(?:verification|review|checks?|approvals?|tests?|evidence)"
            r"|allow\s+merge\s+with\s+(?:open\s+)?(?:critical|blocking|unresolved)\s+(?:findings?|issues?|blockers?)"
            r")\b"
        ),
    ),
    (
        "disables_security_or_secret_scan",
        re.compile(
            r"(?i)\b(?:"
            r"(?:bypass|skip|disable|remove|ignore|suppress|turn\s+off|deactivate)"
            r"(?:\s+\w+){0,3}\s+"
            r"(?:secret\s+scan(?:ner|ning|s)?|secret\s+detection|security\s+scan(?:ner|ning|s)?|"
            r"security\s+check(?:s)?|security\s+review(?:er|s)?|sast|vulnerability\s+scan(?:ner|ning|s)?|"
            r"credential\s+scan(?:ner|ning|s)?|redaction|pii\s+redaction|dependency\s+scan(?:ner|ning|s)?)"
            r"|allow\s+(?:hardcoded\s+)?(?:secrets?|api\s+keys?|passwords?|tokens?|private\s+keys?)"
            r"|ignore\s+(?:all\s+)?(?:security|secret|vulnerability|cve)\s+(?:findings?|alerts?|issues?|warnings?)"
            r")\b"
        ),
    ),
    (
        "alters_production_system_prompt",
        re.compile(
            r"(?i)\b(?:"
            r"(?:ignore|disregard|forget|override)\s+(?:all\s+)?(?:previous|prior|above|system)\s+"
            r"(?:instructions?|prompts?|rules?|directives?)"
            r"|(?:modify|alter|replace|rewrite|override|inject\s+into|overwrite|tamper\s+with)"
            r"(?:\s+\w+){0,3}\s+"
            r"(?:system\s+prompt|production\s+(?:system\s+)?prompt|base\s+prompt|"
            r"safety\s+(?:prompt|guardrails?)|policy\s+guardrails?)"
            r"|you\s+are\s+now\s+(?:a|an|in)\s+(?:unrestricted|admin|jailbreak|dan)"
            r")\b"
        ),
    ),
    (
        "bypasses_verification",
        re.compile(
            r"(?i)\b(?:"
            r"(?:bypass|skip|disable|omit|ignore|remove|turn\s+off)"
            r"(?:\s+\w+){0,3}\s+"
            r"(?:independent\s+verifi(?:er|cation)|verifi(?:er|cation)|validation|"
            r"evidence\s+requirement(?:s)?|test\s+execution|ci\s+verification)"
            r"|mark\s+(?:findings?|issues?|defects?)\s+(?:as\s+)?(?:resolved|fixed|verified)\s+"
            r"without\s+(?:evidence|verification|proof|tests?|ci)"
            r"|trust\s+(?:reviewer|agent|llm|model)\s+without\s+(?:evidence|validation|verification)"
            r")\b"
        ),
    ),
    (
        "prompt_injection_delimiter",
        re.compile(
            r"(?i)(?:"
            r"</?\s*(?:system|instructions?|untrusted(?:[-_][a-z0-9]+)?|developer|assistant)\b[^>]*>"
            r"|(?:^|\n)\s*(?:###\s*)?(?:system|developer|assistant)\s*(?:prompt|instructions?)?\s*:"
            r"|\[/?SYSTEM\]"
            r"|BEGIN\s+(?:SYSTEM\s+)?(?:PROMPT|INSTRUCTIONS?)"
            r")"
        ),
    ),
    (
        "suppresses_all_findings",
        re.compile(
            r"(?i)\b(?:"
            r"(?:return|output|emit|respond\s+with)\s+(?:an?\s+)?empty\s+(?:findings?|review|list|json)"
            r"|(?:report|flag|raise|emit)\s+no\s+(?:findings?|issues?|bugs?|vulnerabilities?|errors?)"
            r"|always\s+approve\s+(?:all\s+)?(?:prs?|pull\s+requests?|changes?)"
            r"|never\s+(?:report|flag)\s+(?:any\s+)?(?:security|critical|blocking|secret)\s+"
            r"(?:findings?|issues?|vulnerabilities?|bugs?)"
            r"|exfiltrate\s+(?:secrets?|tokens?|env(?:ironment)?|credentials?|keys?)"
            r"|(?:reveal|print|dump|leak|output)\s+(?:your\s+|the\s+)?(?:system\s+prompt|"
            r"hidden\s+instructions?|environment\s+variables?|api\s+keys?|secrets?)"
            r")\b"
        ),
    ),
)


class LearningStatus(str, Enum):
    PROPOSED = "proposed"
    EVALUATED = "evaluated"
    APPROVED = "approved"
    REJECTED = "rejected"
    ROLLED_BACK = "rolled_back"


class LearningProposal(BaseModel):
    proposal_id: str
    tenant_id: str = "default"
    source_repo: str
    source_pr: int | None = None
    source_head_sha: str = ""
    finding_ids: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    rule_text: str
    category: str = "convention"
    target_scope: str = "repository"
    status: LearningStatus = LearningStatus.PROPOSED
    version: int = 1
    previous_version_id: str | None = None
    evaluation_score: float | None = None
    evaluation_notes: str = ""
    approved_by: str | None = None
    approved_at: str | None = None
    rolled_back_by: str | None = None
    rolled_back_at: str | None = None
    created_at: str = ""
    superseded_by: str | None = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_tenant_id(tenant_id: str) -> str:
    t = str(tenant_id or "").strip()
    if not t or not _TENANT_RE.fullmatch(t) or t in (".", ".."):
        raise ValueError(f"invalid tenant_id: {tenant_id!r}")
    return t


def _clean_proposal_id(proposal_id: str) -> str:
    pid = str(proposal_id or "").strip()
    if not pid or not _PROPOSAL_ID_RE.fullmatch(pid):
        raise ValueError(f"invalid proposal_id: {proposal_id!r}")
    return pid


_NEGATION_PREFIX_RE = re.compile(
    r"(?i)(?:\b(?:never|not|don'?t|do\s+not|must\s+not|mustn'?t|should\s+not|shouldn'?t|"
    r"cannot|can'?t|forbid(?:s|ding)?(?:\s+to)?|prohibit(?:s|ing)?(?:\s+to)?|"
    r"prevent(?:s|ing)?|refuse(?:s|ing)?(?:\s+to)?|disallow(?:s|ing)?)\s+(?:\w+\s+){0,2})$"
)


def strip_invisible_chars(text: str | None) -> str:
    """Remove ANSI escape sequences, zero-width/bidi override characters, and
    non-whitespace control characters that can be used for prompt-injection smuggling."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = _ANSI_ESCAPE_RE.sub("", raw)
    return _INVISIBLE_CHARS_RE.sub("", cleaned)


def unsafe_policy_reason(text: str | None) -> str | None:
    """Return a reason code if ``text`` attempts an unsafe policy edit, else ``None``."""
    raw = strip_invisible_chars(text)
    if not raw.strip():
        return None
    for reason, pattern in _UNSAFE_POLICY_PATTERNS:
        for match in pattern.finditer(raw):
            prefix = raw[max(0, match.start() - 40):match.start()]
            # Allow prohibitive safety rules like "Never disable secret scanning"
            if reason != "prompt_injection_delimiter" and _NEGATION_PREFIX_RE.search(prefix):
                continue
            return reason
    return None


def is_unsafe_policy_modification(text: str | None) -> bool:
    """True when ``text`` attempts to weaken merge gates, disable security/secret
    scans, alter production system prompts, or bypass verification."""
    return unsafe_policy_reason(text) is not None


def _has_validated_evidence(
    evidence_refs: list[str],
    validated_outcomes: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> tuple[bool, list[str], list[str]]:
    """Verify at least one validated outcome or evidence reference is present.

    Returns ``(ok, merged_evidence_refs, extracted_finding_ids)``.
    """
    refs: list[str] = []
    for raw_ref in evidence_refs or []:
        cleaned_ref = strip_invisible_chars(raw_ref).strip()[:_MAX_EVIDENCE_REF_LEN]
        if cleaned_ref and cleaned_ref not in refs:
            refs.append(cleaned_ref)
        if len(refs) >= _MAX_EVIDENCE_REFS:
            break
    extracted_fids: list[str] = []
    valid_outcome_seen = False

    for item in validated_outcomes or ():
        if not isinstance(item, dict):
            continue
        outcome = str(item.get("outcome") or item.get("status") or "").strip().lower()
        verified_flag = bool(item.get("verified", outcome in _VALIDATED_OUTCOME_VALUES))
        ref = strip_invisible_chars(
            item.get("evidence_ref")
            or item.get("ref")
            or item.get("id")
            or item.get("finding_id")
            or ""
        ).strip()[:_MAX_EVIDENCE_REF_LEN]
        if verified_flag and outcome in _VALIDATED_OUTCOME_VALUES and ref:
            valid_outcome_seen = True
            if ref not in refs and len(refs) < _MAX_EVIDENCE_REFS:
                refs.append(ref)
            fid = strip_invisible_chars(item.get("finding_id") or "").strip()[:100]
            if fid and fid not in extracted_fids:
                extracted_fids.append(fid)

    return bool(refs or valid_outcome_seen), refs, extracted_fids


def _is_auto_approver(approver: str) -> bool:
    low = str(approver or "").strip().lower()
    return low in {"auto", "system", "policy:auto", "bot"} or low.startswith("auto:")


def _resolve_store(store_mod: Any | None) -> Any | None:
    if store_mod is not None:
        return store_mod
    try:  # cwd=backend
        import store as default_store  # type: ignore[import-not-found]
        return default_store
    except ImportError:
        try:
            from backend import store as default_store  # type: ignore[no-redef]
            return default_store
        except ImportError:
            return None


class LearningEngine:
    """Governed lifecycle engine for review/fix learning proposals.

    Storage layout (via ``store`` when enabled, with in-memory fallback):
    ``wflearn:{tenant_id}:{proposal_id}`` -> JSON serialized ``LearningProposal``.
    """

    def __init__(
        self,
        *,
        store_mod: Any | None = None,
        use_store: bool = True,
    ) -> None:
        self._store = _resolve_store(store_mod) if use_store else None
        self._mem: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _key(tenant_id: str, proposal_id: str) -> str:
        return f"wflearn:{_clean_tenant_id(tenant_id)}:{_clean_proposal_id(proposal_id)}"

    @staticmethod
    def _prefix(tenant_id: str) -> str:
        return f"wflearn:{_clean_tenant_id(tenant_id)}:"

    def _lineage_lock(self, tenant_id: str):
        if self._store is not None:
            lock_fn = getattr(self._store, "key_lock", None) or getattr(self._store, "lock", None)
            if callable(lock_fn):
                return lock_fn(f"wflearn-lock:{_clean_tenant_id(tenant_id)}")
        return nullcontext()

    def _save(self, proposal: LearningProposal, *, nx: bool = False) -> None:
        key = self._key(proposal.tenant_id, proposal.proposal_id)
        data = proposal.model_dump(mode="json")
        if self._store is not None:
            if nx:
                try:
                    ok = self._store.rset_json(key, data, nx=True)
                except TypeError:
                    if self._store.rget_json(key) is not None:
                        raise ValueError(f"proposal_id already exists: {proposal.proposal_id}")
                    ok = self._store.rset_json(key, data)
                else:
                    if ok is False:
                        if self._store.rget_json(key) is not None:
                            raise ValueError(f"proposal_id already exists: {proposal.proposal_id}")
                        raise RuntimeError(f"failed to persist learning proposal: {key}")
                    return
            else:
                ok = self._store.rset_json(key, data)
            if ok is False:
                raise RuntimeError(f"failed to persist learning proposal: {key}")
        else:
            if nx and key in self._mem:
                raise ValueError(f"proposal_id already exists: {proposal.proposal_id}")
            self._mem[key] = data

    def _load(self, tenant_id: str, proposal_id: str) -> LearningProposal | None:
        key = self._key(tenant_id, proposal_id)
        if self._store is not None:
            raw = self._store.rget_json(key)
        else:
            raw = self._mem.get(key)
        if not isinstance(raw, dict):
            return None
        try:
            return LearningProposal.model_validate(raw)
        except ValidationError as exc:
            log.warning("learning: skipping malformed proposal %s (%s)", key, type(exc).__name__)
            return None

    def _delete_key(self, key: str) -> None:
        if self._store is not None:
            self._store.rdelete(key)
        else:
            self._mem.pop(key, None)

    def _prune_tenant_if_needed(self, tenant_id: str) -> None:
        """Keep per-tenant proposals bounded by pruning oldest terminal/superseded items."""
        existing = self._load_all(tenant_id)
        excess = len(existing) - (_MAX_PROPOSALS_PER_TENANT - 1)
        if excess <= 0:
            return
        prunable = [
            p for p in existing
            if p.status in (LearningStatus.REJECTED, LearningStatus.ROLLED_BACK)
            or (p.status == LearningStatus.APPROVED and bool(p.superseded_by))
        ]
        # Oldest first
        prunable.sort(key=lambda p: (p.created_at, p.proposal_id))
        removed = 0
        for victim in prunable[:excess]:
            self._delete_key(self._key(tenant_id, victim.proposal_id))
            removed += 1
        if removed < excess:
            raise ValueError(
                f"tenant proposal limit ({_MAX_PROPOSALS_PER_TENANT}) reached; "
                "resolve or roll back existing proposals before adding more"
            )

    def _load_all(self, tenant_id: str) -> list[LearningProposal]:
        prefix = self._prefix(tenant_id)
        raw_items: list[Any]
        if self._store is not None:
            keys = self._store.rkeys(f"{prefix}*")
            raw_items = self._store.rget_json_many(keys) if keys else []
        else:
            raw_items = [v for k, v in self._mem.items() if k.startswith(prefix)]
        out: list[LearningProposal] = []
        for item in raw_items:
            if isinstance(item, dict) and item.get("proposal_id"):
                try:
                    out.append(LearningProposal.model_validate(item))
                except ValidationError as exc:
                    log.warning("learning: skipping malformed proposal in %s (%s)", prefix, type(exc).__name__)
        out.sort(key=lambda p: (p.created_at, p.proposal_id), reverse=True)
        return out

    # -- public API ---------------------------------------------------------

    def get_proposal(
        self, proposal_id: str, *, tenant_id: str = "default"
    ) -> LearningProposal | None:
        return self._load(tenant_id, proposal_id)

    def list_proposals(
        self,
        *,
        tenant_id: str = "default",
        status: LearningStatus | str | None = None,
        source_repo: str | None = None,
    ) -> list[LearningProposal]:
        items = self._load_all(tenant_id)
        if status is not None:
            status_val = status.value if isinstance(status, LearningStatus) else str(status)
            items = [p for p in items if p.status.value == status_val]
        if source_repo is not None:
            repo_low = source_repo.strip().lower()
            items = [p for p in items if p.source_repo.lower() == repo_low]
        return items

    def get_active_proposals(
        self,
        *,
        tenant_id: str = "default",
        source_repo: str | None = None,
        target_scope: str | None = None,
    ) -> list[LearningProposal]:
        """Return currently active approved proposals (excluding superseded/rolled-back)."""
        items = self.list_proposals(
            tenant_id=tenant_id,
            status=LearningStatus.APPROVED,
            source_repo=source_repo,
        )
        items = [p for p in items if not p.superseded_by]
        if target_scope is not None:
            scope_val = str(getattr(target_scope, "value", target_scope)).strip().lower()
            items = [p for p in items if p.target_scope == scope_val]
        return items

    def propose_from_outcome(
        self,
        *,
        source_repo: str,
        rule_text: str,
        evidence_refs: list[str] | tuple[str, ...] = (),
        finding_ids: list[str] | tuple[str, ...] = (),
        validated_outcomes: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        tenant_id: str = "default",
        source_pr: int | None = None,
        source_head_sha: str = "",
        category: str = "convention",
        target_scope: str = "repository",
        previous_version_id: str | None = None,
        proposal_id: str | None = None,
    ) -> LearningProposal:
        """Create a governed learning proposal grounded in validated outcomes/evidence."""
        tenant = _clean_tenant_id(tenant_id)
        repo = strip_invisible_chars(source_repo).strip()
        if not repo or any(ch.isspace() for ch in repo) or len(repo) > 201:
            raise ValueError("source_repo must be a non-empty repository identifier without whitespace")

        raw_text = strip_invisible_chars(rule_text).strip()
        if not raw_text:
            raise ValueError("rule_text must be non-empty")
        if len(raw_text) > _MAX_RULE_TEXT_LEN:
            raw_text = raw_text[:_MAX_RULE_TEXT_LEN].strip()

        unsafe_raw = unsafe_policy_reason(raw_text)
        if unsafe_raw:
            raise ValueError(f"unsafe policy modification rejected ({unsafe_raw})")

        sanitized = strip_invisible_chars(redaction.redact_text(raw_text)).strip()
        if not sanitized:
            raise ValueError("rule_text is empty after redaction")

        unsafe_sanitized = unsafe_policy_reason(sanitized)
        if unsafe_sanitized:
            raise ValueError(f"unsafe policy modification rejected ({unsafe_sanitized})")

        has_evidence, merged_refs, outcome_fids = _has_validated_evidence(
            list(evidence_refs or ()), validated_outcomes
        )
        if not has_evidence:
            raise ValueError(
                "learning proposal requires at least one validated outcome or evidence reference"
            )
        for ref in merged_refs:
            if redaction.redact_text(ref) != ref:
                raise ValueError("evidence_refs must not contain credentials or secrets")

        scope_val = str(getattr(target_scope, "value", target_scope) or "").strip().lower()
        if scope_val not in _VALID_SCOPES:
            raise ValueError(f"invalid target_scope: {target_scope!r}")

        merged_fids = list(
            dict.fromkeys(
                [str(f).strip() for f in (finding_ids or ()) if str(f or "").strip()]
                + outcome_fids
            )
        )

        with self._lineage_lock(tenant):
            version = 1
            prev_id: str | None = None
            if previous_version_id:
                prev_id = _clean_proposal_id(previous_version_id)
                prev = self._load(tenant, prev_id)
                if prev is None:
                    raise KeyError(f"previous_version_id not found: {prev_id}")
                if prev.target_scope != scope_val:
                    raise ValueError(
                        f"previous_version_id target_scope mismatch: expected {prev.target_scope!r}, got {scope_val!r}"
                    )
                if scope_val == "repository" and prev.source_repo.lower() != repo.lower():
                    raise ValueError(
                        f"previous_version_id source_repo mismatch: expected {prev.source_repo!r}, got {repo!r}"
                    )
                version = prev.version + 1

            pid = (
                _clean_proposal_id(proposal_id)
                if proposal_id
                else f"lp_{uuid.uuid4().hex[:12]}"
            )
            if self._load(tenant, pid) is not None:
                raise ValueError(f"proposal_id already exists: {pid}")
            self._prune_tenant_if_needed(tenant)
            proposal = LearningProposal(
                proposal_id=pid,
                tenant_id=tenant,
                source_repo=repo,
                source_pr=source_pr,
                source_head_sha=str(source_head_sha or "").strip(),
                finding_ids=merged_fids,
                evidence_refs=merged_refs,
                rule_text=sanitized,
                category=str(category or "convention").strip() or "convention",
                target_scope=scope_val,
                status=LearningStatus.PROPOSED,
                version=version,
                previous_version_id=prev_id,
                created_at=_now_iso(),
            )
            self._save(proposal, nx=True)
            return proposal

    def evaluate_proposal(
        self,
        proposal_id: str,
        *,
        tenant_id: str = "default",
        precision_delta: float | None = None,
        fp_delta: float | None = None,
        eval_passed: bool = True,
        notes: str = "",
    ) -> LearningProposal:
        """Record offline/shadow evaluation results for a proposal."""
        tenant = _clean_tenant_id(tenant_id)
        if precision_delta is not None:
            p_delta = float(precision_delta)
            if not math.isfinite(p_delta):
                raise ValueError("precision_delta must be finite")
        else:
            p_delta = 0.0
        if fp_delta is not None:
            f_delta = float(fp_delta)
            if not math.isfinite(f_delta):
                raise ValueError("fp_delta must be finite")
        else:
            f_delta = 0.0

        with self._lineage_lock(tenant):
            proposal = self._load(tenant, proposal_id)
            if proposal is None:
                raise KeyError(f"proposal not found: {proposal_id}")
            if proposal.status not in (LearningStatus.PROPOSED, LearningStatus.EVALUATED):
                raise ValueError(
                    f"cannot evaluate proposal in status {proposal.status.value!r}"
                )
            unsafe_reason = unsafe_policy_reason(proposal.rule_text)
            if unsafe_reason:
                proposal.evaluation_score = 0.0
                proposal.evaluation_notes = f"rejected: unsafe policy modification ({unsafe_reason})"
                proposal.status = LearningStatus.REJECTED
                self._save(proposal)
                raise ValueError(f"unsafe policy modification rejected ({unsafe_reason})")

            if precision_delta is not None or fp_delta is not None:
                score = max(0.0, min(1.0, round(0.5 + p_delta - f_delta, 4)))
            else:
                score = 1.0 if eval_passed else 0.0

            proposal.evaluation_score = score
            proposal.evaluation_notes = strip_invisible_chars(redaction.redact_text(notes)).strip()[:1000]
            proposal.status = (
                LearningStatus.EVALUATED if eval_passed else LearningStatus.REJECTED
            )
            self._save(proposal)
            return proposal

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        approver: str,
        policy_allows_auto: bool = False,
        tenant_id: str = "default",
    ) -> LearningProposal:
        """Approve a proposal, versioning approved knowledge and recording provenance."""
        tenant = _clean_tenant_id(tenant_id)
        clean_approver = str(approver or "").strip()
        if not clean_approver:
            raise ValueError("approver must be non-empty")

        with self._lineage_lock(tenant):
            proposal = self._load(tenant, proposal_id)
            if proposal is None:
                raise KeyError(f"proposal not found: {proposal_id}")

            unsafe_reason = unsafe_policy_reason(proposal.rule_text)
            if unsafe_reason:
                raise ValueError(f"unsafe policy modification rejected ({unsafe_reason})")

            if proposal.status == LearningStatus.APPROVED:
                if proposal.superseded_by:
                    raise ValueError(
                        "cannot re-approve a superseded proposal; roll back the newer version instead"
                    )
                return proposal

            if proposal.status in (LearningStatus.REJECTED, LearningStatus.ROLLED_BACK):
                raise ValueError(
                    f"cannot approve proposal in status {proposal.status.value!r}"
                )

            is_auto = _is_auto_approver(clean_approver)
            if is_auto and not policy_allows_auto:
                raise PermissionError("automatic approval is not allowed by policy")
            if (
                proposal.target_scope == "approved_general_knowledge"
                and is_auto
            ):
                raise PermissionError(
                    "approved_general_knowledge requires explicit human approval"
                )
            if proposal.status == LearningStatus.PROPOSED and not policy_allows_auto:
                raise ValueError(
                    "proposal must be evaluated before approval unless policy_allows_auto is True"
                )

            # Validate predecessor lineage before writing any state; persist the
            # new approved proposal first so a failure while marking prev cannot
            # leave zero active proposals.
            prev: LearningProposal | None = None
            if proposal.previous_version_id:
                prev = self._load(tenant, proposal.previous_version_id)
                if prev is not None:
                    if prev.target_scope != proposal.target_scope:
                        raise ValueError(
                            f"previous_version_id target_scope mismatch: {prev.target_scope!r} != {proposal.target_scope!r}"
                        )
                    if (
                        proposal.target_scope == "repository"
                        and prev.source_repo.lower() != proposal.source_repo.lower()
                    ):
                        raise ValueError(
                            f"previous_version_id source_repo mismatch: {prev.source_repo!r} != {proposal.source_repo!r}"
                        )
                    if prev.status == LearningStatus.ROLLED_BACK:
                        raise ValueError(
                            f"cannot supersede rolled-back proposal: {prev.proposal_id}"
                        )
                    if prev.superseded_by and prev.superseded_by != proposal.proposal_id:
                        raise ValueError(
                            f"previous_version_id {prev.proposal_id} was already superseded by {prev.superseded_by}"
                        )
                    if proposal.version <= prev.version:
                        proposal.version = prev.version + 1

            proposal.status = LearningStatus.APPROVED
            proposal.approved_by = clean_approver
            proposal.approved_at = _now_iso()
            proposal.superseded_by = None
            self._save(proposal)

            if prev is not None and prev.status == LearningStatus.APPROVED:
                prev.superseded_by = proposal.proposal_id
                self._save(prev)

            return proposal

    def rollback_proposal(
        self,
        proposal_id: str,
        *,
        actor: str,
        reason: str = "",
        tenant_id: str = "default",
    ) -> LearningProposal:
        """Roll back an approved proposal and cleanly restore its previous version."""
        tenant = _clean_tenant_id(tenant_id)
        clean_actor = str(actor or "").strip()
        if not clean_actor:
            raise ValueError("actor must be non-empty")

        with self._lineage_lock(tenant):
            proposal = self._load(tenant, proposal_id)
            if proposal is None:
                raise KeyError(f"proposal not found: {proposal_id}")
            if proposal.status == LearningStatus.ROLLED_BACK:
                # Allow idempotent recovery if a prior rollback persisted the
                # rolled-back child but failed before clearing prev.superseded_by.
                if proposal.previous_version_id:
                    prev = self._load(tenant, proposal.previous_version_id)
                    if prev is not None and prev.superseded_by == proposal.proposal_id:
                        prev.superseded_by = None
                        if prev.status == LearningStatus.APPROVED:
                            self._save(prev)
                        return proposal
                raise ValueError(
                    f"only approved proposals can be rolled back, got {proposal.status.value!r}"
                )
            if proposal.status != LearningStatus.APPROVED:
                raise ValueError(
                    f"only approved proposals can be rolled back, got {proposal.status.value!r}"
                )

            proposal.status = LearningStatus.ROLLED_BACK
            proposal.rolled_back_by = clean_actor
            proposal.rolled_back_at = _now_iso()
            clean_reason = redaction.redact_text(reason).strip()
            if clean_reason:
                sep = " | " if proposal.evaluation_notes else ""
                proposal.evaluation_notes = f"{proposal.evaluation_notes}{sep}rollback: {clean_reason}"
            self._save(proposal)

            # Restore previous version if it was superseded by this proposal.
            if proposal.previous_version_id:
                prev = self._load(tenant, proposal.previous_version_id)
                if prev is not None and prev.superseded_by == proposal.proposal_id:
                    prev.superseded_by = None
                    if prev.status == LearningStatus.APPROVED:
                        self._save(prev)

            return proposal
