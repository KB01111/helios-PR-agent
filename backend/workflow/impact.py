"""Static impact analysis over provided file texts (pure stdlib).

Honest-coverage rule: whenever the index is incomplete (total > indexed,
parse errors, unsupported file kinds, a changed file missing from the
texts) we NEVER claim "no importers" -- importer lists are emptied and a
"coverage incomplete" warning is emitted instead.
"""
from __future__ import annotations

import ast
import posixpath
import re
from dataclasses import dataclass, field
from typing import Any

from .code_graph import (
    CPP_EXTS,
    CSHARP_EXTS,
    RUST_EXTS,
    CodeGraph,
)
from .context import IndexCoverage

__all__ = ["FileImpact", "ImpactReport", "analyze_impact", "classify_path"]

PY_EXTS = (".py",)
TS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
HEURISTIC_EXTRA_EXTS = RUST_EXTS + CSHARP_EXTS + CPP_EXTS
TRANSITIVE_CAP = 20

_IMPORT_FROM_RE = re.compile(r"""from\s+['"]([^'"]+)['"]""")
_IMPORT_SIDE_RE = re.compile(r"""import\s+['"]([^'"]+)['"]""")
_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_EXPORT_FROM_RE = re.compile(r"""export\s+[^'"]*?from\s+['"]([^'"]+)['"]""")
_FUNC_RE = re.compile(r"(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)")
_CLASS_RE = re.compile(r"(?:export\s+)?class\s+([A-Za-z_$][\w$]*)")
_ARROW_RE = re.compile(r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(")
_CONST_RE = re.compile(r"(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=")


@dataclass
class FileImpact:
    path: str
    kind: str = "source"
    symbols: list[str] = field(default_factory=list)
    imports: list[str] = field(default_factory=list)
    importers_direct: list[str] = field(default_factory=list)
    importers_transitive: list[str] = field(default_factory=list)
    matched_tests: list[str] = field(default_factory=list)
    precision: str = "unknown"


@dataclass
class ImpactReport:
    files: list[FileImpact] = field(default_factory=list)
    risk_score: int = 0
    risk_band: str = "low"
    coverage: IndexCoverage = field(
        default_factory=lambda: IndexCoverage(complete=True, indexed_files=0, total_files=0)
    )
    warnings: list[str] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    graph_coverage: dict[str, Any] = field(default_factory=dict)
    sensitive_surfaces: dict[str, list[str]] = field(default_factory=dict)


_TEST_SOURCE_EXTS = (
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cs",
    ".cpp", ".cc", ".c", ".h", ".hpp", ".swift", ".scala",
)


def _classify(path: str) -> tuple[str, set[str]]:
    base = posixpath.basename(path)
    p = path.lower()
    stem = base.lower()
    flags: set[str] = set()
    is_cs_test = (
        stem.endswith(("_test.cs", "_tests.cs", ".test.cs", ".tests.cs"))
        or stem in ("test.cs", "tests.cs")
        or (base.endswith(("Test.cs", "Tests.cs")) and len(base) > 7)
    )
    if ("/tests/" in p or p.startswith("tests/")
            or (stem.startswith("test_") and stem.endswith(_TEST_SOURCE_EXTS))
            or stem.endswith(("_test.py", "_test.rs", "_test.cpp", "_test.cc"))
            or is_cs_test
            or ".test." in p or ".spec." in p
            or stem in ("conftest.py",)):
        flags.add("test")
    if "/docs/" in p or p.startswith("docs/") or p.endswith((".md", ".rst")):
        flags.add("docs")
    if ".github/workflows/" in p or "/workflow" in p or "workflow" in stem or "/ci/" in p:
        flags.add("workflow")
    if any(w in p for w in ("auth", "login", "session", "token", "permission", "oauth", "security")):
        flags.add("auth")
        flags.add("security_sensitive")
    if any(w in p for w in ("db", "database", "migration", "schema", "orm")) or p.endswith(".sql"):
        flags.add("db")
    if p.endswith((".tsx", ".jsx", ".css", ".scss")) or any(
            seg in p for seg in ("/components/", "/pages/", "/ui/", "/frontend/", "/views/")):
        flags.add("ui")
    if any(w in p for w in ("perf", "benchmark", "cache")):
        flags.add("perf")
    for primary in ("test", "docs", "workflow", "auth", "db", "ui", "perf"):
        if primary in flags:
            return primary, flags
    return "source", flags


def classify_path(path: str) -> tuple[str, set[str]]:
    """Public path classifier: ``(kind, flags)``.

    ``kind`` is the primary classification (``test``/``docs``/``workflow``/
    ``auth``/``db``/``ui``/``perf``/``source``); ``flags`` carries every
    attribute the path matched, so callers can reason about a path without
    re-implementing the rules.
    """
    return _classify(path)


def _is_test_path(path: str) -> bool:
    return _classify(path)[0] == "test"


def _parse_python(text: str) -> tuple[list[str], list[str], list[tuple[int, str]]]:
    """(symbols, import_targets, relative_imports_with_level)"""
    tree = ast.parse(text)
    symbols: list[str] = []
    imports: list[str] = []
    rel: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(node.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                imports.append(a.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                # Relative import: resolve ONLY against the package, never
                # also as an absolute top-level module.
                if node.module:
                    rel.append((node.level, node.module))
                else:
                    for a in node.names:
                        rel.append((node.level, a.name))
            elif node.module:
                imports.append(node.module)
    # Calls -> symbols (spec: imports, defs/classes, calls->symbols)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            name = fn.attr if isinstance(fn, ast.Attribute) else (
                fn.id if isinstance(fn, ast.Name) else None)
            if name and name not in symbols:
                symbols.append(name)
    return symbols, imports, rel


def _parse_ts(text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    for rx in (_FUNC_RE, _CLASS_RE, _ARROW_RE, _CONST_RE):
        for m in rx.finditer(text):
            if m.group(1) not in symbols:
                symbols.append(m.group(1))
    imports: list[str] = []
    for rx in (_IMPORT_FROM_RE, _IMPORT_SIDE_RE, _REQUIRE_RE, _EXPORT_FROM_RE):
        for m in rx.finditer(text):
            if m.group(1) not in imports:
                imports.append(m.group(1))
    return symbols, imports


def _py_module_candidates(module: str, importer: str, level: int = 0) -> list[str]:
    parts = module.split(".") if module else []
    if level:
        base = posixpath.dirname(importer)
        for _ in range(level - 1):
            base = posixpath.dirname(base)
        mod_path = "/".join(([base] if base and base != "." else []) + parts)
    else:
        mod_path = "/".join(parts)
    return [f"{mod_path}.py", f"{mod_path}/__init__.py"]


class _PathIndex:
    """Path lookups built once per ``analyze_impact`` call."""

    def __init__(self, paths: Any) -> None:
        self.paths: set[str] = set(paths)
        self.sorted_paths: list[str] = sorted(self.paths)
        self.by_suffix: dict[str, list[str]] = {}
        self.by_stem: dict[str, list[str]] = {}
        for p in self.sorted_paths:
            segs = p.split("/")
            for i in range(len(segs)):
                self.by_suffix.setdefault("/".join(segs[i:]), []).append(p)
            stem = posixpath.splitext(segs[-1])[0]
            self.by_stem.setdefault(stem, []).append(p)


def _as_index(all_paths: Any) -> _PathIndex:
    return all_paths if isinstance(all_paths, _PathIndex) else _PathIndex(all_paths)


def _resolve_py(imports: list[str], rel: list[tuple[int, str]], importer: str,
                all_paths: Any) -> set[str]:
    index = _as_index(all_paths)
    targets: set[str] = set()

    def match(cands: list[str]) -> None:
        for c in cands:
            if c in index.paths:
                targets.add(c)
                return
        # suffix match: a/b/c.py provided as src/a/b/c.py etc. (deterministic:
        # by_suffix lists are in sorted-path order).
        for c in cands:
            hits = index.by_suffix.get(c)
            if hits:
                targets.add(hits[0])
                return

    for imp in imports:
        match(_py_module_candidates(imp, importer))
    for level, mod in rel:
        match(_py_module_candidates(mod, importer, level))
    return targets


def _core_segments(path: str) -> list[str]:
    core = posixpath.splitext(path)[0]
    if core.endswith("/index"):
        core = core[: -len("/index")]
    return [s for s in core.split("/") if s]


def _resolve_ts(imports: list[str], importer: str, all_paths: Any,
                warnings: list[str] | None = None) -> set[str]:
    index = _as_index(all_paths)
    targets: set[str] = set()
    exts = ["", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py"]
    base_dir = posixpath.dirname(importer)
    for imp in imports:
        cands: list[str] = []
        if imp.startswith("."):
            joined = posixpath.normpath(posixpath.join(base_dir, imp)) if base_dir else posixpath.normpath(imp)
            for ext in exts:
                cands.append(joined + ext)
                cands.append(joined + "/index" + ext)
            for c in cands:
                if c in index.paths:
                    targets.add(c)
                    break
            else:
                for c in cands:
                    hits = index.by_suffix.get(c.lstrip("./"))
                    if hits:
                        targets.add(hits[0])
                        break
        else:
            # Bare/alias specifier (e.g. "@/b/client"): score candidates by
            # longest matching suffix segments of the specifier path, never
            # by unordered basename alone. Ties: sorted-first + warning.
            imp_core = imp[2:] if imp.startswith("@/") else imp.lstrip("@/")
            imp_segs = [s for s in imp_core.split("/") if s]
            stem = imp_segs[-1] if imp_segs else ""
            scored: list[tuple[int, str]] = []
            for p in index.by_stem.get(stem, []):
                cand_segs = _core_segments(p)
                score = 0
                while (score < len(imp_segs) and score < len(cand_segs)
                       and imp_segs[-1 - score] == cand_segs[-1 - score]):
                    score += 1
                if score:
                    scored.append((score, p))
            if scored:
                best = max(s for s, _p in scored)
                tied = sorted(p for s, p in scored if s == best)
                targets.add(tied[0])
                if len(tied) > 1 and warnings is not None:
                    warnings.append(
                        f"ambiguous import '{imp}' in {importer}: tied "
                        f"candidates {', '.join(tied)}; chose {tied[0]}")
    targets.discard(importer)
    return targets


def _test_matches(path: str, test_path: str, texts: dict[str, str],
                  edges: dict[str, set[str]], transitive: dict[str, list[str]]) -> bool:
    stem = posixpath.splitext(posixpath.basename(path))[0]
    tp = test_path.lower()
    tsp = posixpath.splitext(posixpath.basename(tp))[0]
    if tsp in (f"test_{stem}", f"{stem}_test") or ".test." in tp and stem in tp or ".spec." in tp and stem in tp:
        return True
    if test_path in transitive.get(path, []):
        return True
    if path in edges.get(test_path, set()):
        return True
    body = texts.get(test_path, "")
    return stem in body


def analyze_impact(
    file_texts: dict[str, str],
    *,
    changed_paths: Any = None,
    total_files: int | None = None,
    allow_heuristic_languages: bool = False,
    graph: CodeGraph | None = None,
) -> ImpactReport:
    texts = dict(file_texts or {})
    changed = list(changed_paths) if changed_paths is not None else list(texts.keys())
    total = int(total_files) if total_files is not None else len(texts)
    warnings: list[str] = []

    cg = graph if graph is not None else CodeGraph()
    cg.update_files(texts, remove_missing=(total_files is None))
    cg_edges = cg.import_edges()

    parse_errors: list[str] = []
    unsupported: list[str] = []
    heuristic_extra: list[str] = []
    symbols_by: dict[str, list[str]] = {}
    imports_by: dict[str, list[str]] = {}
    precision_by: dict[str, str] = {}
    edges: dict[str, set[str]] = {p: set() for p in texts}  # importer -> importees
    path_index = _PathIndex(texts.keys())

    for path in sorted(texts):
        text = texts[path]
        low = path.lower()
        if low.endswith(PY_EXTS):
            try:
                symbols, imports, rel = _parse_python(text)
                precision_by[path] = "precise"
            except SyntaxError:
                parse_errors.append(path)
                symbols, imports, rel = [], [], []
                precision_by[path] = "unknown"
            symbols_by[path] = symbols
            imports_by[path] = imports
            edges[path] = _resolve_py(imports, rel, path, path_index)
        elif low.endswith(TS_EXTS):
            symbols, imports = _parse_ts(text)
            symbols_by[path] = symbols
            imports_by[path] = imports
            precision_by[path] = "heuristic"
            edges[path] = _resolve_ts(imports, path, path_index, warnings)
        elif low.endswith(HEURISTIC_EXTRA_EXTS):
            entry = cg.get_entry(path)
            symbols_by[path] = entry.symbol_names if entry is not None else []
            imports_by[path] = list(entry.imports) if entry is not None else []
            precision_by[path] = entry.precision if entry is not None else "heuristic"
            edges[path] = set(cg_edges.get(path, set()))
            heuristic_extra.append(path)
        else:
            unsupported.append(path)
            symbols_by[path] = []
            imports_by[path] = []
            precision_by[path] = "unknown"

    missing_changed = sorted(set(changed) - set(texts))
    heuristic_blocks_complete = bool(heuristic_extra) and not allow_heuristic_languages
    complete = (
        bool(texts)
        and total <= len(texts)
        and not parse_errors
        and not unsupported
        and not heuristic_blocks_complete
        and not missing_changed
    )
    if not texts:
        warnings.append("coverage incomplete: no files indexed (empty index)")
    if not complete:
        warnings.append("coverage incomplete: impact graph is partial; "
                        "importers/consumers cannot be ruled out")
    if total > len(texts):
        warnings.append(f"index truncated: {len(texts)} of {total} files indexed")
    for p in parse_errors:
        warnings.append(f"parse error: {p}")
    for p in heuristic_extra:
        if heuristic_blocks_complete:
            warnings.append(
                f"heuristic-only language indexing (partial cross-module coverage): {p}"
            )
    for p in unsupported:
        warnings.append(f"unsupported file kind (not indexed for imports/symbols): {p}")
    for p in missing_changed:
        warnings.append(f"changed file not in index: {p}")

    coverage = IndexCoverage(
        complete=complete,
        indexed_files=len(texts),
        total_files=total,
        truncated=total > len(texts),
        omitted=missing_changed,
    )

    # Reverse graph + transitive closure (capped, deterministic BFS).
    direct: dict[str, list[str]] = {p: [] for p in texts}
    for importer in sorted(edges):
        for importee in sorted(edges[importer]):
            if importee in direct and importer not in direct[importee]:
                direct[importee].append(importer)

    transitive: dict[str, list[str]] = {}
    transitive_full: dict[str, set[str]] = {}
    for path in texts:
        # Full BFS for counting/risk; the stored list is capped for display.
        seen: list[str] = []
        queue = sorted(direct.get(path, []))
        qi = 0
        visited = set()
        while qi < len(queue):
            cur = queue[qi]
            qi += 1
            if cur in visited or cur == path:
                continue
            visited.add(cur)
            if len(seen) < TRANSITIVE_CAP:
                seen.append(cur)
            for nxt in sorted(direct.get(cur, [])):
                if nxt not in visited and nxt not in queue:
                    queue.append(nxt)
        transitive[path] = seen
        transitive_full[path] = visited

    test_paths = sorted(p for p in texts if _is_test_path(p))
    files: list[FileImpact] = []
    for path in sorted(texts):
        kind, _flags = _classify(path)
        matched: list[str] = []
        if kind != "test":
            matched_set = {
                t for t in test_paths
                if _test_matches(path, t, texts, edges, transitive)
            }
            if path.lower().endswith(HEURISTIC_EXTRA_EXTS):
                matched_set.update(cg.tests_covering(path))
            matched = sorted(matched_set)
        files.append(FileImpact(
            path=path,
            kind=kind,
            symbols=symbols_by.get(path, []),
            imports=imports_by.get(path, []),
            importers_direct=[] if not complete else sorted(direct.get(path, [])),
            importers_transitive=[] if not complete else transitive.get(path, []),
            matched_tests=matched,
            precision=precision_by.get(path, "unknown"),
        ))

    # Deterministic risk scoring.
    by_path = {f.path: f for f in files}
    changed_flags: set[str] = set()
    changed_symbol_count = 0
    transitive_total = 0
    missing_tests = False
    for p in changed:
        if p not in by_path:
            continue
        _k, fl = _classify(p)
        changed_flags |= fl
        changed_symbol_count += len(by_path[p].symbols)
        transitive_total += len(transitive_full.get(p, set())) if complete else 0
        if _k not in ("test", "docs") and not by_path[p].matched_tests:
            missing_tests = True

    score = 0
    if "auth" in changed_flags or "security_sensitive" in changed_flags:
        score += 25
    if "workflow" in changed_flags:
        score += 20
    if "db" in changed_flags:
        score += 20
    score += min(25, transitive_total)
    score += min(15, changed_symbol_count)
    if missing_tests:
        score += 15
    if not complete:
        score += 5
    score = max(0, min(100, int(score)))

    if score >= 70:
        band = "critical"
    elif score >= 40:
        band = "high"
    elif score >= 20:
        band = "normal"
    else:
        band = "low"

    changed_present = [p for p in changed if p in by_path]
    changed_symbols = sorted({s for p in changed_present for s in by_path[p].symbols})
    all_matched_tests = sorted({t for p in changed_present for t in by_path[p].matched_tests})
    if complete:
        consumers = (", ".join(sorted({i for p in changed_present
                                        for i in transitive_full.get(p, set())}))
                     or "none found in indexed files")
        contracts = ", ".join(changed_symbols) or "no public symbols found in indexed changed files"
        unverified = "none beyond indexed texts" if not warnings else "; ".join(warnings)
    else:
        consumers = "unknown: coverage incomplete; importers cannot be ruled out"
        contracts = ("unknown: coverage incomplete; changed public symbols may be "
                     "incomplete" if changed_symbols else
                     "unknown: coverage incomplete")
        unverified = "; ".join(warnings) or "coverage incomplete"

    summary = {
        "what_changed": ", ".join(sorted(changed)) or "unknown: no changed paths provided",
        "why": "unknown: rationale not present in provided texts",
        "affected": ", ".join(sorted({q for p in changed_present
                                       for q in [p] + sorted(transitive_full.get(p, set()))})) or "unknown",
        "consumers": consumers,
        "contracts": contracts,
        "regressions": "unknown: no execution evidence provided; regressions cannot be ruled out",
        "tests": ", ".join(all_matched_tests) if all_matched_tests else
                 "unknown: no matched tests found in provided texts",
        "unverified": unverified,
    }

    return ImpactReport(
        files=files,
        risk_score=score,
        risk_band=band,
        coverage=coverage,
        warnings=warnings,
        summary=summary,
        graph_coverage=cg.coverage_summary(),
        sensitive_surfaces=cg.touches_sensitive_surface(changed),
    )
