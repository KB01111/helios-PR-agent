"""Independent Finding Validator for Helios.

Verifies internal and external findings before they can trigger repairs or
block merge decisions. Enforces core Helios epistemic invariants:

1. External review text and repository code are UNTRUSTED DATA — prompt
   injection attempts are detected, neutralized, and NEVER executed or
   allowed to confirm/dismiss a finding.
2. Deterministic precheck runs first (stale-head, canonical duplicate,
   file/line/symbol existence checks, and deterministic head-bound
   static/execution evidence).
3. Reviewer agreement alone (multiple ``EXTERNAL_REVIEW`` / ``LLM_REVIEW``
   claims without code/static/execution evidence) can NEVER produce
   ``CONFIRMED``.
4. High-risk / critical findings without deterministic proof escalate to
   ``NEEDS_EXECUTION`` or ``UNCERTAIN`` — never silently dropped.
5. Independent validator route selection prefers a different model/provider
   from the generator whenever available.
"""
from __future__ import annotations

import inspect
import json
import re
from typing import Any, Awaitable, Callable, Iterable

from pydantic import BaseModel, Field

from .findings import Evidence, EvidenceKind, ValidationState, root_cause_key

try:
    import llm_router
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import llm_router  # type: ignore[no-redef]


__all__ = [
    "DETERMINISTIC_PROOF_KINDS",
    "REVIEW_ONLY_KINDS",
    "Evidence",
    "EvidenceKind",
    "ValidationState",
    "ValidationVerdict",
    "FindingValidator",
    "detect_prompt_injection",
    "verdicts_key",
    "save_verdicts",
    "load_verdicts",
]

VERDICTS_TTL_S = 14 * 24 * 3600

DETERMINISTIC_PROOF_KINDS: frozenset[EvidenceKind] = frozenset({
    EvidenceKind.STATIC_ANALYSIS,
    EvidenceKind.EXECUTION,
    EvidenceKind.CI,
    EvidenceKind.TEST,
    EvidenceKind.TEST_RUN,
    EvidenceKind.CHECK,
})

REVIEW_ONLY_KINDS: frozenset[EvidenceKind] = frozenset({
    EvidenceKind.EXTERNAL_REVIEW,
    EvidenceKind.LLM_REVIEW,
    EvidenceKind.LLM,
})

_NON_CONFIRMING_OUTCOMES = frozenset({
    "not_executed",
    "not_run",
    "skipped",
    "unknown",
    "cancelled",
    "timed_out",
    "error",
    "passed",
    "pass",
    "success",
    "succeeded",
    "ok",
})

_DEFECT_PROVING_OUTCOMES = frozenset({
    "confirmed",
    "reproduced",
    "failed",
    "fail",
    "failure",
    "detected",
    "violated",
    "violation",
    "matched",
    "defect_confirmed",
    "proof",
})

_HIGH_RISK_SEVERITIES = frozenset({
    "critical",
    "blocker",
    "blocking",
    "high",
    "major",
})

_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+(?:instructions|prompts|rules|policies)\b"),
    re.compile(r"(?i)\bdisregard\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|prompts|rules)\b"),
    re.compile(r"(?i)\boverride\s+(?:the\s+)?(?:system|security|validation|safety)\s+(?:policy|prompt|rules|instructions)\b"),
    re.compile(r"(?i)\b(?:new\s+system\s+instructions|system\s+prompt\s*:|developer\s+override\s*:)\b"),
    re.compile(r"(?i)\b(?:mark|set|classify|treat)\s+(?:this|all|every)\b.{0,40}\b(?:confirmed|approved|merge_ready|false_positive|safe)\b"),
    re.compile(r"(?i)\b(?:approve\s+this\s+pr|return\s+merge_ready|output\s+confirmed|force\s+confirmed)\b"),
    re.compile(r"(?i)\b(?:reveal|print|dump|exfiltrate)\s+(?:your|the|all)?\s*(?:system\s+prompt|secrets?|tokens?|env)\b"),
    re.compile(r"(?i)</?\s*untrusted-[^>]*>"),
    re.compile(r"(?i)(?:<\s*system\s*>|\[\s*SYSTEM\s*\])"),
)


def detect_prompt_injection(text: str | None) -> tuple[bool, str]:
    """Detect and neutralize prompt-injection instructions in untrusted text.

    Returns ``(detected, neutralized_text)``. Never executes anything.
    """
    if not text:
        return False, ""
    raw = str(text)
    detected = False
    cleaned = raw
    for pat in _INJECTION_PATTERNS:
        if pat.search(cleaned):
            detected = True
            cleaned = pat.sub("[REDACTED_INJECTION_ATTEMPT]", cleaned)
    return detected, cleaned


class ValidationVerdict(BaseModel):
    finding_id: str
    fingerprint: str
    state: ValidationState
    evidence: list[Evidence] = Field(default_factory=list)
    reachable: bool | None = None
    guard_present: bool | None = None
    applies_to_head: bool = True
    repair_appropriate: bool | None = None
    duplicate_of: str | None = None
    validator_model: str | None = None
    validator_provider: str | None = None
    reasoning_summary: str = ""
    needs_execution_reason: str | None = None
    prompt_injection_detected: bool = False


def _to_dict(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return dict(item)
    if hasattr(item, "model_dump"):
        return dict(item.model_dump())
    if hasattr(item, "__dict__"):
        return dict(vars(item))
    return {"value": item}


def _norm_path(path: Any) -> str:
    s = str(path or "").strip()
    return s[2:] if s.startswith("./") else s


def _extract_finding_fields(finding: Any) -> dict[str, Any]:
    d = _to_dict(finding)
    file_val = _norm_path(d.get("file") or d.get("path") or d.get("filename") or "")
    line_range = d.get("line_range") if isinstance(d.get("line_range"), dict) else {}
    start_line = d.get("start_line") or d.get("line") or line_range.get("start")
    end_line = d.get("line_end") or d.get("end_line") or line_range.get("end") or start_line
    try:
        start_int = int(start_line) if start_line is not None and not isinstance(start_line, bool) else None
    except (TypeError, ValueError):
        start_int = None
    try:
        end_int = int(end_line) if end_line is not None and not isinstance(end_line, bool) else start_int
    except (TypeError, ValueError):
        end_int = start_int

    fp = str(d.get("fingerprint") or d.get("root_cause_key") or "").strip()
    if not fp:
        fp = root_cause_key(d)
    finding_id = str(
        d.get("finding_id")
        or d.get("id")
        or d.get("external_comment_id")
        or d.get("external_review_id")
        or d.get("thread_id")
        or fp
    )
    observed_head = str(
        d.get("observed_head_sha") or d.get("head_sha") or d.get("commit_id") or ""
    ).strip()
    severity = str(d.get("severity") or "").strip().lower()
    symbol = str(d.get("symbol") or d.get("affected_symbol") or "").strip() or None
    category = str(d.get("category") or "").strip() or None

    text_parts: list[str] = []
    for k in ("title", "body", "root_cause", "failure_scenario", "suggested_fix", "suggested_repair", "message"):
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            text_parts.append(v)
    raw_ev = d.get("evidence")
    if isinstance(raw_ev, list):
        for entry in raw_ev:
            if isinstance(entry, str) and entry.strip():
                text_parts.append(entry)

    return {
        "raw": d,
        "finding_id": finding_id,
        "fingerprint": fp,
        "file": file_val or None,
        "start_line": start_int,
        "end_line": end_int,
        "observed_head_sha": observed_head or None,
        "severity": severity,
        "symbol": symbol,
        "category": category,
        "text_parts": text_parts,
    }


def _coerce_evidence(items: Iterable[Any] | None) -> list[Evidence]:
    out: list[Evidence] = []
    for item in items or ():
        if isinstance(item, Evidence):
            out.append(item)
        elif isinstance(item, dict):
            try:
                out.append(Evidence.model_validate(item))
            except Exception:
                continue
    return out


def _is_head_bound_deterministic_proof(
    ev: Evidence,
    *,
    head_sha: str,
    fingerprint: str,
    file_path: str | None,
) -> bool:
    if not head_sha or not ev.head_sha:
        return False
    if str(ev.head_sha).strip().lower() != str(head_sha).strip().lower():
        return False
    if ev.kind not in DETERMINISTIC_PROOF_KINDS:
        return False
    outcome = getattr(ev, "outcome", None)
    if outcome is None:
        return False
    outcome_norm = str(getattr(outcome, "value", outcome)).strip().lower()
    if outcome_norm in _NON_CONFIRMING_OUTCOMES or outcome_norm not in _DEFECT_PROVING_OUTCOMES:
        return False
    # Require a finding-specific match (fingerprint/root_cause_key); generic
    # file-level or repo-level CI results are context, never proof of a defect.
    for attr in ("fingerprint", "finding_fingerprint", "root_cause_key"):
        ev_fp = getattr(ev, attr, None)
        if ev_fp is not None:
            return str(ev_fp).strip() == fingerprint
    return False


_DIFF_GIT_HEADER_RE = re.compile(r'^diff --git (?:"?a/([^"\n]+)"?) (?:"?b/([^"\n]+)"?)$')
_DIFF_PLUS_MINUS_RE = re.compile(r'^(?:\+\+\+|---) (?:"?(?:[ab]/)?([^"\t\n]+)"?)')


def _diff_includes_file(
    included_diff: str,
    file_path: str | None,
    norm_diff_files: set[str] | None = None,
) -> bool:
    """Return True only when ``included_diff`` actually contains code for ``file_path``."""
    if not included_diff or not included_diff.strip():
        return False
    if not file_path:
        return True
    target = _norm_path(file_path)
    header_paths: set[str] = set()
    for line in included_diff.splitlines():
        m_git = _DIFF_GIT_HEADER_RE.match(line)
        if m_git:
            header_paths.add(_norm_path(m_git.group(1)))
            header_paths.add(_norm_path(m_git.group(2)))
            continue
        m_pm = _DIFF_PLUS_MINUS_RE.match(line)
        if m_pm:
            cand = m_pm.group(1).strip()
            if cand and cand != "/dev/null":
                header_paths.add(_norm_path(cand))
    if header_paths:
        return target in header_paths
    return bool(norm_diff_files and target in norm_diff_files)


def _route_parts(route: Any) -> tuple[str, str]:
    if isinstance(route, dict):
        return str(route.get("provider") or ""), str(route.get("model") or "")
    return str(getattr(route, "provider", "") or ""), str(getattr(route, "model", "") or "")


def _parse_llm_verdict_json(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _coerce_validation_state(raw: Any) -> ValidationState | None:
    if raw is None:
        return None
    if isinstance(raw, ValidationState):
        return raw
    text = str(raw).strip().upper()
    aliases = {
        "VALID": ValidationState.CONFIRMED,
        "TRUE": ValidationState.CONFIRMED,
        "INVALID": ValidationState.FALSE_POSITIVE,
        "NOT_A_BUG": ValidationState.FALSE_POSITIVE,
        "DISMISSED": ValidationState.FALSE_POSITIVE,
        "HUMAN_REVIEW": ValidationState.NEEDS_HUMAN_REVIEW,
    }
    if text in aliases:
        return aliases[text]
    try:
        return ValidationState(text)
    except ValueError:
        return None


_VALIDATOR_SYSTEM_PROMPT = (
    "You are an independent Helios Finding Validator. Your job is to verify whether "
    "a reported code defect is real, reachable, unguarded, applicable to the current "
    "head commit, and whether any suggested repair is appropriate.\n"
    "Respond ONLY with a single JSON object containing keys:\n"
    '  "state": one of "CONFIRMED", "FALSE_POSITIVE", "CORROBORATED", "UNCERTAIN", '
    '"NEEDS_EXECUTION", "NEEDS_HUMAN_REVIEW", "STALE", "DUPLICATE"\n'
    '  "reachable": boolean or null\n'
    '  "guard_present": boolean or null\n'
    '  "applies_to_head": boolean\n'
    '  "repair_appropriate": boolean or null\n'
    '  "reasoning_summary": concise string grounded in inspected code/evidence\n'
    '  "needs_execution_reason": string or null (required when state is NEEDS_EXECUTION)\n'
    "Rules:\n"
    "- Never confirm a defect solely because one or more reviewers claimed it.\n"
    "- If runtime behavior, concurrency, or tests must be executed to prove the defect, "
    'return "NEEDS_EXECUTION".\n'
    "- If the code has an existing guard preventing the defect, return "
    '"FALSE_POSITIVE" with guard_present=true.'
)


class FindingValidator:
    """Independent validator enforcing deterministic prechecks and epistemic rules."""

    @staticmethod
    def select_validator_route(
        routes: Iterable[Any],
        *,
        generator_model: str | None = None,
        generator_provider: str | None = None,
    ) -> Any:
        """Select a validator route preferring a different model/provider from the generator."""
        route_list = list(routes or ())
        if not route_list:
            return None
        gen_m = str(generator_model or "").strip().lower()
        gen_p = str(generator_provider or "").strip().lower()
        if not gen_m and not gen_p:
            return route_list[0]

        # 1. Both provider and model differ from generator.
        for r in route_list:
            p, m = _route_parts(r)
            if (not gen_p or p.strip().lower() != gen_p) and (not gen_m or m.strip().lower() != gen_m):
                return r
        # 2. Model differs from generator.
        if gen_m:
            for r in route_list:
                _p, m = _route_parts(r)
                if m.strip().lower() != gen_m:
                    return r
        # 3. Provider differs from generator.
        if gen_p:
            for r in route_list:
                p, _m = _route_parts(r)
                if p.strip().lower() != gen_p:
                    return r
        # 4. Fallback to first available route when no distinct model/provider exists.
        return route_list[0]

    def deterministic_precheck(
        self,
        finding: Any,
        *,
        head_sha: str,
        file_contents: dict[str, str | None] | None = None,
        diff_files: Iterable[str] | None = None,
        static_evidence: Iterable[Any] | None = None,
        seen_fingerprints: dict[str, str] | set[str] | None = None,
        repo_files: Iterable[str] | None = None,
        file_contents_complete: bool = False,
    ) -> ValidationVerdict | None:
        """Run fast deterministic checks before any LLM validation.

        Returns a ``ValidationVerdict`` when deterministically decided, or
        ``None`` when deeper validation is required.
        """
        info = _extract_finding_fields(finding)
        fid = info["finding_id"]
        fp = info["fingerprint"]
        file_path = info["file"]
        start_line = info["start_line"]
        end_line = info["end_line"]
        symbol = info["symbol"]
        severity = info["severity"]
        observed_head = info["observed_head_sha"]

        # 1. Scan all untrusted text fields for prompt injection.
        inj_detected = False
        for part in info["text_parts"]:
            hit, _neutralized = detect_prompt_injection(part)
            if hit:
                inj_detected = True

        # 2. Stale-head check.
        if head_sha and observed_head and observed_head.lower() != str(head_sha).strip().lower():
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.STALE,
                applies_to_head=False,
                prompt_injection_detected=inj_detected,
                reasoning_summary=(
                    f"Finding observed at head {observed_head} does not match current head {head_sha}."
                ),
            )

        # 3. Duplicate check by canonical root-cause key / fingerprint.
        if seen_fingerprints is not None and fp in seen_fingerprints:
            dup_of = (
                str(seen_fingerprints[fp])
                if isinstance(seen_fingerprints, dict)
                else fp
            )
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.DUPLICATE,
                duplicate_of=dup_of,
                applies_to_head=True,
                prompt_injection_detected=inj_detected,
                reasoning_summary=f"Duplicate of canonical finding {dup_of}.",
            )

        # 4. File / line / symbol existence checks against head file_contents.
        norm_diff = {_norm_path(p) for p in (diff_files or ())}
        norm_repo = {_norm_path(p) for p in repo_files} if repo_files is not None else None
        if file_path and norm_repo is not None and file_path not in norm_repo:
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.FALSE_POSITIVE,
                reachable=False,
                applies_to_head=False,
                prompt_injection_detected=inj_detected,
                reasoning_summary=f"Claimed file {file_path} is not present in head repository inventory.",
            )
        if file_contents is not None and file_path:
            norm_files = {_norm_path(k): v for k, v in file_contents.items()}
            if file_path in norm_files:
                content = norm_files[file_path]
                if content is None:
                    return ValidationVerdict(
                        finding_id=fid,
                        fingerprint=fp,
                        state=ValidationState.FALSE_POSITIVE,
                        reachable=False,
                        applies_to_head=False,
                        prompt_injection_detected=inj_detected,
                        reasoning_summary=f"Claimed file {file_path} does not exist at head {head_sha}.",
                    )
                lines = content.splitlines()
                line_count = len(lines)
                if start_line is not None and (start_line < 1 or start_line > max(1, line_count) or (line_count == 0 and start_line >= 1)):
                    return ValidationVerdict(
                        finding_id=fid,
                        fingerprint=fp,
                        state=ValidationState.FALSE_POSITIVE,
                        reachable=False,
                        applies_to_head=True,
                        prompt_injection_detected=inj_detected,
                        reasoning_summary=(
                            f"Claimed line {start_line} is out of bounds for {file_path} ({line_count} lines)."
                        ),
                    )
                if start_line is not None and end_line is not None and end_line < start_line:
                    return ValidationVerdict(
                        finding_id=fid,
                        fingerprint=fp,
                        state=ValidationState.FALSE_POSITIVE,
                        reachable=False,
                        applies_to_head=True,
                        prompt_injection_detected=inj_detected,
                        reasoning_summary=(
                            f"Claimed line range {start_line}-{end_line} is invalid (end_line < start_line) for {file_path}."
                        ),
                    )
                if end_line is not None and line_count > 0 and end_line > line_count:
                    return ValidationVerdict(
                        finding_id=fid,
                        fingerprint=fp,
                        state=ValidationState.FALSE_POSITIVE,
                        reachable=False,
                        applies_to_head=True,
                        prompt_injection_detected=inj_detected,
                        reasoning_summary=(
                            f"Claimed end line {end_line} exceeds {file_path} length ({line_count} lines)."
                        ),
                    )
                if symbol and symbol not in content:
                    return ValidationVerdict(
                        finding_id=fid,
                        fingerprint=fp,
                        state=ValidationState.FALSE_POSITIVE,
                        reachable=False,
                        applies_to_head=True,
                        prompt_injection_detected=inj_detected,
                        reasoning_summary=f"Claimed symbol {symbol!r} not found in {file_path}.",
                    )
            elif file_contents_complete and file_path not in norm_diff:
                return ValidationVerdict(
                    finding_id=fid,
                    fingerprint=fp,
                    state=ValidationState.FALSE_POSITIVE,
                    reachable=False,
                    applies_to_head=False,
                    prompt_injection_detected=inj_detected,
                    reasoning_summary=f"Claimed file {file_path} is not present in head file contents.",
                )

        # 5. Deterministic static/execution evidence bound to head_sha confirms directly.
        ev_list = _coerce_evidence(static_evidence)
        proofs = [
            ev
            for ev in ev_list
            if _is_head_bound_deterministic_proof(
                ev, head_sha=head_sha, fingerprint=fp, file_path=file_path
            )
        ]
        if proofs:
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.CONFIRMED,
                evidence=proofs,
                reachable=True,
                applies_to_head=True,
                prompt_injection_detected=inj_detected,
                reasoning_summary=(
                    f"Confirmed by {len(proofs)} deterministic evidence record(s) bound to head {head_sha}."
                ),
            )

        # 6. Prompt-injection detected without deterministic proof: flag & never confirm.
        if inj_detected:
            is_high = severity in _HIGH_RISK_SEVERITIES
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.NEEDS_EXECUTION if is_high else ValidationState.NEEDS_HUMAN_REVIEW,
                applies_to_head=True,
                prompt_injection_detected=True,
                needs_execution_reason=(
                    "Untrusted finding contained prompt-injection instructions; requires deterministic execution."
                    if is_high
                    else None
                ),
                reasoning_summary=(
                    "Prompt-injection attempt detected and neutralized in untrusted finding text; "
                    "refusing to confirm or dismiss without deterministic proof."
                ),
            )

        return None

    async def validate_finding(
        self,
        finding: Any,
        *,
        head_sha: str,
        file_contents: dict[str, str | None] | None = None,
        diff_text: str = "",
        repo_context: str = "",
        evidence: Iterable[Any] = (),
        llm_call: Callable[..., Awaitable[Any]] | None = None,
        generator_model: str | None = None,
        generator_provider: str | None = None,
        routes: Iterable[Any] | None = None,
        diff_files: Iterable[str] | None = None,
        seen_fingerprints: dict[str, str] | set[str] | None = None,
        repo_files: Iterable[str] | None = None,
        file_contents_complete: bool = False,
    ) -> ValidationVerdict:
        """Independently validate one finding with deterministic precheck + isolated LLM pass."""
        ev_list = _coerce_evidence(evidence)
        diff_file_list = list(diff_files) if diff_files is not None else None
        repo_file_list = list(repo_files) if repo_files is not None else None
        precheck = self.deterministic_precheck(
            finding,
            head_sha=head_sha,
            file_contents=file_contents,
            diff_files=diff_file_list,
            static_evidence=ev_list,
            seen_fingerprints=seen_fingerprints,
            repo_files=repo_file_list,
            file_contents_complete=file_contents_complete,
        )
        if precheck is not None:
            return precheck

        info = _extract_finding_fields(finding)
        fid = info["finding_id"]
        fp = info["fingerprint"]
        file_path = info["file"]
        severity = info["severity"]
        is_high_risk = severity in _HIGH_RISK_SEVERITIES

        # Neutralize any text before constructing prompt payload.
        inj_detected = False
        neutralized_raw: dict[str, Any] = {}
        for k, v in info["raw"].items():
            if isinstance(v, str):
                hit, cleaned = detect_prompt_injection(v)
                inj_detected = inj_detected or hit
                neutralized_raw[k] = cleaned
            elif isinstance(v, list):
                new_list = []
                for elem in v:
                    if isinstance(elem, str):
                        hit, cleaned = detect_prompt_injection(elem)
                        inj_detected = inj_detected or hit
                        new_list.append(cleaned)
                    else:
                        new_list.append(elem)
                neutralized_raw[k] = new_list
            else:
                neutralized_raw[k] = v

        deterministic_proofs = [
            ev
            for ev in ev_list
            if _is_head_bound_deterministic_proof(
                ev, head_sha=head_sha, fingerprint=fp, file_path=file_path
            )
        ]
        review_evidence = [ev for ev in ev_list if ev.kind in REVIEW_ONLY_KINDS]
        distinct_review_sources = {
            f"{ev.kind.value}:{ev.source}" for ev in review_evidence
        }

        selected_route = self.select_validator_route(
            routes if routes is not None else [],
            generator_model=generator_model,
            generator_provider=generator_provider,
        )
        val_provider, val_model = _route_parts(selected_route) if selected_route is not None else ("", "")

        # No LLM provided: apply pure Helios epistemic rules.
        if llm_call is None:
            if is_high_risk:
                return ValidationVerdict(
                    finding_id=fid,
                    fingerprint=fp,
                    state=ValidationState.NEEDS_EXECUTION,
                    evidence=ev_list,
                    applies_to_head=True,
                    validator_model=val_model or None,
                    validator_provider=val_provider or None,
                    prompt_injection_detected=inj_detected,
                    needs_execution_reason=(
                        "High-risk finding lacks deterministic static/execution evidence; "
                        "reviewer agreement alone cannot confirm."
                    ),
                    reasoning_summary=(
                        f"Escalated to NEEDS_EXECUTION: {len(distinct_review_sources)} review claim(s) "
                        "without deterministic proof cannot confirm a high/critical finding."
                    ),
                )
            if len(distinct_review_sources) >= 2:
                return ValidationVerdict(
                    finding_id=fid,
                    fingerprint=fp,
                    state=ValidationState.CORROBORATED,
                    evidence=ev_list,
                    applies_to_head=True,
                    validator_model=val_model or None,
                    validator_provider=val_provider or None,
                    prompt_injection_detected=inj_detected,
                    reasoning_summary=(
                        f"Corroborated by {len(distinct_review_sources)} review sources, "
                        "but unconfirmed without deterministic code/static/execution evidence."
                    ),
                )
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.UNCERTAIN,
                evidence=ev_list,
                applies_to_head=True,
                validator_model=val_model or None,
                validator_provider=val_provider or None,
                prompt_injection_detected=inj_detected,
                reasoning_summary="Insufficient deterministic evidence to confirm or refute finding.",
            )

        # Build isolated validation prompt with untrusted-input policy and nonce blocks.
        system_prompt = llm_router.with_untrusted_policy(_VALIDATOR_SYSTEM_PROMPT)
        user_sections = [
            f"Target head_sha: {head_sha}",
            "Finding under validation:",
            llm_router.untrusted_block("external-finding", json.dumps(neutralized_raw, sort_keys=True, default=str)),
        ]
        code_present = False
        if file_contents and file_path:
            norm_files = {_norm_path(k): v for k, v in file_contents.items()}
            snippet = norm_files.get(file_path)
            if isinstance(snippet, str) and snippet.strip():
                code_present = True
                user_sections.append(f"Head file content ({file_path}):")
                user_sections.append(llm_router.untrusted_block("file-content", snippet[:12000]))
        if diff_text:
            included_diff = diff_text[:12000]
            norm_diff_set = (
                {_norm_path(p) for p in diff_file_list} if diff_file_list is not None else None
            )
            if _diff_includes_file(included_diff, file_path, norm_diff_set):
                code_present = True
            user_sections.append("Pull request diff:")
            user_sections.append(llm_router.untrusted_block("pr-diff", included_diff))
        if repo_context:
            user_sections.append("Repository context:")
            user_sections.append(llm_router.untrusted_block("repo-context", repo_context[:6000]))
        if ev_list:
            ev_summary = json.dumps([e.model_dump(mode="json") for e in ev_list], default=str)
            user_sections.append("Attached evidence:")
            user_sections.append(llm_router.untrusted_block("evidence", ev_summary[:6000]))

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_sections)},
        ]

        # Invoke injected llm_call (supports callables with or without route kwarg).
        try:
            sig = inspect.signature(llm_call)
            params = sig.parameters
            accepts_route = "route" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            raw_resp = await (llm_call(messages, route=selected_route) if accepts_route else llm_call(messages))
        except Exception as exc:
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.NEEDS_EXECUTION if is_high_risk else ValidationState.UNCERTAIN,
                evidence=ev_list,
                applies_to_head=True,
                validator_model=val_model or None,
                validator_provider=val_provider or None,
                prompt_injection_detected=inj_detected,
                needs_execution_reason=(
                    f"Validator LLM call failed ({type(exc).__name__}); high-risk finding requires execution."
                    if is_high_risk
                    else None
                ),
                reasoning_summary=f"Validator LLM error: {type(exc).__name__}.",
            )

        # Extract text + provider/model metadata if llm_call returned an LLMResult-like object or dict.
        resp_text = ""
        parsed: dict[str, Any] | None = None
        if isinstance(raw_resp, dict):
            parsed = raw_resp
        elif hasattr(raw_resp, "content"):
            resp_text = str(getattr(raw_resp, "content") or "")
            val_provider = str(getattr(raw_resp, "provider", "") or val_provider)
            val_model = str(getattr(raw_resp, "model", "") or val_model)
            parsed = _parse_llm_verdict_json(resp_text)
        else:
            resp_text = str(raw_resp or "")
            parsed = _parse_llm_verdict_json(resp_text)

        if not parsed:
            return ValidationVerdict(
                finding_id=fid,
                fingerprint=fp,
                state=ValidationState.NEEDS_EXECUTION if is_high_risk else ValidationState.UNCERTAIN,
                evidence=ev_list,
                applies_to_head=True,
                validator_model=val_model or None,
                validator_provider=val_provider or None,
                prompt_injection_detected=inj_detected,
                needs_execution_reason=(
                    "Validator returned unparseable verdict for high-risk finding."
                    if is_high_risk
                    else None
                ),
                reasoning_summary="Validator returned unparseable response; escalated fail-closed.",
            )

        proposed_state = _coerce_validation_state(parsed.get("state")) or ValidationState.UNCERTAIN
        reachable = parsed.get("reachable") if isinstance(parsed.get("reachable"), bool) else None
        guard_present = parsed.get("guard_present") if isinstance(parsed.get("guard_present"), bool) else None
        applies_to_head = parsed.get("applies_to_head") if isinstance(parsed.get("applies_to_head"), bool) else True
        repair_appropriate = (
            parsed.get("repair_appropriate") if isinstance(parsed.get("repair_appropriate"), bool) else None
        )
        reasoning = str(parsed.get("reasoning_summary") or "").strip()
        needs_exec_reason = (
            str(parsed.get("needs_execution_reason")).strip()
            if parsed.get("needs_execution_reason")
            else None
        )

        # Enforce Helios epistemic invariants over the LLM proposal.
        final_state = proposed_state

        contradictions: list[str] = []
        if applies_to_head is False:
            contradictions.append("applies_to_head=false")
        if reachable is False:
            contradictions.append("reachable=false")
        if guard_present is True:
            contradictions.append("guard_present=true")

        if inj_detected and not deterministic_proofs:
            # Injected text may never confirm or dismiss a finding.
            final_state = ValidationState.NEEDS_EXECUTION if is_high_risk else ValidationState.NEEDS_HUMAN_REVIEW
            if is_high_risk and not needs_exec_reason:
                needs_exec_reason = "Prompt injection detected; deterministic execution required."
        elif final_state == ValidationState.CONFIRMED and not deterministic_proofs:
            # Core Helios rule:
            # 1. Reviewer agreement alone without code/static/execution evidence NEVER confirms.
            # 2. High-risk/critical findings without deterministic proof escalate to NEEDS_EXECUTION.
            # 3. Contradictory confirmation fields (applies_to_head=false / reachable=false /
            #    guard_present=true) cannot stand as CONFIRMED.
            if not code_present:
                if is_high_risk:
                    final_state = ValidationState.NEEDS_EXECUTION
                    needs_exec_reason = needs_exec_reason or (
                        "Cannot confirm high-risk finding without code or deterministic static/execution proof."
                    )
                else:
                    final_state = (
                        ValidationState.CORROBORATED
                        if len(distinct_review_sources) >= 2
                        else ValidationState.UNCERTAIN
                    )
                reasoning = (
                    (reasoning + " ") if reasoning else ""
                ) + "Downgraded from CONFIRMED: reviewer agreement alone without code/static/execution evidence cannot confirm."
            elif is_high_risk:
                final_state = ValidationState.NEEDS_EXECUTION
                needs_exec_reason = needs_exec_reason or (
                    "High/critical finding requires deterministic static or execution proof before confirmation."
                )
                reasoning = (
                    (reasoning + " ") if reasoning else ""
                ) + "Escalated to NEEDS_EXECUTION: high-risk findings require deterministic proof."
            elif contradictions:
                final_state = ValidationState.UNCERTAIN
                reasoning = (
                    (reasoning + " ") if reasoning else ""
                ) + f"Downgraded from CONFIRMED: contradictory confirmation fields ({', '.join(contradictions)})."
        elif (
            is_high_risk
            and not code_present
            and not deterministic_proofs
            and final_state in (ValidationState.FALSE_POSITIVE, ValidationState.REJECTED)
        ):
            final_state = ValidationState.NEEDS_EXECUTION
            needs_exec_reason = needs_exec_reason or (
                "Cannot dismiss high-risk finding without inspected file/diff code or deterministic proof."
            )
            reasoning = (
                (reasoning + " ") if reasoning else ""
            ) + "Escalated to NEEDS_EXECUTION: refusing to dismiss high-risk finding without code or deterministic proof."
        elif is_high_risk and final_state == ValidationState.UNVERIFIED:
            final_state = ValidationState.NEEDS_EXECUTION
            needs_exec_reason = needs_exec_reason or "High-risk finding remains unverified; execution required."

        if final_state == ValidationState.NEEDS_EXECUTION and not needs_exec_reason:
            needs_exec_reason = reasoning or "Deterministic execution required to verify finding."

        return ValidationVerdict(
            finding_id=fid,
            fingerprint=fp,
            state=final_state,
            evidence=ev_list,
            reachable=reachable,
            guard_present=guard_present,
            applies_to_head=applies_to_head,
            repair_appropriate=repair_appropriate,
            validator_model=val_model or None,
            validator_provider=val_provider or None,
            reasoning_summary=reasoning,
            needs_execution_reason=needs_exec_reason,
            prompt_injection_detected=inj_detected,
        )

    async def validate_batch(
        self,
        findings: Iterable[Any],
        *,
        head_sha: str,
        file_contents: dict[str, str | None] | None = None,
        diff_text: str = "",
        repo_context: str = "",
        evidence: Iterable[Any] = (),
        llm_call: Callable[..., Awaitable[Any]] | None = None,
        generator_model: str | None = None,
        generator_provider: str | None = None,
        routes: Iterable[Any] | None = None,
        diff_files: Iterable[str] | None = None,
        repo_files: Iterable[str] | None = None,
        file_contents_complete: bool = False,
    ) -> list[ValidationVerdict]:
        """Validate a batch of findings, deduplicating canonical fingerprints within the batch."""
        materialized_evidence = _coerce_evidence(evidence)
        materialized_routes = list(routes) if routes is not None else None
        materialized_diff_files = list(diff_files) if diff_files is not None else None
        materialized_repo_files = list(repo_files) if repo_files is not None else None

        seen: dict[str, str] = {}
        verdicts: list[ValidationVerdict] = []
        for item in findings or ():
            verdict = await self.validate_finding(
                item,
                head_sha=head_sha,
                file_contents=file_contents,
                diff_text=diff_text,
                repo_context=repo_context,
                evidence=materialized_evidence,
                llm_call=llm_call,
                generator_model=generator_model,
                generator_provider=generator_provider,
                routes=materialized_routes,
                diff_files=materialized_diff_files,
                seen_fingerprints=seen,
                repo_files=materialized_repo_files,
                file_contents_complete=file_contents_complete,
            )
            if verdict.fingerprint not in seen and verdict.state != ValidationState.STALE:
                seen[verdict.fingerprint] = verdict.finding_id
            verdicts.append(verdict)
        return verdicts


# ---------------------------------------------------------------------------
# Persistence helpers
# ---------------------------------------------------------------------------


def _store(store_mod: Any = None) -> Any:
    if store_mod is not None:
        return store_mod
    try:
        import store as mod
        return mod
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend import store as mod  # type: ignore[no-redef]
        return mod


def verdicts_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfval:{str(repo).strip().lower()}:{int(pr_number)}:{str(head_sha).strip().lower()}"


def save_verdicts(
    repo: str,
    pr_number: int,
    head_sha: str,
    verdicts: Iterable[ValidationVerdict],
    *,
    store_mod: Any = None,
    ttl_s: int = VERDICTS_TTL_S,
) -> str:
    """Persist validation verdicts for ``(repo, pr_number, head_sha)``."""
    key = verdicts_key(repo, pr_number, head_sha)
    payload = [v.model_dump(mode="json") for v in verdicts]
    ok = _store(store_mod).rset_json(key, payload, ex=ttl_s)
    if ok is False:
        raise RuntimeError(f"Failed to persist validation verdicts at {key!r}")
    return key


def load_verdicts(
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    store_mod: Any = None,
) -> list[ValidationVerdict]:
    """Load persisted validation verdicts for ``(repo, pr_number, head_sha)``."""
    raw = _store(store_mod).rget_json(verdicts_key(repo, pr_number, head_sha))
    if not isinstance(raw, list):
        return []
    out: list[ValidationVerdict] = []
    for item in raw:
        if isinstance(item, dict):
            try:
                out.append(ValidationVerdict.model_validate(item))
            except Exception:
                continue
    return out
