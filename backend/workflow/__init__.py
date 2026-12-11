"""Additive workflow package: context ledger, finding unification, impact.

Importable without store/redis. Shadow integration: wired into the webhook
and workflow endpoint in main.py for observation only -- it does not
enforce merges or replace the published readiness decision.
"""
from .context import (
    AgentTaskResult,
    AgentTaskSpec,
    ContextManifest,
    IndexCoverage,
    InMemoryLedgerBackend,
    Ledger,
    LedgerEvent,
    PRState,
    Projector,
    build_manifest,
    load_manifest,
    persist_manifest,
    project,
    select_specialists,
)
from .findings import (
    Evidence,
    RemediationState,
    UnifiedFinding,
    ValidationState,
    can_mark_resolved,
    confidence_for_finding_model,
    normalize_confidence,
    root_cause_key,
    transition_remediation,
    unify,
)
from .impact import FileImpact, ImpactReport, analyze_impact

__all__ = [
    "IndexCoverage",
    "ContextManifest",
    "build_manifest",
    "LedgerEvent",
    "Ledger",
    "InMemoryLedgerBackend",
    "PRState",
    "Projector",
    "project",
    "persist_manifest",
    "load_manifest",
    "AgentTaskSpec",
    "AgentTaskResult",
    "select_specialists",
    "Evidence",
    "ValidationState",
    "RemediationState",
    "normalize_confidence",
    "confidence_for_finding_model",
    "root_cause_key",
    "UnifiedFinding",
    "unify",
    "can_mark_resolved",
    "transition_remediation",
    "FileImpact",
    "ImpactReport",
    "analyze_impact",
]
