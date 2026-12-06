"""Design review add-on: frontend UI, theme and design feedback.

The design agent is deliberately separate from the code reviewer. It reads the
same PR, focuses only on UI/theme/design files, optionally captures screenshots
in a sandbox, and posts one sticky comment plus a non-blocking Check Run. It
never creates inline code findings and never touches merge readiness.
"""
from .config import changed_ui_files, is_ui_file, settings_from
from .prompt import (
    DESIGN_SYSTEM_PROMPT,
    build_design_prompt,
    design_marker,
    normalize_review,
    parse_review,
    render_design_comment,
)
from .provider import DesignReviewProvider, run_design_review
from .capture import build_capture_script, run_capture
from .screenshots import upload_screenshots

__all__ = [
    "DESIGN_SYSTEM_PROMPT",
    "DesignReviewProvider",
    "build_capture_script",
    "build_design_prompt",
    "changed_ui_files",
    "design_marker",
    "is_ui_file",
    "normalize_review",
    "parse_review",
    "render_design_comment",
    "run_capture",
    "run_design_review",
    "settings_from",
    "upload_screenshots",
]
