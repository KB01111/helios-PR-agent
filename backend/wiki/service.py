"""Repo Wiki service: strict per-repo manual opt-in, real GitHub tree indexing,
module & architecture graph generation, structured wiki pages, and grounded Q&A.

Storage layout (Redis via ``store.py``, JSON values):
- ``wiki:{repo}:settings``  ``WikiSettings`` (``enabled`` defaults to ``False``)
- ``wiki:{repo}:index``     indexed repo structure, modules, pages, and metadata
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import posixpath
import re
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
    import llm_router
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]
    from backend import llm_router  # type: ignore[no-redef]


try:  # cwd=backend
    import datamodel as dm
    import github_app
    import store
    from memory import service as memory_service
    from sandboxes.providers_review import (
        _glob_matches,
        llm_key_for,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.memory import service as memory_service  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        _glob_matches,
        llm_key_for,
    )

log = logging.getLogger("pr-agent.wiki")

GITHUB_API = "https://api.github.com"

_EXT_TO_LANG: dict[str, str] = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".rs": "Rust",
    ".go": "Go",
    ".java": "Java",
    ".kt": "Kotlin",
    ".rb": "Ruby",
    ".php": "PHP",
    ".cs": "C#",
    ".cpp": "C++",
    ".cc": "C++",
    ".c": "C",
    ".h": "C/C++",
    ".swift": "Swift",
    ".sql": "SQL",
    ".sh": "Shell",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".toml": "TOML",
    ".json": "JSON",
    ".md": "Markdown",
    ".css": "CSS",
    ".scss": "SCSS",
    ".html": "HTML",
    ".dockerfile": "Docker",
}

_KEY_FILE_CANDIDATES: tuple[str, ...] = (
    "README.md",
    "CONTRIBUTING.md",
    "AGENTS.md",
    "CLAUDE.md",
    "package.json",
    "pyproject.toml",
    "Cargo.toml",
    "go.mod",
    "Dockerfile",
    "docker-compose.yml",
    "deploy/docker-compose.yml",
)

_ENTRYPOINT_NAMES = frozenset({
    "main.py", "app.py", "server.py", "index.ts", "index.tsx", "main.ts",
    "main.tsx", "app.tsx", "main.rs", "lib.rs", "main.go", "worker.ts",
    "worker.js", "index.js", "server.ts", "mod.rs",
})

_UPDATABLE_SETTINGS = frozenset({
    "enabled",
    "auto_update_on_merge",
    "drift_alerts",
    "sync_policy_changes",
    "cadence",
    "ignored_paths",
})

_MAX_TREE_FILES = 4000
_MAX_MODULES = 12
_MAX_KEY_FILE_BYTES = 16_000
_MAX_TOTAL_KEY_FILE_BYTES = 64_000
_MAX_KEY_FILE_CONCURRENCY = 4
_MAX_OVERVIEW_CHARS = 1800
_MAX_QA_ANSWER_CHARS = 2000
_MAX_QUESTION_CHARS = 1000
# Git blobs are immutable, so text read for a blob SHA never goes stale. Caching
# it means a re-index only downloads key files that actually changed.
_BLOB_CACHE_TTL_S = 30 * 24 * 3600

_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]{2,160})`")
_PROMPT_LEAK_RE = re.compile(
    r"(?:</?\s*untrusted-[a-z0-9-]+|nonce\s*=\s*['\"][0-9a-f]{8,}|security policy:\s*text inside\s*<untrusted)",
    re.IGNORECASE,
)
_MONOREPO_CONTAINERS = frozenset({
    "src", "packages", "apps", "services", "libs", "crates", "modules", "workspaces",
})


def _norm_repo(repo: str) -> str:
    """Validate and normalize ``owner/name`` via datamodel rules."""
    dm.wiki_settings_key(repo)
    return str(repo).strip().lower()


def _is_valid_blob_sha(blob_sha: str | None) -> bool:
    return bool(blob_sha and isinstance(blob_sha, str) and _SHA_RE.fullmatch(blob_sha))


def _sanitize_repo_path(path: Any) -> str | None:
    """Return a normalized relative POSIX path, or ``None`` if unsafe/traversal."""
    if not isinstance(path, str):
        return None
    raw = path.strip()
    if not raw or _CONTROL_CHAR_RE.search(raw) or "\\" in raw:
        return None
    if raw.startswith("/") or _WINDOWS_DRIVE_RE.match(raw):
        return None
    if "?" in raw or "#" in raw:
        return None
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)


def _is_safe_branch(branch: str) -> bool:
    if not branch or len(branch) > 256:
        return False
    if _CONTROL_CHAR_RE.search(branch) or any(ch in branch for ch in ("?", "#", "\\", " ", "\t")):
        return False
    if ".." in branch or "@{" in branch or branch.startswith("/") or branch.endswith("/"):
        return False
    return True


def _blob_cache_key(repo: str, blob_sha: str) -> str:
    norm_repo = _norm_repo(repo)
    if not _is_valid_blob_sha(blob_sha):
        raise ValueError("invalid blob sha")
    return f"wikiblob:{norm_repo}:{blob_sha.lower()}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _norm_ignored_paths(paths: Any) -> list[str]:
    if isinstance(paths, str):
        raw = [p.strip() for p in re.split(r"[\n,]+", paths) if p.strip()]
    elif isinstance(paths, list):
        raw = [str(p).strip() for p in paths if str(p).strip()]
    else:
        return dm.WikiSettings().ignored_paths
    cleaned: list[str] = []
    for p in raw:
        if _CONTROL_CHAR_RE.search(p):
            continue
        norm = p.replace("\\", "/").lstrip("/")
        if not norm or len(norm) > 200:
            continue
        if ".." in norm.split("/"):
            continue
        if norm not in cleaned:
            cleaned.append(norm)
    return cleaned[:50]


# ---------------------------------------------------------------------------
# Opt-in settings & stored index CRUD
# ---------------------------------------------------------------------------


def get_wiki_settings(repo: str) -> dict[str, Any]:
    """Return per-repo Wiki settings. Always defaults to ``enabled=False``."""
    key = dm.wiki_settings_key(repo)
    raw = store.rget_json(key)
    if isinstance(raw, dict):
        try:
            return dm.WikiSettings.model_validate(raw).model_dump()
        except Exception as exc:
            log.warning("wiki.settings: invalid stored settings for %s (%s); using defaults", repo, type(exc).__name__)
    return dm.WikiSettings().model_dump()


def is_wiki_enabled(repo: str) -> bool:
    """Return True only when a user has explicitly enabled Repo Wiki for ``repo``."""
    return bool(get_wiki_settings(repo).get("enabled", False))


def update_wiki_settings(repo: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Update per-repo Wiki settings (including manual enable/disable)."""
    norm_repo = _norm_repo(repo)
    key = dm.wiki_settings_key(repo)
    with store.key_lock(f"wikilock:{norm_repo}"):
        current = get_wiki_settings(repo)
        was_enabled = bool(current.get("enabled", False))
        merged = dict(current)
        for field_key, value in (patch or {}).items():
            if field_key not in _UPDATABLE_SETTINGS:
                continue
            if field_key == "ignored_paths":
                merged[field_key] = _norm_ignored_paths(value)
            else:
                merged[field_key] = value
        now = _now_iso()
        merged["updated_at"] = now
        if merged.get("enabled") and not was_enabled:
            merged["enabled_at"] = now
        elif not merged.get("enabled"):
            # Turning wiki off also ensures no stale enabled_at confusion
            merged["enabled"] = False
        validated = dm.WikiSettings.model_validate(merged).model_dump()
        store.rset_json(key, validated)
        if validated.get("ignored_paths") != current.get("ignored_paths"):
            # The old index may contain paths the user just excluded. Drop it
            # so indexing and Q&A cannot serve that stale snapshot.
            store.rdelete(dm.wiki_index_key(repo))
        return validated


def _validate_stored_index(repo: str, raw: Any) -> dict[str, Any] | None:
    """Sanity-check a persisted wiki index payload so corrupted entries never crash callers."""
    if not isinstance(raw, dict):
        return None
    if not isinstance(raw.get("modules"), list) or not isinstance(raw.get("pages"), dict):
        log.warning("wiki.index: ignoring malformed stored index for %s", repo)
        return None
    return raw


def get_wiki_index(repo: str) -> dict[str, Any] | None:
    """Return the persisted wiki index for ``repo``, or ``None`` if never indexed or malformed."""
    raw = store.rget_json(dm.wiki_index_key(repo))
    return _validate_stored_index(repo, raw)


def clear_wiki_index(repo: str) -> bool:
    """Delete the persisted wiki index for ``repo``."""
    norm_repo = _norm_repo(repo)
    with store.key_lock(f"wikilock:{norm_repo}"):
        return store.rdelete(dm.wiki_index_key(repo)) > 0


def get_wiki_state(repo: str) -> dict[str, Any]:
    """Return combined opt-in settings + index status/payload for ``repo``."""
    settings = get_wiki_settings(repo)
    stored_index = get_wiki_index(repo)
    has_index = stored_index is not None
    index = stored_index if settings.get("enabled") else None
    return {
        "repo": repo,
        "settings": settings,
        "has_index": has_index,
        "index": index,
    }


# ---------------------------------------------------------------------------
# Repository Indexing Pipeline
# ---------------------------------------------------------------------------


def _is_ignored(path: str, ignored_paths: list[str]) -> bool:
    norm = path.replace("\\", "/").lstrip("/")
    if not norm:
        return True
    for pattern in ignored_paths:
        if _glob_matches(norm, pattern):
            return True
    return False


def _detect_lang(path: str) -> str | None:
    base = posixpath.basename(path).lower()
    if base == "dockerfile" or base.startswith("dockerfile."):
        return "Docker"
    _, ext = posixpath.splitext(base)
    return _EXT_TO_LANG.get(ext)


def _module_key_for_path(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if len(parts) <= 1:
        return "(root)"
    top = parts[0]
    if top in _MONOREPO_CONTAINERS and len(parts) >= 3:
        return f"{top}/{parts[1]}"
    return top


def _infer_module_role(mod_key: str, files: list[str], top_lang: str) -> str:
    low = mod_key.lower()
    if any(k in low for k in ("test", "spec", "__tests__")):
        return f"Test suite ({top_lang})"
    if any(k in low for k in ("web", "ui", "frontend", "client", "pages", "components")):
        return f"Frontend & UI ({top_lang})"
    if any(k in low for k in ("backend", "server", "api", "routes", "handlers")):
        return f"Backend API & services ({top_lang})"
    if any(k in low for k in ("worker", "edge", "cloudflare", "durable")):
        return f"Edge / durable runtime ({top_lang})"
    if any(k in low for k in ("docs", "wiki")):
        return "Documentation & plans"
    if any(k in low for k in (".github", "deploy", "infra", "ci")):
        return "CI/CD & deployment"
    if any(k in low for k in ("tauri", "desktop", "native")):
        return f"Desktop / native runtime ({top_lang})"
    if mod_key == "(root)":
        return "Repository root & manifests"
    return f"{top_lang} module ({len(files)} files)"


def _safe_json_dict(resp: httpx.Response, context: str) -> dict[str, Any]:
    """Parse a JSON object from an HTTP response without double-decoding or crashing on HTML."""
    try:
        payload = resp.json()
    except Exception as exc:
        raise ValueError(f"Malformed JSON while reading {context} ({type(exc).__name__})") from None
    return payload if isinstance(payload, dict) else {}


def _decode_bounded_base64(encoded: str, max_bytes: int) -> str:
    """Decode at most ``max_bytes`` of UTF-8 text from a base64 payload without decoding huge files."""
    compact = re.sub(r"\s+", "", encoded or "")
    if not compact:
        return ""
    # Each 4 base64 chars decode to 3 bytes; slice slightly past max_bytes on a 4-char boundary.
    max_b64_chars = int(math.ceil(max_bytes / 3.0)) * 4
    snippet = compact[:max_b64_chars]
    rem = len(snippet) % 4
    if rem:
        snippet = snippet + ("=" * (4 - rem))
    raw = base64.b64decode(snippet, validate=False)
    return raw[:max_bytes].decode("utf-8", errors="replace")


async def _fetch_file_text(
    http: httpx.AsyncClient,
    repo: str,
    path: str,
    ref: str,
    headers: dict[str, str],
    *,
    blob_sha: str | None = None,
    max_bytes: int = _MAX_KEY_FILE_BYTES,
) -> str | None:
    safe_path = _sanitize_repo_path(path)
    if not safe_path:
        log.warning("wiki: rejected unsafe file path %r for %s", path, repo)
        return None
    valid_sha = blob_sha if _is_valid_blob_sha(blob_sha) else None
    if blob_sha and not valid_sha:
        log.warning("wiki: rejected invalid blob sha %r for %s:%s", blob_sha, repo, safe_path)

    if valid_sha:
        try:
            cached = await store.arget(_blob_cache_key(repo, valid_sha))
        except Exception as exc:
            log.debug("wiki: blob cache read failed for %s (%s)", valid_sha[:12], type(exc).__name__)
            cached = None
        if isinstance(cached, str):
            return cached[:max_bytes]
    try:
        if valid_sha:
            # Read the exact blob from the indexed tree instead of asking for
            # the current branch tip, which may have advanced meanwhile.
            resp = await http.get(f"{GITHUB_API}/repos/{repo}/git/blobs/{valid_sha}", headers=headers)
        else:
            quoted_path = urllib.parse.quote(safe_path, safe="/")
            params = {"ref": ref} if (ref and _is_safe_branch(ref)) else None
            resp = await http.get(
                f"{GITHUB_API}/repos/{repo}/contents/{quoted_path}",
                params=params,
                headers=headers,
            )
        if resp.status_code != 200:
            return None
        data = _safe_json_dict(resp, f"file {safe_path}")
        if data.get("encoding") != "base64":
            return None
        text = _decode_bounded_base64(str(data.get("content") or ""), max_bytes)
    except Exception as exc:
        log.debug("wiki: could not fetch %s for %s (%s)", safe_path, repo, type(exc).__name__)
        return None
    if valid_sha:
        try:
            await store.arset(_blob_cache_key(repo, valid_sha), text, ex=_BLOB_CACHE_TTL_S)
        except Exception as exc:
            log.debug("wiki: could not cache blob %s for %s (%s)", valid_sha[:12], repo, type(exc).__name__)
    return text


def _looks_like_repo_file_path(token: str) -> bool:
    """Return True if a backticked span looks like a repository file path (not a URL, command, or MIME type)."""
    cand = token.strip().lstrip("./")
    if not cand or " " in cand or "\t" in cand:
        return False
    if "://" in cand or cand.startswith(("http:", "https:", "/", "@", "-")):
        return False
    if "/" not in cand:
        return False
    # Ignore obvious HTTP route templates or MIME types
    if "{" in cand or "}" in cand or ":" in cand:
        return False
    base = posixpath.basename(cand)
    if "." not in base:
        return False
    _, ext = posixpath.splitext(base.lower())
    return ext in _EXT_TO_LANG or ext in {".txt", ".cfg", ".ini", ".env", ".lock", ".xml", ".graphql", ".proto", ".vue", ".svelte"}


def _validate_grounded_llm_output(
    text: str,
    *,
    known_paths: set[str],
    known_modules: set[str],
    max_chars: int,
) -> str | None:
    """Validate LLM-generated wiki text for prompt-injection leaks and fabricated file paths.

    Returns sanitized bounded text, or ``None`` if the output is empty, leaks
    prompt-framing markers, or cites file paths that do not exist in the index.
    """
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if _PROMPT_LEAK_RE.search(cleaned):
        log.warning("wiki: rejected LLM output containing prompt-framing/injection artifacts")
        return None

    # Check backticked file paths against the real indexed repository
    if known_paths or known_modules:
        known_lower = {p.lower() for p in known_paths}
        mod_lower = {m.lower() for m in known_modules if m and m != "(root)"}
        for match in _BACKTICK_SPAN_RE.finditer(cleaned):
            raw_span = match.group(1).strip()
            if not _looks_like_repo_file_path(raw_span):
                continue
            norm_span = raw_span.lstrip("./").rstrip("/")
            norm_low = norm_span.lower()
            if norm_low in known_lower or norm_low in mod_lower:
                continue
            # Allow suffix match when a model cites a path relative to a subdirectory
            if any(p.endswith("/" + norm_low) for p in known_lower):
                continue
            log.warning("wiki: rejected LLM output citing unindexed file path %r", raw_span)
            return None

    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars].rsplit("\n", 1)[0].strip()
        if len(cut) < max_chars // 2:
            cut = cleaned[:max_chars].rsplit(" ", 1)[0].strip()
        cleaned = cut.rstrip() + "…"
    return cleaned or None


async def _synthesize_llm_overview(
    repo: str,
    description: str,
    languages: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    readme_excerpt: str,
    memories_summary: str,
    *,
    known_paths: set[str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Optionally generate a concise architecture overview via the configured LLM.
    Returns ``None`` if no LLM key is configured, on error, or if output fails grounding checks."""
    if not modules and not readme_excerpt:
        return None
    chain = llm_router.route_chain()
    if not any(llm_key_for(r.provider)[0] for r in chain):
        return None

    mod_lines = [
        f"- `{m['id']}` ({m['file_count']} files, {m['primary_language']}): {m['role']}"
        for m in modules[:10]
    ]
    lang_str = ", ".join(f"{l['name']} ({l['pct']}%)" for l in languages[:6]) or "unknown"
    prompt_parts = [
        f"Repository: {repo}",
        f"Languages: {lang_str}",
    ]
    if description:
        prompt_parts.append("Description:\n" + llm_router.untrusted_block("repo-description", description[:500]))
    if mod_lines:
        prompt_parts.append("Indexed Modules:\n" + llm_router.untrusted_block("repo-modules", "\n".join(mod_lines)))
    if readme_excerpt:
        prompt_parts.append("README excerpt:\n" + llm_router.untrusted_block("readme", readme_excerpt[:2000]))
    if memories_summary:
        prompt_parts.append("Key conventions:\n" + llm_router.untrusted_block("repo-memories", memories_summary[:1200]))
    prompt_parts.append(
        "Write a concise, grounded 2-paragraph technical architecture overview of this repository "
        "in Markdown (under 200 words). Only state facts directly supported by the module list and README. "
        "Never invent file paths, endpoints, services, or frameworks not shown above."
    )
    prompt = "\n\n".join(prompt_parts)

    messages = [
        {
            "role": "system",
            "content": llm_router.with_untrusted_policy(
                "You write crisp, factual repository architecture documentation grounded strictly in indexed repo files. "
                "Never fabricate file paths, API routes, or components."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    try:
        result = await llm_router.chat_completion(
            messages, repo=repo, pr_number=0, client=client, timeout_s=40.0, routes=chain
        )
    except Exception as exc:
        log.warning("wiki.index: LLM overview synthesis skipped (%s)", type(exc).__name__)
        return None
    # Include any file paths explicitly present in the provided prompt context
    # (e.g. README excerpt or matched memory rules) so we never falsely reject
    # grounded paths while still catching LLM-fabricated paths.
    extra_context_paths: set[str] = set()
    for text_src in (readme_excerpt, memories_summary):
        if text_src:
            for m in _BACKTICK_SPAN_RE.finditer(text_src):
                if _looks_like_repo_file_path(m.group(1)):
                    extra_context_paths.add(m.group(1).strip().lstrip("./"))
    known_mod_ids = {str(m.get("id") or "") for m in modules}
    return _validate_grounded_llm_output(
        result.content,
        known_paths=(known_paths or set()) | extra_context_paths,
        known_modules=known_mod_ids,
        max_chars=_MAX_OVERVIEW_CHARS,
    )


def _build_deterministic_overview(
    repo: str,
    branch: str,
    description: str,
    file_count: int,
    languages: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    *,
    truncated: bool = False,
) -> str:
    header = f"**{repo}**" + (f" — {description}" if description else "")
    if file_count == 0 or not modules:
        return f"{header}\n\nNo non-ignored files were found on `{branch}`."
    lang_desc = ", ".join(f"**{l['name']}** ({l['pct']}%)" for l in languages[:4]) or "mixed files"
    top_mod_desc = ", ".join(f"`{m['id']}` ({m['file_count']} files)" for m in modules[:5])
    trunc_note = " (tree truncated at indexing limit)" if truncated else ""
    return (
        f"{header}\n\nIndexed **{file_count}** files on `{branch}`{trunc_note} across **{len(modules)}** modules. "
        f"Primary languages: {lang_desc}. Main modules: {top_mod_desc}."
    )


async def index_repo(
    repo: str,
    *,
    force: bool = False,
    token: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Index a repository's tree, modules, manifests, and conventions into the Repo Wiki.

    Strictly refuses to run unless the user has manually enabled Repo Wiki for ``repo``.
    """
    norm_repo = _norm_repo(repo)
    settings = get_wiki_settings(repo)
    if not settings.get("enabled"):
        raise PermissionError(
            f"Repo Wiki is disabled for {repo}. Enable Repo Wiki for this repository before indexing."
        )

    if token is None:
        token, _ = await github_app.token_for_repo(repo)
    if not token:
        raise ValueError("No GitHub token configured for this repository.")

    headers = _gh_headers(token)

    # Serialize concurrent indexing for the same repo so parallel triggers
    # coalesce instead of duplicating GitHub/LLM calls or racing on writes.
    async with store.akey_lock(f"wikiindexlock:{norm_repo}", lease_s=60, wait_s=15.0):
        settings = get_wiki_settings(repo)
        if not settings.get("enabled"):
            raise PermissionError(
                f"Repo Wiki is disabled for {repo}. Enable Repo Wiki for this repository before indexing."
            )
        ignored_paths = _norm_ignored_paths(settings.get("ignored_paths"))

        client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=45.0)
        async with client_cm as http:
            # 1. Fetch repository metadata & default branch
            meta_resp = await http.get(f"{GITHUB_API}/repos/{repo}", headers=headers)
            if meta_resp.status_code != 200:
                raise ValueError(f"Failed to read repository metadata (HTTP {meta_resp.status_code})")
            meta = _safe_json_dict(meta_resp, f"repository metadata for {repo}")
            branch = str(meta.get("default_branch") or "main").strip() or "main"
            if not _is_safe_branch(branch):
                raise ValueError(f"Unsafe default branch name for {repo}: {branch!r}")
            description = str(meta.get("description") or "").strip()
            topics = [str(t).strip() for t in (meta.get("topics") or []) if str(t).strip()][:15]

            # 2. Fetch recursive git tree for default branch
            quoted_branch = urllib.parse.quote(branch, safe="")
            tree_resp = await http.get(
                f"{GITHUB_API}/repos/{repo}/git/trees/{quoted_branch}",
                params={"recursive": "1"},
                headers=headers,
            )
            if tree_resp.status_code == 409:
                # GitHub returns 409 ("Git Repository is empty.") for brand-new repos with 0 commits.
                tree_payload: dict[str, Any] = {"sha": "", "tree": [], "truncated": False}
            elif tree_resp.status_code != 200:
                raise ValueError(f"Failed to read git tree for {branch} (HTTP {tree_resp.status_code})")
            else:
                tree_payload = _safe_json_dict(tree_resp, f"git tree for {repo}@{branch}")

            indexed_sha = str(tree_payload.get("sha") or "")
            raw_tree = tree_payload.get("tree") if isinstance(tree_payload.get("tree"), list) else []

            # If unchanged and not forced, return cached index
            existing = get_wiki_index(repo)
            if (
                not force
                and existing
                and indexed_sha
                and existing.get("indexed_sha") == indexed_sha
                and existing.get("branch") == branch
                and existing.get("ignored_paths") == ignored_paths
                and existing.get("status") == "ready"
            ):
                return {**existing, "unchanged": True}

            # 3. Filter blobs (reject unsafe/traversal paths), preserve key files past cap
            key_candidates_lower = {c.lower() for c in _KEY_FILE_CANDIDATES}
            blobs: list[str] = []
            blob_shas: dict[str, str] = {}
            lower_to_real_key_file: dict[str, str] = {}
            ignored_count = 0
            total_tree_blobs = 0
            local_truncated = False

            for item in raw_tree:
                if not isinstance(item, dict) or item.get("type") != "blob":
                    continue
                safe_path = _sanitize_repo_path(item.get("path"))
                if not safe_path:
                    continue
                total_tree_blobs += 1
                if _is_ignored(safe_path, ignored_paths):
                    ignored_count += 1
                    continue
                raw_sha = str(item.get("sha") or "").strip()
                if _is_valid_blob_sha(raw_sha):
                    blob_shas[safe_path] = raw_sha
                low_path = safe_path.lower()
                if low_path in key_candidates_lower and low_path not in lower_to_real_key_file:
                    lower_to_real_key_file[low_path] = safe_path

                if len(blobs) < _MAX_TREE_FILES:
                    blobs.append(safe_path)
                else:
                    local_truncated = True

            # Ensure key documentation/manifest files are still present even if tree exceeded cap
            blob_set = set(blobs)
            for real_kf in lower_to_real_key_file.values():
                if real_kf not in blob_set:
                    blobs.append(real_kf)
                    blob_set.add(real_kf)

            lang_counts: Counter[str] = Counter()
            mod_files: dict[str, list[str]] = defaultdict(list)
            mod_langs: dict[str, Counter[str]] = defaultdict(Counter)
            mod_entrypoints: dict[str, list[str]] = defaultdict(list)

            for path in blobs:
                lang = _detect_lang(path)
                if lang and lang not in ("JSON", "Markdown", "YAML", "TOML"):
                    lang_counts[lang] += 1
                mkey = _module_key_for_path(path)
                mod_files[mkey].append(path)
                if lang:
                    mod_langs[mkey][lang] += 1
                if posixpath.basename(path).lower() in _ENTRYPOINT_NAMES:
                    mod_entrypoints[mkey].append(path)

            total_code_files = sum(lang_counts.values()) or 1
            languages = [
                {
                    "name": name,
                    "files": count,
                    "pct": round((count / total_code_files) * 100, 1),
                }
                for name, count in lang_counts.most_common(8)
            ]

            # 4. Cross-reference active repo memories
            active_memories = memory_service.list_memories(repo, status="active")
            profile = memory_service.get_repo_profile(repo)

            # Build module nodes
            sorted_mods = sorted(mod_files.items(), key=lambda kv: len(kv[1]), reverse=True)[:_MAX_MODULES]
            modules: list[dict[str, Any]] = []
            for mkey, files in sorted_mods:
                top_lang = mod_langs[mkey].most_common(1)[0][0] if mod_langs[mkey] else "Mixed"
                glob = "**" if mkey == "(root)" else f"{mkey}/**"
                matched_mem_ids = [
                    str(m["id"])
                    for m in active_memories
                    if any(
                        _glob_matches(sample_p, g)
                        for sample_p in files
                        for g in (m.get("scope_globs") or ["**"])
                        if g not in ("**", "*")
                    )
                ]
                modules.append({
                    "id": mkey,
                    "label": mkey,
                    "glob": glob,
                    "file_count": len(files),
                    "primary_language": top_lang,
                    "role": _infer_module_role(mkey, files, top_lang),
                    "entrypoints": mod_entrypoints[mkey][:5],
                    "sample_files": files[:8],
                    "memory_ids": matched_mem_ids[:20],
                })

            # 5. Fetch key documentation / manifest files (bounded concurrency & total byte budget)
            matched_candidates: list[str] = []
            for candidate in _KEY_FILE_CANDIDATES:
                real_path = lower_to_real_key_file.get(candidate.lower())
                if real_path and real_path not in matched_candidates:
                    matched_candidates.append(real_path)

            sem = asyncio.Semaphore(_MAX_KEY_FILE_CONCURRENCY)

            async def _fetch_one(kf_path: str) -> tuple[str, str | None]:
                async with sem:
                    text = await _fetch_file_text(
                        http, repo, kf_path, branch, headers, blob_sha=blob_shas.get(kf_path)
                    )
                    return kf_path, text

            fetched_pairs = await asyncio.gather(*(_fetch_one(p) for p in matched_candidates)) if matched_candidates else []

            key_files_found: list[str] = []
            readme_text = ""
            commands: dict[str, list[str]] = {"test": [], "build": [], "lint": [], "dev": []}
            fetched_bytes = 0

            for real_path, content in fetched_pairs:
                if content is None:
                    continue
                if fetched_bytes >= _MAX_TOTAL_KEY_FILE_BYTES:
                    break
                remaining = _MAX_TOTAL_KEY_FILE_BYTES - fetched_bytes
                bounded_content = content[:remaining]
                fetched_bytes += len(bounded_content.encode("utf-8", errors="ignore"))
                key_files_found.append(real_path)
                low_path = real_path.lower()
                if low_path == "readme.md" and not readme_text:
                    readme_text = bounded_content
                elif low_path == "package.json":
                    try:
                        pkg = json.loads(bounded_content)
                        scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
                        if isinstance(scripts, dict):
                            for sk, _sv in scripts.items():
                                sk_str = str(sk).strip()
                                if not sk_str or _CONTROL_CHAR_RE.search(sk_str):
                                    continue
                                sk_l = sk_str.lower()
                                cmd = f"npm run {sk_str}"
                                if "test" in sk_l and cmd not in commands["test"]:
                                    commands["test"].append(cmd)
                                elif "build" in sk_l and cmd not in commands["build"]:
                                    commands["build"].append(cmd)
                                elif ("lint" in sk_l or "typecheck" in sk_l) and cmd not in commands["lint"]:
                                    commands["lint"].append(cmd)
                                elif ("dev" in sk_l or "start" in sk_l) and cmd not in commands["dev"]:
                                    commands["dev"].append(cmd)
                    except Exception as exc:
                        log.debug("wiki.index: failed to parse %s for %s (%s)", real_path, repo, type(exc).__name__)

            if profile:
                for c in profile.get("test_commands") or []:
                    if str(c) not in commands["test"]:
                        commands["test"].append(str(c))
                for c in profile.get("build_commands") or []:
                    if str(c) not in commands["build"]:
                        commands["build"].append(str(c))
                for c in profile.get("lint_commands") or []:
                    if str(c) not in commands["lint"]:
                        commands["lint"].append(str(c))

            is_truncated = bool(tree_payload.get("truncated")) or local_truncated

            # 6. Synthesize overview narrative (LLM if available & non-empty repo, else deterministic)
            llm_narrative: str | None = None
            if blobs:
                mem_summary = "\n".join(f"- {m['text']}" for m in active_memories[:10])
                llm_narrative = await _synthesize_llm_overview(
                    repo,
                    description,
                    languages,
                    modules,
                    readme_text,
                    mem_summary,
                    known_paths=blob_set,
                    client=http,
                )

            if llm_narrative:
                overview_md = llm_narrative
            else:
                overview_md = _build_deterministic_overview(
                    repo,
                    branch,
                    description,
                    len(blobs),
                    languages,
                    modules,
                    truncated=is_truncated,
                )

            # Build structured pages
            pages: dict[str, dict[str, Any]] = {
                "overview": {
                    "title": "Overview & architecture narrative",
                    "summary": overview_md,
                    "ai_generated": bool(llm_narrative),
                    "description": description,
                    "topics": topics,
                    "readme_excerpt": readme_text[:1500].strip() if readme_text else "",
                },
                "getting_started": {
                    "title": "Commands & local development",
                    "commands": commands,
                    "key_files": key_files_found,
                },
            }

            index_payload: dict[str, Any] = {
                "repo": repo,
                "status": "ready",
                "branch": branch,
                "indexed_sha": indexed_sha,
                "ignored_paths": ignored_paths,
                "indexed_at": _now_iso(),
                "file_count": len(blobs),
                "total_tree_blobs": total_tree_blobs,
                "ignored_count": ignored_count,
                "truncated": is_truncated,
                "module_count": len(modules),
                "languages": languages,
                "modules": modules,
                "key_files": key_files_found,
                "pages": pages,
                "unchanged": False,
            }

            # Re-verify settings under wikilock before persisting so concurrent
            # disable or ignored_paths updates cannot be overwritten by a stale index.
            with store.key_lock(f"wikilock:{norm_repo}"):
                latest_settings = get_wiki_settings(repo)
                if not latest_settings.get("enabled"):
                    raise PermissionError(
                        f"Repo Wiki was disabled for {repo} during indexing; discarding snapshot."
                    )
                if _norm_ignored_paths(latest_settings.get("ignored_paths")) != ignored_paths:
                    raise ValueError(
                        f"Repo Wiki ignored_paths changed for {repo} during indexing; retry indexing."
                    )
                store.rset_json(dm.wiki_index_key(repo), index_payload)

            return index_payload


# ---------------------------------------------------------------------------
# Grounded Wiki Q&A
# ---------------------------------------------------------------------------


def _index_known_paths(index: dict[str, Any] | None) -> tuple[set[str], set[str]]:
    known_paths: set[str] = set()
    known_modules: set[str] = set()
    if not isinstance(index, dict):
        return known_paths, known_modules
    for kf in index.get("key_files") or []:
        if isinstance(kf, str) and kf:
            known_paths.add(kf)
    for mod in index.get("modules") or []:
        if not isinstance(mod, dict):
            continue
        mid = str(mod.get("id") or "")
        if mid:
            known_modules.add(mid)
        for p in (mod.get("sample_files") or []) + (mod.get("entrypoints") or []):
            if isinstance(p, str) and p:
                known_paths.add(p)
    return known_paths, known_modules


async def ask_wiki(
    repo: str,
    question: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Answer a question about ``repo`` grounded in its indexed Repo Wiki and memories."""
    _norm_repo(repo)
    if not is_wiki_enabled(repo):
        raise PermissionError(f"Repo Wiki is disabled for {repo}. Enable it first to ask questions.")

    q_clean = str(question or "").strip()
    if not q_clean:
        raise ValueError("question must not be empty")
    if len(q_clean) > _MAX_QUESTION_CHARS:
        q_clean = q_clean[:_MAX_QUESTION_CHARS].strip()

    index = get_wiki_index(repo)
    memories = memory_service.list_memories(repo, status="active")
    org = repo.split("/", 1)[0]
    org_memories = memory_service.list_org_memories(org, status="active")

    q_tokens = set(re.findall(r"[a-z0-9_./-]{2,}", q_clean.lower())) - {
        "what", "how", "are", "the", "for", "this", "repo", "with", "does", "about", "where", "which"
    }

    references: list[dict[str, Any]] = []

    # Match indexed modules
    if index:
        for mod in index.get("modules") or []:
            if not isinstance(mod, dict):
                continue
            hay = f"{mod.get('id', '')} {mod.get('role', '')} {mod.get('primary_language', '')} {' '.join(mod.get('sample_files') or [])}".lower()
            hits = sum(1 for t in q_tokens if t in hay)
            if hits > 0:
                references.append({
                    "score": hits * 3,
                    "label": f"Module: {mod['id']}",
                    "detail": f"{mod['role']} · {mod['file_count']} files · entrypoints: {', '.join(mod.get('entrypoints') or mod.get('sample_files', [])[:3])}",
                    "section": "architecture",
                    "badge": mod.get("primary_language") or "module",
                })

    # Match repo & org memories. Repository rules override identical inherited
    # org rules, matching live recall precedence.
    repo_rule_texts = {
        memory_service._norm_dedupe_text(str(m.get("text") or "")) for m in memories
    }
    inherited_org_memories = [
        om for om in org_memories
        if memory_service._norm_dedupe_text(str(om.get("text") or "")) not in repo_rule_texts
    ]
    for m in memories + [{**om, "inherited_org": org} for om in inherited_org_memories]:
        hay = f"{m.get('text', '')} {' '.join(m.get('scope_globs') or [])} {m.get('kind', '')}".lower()
        hits = sum(1 for t in q_tokens if t in hay)
        if hits > 0:
            references.append({
                "score": hits * 3 + (2 if m.get("blocking") else 0),
                "label": ", ".join(m.get("scope_globs") or ["**"]),
                "detail": str(m.get("text") or ""),
                "section": "incidents" if m.get("kind") == "incident" else "conventions",
                "badge": "org rule" if m.get("inherited_org") else ("blocking" if m.get("blocking") else str(m.get("kind") or "memory").replace("_", " ")),
            })

    references.sort(key=lambda r: r["score"], reverse=True)
    top_refs = [{k: v for k, v in r.items() if k != "score"} for r in references[:6]]

    # Only invoke the LLM when we actually have grounded repo context (indexed files or matched memories).
    has_grounded_context = bool(
        (index and (index.get("file_count", 0) > 0 or index.get("modules")))
        or top_refs
    )

    chain = llm_router.route_chain()
    answer_text = ""
    used_llm = False

    if has_grounded_context and any(llm_key_for(r.provider)[0] for r in chain):
        ctx_parts = [f"Repository: {repo}"]
        if index:
            ov = (index.get("pages") or {}).get("overview") or {}
            if ov.get("summary"):
                ctx_parts.append(
                    "Indexed Overview:\n" + llm_router.untrusted_block("wiki-overview", str(ov["summary"])[:1800])
                )
            mods = index.get("modules") or []
            if mods:
                mod_text = "\n".join(
                    f"- {m['id']} ({m['file_count']} files, {m['primary_language']}): {m['role']} | files: {', '.join(m.get('sample_files', [])[:5])}"
                    for m in mods[:10]
                    if isinstance(m, dict)
                )
                ctx_parts.append("Indexed Modules:\n" + llm_router.untrusted_block("wiki-modules", mod_text[:2500]))
        if top_refs:
            ref_text = "\n".join(f"- [{r['label']}] {r['detail']}" for r in top_refs)
            ctx_parts.append("Matched References:\n" + llm_router.untrusted_block("wiki-references", ref_text[:2000]))
        ctx_parts.append("Question: " + llm_router.untrusted_block("question", q_clean))

        messages = [
            {
                "role": "system",
                "content": llm_router.with_untrusted_policy(
                    "You are PR Agent's Repo Wiki assistant. Answer concisely (under 200 words) "
                    "using ONLY the provided indexed repository structure, modules, and memories. "
                    "Never fabricate file paths, endpoints, or behavior not supported by the context."
                ),
            },
            {"role": "user", "content": "\n\n".join(ctx_parts)},
        ]
        try:
            result = await llm_router.chat_completion(
                messages, repo=repo, pr_number=0, client=client, timeout_s=40.0, routes=chain
            )
            known_paths, known_modules = _index_known_paths(index)
            # Any path explicitly present in the prompt context (overview or matched refs) is grounded.
            for r in top_refs:
                for span in re.findall(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+", f"{r.get('label', '')} {r.get('detail', '')}"):
                    known_paths.add(span.lstrip("./"))
            validated = _validate_grounded_llm_output(
                result.content,
                known_paths=known_paths,
                known_modules=known_modules,
                max_chars=_MAX_QA_ANSWER_CHARS,
            )
            if validated:
                answer_text = validated
                used_llm = True
        except Exception as exc:
            log.warning("wiki.ask: LLM call failed (%s)", type(exc).__name__)

    if not answer_text:
        if top_refs:
            answer_text = (
                f"Found {len(top_refs)} grounded reference{'s' if len(top_refs) != 1 else ''} "
                f"across {repo}'s indexed architecture and memory."
            )
        elif not index:
            answer_text = (
                f"{repo} has Repo Wiki enabled but hasn't been indexed yet. "
                "Click 'Index repository' to scan the codebase structure."
            )
        else:
            answer_text = (
                f"No direct keyword matches found in {repo}'s indexed modules ({index.get('module_count', 0)} modules) "
                f"or active memories ({len(memories)} rules). Try asking about a specific module directory or convention."
            )

    return {
        "repo": repo,
        "question": q_clean,
        "answer": answer_text,
        "used_llm": used_llm,
        "indexed": index is not None,
        "references": top_refs,
    }


# ---------------------------------------------------------------------------
# High-Signal Wiki Context Retrieval for Reviews, Chat, and Workflow Context
# ---------------------------------------------------------------------------


def retrieve_wiki_context(
    repo: str,
    *,
    changed_paths: list[str] | None = None,
    query: str = "",
    max_chars: int = 2000,
    max_sections: int = 4,
) -> dict[str, Any]:
    """Retrieve concise, relevant, budget-bounded Repo Wiki context for reviews or chat.

    Strictly respects per-repo opt-in: returns empty context when Repo Wiki is disabled
    or has not been indexed yet. Output ``sections`` are compatible with
    ``backend.workflow.retrieval.ContextRetriever(..., wiki_sections=...)``.
    """
    _norm_repo(repo)
    budget = max(0, int(max_chars))
    section_limit = max(0, int(max_sections))
    enabled = is_wiki_enabled(repo)

    if not enabled or budget == 0 or section_limit == 0:
        return {
            "repo": repo,
            "enabled": enabled,
            "indexed": False,
            "indexed_sha": "",
            "branch": "",
            "truncated": False,
            "sections": [],
            "text": "",
            "used_chars": 0,
        }

    index = get_wiki_index(repo)
    if not index:
        return {
            "repo": repo,
            "enabled": True,
            "indexed": False,
            "indexed_sha": "",
            "branch": "",
            "truncated": False,
            "sections": [],
            "text": "",
            "used_chars": 0,
        }

    norm_paths = [p for p in (_sanitize_repo_path(cp) for cp in (changed_paths or [])) if p]
    q_tokens = set(re.findall(r"[a-z0-9_./-]{2,}", str(query or "").lower())) - {
        "what", "how", "are", "the", "for", "this", "repo", "with", "does", "about", "where", "which"
    }

    candidates: list[tuple[float, dict[str, Any]]] = []

    # 1. Score matching modules against changed_paths (highest signal) and query tokens
    for mod in index.get("modules") or []:
        if not isinstance(mod, dict):
            continue
        mod_id = str(mod.get("id") or "").strip()
        if not mod_id:
            continue
        glob = str(mod.get("glob") or "**")
        path_hits = 0
        for cp in norm_paths:
            if mod_id == "(root)":
                if "/" not in cp:
                    path_hits += 1
            elif cp == mod_id or cp.startswith(mod_id + "/") or _glob_matches(cp, glob):
                path_hits += 1

        hay = f"{mod_id} {mod.get('role', '')} {mod.get('primary_language', '')} {' '.join(mod.get('sample_files') or [])}".lower()
        q_hits = sum(1 for t in q_tokens if t in hay)

        if norm_paths or q_tokens:
            if path_hits == 0 and q_hits == 0:
                continue
            score = path_hits * 10.0 + q_hits * 3.0
        else:
            # No filter provided: include top modules by size with modest priority
            score = min(5.0, float(mod.get("file_count") or 0) / 10.0)

        entries = mod.get("entrypoints") or mod.get("sample_files") or []
        entry_str = ", ".join(str(e) for e in entries[:4])
        body = (
            f"{mod.get('role', 'Module')} ({mod.get('file_count', 0)} files, "
            f"{mod.get('primary_language', 'Mixed')})"
            + (f". Key files: {entry_str}." if entry_str else ".")
        )
        candidates.append((
            score,
            {
                "id": f"module:{mod_id}",
                "title": f"Module: {mod_id}",
                "path": None if mod_id == "(root)" else mod_id,
                "content": _PROMPT_LEAK_RE.sub("", body).strip(),
            },
        ))

    # 2. Include concise overview summary
    overview = ((index.get("pages") or {}).get("overview") or {})
    ov_summary = str(overview.get("summary") or "").strip()
    if ov_summary:
        # Overview is always useful background, ranked below direct module path hits
        candidates.append((
            4.0,
            {
                "id": "overview",
                "title": "Repository Overview",
                "path": None,
                "content": _PROMPT_LEAK_RE.sub("", ov_summary)[:700].strip(),
            },
        ))

    # 3. Include verified commands when query asks about test/build/lint/dev or budget allows
    gs = ((index.get("pages") or {}).get("getting_started") or {})
    cmds = gs.get("commands") if isinstance(gs.get("commands"), dict) else {}
    cmd_parts = [
        f"{k}: {', '.join(str(c) for c in v[:3])}"
        for k, v in cmds.items()
        if isinstance(v, list) and v
    ]
    if cmd_parts:
        cmd_hits = sum(1 for t in q_tokens if t in {"test", "tests", "build", "lint", "dev", "run", "command", "commands", "ci"})
        if cmd_hits > 0 or not (norm_paths or q_tokens):
            candidates.append((
                5.0 + cmd_hits * 3.0,
                {
                    "id": "commands",
                    "title": "Repository Commands",
                    "path": None,
                    "content": "; ".join(cmd_parts),
                },
            ))

    candidates.sort(key=lambda item: item[0], reverse=True)

    selected: list[dict[str, Any]] = []
    text_blocks: list[str] = []
    used_chars = 0
    seen_ids: set[str] = set()

    for _score, sec in candidates:
        if len(selected) >= section_limit:
            break
        if sec["id"] in seen_ids or not sec["content"]:
            continue
        block = f"### {sec['title']}\n{sec['content']}"
        sep_len = 2 if text_blocks else 0
        if used_chars + sep_len + len(block) > budget:
            remaining = budget - used_chars - sep_len
            if remaining < 80:
                continue
            trimmed_content = sec["content"][: max(0, remaining - len(sec["title"]) - 6)].rstrip() + "…"
            sec = {**sec, "content": trimmed_content}
            block = f"### {sec['title']}\n{trimmed_content}"
        seen_ids.add(sec["id"])
        selected.append(sec)
        text_blocks.append(block)
        used_chars += sep_len + len(block)

    text = "\n\n".join(text_blocks)
    return {
        "repo": repo,
        "enabled": True,
        "indexed": True,
        "indexed_sha": str(index.get("indexed_sha") or ""),
        "branch": str(index.get("branch") or ""),
        "truncated": bool(index.get("truncated", False)),
        "sections": selected,
        "text": text,
        "used_chars": len(text),
    }
