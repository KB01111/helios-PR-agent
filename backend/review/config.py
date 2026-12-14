"""Repository configuration (`.pragent.yaml` / `.pragent.yml`) loader, merger & exporter.

Security rule: repository config is ALWAYS fetched from the pull request's
**base branch** (never the head branch), so an untrusted PR cannot weaken
review profiles, disable merge gates, or inject prompt instructions.

Zero extra pip dependencies: uses PyYAML (`yaml.safe_load`) when available
and transparently falls back to a clean pure-Python YAML subset parser.
"""
from __future__ import annotations

import asyncio
import base64
import difflib
import logging
import re
import uuid
from typing import Any, Literal


try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, field_validator, model_validator

try:  # cwd=backend / PYTHONPATH=backend
    import datamodel as dm
    import store
    from sandboxes.providers_review import GITHUB_API, _glob_matches
    from sandboxes.safety import UnsafeSandboxInput, safe_git_ref, safe_repo
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import GITHUB_API, _glob_matches  # type: ignore[no-redef]
    from backend.sandboxes.safety import UnsafeSandboxInput, safe_git_ref, safe_repo  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.review.config")

CONFIG_FILENAMES: tuple[str, ...] = (".pragent.yaml", ".pragent.yml")
# CodeRabbit configs are ingested (translated) only when no `.pragent.*` exists.
CODERABBIT_FILENAMES: tuple[str, ...] = (".coderabbit.yaml", ".coderabbit.yml")
ALL_CONFIG_FILENAMES: tuple[str, ...] = CONFIG_FILENAMES + CODERABBIT_FILENAMES
REPO_CONFIG_TTL_S = 7 * 24 * 3600
# Most repos have no config file. Remember that briefly so every readiness pass,
# review and draft check does not re-probe both filenames (2 x HTTP 404).
# Pushes to the default branch that touch a config file drop this marker.
REPO_CONFIG_ABSENT_TTL_S = 10 * 60
_MAX_CONFIG_BYTES = 64 * 1024
_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


# ---------------------------------------------------------------------------
# Pydantic schema
# ---------------------------------------------------------------------------


class PathInstruction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    path: str = Field(min_length=1, max_length=200)
    instructions: str = Field(min_length=1, max_length=2000)


class PathFilters(BaseModel):
    model_config = ConfigDict(extra="ignore")

    include: list[str] = Field(default_factory=list, max_length=100)
    exclude: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="before")
    @classmethod
    def _coerce_list_syntax(cls, data: Any) -> Any:
        """Accept CodeRabbit-style list (`["!dist/**", "src/**"]`) or `{include, exclude}`."""
        if data is None:
            return {}
        if isinstance(data, list):
            inc: list[str] = []
            exc: list[str] = []
            for raw in data:
                item = str(raw or "").strip()
                if not item:
                    continue
                if item.startswith("!"):
                    pat = item[1:].strip()
                    if pat:
                        exc.append(pat)
                else:
                    inc.append(item)
            return {"include": inc, "exclude": exc}
        return data


class AutoReviewConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    drafts: bool = False
    base_branches: list[str] = Field(default_factory=list, max_length=50)
    ignore_title_keywords: list[str] = Field(default_factory=list, max_length=50)


class CrossRepoMemoryConfig(BaseModel):
    """Cross-repository memory sharing policy (opt-in, disabled by default)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    scope: Literal["repo", "org", "tenant"] = "repo"
    max_entries: int = Field(default=100, ge=1, le=5000)
    share_patterns: bool = False


class MemoryConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    auto_approve: bool = False
    learning_enabled: bool = True
    cross_repo: CrossRepoMemoryConfig = Field(default_factory=CrossRepoMemoryConfig)


class ChatConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = True


class LabelsConfig(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    auto_apply: bool = False

    @model_validator(mode="before")
    @classmethod
    def _auto_apply_implies_enabled(cls, data: Any) -> Any:
        """`auto_apply: true` alone opts in; only an explicit `enabled: false` vetoes it."""
        if isinstance(data, dict) and data.get("auto_apply") is True and "enabled" not in data:
            return {**data, "enabled": True}
        return data


class ReviewDecisionConfig(BaseModel):
    """Opt-in GitHub review decisions (default: COMMENT-only reviews)."""

    model_config = ConfigDict(extra="ignore")

    approve_when_clean: bool = False
    request_changes_on_blocking: bool = False


class PreMergeCheck(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1, max_length=120)
    instructions: str = Field(default="", max_length=2000)
    mode: Literal["warning", "error"] = "warning"

    @model_validator(mode="before")
    @classmethod
    def _coerce_item(cls, data: Any) -> Any:
        if isinstance(data, str):
            text = data.strip()
            return {"name": text[:120], "instructions": text, "mode": "warning"}
        if isinstance(data, dict):
            out = dict(data)
            if not out.get("name") and out.get("title"):
                out["name"] = out["title"]
            if not out.get("instructions") and out.get("description"):
                out["instructions"] = out["description"]
            if not out.get("instructions") and out.get("name"):
                out["instructions"] = str(out["name"])
            return out
        return data


class SpecialistsConfig(BaseModel):
    """Opt-in focused review passes (security / performance / regression / architecture).

    Off by default: each pass is an extra LLM call, so a repo asks for them
    explicitly. ``roles`` narrows the set (empty = every role the diff selects);
    ``max_passes`` is the budget ceiling (0 = off, capped at 3).
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    max_passes: int = Field(default=2, ge=0, le=3)
    roles: list[str] = Field(default_factory=list, max_length=8)
    dynamic_selection: bool = True
    independent_validation: bool = True

    @field_validator("max_passes", mode="before")
    @classmethod
    def _clamp_max_passes(cls, v: Any) -> int:
        try:
            n = int(v)
        except (TypeError, ValueError):
            return 2
        return max(0, min(3, n))


class WorkflowConfig(BaseModel):
    """Section 21 Helios workflow execution mode and budget profile."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    mode: Literal["observe", "assist", "auto"] = "assist"
    profile: Literal["budget", "balanced", "precise", "ultra"] = "balanced"


class ExternalReviewsConfig(BaseModel):
    """Section 21 external bot review ingestion and adaptive wait windows."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    adaptive_collection: bool = True
    providers: list[str] = Field(
        default_factory=lambda: ["coderabbit", "codeant", "github_copilot", "sourcery", "qodo"],
        max_length=30,
    )
    initial_wait_s: int = Field(default=90, ge=0, le=600)
    max_wait_s: int = Field(default=300, ge=0, le=1200)
    quiet_period_s: int = Field(default=45, ge=0, le=600)


class SandboxVerificationConfig(BaseModel):
    """Section 21 isolated sandbox verification execution controls."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    provider: str = "auto"
    timeout_s: int = Field(default=600, ge=10, le=3600)
    allow_network: bool = False
    commands: list[str] = Field(default_factory=list, max_length=30)
    image: str | None = None


class VerificationConfig(BaseModel):
    """Section 21 verification rigor, flake retry, and sandbox policy."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    level: Literal["auto", "targeted", "full"] = "auto"
    require_ci_green: bool = True
    flake_retries: int = Field(default=2, ge=0, le=5)
    benchmark_perf: bool = False
    required_categories: list[str] = Field(default_factory=list, max_length=20)
    sandbox: SandboxVerificationConfig = Field(default_factory=SandboxVerificationConfig)


class RepairConfig(BaseModel):
    """Section 21 bounded autonomous repair policy."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    mode: Literal["off", "suggest", "auto_commit", "pr_branch"] = "suggest"
    max_attempts: int = Field(default=2, ge=0, le=10)
    require_verification: bool = True
    allowed_paths: list[str] = Field(default_factory=list, max_length=100)
    forbidden_paths: list[str] = Field(default_factory=list, max_length=100)


class MergeGatePolicyConfig(BaseModel):
    """Section 21 structured merge gate policy (``auto_merge`` defaults to False)."""

    model_config = ConfigDict(extra="ignore")

    mode: Literal["off", "advisory", "shadow", "required", "enforce"] = "advisory"
    auto_merge: bool = False
    require_approvals: int = Field(default=0, ge=0, le=20)
    require_ci_green: bool = True
    require_threads_resolved: bool = True
    require_verification: bool = True
    require_external_reviews: bool = False
    require_independent_review: bool = False
    block_on_severities: list[str] = Field(
        default_factory=lambda: ["critical", "high"], max_length=10
    )
    allow_human_override: bool = True


class DependenciesConfig(BaseModel):
    """Section 21 dependency impact and supply-chain verification settings."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    track_transitives: bool = True
    max_depth: int = Field(default=3, ge=1, le=10)
    check_vulnerabilities: bool = True
    allowed_registries: list[str] = Field(default_factory=list, max_length=50)
    blocked_packages: list[str] = Field(default_factory=list, max_length=100)


class VisualMaskConfig(BaseModel):
    """Reviewed mask region declared in base-branch `.pragent.yaml`."""

    model_config = ConfigDict(extra="ignore")

    selector: str | None = Field(default=None, max_length=300)
    x: int | None = Field(default=None, ge=0)
    y: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=1, max_length=300)


class VisualAccessibilityConfig(BaseModel):
    """Accessibility verification policy (axe-core + keyboard/focus checks)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    fail_on_new_impacts: list[Literal["critical", "serious", "moderate", "minor"]] = Field(
        default_factory=lambda: ["critical", "serious"],
        max_length=4,
    )
    block_existing: bool = False
    ignore_rules: list[str] = Field(default_factory=list, max_length=40)


class VisualArtifactStorageConfig(BaseModel):
    """Artifact persistence backend & retention settings."""

    model_config = ConfigDict(extra="ignore")

    provider: Literal["local", "r2", "s3", "github_actions", "github_branch"] = "local"
    retention_days: int = Field(default=14, ge=1, le=365)
    max_bytes: int = Field(default=250 * 1024 * 1024, ge=1024 * 1024, le=10 * 1024 * 1024 * 1024)


class VisualVisionPolicyConfig(BaseModel):
    """Multimodal AI Visual Intelligence policy."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    allow_private_images: bool = False
    max_images: int = Field(default=4, ge=0, le=12)


class VisualVerificationConfig(BaseModel):
    """Typed `visual_verification` section in `.pragent.yaml` (always loaded from base branch)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    mode: Literal["off", "advisory", "enforce"] = "advisory"
    policy_version: str = Field(default="visual-policy-v1", max_length=64)
    ui_globs: list[str] = Field(default_factory=lambda: list(dm.DEFAULT_DESIGN_GLOBS), max_length=60)
    project_dirs: list[str] = Field(default_factory=list, max_length=12)
    install_command: str = Field(default="", max_length=300)
    build_command: str = Field(default="", max_length=300)
    preview_command: str = Field(default="", max_length=300)
    preview_url: str = Field(default="http://localhost:5173", max_length=500)
    trusted_scenarios: list[str] = Field(default_factory=list, max_length=40)
    routes: list[str] = Field(default_factory=lambda: ["/"], max_length=24)
    viewports: list[Literal["desktop", "mobile", "tablet"]] = Field(
        default_factory=lambda: ["desktop", "mobile"],
        max_length=3,
    )
    themes: Literal["light", "dark", "both"] = "both"
    browsers: list[Literal["chromium", "firefox", "webkit"]] = Field(
        default_factory=lambda: ["chromium"],
        max_length=3,
    )
    ready_selector: str = Field(default="", max_length=300)
    comparison_strategy: Literal["target_branch", "merge_base", "merge_candidate"] = "target_branch"
    max_screenshots: int = Field(default=12, ge=1, le=48)
    max_scenarios: int = Field(default=8, ge=1, le=32)
    execution_budget_s: int = Field(default=600, ge=30, le=3600)
    diff_threshold: float = Field(default=0.1, ge=0.0, le=1.0)
    masks: list[VisualMaskConfig] = Field(default_factory=list, max_length=30)
    accessibility: VisualAccessibilityConfig = Field(default_factory=VisualAccessibilityConfig)
    artifact_storage: VisualArtifactStorageConfig = Field(default_factory=VisualArtifactStorageConfig)
    vision: VisualVisionPolicyConfig = Field(default_factory=VisualVisionPolicyConfig)
    human_approval_required: bool = False
    allow_candidate_tests: bool = False

    @model_validator(mode="after")
    def _validate_visual_config(self) -> "VisualVerificationConfig":
        if not self.enabled:
            if "enabled" in self.model_fields_set and "mode" in self.model_fields_set and self.mode != "off":
                raise ValueError(
                    "Conflicting visual_verification settings: enabled=false cannot be combined with mode != 'off'."
                )
            self.mode = "off"
        elif self.mode == "off":
            self.enabled = False
        cleaned_scenarios: list[str] = []
        for sp in self.trusted_scenarios:
            val = str(sp or "").strip().replace("\\", "/")
            if not val or val.startswith("/") or ".." in val.split("/"):
                raise ValueError(f"invalid visual trusted_scenario path: {sp!r}")
            if not re.fullmatch(r"[A-Za-z0-9_./-]+", val):
                raise ValueError(f"invalid visual trusted_scenario path: {sp!r}")
            if val not in cleaned_scenarios:
                cleaned_scenarios.append(val)
        self.trusted_scenarios = cleaned_scenarios
        cleaned_dirs: list[str] = []
        for d in self.project_dirs:
            val = str(d or "").strip().strip("/")
            if not val or val == ".":
                if "." not in cleaned_dirs:
                    cleaned_dirs.append(".")
                continue
            if any(part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", part) for part in val.split("/")):
                raise ValueError(f"invalid visual project_dir: {d!r}")
            if val not in cleaned_dirs:
                cleaned_dirs.append(val)
        self.project_dirs = cleaned_dirs
        cleaned_routes: list[str] = []
        for route in self.routes:
            val = str(route or "").strip()
            if not val:
                continue
            if not val.startswith("/"):
                val = "/" + val
            if val.startswith("//") or len(val) > 250 or re.search(r"[\s\"'<>]", val):
                raise ValueError(f"invalid visual route: {route!r}")
            if val not in cleaned_routes:
                cleaned_routes.append(val)
        self.routes = cleaned_routes or ["/"]
        self.viewports = list(dict.fromkeys(self.viewports)) or ["desktop", "mobile"]
        self.browsers = list(dict.fromkeys(self.browsers)) or ["chromium"]
        return self


def _map_merge_gate_mode_to_legacy(mode: Any) -> Literal["off", "advisory", "required"]:
    raw = str(mode or "").strip().lower()
    if raw == "off":
        return "off"
    if raw in ("required", "enforce"):
        return "required"
    return "advisory"


class RepoConfig(BaseModel):
    """Validated `.pragent.yaml` / `.pragent.yml` repository configuration."""

    model_config = ConfigDict(extra="ignore")

    profile: Literal["chill", "assertive"] = "chill"
    path_filters: PathFilters = Field(default_factory=PathFilters)
    path_instructions: list[PathInstruction] = Field(default_factory=list, max_length=50)
    auto_review: AutoReviewConfig = Field(default_factory=AutoReviewConfig)
    merge_gate: Literal["off", "advisory", "required"] = "advisory"
    merge_gate_policy: MergeGatePolicyConfig = Field(default_factory=MergeGatePolicyConfig)
    # Helios workflow gate: "shadow" (advisory, default) or "enforce" (published
    # readiness additionally requires MERGE_READY). Unset inherits HELIOS_GATE_MODE.
    workflow_gate: Literal["shadow", "enforce"] | None = None
    workflow: WorkflowConfig = Field(default_factory=WorkflowConfig)
    external_reviews: ExternalReviewsConfig = Field(default_factory=ExternalReviewsConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    repair: RepairConfig = Field(default_factory=RepairConfig)
    dependencies: DependenciesConfig = Field(default_factory=DependenciesConfig)
    visual_verification: VisualVerificationConfig = Field(default_factory=VisualVerificationConfig)
    score_threshold: int = Field(default=85, ge=0, le=100)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    labels: LabelsConfig = Field(default_factory=LabelsConfig)
    review_decision: ReviewDecisionConfig = Field(default_factory=ReviewDecisionConfig)
    pre_merge_checks: list[PreMergeCheck] = Field(default_factory=list, max_length=30)
    tools: list[str] = Field(default_factory=list, max_length=20)
    specialists: SpecialistsConfig = Field(default_factory=SpecialistsConfig)
    weights: dict[str, int] = Field(default_factory=dict)
    _source_filename: str | None = PrivateAttr(default=None)
    _invalid_gate: bool = PrivateAttr(default=False)
    _invalid_visual: bool = PrivateAttr(default=False)
    _visual_error: str | None = PrivateAttr(default=None)
    # Not part of the schema: human-readable problems found while parsing
    # (unknown/misspelled keys, CodeRabbit keys that have no equivalent).
    _warnings: list[str] = PrivateAttr(default_factory=list)

    @property
    def warnings(self) -> list[str]:
        return list(self._warnings)

    def with_warnings(self, warnings: list[str]) -> "RepoConfig":
        self._warnings = [str(w)[:300] for w in warnings][:20]
        return self

    @model_validator(mode="before")
    @classmethod
    def _hoist_nested_reviews(cls, data: Any) -> Any:
        """Accept CodeRabbit-style `reviews:` nesting and Section 21 dict `merge_gate:`."""
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("repo config must be a YAML mapping")
        out = dict(data)
        if isinstance(out.get("workflow_gate"), str):
            out["workflow_gate"] = out["workflow_gate"].strip().lower() or None
        reviews = out.get("reviews")
        if isinstance(reviews, dict):
            for key in ("profile", "path_filters", "path_instructions", "auto_review"):
                if key not in out and key in reviews:
                    out[key] = reviews[key]
        # Support Section 21 structured dict `merge_gate: {mode: enforce, auto_merge: false, ...}`
        # alongside legacy string `merge_gate: "advisory" | "off" | "required"`.
        raw_mg = out.get("merge_gate")
        if isinstance(raw_mg, dict):
            mg_dict = dict(raw_mg)
            existing_policy = out.get("merge_gate_policy")
            if isinstance(existing_policy, dict):
                out["merge_gate_policy"] = {**mg_dict, **existing_policy}
            else:
                out["merge_gate_policy"] = mg_dict
            out["merge_gate"] = _map_merge_gate_mode_to_legacy(out["merge_gate_policy"].get("mode"))
        # Clean invalid/empty tool names rather than failing the whole repo config
        if isinstance(out.get("tools"), list):
            out["tools"] = [
                str(t).strip().lower()
                for t in out["tools"]
                if isinstance(t, str) and _TOOL_RE.fullmatch(t.strip().lower())
            ]
        return out

    @model_validator(mode="after")
    def _sync_merge_gate_policy(self) -> "RepoConfig":
        if "merge_gate" in self.model_fields_set and "merge_gate_policy" not in self.model_fields_set:
            self.merge_gate_policy.mode = self.merge_gate
        elif "merge_gate_policy" in self.model_fields_set and "merge_gate" not in self.model_fields_set:
            self.merge_gate = _map_merge_gate_mode_to_legacy(self.merge_gate_policy.mode)
        return self


# Keys accepted at the top level besides RepoConfig fields (CodeRabbit-style
# nesting hoisted by `_hoist_nested_reviews`, plus harmless metadata).
_EXTRA_TOP_LEVEL_KEYS = frozenset({"reviews", "version", "language", "$schema", "yaml-language-server"})
_NESTED_REVIEW_KEYS = ("profile", "path_filters", "path_instructions", "auto_review")


def _suggest(key: str, candidates: list[str]) -> str:
    close = difflib.get_close_matches(key, candidates, n=1, cutoff=0.75)
    return f" (did you mean `{close[0]}`?)" if close else ""


def _warn_model_subkeys(prefix: str, value: dict[str, Any], annotation: Any, out: list[str]) -> None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        sub_known = sorted(annotation.model_fields)
        for sub_key, sub_val in value.items():
            sub_s = str(sub_key)
            if sub_s not in annotation.model_fields:
                out.append(
                    f"Unknown key `{prefix}.{sub_s}` was ignored{_suggest(sub_s, sub_known)}."
                )
            elif isinstance(sub_val, dict):
                _warn_model_subkeys(
                    f"{prefix}.{sub_s}",
                    sub_val,
                    annotation.model_fields[sub_s].annotation,
                    out,
                )


def config_warnings(data: Any) -> list[str]:
    """Report keys `RepoConfig` would silently drop (``extra="ignore"``).

    The schema stays lenient so one typo never discards a whole config, but
    every unknown key is surfaced to the maintainer instead of vanishing.
    """
    if not isinstance(data, dict):
        return []
    out: list[str] = []
    fields = RepoConfig.model_fields
    top_known = sorted(set(fields) | _EXTRA_TOP_LEVEL_KEYS)
    reviews_known = sorted(_NESTED_REVIEW_KEYS)
    for key, value in data.items():
        key_s = str(key)
        if key_s not in fields and key_s not in _EXTRA_TOP_LEVEL_KEYS:
            out.append(f"Unknown config key `{key_s}` was ignored{_suggest(key_s, top_known)}.")
            continue
        if key_s == "reviews" and isinstance(value, dict):
            for sub_key, sub_val in value.items():
                sub_s = str(sub_key)
                if sub_s not in _NESTED_REVIEW_KEYS:
                    out.append(
                        f"Unknown key `reviews.{sub_s}` was ignored{_suggest(sub_s, reviews_known)}."
                    )
                elif isinstance(sub_val, dict):
                    _warn_model_subkeys(f"reviews.{sub_s}", sub_val, fields[sub_s].annotation, out)
            continue
        if key_s == "merge_gate" and isinstance(value, dict):
            _warn_model_subkeys("merge_gate", value, MergeGatePolicyConfig, out)
            continue
        if key_s not in fields or not isinstance(value, dict):
            continue
        _warn_model_subkeys(key_s, value, fields[key_s].annotation, out)
    checks = data.get("pre_merge_checks")
    if isinstance(checks, list):
        known = sorted(set(PreMergeCheck.model_fields) | {"title", "description"})
        for idx, item in enumerate(checks):
            if isinstance(item, dict):
                for sub in item:
                    if str(sub) not in known:
                        out.append(
                            f"Unknown key `pre_merge_checks[{idx}].{sub}` was ignored{_suggest(str(sub), known)}."
                        )
    return out[:20]


def translate_coderabbit(data: Any) -> tuple[dict[str, Any], list[str]]:
    """Translate a `.coderabbit.yaml` mapping into `.pragent.yaml` shape.

    Supported: ``reviews.profile``, ``reviews.path_filters``,
    ``reviews.path_instructions``, ``reviews.auto_review`` (``enabled``,
    ``drafts``, ``base_branches``, ``ignore_title_keywords``),
    ``reviews.pre_merge_checks.custom_checks`` (``mode: off`` dropped),
    ``reviews.auto_apply_labels``, ``reviews.request_changes_workflow`` and
    ``chat.auto_reply``. Anything else is reported, never silently dropped.
    """
    if not isinstance(data, dict):
        return {}, ["`.coderabbit.yaml` root is not a mapping; ignored."]
    out: dict[str, Any] = {}
    notes: list[str] = []
    reviews = data.get("reviews") if isinstance(data.get("reviews"), dict) else {}
    profile = reviews.get("profile")
    if profile in ("chill", "assertive"):
        out["profile"] = profile
    if "path_filters" in reviews:
        out["path_filters"] = reviews["path_filters"]
    if isinstance(reviews.get("path_instructions"), list):
        out["path_instructions"] = reviews["path_instructions"]
    auto = reviews.get("auto_review")
    if isinstance(auto, dict):
        auto_handled = ("enabled", "drafts", "base_branches", "ignore_title_keywords")
        out["auto_review"] = {k: auto[k] for k in auto_handled if k in auto}
        auto_ignored = sorted(str(k) for k in auto if str(k) not in auto_handled)
        if auto_ignored:
            notes.append(
                "CodeRabbit `reviews.auto_review` keys with no PR Agent equivalent were ignored: "
                + ", ".join(f"`{k}`" for k in auto_ignored[:15]) + "."
            )
    pmc = reviews.get("pre_merge_checks")
    if isinstance(pmc, dict) and isinstance(pmc.get("custom_checks"), list):
        checks: list[dict[str, Any]] = []
        for item in pmc["custom_checks"]:
            if not isinstance(item, dict):
                continue
            mode = str(item.get("mode") or "warning").strip().lower()
            if mode == "off":
                continue
            checks.append({
                "name": item.get("name"),
                "instructions": item.get("instructions") or item.get("name"),
                "mode": "error" if mode == "error" else "warning",
            })
        out["pre_merge_checks"] = checks
    if isinstance(pmc, dict):
        builtin = sorted(str(k) for k in pmc if str(k) != "custom_checks")
        if builtin:
            notes.append(
                "CodeRabbit built-in pre-merge checks are not supported and were ignored: "
                + ", ".join(f"`{k}`" for k in builtin) + "."
            )
    if isinstance(reviews.get("auto_apply_labels"), bool):
        out["labels"] = {"enabled": True, "auto_apply": reviews["auto_apply_labels"]}
    if reviews.get("request_changes_workflow") is True:
        out["review_decision"] = {"approve_when_clean": True, "request_changes_on_blocking": True}
    chat = data.get("chat")
    if isinstance(chat, dict):
        if isinstance(chat.get("auto_reply"), bool):
            out["chat"] = {"enabled": chat["auto_reply"]}
        chat_ignored = sorted(str(k) for k in chat if str(k) != "auto_reply")
        if chat_ignored:
            notes.append(
                "CodeRabbit `chat` keys with no PR Agent equivalent were ignored: "
                + ", ".join(f"`{k}`" for k in chat_ignored[:15]) + "."
            )
    top_handled = {"reviews", "chat", "$schema", "yaml-language-server"}
    top_ignored = sorted(str(k) for k in data if str(k) not in top_handled)
    if top_ignored:
        notes.append(
            "CodeRabbit top-level keys with no PR Agent equivalent were ignored: "
            + ", ".join(f"`{k}`" for k in top_ignored[:15]) + "."
        )
    handled = {
        "profile", "path_filters", "path_instructions", "auto_review", "pre_merge_checks",
        "auto_apply_labels", "request_changes_workflow",
    }
    ignored = sorted(str(k) for k in reviews if str(k) not in handled)
    if ignored:
        notes.append(
            "CodeRabbit `reviews` keys with no PR Agent equivalent were ignored: "
            + ", ".join(f"`{k}`" for k in ignored[:15]) + "."
        )
    return out, notes


# ---------------------------------------------------------------------------
# Pure-Python YAML subset parser & YAML exporter (zero external deps)
# ---------------------------------------------------------------------------


def _strip_yaml_comment(line: str) -> str:
    """Strip unquoted `# ...` comments from a single YAML line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    """Split comma-separated flow sequence/mapping items respecting quotes and nesting."""
    items: list[str] = []
    cur: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for ch in inner:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_double and ch == "\\":
            cur.append(ch)
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            cur.append(ch)
        elif ch == '"' and not in_single:
            in_double = not in_double
            cur.append(ch)
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
                cur.append(ch)
            elif ch in "]}":
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == "," and depth == 0:
                items.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _find_mapping_colon(text: str) -> int:
    """Index of the first unquoted `:` that separates a YAML key from its value, or -1."""
    in_single = False
    in_double = False
    escaped = False
    depth = 0
    for idx, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0:
                if idx + 1 == len(text) or text[idx + 1].isspace():
                    return idx
    return -1


_DOUBLE_ESCAPE_MAP = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
_DOUBLE_ESCAPE_RE = re.compile(r'\\(["\\nrt])')


def _unescape_double_quoted(inner: str) -> str:
    """Decode YAML double-quoted escapes in a single pass so `\\\\n` becomes `\\n`."""
    return _DOUBLE_ESCAPE_RE.sub(lambda m: _DOUBLE_ESCAPE_MAP[m.group(1)], inner)


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_flow_items(inner)]
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out: dict[str, Any] = {}
        for item in _split_flow_items(inner):
            cidx = _find_mapping_colon(item)
            if cidx == -1:
                raise ValueError(f"invalid flow mapping entry: {item!r}")
            k = str(_parse_scalar(item[:cidx]))
            if k in out:
                raise ValueError(f"duplicate YAML key in flow mapping: {k!r}")
            v = _parse_scalar(item[cidx + 1:])
            out[k] = v
        return out
    if (val.startswith('"') and val.endswith('"') and len(val) >= 2):
        return _unescape_double_quoted(val[1:-1])
    if (val.startswith("'") and val.endswith("'") and len(val) >= 2):
        return val[1:-1].replace("''", "'")

    low = val.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?[0-9]+", val):
        try:
            return int(val)
        except ValueError:
            pass
    if re.fullmatch(r"[+-]?[0-9]+\.[0-9]+", val):
        try:
            return float(val)
        except ValueError:
            pass
    return val


def parse_yaml_subset(text: str) -> dict[str, Any]:
    """Pure-Python YAML subset parser supporting mappings, sequences, flow syntax,
    nested lists of mappings, and `|`/`>` block scalars."""
    if len(text.encode("utf-8", errors="ignore")) > _MAX_CONFIG_BYTES:
        raise ValueError("YAML config exceeds size limit")

    raw_lines = text.splitlines()
    # Keep (indent, stripped_content, raw_line) for non-blank/non-comment lines
    # while preserving original raw_lines for multiline block scalars.
    n = len(raw_lines)

    def _next_significant(idx: int) -> int:
        while idx < n:
            cleaned = _strip_yaml_comment(raw_lines[idx])
            stripped = cleaned.lstrip(" ")
            if stripped and stripped != "---" and stripped != "...":
                return idx
            idx += 1
        return n

    def _indent_of(line: str) -> int:
        if "\t" in line[: len(line) - len(line.lstrip())]:
            raise ValueError("tabs are not allowed for YAML indentation")
        return len(line) - len(line.lstrip(" "))

    def _parse_block_scalar(start_idx: int, parent_indent: int, style: str) -> tuple[str, int]:
        fold = style.startswith(">")
        chomp = style[1:] if len(style) > 1 else ""
        lines: list[str] = []
        block_indent: int | None = None
        i = start_idx
        while i < n:
            raw = raw_lines[i]
            if not raw.strip():
                lines.append("")
                i += 1
                continue
            ind = _indent_of(raw)
            if ind <= parent_indent:
                break
            if block_indent is None:
                block_indent = ind
            if ind < block_indent:
                break
            lines.append(raw[block_indent:])
            i += 1
        # Trim trailing empty lines according to chomp mode
        while lines and lines[-1] == "":
            lines.pop()
        if fold:
            joined = " ".join(part if part else "\n" for part in lines).replace(" \n ", "\n")
        else:
            joined = "\n".join(lines)
        if chomp != "-" and joined and not joined.endswith("\n"):
            joined += "\n"
        return joined, i

    def _parse_node(idx: int, min_indent: int) -> tuple[Any, int]:
        idx = _next_significant(idx)
        if idx >= n:
            return {}, idx
        line = _strip_yaml_comment(raw_lines[idx])
        indent = _indent_of(line)
        if indent < min_indent:
            return None, idx
        stripped = line[indent:]
        if stripped == "-" or stripped.startswith("- "):
            return _parse_list(idx, indent)
        if stripped.startswith("{") and stripped.endswith("}"):
            val = _parse_scalar(stripped)
            if isinstance(val, dict):
                return val, idx + 1
        return _parse_mapping(idx, indent)

    def _parse_list(idx: int, list_indent: int) -> tuple[list[Any], int]:
        out: list[Any] = []
        while True:
            idx = _next_significant(idx)
            if idx >= n:
                break
            line = _strip_yaml_comment(raw_lines[idx])
            indent = _indent_of(line)
            if indent < list_indent:
                break
            if indent > list_indent:
                raise ValueError(f"unexpected indentation in YAML list at line {idx + 1}")
            stripped = line[indent:]
            if not (stripped == "-" or stripped.startswith("- ")):
                break
            rest = stripped[1:].lstrip(" ")
            item_indent = indent + 2
            if not rest:
                val, idx = _parse_node(idx + 1, indent + 1)
                out.append(val)
                continue
            # Check if inline mapping on the `- key: val` line
            cidx = _find_mapping_colon(rest)
            if cidx != -1 and not rest.startswith(("{", "[", '"', "'")):
                item_dict: dict[str, Any] = {}
                key = str(_parse_scalar(rest[:cidx]))
                val_raw = rest[cidx + 1:].strip()
                if val_raw in ("|", "|-", ">", ">-"):
                    val, idx = _parse_block_scalar(idx + 1, indent, val_raw)
                elif not val_raw:
                    nxt = _next_significant(idx + 1)
                    if nxt < n and _indent_of(_strip_yaml_comment(raw_lines[nxt])) >= item_indent:
                        val, idx = _parse_node(nxt, item_indent)
                    else:
                        val = None
                        idx += 1
                else:
                    val = _parse_scalar(val_raw)
                    idx += 1
                item_dict[key] = val
                # Read remaining keys of this mapping at indent >= item_indent
                nxt = _next_significant(idx)
                if nxt < n:
                    nxt_line = _strip_yaml_comment(raw_lines[nxt])
                    nxt_ind = _indent_of(nxt_line)
                    nxt_stripped = nxt_line[nxt_ind:]
                    if nxt_ind >= item_indent and not (nxt_stripped == "-" or nxt_stripped.startswith("- ")):
                        extra, idx = _parse_mapping(nxt, nxt_ind)
                        for ek, ev in extra.items():
                            if ek in item_dict:
                                raise ValueError(f"duplicate YAML key in sequence mapping: {ek!r}")
                            item_dict[ek] = ev
                out.append(item_dict)
            else:
                out.append(_parse_scalar(rest))
                idx += 1
        return out, idx

    def _parse_mapping(idx: int, map_indent: int) -> tuple[dict[str, Any], int]:
        out: dict[str, Any] = {}
        while True:
            idx = _next_significant(idx)
            if idx >= n:
                break
            line = _strip_yaml_comment(raw_lines[idx])
            indent = _indent_of(line)
            if indent < map_indent:
                break
            if indent > map_indent:
                raise ValueError(f"unexpected indentation in YAML mapping at line {idx + 1}")
            stripped = line[indent:]
            if stripped == "-" or stripped.startswith("- "):
                break
            cidx = _find_mapping_colon(stripped)
            if cidx == -1:
                raise ValueError(f"expected `key: value` at line {idx + 1}: {stripped!r}")
            key = str(_parse_scalar(stripped[:cidx]))
            if key in out:
                raise ValueError(f"duplicate YAML key at line {idx + 1}: {key!r}")
            val_raw = stripped[cidx + 1:].strip()
            if val_raw in ("|", "|-", ">", ">-"):
                val, idx = _parse_block_scalar(idx + 1, map_indent, val_raw)
                out[key] = val
            elif not val_raw:
                nxt = _next_significant(idx + 1)
                if nxt < n:
                    nxt_line = _strip_yaml_comment(raw_lines[nxt])
                    nxt_ind = _indent_of(nxt_line)
                    nxt_stripped = nxt_line[nxt_ind:]
                    if nxt_ind > map_indent or (
                        nxt_ind == map_indent and (nxt_stripped == "-" or nxt_stripped.startswith("- "))
                    ):
                        val, idx = _parse_node(nxt, nxt_ind)
                        out[key] = val
                        continue
                out[key] = None
                idx += 1
            else:
                out[key] = _parse_scalar(val_raw)
                idx += 1
        return out, idx

    root, next_idx = _parse_node(0, 0)
    trailing = _next_significant(next_idx)
    if trailing < n:
        raise ValueError(f"unexpected trailing YAML content at line {trailing + 1}")
    if root is None:
        return {}
    if not isinstance(root, dict):
        raise ValueError("top-level YAML document must be a mapping")
    return root


def _load_with_pyyaml(text: str) -> Any:
    """Parse YAML using PyYAML with YAML 1.2 boolean resolution (`true`/`false`
    only, so `merge_gate: off` stays string `'off'`) and strict duplicate-key
    rejection."""
    import yaml  # type: ignore

    class _StrictConfigLoader(yaml.SafeLoader):
        pass

    # Clone resolver table and restrict boolean implicit resolution to YAML 1.2
    # (`true`/`false` only), matching `parse_yaml_subset`.
    _StrictConfigLoader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
        for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    _bool_re = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
    for ch in ("t", "T", "f", "F"):
        _StrictConfigLoader.yaml_implicit_resolvers.setdefault(ch, []).append(
            ("tag:yaml.org,2002:bool", _bool_re)
        )

    def _construct_unique_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, but found {node.id}",
                node.start_mark,
            )
        seen_explicit: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = loader.construct_object(key_node, deep=deep)
            try:
                dup = key in seen_explicit
            except TypeError:
                dup = False
            if dup:
                raise ValueError(f"duplicate YAML key: {key!r}")
            try:
                seen_explicit.add(key)
            except TypeError:
                pass
        loader.flatten_mapping(node)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    _StrictConfigLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
    )
    return yaml.load(text, Loader=_StrictConfigLoader)  # nosec B506 - SafeLoader subclass


def _validate_repo_config_with_visual_isolation(
    data: dict[str, Any], *, warnings: list[str]
) -> RepoConfig:
    """Validate RepoConfig while isolating invalid visual_verification so non-visual policy survives."""
    try:
        return RepoConfig.model_validate(data).with_warnings(warnings)
    except ValidationError as exc:
        errs = exc.errors()
        visual_errs = [e for e in errs if e.get("loc") and e["loc"][0] == "visual_verification"]
        non_visual_errs = [e for e in errs if not (e.get("loc") and e["loc"][0] == "visual_verification")]
        if not visual_errs or non_visual_errs:
            raise
        cleaned = {k: v for k, v in data.items() if k != "visual_verification"}
        cfg = RepoConfig.model_validate(cleaned)
        detail = "; ".join(
            f"{'.'.join(str(p) for p in e['loc'])}: {e.get('msg', 'invalid')}"
            for e in visual_errs[:3]
        )
        cfg._invalid_visual = True
        cfg._visual_error = detail
        return cfg.with_warnings([*warnings, f"Invalid visual_verification config: {detail}"])


def parse_pragent_yaml(text: str, *, use_pyyaml: bool = True, coderabbit: bool = False) -> RepoConfig:
    """Parse `.pragent.yaml` text into a validated `RepoConfig`.

    With ``coderabbit=True`` the text is a `.coderabbit.yaml` and is translated
    first. Unknown keys are reported on ``RepoConfig.warnings``.

    Uses a strict `yaml.SafeLoader` subclass (YAML 1.2 booleans + duplicate-key
    rejection) when PyYAML is available and `use_pyyaml=True`, falling back to
    the pure-Python YAML subset parser otherwise.
    """
    if len(text.encode("utf-8", errors="ignore")) > _MAX_CONFIG_BYTES:
        raise ValueError("repo config exceeds maximum allowed size")
    data: Any = None
    parsed_with_pyyaml = False
    if use_pyyaml:
        try:
            data = _load_with_pyyaml(text)
            parsed_with_pyyaml = True
        except ImportError:
            parsed_with_pyyaml = False
    if not parsed_with_pyyaml:
        data = parse_yaml_subset(text)
    if data is None:
        return RepoConfig()
    if not isinstance(data, dict):
        raise ValueError("`.pragent.yaml` root must be a YAML mapping")
    if coderabbit:
        translated, notes = translate_coderabbit(data)
        return _validate_repo_config_with_visual_isolation(
            translated, warnings=["Configuration translated from `.coderabbit.yaml`.", *notes]
        )
    return _validate_repo_config_with_visual_isolation(data, warnings=config_warnings(data))


# ---------------------------------------------------------------------------
# YAML renderer
# ---------------------------------------------------------------------------

_YAML_SPECIAL_RE = re.compile(r"[:#\[\]{},&*!|>?%@`'\"\\\n\r\t]")
_YAML_BOOL_LIKE = frozenset({"true", "false", "null", "yes", "no", "on", "off", "~"})


def _yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    if (
        not s
        or s != s.strip()
        or s.lower() in _YAML_BOOL_LIKE
        or _YAML_SPECIAL_RE.search(s)
        or re.fullmatch(r"[+-]?[0-9]+(\.[0-9]+)?", s)
        or s.startswith("-")
    ):
        escaped = (
            s.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    return s


def _emit_yaml_lines(obj: Any, indent: int = 0) -> list[str]:
    pad = " " * indent
    lines: list[str] = []
    if isinstance(obj, dict):
        if not obj:
            return [f"{pad}{{}}"]
        for key, val in obj.items():
            k = _yaml_scalar(str(key))
            if isinstance(val, dict):
                if not val:
                    lines.append(f"{pad}{k}: {{}}")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.extend(_emit_yaml_lines(val, indent + 2))
            elif isinstance(val, list):
                if not val:
                    lines.append(f"{pad}{k}: []")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.extend(_emit_yaml_lines(val, indent + 2))
            elif isinstance(val, str) and "\n" in val:
                lines.append(f"{pad}{k}: |-")
                for sub in val.splitlines():
                    lines.append(f"{pad}  {sub}")
            else:
                lines.append(f"{pad}{k}: {_yaml_scalar(val)}")
        return lines
    if isinstance(obj, list):
        if not obj:
            return [f"{pad}[]"]
        for item in obj:
            if isinstance(item, dict) and item:
                entries = list(item.items())
                first_k, first_v = entries[0]
                fk = _yaml_scalar(str(first_k))
                if isinstance(first_v, (dict, list)) and first_v:
                    lines.append(f"{pad}- {fk}:")
                    lines.extend(_emit_yaml_lines(first_v, indent + 4))
                else:
                    lines.append(f"{pad}- {fk}: {_yaml_scalar(first_v)}")
                for rest_k, rest_v in entries[1:]:
                    rk = _yaml_scalar(str(rest_k))
                    if isinstance(rest_v, (dict, list)) and rest_v:
                        lines.append(f"{pad}  {rk}:")
                        lines.extend(_emit_yaml_lines(rest_v, indent + 4))
                    elif isinstance(rest_v, str) and "\n" in rest_v:
                        lines.append(f"{pad}  {rk}: |-")
                        for sub in rest_v.splitlines():
                            lines.append(f"{pad}    {sub}")
                    else:
                        lines.append(f"{pad}  {rk}: {_yaml_scalar(rest_v)}")
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_yaml_scalar(obj)}"]


def render_pragent_yaml(config_dict: dict[str, Any] | RepoConfig) -> str:
    """Export a clean, deterministic `.pragent.yaml` string.

    Only explicitly configured fields (including nested fields) are emitted so
    omitted settings continue inheriting from the agent configuration after
    export and re-import.
    """
    if isinstance(config_dict, RepoConfig):
        raw = config_dict.model_dump(exclude_unset=True)
    else:
        raw = RepoConfig.model_validate(config_dict or {}).model_dump(exclude_unset=True)

    # Export structured Section 21 merge_gate policy under `merge_gate:` so
    # round-tripping preserves both legacy string and structured dict shapes.
    if "merge_gate_policy" in raw:
        policy_export = dict(raw.pop("merge_gate_policy"))
        if isinstance(raw.get("merge_gate"), str) and "mode" not in policy_export:
            policy_export["mode"] = raw["merge_gate"]
        raw["merge_gate"] = policy_export

    field_order = (
        "profile",
        "workflow",
        "merge_gate",
        "workflow_gate",
        "score_threshold",
        "auto_review",
        "external_reviews",
        "path_filters",
        "path_instructions",
        "memory",
        "chat",
        "labels",
        "review_decision",
        "pre_merge_checks",
        "tools",
        "specialists",
        "verification",
        "repair",
        "dependencies",
        "weights",
    )
    ordered: dict[str, Any] = {k: raw[k] for k in field_order if k in raw}
    header = "# PR Agent repository configuration (read from base branch only)\n"
    if not ordered:
        return header + "{}\n"
    return header + "\n".join(_emit_yaml_lines(ordered)) + "\n"


# ---------------------------------------------------------------------------
# GitHub base-branch loader with Redis blob-SHA caching
# ---------------------------------------------------------------------------


def _cached_config(cached: dict[str, Any]) -> RepoConfig:
    warnings = cached["warnings"]
    cfg = RepoConfig.model_validate(cached["config"]).with_warnings([str(w) for w in warnings])
    cfg._source_filename = cached["path"]
    cfg._invalid_visual = bool(cached.get("invalid_visual"))
    raw_err = cached.get("visual_error")
    cfg._visual_error = str(raw_err) if raw_err else None
    return cfg


async def load_repo_config_with_source(
    repo: str,
    base_ref: str,
    github_token: str,
    *,
    client: Any = None,
    use_absent_cache: bool = False,
) -> tuple[RepoConfig, str]:
    """Fetch `.pragent.yaml` or `.pragent.yml` from `base_ref` ONLY.

    Cached in Redis at `datamodel.repo_config_key(repo)` keyed by GitHub blob SHA.
    Returns `(RepoConfig, source)` where `source` is `"repo"` or `"default"`.
    Never reads from the PR head branch and never raises on malformed user config.

    A ref with no config file is remembered for ``REPO_CONFIG_ABSENT_TTL_S``.
    Hot paths (readiness, draft checks) pass ``use_absent_cache=True`` to skip
    the re-probe; reviews always look again so a newly added file is honoured.
    """
    if not github_token or not base_ref:
        return RepoConfig(), "default"
    try:
        repo = safe_repo(repo)
        base_ref = safe_git_ref(base_ref)
    except UnsafeSandboxInput:
        log.warning("review.config: unsafe repo/base_ref; using defaults")
        return RepoConfig(), "default"

    cache_key = dm.repo_config_key(repo)
    absent_key = dm.repo_config_absent_key(repo, base_ref)
    probe_key = dm.repo_config_probe_key(repo, base_ref)
    generation = None
    try:
        if use_absent_cache and store.rget(absent_key):
            return RepoConfig(), "default"
        generation = await store.arget(probe_key)
        if generation is None:
            candidate = uuid.uuid4().hex
            if await store.arset(probe_key, candidate, ex=REPO_CONFIG_ABSENT_TTL_S, nx=True):
                generation = candidate
            else:
                generation = await store.arget(probe_key)
    except Exception as exc:
        log.debug("review.config: absent-cache lookup failed for %s (%s)", repo, type(exc).__name__)
    cached = store.rget_json(cache_key)
    cached_dict = cached if isinstance(cached, dict) and isinstance(cached.get("warnings"), list) else {}
    all_absent = True

    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {github_token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    own = client is None
    client = client or gh_http.client(timeout=15.0)
    try:
        for filename in ALL_CONFIG_FILENAMES:
            req_headers = dict(headers)
            if (
                cached_dict.get("path") == filename
                and cached_dict.get("ref") == base_ref
                and cached_dict.get("sha")
            ):
                req_headers["If-None-Match"] = f'"{cached_dict["sha"]}"'
            try:
                resp = await client.get(
                    f"{GITHUB_API}/repos/{repo}/contents/{filename}",
                    headers=req_headers,
                    params={"ref": base_ref},
                )
            except Exception as exc:
                log.warning("review.config: failed fetching %s for %s (%s)", filename, repo, type(exc).__name__)
                return RepoConfig(), "default"

            if resp.status_code in (200, 304):
                try:
                    await asyncio.to_thread(store.rdelete, absent_key, probe_key)
                except Exception as exc:
                    log.debug("review.config: could not clear absent cache for %s (%s)", repo, type(exc).__name__)

            if resp.status_code == 304 and isinstance(cached_dict.get("config"), dict):
                try:
                    return _cached_config(cached_dict), "repo"
                except Exception:
                    return RepoConfig(), "default"

            if resp.status_code == 404:
                continue
            all_absent = False
            if resp.status_code != 200:
                log.warning("review.config: GitHub returned HTTP %s for %s/%s@%s", resp.status_code, repo, filename, base_ref)
                return RepoConfig(), "default"

            payload = resp.json()
            if not isinstance(payload, dict):
                return RepoConfig(), "default"

            blob_sha = str(payload.get("sha") or "").strip()
            if (
                blob_sha
                and cached_dict.get("sha") == blob_sha
                and cached_dict.get("path") == filename
                and isinstance(cached_dict.get("config"), dict)
            ):
                try:
                    return _cached_config(cached_dict), "repo"
                except Exception as exc:
                    log.debug("review.config: cached config invalid for %s (%s); reloading", repo, type(exc).__name__)

            encoded = payload.get("content")
            if not isinstance(encoded, str):
                return RepoConfig(), "default"
            try:
                raw_bytes = base64.b64decode(encoded)
                if len(raw_bytes) > _MAX_CONFIG_BYTES:
                    log.warning("review.config: %s in %s exceeds size limit; ignoring", filename, repo)
                    return RepoConfig(), "default"
                yaml_text = raw_bytes.decode("utf-8")
                parsed = parse_pragent_yaml(yaml_text, coderabbit=filename in CODERABBIT_FILENAMES)
            except Exception as exc:
                log.warning("review.config: invalid %s in %s@%s (%s); using defaults", filename, repo, base_ref, exc)
                fallback = RepoConfig()
                if isinstance(exc, ValidationError) and any(e["loc"] == ("workflow_gate",) for e in exc.errors()):
                    # Invalid policy must reach gate_mode, even when the rest falls back to defaults.
                    fallback._invalid_gate = True
                return fallback, "default"

            # Store only the fields that were explicitly present (plus full validated dict
            # via exclude_unset=False? Preserve `explicit_fields` so merge knows what was set).
            stored = {
                "sha": blob_sha,
                "path": filename,
                "ref": base_ref,
                "config": parsed.model_dump(exclude_unset=True),
                "warnings": parsed.warnings,
                "invalid_visual": parsed._invalid_visual,
                "visual_error": parsed._visual_error,
            }
            try:
                store.rset_json(cache_key, stored, ex=REPO_CONFIG_TTL_S)
            except Exception as exc:
                log.warning("review.config: could not cache config for %s (%s)", repo, exc)
            parsed._source_filename = filename
            return parsed, "repo"
    finally:
        if own and hasattr(client, "aclose"):
            await client.aclose()

    if all_absent and generation is not None:
        try:
            # Invalidation removes the generation and marker atomically.
            # A probe that started before it cannot restore stale absence.
            await asyncio.to_thread(
                store.rcommit_if_lock_held, probe_key, generation,
                [(absent_key, "1", REPO_CONFIG_ABSENT_TTL_S)],
            )
        except Exception as exc:
            log.debug("review.config: could not cache absent config for %s (%s)", repo, type(exc).__name__)
    return RepoConfig(), "default"


async def load_repo_config(
    repo: str,
    base_ref: str,
    github_token: str,
    *,
    client: Any = None,
    use_absent_cache: bool = False,
) -> RepoConfig:
    """Fetch `.pragent.yaml`/`.pragent.yml` from the PR's base branch only."""
    cfg, _ = await load_repo_config_with_source(
        repo, base_ref, github_token, client=client, use_absent_cache=use_absent_cache
    )
    return cfg


# ---------------------------------------------------------------------------
# Merging AgentConfig v2 + RepoConfig + helper checks
# ---------------------------------------------------------------------------


def merge_agent_and_repo_config(
    agent_config: dict[str, Any] | BaseModel | None,
    repo_config: RepoConfig | dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge AgentConfig v2 settings with `.pragent.yaml` (safe defaults when absent).

    Precedence:
    - Fields explicitly set in `.pragent.yaml` (`repo_config.model_fields_set`) take
      precedence over AgentConfig defaults so repo maintainers stay in control.
    - Fields omitted in `.pragent.yaml` inherit from `agent_config`, then safe defaults.
    - `path_instructions` and `tools` from both sources are combined and deduplicated.
    """
    if isinstance(agent_config, BaseModel):
        agent: dict[str, Any] = agent_config.model_dump()
    elif isinstance(agent_config, dict):
        agent = dict(agent_config)
    else:
        agent = {}

    if repo_config is None:
        rc = RepoConfig()
        repo_set: set[str] = set()
    elif isinstance(repo_config, RepoConfig):
        rc = repo_config
        repo_set = set(rc.model_fields_set)
    elif isinstance(repo_config, dict):
        rc = RepoConfig.model_validate(repo_config)
        repo_set = set(rc.model_fields_set)
    else:
        rc = RepoConfig()
        repo_set = set()

    def _pick(field_name: str, agent_val: Any, repo_val: Any, default: Any) -> Any:
        if field_name in repo_set:
            return repo_val
        if agent_val is not None:
            return agent_val
        return default

    profile = _pick("profile", agent.get("profile"), rc.profile, "chill")
    if profile not in ("chill", "assertive"):
        profile = "chill"

    merge_gate = _pick("merge_gate", agent.get("merge_gate"), rc.merge_gate, "advisory")
    if merge_gate not in ("off", "advisory", "required"):
        merge_gate = "advisory"

    raw_threshold = _pick("score_threshold", agent.get("score_threshold"), rc.score_threshold, 85)
    try:
        score_threshold = max(0, min(100, int(raw_threshold)))
    except (TypeError, ValueError):
        score_threshold = 85

    memory_enabled = (
        rc.memory.enabled
        if ("memory" in repo_set and "enabled" in rc.memory.model_fields_set)
        else (agent.get("memory_enabled") if agent.get("memory_enabled") is not None else True)
    )
    chat_enabled = (
        rc.chat.enabled
        if ("chat" in repo_set and "enabled" in rc.chat.model_fields_set)
        else (agent.get("chat_enabled") if agent.get("chat_enabled") is not None else True)
    )

    # Combine path_instructions from agent + repo without duplicates
    combined_instructions: list[dict[str, str]] = []
    seen_instr: set[tuple[str, str]] = set()
    for source_list in (agent.get("path_instructions") or [], rc.path_instructions):
        for item in source_list:
            if isinstance(item, PathInstruction):
                pat, instr = item.path.strip(), item.instructions.strip()
            elif isinstance(item, dict):
                pat = str(item.get("path") or "").strip()
                instr = str(item.get("instructions") or "").strip()
            else:
                continue
            if pat and instr and (pat, instr) not in seen_instr:
                seen_instr.add((pat, instr))
                combined_instructions.append({"path": pat, "instructions": instr})

    # Combine tools from agent + repo without duplicates
    combined_tools: list[str] = []
    seen_tools: set[str] = set()
    for t in list(agent.get("tools") or []) + list(rc.tools):
        ts = str(t or "").strip().lower()
        if ts and _TOOL_RE.fullmatch(ts) and ts not in seen_tools:
            seen_tools.add(ts)
            combined_tools.append(ts)

    specialists_merged: dict[str, Any] = {
        "enabled": bool(rc.specialists.enabled),
        "max_passes": int(rc.specialists.max_passes),
        "roles": list(rc.specialists.roles),
    }
    if "specialists" in repo_set:
        if "dynamic_selection" in rc.specialists.model_fields_set:
            specialists_merged["dynamic_selection"] = bool(rc.specialists.dynamic_selection)
        if "independent_validation" in rc.specialists.model_fields_set:
            specialists_merged["independent_validation"] = bool(rc.specialists.independent_validation)

    return {
        "id": str(agent.get("id") or ""),
        "name": str(agent.get("name") or agent.get("id") or "pr-agent"),
        "system_prompt": str(agent.get("system_prompt") or "").strip(),
        "runtime_mode": str(agent.get("runtime_mode") or "review_only"),
        "autofix": str(agent.get("autofix") or "suggest"),
        "profile": profile,
        "merge_gate": merge_gate,
        "merge_gate_policy": rc.merge_gate_policy.model_dump(),
        "required_approvals": int(rc.merge_gate_policy.require_approvals),
        "require_approval": bool(agent.get("require_approval", False) or int(rc.merge_gate_policy.require_approvals) > 0),
        "workflow_gate": "invalid" if rc._invalid_gate else (rc.workflow_gate if "workflow_gate" in repo_set else agent.get("workflow_gate")),
        "workflow": rc.workflow.model_dump(),
        "external_reviews": rc.external_reviews.model_dump(),
        "verification": rc.verification.model_dump(),
        "repair": rc.repair.model_dump(),
        "dependencies": rc.dependencies.model_dump(),
        "score_threshold": score_threshold,
        "memory_enabled": bool(memory_enabled),
        "memory": {
            "enabled": bool(memory_enabled),
            "auto_approve": bool(rc.memory.auto_approve),
            "learning_enabled": bool(rc.memory.learning_enabled),
            "cross_repo": rc.memory.cross_repo.model_dump(),
        },
        "chat_enabled": bool(chat_enabled),
        "chat": {"enabled": bool(chat_enabled)},
        "labels": rc.labels.model_dump(),
        "review_decision": rc.review_decision.model_dump(),
        "config_warnings": rc.warnings,
        "auto_review": rc.auto_review.model_dump(),
        "path_filters": rc.path_filters.model_dump(),
        "path_instructions": combined_instructions[:50],
        "pre_merge_checks": [c.model_dump() for c in rc.pre_merge_checks],
        "tools": combined_tools[:20],
        "specialists": specialists_merged,
        "weights": dict(rc.weights),
        "merge_weights": dict(rc.weights),
    }


def filter_paths_by_config(paths: list[str], path_filters: PathFilters | dict[str, Any] | None) -> list[str]:
    """Filter repo paths according to `path_filters` (include globs then exclude globs)."""
    if not path_filters:
        return list(paths)
    pf = path_filters if isinstance(path_filters, PathFilters) else PathFilters.model_validate(path_filters)
    out: list[str] = []
    for path in paths:
        if pf.include and not any(_glob_matches(path, pat) for pat in pf.include):
            continue
        if pf.exclude and any(_glob_matches(path, pat) for pat in pf.exclude):
            continue
        out.append(path)
    return out


def should_auto_review(pr_meta: dict[str, Any], merged_config: dict[str, Any]) -> tuple[bool, str]:
    """Check `auto_review` config (`enabled`, `drafts`, `base_branches`, `ignore_title_keywords`)."""
    ar = merged_config.get("auto_review") if isinstance(merged_config.get("auto_review"), dict) else {}
    if ar.get("enabled") is False:
        return False, "auto_review disabled in repo config"
    if pr_meta.get("draft") and not ar.get("drafts", False):
        return False, "draft PR skipped by auto_review.drafts=false"
    base_branches = ar.get("base_branches") or []
    base_ref = str(pr_meta.get("base_ref") or "").strip()
    if base_branches and base_ref:
        if not any(_glob_matches(base_ref, str(pat)) for pat in base_branches):
            return False, f"base branch '{base_ref}' not in auto_review.base_branches"
    title = str(pr_meta.get("title") or "")
    for kw in ar.get("ignore_title_keywords") or []:
        kw_s = str(kw or "").strip()
        if kw_s and kw_s.lower() in title.lower():
            return False, f"PR title matched ignore_title_keywords '{kw_s}'"
    return True, ""
