"""Symbol-based repository code graph with content-addressed incremental caching.

Standalone (stdlib + pydantic; optional ``tree_sitter`` acceleration if
installed, never required).

Honest-coverage rule:
- Python files are parsed with stdlib ``ast`` (``precision="precise"``).
- TypeScript / JavaScript, Rust, C#, and C / C++ files use language-specific
  parsers (``precision="heuristic"`` unless a tree-sitter parser is active).
- Any other file extension or unparseable source is explicitly marked
  ``precision="unknown"`` and counted in ``unknown_files`` -- this module NEVER
  claims complete coverage when unknown or unparseable files are present.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import posixpath
import re
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

__all__ = [
    "PrecisionLevel",
    "SymbolDef",
    "BlobIndexEntry",
    "BlobIndexCache",
    "CodeGraph",
    "detect_language",
    "content_sha256",
    "index_file_content",
    "HAS_TREE_SITTER",
    "PY_EXTS",
    "TS_EXTS",
    "RUST_EXTS",
    "CSHARP_EXTS",
    "CPP_EXTS",
    "SUPPORTED_EXTS",
]

PrecisionLevel = Literal["precise", "heuristic", "unknown"]

HAS_TREE_SITTER: bool = importlib.util.find_spec("tree_sitter") is not None

PY_EXTS: tuple[str, ...] = (".py",)
TS_EXTS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
RUST_EXTS: tuple[str, ...] = (".rs",)
CSHARP_EXTS: tuple[str, ...] = (".cs",)
CPP_EXTS: tuple[str, ...] = (".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx")
SUPPORTED_EXTS: tuple[str, ...] = PY_EXTS + TS_EXTS + RUST_EXTS + CSHARP_EXTS + CPP_EXTS

BLOB_INDEX_PREFIX = "wfcodeidx:"
BLOB_INDEX_TTL_S = 14 * 24 * 3600

_CALL_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "return", "sizeof", "typeof",
    "function", "class", "struct", "enum", "trait", "impl", "match", "new",
    "delete", "throw", "else", "do", "case", "default", "using", "namespace",
    "super", "this", "self", "await", "async", "yield", "import", "from",
    "export", "const", "let", "var", "fn", "pub", "mut", "let", "where",
    "static_cast", "dynamic_cast", "reinterpret_cast", "const_cast",
})

# ---------------------------------------------------------------------------
# Language detection & hashing
# ---------------------------------------------------------------------------


def detect_language(path: str) -> str:
    low = path.lower()
    if low.endswith(PY_EXTS):
        return "python"
    if low.endswith((".ts", ".tsx")):
        return "typescript"
    if low.endswith((".js", ".jsx", ".mjs", ".cjs")):
        return "javascript"
    if low.endswith(RUST_EXTS):
        return "rust"
    if low.endswith(CSHARP_EXTS):
        return "csharp"
    if low.endswith(CPP_EXTS):
        return "cpp"
    return "unknown"


def content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _cache_key(sha: str, language: str) -> str:
    return f"{language}:{sha}"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class SymbolDef(BaseModel):
    name: str
    kind: str  # class, function, method, interface, type, struct, enum, trait, record, impl
    line: int = 1
    bases: list[str] = Field(default_factory=list)
    parent: str | None = None
    is_test: bool = False
    exported: bool = True


class InheritanceEdge(BaseModel):
    symbol: str
    base: str
    kind: str = "inherits"  # inherits | implements | impl_trait


class BlobIndexEntry(BaseModel):
    """Content-addressed index entry for a single file blob."""

    content_sha256: str
    language: str
    precision: PrecisionLevel
    symbols: list[SymbolDef] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)
    imported_symbols: list[str] = Field(default_factory=list)
    relative_imports: list[tuple[int, str]] = Field(default_factory=list)
    exports: list[str] = Field(default_factory=list)
    calls: list[str] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    inheritance: list[InheritanceEdge] = Field(default_factory=list)
    test_symbols: list[str] = Field(default_factory=list)
    parse_error: str | None = None

    @property
    def symbol_names(self) -> list[str]:
        seen: list[str] = []
        for sym in self.symbols:
            if sym.name not in seen:
                seen.append(sym.name)
        return seen


# ---------------------------------------------------------------------------
# Backend helpers (optional persistence; works with InMemoryLedgerBackend/store)
# ---------------------------------------------------------------------------


def _backend_get(backend: Any, key: str) -> str | None:
    if backend is None:
        return None
    if hasattr(backend, "get"):
        val = backend.get(key)
    elif hasattr(backend, "rget"):
        val = backend.rget(key)
    else:
        return None
    return None if val is None else (val if isinstance(val, str) else str(val))


def _backend_set(backend: Any, key: str, val: str, ttl: int | None = BLOB_INDEX_TTL_S) -> None:
    if backend is None:
        return
    if hasattr(backend, "set") and hasattr(backend, "nx_set"):
        try:
            backend.set(key, val, ttl)
        except TypeError:
            backend.set(key, val)
    elif hasattr(backend, "rset"):
        backend.rset(key, val, ex=ttl)
    elif hasattr(backend, "set"):
        try:
            backend.set(key, val, ttl)
        except TypeError:
            backend.set(key, val)


# ---------------------------------------------------------------------------
# Content-addressed incremental blob cache
# ---------------------------------------------------------------------------


class BlobIndexCache:
    """Content-addressed cache keyed by ``(sha256(content), language)``.

    Optionally backed by a KV persistence backend (``wfcodeidx:<lang>:<sha>``).
    Unchanged blobs are never re-parsed.
    """

    def __init__(self, backend: Any = None, *, ttl: int | None = BLOB_INDEX_TTL_S) -> None:
        self._mem: dict[str, BlobIndexEntry] = {}
        self._backend = backend
        self._ttl = ttl
        self.hits: int = 0
        self.misses: int = 0

    def get(self, sha: str, language: str) -> BlobIndexEntry | None:
        key = _cache_key(sha, language)
        entry = self._mem.get(key)
        if entry is not None:
            self.hits += 1
            return entry
        raw = _backend_get(self._backend, f"{BLOB_INDEX_PREFIX}{key}")
        if raw is not None:
            try:
                entry = BlobIndexEntry(**json.loads(raw))
                self._mem[key] = entry
                self.hits += 1
                return entry
            except Exception:  # nosec B110 - corrupt cached blob falls back to re-index
                pass
        return None

    def put(self, entry: BlobIndexEntry) -> None:
        key = _cache_key(entry.content_sha256, entry.language)
        self._mem[key] = entry
        if self._backend is not None:
            _backend_set(
                self._backend,
                f"{BLOB_INDEX_PREFIX}{key}",
                json.dumps(entry.model_dump(mode="json"), sort_keys=True, separators=(",", ":")),
                self._ttl,
            )

    def get_or_index(self, content: str, language: str) -> tuple[BlobIndexEntry, bool]:
        """Return ``(entry, cache_hit)``."""
        sha = content_sha256(content)
        cached = self.get(sha, language)
        if cached is not None:
            return cached, True
        self.misses += 1
        entry = index_file_content(content, language, sha=sha)
        self.put(entry)
        return entry, False

    def __len__(self) -> int:
        return len(self._mem)


# ---------------------------------------------------------------------------
# Language parsers
# ---------------------------------------------------------------------------


def _unique_preserve(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _clean_type_name(raw: str) -> str:
    text = raw.strip()
    # Strip C#/C++ visibility modifiers and generic type args
    text = re.sub(r"^(?:public|private|protected|virtual)\s+", "", text)
    text = re.sub(r"<.*>", "", text)
    text = text.strip()
    if "::" in text:
        text = text.split("::")[-1]
    if "." in text:
        text = text.split(".")[-1]
    m = re.match(r"^[A-Za-z_$][\w$]*", text)
    return m.group(0) if m else ""


def _ast_base_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _ast_base_name(node.value)
    return ""


def _extract_python_all(tree: ast.Module) -> list[str] | None:
    found = False
    exports: list[str] = []
    for node in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
            value = node.value
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets):
            if isinstance(value, (ast.List, ast.Tuple, ast.Set)):
                found = True
                for elt in value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        exports.append(elt.value)
    if not found:
        return None
    return _unique_preserve(exports)


def _parse_python_blob(content: str, sha: str) -> BlobIndexEntry:
    try:
        tree = ast.parse(content)
    except SyntaxError as exc:
        return BlobIndexEntry(
            content_sha256=sha,
            language="python",
            precision="unknown",
            parse_error=f"SyntaxError: {exc.msg} (line {exc.lineno})",
        )

    explicit_exports = _extract_python_all(tree)
    explicit_export_set = set(explicit_exports) if explicit_exports is not None else None
    symbols: list[SymbolDef] = []
    imports: list[str] = []
    imported_symbols: list[str] = []
    rel_imports: list[tuple[int, str]] = []
    calls: list[str] = []
    references: list[str] = []
    inheritance: list[InheritanceEdge] = []
    test_symbols: list[str] = []

    def visit_block(stmts: list[ast.stmt], parent_class: str | None = None) -> None:
        for node in stmts:
            if isinstance(node, ast.ClassDef):
                bases = [b for b in (_ast_base_name(base) for base in node.bases) if b]
                is_test_cls = node.name.startswith("Test") or any(
                    b.endswith("TestCase") for b in bases
                )
                exported = (
                    (node.name in explicit_export_set)
                    if explicit_export_set is not None
                    else (parent_class is None and not node.name.startswith("_"))
                )
                symbols.append(
                    SymbolDef(
                        name=node.name,
                        kind="class",
                        line=int(getattr(node, "lineno", 1)),
                        bases=bases,
                        parent=parent_class,
                        is_test=is_test_cls,
                        exported=exported,
                    )
                )
                if is_test_cls:
                    test_symbols.append(node.name)
                for b in bases:
                    inheritance.append(
                        InheritanceEdge(symbol=node.name, base=b, kind="inherits")
                    )
                    references.append(b)
                visit_block(node.body, parent_class=node.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                is_method = parent_class is not None
                is_test_fn = node.name.startswith("test_")
                exported = (
                    (node.name in explicit_export_set)
                    if explicit_export_set is not None
                    else (not is_method and not node.name.startswith("_"))
                )
                symbols.append(
                    SymbolDef(
                        name=node.name,
                        kind="method" if is_method else "function",
                        line=int(getattr(node, "lineno", 1)),
                        parent=parent_class,
                        is_test=is_test_fn,
                        exported=exported,
                    )
                )
                if is_test_fn:
                    test_symbols.append(node.name)

    visit_block(tree.body)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
                imported_symbols.append(alias.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.module:
                    rel_imports.append((node.level, node.module))
                else:
                    for alias in node.names:
                        if alias.name != "*":
                            rel_imports.append((node.level, alias.name))
            elif node.module:
                imports.append(node.module)
            for alias in node.names:
                if alias.name != "*":
                    imported_symbols.append(alias.name)
        elif isinstance(node, ast.Call):
            fn = node.func
            if isinstance(fn, ast.Attribute):
                calls.append(fn.attr)
                references.append(fn.attr)
            elif isinstance(fn, ast.Name):
                calls.append(fn.id)
                references.append(fn.id)
        elif isinstance(node, ast.Attribute):
            references.append(node.attr)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            references.append(node.id)

    exports = (
        explicit_exports
        if explicit_exports is not None
        else [s.name for s in symbols if s.parent is None and s.exported]
    )
    return BlobIndexEntry(
        content_sha256=sha,
        language="python",
        precision="precise",
        symbols=symbols,
        imports=_unique_preserve(imports),
        imported_symbols=_unique_preserve(imported_symbols),
        relative_imports=rel_imports,
        exports=_unique_preserve(exports),
        calls=_unique_preserve(calls),
        references=_unique_preserve(references),
        inheritance=inheritance,
        test_symbols=_unique_preserve(test_symbols),
    )


# -- TypeScript / JavaScript ------------------------------------------------

_TS_IMPORT_FROM_RE = re.compile(r"""import\s+(?:type\s+)?([\s\S]*?)\s+from\s+['"]([^'"]+)['"]""")
_TS_IMPORT_SIDE_RE = re.compile(r"""import\s+['"]([^'"]+)['"]""")
_TS_REQUIRE_RE = re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)""")
_TS_EXPORT_FROM_RE = re.compile(r"""export\s+[\s\S]*?\s+from\s+['"]([^'"]+)['"]""")
_TS_EXPORT_NAMED_RE = re.compile(r"""export\s*\{([^}]+)\}""")
_TS_CLASS_RE = re.compile(
    r"""(?m)^\s*(export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"""
    r"""(?:\s*<[^>]*>)?(?:\s+extends\s+([A-Za-z_$][\w$.<>]*))?"""
    r"""(?:\s+implements\s+([A-Za-z_$][\w$.<>,\s]*?))?\s*\{"""
)
_TS_INTERFACE_RE = re.compile(
    r"""(?m)^\s*(export\s+)?interface\s+([A-Za-z_$][\w$]*)"""
    r"""(?:\s*<[^>]*>)?(?:\s+extends\s+([A-Za-z_$][\w$.<>,\s]*?))?\s*\{"""
)
_TS_TYPE_RE = re.compile(r"""(?m)^\s*(export\s+)?type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*=""")
_TS_FUNC_RE = re.compile(
    r"""(?m)^\s*(export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*\("""
)
_TS_ARROW_RE = re.compile(
    r"""(?m)^\s*(export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"""
)
_TS_METHOD_RE = re.compile(
    r"""(?m)^[ \t]{2,}(?:public\s+|private\s+|protected\s+|static\s+|readonly\s+|async\s+)*([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^{;]+)?\{"""
)
_TS_TEST_RE = re.compile(r"""\b(?:describe|it|test)\s*\(\s*['"`]([^'"`]+)['"`]""")
_CALL_RE = re.compile(r"""\b([A-Za-z_$][\w$]*)\s*\(""")


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _extract_calls(text: str) -> list[str]:
    found: list[str] = []
    for m in _CALL_RE.finditer(text):
        name = m.group(1)
        if name not in _CALL_KEYWORDS:
            found.append(name)
    return _unique_preserve(found)


def _parse_ts_blob(content: str, language: str, sha: str) -> BlobIndexEntry:
    symbols: list[SymbolDef] = []
    imports: list[str] = []
    imported_symbols: list[str] = []
    exports: list[str] = []
    inheritance: list[InheritanceEdge] = []
    test_symbols: list[str] = []
    references: list[str] = []

    for m in _TS_IMPORT_FROM_RE.finditer(content):
        clause, mod = m.group(1), m.group(2)
        imports.append(mod)
        # Extract named bindings `{ A, B as C }` and default binding
        brace = re.search(r"\{([^}]+)\}", clause)
        if brace:
            for item in brace.group(1).split(","):
                part = item.strip().replace("type ", "").strip()
                if not part:
                    continue
                orig = part.split(" as ")[0].strip()
                if orig:
                    imported_symbols.append(orig)
        default_part = re.sub(r"\{[^}]*\}", "", clause).replace("*", "").strip().strip(",")
        for tok in re.split(r"[\s,]+", default_part):
            if tok and tok not in ("as", "type") and re.match(r"^[A-Za-z_$][\w$]*$", tok):
                imported_symbols.append(tok)

    for rx in (_TS_IMPORT_SIDE_RE, _TS_REQUIRE_RE, _TS_EXPORT_FROM_RE):
        for m in rx.finditer(content):
            imports.append(m.group(1))

    for m in _TS_EXPORT_NAMED_RE.finditer(content):
        for item in m.group(1).split(","):
            tok = item.strip().split(" as ")[0].strip()
            if tok:
                exports.append(tok)

    for m in _TS_CLASS_RE.finditer(content):
        exported = bool(m.group(1))
        name = m.group(2)
        bases: list[str] = []
        if m.group(3):
            base = _clean_type_name(m.group(3))
            if base:
                bases.append(base)
                inheritance.append(InheritanceEdge(symbol=name, base=base, kind="inherits"))
                references.append(base)
        if m.group(4):
            for raw_iface in m.group(4).split(","):
                iface = _clean_type_name(raw_iface)
                if iface:
                    bases.append(iface)
                    inheritance.append(InheritanceEdge(symbol=name, base=iface, kind="implements"))
                    references.append(iface)
        symbols.append(
            SymbolDef(name=name, kind="class", line=_line_of(content, m.start()), bases=bases, exported=exported)
        )
        if exported:
            exports.append(name)

    for m in _TS_INTERFACE_RE.finditer(content):
        exported = bool(m.group(1))
        name = m.group(2)
        bases: list[str] = []
        if m.group(3):
            for raw_base in m.group(3).split(","):
                base = _clean_type_name(raw_base)
                if base:
                    bases.append(base)
                    inheritance.append(InheritanceEdge(symbol=name, base=base, kind="inherits"))
                    references.append(base)
        symbols.append(
            SymbolDef(name=name, kind="interface", line=_line_of(content, m.start()), bases=bases, exported=exported)
        )
        if exported:
            exports.append(name)

    for m in _TS_TYPE_RE.finditer(content):
        exported = bool(m.group(1))
        name = m.group(2)
        symbols.append(
            SymbolDef(name=name, kind="type", line=_line_of(content, m.start()), exported=exported)
        )
        if exported:
            exports.append(name)

    for rx in (_TS_FUNC_RE, _TS_ARROW_RE):
        for m in rx.finditer(content):
            exported = bool(m.group(1))
            name = m.group(2)
            symbols.append(
                SymbolDef(name=name, kind="function", line=_line_of(content, m.start()), exported=exported)
            )
            if exported:
                exports.append(name)

    defined_names = {s.name for s in symbols}
    for m in _TS_METHOD_RE.finditer(content):
        name = m.group(1)
        if name not in _CALL_KEYWORDS and name not in defined_names:
            symbols.append(
                SymbolDef(name=name, kind="method", line=_line_of(content, m.start()), exported=False)
            )
            defined_names.add(name)

    for m in _TS_TEST_RE.finditer(content):
        test_symbols.append(m.group(1))

    calls = _extract_calls(content)
    references.extend(calls)
    references.extend(imported_symbols)
    return BlobIndexEntry(
        content_sha256=sha,
        language=language,
        precision="heuristic",
        symbols=symbols,
        imports=_unique_preserve(imports),
        imported_symbols=_unique_preserve(imported_symbols),
        exports=_unique_preserve(exports),
        calls=calls,
        references=_unique_preserve(references),
        inheritance=inheritance,
        test_symbols=_unique_preserve(test_symbols),
    )


# -- Rust -------------------------------------------------------------------

_RS_MOD_RE = re.compile(r"""(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_]\w*)\s*;""")
_RS_USE_RE = re.compile(r"""(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+([^;]+);""")
_RS_TYPE_DEF_RE = re.compile(
    r"""(?m)^\s*(pub(?:\([^)]*\))?\s+)?(struct|enum|trait|type)\s+([A-Za-z_]\w*)"""
)
_RS_IMPL_FOR_RE = re.compile(
    r"""(?m)^\s*impl(?:\s*<[^>]*>)?\s+([A-Za-z_][\w:]*)(?:\s*<[^>]*>)?\s+for\s+([A-Za-z_][\w:]*)"""
)
_RS_FN_RE = re.compile(
    r"""(?m)^\s*(pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?fn\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\("""
)
_RS_TEST_ATTR_RE = re.compile(
    r"""#\[(?:[A-Za-z_][\w:]*::)?test(?:\([^)]*\))?\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"""
)


def _parse_rust_blob(content: str, sha: str) -> BlobIndexEntry:
    symbols: list[SymbolDef] = []
    imports: list[str] = []
    imported_symbols: list[str] = []
    exports: list[str] = []
    inheritance: list[InheritanceEdge] = []
    references: list[str] = []

    test_fns = set(_RS_TEST_ATTR_RE.findall(content))
    test_symbols = sorted(test_fns)

    for m in _RS_MOD_RE.finditer(content):
        imports.append(f"mod::{m.group(1)}")

    for m in _RS_USE_RE.finditer(content):
        path_expr = m.group(1).strip()
        imports.append(path_expr)
        # Extract leaf symbol names from `use a::b::{Foo, Bar};` or `use a::b::Foo;`
        brace = re.search(r"\{([^}]+)\}", path_expr)
        if brace:
            for part in brace.group(1).split(","):
                leaf = part.strip().split(" as ")[0].strip().split("::")[-1]
                if leaf and leaf not in ("self", "*"):
                    imported_symbols.append(leaf)
        else:
            leaf = path_expr.split(" as ")[0].strip().split("::")[-1]
            if leaf and leaf not in ("self", "*"):
                imported_symbols.append(leaf)

    for m in _RS_TYPE_DEF_RE.finditer(content):
        exported = bool(m.group(1))
        kind = m.group(2)
        name = m.group(3)
        symbols.append(
            SymbolDef(name=name, kind=kind, line=_line_of(content, m.start()), exported=exported)
        )
        if exported:
            exports.append(name)

    for m in _RS_IMPL_FOR_RE.finditer(content):
        trait_name = _clean_type_name(m.group(1))
        target_name = _clean_type_name(m.group(2))
        if trait_name and target_name:
            inheritance.append(
                InheritanceEdge(symbol=target_name, base=trait_name, kind="impl_trait")
            )
            references.append(trait_name)
            references.append(target_name)

    for m in _RS_FN_RE.finditer(content):
        exported = bool(m.group(1))
        name = m.group(2)
        is_test = name in test_fns
        symbols.append(
            SymbolDef(
                name=name,
                kind="function",
                line=_line_of(content, m.start()),
                is_test=is_test,
                exported=exported,
            )
        )
        if exported:
            exports.append(name)

    calls = _extract_calls(content)
    references.extend(calls)
    references.extend(imported_symbols)
    return BlobIndexEntry(
        content_sha256=sha,
        language="rust",
        precision="heuristic",
        symbols=symbols,
        imports=_unique_preserve(imports),
        imported_symbols=_unique_preserve(imported_symbols),
        exports=_unique_preserve(exports),
        calls=calls,
        references=_unique_preserve(references),
        inheritance=inheritance,
        test_symbols=test_symbols,
    )


# -- C# ---------------------------------------------------------------------

_CS_USING_RE = re.compile(r"""(?m)^\s*using\s+(?:static\s+)?([A-Za-z_][\w.]*)\s*;""")
_CS_NAMESPACE_RE = re.compile(r"""(?m)^\s*namespace\s+([A-Za-z_][\w.]*)""")
_CS_TYPE_RE = re.compile(
    r"""(?m)^\s*(?:(public|internal|private|protected)\s+)?(?:(?:sealed|abstract|static|partial|readonly|ref)\s+)*"""
    r"""(class|interface|record|struct)\s+([A-Za-z_]\w*)(?:\s*<[^>]*>)?"""
    r"""(?:\s*\([^)]*\))?(?:\s*:\s*([^{\n;]+?))?(?:\s+where\b[^{\n;]+)?\s*(?:\{|;)"""
)
_CS_METHOD_RE = re.compile(
    r"""(?m)^\s*(?:public|private|protected|internal)\s+(?:(?:static|virtual|override|async|sealed|new|extern)\s+)*"""
    r"""[A-Za-z_][\w.<>,?\[\]\s]*?\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\("""
)
_CS_TEST_ATTR_RE = re.compile(
    r"""\[(?:Fact|Theory|Test|TestMethod)(?:\([^)]*\))?\]\s*(?:\[[^\]]*\]\s*)*"""
    r"""(?:public|private|internal)?\s*(?:(?:static|async)\s+)*[A-Za-z_][\w.<>,?\[\]\s]*?\s+([A-Za-z_]\w*)\s*\("""
)


def _parse_csharp_blob(content: str, sha: str) -> BlobIndexEntry:
    symbols: list[SymbolDef] = []
    imports: list[str] = []
    exports: list[str] = []
    inheritance: list[InheritanceEdge] = []
    references: list[str] = []

    test_methods = set(_CS_TEST_ATTR_RE.findall(content))
    test_symbols = sorted(test_methods)

    for m in _CS_USING_RE.finditer(content):
        imports.append(m.group(1))

    for m in _CS_NAMESPACE_RE.finditer(content):
        references.append(m.group(1))

    for m in _CS_TYPE_RE.finditer(content):
        vis = m.group(1) or ""
        kind = m.group(2)
        name = m.group(3)
        exported = vis in ("public", "internal")
        bases: list[str] = []
        if m.group(4):
            # Split top-level base list (ignore nested generic commas)
            base_str = re.sub(r"<[^>]*>", "", m.group(4))
            for raw_b in base_str.split(","):
                base = _clean_type_name(raw_b)
                if base:
                    bases.append(base)
                    edge_kind = "implements" if base.startswith("I") and len(base) > 1 and base[1].isupper() else "inherits"
                    inheritance.append(InheritanceEdge(symbol=name, base=base, kind=edge_kind))
                    references.append(base)
        symbols.append(
            SymbolDef(name=name, kind=kind, line=_line_of(content, m.start()), bases=bases, exported=exported)
        )
        if exported:
            exports.append(name)

    type_names = {s.name for s in symbols}
    for m in _CS_METHOD_RE.finditer(content):
        name = m.group(1)
        if name in _CALL_KEYWORDS or name in type_names:
            continue
        is_test = name in test_methods
        symbols.append(
            SymbolDef(
                name=name,
                kind="method",
                line=_line_of(content, m.start()),
                is_test=is_test,
                exported=True,
            )
        )

    calls = _extract_calls(content)
    references.extend(calls)
    return BlobIndexEntry(
        content_sha256=sha,
        language="csharp",
        precision="heuristic",
        symbols=symbols,
        imports=_unique_preserve(imports),
        exports=_unique_preserve(exports),
        calls=calls,
        references=_unique_preserve(references),
        inheritance=inheritance,
        test_symbols=test_symbols,
    )


# -- C / C++ ----------------------------------------------------------------

_CPP_INCLUDE_RE = re.compile(r"""(?m)^\s*#\s*include\s*[<"]([^>"]+)[>"]""")
_CPP_NAMESPACE_RE = re.compile(r"""(?m)^\s*namespace\s+([A-Za-z_][\w:]*)""")
_CPP_TYPE_RE = re.compile(
    r"""(?m)^\s*(?:template\s*<[^>]*>\s*)?(class|struct)\s+(?:[A-Z_]+_API\s+)?([A-Za-z_]\w*)"""
    r"""(?:\s+final)?(?:\s*:\s*([^{\n;]+?))?\s*\{"""
)
_CPP_FUNC_RE = re.compile(
    r"""(?m)^[ \t]*(?:(?:static|inline|virtual|extern|constexpr|const|unsigned|signed|struct|class)\s+)*"""
    r"""[A-Za-z_][\w:*&<>\s]*?\s+(?:[A-Za-z_]\w*::)?([A-Za-z_]\w*)\s*\([^;{}]*\)\s*(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?\{"""
)
_CPP_TEST_MACRO_RE = re.compile(r"""\b(?:TEST|TEST_F|TEST_P|TEST_CASE)\s*\(\s*([^)]+)\)""")


def _parse_cpp_blob(content: str, sha: str) -> BlobIndexEntry:
    symbols: list[SymbolDef] = []
    imports: list[str] = []
    exports: list[str] = []
    inheritance: list[InheritanceEdge] = []
    references: list[str] = []
    test_symbols: list[str] = []

    for m in _CPP_INCLUDE_RE.finditer(content):
        imports.append(m.group(1))

    for m in _CPP_NAMESPACE_RE.finditer(content):
        references.append(m.group(1))

    for m in _CPP_TYPE_RE.finditer(content):
        kind = m.group(1)
        name = m.group(2)
        bases: list[str] = []
        if m.group(3):
            base_str = re.sub(r"<[^>]*>", "", m.group(3))
            for raw_b in base_str.split(","):
                base = _clean_type_name(raw_b)
                if base:
                    bases.append(base)
                    inheritance.append(InheritanceEdge(symbol=name, base=base, kind="inherits"))
                    references.append(base)
        symbols.append(
            SymbolDef(name=name, kind=kind, line=_line_of(content, m.start()), bases=bases, exported=True)
        )
        exports.append(name)

    for m in _CPP_TEST_MACRO_RE.finditer(content):
        test_symbols.append(m.group(1).strip())

    seen_fns: set[str] = {s.name for s in symbols}
    for m in _CPP_FUNC_RE.finditer(content):
        name = m.group(1)
        if name in _CALL_KEYWORDS or name in seen_fns:
            continue
        is_test = name.startswith("test_")
        symbols.append(
            SymbolDef(
                name=name,
                kind="function",
                line=_line_of(content, m.start()),
                is_test=is_test,
                exported=True,
            )
        )
        if is_test:
            test_symbols.append(name)
        exports.append(name)
        seen_fns.add(name)

    calls = _extract_calls(content)
    references.extend(calls)
    return BlobIndexEntry(
        content_sha256=sha,
        language="cpp",
        precision="heuristic",
        symbols=symbols,
        imports=_unique_preserve(imports),
        exports=_unique_preserve(exports),
        calls=calls,
        references=_unique_preserve(references),
        inheritance=inheritance,
        test_symbols=_unique_preserve(test_symbols),
    )


def index_file_content(content: str, language: str, *, sha: str | None = None) -> BlobIndexEntry:
    """Index a single file's content according to its detected language."""
    digest = sha or content_sha256(content)
    if language == "python":
        return _parse_python_blob(content, digest)
    if language in ("typescript", "javascript"):
        return _parse_ts_blob(content, language, digest)
    if language == "rust":
        return _parse_rust_blob(content, digest)
    if language == "csharp":
        return _parse_csharp_blob(content, digest)
    if language == "cpp":
        return _parse_cpp_blob(content, digest)
    return BlobIndexEntry(
        content_sha256=digest,
        language=language or "unknown",
        precision="unknown",
    )


# ---------------------------------------------------------------------------
# Cross-file import resolution & CodeGraph
# ---------------------------------------------------------------------------


def _is_test_file(path: str, entry: BlobIndexEntry | None = None) -> bool:
    p = path.lower()
    stem = posixpath.basename(p)
    if (
        "/tests/" in p
        or p.startswith("tests/")
        or "/test/" in p
        or p.startswith("test/")
        or stem.startswith("test_")
        or stem.endswith(("_test.py", "_test.rs", "_test.cpp", "_test.cc", "tests.cs", "test.cs"))
        or ".test." in p
        or ".spec." in p
        or stem == "conftest.py"
    ):
        return True
    if entry is not None and entry.test_symbols:
        return True
    return False


class _RepoPathIndex:
    def __init__(self, paths: Iterable[str]) -> None:
        self.paths: set[str] = set(paths)
        self.sorted_paths: list[str] = sorted(self.paths)
        self.by_suffix: dict[str, list[str]] = {}
        self.by_stem: dict[str, list[str]] = {}
        self.by_lower_stem: dict[str, list[str]] = {}
        for p in self.sorted_paths:
            segs = p.split("/")
            for i in range(len(segs)):
                self.by_suffix.setdefault("/".join(segs[i:]), []).append(p)
            stem = posixpath.splitext(segs[-1])[0]
            self.by_stem.setdefault(stem, []).append(p)
            self.by_lower_stem.setdefault(stem.lower(), []).append(p)


def _resolve_entry_imports(
    importer: str,
    entry: BlobIndexEntry,
    index: _RepoPathIndex,
    symbol_definers: dict[str, set[str]],
) -> set[str]:
    targets: set[str] = set()
    lang = entry.language
    base_dir = posixpath.dirname(importer)

    if lang == "python":
        def _match_py(mod: str, level: int = 0) -> None:
            parts = mod.split(".") if mod else []
            if level:
                b = base_dir
                for _ in range(level - 1):
                    b = posixpath.dirname(b)
                mod_path = "/".join(([b] if b and b != "." else []) + parts)
            else:
                mod_path = "/".join(parts)
            cands = [f"{mod_path}.py", f"{mod_path}/__init__.py"]
            for c in cands:
                if c in index.paths:
                    targets.add(c)
                    return
            for c in cands:
                hits = index.by_suffix.get(c)
                if hits:
                    targets.add(hits[0])
                    return

        for imp in entry.imports:
            _match_py(imp, 0)
        for level, mod in entry.relative_imports:
            _match_py(mod, level)

    elif lang in ("typescript", "javascript"):
        exts = ["", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"]
        for imp in entry.imports:
            if imp.startswith("."):
                joined = (
                    posixpath.normpath(posixpath.join(base_dir, imp))
                    if base_dir
                    else posixpath.normpath(imp)
                )
                cands: list[str] = []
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
                core = imp[2:] if imp.startswith("@/") else imp.lstrip("@/")
                segs = [s for s in core.split("/") if s]
                stem = segs[-1] if segs else ""
                for cand in index.by_stem.get(stem, []):
                    if cand != importer:
                        targets.add(cand)
                        break

    elif lang == "rust":
        for imp in entry.imports:
            if imp.startswith("mod::"):
                mod_name = imp[5:]
                for cand in (
                    posixpath.join(base_dir, f"{mod_name}.rs") if base_dir else f"{mod_name}.rs",
                    posixpath.join(base_dir, mod_name, "mod.rs") if base_dir else f"{mod_name}/mod.rs",
                ):
                    if cand in index.paths:
                        targets.add(cand)
                        break
            else:
                cleaned = re.sub(r"\{[^}]*\}", "", imp).strip().rstrip(":")
                parts = [p for p in cleaned.split("::") if p and p not in ("crate", "self", "super")]
                for seg in parts:
                    for cand in index.by_stem.get(seg, []):
                        if cand.endswith(".rs") and cand != importer:
                            targets.add(cand)

    elif lang == "csharp":
        for imp in entry.imports:
            parts = [p.lower() for p in imp.split(".") if p]
            tail = parts[-1] if parts else ""
            for p in index.sorted_paths:
                if not p.lower().endswith(".cs") or p == importer:
                    continue
                low_p = p.lower()
                if tail and (f"/{tail}/" in f"/{low_p}" or low_p.endswith(f"/{tail}.cs") or low_p == f"{tail}.cs"):
                    targets.add(p)
        # Also connect C# files in same project that reference exported types from another .cs file
        for ref in entry.references:
            for def_path in symbol_definers.get(ref, ()):
                if def_path.lower().endswith(".cs") and def_path != importer:
                    targets.add(def_path)

    elif lang == "cpp":
        for imp in entry.imports:
            norm = posixpath.normpath(posixpath.join(base_dir, imp)) if base_dir else posixpath.normpath(imp)
            if norm in index.paths:
                targets.add(norm)
                continue
            hits = index.by_suffix.get(imp.lstrip("./"))
            if hits:
                targets.add(hits[0])
                continue
            stem = posixpath.splitext(posixpath.basename(imp))[0]
            for cand in index.by_stem.get(stem, []):
                if cand.lower().endswith(CPP_EXTS) and cand != importer:
                    targets.add(cand)

    targets.discard(importer)
    return targets


class CodeGraph:
    """Incremental symbol-based repository code graph."""

    def __init__(
        self,
        *,
        cache: BlobIndexCache | None = None,
        backend: Any = None,
    ) -> None:
        self.cache = cache if cache is not None else BlobIndexCache(backend=backend)
        self._entries: dict[str, BlobIndexEntry] = {}
        self._path_sha: dict[str, str] = {}
        self._import_edges: dict[str, set[str]] = {}  # importer -> importees
        self._reverse_imports: dict[str, set[str]] = {}  # importee -> importers
        self._symbol_definers: dict[str, set[str]] = {}  # symbol -> defining files
        self._dirty: bool = False

    @property
    def files(self) -> dict[str, BlobIndexEntry]:
        return dict(self._entries)

    def get_entry(self, path: str) -> BlobIndexEntry | None:
        return self._entries.get(path)

    def update_files(
        self,
        file_texts: dict[str, str],
        *,
        remove_missing: bool = False,
    ) -> dict[str, int]:
        """Incrementally update indexed files. Unchanged files are never re-parsed."""
        updated = 0
        unchanged = 0
        removed = 0
        hits_before = self.cache.hits
        misses_before = self.cache.misses

        for path, content in (file_texts or {}).items():
            lang = detect_language(path)
            sha = content_sha256(content)
            key = _cache_key(sha, lang)
            if self._path_sha.get(path) == key and path in self._entries:
                self.cache.hits += 1
                unchanged += 1
                continue
            entry, _hit = self.cache.get_or_index(content, lang)
            self._entries[path] = entry
            self._path_sha[path] = key
            updated += 1
            self._dirty = True

        if remove_missing:
            keep = set(file_texts or {})
            for stale in list(self._entries):
                if stale not in keep:
                    del self._entries[stale]
                    self._path_sha.pop(stale, None)
                    removed += 1
                    self._dirty = True

        if self._dirty:
            self._rebuild_edges()

        return {
            "updated": updated,
            "unchanged": unchanged,
            "removed": removed,
            "cache_hits": self.cache.hits - hits_before,
            "cache_misses": self.cache.misses - misses_before,
        }

    def _rebuild_edges(self) -> None:
        index = _RepoPathIndex(self._entries.keys())
        definers: dict[str, set[str]] = {}
        for path, entry in self._entries.items():
            for sym in entry.symbols:
                definers.setdefault(sym.name, set()).add(path)
        self._symbol_definers = definers

        edges: dict[str, set[str]] = {p: set() for p in self._entries}
        rev: dict[str, set[str]] = {p: set() for p in self._entries}
        for path, entry in self._entries.items():
            targets = _resolve_entry_imports(path, entry, index, definers)
            edges[path] = targets
            for tgt in targets:
                rev.setdefault(tgt, set()).add(path)
        self._import_edges = edges
        self._reverse_imports = rev
        self._dirty = False

    def _ensure_ready(self) -> None:
        if self._dirty:
            self._rebuild_edges()

    def import_edges(self) -> dict[str, set[str]]:
        self._ensure_ready()
        return {k: set(v) for k, v in self._import_edges.items()}

    # -- Queries ------------------------------------------------------------

    def consumers_of(self, symbol_name: str) -> list[dict[str, Any]]:
        """Files/symbols importing, calling, inheriting, or referencing ``symbol_name``."""
        self._ensure_ready()
        target = str(symbol_name or "").strip()
        if not target:
            return []
        defining_files = sorted(self._symbol_definers.get(target, set()))
        defining_set = set(defining_files)
        results: list[dict[str, Any]] = []

        for path in sorted(self._entries):
            entry = self._entries[path]
            reasons: list[str] = []
            if target in entry.imported_symbols:
                reasons.append("import")
            if target in entry.calls:
                reasons.append("call")
            if any(edge.base == target for edge in entry.inheritance):
                reasons.append("inheritance")
            if not reasons and target in entry.references and path not in defining_set:
                reasons.append("reference")
            if not reasons:
                continue
            # If the defining file itself only mentions the symbol in its own def, skip
            if path in defining_set and reasons == ["reference"]:
                continue
            results.append({
                "file": path,
                "symbol": target,
                "reasons": reasons,
                "language": entry.language,
                "precision": entry.precision,
                "defining_files": defining_files,
            })
        return results

    def interface_dependents(self, type_name: str) -> list[dict[str, Any]]:
        """Classes, structs, records, or trait impls extending/implementing ``type_name``."""
        self._ensure_ready()
        target = str(type_name or "").strip()
        if not target:
            return []
        dependents: list[dict[str, Any]] = []
        for path in sorted(self._entries):
            entry = self._entries[path]
            for edge in entry.inheritance:
                if edge.base == target:
                    dependents.append({
                        "file": path,
                        "symbol": edge.symbol,
                        "base": edge.base,
                        "kind": edge.kind,
                        "language": entry.language,
                        "precision": entry.precision,
                    })
        return dependents

    def tests_covering(self, file_path: str) -> list[str]:
        """Test files importing or referencing symbols defined in ``file_path``."""
        self._ensure_ready()
        if file_path not in self._entries:
            return []
        entry = self._entries[file_path]
        defined_syms = {s.name for s in entry.symbols if not s.is_test}
        stem = posixpath.splitext(posixpath.basename(file_path))[0].lower()

        # Transitive importers of file_path
        transitive_importers = self._transitive_importers(file_path)

        matched: set[str] = set()
        for cand_path, cand_entry in self._entries.items():
            if not _is_test_file(cand_path, cand_entry):
                continue
            if cand_path == file_path:
                # In-file tests (e.g. Rust #[cfg(test)] / #[test] in same module)
                if cand_entry.test_symbols:
                    matched.add(cand_path)
                continue
            low_cand = cand_path.lower()
            cand_stem = posixpath.splitext(posixpath.basename(low_cand))[0]
            if (
                cand_stem in (f"test_{stem}", f"{stem}_test", f"{stem}tests", f"{stem}test")
                or (".test." in low_cand and stem in low_cand)
                or (".spec." in low_cand and stem in low_cand)
            ):
                matched.add(cand_path)
                continue
            if cand_path in transitive_importers:
                matched.add(cand_path)
                continue
            if defined_syms:
                cand_refs = set(cand_entry.imported_symbols) | set(cand_entry.calls) | set(cand_entry.references)
                if defined_syms & cand_refs:
                    matched.add(cand_path)
        return sorted(matched)

    def _direct_dependents_for(self, file_path: str) -> set[str]:
        deps = set(self._reverse_imports.get(file_path, set()))
        entry = self._entries.get(file_path)
        if entry is not None:
            for sym in entry.symbols:
                if not sym.exported:
                    continue
                for consumer in self.consumers_of(sym.name):
                    if consumer["file"] != file_path and any(
                        r in ("import", "call", "inheritance") for r in consumer["reasons"]
                    ):
                        deps.add(consumer["file"])
        deps.discard(file_path)
        return deps

    def _transitive_importers(self, file_path: str) -> set[str]:
        visited: set[str] = set()
        queue = sorted(self._reverse_imports.get(file_path, set()))
        queued = set(queue)
        qi = 0
        while qi < len(queue):
            cur = queue[qi]
            qi += 1
            if cur in visited or cur == file_path:
                continue
            visited.add(cur)
            for nxt in sorted(self._reverse_imports.get(cur, set())):
                if nxt not in visited and nxt not in queued:
                    queued.add(nxt)
                    queue.append(nxt)
        return visited

    def downstream_impact(self, changed_paths: Iterable[str]) -> dict[str, Any]:
        """Compute direct/transitive dependents, affected symbols, matched tests, and honest scope."""
        self._ensure_ready()
        changed = sorted({str(p) for p in changed_paths if p})
        coverage = self.coverage_summary()
        missing = [p for p in changed if p not in self._entries]
        unknown_changed = [
            p for p in changed if p in self._entries and self._entries[p].precision == "unknown"
        ]

        direct: set[str] = set()
        affected_symbols: set[str] = set()
        matched_tests: set[str] = set()
        for p in changed:
            entry = self._entries.get(p)
            if entry is None:
                continue
            affected_symbols.update(s.name for s in entry.symbols)
            direct.update(self._direct_dependents_for(p))
            matched_tests.update(self.tests_covering(p))

        changed_set = set(changed)
        direct -= changed_set

        # Transitive BFS from direct dependents
        transitive: set[str] = set()
        queue = sorted(direct)
        queued = set(queue)
        qi = 0
        while qi < len(queue):
            cur = queue[qi]
            qi += 1
            if cur in transitive or cur in changed_set:
                continue
            transitive.add(cur)
            for nxt in sorted(self._direct_dependents_for(cur)):
                if nxt not in transitive and nxt not in changed_set and nxt not in queued:
                    queued.add(nxt)
                    queue.append(nxt)

        if not changed or missing or unknown_changed or coverage["unknown_files"] > 0:
            scope = "unknown"
        elif transitive:
            scope = "transitive"
        else:
            scope = "isolated"

        return {
            "scope": scope,
            "changed_paths": changed,
            "missing_paths": missing,
            "direct_dependents": sorted(direct),
            "transitive_dependents": sorted(transitive),
            "affected_symbols": sorted(affected_symbols),
            "matched_tests": sorted(matched_tests),
            "coverage": coverage,
        }

    def touches_sensitive_surface(self, changed_paths: Iterable[str]) -> dict[str, list[str]]:
        """Classify changed paths into sensitive surfaces:
        ``authentication``, ``persistence``, ``execution``, ``public_api``.
        """
        self._ensure_ready()
        surfaces: dict[str, set[str]] = {
            "authentication": set(),
            "persistence": set(),
            "execution": set(),
            "public_api": set(),
        }
        auth_tokens = (
            "auth", "login", "session", "token", "oauth", "jwt",
            "permission", "rbac", "security", "secret", "credential", "tenancy",
        )
        persist_tokens = (
            "db", "database", "migration", "schema", "orm", "store",
            "redis", "sql", "ledger", "storage", "persist", "repository",
        )
        exec_tokens = (
            "sandbox", "exec", "execution", "subprocess", "runner", "shell",
            "workflow", "taskmaster", "autofix", "deploy", "docker", ".github/workflows/",
        )
        api_tokens = (
            "api", "route", "router", "endpoint", "controller", "handler",
            "webhook", "graphql", "grpc", "openapi", "main.py", "server",
        )

        for raw_path in changed_paths:
            path = str(raw_path)
            low = path.lower()
            entry = self._entries.get(path)
            sym_blob = ""
            if entry is not None:
                sym_blob = " ".join(
                    entry.symbol_names + entry.imports + entry.exports
                ).lower()

            if any(t in low for t in auth_tokens) or any(
                t in sym_blob for t in ("verify_token", "authenticate", "authorize", "check_permission", "rbac")
            ):
                surfaces["authentication"].add(path)

            if any(t in low for t in persist_tokens) or low.endswith(".sql") or any(
                t in sym_blob for t in ("persist_", "migrate", "rset", "lpush", "execute_sql")
            ):
                surfaces["persistence"].add(path)

            if any(t in low for t in exec_tokens) or any(
                t in sym_blob for t in ("subprocess", "sandbox", "exec_command", "run_command")
            ):
                surfaces["execution"].add(path)

            if (
                any(t in low for t in api_tokens)
                or (
                    entry is not None
                    and bool(entry.exports)
                    and not _is_test_file(path, entry)
                    and not low.endswith((".md", ".rst", ".txt"))
                )
            ):
                # Public API if path is API/entrypoint OR exports symbols consumed by other files
                if any(t in low for t in api_tokens) or bool(self._reverse_imports.get(path)):
                    surfaces["public_api"].add(path)

        return {k: sorted(v) for k, v in surfaces.items()}

    def coverage_summary(self) -> dict[str, Any]:
        """Explicitly report precise, heuristic, and unknown file counts plus cache stats."""
        precise = 0
        heuristic = 0
        unknown = 0
        unknown_paths: list[str] = []
        parse_errors: dict[str, str] = {}
        for path in sorted(self._entries):
            entry = self._entries[path]
            if entry.precision == "precise":
                precise += 1
            elif entry.precision == "heuristic":
                heuristic += 1
            else:
                unknown += 1
                unknown_paths.append(path)
            if entry.parse_error:
                parse_errors[path] = entry.parse_error

        total = len(self._entries)
        complete = total > 0 and unknown == 0 and not parse_errors
        precise_complete = total > 0 and unknown == 0 and heuristic == 0 and not parse_errors
        return {
            "precise_files": precise,
            "heuristic_files": heuristic,
            "unknown_files": unknown,
            "total_files": total,
            "unknown_paths": unknown_paths,
            "parse_errors": parse_errors,
            "cache_hits": self.cache.hits,
            "cache_misses": self.cache.misses,
            "complete": complete,
            "precise_complete": precise_complete,
            "has_heuristic": heuristic > 0,
        }
