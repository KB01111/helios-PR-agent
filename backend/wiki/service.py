"""Repo Wiki service: strict per-repo manual opt-in, real GitHub tree indexing,
module & architecture graph generation, structured wiki pages, and grounded Q&A.

Storage layout (Redis via ``store.py``, JSON values):
- ``wiki:{repo}:settings``  ``WikiSettings`` (``enabled`` defaults to ``False``)
- ``wiki:{repo}:index``     indexed repo structure, modules, pages, and metadata
"""
from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import posixpath
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]


try:  # cwd=backend
    import datamodel as dm
    import github_app
    import store
    from memory import service as memory_service
    from sandboxes.providers_review import (
        DEFAULT_LLM_MODEL,
        LEGACY_DEFAULT_LLM_MODELS,
        LLM_PROVIDERS,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        _glob_matches,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend.memory import service as memory_service  # type: ignore[no-redef]
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        DEFAULT_LLM_MODEL,
        LEGACY_DEFAULT_LLM_MODELS,
        LLM_PROVIDERS,
        OPENROUTER_FALLBACK_MODEL,
        _OPENROUTER_RETRY_STATUSES,
        _extract_choice_content,
        adapt_llm_payload,
        _glob_matches,
        llm_chat_request,
        llm_key_for,
        resolve_llm_provider,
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
# Git blobs are immutable, so text read for a blob SHA never goes stale. Caching
# it means a re-index only downloads key files that actually changed.
_BLOB_CACHE_TTL_S = 30 * 24 * 3600


def _blob_cache_key(repo: str, blob_sha: str) -> str:
    return f"wikiblob:{repo.lower()}:{blob_sha}"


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
        norm = p.replace("\\", "/").lstrip("/")
        if norm and norm not in cleaned:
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
        except Exception:
            pass
    return dm.WikiSettings().model_dump()


def is_wiki_enabled(repo: str) -> bool:
    """Return True only when a user has explicitly enabled Repo Wiki for ``repo``."""
    return bool(get_wiki_settings(repo).get("enabled", False))


def update_wiki_settings(repo: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Update per-repo Wiki settings (including manual enable/disable)."""
    key = dm.wiki_settings_key(repo)
    with store.key_lock(f"wikilock:{repo.lower()}"):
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


def get_wiki_index(repo: str) -> dict[str, Any] | None:
    """Return the persisted wiki index for ``repo``, or ``None`` if never indexed."""
    raw = store.rget_json(dm.wiki_index_key(repo))
    return raw if isinstance(raw, dict) else None


def clear_wiki_index(repo: str) -> bool:
    """Delete the persisted wiki index for ``repo``."""
    with store.key_lock(f"wikilock:{repo.lower()}"):
        return store.rdelete(dm.wiki_index_key(repo)) > 0


def get_wiki_state(repo: str) -> dict[str, Any]:
    """Return combined opt-in settings + index status/payload for ``repo``."""
    settings = get_wiki_settings(repo)
    index = get_wiki_index(repo) if settings.get("enabled") else None
    has_index = get_wiki_index(repo) is not None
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
    if top in ("src", "packages", "apps", "services", "libs") and len(parts) >= 3:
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


async def _fetch_file_text(
    http: httpx.AsyncClient,
    repo: str,
    path: str,
    ref: str,
    headers: dict[str, str],
    *,
    blob_sha: str | None = None,
) -> str | None:
    if blob_sha:
        try:
            cached = await store.arget(_blob_cache_key(repo, blob_sha))
        except Exception:
            cached = None
        if isinstance(cached, str):
            return cached
    try:
        if blob_sha:
            # Read the exact blob from the indexed tree instead of asking for
            # the current branch tip, which may have advanced meanwhile.
            resp = await http.get(f"{GITHUB_API}/repos/{repo}/git/blobs/{blob_sha}", headers=headers)
        else:
            resp = await http.get(
                f"{GITHUB_API}/repos/{repo}/contents/{path}",
                params={"ref": ref} if ref else None,
                headers=headers,
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or data.get("encoding") != "base64":
            return None
        raw = base64.b64decode(str(data.get("content") or ""), validate=False)
        text = raw[:_MAX_KEY_FILE_BYTES].decode("utf-8", errors="replace")
    except Exception:
        return None
    if blob_sha:
        try:
            await store.arset(_blob_cache_key(repo, blob_sha), text, ex=_BLOB_CACHE_TTL_S)
        except Exception as exc:
            log.debug("wiki: could not cache blob %s for %s (%s)", blob_sha[:12], repo, type(exc).__name__)
    return text


async def _synthesize_llm_overview(
    repo: str,
    description: str,
    languages: list[dict[str, Any]],
    modules: list[dict[str, Any]],
    readme_excerpt: str,
    memories_summary: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Optionally generate a concise architecture overview via the configured LLM.
    Returns ``None`` if no LLM key is configured or on error (caller uses deterministic summary)."""
    llm_provider = resolve_llm_provider(os.environ.get("LLM_PROVIDER"))
    llm_key, _ = llm_key_for(llm_provider)
    if not llm_key:
        return None
    configured_model = os.environ.get("LLM_MODEL", "").strip()
    if not configured_model or (
        llm_provider != "openrouter"
        and (configured_model == DEFAULT_LLM_MODEL or configured_model in LEGACY_DEFAULT_LLM_MODELS or configured_model.startswith("openrouter/"))
    ):
        configured_model = LLM_PROVIDERS[llm_provider]["default_model"]

    mod_lines = [
        f"- `{m['id']}` ({m['file_count']} files, {m['primary_language']}): {m['role']}"
        for m in modules[:10]
    ]
    lang_str = ", ".join(f"{l['name']} ({l['pct']}%)" for l in languages[:6]) or "unknown"
    prompt = (
        f"Repository: {repo}\n"
        f"Description: {description or '(none)'}\n"
        f"Languages: {lang_str}\n\n"
        f"Modules:\n" + "\n".join(mod_lines) + "\n\n"
        + (f"README excerpt:\n{readme_excerpt[:2000]}\n\n" if readme_excerpt else "")
        + (f"Key conventions:\n{memories_summary[:1200]}\n\n" if memories_summary else "")
        + "Write a concise, grounded 2-paragraph technical architecture overview of this repository "
        "in Markdown (under 200 words). Only state facts directly supported by the module list and README."
    )

    llm_url, extra_headers, send_model = llm_chat_request(llm_provider, configured_model, repo, 0)
    req_headers = {
        "Authorization": f"Bearer {llm_key}",
        "Content-Type": "application/json",
        **extra_headers,
    }
    messages = [
        {
            "role": "system",
            "content": "You write crisp, factual repository architecture documentation grounded strictly in indexed repo files.",
        },
        {"role": "user", "content": prompt},
    ]

    client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=45.0)
    try:
        async with client_cm as http:
            resp = await http.post(
                llm_url,
                headers=req_headers,
                json=adapt_llm_payload(llm_url, {"model": send_model, "messages": messages, **({"stream": False} if llm_provider == "omniroute" else {})}),
            )
            text = _extract_choice_content(resp.json()) if resp.status_code == 200 else ""
            if (
                llm_provider == "openrouter"
                and send_model != OPENROUTER_FALLBACK_MODEL
                and (resp.status_code in _OPENROUTER_RETRY_STATUSES or (resp.status_code == 200 and not text))
            ):
                resp = await http.post(
                    llm_url,
                    headers=req_headers,
                    json={"model": OPENROUTER_FALLBACK_MODEL, "messages": messages},
                )
                if resp.status_code == 200:
                    text = _extract_choice_content(resp.json())
            return text.strip() if text and text.strip() else None
    except Exception as exc:
        log.warning("wiki.index: LLM overview synthesis skipped (%s)", type(exc).__name__)
        return None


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
    dm.wiki_settings_key(repo)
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
    ignored_paths = _norm_ignored_paths(settings.get("ignored_paths"))

    client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=45.0)
    async with client_cm as http:
        # 1. Fetch repository metadata & default branch
        meta_resp = await http.get(f"{GITHUB_API}/repos/{repo}", headers=headers)
        if meta_resp.status_code != 200:
            raise ValueError(f"Failed to read repository metadata (HTTP {meta_resp.status_code})")
        meta = meta_resp.json() if isinstance(meta_resp.json(), dict) else {}
        branch = str(meta.get("default_branch") or "main")
        description = str(meta.get("description") or "").strip()
        topics = [str(t) for t in (meta.get("topics") or []) if t][:15]

        # 2. Fetch recursive git tree for default branch
        tree_resp = await http.get(
            f"{GITHUB_API}/repos/{repo}/git/trees/{branch}",
            params={"recursive": "1"},
            headers=headers,
        )
        if tree_resp.status_code != 200:
            raise ValueError(f"Failed to read git tree for {branch} (HTTP {tree_resp.status_code})")
        tree_payload = tree_resp.json() if isinstance(tree_resp.json(), dict) else {}
        indexed_sha = str(tree_payload.get("sha") or "")
        raw_tree = tree_payload.get("tree") if isinstance(tree_payload.get("tree"), list) else []
        blob_shas = {
            str(item.get("path") or "").strip(): str(item.get("sha") or "")
            for item in raw_tree
            if isinstance(item, dict) and item.get("type") == "blob" and item.get("path")
        }

        # If unchanged and not forced, return cached index
        existing = get_wiki_index(repo)
        if (
            not force
            and existing
            and indexed_sha
            and existing.get("indexed_sha") == indexed_sha
            and existing.get("ignored_paths") == ignored_paths
            and existing.get("status") == "ready"
        ):
            return {**existing, "unchanged": True}

        # 3. Filter blobs & compute languages + modules
        blobs: list[str] = []
        ignored_count = 0
        for item in raw_tree:
            if not isinstance(item, dict) or item.get("type") != "blob":
                continue
            path = str(item.get("path") or "").strip()
            if not path:
                continue
            if _is_ignored(path, ignored_paths):
                ignored_count += 1
                continue
            blobs.append(path)
            if len(blobs) >= _MAX_TREE_FILES:
                break

        lang_counts: Counter[str] = Counter()
        mod_files: dict[str, list[str]] = defaultdict(list)
        mod_langs: dict[str, Counter[str]] = defaultdict(Counter)
        mod_entrypoints: dict[str, list[str]] = defaultdict(list)
        blob_set = set(blobs)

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

        # 5. Fetch key documentation / manifest files
        key_files_found: list[str] = []
        readme_text = ""
        commands: dict[str, list[str]] = {"test": [], "build": [], "lint": [], "dev": []}

        for candidate in _KEY_FILE_CANDIDATES:
            if candidate not in blob_set:
                continue
            content = await _fetch_file_text(
                http, repo, candidate, branch, headers, blob_sha=blob_shas.get(candidate)
            )
            if content is None:
                continue
            key_files_found.append(candidate)
            if candidate.lower() == "readme.md" and not readme_text:
                readme_text = content
            elif candidate == "package.json":
                try:
                    pkg = json.loads(content)
                    scripts = pkg.get("scripts") if isinstance(pkg, dict) else {}
                    if isinstance(scripts, dict):
                        for sk, sv in scripts.items():
                            sk_l = str(sk).lower()
                            cmd = f"npm run {sk}"
                            if "test" in sk_l and cmd not in commands["test"]:
                                commands["test"].append(cmd)
                            elif "build" in sk_l and cmd not in commands["build"]:
                                commands["build"].append(cmd)
                            elif ("lint" in sk_l or "typecheck" in sk_l) and cmd not in commands["lint"]:
                                commands["lint"].append(cmd)
                            elif ("dev" in sk_l or "start" in sk_l) and cmd not in commands["dev"]:
                                commands["dev"].append(cmd)
                except Exception:
                    pass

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

        # 6. Synthesize overview narrative (LLM if available, deterministic fallback)
        mem_summary = "\n".join(f"- {m['text']}" for m in active_memories[:10])
        llm_narrative = await _synthesize_llm_overview(
            repo,
            description,
            languages,
            modules,
            readme_text,
            mem_summary,
            client=http,
        )

        if llm_narrative:
            overview_md = llm_narrative
        else:
            lang_desc = ", ".join(f"**{l['name']}** ({l['pct']}%)" for l in languages[:4]) or "mixed files"
            top_mod_desc = ", ".join(f"`{m['id']}` ({m['file_count']} files)" for m in modules[:5]) or "root"
            overview_md = (
                f"**{repo}**"
                + (f" — {description}" if description else "")
                + f"\n\nIndexed **{len(blobs)}** files on `{branch}` across **{len(modules)}** modules. "
                f"Primary languages: {lang_desc}. Main modules: {top_mod_desc}."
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
            "ignored_count": ignored_count,
            "truncated": bool(tree_payload.get("truncated")),
            "module_count": len(modules),
            "languages": languages,
            "modules": modules,
            "key_files": key_files_found,
            "pages": pages,
            "unchanged": False,
        }

        with store.key_lock(f"wikilock:{repo.lower()}"):
            store.rset_json(dm.wiki_index_key(repo), index_payload)

        return index_payload


# ---------------------------------------------------------------------------
# Grounded Wiki Q&A
# ---------------------------------------------------------------------------


async def ask_wiki(
    repo: str,
    question: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Answer a question about ``repo`` grounded in its indexed Repo Wiki and memories."""
    dm.wiki_settings_key(repo)
    if not is_wiki_enabled(repo):
        raise PermissionError(f"Repo Wiki is disabled for {repo}. Enable it first to ask questions.")

    q_clean = str(question or "").strip()
    if not q_clean:
        raise ValueError("question must not be empty")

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

    # Try LLM synthesis when configured
    llm_provider = resolve_llm_provider(os.environ.get("LLM_PROVIDER"))
    llm_key, _ = llm_key_for(llm_provider)
    answer_text = ""
    used_llm = False

    if llm_key:
        configured_model = os.environ.get("LLM_MODEL", "").strip()
        if not configured_model or (
            llm_provider != "openrouter"
            and (configured_model == DEFAULT_LLM_MODEL or configured_model in LEGACY_DEFAULT_LLM_MODELS or configured_model.startswith("openrouter/"))
        ):
            configured_model = LLM_PROVIDERS[llm_provider]["default_model"]

        ctx_parts = [f"Repository: {repo}"]
        if index:
            ov = (index.get("pages") or {}).get("overview") or {}
            if ov.get("summary"):
                ctx_parts.append("Indexed Overview:\n" + str(ov["summary"]))
            mods = index.get("modules") or []
            if mods:
                ctx_parts.append(
                    "Indexed Modules:\n"
                    + "\n".join(
                        f"- {m['id']} ({m['file_count']} files, {m['primary_language']}): {m['role']} | files: {', '.join(m.get('sample_files', [])[:5])}"
                        for m in mods[:10]
                    )
                )
        if top_refs:
            ctx_parts.append(
                "Matched References:\n" + "\n".join(f"- [{r['label']}] {r['detail']}" for r in top_refs)
            )
        ctx_parts.append(f"Question: {q_clean}")

        llm_url, extra_headers, send_model = llm_chat_request(llm_provider, configured_model, repo, 0)
        req_headers = {
            "Authorization": f"Bearer {llm_key}",
            "Content-Type": "application/json",
            **extra_headers,
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "You are PR Agent's Repo Wiki assistant. Answer concisely (under 200 words) "
                    "using ONLY the provided indexed repository structure, modules, and memories."
                ),
            },
            {"role": "user", "content": "\n\n".join(ctx_parts)},
        ]
        client_cm = contextlib.nullcontext(client) if client is not None else gh_http.client(timeout=45.0)
        try:
            async with client_cm as http:
                resp = await http.post(
                    llm_url,
                    headers=req_headers,
                    json=adapt_llm_payload(llm_url, {"model": send_model, "messages": messages, **({"stream": False} if llm_provider == "omniroute" else {})}),
                )
                if resp.status_code == 200:
                    answer_text = _extract_choice_content(resp.json()).strip()
                    used_llm = bool(answer_text)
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
