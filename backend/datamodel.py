"""Shared data model for the review engine, repo memory and merge readiness.

One place for Redis key layout, TTLs, size budgets and the JSON shapes the
later phases (structured findings, repo memory, merge-readiness score) build
on. Everything is plain JSON in Redis so the free tier (~30 MB) is enough:
budgets below keep a busy repo well under 1 MB.

Key layout
----------
``repo:{repo}:profile``               detected languages/frameworks/commands
``repo:{repo}:config``                parsed ``.pragent.yaml`` (cached per blob sha)
``mem:{repo}:{id}``                   one memory entry (learning, rule, fact, ...)
``finding:{repo}:{pr}:{fingerprint}`` one finding and its lifecycle state
``merge:{repo}:{pr}``                 latest merge-readiness report
``pract:{repo}:{pr}``                 capped activity log (newest first)
``prdirty:{repo}:{pr}``               readiness must be recomputed (set by events)
``prhead:{repo}:{sha}``               head sha -> PR number (maps ``status`` events)
``delivery:{id}``                     webhook redelivery guard

Repository names are lower-cased in keys: GitHub treats them case-insensitively.
"""
from __future__ import annotations

from enum import Enum
import hashlib
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

# ---------------------------------------------------------------------------
# Budgets / TTLs
# ---------------------------------------------------------------------------

ACTIVITY_CAP = 200
ACTIVITY_TTL_S = 30 * 24 * 3600
DIRTY_TTL_S = 7 * 24 * 3600
PRHEAD_TTL_S = 30 * 24 * 3600
DELIVERY_TTL_S = 24 * 3600
FINDING_TTL_S = 60 * 24 * 3600
MERGE_REPORT_TTL_S = 60 * 24 * 3600
FIX_RUN_TTL_S = 30 * 24 * 3600
MEMORY_MAX_ENTRIES_PER_REPO = 500
ORG_MEMORY_MAX_ENTRIES = 200
MEMORY_TEXT_MAX = 2000

_ORG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,200}$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{16,64}$")
_DELIVERY_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_FIX_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def valid_tenant(tenant_id: object) -> bool:
    if not isinstance(tenant_id, str) or not _TENANT_RE.fullmatch(tenant_id):
        return False
    return tenant_id not in (".", "..")


def _t(tenant_id: str) -> str:
    if not valid_tenant(tenant_id):
        raise ValueError("invalid tenant_id")
    return tenant_id.lower()


def _scope_id_norm(scope: str, scope_id: str) -> str:
    if scope == "repository":
        return _r(scope_id)
    raw = str(scope_id or "").strip()
    if not raw or not _SCOPE_ID_RE.fullmatch(raw) or ".." in raw.split("/"):
        raise ValueError("invalid scope_id")
    return raw.lower()


def valid_org(org: object) -> bool:
    if not isinstance(org, str) or not _ORG_RE.fullmatch(org):
        return False
    return org not in (".", "..")


def _o(org: str) -> str:
    if not valid_org(org):
        raise ValueError("invalid organization name")
    return org.lower()


def valid_repo(repo: object) -> bool:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        return False
    owner, name = repo.split("/", 1)
    return owner not in (".", "..") and name not in (".", "..")


def _r(repo: str) -> str:
    if not valid_repo(repo):
        raise ValueError("invalid repository name")
    return repo.lower()


# ---------------------------------------------------------------------------
# Key builders
# ---------------------------------------------------------------------------


def repo_profile_key(repo: str) -> str:
    return f"repo:{_r(repo)}:profile"


def repo_config_key(repo: str) -> str:
    return f"repo:{_r(repo)}:config"


def repo_config_absent_key(repo: str, ref: str) -> str:
    """Negative cache: ``ref`` has no `.pragent.yaml`/`.pragent.yml`."""
    return f"repo:{_r(repo)}:config:absent:{ref}"


def repo_config_probe_key(repo: str, ref: str) -> str:
    return f"repo:{_r(repo)}:config:probe:{ref}"


def memory_key(repo: str, mem_id: str) -> str:
    return f"mem:{_r(repo)}:{mem_id}"


def memory_prefix(repo: str) -> str:
    return f"mem:{_r(repo)}:"


def org_memory_key(org: str, mem_id: str) -> str:
    return f"orgmem:{_o(org)}:{mem_id}"


def org_memory_prefix(org: str) -> str:
    return f"orgmem:{_o(org)}:"


def scoped_memory_prefix(
    scope: str | MemoryScope,
    scope_id: str,
    *,
    tenant_id: str = "default",
) -> str:
    scope_val = scope.value if isinstance(scope, MemoryScope) else str(scope or "").strip().lower()
    valid_scopes = {s.value for s in MemoryScope}
    if scope_val not in valid_scopes:
        raise ValueError(f"invalid memory scope: {scope!r}")
    if scope_val == MemoryScope.APPROVED_GENERAL_KNOWLEDGE.value:
        sid = _scope_id_norm(scope_val, scope_id or "global")
        return f"scmem:global:{scope_val}:{sid}:"
    tenant = _t(tenant_id)
    if scope_val == MemoryScope.TENANT.value:
        sid = _t(scope_id or tenant)
        if sid != tenant:
            raise ValueError("tenant scope_id must match tenant_id")
        return f"scmem:{tenant}:{scope_val}:{sid}:"
    sid = _scope_id_norm(scope_val, scope_id)
    return f"scmem:{tenant}:{scope_val}:{sid}:"


def scoped_memory_key(
    scope: str | MemoryScope,
    scope_id: str,
    mem_id: str,
    *,
    tenant_id: str = "default",
) -> str:
    return f"{scoped_memory_prefix(scope, scope_id, tenant_id=tenant_id)}{mem_id}"


def wiki_settings_key(repo: str) -> str:
    return f"wiki:{_r(repo)}:settings"


def wiki_index_key(repo: str) -> str:
    return f"wiki:{_r(repo)}:index"


def fix_run_key(repo: str, pr_number: int, run_id: str) -> str:
    if not isinstance(run_id, str) or not _FIX_ID_RE.fullmatch(run_id):
        raise ValueError("invalid fix run id")
    return f"fixrun:{_r(repo)}:{int(pr_number)}:{run_id}"


def fix_run_prefix(repo: str, pr_number: int) -> str:
    return f"fixrun:{_r(repo)}:{int(pr_number)}:"


def finding_key(repo: str, pr_number: int, fingerprint: str) -> str:
    if not _FINGERPRINT_RE.fullmatch(fingerprint):
        raise ValueError("invalid fingerprint")
    return f"finding:{_r(repo)}:{int(pr_number)}:{fingerprint}"


def merge_report_key(repo: str, pr_number: int) -> str:
    return f"merge:{_r(repo)}:{int(pr_number)}"


def custom_checks_key(repo: str, pr_number: int) -> str:
    return f"prchecks:{_r(repo)}:{int(pr_number)}"


def activity_key(repo: str, pr_number: int) -> str:
    return f"pract:{_r(repo)}:{int(pr_number)}"


def dirty_key(repo: str, pr_number: int) -> str:
    return f"prdirty:{_r(repo)}:{int(pr_number)}"


def prhead_key(repo: str, sha: str) -> str:
    return f"prhead:{_r(repo)}:{sha.lower()}"


def delivery_key(delivery_id: str) -> str | None:
    """Redelivery guard key, or None for a missing/odd id (then no dedupe)."""
    if not isinstance(delivery_id, str) or not _DELIVERY_RE.fullmatch(delivery_id):
        return None
    return f"delivery:{delivery_id}"


# ---------------------------------------------------------------------------
# Shapes (used from P1 on; validated at the API boundary)
# ---------------------------------------------------------------------------

Severity = Literal["critical", "major", "minor", "nit"]
Category = Literal["bug", "security", "perf", "maintainability", "style", "test", "docs"]
FindingState = Literal["open", "resolved", "dismissed", "outdated"]

# ---------------------------------------------------------------------------
# Design review agent (frontend UI / theme / design add-on)
# ---------------------------------------------------------------------------

# Files that commonly carry visual/design decisions. The list is intentionally
# broad; a DesignSettings can replace it with repo-specific globs.
DEFAULT_DESIGN_GLOBS: tuple[str, ...] = (
    "**/*.tsx",
    "**/*.jsx",
    "**/*.vue",
    "**/*.svelte",
    "**/*.astro",
    "**/*.css",
    "**/*.scss",
    "**/*.sass",
    "**/*.less",
    "**/*.html",
    "**/tailwind.config.*",
    "**/theme.ts",
    "**/theme.js",
    "**/theme.json",
    "**/theme.css",
    "**/tokens.ts",
    "**/tokens.js",
    "**/tokens.json",
    "**/*.svg",
)

DESIGN_VIEWPORTS: tuple[str, ...] = ("desktop", "mobile", "tablet")
_ROUTE_RE = re.compile(r"^/[A-Za-z0-9/_\-.*?=&%#+~:@]*$")


class DesignSettings(BaseModel):
    """Settings for a design-focused agent (``agent_kind="design"``).

    Design agents are an add-on to the normal code reviewer: they post a
    separate sticky comment plus a non-blocking Check Run, never inline code
    findings, and never change merge readiness.
    """

    enabled: bool = True
    ui_globs: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DESIGN_GLOBS),
        max_length=40,
        description="Globs treated as UI surface (in addition to common UI file suffixes)",
    )
    screenshots: bool = Field(
        default=True, description="Capture preview screenshots in a sandbox and embed them in the PR comment")
    sandbox: Literal["auto", "vercel", "box", "codesandbox", "none"] = Field(
        default="auto", description="auto = follow runtime_mode; vercel/box = pin a sandbox provider for screenshot capture; codesandbox = text-only review (no capture path yet); none = force text-only review")
    preview_url: str = Field(
        default="http://localhost:5173", max_length=500,
        description="Base URL of the running preview (dev server) inside the sandbox")
    routes: list[str] = Field(default_factory=lambda: ["/"], max_length=12)
    themes: Literal["light", "dark", "both"] = "both"
    viewports: list[str] = Field(default_factory=lambda: ["desktop"], max_length=4)
    install_command: str = Field(
        default="", max_length=300, description="Optional install command, e.g. pnpm install --frozen-lockfile")
    dev_command: str = Field(
        default="", max_length=300, description="Optional dev/preview command, e.g. vite --host 0.0.0.0")
    max_screenshots: int = Field(default=4, ge=1, le=12)
    project_dir: str = Field(default="", max_length=200)
    ready_selector: str = Field(default="", max_length=300)
    analyze_images: bool = False
    focus: str = Field(default="", max_length=1000, description="Extra design guidance for this repo")

    @model_validator(mode="after")
    def _valid_design_settings(self):
        cleaned: list[str] = []
        for route in self.routes:
            value = str(route or "").strip()
            if not value:
                continue
            if not value.startswith("/"):
                value = "/" + value
            if not _ROUTE_RE.fullmatch(value) or value.startswith("//") or len(value) > 250:
                raise ValueError(f"invalid preview route: {route!r}")
            if value not in cleaned:
                cleaned.append(value)
        self.routes = cleaned or ["/"]
        allowed = set(DESIGN_VIEWPORTS)
        self.viewports = list(dict.fromkeys(v for v in self.viewports if v in allowed)) or ["desktop"]
        self.ui_globs = [g.strip() for g in self.ui_globs if str(g).strip()] or list(DEFAULT_DESIGN_GLOBS)
        self.project_dir = self.project_dir.strip()
        if self.project_dir and any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in {".", ".."}
            for part in self.project_dir.split("/")
        ):
            raise ValueError("project_dir must be a repository-relative directory")
        return self


# Agent kinds that are automatic, non-blocking add-ons next to the code reviewer.
ADDON_AGENT_KINDS: tuple[str, ...] = ("design", "impeccable")

# Pinned so the sandbox never executes whatever `latest` happens to be.
IMPECCABLE_PACKAGE = "impeccable@4.13.1"
IMPECCABLE_SCOPES: tuple[str, ...] = ("type", "layout")


def is_addon_kind(kind: object) -> bool:
    """True for design-family add-on agents (never code reviewers)."""
    return str(kind or "code").lower() in ADDON_AGENT_KINDS


class ImpeccableSettings(BaseModel):
    """Settings for an Impeccable UI-quality agent (``agent_kind="impeccable"``).

    The agent runs the deterministic `impeccable detect` scanner (no model, no
    API key) over the UI files a PR touches, then posts one sticky comment and a
    non-blocking Check Run. It never creates inline findings or affects merge
    readiness.
    """

    enabled: bool = True
    ui_globs: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DESIGN_GLOBS),
        max_length=40,
        description="Globs treated as UI surface (in addition to common UI file suffixes)",
    )
    sandbox: Literal["auto", "vercel", "box", "codesandbox", "local", "none"] = Field(
        default="auto",
        description="auto = follow runtime_mode, falling back to a local npx scan; local = run npx on the backend host; codesandbox = CodeSandbox (scan falls back to local: no REST exec); none = skip")
    scope: list[str] = Field(
        default_factory=list, max_length=4,
        description="Limit checks to design domains (e.g. type, layout). Empty = all")
    design_system: bool = Field(default=True, description="Check against DESIGN.md when the repo has one")
    max_files: int = Field(default=60, ge=1, le=200)
    max_listed: int = Field(default=15, ge=1, le=50, description="Findings listed in the comment")
    ignore_rules: list[str] = Field(default_factory=list, max_length=40, description="Rule ids to hide")
    project_dir: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def _valid_impeccable_settings(self):
        self.scope = list(dict.fromkeys(s.strip().lower() for s in self.scope if str(s).strip()))
        if any(not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", s) for s in self.scope):
            raise ValueError("scope entries must be lowercase domain names such as 'type' or 'layout'")
        self.ignore_rules = list(dict.fromkeys(r.strip() for r in self.ignore_rules if str(r).strip()))
        if any(not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", r) for r in self.ignore_rules):
            raise ValueError("ignore_rules entries must be rule ids such as 'overused-font'")
        self.ui_globs = [g.strip() for g in self.ui_globs if str(g).strip()] or list(DEFAULT_DESIGN_GLOBS)
        self.project_dir = self.project_dir.strip()
        if self.project_dir and any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part in {".", ".."}
            for part in self.project_dir.split("/")
        ):
            raise ValueError("project_dir must be a repository-relative directory")
        return self


class Finding(BaseModel):
    """One review finding, as produced by the engine or a tool runner."""

    file: str = Field(max_length=500)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    side: Literal["LEFT", "RIGHT"] = "RIGHT"
    severity: Severity
    category: Category
    title: str = Field(max_length=200)
    body: str = Field(default="", max_length=8000)
    suggestion_patch: str | None = Field(default=None, max_length=8000)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    source: Literal["llm", "tool", "memory"] = "llm"
    state: FindingState = "open"
    learning_ids: list[str] = Field(default_factory=list)
    # Verbatim diff code the claim rests on; checked against the diff in Pass C.
    evidence: str | None = Field(default=None, max_length=2000)
    # Concrete input/state -> wrong outcome. An LLM finding that cannot name one
    # is an observation, not a defect, and is not posted.
    failure_scenario: str | None = Field(default=None, max_length=1000)


def _normalize_code(span: str) -> str:
    return re.sub(r"\s+", " ", span).strip()


def _title_stem(title: str) -> str:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return " ".join(words[:8])


def finding_fingerprint(file: str, code_span: str, category: str, title: str) -> str:
    """Stable id for "the same finding": survives whitespace edits and line shifts,
    so incremental reviews never re-post it."""
    basis = "\x1f".join((file.strip(), _normalize_code(code_span), category, _title_stem(title)))
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


class MemoryScope(str, Enum):
    WORKFLOW = "workflow"
    REPOSITORY = "repository"
    PROJECT = "project"
    TENANT = "tenant"
    APPROVED_GENERAL_KNOWLEDGE = "approved_general_knowledge"


MemoryKind = Literal["learning", "dismissed_pattern", "repo_fact", "incident"]
MemorySource = Literal["chat", "dismissal", "manual", "merged_outcome", "bootstrap"]


class MemoryEntry(BaseModel):
    """One unit of repo-specific or scoped memory (P2)."""

    id: str = ""
    kind: MemoryKind = "learning"
    text: str = Field(min_length=1, max_length=MEMORY_TEXT_MAX)
    scope_globs: list[str] = Field(default_factory=lambda: ["**"], max_length=20)
    source: MemorySource = "manual"
    author: str | None = Field(default=None, max_length=80)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    blocking: bool = False
    status: Literal["active", "pending", "archived"] = "active"
    hits: int = 0
    created_at: str = ""
    last_used: str | None = None
    # Scoped cross-repository memory metadata (optional, backward-compatible defaults)
    scope: str = "repository"
    tenant_id: str = "default"
    project_id: str | None = None
    version: int = 1
    supersedes_id: str | None = None
    provenance: dict[str, Any] = Field(default_factory=dict)
    expires_at: str | None = None
    sanitized: bool = False


ReadinessBand = Literal["ready", "ready_with_nits", "needs_work", "blocked"]


class ReadinessItem(BaseModel):
    kind: Literal["blocker", "should_fix", "nice_to_have"]
    code: str = Field(max_length=60)
    text: str = Field(max_length=500)
    url: str | None = None
    done: bool = False


class ReadinessReport(BaseModel):
    """Merge-readiness result for one PR head (P4)."""

    repo: str
    pr_number: int
    head_sha: str
    score: int = Field(ge=0, le=100)
    band: ReadinessBand
    items: list[ReadinessItem] = Field(default_factory=list)
    policy_version: str = "v1"
    computed_at: str = ""


class WikiSettings(BaseModel):
    """Per-repo Repo Wiki opt-in and maintenance configuration.

    Strictly opt-in: ``enabled`` defaults to ``False`` so nothing is ever
    indexed or synced until a user explicitly turns it on for that repo.
    """

    enabled: bool = False
    auto_update_on_merge: bool = False
    drift_alerts: bool = False
    sync_policy_changes: bool = False
    cadence: Literal["every_merge", "daily", "weekly"] = "every_merge"
    ignored_paths: list[str] = Field(
        default_factory=lambda: [
            "dist/**",
            "build/**",
            "node_modules/**",
            ".venv/**",
            "target/**",
            "**/*.lock",
            "docs/generated/**",
        ],
        max_length=50,
    )
    enabled_at: str | None = None
    updated_at: str = ""


FixMode = Literal["preview", "suggest", "stacked", "push"]
FixStatus = Literal["preview", "completed", "failed", "no_changes"]


class FixRun(BaseModel):
    """Record of one AI coding agent fix attempt on a PR."""

    id: str = ""
    repo: str
    pr_number: int
    mode: FixMode = "preview"
    status: FixStatus = "preview"
    target: str = ""
    finding_fingerprints: list[str] = Field(default_factory=list)
    files_changed: list[str] = Field(default_factory=list)
    summary: str = Field(default="", max_length=2000)
    diff: str = Field(default="", max_length=32000)
    branch: str | None = None
    commit_sha: str | None = None
    pr_url: str | None = None
    pr_number_created: int | None = None
    error: str | None = None
    author: str | None = None
    created_at: str = ""
    #: Independent verifier evidence per edited file:
    #: ``{file, verdict, confidence, objections, attempts, available, reason}``.
    #: ``verdict`` is ``fixed`` / ``partial`` / ``not_fixed`` / ``unverified``.
    verification: list[dict[str, Any]] = Field(default_factory=list)
    #: Highest generate->verify attempt count across the run's files.
    iterations: int = 0
