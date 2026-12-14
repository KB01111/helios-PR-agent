"""Deterministic UI impact detection and visual verification planner (P0).

Reuses ``design.config`` (``is_ui_file``, ``match_glob``), ``workflow.impact``
(``analyze_impact``, ``classify_path``), ``workflow.code_graph``, and
``sandboxes.router`` browser-capability selection to produce a typed
:class:`VisualVerificationPlan`.

Honesty & fail-closed invariants:
- An incomplete/truncated changed-file list is NEVER silently treated as
  "no UI changes"; ``incomplete_file_list=True`` forces verification planning.
- Confidently classified non-UI changes skip browser execution cleanly.
- Chromium mobile emulation is never reported as real Safari or native iOS.
- Browser-rendered desktop frontend verification is explicitly distinguished
  from native Tauri/WebView runtime verification.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
from pathlib import PurePosixPath
from typing import Any, Iterable

try:
    from design.config import is_ui_file, match_glob
    from sandboxes.router import select_execution_provider
    from workflow.impact import analyze_impact
except ImportError:  # pragma: no cover - repo-root layout
    from backend.design.config import is_ui_file, match_glob  # type: ignore[no-redef]
    from backend.sandboxes.router import select_execution_provider  # type: ignore[no-redef]
    from backend.workflow.impact import analyze_impact  # type: ignore[no-redef]

from .models import (
    AppTarget,
    ComparisonStrategy,
    CoverageTarget,
    ResourceEstimate,
    RuntimeSurface,
    ScenarioSpec,
    ScenarioStep,
    ViewportSpec,
    VisualPolicyMode,
    VisualVerificationPlan,
)

# File extensions & patterns beyond design.config._UI_SUFFIXES
_ASSET_SUFFIXES = (
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".png", ".jpg", ".jpeg", ".webp", ".avif", ".gif", ".ico",
    ".css", ".scss", ".sass", ".less", ".styl", ".pcss",
)
_FRONTEND_CODE_SUFFIXES = (
    ".tsx", ".jsx", ".vue", ".svelte", ".astro", ".html", ".htm",
    ".component.ts", ".component.html", ".component.scss", ".component.css",
)
_FRONTEND_CONFIG_NAMES = frozenset({
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lockb",
    "bun.lock",
    "vite.config.ts",
    "vite.config.js",
    "vite.config.mjs",
    "next.config.js",
    "next.config.mjs",
    "next.config.ts",
    "nuxt.config.ts",
    "nuxt.config.js",
    "svelte.config.js",
    "svelte.config.ts",
    "angular.json",
    "astro.config.mjs",
    "astro.config.ts",
    "tailwind.config.ts",
    "tailwind.config.js",
    "tailwind.config.mjs",
    "tailwind.config.cjs",
    "postcss.config.js",
    "postcss.config.mjs",
    "postcss.config.cjs",
    "components.json",
    "index.html",
    "playwright.config.ts",
    "playwright.config.js",
    "playwright.config.mjs",
})
_UI_STATE_SEGMENTS = (
    "/components/", "/pages/", "/views/", "/screens/", "/layouts/", "/routes/",
    "/styles/", "/themes/", "/theme/", "/tokens/", "/assets/", "/fonts/", "/icons/",
    "/ui/", "/frontend/", "/hooks/", "/store/", "/stores/", "/state/", "/queries/",
    "/context/", "/contexts/", "/lib/api", "/api/",
)
_HIGH_RISK_UI_TOKENS = (
    "index.css", "global.css", "globals.css", "app.css", "theme", "token",
    "tailwind.config", "layout", "app.tsx", "app.vue", "app.svelte",
    "sidebar", "navbar", "nav", "header", "router", "routes", "ui.tsx",
    "dialog", "modal", "form", "accessibility", "a11y",
)
_NON_UI_ONLY_PREFIXES = (
    "docs/", ".github/", "scripts/", "deploy/", "backend/tests/", "tests/",
)
_NON_UI_ONLY_SUFFIXES = (".md", ".rst", ".txt", ".yml", ".yaml", ".toml", ".lock", ".py", ".rs", ".go", ".sql")

_PAGE_ROUTE_RE = re.compile(
    r"(?:^|/)(?:pages|routes|views|app)/(.+?)(?:\.(?:tsx|jsx|vue|svelte|astro|html|component\.ts))?$",
    re.IGNORECASE,
)


def _norm(path: str) -> str:
    p = str(path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _detect_framework(project_files: list[str], package_json: dict[str, Any] | None = None) -> str:
    deps: dict[str, Any] = {}
    if isinstance(package_json, dict):
        for section in ("dependencies", "devDependencies", "peerDependencies"):
            if isinstance(package_json.get(section), dict):
                deps.update(package_json[section])
    dep_keys = {k.lower() for k in deps}
    if "next" in dep_keys or any(PurePosixPath(p).name.startswith("next.config.") for p in project_files):
        return "next"
    if "nuxt" in dep_keys or any(PurePosixPath(p).name.startswith("nuxt.config.") for p in project_files):
        return "nuxt"
    if "@angular/core" in dep_keys or any(PurePosixPath(p).name == "angular.json" for p in project_files):
        return "angular"
    if "svelte" in dep_keys or any(p.endswith(".svelte") for p in project_files):
        return "svelte"
    if "vue" in dep_keys or any(p.endswith(".vue") for p in project_files):
        return "vue"
    if "astro" in dep_keys or any(p.endswith(".astro") for p in project_files):
        return "astro"
    if "react" in dep_keys or any(p.endswith((".tsx", ".jsx")) for p in project_files):
        return "react"
    if any(p.endswith((".html", ".htm")) for p in project_files):
        return "html"
    return "unknown"


def _detect_pm(project_files: list[str], all_files: list[str]) -> str:
    names = {PurePosixPath(p).name.lower() for p in project_files}
    if "pnpm-lock.yaml" in names:
        return "pnpm"
    if "yarn.lock" in names:
        return "yarn"
    if "package-lock.json" in names:
        return "npm"
    root_names = {PurePosixPath(p).name.lower() for p in all_files if "/" not in p}
    if "pnpm-lock.yaml" in root_names:
        return "pnpm"
    if "yarn.lock" in root_names:
        return "yarn"
    return "npm"


def _detect_frontend_apps(
    repo_files: list[str],
    *,
    configured_dirs: list[str] | None = None,
    package_jsons: dict[str, dict[str, Any]] | None = None,
) -> list[AppTarget]:
    """Discover one or more frontend applications in a single-app or monorepo layout."""
    norm_files = sorted({_norm(f) for f in repo_files if _norm(f)})
    pkg_map = {(_norm(k)): v for k, v in (package_jsons or {}).items()}

    candidate_dirs: list[str] = []
    for d in configured_dirs or []:
        nd = _norm(d) or "."
        if nd not in candidate_dirs:
            candidate_dirs.append(nd)

    if not candidate_dirs:
        # Discover directories containing package.json or index.html that also carry UI sources.
        pkg_dirs: set[str] = set()
        for f in norm_files:
            base = PurePosixPath(f).name.lower()
            if base in ("package.json", "index.html", "angular.json"):
                parent = PurePosixPath(f).parent.as_posix()
                d = "." if parent in ("", ".") else parent
                # Exclude clearly non-frontend packages like durable/ or upstash-box/ or backend/sandboxes/
                if d.startswith(("backend/", "durable", "upstash-box", "node_modules")):
                    continue
                pkg_dirs.add(d)
        for d in sorted(pkg_dirs, key=lambda x: (0 if x == "." else 1, x.count("/"), x)):
            prefix = "" if d == "." else d + "/"
            owned = [
                f for f in norm_files
                if f.startswith(prefix)
                and not any(
                    other != d and other != "." and f.startswith(other + "/")
                    for other in pkg_dirs
                )
            ]
            has_ui_files = any(
                f.lower().endswith(_FRONTEND_CODE_SUFFIXES + (".css", ".scss", ".html"))
                for f in owned
            )
            if has_ui_files:
                candidate_dirs.append(d)

    if not candidate_dirs:
        # Fallback single root target if UI files exist without package.json
        if any(f.lower().endswith(_FRONTEND_CODE_SUFFIXES + (".css", ".scss", ".html")) for f in norm_files):
            candidate_dirs.append(".")

    apps: list[AppTarget] = []
    for idx, d in enumerate(candidate_dirs):
        prefix = "" if d == "." else d + "/"
        proj_files = [
            f for f in norm_files
            if f.startswith(prefix)
            and not any(
                other != d and other != "." and len(other) > len(d) and f.startswith(other + "/")
                for other in candidate_dirs
            )
        ]
        pkg_path = f"{prefix}package.json"
        pkg = pkg_map.get(pkg_path)
        framework = _detect_framework(proj_files, pkg)
        pm = _detect_pm(proj_files, norm_files)

        has_tauri = any(f.startswith("src-tauri/") for f in norm_files) and d == "."
        surface = (
            RuntimeSurface.DESKTOP_BROWSER_FRONTEND
            if has_tauri
            else RuntimeSurface.BROWSER_WEB
        )
        pw_cfg = next(
            (f for f in proj_files if PurePosixPath(f).name.startswith("playwright.config.")),
            None,
        )
        scripts = pkg.get("scripts") if isinstance(pkg, dict) and isinstance(pkg.get("scripts"), dict) else {}
        if "build:web" in scripts:
            build_cmd = f"{pm} run build:web"
        elif "build" in scripts:
            build_cmd = f"{pm} run build"
        else:
            build_cmd = ""
        if "dev:web" in scripts:
            preview_cmd = f"{pm} run dev:web -- --host localhost"
        elif "dev" in scripts:
            preview_cmd = f"{pm} run dev -- --host localhost"
        elif "preview" in scripts:
            preview_cmd = f"{pm} run preview -- --host localhost"
        else:
            preview_cmd = "npm run dev -- --host localhost"

        app_id = "root" if d == "." else re.sub(r"[^a-z0-9_-]+", "-", d.lower()).strip("-") or f"app-{idx}"
        apps.append(
            AppTarget(
                app_id=app_id,
                name="Desktop Frontend (Browser-Rendered)" if has_tauri else (d if d != "." else "Web App"),
                project_dir=d,
                framework=framework,
                runtime_surface=surface,
                package_manager=pm,
                build_command=build_cmd,
                preview_command=preview_cmd,
                playwright_config=pw_cfg,
            )
        )
    return apps


def _owning_app(path: str, apps: list[AppTarget]) -> AppTarget | None:
    best: AppTarget | None = None
    best_len = -1
    for app in apps:
        if app.project_dir == ".":
            if best_len < 0:
                best = app
                best_len = 0
        else:
            prefix = app.project_dir.rstrip("/") + "/"
            if path == app.project_dir or path.startswith(prefix):
                if len(prefix) > best_len:
                    best = app
                    best_len = len(prefix)
    return best


_NEXT_NON_ROUTE_STEMS = frozenset({
    "layout",
    "loading",
    "error",
    "global-error",
    "not-found",
    "template",
    "default",
    "route",
    "middleware",
    "_app",
    "_document",
    "_error",
})


def _infer_route_from_path(path: str, *, framework: str = "unknown") -> str | None:
    """Infer an application route from a page/route filename deterministically."""
    norm = _norm(path)
    stem = PurePosixPath(norm).stem.lower()
    low_path = norm.lower()
    if framework == "next" or "/app/" in f"/{low_path}":
        if stem in _NEXT_NON_ROUTE_STEMS:
            return None
    m = _PAGE_ROUTE_RE.search(norm)
    if not m:
        return None
    raw = m.group(1).strip("/")
    # Strip trailing /page or /index
    raw = re.sub(r"(?:^|/)(?:page|index|overview|home)$", "", raw, flags=re.IGNORECASE).strip("/")
    if not raw:
        return "/"
    # Known Helios route mappings
    low = raw.lower()
    if low == "pr-detail":
        return "/pulls/demo/helios/1"
    if low == "github-app":
        return "/github-app"
    # Convert dynamic segments [id] or $id into deterministic synthetic sample segment
    seg = re.sub(r"\[([^\]]+)\]", r"sample-\1", raw)
    return "/" + seg.lstrip("/")


def classify_visual_file(
    item: dict[str, Any],
    *,
    ui_globs: Iterable[str] | None = None,
    apps: Iterable[AppTarget] = (),
) -> tuple[bool, str]:
    """Return ``(affects_ui, reason)`` for one changed file entry."""
    filename = _norm(str(item.get("filename") or item.get("path") or ""))
    prev = _norm(str(item.get("previous_filename") or ""))
    if not filename and not prev:
        return False, ""

    for candidate in (filename, prev):
        if not candidate:
            continue
        low = candidate.lower()
        base = PurePosixPath(low).name

        # Explicitly ignore pure test/doc/workflow files unless matched by custom ui_globs
        if any(low.startswith(p) for p in _NON_UI_ONLY_PREFIXES):
            if ui_globs and any(match_glob(candidate, g) for g in ui_globs):
                return True, f"matched configured UI glob: {candidate}"
            continue

        if is_ui_file(candidate, ui_globs):
            return True, f"UI source/style/theme file: {candidate}"

        if low.endswith(_ASSET_SUFFIXES):
            return True, f"visual/font/icon asset: {candidate}"

        if low.endswith(_FRONTEND_CODE_SUFFIXES):
            return True, f"frontend component/template: {candidate}"

        if base in _FRONTEND_CONFIG_NAMES:
            # Only treat package.json / lockfile / config as UI-impacting when owned by a frontend app
            owner = _owning_app(candidate, list(apps))
            if owner is not None or not apps:
                return True, f"frontend dependency/build configuration: {candidate}"

        # UI API contracts, state management, data-fetching inside a frontend app
        if low.endswith((".ts", ".js", ".mts", ".mjs")) and any(seg in f"/{low}" for seg in _UI_STATE_SEGMENTS):
            if ".test." not in low and ".spec." not in low:
                return True, f"UI state/API/data-fetching module: {candidate}"

    return False, ""


def _is_high_risk_ui_change(changed_ui_paths: list[str], *, deleted_or_renamed: int, total_ui_files: int) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    for p in changed_ui_paths:
        low = p.lower()
        if any(tok in low for tok in _HIGH_RISK_UI_TOKENS):
            reasons.append(f"high-risk global/shared UI surface modified: {p}")
    if deleted_or_renamed > 0:
        reasons.append(f"{deleted_or_renamed} UI file(s) deleted or renamed")
    if total_ui_files >= 8:
        reasons.append(f"broad UI surface changed ({total_ui_files} files)")
    return bool(reasons), reasons


def _default_scenarios_for_app(
    app: AppTarget,
    routes: list[str],
    *,
    ready_selector: str = "",
    accessibility_enabled: bool = True,
) -> list[ScenarioSpec]:
    scenarios: list[ScenarioSpec] = []
    for route in routes:
        slug = re.sub(r"[^a-z0-9]+", "-", route.strip("/").lower()).strip("-") or "home"
        route_digest = hashlib.sha256(route.encode("utf-8")).hexdigest()[:6]
        scenario_id = f"{app.app_id}:{slug}-{route_digest}"
        steps = [
            ScenarioStep(action="navigate", route=route),
            ScenarioStep(action="wait_for", target=ready_selector or "main, #root, body", state="visible"),
        ]
        if accessibility_enabled:
            steps.append(ScenarioStep(action="axe_scan", checkpoint_id=f"{slug}-a11y"))
        steps.append(ScenarioStep(action="screenshot", checkpoint_id=f"{slug}-initial"))
        scenarios.append(
            ScenarioSpec(
                scenario_id=scenario_id,
                name=f"{app.name} — {route}",
                route=route,
                app_id=app.app_id,
                trusted=True,
                required=True,
                steps=steps,
                ready_selector=ready_selector,
                tags=["auto-planned"],
            )
        )
    return scenarios


def plan_visual_verification(
    *,
    repo: str,
    changed_files: list[dict[str, Any]],
    repo_files: Iterable[str] = (),
    file_texts: dict[str, str] | None = None,
    package_jsons: dict[str, dict[str, Any]] | None = None,
    pr_number: int | None = None,
    files_truncated: bool = False,
    total_changed_files: int | None = None,
    config: Any = None,
    trusted_scenarios: list[ScenarioSpec] | None = None,
    quota_remaining: dict[str, float | None] | None = None,
    allow_local_provider: bool = False,
    preferred_provider: str | None = None,
    isolation: str = "strict",
) -> VisualVerificationPlan:
    """Deterministically plan visual verification coverage for a pull request.

    Parameters
    ----------
    changed_files:
        List of GitHub PR file dicts (``filename``, ``status``, ``previous_filename``, ...).
    repo_files:
        Known repository file paths (for monorepo app discovery & CodeGraph impact).
    file_texts:
        Optional source texts for static import-graph impact analysis via ``workflow.impact``.
    files_truncated:
        True when GitHub pagination or API caps prevented fetching the full changed-file list.
    config:
        Optional ``VisualVerificationConfig`` or ``DesignSettings`` (from trusted base branch).
    """
    policy_mode = VisualPolicyMode.ADVISORY
    comparison_strategy = ComparisonStrategy.TARGET_BRANCH
    configured_globs: list[str] = []
    configured_routes: list[str] = []
    configured_dirs: list[str] = []
    configured_viewports: list[str] = ["desktop", "mobile"]
    configured_themes: list[str] = ["light", "dark"]
    configured_browsers: list[str] = ["chromium"]
    max_screenshots = 12
    max_scenarios = 8
    execution_budget_s = 600.0
    ready_selector = ""
    accessibility_enabled = True

    if config is not None:
        if getattr(config, "enabled", True) is False:
            policy_mode = VisualPolicyMode.OFF
        else:
            raw_mode = getattr(config, "mode", None)
            if isinstance(raw_mode, VisualPolicyMode):
                policy_mode = raw_mode
            elif isinstance(raw_mode, str) and raw_mode.lower() in ("off", "advisory", "enforce"):
                policy_mode = VisualPolicyMode(raw_mode.lower())
        a11y_obj = getattr(config, "accessibility", None)
        if a11y_obj is not None and getattr(a11y_obj, "enabled", True) is False:
            accessibility_enabled = False

        raw_strat = getattr(config, "comparison_strategy", None)
        if isinstance(raw_strat, ComparisonStrategy):
            comparison_strategy = raw_strat
        elif isinstance(raw_strat, str) and raw_strat.lower() in ("target_branch", "merge_base", "merge_candidate"):
            comparison_strategy = ComparisonStrategy(raw_strat.lower())

        configured_globs = list(getattr(config, "ui_globs", None) or [])
        configured_routes = list(getattr(config, "routes", None) or [])
        raw_dirs = getattr(config, "project_dirs", None)
        if raw_dirs:
            configured_dirs = list(raw_dirs)
        elif getattr(config, "project_dir", ""):
            configured_dirs = [str(getattr(config, "project_dir"))]
        if getattr(config, "viewports", None):
            configured_viewports = list(getattr(config, "viewports"))
        raw_themes = getattr(config, "themes", None)
        if raw_themes == "both":
            configured_themes = ["light", "dark"]
        elif isinstance(raw_themes, str) and raw_themes in ("light", "dark"):
            configured_themes = [raw_themes]
        elif isinstance(raw_themes, list) and raw_themes:
            configured_themes = [t for t in raw_themes if t in ("light", "dark")] or ["light"]
        if getattr(config, "browsers", None):
            configured_browsers = [
                b for b in getattr(config, "browsers") if b in ("chromium", "firefox", "webkit")
            ] or ["chromium"]
        max_screenshots = int(getattr(config, "max_screenshots", max_screenshots) or max_screenshots)
        max_scenarios = int(getattr(config, "max_scenarios", max_scenarios) or max_scenarios)
        execution_budget_s = float(getattr(config, "execution_budget_s", execution_budget_s) or execution_budget_s)
        ready_selector = str(getattr(config, "ready_selector", "") or "")

    incomplete_files = bool(files_truncated)
    if total_changed_files is not None and total_changed_files > len(changed_files):
        incomplete_files = True

    all_repo_paths = list(repo_files) or [
        _norm(str(f.get("filename") or f.get("path") or "")) for f in changed_files if isinstance(f, dict)
    ]
    apps = _detect_frontend_apps(
        all_repo_paths,
        configured_dirs=configured_dirs,
        package_jsons=package_jsons,
    )

    # Static import-graph enrichment when file_texts are available
    transitive_ui_importers: dict[str, list[str]] = {}
    if file_texts:
        changed_path_list = [_norm(str(f.get("filename") or f.get("path") or "")) for f in changed_files if isinstance(f, dict)]
        impact_report = analyze_impact(
            file_texts,
            changed_paths=[p for p in changed_path_list if p in file_texts],
            total_files=len(file_texts),
        )
        for fi in impact_report.files:
            if fi.path in changed_path_list and fi.importers_transitive:
                ui_consumers = [
                    imp for imp in fi.importers_transitive
                    if is_ui_file(imp, configured_globs) or imp.lower().endswith(_FRONTEND_CODE_SUFFIXES)
                ]
                if ui_consumers:
                    transitive_ui_importers[fi.path] = ui_consumers

    selection_reasons: list[str] = []
    warnings: list[str] = []
    affected_ui_paths: list[str] = []
    affected_components: list[str] = []
    affected_routes: list[str] = []
    new_routes: list[str] = []
    removed_routes: list[str] = []
    deleted_or_renamed = 0
    touched_apps: dict[str, AppTarget] = {}

    for item in changed_files:
        if not isinstance(item, dict):
            continue
        filename = _norm(str(item.get("filename") or item.get("path") or ""))
        prev = _norm(str(item.get("previous_filename") or ""))
        status = str(item.get("status") or "modified").strip().lower()

        affects, reason = classify_visual_file(item, ui_globs=configured_globs, apps=apps)
        if not affects and filename in transitive_ui_importers:
            affects = True
            reason = f"imported transitively by UI module(s): {', '.join(transitive_ui_importers[filename][:3])}"

        if not affects:
            continue

        affected_ui_paths.append(filename or prev)
        selection_reasons.append(reason)
        if status in ("removed", "renamed"):
            deleted_or_renamed += 1

        owner = _owning_app(filename or prev, apps)
        if owner is None:
            owner = AppTarget(app_id="default", name="Web App", project_dir=".")
            apps.append(owner)
        if owner.app_id not in touched_apps:
            touched_apps[owner.app_id] = owner
        if filename and filename not in owner.affected_files:
            owner.affected_files.append(filename)
        if reason not in owner.reasons:
            owner.reasons.append(reason)

        # Component tracking
        if "/components/" in f"/{filename.lower()}" or filename.lower().endswith((".tsx", ".jsx", ".vue", ".svelte")):
            comp = PurePosixPath(filename).stem
            if comp and comp not in affected_components:
                affected_components.append(comp)
            if comp and comp not in owner.affected_components:
                owner.affected_components.append(comp)

        # Route detection (including new, deleted, and renamed pages)
        cur_route = _infer_route_from_path(filename, framework=owner.framework) if filename else None
        prev_route = _infer_route_from_path(prev, framework=owner.framework) if prev else None
        if status == "added" and cur_route:
            if cur_route not in new_routes:
                new_routes.append(cur_route)
            if cur_route not in owner.new_routes:
                owner.new_routes.append(cur_route)
            if cur_route not in affected_routes:
                affected_routes.append(cur_route)
            if cur_route not in owner.affected_routes:
                owner.affected_routes.append(cur_route)
        elif status == "removed" and cur_route:
            if cur_route not in removed_routes:
                removed_routes.append(cur_route)
            if cur_route not in owner.removed_routes:
                owner.removed_routes.append(cur_route)
            if cur_route not in affected_routes:
                affected_routes.append(cur_route)
            if cur_route not in owner.affected_routes:
                owner.affected_routes.append(cur_route)
        elif status == "renamed":
            if prev_route and prev_route != cur_route:
                if prev_route not in removed_routes:
                    removed_routes.append(prev_route)
                if prev_route not in owner.removed_routes:
                    owner.removed_routes.append(prev_route)
                if prev_route not in affected_routes:
                    affected_routes.append(prev_route)
                if prev_route not in owner.affected_routes:
                    owner.affected_routes.append(prev_route)
            if cur_route:
                if cur_route not in new_routes and prev_route != cur_route:
                    new_routes.append(cur_route)
                if cur_route not in affected_routes:
                    affected_routes.append(cur_route)
                if cur_route not in owner.affected_routes:
                    owner.affected_routes.append(cur_route)
        elif cur_route:
            if cur_route not in affected_routes:
                affected_routes.append(cur_route)
            if cur_route not in owner.affected_routes:
                owner.affected_routes.append(cur_route)

        # Also pull in transitive UI importer routes
        for importer in transitive_ui_importers.get(filename, []):
            imp_owner = _owning_app(importer, apps) or owner
            imp_route = _infer_route_from_path(importer, framework=imp_owner.framework)
            if imp_route and imp_route not in affected_routes:
                affected_routes.append(imp_route)
                if imp_route not in imp_owner.affected_routes:
                    imp_owner.affected_routes.append(imp_route)

    # Honesty rule: incomplete file list can NEVER conclude "no UI impact"
    if incomplete_files:
        warnings.append(
            "Changed-file list was truncated/incomplete; cannot rule out UI impact — fail-closed planning enabled."
        )
        selection_reasons.append("incomplete changed-file list requires defensive visual verification")
        if not touched_apps and apps:
            for app in apps:
                touched_apps[app.app_id] = app
                app.reasons.append("defensive verification due to incomplete changed-file list")

    ui_impact_detected = bool(affected_ui_paths) or incomplete_files
    plan_id = "vplan-" + hashlib.sha256(
        json.dumps(
            {"repo": repo.lower(), "pr": pr_number, "files": sorted(affected_ui_paths), "incomplete": incomplete_files},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]

    if policy_mode is VisualPolicyMode.OFF:
        return VisualVerificationPlan(
            plan_id=plan_id,
            repo=repo,
            pr_number=pr_number,
            ui_impact_detected=ui_impact_detected,
            skipped_non_ui=not ui_impact_detected,
            incomplete_file_list=incomplete_files,
            policy_mode=policy_mode,
            comparison_strategy=comparison_strategy,
            selection_reasons=["Visual verification policy mode is 'off'."],
        )

    if not ui_impact_detected:
        return VisualVerificationPlan(
            plan_id=plan_id,
            repo=repo,
            pr_number=pr_number,
            ui_impact_detected=False,
            skipped_non_ui=True,
            incomplete_file_list=False,
            risk_level="low",
            policy_mode=policy_mode,
            comparison_strategy=comparison_strategy,
            selection_reasons=["Confidently classified as non-UI change; skipped browser execution."],
            expected_resources=ResourceEstimate(
                estimated_screenshots=0,
                estimated_scenarios=0,
                estimated_sandbox_seconds=0.0,
                within_budget=True,
            ),
        )

    # Risk assessment & responsive/browser matrix expansion
    high_risk, risk_reasons = _is_high_risk_ui_change(
        affected_ui_paths,
        deleted_or_renamed=deleted_or_renamed,
        total_ui_files=len(affected_ui_paths),
    )
    risk_level: str = "high" if (high_risk or incomplete_files) else "normal"
    expanded_matrix = bool(high_risk or incomplete_files)
    if risk_reasons:
        selection_reasons.extend(risk_reasons)

    vp_names = list(dict.fromkeys(configured_viewports or ["desktop", "mobile"]))
    if expanded_matrix:
        for required_vp in ("desktop", "mobile", "tablet"):
            if required_vp not in vp_names:
                vp_names.append(required_vp)
    viewports = [ViewportSpec.preset(v) for v in vp_names]

    themes: list[Any] = list(dict.fromkeys(configured_themes or ["light", "dark"]))
    if expanded_matrix:
        for t in ("light", "dark"):
            if t not in themes:
                themes.append(t)

    browsers: list[Any] = list(dict.fromkeys(configured_browsers or ["chromium"]))

    # Build scenario list (prefer trusted scenarios; supplement with auto-planned routes)
    affected_app_list = list(touched_apps.values())
    if not affected_routes:
        affected_routes = list(configured_routes) if configured_routes else ["/"]

    scenarios: list[ScenarioSpec] = []
    if trusted_scenarios:
        for sc in trusted_scenarios:
            if not sc.trusted:
                continue
            if not accessibility_enabled:
                filtered_steps = [st for st in sc.steps if st.action != "axe_scan"]
                sc = sc.model_copy(update={"steps": filtered_steps})
            elif not any(st.action == "axe_scan" for st in sc.steps):
                # Ensure trusted required scenarios include an accessibility scan when a11y is enabled
                sc = sc.model_copy(
                    update={
                        "steps": list(sc.steps) + [ScenarioStep(action="axe_scan", checkpoint_id=f"{sc.scenario_id}-a11y")]
                    }
                )
            scenarios.append(sc)
    if not scenarios:
        for app in affected_app_list:
            app_routes = app.affected_routes or list(configured_routes) or ["/"]
            scenarios.extend(
                _default_scenarios_for_app(
                    app,
                    app_routes,
                    ready_selector=ready_selector,
                    accessibility_enabled=accessibility_enabled,
                )
            )
    omitted_scenarios = scenarios[max_scenarios:]
    omitted_required_scenarios = [s.scenario_id for s in omitted_scenarios if s.required]
    omitted_optional_scenarios = [s.scenario_id for s in omitted_scenarios if not s.required]
    scenarios = scenarios[:max_scenarios]

    # Build required vs optional coverage targets respecting screenshot budget
    required_coverage: list[CoverageTarget] = []
    optional_coverage: list[CoverageTarget] = []
    app_by_id = {a.app_id: a for a in affected_app_list}
    surface_notes: list[str] = []

    for app in affected_app_list:
        if app.runtime_surface is RuntimeSurface.DESKTOP_BROWSER_FRONTEND:
            surface_notes.append(
                f"{app.name}: verified as browser-rendered desktop frontend; native Tauri/WebView IPC "
                "and OS-level desktop APIs are NOT tested by browser verification."
            )
    if any(vp.name == "mobile" for vp in viewports) and "webkit" not in browsers:
        surface_notes.append(
            "Mobile viewport uses Chromium mobile emulation and is not real Safari or native iOS verification."
        )

    # Select required browser(s) & viewport(s) from the configured matrix while keeping Chromium & desktop/mobile priority.
    required_browsers = {"chromium"} if "chromium" in browsers else {browsers[0]}
    primary_vps = {vp.name for vp in viewports if vp.name in ("desktop", "mobile")}
    required_vps = (
        {vp.name for vp in viewports}
        if expanded_matrix
        else (primary_vps if primary_vps else {viewports[0].name})
    )

    for sc in scenarios:
        app = app_by_id.get(sc.app_id) or (affected_app_list[0] if affected_app_list else AppTarget(app_id="default", name="Web App"))
        for browser in browsers:
            for vp in viewports:
                for theme in themes:
                    target_id = f"{sc.scenario_id}:{vp.name}:{theme}:{browser}"
                    is_primary_browser = browser in required_browsers
                    is_primary_vp = vp.name in required_vps
                    is_required = sc.required and is_primary_browser and is_primary_vp
                    target = CoverageTarget(
                        target_id=target_id,
                        app_id=app.app_id,
                        scenario_id=sc.scenario_id,
                        route=sc.route,
                        viewport=vp,
                        theme=theme,
                        browser=browser,
                        runtime_surface=app.runtime_surface,
                        required=is_required,
                        reason=f"scenario '{sc.name}' on {vp.name}/{theme}/{browser}",
                    )
                    if is_required:
                        required_coverage.append(target)
                    else:
                        optional_coverage.append(target)

    # Budget accounting (NEVER silently drop required coverage and call it complete)
    total_planned_shots = len(required_coverage) + len(optional_coverage)
    budget_notes: list[str] = []
    within_budget = True
    if omitted_required_scenarios:
        within_budget = False
        msg = (
            f"{len(omitted_required_scenarios)} required scenario(s) exceeded max_scenarios={max_scenarios} "
            f"({', '.join(omitted_required_scenarios[:4])}); mandatory coverage is incomplete."
        )
        budget_notes.append(msg)
        warnings.append(msg)
    if omitted_optional_scenarios:
        budget_notes.append(
            f"Omitted {len(omitted_optional_scenarios)} optional scenario(s) due to max_scenarios={max_scenarios}."
        )
    if len(required_coverage) > max_screenshots:
        within_budget = False
        budget_notes.append(
            f"Required visual coverage ({len(required_coverage)} views) exceeds max_screenshots budget ({max_screenshots}); "
            "mandatory verification will report incomplete coverage rather than false success."
        )
    elif total_planned_shots > max_screenshots:
        allowed_opt = max(0, max_screenshots - len(required_coverage))
        if allowed_opt < len(optional_coverage):
            budget_notes.append(
                f"Trimmed {len(optional_coverage) - allowed_opt} optional view(s) to fit max_screenshots={max_screenshots}."
            )
            optional_coverage = optional_coverage[:allowed_opt]

    # Select browser-capable execution provider
    est_sandbox_s = round(30.0 + len(required_coverage) * 8.0 + len(optional_coverage) * 5.0, 1)
    if est_sandbox_s > execution_budget_s:
        within_budget = False
        budget_notes.append(
            f"Estimated sandbox runtime ({est_sandbox_s}s) exceeds execution_budget_s ({execution_budget_s}s)."
        )

    provider_selection = select_execution_provider(
        quota_remaining=quota_remaining,
        runtime="node",
        isolation=isolation,
        estimated_duration_s=est_sandbox_s,
        allow_local=allow_local_provider,
        requires_browser=True,
    )
    if preferred_provider:
        selected_provider = preferred_provider
        cand = next(
            (c for c in (provider_selection.get("candidates") or []) if c.get("provider") == preferred_provider),
            None,
        )
        if cand is not None:
            exec_capable = bool(cand.get("eligible"))
            cand_reasons = list(cand.get("reasons") or [])
            if exec_capable:
                provider_reasons = [f"selected preferred provider {preferred_provider} (score {cand.get('score')})"]
            else:
                provider_reasons = [
                    f"preferred provider '{preferred_provider}' ineligible: {', '.join(cand_reasons) or 'unavailable'}"
                ]
        else:
            exec_capable = False
            provider_reasons = [
                f"preferred provider '{preferred_provider}' is unknown or does not support verified browser execution"
            ]
    else:
        selected_provider = provider_selection.get("provider")
        exec_capable = bool(provider_selection.get("execution_capable"))
        provider_reasons = list(provider_selection.get("reasons") or [])

    parallelism = 2 if (est_sandbox_s * 2 <= execution_budget_s and exec_capable) else 1
    resources = ResourceEstimate(
        estimated_screenshots=len(required_coverage) + len(optional_coverage),
        estimated_scenarios=len(scenarios),
        estimated_sandbox_seconds=est_sandbox_s,
        estimated_llm_images=min(4, len(required_coverage)),
        estimated_parallelism=parallelism,
        within_budget=within_budget,
        budget_notes=budget_notes,
    )

    return VisualVerificationPlan(
        plan_id=plan_id,
        repo=repo,
        pr_number=pr_number,
        ui_impact_detected=True,
        skipped_non_ui=False,
        incomplete_file_list=incomplete_files,
        risk_level=risk_level,  # type: ignore[arg-type]
        expanded_matrix=expanded_matrix,
        policy_mode=policy_mode,
        comparison_strategy=comparison_strategy,
        affected_apps=affected_app_list,
        affected_routes=affected_routes,
        affected_components=affected_components,
        new_routes=new_routes,
        removed_routes=removed_routes,
        scenarios=scenarios,
        omitted_required_scenarios=omitted_required_scenarios,
        omitted_optional_scenarios=omitted_optional_scenarios,
        required_coverage=required_coverage,
        optional_coverage=optional_coverage,
        viewports=viewports,
        themes=themes,
        browsers=browsers,
        selected_provider=selected_provider,
        provider_execution_capable=exec_capable,
        provider_reasons=provider_reasons,
        expected_resources=resources,
        selection_reasons=list(dict.fromkeys(selection_reasons)),
        warnings=warnings,
        runtime_surface_notes=surface_notes,
    )
