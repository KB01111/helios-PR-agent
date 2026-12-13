"""Native structured PR review engine (Phase 1).

Provides `.pragent.yaml` config loading & merging, unified/incremental diff
parsing & risk budgeting, multi-pass LLM walkthrough/findings + deterministic
verification, and GitHub inline review + sticky summary publishing.
"""
from __future__ import annotations

from .config import (
    CONFIG_FILENAMES,
    AutoReviewConfig,
    ChatConfig,
    LabelsConfig,
    MemoryConfig,
    PathFilters,
    PathInstruction,
    PreMergeCheck,
    RepoConfig,
    filter_paths_by_config,
    load_repo_config,
    load_repo_config_with_source,
    merge_agent_and_repo_config,
    parse_pragent_yaml,
    parse_yaml_subset,
    render_pragent_yaml,
    should_auto_review,
)
from .diff import (
    DiffFetchError,
    DiffFile,
    DiffHunk,
    DiffLine,
    FetchedDiff,
    ParsedDiff,
    budget_diff_by_risk,
    fetch_incremental_diff,
    file_risk_score,
    parse_unified_diff,
    select_budgeted_files,
)
from .pipeline import (
    PROFILE_THRESHOLDS,
    LLMCallError,
    call_llm,
    evaluate_pre_merge_checks,
    extract_json,
    extract_linked_issue_numbers,
    generate_findings,
    generate_walkthrough,
    strip_code_fences,
    verify_and_filter_findings,
)
from .publisher import (
    VALID_FINDING_STATES,
    find_finding_by_comment_id,
    findings_index_key,
    format_inline_comment,
    get_custom_check_results,
    get_last_reviewed_sha,
    list_pr_findings,
    mark_outdated_findings,
    pr_last_reviewed_key,
    publish_review,
    render_summary_comment,
    run_structured_review,
    save_custom_check_results,
    save_pr_findings,
    set_finding_state,
    set_last_reviewed_sha,
)
from .external_scanners import findings_from_sarif, findings_to_sarif, run_external_scanners
from .scanner import SCAN_RULES, ScanRule, scan_diff_file, scan_parsed_diff

__all__ = [
    # config
    "CONFIG_FILENAMES",
    "AutoReviewConfig",
    "ChatConfig",
    "LabelsConfig",
    "MemoryConfig",
    "PathFilters",
    "PathInstruction",
    "PreMergeCheck",
    "RepoConfig",
    "filter_paths_by_config",
    "load_repo_config",
    "load_repo_config_with_source",
    "merge_agent_and_repo_config",
    "parse_pragent_yaml",
    "parse_yaml_subset",
    "render_pragent_yaml",
    "should_auto_review",
    # diff
    "DiffFetchError",
    "DiffFile",
    "DiffHunk",
    "DiffLine",
    "FetchedDiff",
    "ParsedDiff",
    "budget_diff_by_risk",
    "fetch_incremental_diff",
    "file_risk_score",
    "parse_unified_diff",
    "select_budgeted_files",
    # pipeline
    "PROFILE_THRESHOLDS",
    "LLMCallError",
    "call_llm",
    "extract_json",
    "generate_findings",
    "generate_walkthrough",
    "strip_code_fences",
    "verify_and_filter_findings",
    # publisher
    "VALID_FINDING_STATES",
    "find_finding_by_comment_id",
    "findings_index_key",
    "format_inline_comment",
    "get_last_reviewed_sha",
    "list_pr_findings",
    "mark_outdated_findings",
    "pr_last_reviewed_key",
    "publish_review",
    "render_summary_comment",
    "run_structured_review",
    "save_pr_findings",
    "set_finding_state",
    "set_last_reviewed_sha",
    # external scanners / SARIF
    "findings_from_sarif",
    "findings_to_sarif",
    "run_external_scanners",
]
