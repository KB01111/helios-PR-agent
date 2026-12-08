"""Impeccable UI-quality add-on.

A second design-family agent next to ``backend/design``. Where the design agent
screenshots the app and asks a model for feedback, this one runs the
deterministic `impeccable detect` scanner (https://impeccable.style) over the
UI files a PR touches and reports anti-patterns on the changed lines. It posts
one sticky comment plus a non-blocking Check Run and never affects merge
readiness.
"""
from .provider import ImpeccableReviewProvider, run_impeccable_review, settings_from
from .report import build_review, impeccable_marker, normalize_findings, render_comment
from .runner import ScanUnavailable, build_scan_script, run_scan, scan_paths

__all__ = [
    "ImpeccableReviewProvider",
    "ScanUnavailable",
    "build_review",
    "build_scan_script",
    "impeccable_marker",
    "normalize_findings",
    "render_comment",
    "run_impeccable_review",
    "run_scan",
    "scan_paths",
    "settings_from",
]
