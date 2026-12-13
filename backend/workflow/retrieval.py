"""Hierarchical 10-tier context retrieval with shared immutable manifest-cached bundles.

Section 13 of the Helios architecture:
- Context is assembled strictly in priority order across 10 tiers, bounded by
  an explicit ``char_budget``.
- Combines path relevance, ``CodeGraph`` symbol/dependency/caller/interface/test
  queries, keyword scoring, repository instructions, historical findings, wiki
  sections, and architectural decisions.
- Produces an immutable ``ContextBundle`` cached by ``(manifest_hash, profile)``
  (and budget) so multiple specialist agents share the exact same artifact
  without rebuilding it.
- Explicitly tracks ``missing_evidence`` and ``coverage_complete``; never hides
  budget drops or unknown-language gaps.
"""
from __future__ import annotations

import json
import posixpath
import re
from enum import Enum
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field

from .code_graph import CodeGraph
from .context import (
    MANIFEST_TTL_S,
    ContextManifest,
    _backend_get,
    _backend_set,
)

__all__ = [
    "ContextTier",
    "TIER_PRIORITY",
    "ContextSection",
    "ContextBundle",
    "ContextRetriever",
    "bundle_cache_key",
]

BUNDLE_KEY_PREFIX = "wfctxbundle:"
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")


class ContextTier(str, Enum):
    """10-tier hierarchical context priority (highest -> lowest)."""

    CHANGED_LINES = "changed_lines"
    SURROUNDING_SYMBOLS = "surrounding_symbols"
    DIRECT_DEPENDENCIES = "direct_dependencies"
    CALLERS_CONSUMERS = "callers_consumers"
    INTERFACES_CONTRACTS = "interfaces_contracts"
    EXISTING_TESTS = "existing_tests"
    REPO_INSTRUCTIONS = "repo_instructions"
    HISTORICAL_FINDINGS = "historical_findings"
    WIKI_SECTIONS = "wiki_sections"
    ARCHITECTURAL_DECISIONS = "architectural_decisions"


TIER_PRIORITY: tuple[ContextTier, ...] = (
    ContextTier.CHANGED_LINES,
    ContextTier.SURROUNDING_SYMBOLS,
    ContextTier.DIRECT_DEPENDENCIES,
    ContextTier.CALLERS_CONSUMERS,
    ContextTier.INTERFACES_CONTRACTS,
    ContextTier.EXISTING_TESTS,
    ContextTier.REPO_INSTRUCTIONS,
    ContextTier.HISTORICAL_FINDINGS,
    ContextTier.WIKI_SECTIONS,
    ContextTier.ARCHITECTURAL_DECISIONS,
)

_TIER_RANK: dict[ContextTier, int] = {tier: idx + 1 for idx, tier in enumerate(TIER_PRIORITY)}

_PROFILE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "security": ("auth", "token", "secret", "permission", "rbac", "tenant", "sandbox", "exec", "redact"),
    "architecture": ("interface", "contract", "dependency", "schema", "api", "router", "module", "adr"),
    "performance": ("cache", "query", "batch", "pool", "async", "latency", "benchmark", "index"),
    "testing": ("test", "assert", "fixture", "mock", "spec", "regression", "verify"),
    "repair": ("fix", "patch", "error", "exception", "trace", "verify", "test"),
    "correctness": ("return", "state", "edge", "null", "none", "validate", "check"),
}


class ContextSection(BaseModel):
    model_config = ConfigDict(frozen=True)

    tier: ContextTier
    priority: int
    title: str
    path: str | None = None
    symbol: str | None = None
    content: str
    char_count: int
    score: float = 0.0
    truncated: bool = False
    precision: str = "precise"


class ContextBundle(BaseModel):
    """Immutable shared context artifact bound to a manifest hash + head SHA."""

    model_config = ConfigDict(frozen=True)

    manifest_hash: str
    head_sha: str
    profile: str = "default"
    char_budget: int
    used_chars: int
    sections: list[ContextSection] = Field(default_factory=list)
    coverage_complete: bool = True
    missing_evidence: list[str] = Field(default_factory=list)
    cache_hit: bool = False


def bundle_cache_key(manifest_hash: str, profile: str, char_budget: int) -> str:
    return f"{BUNDLE_KEY_PREFIX}{manifest_hash}:{str(profile or 'default').lower()}:{int(char_budget)}"


# ---------------------------------------------------------------------------
# Scoring helpers
# ---------------------------------------------------------------------------


def _tokenize(text: str) -> set[str]:
    return {m.group(0).lower() for m in _TOKEN_RE.finditer(text or "")}


def _path_relevance(path: str | None, changed_paths: list[str], profile: str) -> float:
    if not path:
        return 0.0
    low = path.lower()
    score = 0.0
    if path in changed_paths:
        score += 3.0
    else:
        p_dir = posixpath.dirname(low)
        for cp in changed_paths:
            cp_dir = posixpath.dirname(cp.lower())
            if p_dir and cp_dir and p_dir == cp_dir:
                score += 1.5
                break
            if p_dir and cp_dir and (p_dir.startswith(cp_dir + "/") or cp_dir.startswith(p_dir + "/")):
                score += 0.75
                break
    for kw in _PROFILE_KEYWORDS.get(profile.lower(), ()):
        if kw in low:
            score += 0.5
    return score


def _keyword_score(text: str, query_tokens: set[str], profile: str) -> float:
    if not text:
        return 0.0
    tokens = _tokenize(text)
    overlap = len(tokens & query_tokens) if query_tokens else 0
    profile_hits = sum(1 for kw in _PROFILE_KEYWORDS.get(profile.lower(), ()) if kw in tokens)
    return float(overlap) * 0.4 + float(profile_hits) * 0.6


def _extract_symbol_excerpt(
    file_text: str,
    line: int,
    window: int = 8,
    *,
    lines: list[str] | None = None,
) -> str:
    split_lines = lines if lines is not None else file_text.splitlines()
    if not split_lines:
        return ""
    start = max(0, line - 1)
    end = min(len(split_lines), start + window)
    return "\n".join(split_lines[start:end])


def _normalize_named_items(
    items: list[Any] | dict[str, str] | None,
    default_prefix: str,
) -> list[tuple[str, str, str | None]]:
    """Normalize dict/list inputs into ``(title, content, optional_path)`` tuples."""
    if not items:
        return []
    out: list[tuple[str, str, str | None]] = []
    if isinstance(items, dict):
        for k in sorted(items):
            out.append((str(k), str(items[k]), str(k) if "/" in str(k) or "." in str(k) else None))
        return out
    for idx, item in enumerate(items):
        if isinstance(item, str):
            out.append((f"{default_prefix} #{idx + 1}", item, None))
        elif isinstance(item, dict):
            title = str(item.get("title") or item.get("id") or item.get("file") or f"{default_prefix} #{idx + 1}")
            path = str(item["file"]) if item.get("file") else (str(item["path"]) if item.get("path") else None)
            content = str(
                item.get("content")
                or item.get("body")
                or item.get("summary")
                or item.get("decision")
                or json.dumps(item, sort_keys=True, default=str)
            )
            out.append((title, content, path))
        else:
            out.append((f"{default_prefix} #{idx + 1}", str(item), None))
    return out


def _manifest_changed_paths(manifest: ContextManifest) -> list[str]:
    paths: list[str] = []
    for item in manifest.changed_files or []:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict) and item.get("path"):
            paths.append(str(item["path"]))
    return sorted(set(paths))


def _budget_available(remaining_budget: dict[str, Any] | int | float | None) -> tuple[bool, bool]:
    """Return ``(has_any_budget, has_comfortable_budget)``."""
    if remaining_budget is None:
        return True, True
    if isinstance(remaining_budget, (int, float)):
        val = float(remaining_budget)
        return val > 0, val >= 2000
    if isinstance(remaining_budget, dict):
        if remaining_budget.get("exhausted") is True:
            return False, False
        for key in ("chars", "char_budget", "tokens", "remaining_usd", "retrieval_expansions", "budget"):
            if key in remaining_budget and remaining_budget[key] is not None:
                try:
                    val = float(remaining_budget[key])
                except (TypeError, ValueError):
                    continue
                if val <= 0:
                    return False, False
        # Check comfortable headroom if numeric signals exist
        if "chars" in remaining_budget:
            try:
                return True, float(remaining_budget["chars"]) >= 2000
            except (TypeError, ValueError):
                pass
        if "tokens" in remaining_budget:
            try:
                return True, float(remaining_budget["tokens"]) >= 1000
            except (TypeError, ValueError):
                pass
        return True, True
    return False, False


# ---------------------------------------------------------------------------
# Retriever
# ---------------------------------------------------------------------------


class ContextRetriever:
    """Builds and caches shared immutable ``ContextBundle`` artifacts."""

    def __init__(
        self,
        *,
        backend: Any = None,
        default_char_budget: int = 24_000,
    ) -> None:
        self._backend = backend
        self.default_char_budget = max(256, int(default_char_budget))
        self._cache: dict[str, ContextBundle] = {}
        self.build_count: int = 0
        self.cache_hits: int = 0

    def _load_cached(self, key: str) -> ContextBundle | None:
        hit = self._cache.get(key)
        if hit is not None:
            self.cache_hits += 1
            return hit.model_copy(update={"cache_hit": True})
        if self._backend is not None:
            raw = _backend_get(self._backend, key)
            if raw is not None:
                try:
                    bundle = ContextBundle(**json.loads(raw))
                    self._cache[key] = bundle
                    self.cache_hits += 1
                    return bundle.model_copy(update={"cache_hit": True})
                except Exception:  # nosec B110 - corrupt cache entry rebuilds cleanly
                    pass
        return None

    def _store_cached(self, key: str, bundle: ContextBundle) -> None:
        clean = bundle.model_copy(update={"cache_hit": False})
        self._cache[key] = clean
        if self._backend is not None:
            _backend_set(
                self._backend,
                key,
                json.dumps(clean.model_dump(mode="json"), sort_keys=True, separators=(",", ":")),
                MANIFEST_TTL_S,
            )

    def retrieve(
        self,
        manifest: ContextManifest,
        *,
        profile: str = "default",
        char_budget: int | None = None,
        diffs: dict[str, str] | None = None,
        file_texts: dict[str, str] | None = None,
        code_graph: CodeGraph | None = None,
        repo_instructions: list[Any] | dict[str, str] | None = None,
        historical_findings: list[Any] | None = None,
        wiki_sections: list[Any] | dict[str, str] | None = None,
        architectural_decisions: list[Any] | dict[str, str] | None = None,
        query_terms: Iterable[str] | None = None,
        force_refresh: bool = False,
    ) -> ContextBundle:
        """Build or fetch the shared immutable ``ContextBundle`` for ``(manifest, profile)``."""
        budget = max(1, int(char_budget if char_budget is not None else self.default_char_budget))
        prof = str(profile or "default").strip().lower()
        cache_key = bundle_cache_key(manifest.context_hash, prof, budget)

        has_fresh_artifacts = bool(diffs or file_texts or code_graph is not None)
        if not force_refresh:
            cached = self._load_cached(cache_key)
            if cached is not None and (cached.coverage_complete or not has_fresh_artifacts):
                return cached

        self.build_count += 1
        changed_paths = _manifest_changed_paths(manifest)
        texts = dict(file_texts or {})
        diff_map = dict(diffs or {})

        cg = code_graph
        if cg is None and texts:
            cg = CodeGraph()
            cg.update_files(texts)
        elif cg is not None and texts:
            cg.update_files(texts)

        # Build query tokens for keyword scoring
        query_tokens: set[str] = set()
        for p in changed_paths:
            query_tokens.update(_tokenize(p))
        for sym in manifest.changed_symbols or []:
            query_tokens.update(_tokenize(str(sym)))
        for term in query_terms or ():
            query_tokens.update(_tokenize(str(term)))
        if cg is not None:
            for p in changed_paths:
                entry = cg.get_entry(p)
                if entry is not None:
                    for s in entry.symbol_names:
                        query_tokens.add(s.lower())

        missing_evidence: list[str] = []
        candidates: list[dict[str, Any]] = []

        def add_candidate(
            tier: ContextTier,
            title: str,
            content: str,
            *,
            path: str | None = None,
            symbol: str | None = None,
            precision: str = "precise",
            bonus: float = 0.0,
        ) -> None:
            body = (content or "").strip()
            if not body:
                return
            score = (
                bonus
                + _path_relevance(path, changed_paths, prof)
                + _keyword_score(f"{title}\n{body}", query_tokens, prof)
            )
            candidates.append({
                "tier": tier,
                "priority": _TIER_RANK[tier],
                "title": title,
                "path": path,
                "symbol": symbol,
                "content": body,
                "score": round(score, 4),
                "precision": precision,
            })

        # Tier 1: CHANGED_LINES
        for p in changed_paths:
            if p in diff_map and diff_map[p].strip():
                add_candidate(
                    ContextTier.CHANGED_LINES,
                    f"Changed lines: {p}",
                    diff_map[p],
                    path=p,
                    precision="precise",
                    bonus=5.0,
                )
            elif p in texts and texts[p].strip():
                add_candidate(
                    ContextTier.CHANGED_LINES,
                    f"Changed file: {p}",
                    texts[p],
                    path=p,
                    precision="precise",
                    bonus=4.0,
                )
            else:
                missing_evidence.append(f"missing_changed_content:{p}")

        # Tier 2: SURROUNDING_SYMBOLS
        changed_symbol_names: list[str] = []
        if cg is not None:
            for p in changed_paths:
                entry = cg.get_entry(p)
                if entry is None:
                    continue
                file_lines = texts.get(p, "").splitlines()
                for sym in entry.symbols:
                    changed_symbol_names.append(sym.name)
                    excerpt = _extract_symbol_excerpt(
                        "", sym.line, window=10, lines=file_lines
                    )
                    body = excerpt or f"{sym.kind} {sym.name} (line {sym.line})"
                    add_candidate(
                        ContextTier.SURROUNDING_SYMBOLS,
                        f"Symbol {sym.kind} {sym.name} in {p}:{sym.line}",
                        body,
                        path=p,
                        symbol=sym.name,
                        precision=entry.precision,
                        bonus=3.0 if sym.exported else 1.5,
                    )

        # Tier 3: DIRECT_DEPENDENCIES
        if cg is not None:
            import_edges = cg.import_edges()
            dep_paths: set[str] = set()
            for p in changed_paths:
                dep_paths.update(import_edges.get(p, set()))
            dep_paths -= set(changed_paths)
            for dep in sorted(dep_paths):
                dep_entry = cg.get_entry(dep)
                body = texts.get(dep) or (
                    f"Exports: {', '.join(dep_entry.exports)}" if dep_entry else ""
                )
                add_candidate(
                    ContextTier.DIRECT_DEPENDENCIES,
                    f"Direct dependency: {dep}",
                    body,
                    path=dep,
                    precision=dep_entry.precision if dep_entry else "unknown",
                    bonus=2.5,
                )

        # Tier 4: CALLERS_CONSUMERS
        if cg is not None:
            impact = cg.downstream_impact(changed_paths)
            seen_callers: set[tuple[str, str | None]] = set()
            for sym_name in sorted(set(changed_symbol_names)):
                for consumer in cg.consumers_of(sym_name):
                    cfile = consumer["file"]
                    if cfile in changed_paths:
                        continue
                    key = (cfile, sym_name)
                    if key in seen_callers:
                        continue
                    seen_callers.add(key)
                    snippet = texts.get(cfile, f"Consumers of {sym_name} ({', '.join(consumer['reasons'])})")
                    add_candidate(
                        ContextTier.CALLERS_CONSUMERS,
                        f"Consumer {cfile} -> {sym_name}",
                        snippet,
                        path=cfile,
                        symbol=sym_name,
                        precision=consumer["precision"],
                        bonus=2.5,
                    )
            for dep in impact["direct_dependents"]:
                if not any(f == dep for f, _ in seen_callers):
                    dep_entry = cg.get_entry(dep)
                    add_candidate(
                        ContextTier.CALLERS_CONSUMERS,
                        f"Direct dependent: {dep}",
                        texts.get(dep, f"Imports changed file ({dep})"),
                        path=dep,
                        precision=dep_entry.precision if dep_entry else "unknown",
                        bonus=2.0,
                    )

        # Tier 5: INTERFACES_CONTRACTS
        if cg is not None:
            contract_types: set[str] = set()
            for p in changed_paths:
                entry = cg.get_entry(p)
                if entry is None:
                    continue
                for sym in entry.symbols:
                    if sym.kind in ("class", "interface", "trait", "struct", "record", "type"):
                        contract_types.add(sym.name)
                for edge in entry.inheritance:
                    contract_types.add(edge.base)
            for tname in sorted(contract_types):
                for dep in cg.interface_dependents(tname):
                    dep_file = dep["file"]
                    add_candidate(
                        ContextTier.INTERFACES_CONTRACTS,
                        f"Interface dependent {dep['symbol']} ({dep['kind']} {tname}) in {dep_file}",
                        texts.get(dep_file, f"{dep['symbol']} {dep['kind']} {tname}"),
                        path=dep_file,
                        symbol=dep["symbol"],
                        precision=dep["precision"],
                        bonus=2.5,
                    )
        for contract in manifest.repository_contracts or []:
            add_candidate(
                ContextTier.INTERFACES_CONTRACTS,
                "Repository contract",
                str(contract),
                precision="metadata",
                bonus=1.5,
            )

        # Tier 6: EXISTING_TESTS
        matched_tests: set[str] = set()
        if cg is not None:
            for p in changed_paths:
                matched_tests.update(cg.tests_covering(p))
        for tpath in sorted(matched_tests):
            t_entry = cg.get_entry(tpath) if cg is not None else None
            add_candidate(
                ContextTier.EXISTING_TESTS,
                f"Existing test: {tpath}",
                texts.get(tpath, f"Matched test file: {tpath}"),
                path=tpath,
                precision=t_entry.precision if t_entry else "unknown",
                bonus=2.0,
            )
        non_doc_changed = [
            p for p in changed_paths
            if not p.lower().endswith((".md", ".rst", ".txt"))
            and "test" not in posixpath.basename(p.lower())
        ]
        if non_doc_changed and not matched_tests:
            missing_evidence.append("missing_existing_tests_for_changed_files")

        # Tier 7: REPO_INSTRUCTIONS
        for title, body, path in _normalize_named_items(repo_instructions, "Repo instruction"):
            add_candidate(
                ContextTier.REPO_INSTRUCTIONS,
                title,
                body,
                path=path,
                precision="metadata",
                bonus=1.5,
            )

        # Tier 8: HISTORICAL_FINDINGS
        all_hist = list(historical_findings or [])
        if not all_hist and manifest.internal_findings:
            all_hist.extend(manifest.internal_findings)
        for title, body, path in _normalize_named_items(all_hist, "Historical finding"):
            add_candidate(
                ContextTier.HISTORICAL_FINDINGS,
                title,
                body,
                path=path,
                precision="metadata",
                bonus=1.0,
            )

        # Tier 9: WIKI_SECTIONS
        for title, body, path in _normalize_named_items(wiki_sections, "Wiki section"):
            add_candidate(
                ContextTier.WIKI_SECTIONS,
                title,
                body,
                path=path,
                precision="metadata",
                bonus=0.8,
            )

        # Tier 10: ARCHITECTURAL_DECISIONS
        for title, body, path in _normalize_named_items(architectural_decisions, "ADR"):
            add_candidate(
                ContextTier.ARCHITECTURAL_DECISIONS,
                title,
                body,
                path=path,
                precision="metadata",
                bonus=0.6,
            )

        # Coverage gap checks (honest reporting)
        if manifest.coverage is not None and not manifest.coverage.complete:
            missing_evidence.append("manifest_index_coverage_incomplete")
        for gap in manifest.coverage_gaps or []:
            missing_evidence.append(f"manifest_coverage_gap:{gap}")
        if cg is not None:
            cg_cov = cg.coverage_summary()
            if not cg_cov["complete"]:
                missing_evidence.append(
                    f"code_graph_incomplete:unknown_files={cg_cov['unknown_files']}"
                )
            for p in changed_paths:
                if cg.get_entry(p) is None:
                    missing_evidence.append(f"code_graph_missing_changed_path:{p}")
        elif changed_paths:
            missing_evidence.append("no_code_graph_indexed")

        # Deterministic sort: tier priority ASC, score DESC, path/title ASC
        candidates.sort(
            key=lambda c: (
                c["priority"],
                -c["score"],
                c["path"] or "",
                c["title"],
            )
        )

        # Pack into char_budget strictly in priority order
        sections: list[ContextSection] = []
        used = 0
        dropped_tiers: set[str] = set()
        truncated_high_priority = False

        for cand in candidates:
            remaining = budget - used
            if remaining <= 0:
                dropped_tiers.add(cand["tier"].value)
                continue
            body = cand["content"]
            truncated = False
            if len(body) > remaining:
                # For high-priority tiers (1..6), include a truncated slice if meaningful space remains
                if cand["priority"] <= 6 and remaining >= 32:
                    body = body[: remaining - 15] + "\n...[truncated]"
                    truncated = True
                    truncated_high_priority = True
                else:
                    dropped_tiers.add(cand["tier"].value)
                    continue
            sections.append(
                ContextSection(
                    tier=cand["tier"],
                    priority=cand["priority"],
                    title=cand["title"],
                    path=cand["path"],
                    symbol=cand["symbol"],
                    content=body,
                    char_count=len(body),
                    score=cand["score"],
                    truncated=truncated,
                    precision=cand["precision"],
                )
            )
            used += len(body)

        for tier_name in sorted(dropped_tiers):
            missing_evidence.append(f"budget_omitted_tier:{tier_name}")

        deduped_missing = sorted(set(missing_evidence))
        coverage_complete = (
            not truncated_high_priority
            and not any(
                m.startswith((
                    "missing_changed_content:",
                    "manifest_index_coverage_incomplete",
                    "manifest_coverage_gap:",
                    "code_graph_incomplete:",
                    "no_code_graph_indexed",
                ))
                for m in deduped_missing
            )
            and not any(
                t in dropped_tiers
                for t in (
                    ContextTier.CHANGED_LINES.value,
                    ContextTier.SURROUNDING_SYMBOLS.value,
                    ContextTier.DIRECT_DEPENDENCIES.value,
                    ContextTier.CALLERS_CONSUMERS.value,
                )
            )
        )

        bundle = ContextBundle(
            manifest_hash=manifest.context_hash,
            head_sha=manifest.head_sha,
            profile=prof,
            char_budget=budget,
            used_chars=used,
            sections=sections,
            coverage_complete=coverage_complete,
            missing_evidence=deduped_missing,
            cache_hit=False,
        )
        self._store_cached(cache_key, bundle)
        return bundle

    def should_expand_retrieval(
        self,
        risk_band: str,
        bundle: ContextBundle,
        remaining_budget: dict[str, Any] | int | float | None,
    ) -> bool:
        """Decide whether to spend budget on an expanded retrieval pass."""
        has_budget, comfortable = _budget_available(remaining_budget)
        if not has_budget:
            return False
        if bundle.coverage_complete and not bundle.missing_evidence:
            return False

        band = str(risk_band or "low").strip().lower()
        if band in ("critical", "high"):
            return (not bundle.coverage_complete) or bool(bundle.missing_evidence)
        if band == "normal":
            high_value_gap = (not bundle.coverage_complete) or any(
                m.startswith((
                    "missing_changed_content:",
                    "missing_existing_tests",
                    "budget_omitted_tier:callers_consumers",
                    "budget_omitted_tier:direct_dependencies",
                    "budget_omitted_tier:interfaces_contracts",
                ))
                for m in bundle.missing_evidence
            )
            return high_value_gap and comfortable
        # Low-risk PRs stay within initial bounded retrieval budget.
        return False
