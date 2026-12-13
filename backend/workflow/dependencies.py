"""Deterministic Dependency Intelligence (Helios Section 19).

Pure stdlib + Pydantic module — NEVER calls an LLM to invent CVEs, versions,
or advisories. Parses exact resolved versions across Python, npm, Rust, .NET,
and GitHub Actions, matches version ranges deterministically against supplied
advisories (with caching), enforces license/deprecated/confusion/lifecycle
checks, guards breaking major upgrades, and generates CycloneDX 1.5 SBOM and
SARIF 2.1.0 outputs.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Iterable, Literal

from pydantic import BaseModel, Field

try:  # Python 3.11+
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

__all__ = [
    "Ecosystem",
    "DependencyRecord",
    "AdvisoryRecord",
    "DependencyChange",
    "DependencyFinding",
    "DependencyImpactReport",
    "AdvisoryCache",
    "parse_python_requirements",
    "parse_pyproject_toml",
    "parse_poetry_lock",
    "parse_package_json",
    "parse_package_lock_json",
    "parse_cargo_toml",
    "parse_cargo_lock",
    "parse_csproj",
    "parse_packages_lock_json",
    "parse_github_actions_workflow",
    "parse_dependency_files",
    "match_advisories",
    "analyze_dependency_changes",
    "generate_sbom",
    "generate_sarif",
]

Ecosystem = Literal["pypi", "npm", "cargo", "nuget", "github_actions"]
Severity = Literal["critical", "high", "medium", "low"]

_SHA40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_REQ_LINE_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*(?P<spec>(?:===|==|~=|!=|<=|>=|<|>)\s*[^\s;#]+(?:\s*,\s*(?:===|==|~=|!=|<=|>=|<|>)\s*[^\s;#]+)*)?"
)
_CLAUSE_RE = re.compile(r"^\s*(===|==|~=|!=|<=|>=|<|>)\s*([^\s,]+)\s*$")
_GH_USES_RE = re.compile(r"""^\s*(?:-\s*)?uses\s*:\s*['"]?([^'"#\s]+)['"]?""")

_LIFECYCLE_SCRIPT_KEYS = frozenset({"preinstall", "install", "postinstall", "prepare"})
_SUSPICIOUS_SCRIPT_EXEC_RE = re.compile(
    r"(?i)(?:\b(?:curl|wget|powershell|pwsh|bash|sh|cmd|python3?|perl|ruby)\b|"
    r"\bnode\s+-e\b|\beval\b|\bbase64\b|https?://|\|\s*(?:sh|bash)\b)"
)
_INTERNAL_NAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)^(?:internal|corp|company|private|intranet)[-_]"),
    re.compile(r"(?i)[-_](?:internal|private|corp)$"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _norm_path(path: str) -> str:
    return str(path or "").strip().replace("\\", "/")


def _norm_pkg_name(ecosystem: str, name: str) -> str:
    clean = str(name or "").strip()
    if ecosystem == "pypi":
        return re.sub(r"[-_.]+", "-", clean).lower()
    return clean.lower()


def _make_purl(ecosystem: str, name: str, version: str) -> str:
    ver = str(version or "").strip()
    if ecosystem == "pypi":
        return f"pkg:pypi/{_norm_pkg_name('pypi', name)}@{ver}" if ver else f"pkg:pypi/{_norm_pkg_name('pypi', name)}"
    if ecosystem == "npm":
        encoded = name.replace("@", "%40") if name.startswith("@") else name
        return f"pkg:npm/{encoded}@{ver}" if ver else f"pkg:npm/{encoded}"
    if ecosystem == "cargo":
        return f"pkg:cargo/{name}@{ver}" if ver else f"pkg:cargo/{name}"
    if ecosystem == "nuget":
        return f"pkg:nuget/{name}@{ver}" if ver else f"pkg:nuget/{name}"
    if ecosystem == "github_actions":
        return f"pkg:github/{name}@{ver}" if ver else f"pkg:github/{name}"
    return f"pkg:generic/{name}@{ver}"


class DependencyRecord(BaseModel):
    ecosystem: Ecosystem
    name: str
    version: str
    pinned: bool = True
    resolved: bool = True
    source_file: str = ""
    license: str | None = None
    dev: bool = False
    purl: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    def model_post_init(self, __context: Any) -> None:
        if not self.purl:
            self.purl = _make_purl(self.ecosystem, self.name, self.version)


class AdvisoryRecord(BaseModel):
    advisory_id: str
    ecosystem: str
    package: str
    affected_range: str
    severity: Severity = "high"
    fixed_version: str | None = None
    summary: str = ""
    url: str | None = None


class DependencyChange(BaseModel):
    ecosystem: str
    name: str
    change_type: Literal["added", "removed", "upgraded", "downgraded", "changed"]
    old_version: str | None = None
    new_version: str | None = None
    major_bump: bool = False
    auto_upgrade_allowed: bool = True
    source_file: str = ""


class DependencyFinding(BaseModel):
    rule_id: str
    severity: Severity
    ecosystem: str
    package: str
    version: str
    file: str = ""
    title: str
    message: str
    advisory_id: str | None = None
    fixed_version: str | None = None
    auto_upgrade_allowed: bool = False
    evidence: dict[str, Any] = Field(default_factory=dict)


class DependencyImpactReport(BaseModel):
    packages_base: list[DependencyRecord] = Field(default_factory=list)
    packages_head: list[DependencyRecord] = Field(default_factory=list)
    changes: list[DependencyChange] = Field(default_factory=list)
    findings: list[DependencyFinding] = Field(default_factory=list)
    advisories_matched: list[AdvisoryRecord] = Field(default_factory=list)
    sbom: dict[str, Any] = Field(default_factory=dict)
    sarif: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(default_factory=dict)
    deterministic: bool = True


# ---------------------------------------------------------------------------
# Version parsing & deterministic range comparison
# ---------------------------------------------------------------------------


def _parse_version_tuple(version: str | None) -> tuple[int, ...] | None:
    parsed = _parse_version_key(version)
    return None if parsed is None else parsed[0]


def _parse_prerelease_identifiers(raw_pre: str) -> tuple[tuple[int, int | str], ...]:
    tokens = [tok for tok in re.split(r"[._-]+", raw_pre.strip()) if tok]
    if not tokens:
        return ()
    out: list[tuple[int, int | str]] = []
    for tok in tokens:
        if tok.isdigit():
            out.append((0, int(tok)))
        else:
            # Split embedded digits like "rc1" -> "rc", 1
            for sub in re.findall(r"\d+|[A-Za-z]+", tok):
                if sub.isdigit():
                    out.append((0, int(sub)))
                else:
                    out.append((1, sub.lower()))
    return tuple(out)


def _parse_version_key(
    version: str | None,
) -> tuple[tuple[int, ...], int, tuple[tuple[int, int | str], ...]] | None:
    """Parse ``version`` into ``(core_nums, is_release, prerelease_key)``.

    Per SemVer / PEP 440 precedence, prereleases sort strictly lower than the
    matching final release (``2.0.0-rc.1 < 2.0.0``), while build metadata
    (``+...``) does not affect precedence.
    """
    raw = str(version or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^[=^~vV]+", "", raw)
    # Strip build metadata (+...)
    no_build = raw.split("+", 1)[0]
    m = re.match(r"^(\d+(?:\.\d+)*)(.*)$", no_build)
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while len(parts) < 3:
        parts.append(0)
    tail = m.group(2).strip()
    if tail.startswith("-"):
        pre = _parse_prerelease_identifiers(tail[1:])
        return (tuple(parts), 0, pre)
    if tail and re.match(r"^(?:a|alpha|b|beta|rc|pre|dev|c)\d*", tail, re.IGNORECASE):
        pre = _parse_prerelease_identifiers(tail)
        return (tuple(parts), 0, pre)
    return (tuple(parts), 1, ())


def _compare_versions(a: str, b: str) -> int | None:
    va = _parse_version_key(a)
    vb = _parse_version_key(b)
    if va is None or vb is None:
        return None
    core_a, rel_a, pre_a = va
    core_b, rel_b, pre_b = vb
    max_len = max(len(core_a), len(core_b))
    pa = core_a + (0,) * (max_len - len(core_a))
    pb = core_b + (0,) * (max_len - len(core_b))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    if rel_a < rel_b:
        return -1
    if rel_a > rel_b:
        return 1
    if pre_a < pre_b:
        return -1
    if pre_a > pre_b:
        return 1
    return 0


def _version_in_range(version: str, affected_range: str) -> bool:
    """Deterministically evaluate ``version`` against a comma-separated range."""
    spec = str(affected_range or "").strip()
    if not spec:
        return False
    if spec == "*":
        return True

    ver_clean = str(version or "").strip()
    if not ver_clean:
        return False

    # Support OR branches separated by ||
    if "||" in spec:
        return any(_version_in_range(ver_clean, branch) for branch in spec.split("||"))

    clauses = [c.strip() for c in spec.split(",") if c.strip()]
    if not clauses:
        return False

    for clause in clauses:
        m = _CLAUSE_RE.match(clause)
        if not m:
            # Bare exact version match fallback
            cmp_val = _compare_versions(ver_clean, clause)
            if cmp_val is None:
                if ver_clean != clause:
                    return False
            elif cmp_val != 0:
                return False
            continue

        op, target = m.group(1), m.group(2)
        cmp_val = _compare_versions(ver_clean, target)
        if cmp_val is None:
            if op in ("==", "==="):
                if ver_clean != target:
                    return False
            elif op == "!=":
                if ver_clean == target:
                    return False
            else:
                return False
            continue

        if op in ("==", "===") and cmp_val != 0:
            return False
        if op == "!=" and cmp_val == 0:
            return False
        if op == "<" and not (cmp_val < 0):
            return False
        if op == "<=" and not (cmp_val <= 0):
            return False
        if op == ">" and not (cmp_val > 0):
            return False
        if op == ">=" and not (cmp_val >= 0):
            return False
        if op == "~=":
            target_t = _parse_version_tuple(target)
            ver_t = _parse_version_tuple(ver_clean)
            if target_t is None or ver_t is None or cmp_val < 0 or ver_t[0] != target_t[0]:
                return False

    return True


def _is_exact_version(spec: str) -> bool:
    s = str(spec or "").strip()
    return bool(re.fullmatch(r"v?\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9._-]+)?", s))


# ---------------------------------------------------------------------------
# Ecosystem Parsers
# ---------------------------------------------------------------------------


def parse_python_requirements(content: str, *, source_file: str = "requirements.txt") -> list[DependencyRecord]:
    """Parse ``requirements.txt`` into deterministic dependency records."""
    records: list[DependencyRecord] = []
    for raw_line in str(content or "").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith(("-", "--", "git+", "http://", "https://")):
            continue
        # Drop environment markers (e.g. `; python_version >= "3.10"`)
        line = line.split(";", 1)[0].strip()
        m = _REQ_LINE_RE.match(line)
        if not m:
            continue
        name = m.group("name")
        spec = (m.group("spec") or "").strip()
        pinned = False
        resolved = False
        version = spec or "*"
        if spec.startswith(("==", "===")):
            exact = re.sub(r"^={2,3}\s*", "", spec).split(",", 1)[0].strip()
            if "*" in exact:
                version = spec
                pinned = False
                resolved = False
            else:
                version = exact
                pinned = True
                resolved = True
        records.append(
            DependencyRecord(
                ecosystem="pypi",
                name=name,
                version=version,
                pinned=pinned,
                resolved=resolved,
                source_file=source_file,
            )
        )
    return records


def parse_pyproject_toml(content: str, *, source_file: str = "pyproject.toml") -> list[DependencyRecord]:
    """Parse ``pyproject.toml`` (PEP 621 & Poetry) dependencies."""
    if tomllib is None:
        return []
    try:
        data = tomllib.loads(str(content or ""))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    records: list[DependencyRecord] = []
    project = data.get("project")
    if isinstance(project, dict):
        for raw_dep in project.get("dependencies") or []:
            records.extend(parse_python_requirements(str(raw_dep), source_file=source_file))
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for group_deps in opt.values():
                if isinstance(group_deps, list):
                    for raw_dep in group_deps:
                        for rec in parse_python_requirements(str(raw_dep), source_file=source_file):
                            rec.dev = True
                            records.append(rec)

    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        for section, is_dev in (("dependencies", False), ("dev-dependencies", True)):
            deps = poetry.get(section)
            if not isinstance(deps, dict):
                continue
            for pkg, spec in deps.items():
                if pkg.lower() == "python":
                    continue
                ver = spec.get("version", "*") if isinstance(spec, dict) else str(spec)
                ver = str(ver or "*").strip()
                exact = _is_exact_version(ver)
                records.append(
                    DependencyRecord(
                        ecosystem="pypi",
                        name=pkg,
                        version=ver,
                        pinned=exact,
                        resolved=exact,
                        source_file=source_file,
                        dev=is_dev,
                    )
                )
    return records


def parse_poetry_lock(content: str, *, source_file: str = "poetry.lock") -> list[DependencyRecord]:
    """Parse ``poetry.lock`` exact resolved package versions."""
    if tomllib is None:
        return []
    try:
        data = tomllib.loads(str(content or ""))
    except Exception:
        return []
    packages = data.get("package") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return []

    records: list[DependencyRecord] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name") or "").strip()
        version = str(pkg.get("version") or "").strip()
        if not name or not version:
            continue
        category = str(pkg.get("category") or "").lower()
        groups = pkg.get("groups") if isinstance(pkg.get("groups"), list) else []
        is_dev = category == "dev" or (bool(groups) and all(str(g).lower() != "main" for g in groups))
        lic = pkg.get("license")
        records.append(
            DependencyRecord(
                ecosystem="pypi",
                name=name,
                version=version,
                pinned=True,
                resolved=True,
                source_file=source_file,
                license=str(lic).strip() if lic else None,
                dev=is_dev,
            )
        )
    return records


def parse_package_json(content: str, *, source_file: str = "package.json") -> list[DependencyRecord]:
    """Parse ``package.json`` dependencies (and attach script metadata)."""
    try:
        data = json.loads(str(content or ""))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    records: list[DependencyRecord] = []
    buckets = (
        ("dependencies", False),
        ("devDependencies", True),
        ("optionalDependencies", False),
        ("peerDependencies", False),
    )
    for bucket_name, is_dev in buckets:
        deps = data.get(bucket_name)
        if not isinstance(deps, dict):
            continue
        for name, raw_ver in deps.items():
            ver = str(raw_ver or "").strip()
            if not name or not ver:
                continue
            exact = _is_exact_version(ver)
            records.append(
                DependencyRecord(
                    ecosystem="npm",
                    name=str(name),
                    version=ver,
                    pinned=exact,
                    resolved=exact,
                    source_file=source_file,
                    dev=is_dev,
                )
            )
    return records


def _extract_npm_scripts(files: dict[str, str]) -> dict[str, dict[str, str]]:
    """Return ``{file_path: {script_name: command}}`` for every ``package.json``."""
    out: dict[str, dict[str, str]] = {}
    for raw_path, content in (files or {}).items():
        path = _norm_path(raw_path)
        if posixpath.basename(path).lower() != "package.json":
            continue
        try:
            data = json.loads(str(content or ""))
        except Exception:
            continue
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict):
            out[path] = {
                str(k): str(v) for k, v in scripts.items() if isinstance(k, str) and isinstance(v, str)
            }
    return out


def parse_package_lock_json(content: str, *, source_file: str = "package-lock.json") -> list[DependencyRecord]:
    """Parse ``package-lock.json`` (lockfile v1, v2, and v3) resolved versions."""
    try:
        data = json.loads(str(content or ""))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    records: list[DependencyRecord] = []
    seen: set[tuple[str, str]] = set()

    # Lockfile v2 / v3: `packages` dict keyed by `node_modules/<pkg>`
    packages = data.get("packages")
    if isinstance(packages, dict):
        for pkg_path, info in packages.items():
            if not pkg_path or not isinstance(info, dict):
                continue
            if "node_modules/" not in pkg_path:
                continue
            name = pkg_path.rsplit("node_modules/", 1)[-1].strip()
            version = str(info.get("version") or "").strip()
            if not name or not version:
                continue
            key = (name.lower(), version)
            if key in seen:
                continue
            seen.add(key)
            lic = info.get("license")
            records.append(
                DependencyRecord(
                    ecosystem="npm",
                    name=name,
                    version=version,
                    pinned=True,
                    resolved=True,
                    source_file=source_file,
                    license=str(lic).strip() if lic else None,
                    dev=bool(info.get("dev", False)),
                )
            )
        if records:
            return records

    # Lockfile v1 fallback: nested `dependencies` dict
    def _walk_v1(deps: dict[str, Any]) -> None:
        for name, info in deps.items():
            if not isinstance(info, dict):
                continue
            version = str(info.get("version") or "").strip()
            if name and version:
                key = (name.lower(), version)
                if key not in seen:
                    seen.add(key)
                    lic = info.get("license")
                    records.append(
                        DependencyRecord(
                            ecosystem="npm",
                            name=str(name),
                            version=version,
                            pinned=True,
                            resolved=True,
                            source_file=source_file,
                            license=str(lic).strip() if lic else None,
                            dev=bool(info.get("dev", False)),
                        )
                    )
            nested = info.get("dependencies")
            if isinstance(nested, dict):
                _walk_v1(nested)

    top_deps = data.get("dependencies")
    if isinstance(top_deps, dict):
        _walk_v1(top_deps)
    return records


def parse_cargo_toml(content: str, *, source_file: str = "Cargo.toml") -> list[DependencyRecord]:
    """Parse ``Cargo.toml`` dependencies."""
    if tomllib is None:
        return []
    try:
        data = tomllib.loads(str(content or ""))
    except Exception:
        return []
    if not isinstance(data, dict):
        return []

    records: list[DependencyRecord] = []
    sections: list[tuple[dict[str, Any], bool]] = []
    for sec_name, is_dev in (
        ("dependencies", False),
        ("dev-dependencies", True),
        ("build-dependencies", True),
    ):
        sec = data.get(sec_name)
        if isinstance(sec, dict):
            sections.append((sec, is_dev))
    ws = data.get("workspace")
    if isinstance(ws, dict) and isinstance(ws.get("dependencies"), dict):
        sections.append((ws["dependencies"], False))

    for sec, is_dev in sections:
        for name, spec in sec.items():
            if isinstance(spec, str):
                ver = spec.strip()
            elif isinstance(spec, dict):
                ver = str(spec.get("version") or "").strip()
                if not ver:
                    continue
            else:
                continue
            exact = ver.startswith("=") and _is_exact_version(ver[1:])
            clean_ver = ver[1:].strip() if exact else ver
            records.append(
                DependencyRecord(
                    ecosystem="cargo",
                    name=str(name),
                    version=clean_ver,
                    pinned=exact,
                    resolved=exact,
                    source_file=source_file,
                    dev=is_dev,
                )
            )
    return records


def parse_cargo_lock(content: str, *, source_file: str = "Cargo.lock") -> list[DependencyRecord]:
    """Parse ``Cargo.lock`` exact resolved crate versions."""
    if tomllib is None:
        return []
    try:
        data = tomllib.loads(str(content or ""))
    except Exception:
        return []
    packages = data.get("package") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return []

    records: list[DependencyRecord] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name") or "").strip()
        version = str(pkg.get("version") or "").strip()
        if not name or not version:
            continue
        # Skip workspace root packages with no external source if desired? Keep all with version.
        records.append(
            DependencyRecord(
                ecosystem="cargo",
                name=name,
                version=version,
                pinned=True,
                resolved=True,
                source_file=source_file,
                metadata={"source": str(pkg.get("source") or "")} if pkg.get("source") else {},
            )
        )
    return records


def parse_csproj(content: str, *, source_file: str = "App.csproj") -> list[DependencyRecord]:
    """Parse .NET ``*.csproj`` ``<PackageReference>`` entries."""
    raw = str(content or "").strip()
    if not raw or "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
        return []
    try:
        root = ET.fromstring(raw)  # nosec B314 - DTD/ENTITY rejected above
    except ET.ParseError:
        return []

    records: list[DependencyRecord] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag != "PackageReference":
            continue
        name = (elem.attrib.get("Include") or elem.attrib.get("Update") or "").strip()
        version = (elem.attrib.get("Version") or "").strip()
        if not version:
            for child in elem:
                if child.tag.rsplit("}", 1)[-1] == "Version" and child.text:
                    version = child.text.strip()
                    break
        if not name or not version:
            continue
        exact = _is_exact_version(version)
        records.append(
            DependencyRecord(
                ecosystem="nuget",
                name=name,
                version=version,
                pinned=exact,
                resolved=exact,
                source_file=source_file,
            )
        )
    return records


def parse_packages_lock_json(content: str, *, source_file: str = "packages.lock.json") -> list[DependencyRecord]:
    """Parse .NET ``packages.lock.json`` exact resolved NuGet versions."""
    try:
        data = json.loads(str(content or ""))
    except Exception:
        return []
    deps_by_tfm = data.get("dependencies") if isinstance(data, dict) else None
    if not isinstance(deps_by_tfm, dict):
        return []

    records: list[DependencyRecord] = []
    seen: set[tuple[str, str]] = set()
    for tfm, pkgs in deps_by_tfm.items():
        if not isinstance(pkgs, dict):
            continue
        for name, info in pkgs.items():
            if not isinstance(info, dict):
                continue
            version = str(info.get("resolved") or info.get("requested") or "").strip()
            if not name or not version:
                continue
            key = (str(name).lower(), version)
            if key in seen:
                continue
            seen.add(key)
            records.append(
                DependencyRecord(
                    ecosystem="nuget",
                    name=str(name),
                    version=version,
                    pinned=True,
                    resolved=bool(info.get("resolved")),
                    source_file=source_file,
                    metadata={"tfm": str(tfm), "type": str(info.get("type") or "")},
                )
            )
    return records


def parse_github_actions_workflow(
    content: str, *, source_file: str = ".github/workflows/ci.yml"
) -> list[DependencyRecord]:
    """Parse GitHub Actions ``uses:`` references and detect unpinned refs."""
    records: list[DependencyRecord] = []
    seen: set[tuple[str, str]] = set()
    for line_no, raw_line in enumerate(str(content or "").splitlines(), start=1):
        m = _GH_USES_RE.match(raw_line)
        if not m:
            continue
        ref_full = m.group(1).strip()
        if not ref_full or ref_full.startswith("./") or ref_full.startswith("docker://"):
            continue
        if "@" not in ref_full:
            continue
        action_name, ref = ref_full.rsplit("@", 1)
        action_name = action_name.strip()
        ref = ref.strip()
        if not action_name or not ref:
            continue
        key = (action_name.lower(), ref)
        if key in seen:
            continue
        seen.add(key)
        is_sha_pinned = bool(_SHA40_RE.fullmatch(ref))
        records.append(
            DependencyRecord(
                ecosystem="github_actions",
                name=action_name,
                version=ref,
                pinned=is_sha_pinned,
                resolved=is_sha_pinned,
                source_file=source_file,
                metadata={"line": line_no, "sha_pinned": is_sha_pinned},
            )
        )
    return records


def parse_dependency_files(files: dict[str, str]) -> list[DependencyRecord]:
    """Parse all supported dependency manifests and lockfiles and bind exact
    resolved lockfile versions over manifest ranges."""
    lock_records: list[DependencyRecord] = []
    manifest_records: list[DependencyRecord] = []

    for raw_path in sorted(files or {}):
        path = _norm_path(raw_path)
        content = files[raw_path]
        base = posixpath.basename(path).lower()
        low = path.lower()

        if base == "poetry.lock":
            lock_records.extend(parse_poetry_lock(content, source_file=path))
        elif base == "package-lock.json":
            lock_records.extend(parse_package_lock_json(content, source_file=path))
        elif base == "cargo.lock":
            lock_records.extend(parse_cargo_lock(content, source_file=path))
        elif base == "packages.lock.json":
            lock_records.extend(parse_packages_lock_json(content, source_file=path))
        elif base == "pyproject.toml":
            manifest_records.extend(parse_pyproject_toml(content, source_file=path))
        elif base == "requirements.txt" or (
            base.startswith("requirements") and base.endswith(".txt")
        ) or base.endswith("-requirements.txt"):
            manifest_records.extend(parse_python_requirements(content, source_file=path))
        elif base == "package.json":
            manifest_records.extend(parse_package_json(content, source_file=path))
        elif base == "cargo.toml":
            manifest_records.extend(parse_cargo_toml(content, source_file=path))
        elif base.endswith(".csproj"):
            manifest_records.extend(parse_csproj(content, source_file=path))
        elif (".github/workflows/" in low or low.startswith(".github/workflows/")) and low.endswith(
            (".yml", ".yaml")
        ):
            manifest_records.extend(parse_github_actions_workflow(content, source_file=path))

    # Bind manifest entries to exact resolved lockfile versions when present,
    # preserving every distinct resolved version across nested lockfile trees.
    locked_by_ver: dict[tuple[str, str, str], DependencyRecord] = {}
    locked_by_pkg: dict[tuple[str, str], list[DependencyRecord]] = {}
    for rec in lock_records:
        pkg_key = (rec.ecosystem, _norm_pkg_name(rec.ecosystem, rec.name))
        ver_key = (pkg_key[0], pkg_key[1], str(rec.version or ""))
        if ver_key not in locked_by_ver:
            locked_by_ver[ver_key] = rec
            locked_by_pkg.setdefault(pkg_key, []).append(rec)

    merged: dict[tuple[str, str, str], DependencyRecord] = dict(locked_by_ver)
    for rec in manifest_records:
        pkg_key = (rec.ecosystem, _norm_pkg_name(rec.ecosystem, rec.name))
        locked_list = locked_by_pkg.get(pkg_key)
        if locked_list:
            # Keep the lockfile's exact resolved version(s) & license, note manifest source.
            for locked in locked_list:
                if rec.source_file and rec.source_file != locked.source_file:
                    locked.metadata = {**locked.metadata, "manifest_file": rec.source_file}
            continue
        ver_key = (pkg_key[0], pkg_key[1], str(rec.version or ""))
        if ver_key not in merged:
            merged[ver_key] = rec

    return sorted(merged.values(), key=lambda r: (r.ecosystem, r.name.lower(), r.version))


# ---------------------------------------------------------------------------
# Deterministic Advisory Lookup + Cache
# ---------------------------------------------------------------------------


class AdvisoryCache:
    """Deterministic in-memory cache for advisory version-range lookups."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str, str, str], list[AdvisoryRecord]] = {}
        self.hits: int = 0
        self.misses: int = 0

    def get(self, key: tuple[str, str, str, str]) -> list[AdvisoryRecord] | None:
        val = self._cache.get(key)
        if val is not None:
            self.hits += 1
            return list(val)
        self.misses += 1
        return None

    def set(self, key: tuple[str, str, str, str], value: list[AdvisoryRecord]) -> None:
        self._cache[key] = list(value)

    def clear(self) -> None:
        self._cache.clear()
        self.hits = 0
        self.misses = 0


_DEFAULT_ADVISORY_CACHE = AdvisoryCache()


def _advisories_fingerprint(advisories: list[AdvisoryRecord]) -> str:
    raw = "|".join(
        json.dumps(
            {
                **a.model_dump(mode="json"),
                "ecosystem": a.ecosystem.lower(),
                "package": _norm_pkg_name(a.ecosystem.lower(), a.package),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        for a in sorted(advisories, key=lambda x: (x.advisory_id, x.ecosystem, x.package))
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def match_advisories(
    packages: Iterable[DependencyRecord],
    advisories: Iterable[AdvisoryRecord | dict[str, Any]],
    *,
    cache: AdvisoryCache | None = None,
) -> list[tuple[DependencyRecord, AdvisoryRecord]]:
    """Deterministically match ``packages`` against ``advisories`` using version
    range evaluation and caching. Never invokes an LLM."""
    adv_list: list[AdvisoryRecord] = [
        a if isinstance(a, AdvisoryRecord) else AdvisoryRecord.model_validate(a)
        for a in (advisories or ())
    ]
    if not adv_list:
        return []

    by_eco_pkg: dict[tuple[str, str], list[AdvisoryRecord]] = {}
    for adv in adv_list:
        eco = adv.ecosystem.strip().lower()
        key = (eco, _norm_pkg_name(eco, adv.package))
        by_eco_pkg.setdefault(key, []).append(adv)

    adv_fp = _advisories_fingerprint(adv_list)
    active_cache = cache if cache is not None else _DEFAULT_ADVISORY_CACHE
    matches: list[tuple[DependencyRecord, AdvisoryRecord]] = []

    for pkg in packages or ():
        eco = pkg.ecosystem.lower()
        norm_name = _norm_pkg_name(eco, pkg.name)
        cache_key = (eco, norm_name, pkg.version, adv_fp)
        cached = active_cache.get(cache_key)
        if cached is not None:
            for adv in cached:
                matches.append((pkg, adv))
            continue

        candidates = by_eco_pkg.get((eco, norm_name), ())
        matched_advs = [
            adv for adv in candidates if _version_in_range(pkg.version, adv.affected_range)
        ]
        active_cache.set(cache_key, matched_advs)
        for adv in matched_advs:
            matches.append((pkg, adv))

    return matches


# ---------------------------------------------------------------------------
# License, Supply-Chain, Breaking Upgrade & Impact Analysis
# ---------------------------------------------------------------------------


def _license_violates(license_str: str | None, denied_licenses: set[str]) -> str | None:
    if not license_str or not denied_licenses:
        return None
    lic_upper = license_str.strip().upper()
    tokens = {
        tok.strip().upper()
        for tok in re.split(r"\s+(?:AND|OR|WITH)\s+|[,()/]", lic_upper)
        if tok.strip()
    }
    for denied in denied_licenses:
        d_up = denied.upper()
        if d_up == lic_upper or d_up in tokens or d_up in lic_upper:
            return denied
    return None


def _looks_like_dependency_confusion(
    pkg: DependencyRecord,
    internal_prefixes: tuple[str, ...],
) -> bool:
    if pkg.ecosystem not in ("npm", "pypi"):
        return False
    name = pkg.name.strip()
    # Scoped npm packages (`@org/pkg`) are protected from unscoped registry confusion.
    if pkg.ecosystem == "npm" and name.startswith("@"):
        return False
    low = name.lower()
    for prefix in internal_prefixes:
        if prefix and low.startswith(prefix.lower()):
            return True
    return any(pat.search(name) for pat in _INTERNAL_NAME_PATTERNS)


def generate_sbom(
    packages: Iterable[DependencyRecord],
    *,
    repo: str = "",
) -> dict[str, Any]:
    """Generate a CycloneDX 1.5 JSON SBOM from parsed ``DependencyRecord``s."""
    components: list[dict[str, Any]] = []
    for pkg in sorted(packages or (), key=lambda p: (p.ecosystem, p.name.lower(), p.version)):
        comp: dict[str, Any] = {
            "type": "library",
            "name": pkg.name,
            "version": pkg.version,
            "purl": pkg.purl or _make_purl(pkg.ecosystem, pkg.name, pkg.version),
            "properties": [
                {"name": "helios:ecosystem", "value": pkg.ecosystem},
                {"name": "helios:source_file", "value": pkg.source_file},
                {"name": "helios:pinned", "value": str(pkg.pinned).lower()},
                {"name": "helios:resolved", "value": str(pkg.resolved).lower()},
            ],
        }
        if pkg.license:
            comp["licenses"] = [{"license": {"id": pkg.license}}]
        components.append(comp)

    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": _now_iso(),
            "component": {
                "type": "application",
                "name": repo or "repository",
            },
        },
        "components": components,
    }


def _sarif_level(severity: str) -> str:
    low = str(severity or "").lower()
    if low in ("critical", "high"):
        return "error"
    if low == "medium":
        return "warning"
    return "note"


def generate_sarif(report: DependencyImpactReport) -> dict[str, Any]:
    """Generate a SARIF 2.1.0 JSON report from ``DependencyImpactReport``."""
    rules_by_id: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for f in report.findings:
        if f.rule_id not in rules_by_id:
            rules_by_id[f.rule_id] = {
                "id": f.rule_id,
                "name": f.rule_id,
                "shortDescription": {"text": f.title},
            }
        results.append({
            "ruleId": f.rule_id,
            "level": _sarif_level(f.severity),
            "message": {"text": f.message},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": f.file or "dependencies"}
                    }
                }
            ],
            "properties": {
                "ecosystem": f.ecosystem,
                "package": f.package,
                "version": f.version,
                "severity": f.severity,
                "advisory_id": f.advisory_id,
                "fixed_version": f.fixed_version,
                "auto_upgrade_allowed": f.auto_upgrade_allowed,
            },
        })

    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "Helios Dependency Intelligence",
                        "version": "1.0.0",
                        "rules": list(rules_by_id.values()),
                    }
                },
                "results": results,
            }
        ],
    }


def analyze_dependency_changes(
    base_files: dict[str, str],
    head_files: dict[str, str],
    *,
    advisories: Iterable[AdvisoryRecord | dict[str, Any]] = (),
    denied_licenses: Iterable[str] = (),
    blocked_packages: Iterable[str] = (),
    deprecated_packages: Iterable[str] = (),
    internal_prefixes: Iterable[str] = (),
    allow_major_auto_upgrade: bool = False,
    repo: str = "",
    cache: AdvisoryCache | None = None,
) -> DependencyImpactReport:
    """Deterministically diff dependency graphs between ``base_files`` and
    ``head_files`` and evaluate vulnerabilities, licenses, supply-chain risks,
    unpinned actions, and breaking major upgrades."""
    base_pkgs = parse_dependency_files(base_files or {})
    head_pkgs = parse_dependency_files(head_files or {})

    base_map = {(p.ecosystem, _norm_pkg_name(p.ecosystem, p.name)): p for p in base_pkgs}
    head_map = {(p.ecosystem, _norm_pkg_name(p.ecosystem, p.name)): p for p in head_pkgs}

    changes: list[DependencyChange] = []
    findings: list[DependencyFinding] = []
    added_keys: set[tuple[str, str]] = set()

    # 1. Diff packages & detect breaking major version upgrades
    for key in sorted(set(base_map) | set(head_map)):
        old_p = base_map.get(key)
        new_p = head_map.get(key)
        if old_p is None and new_p is not None:
            added_keys.add(key)
            changes.append(
                DependencyChange(
                    ecosystem=new_p.ecosystem,
                    name=new_p.name,
                    change_type="added",
                    old_version=None,
                    new_version=new_p.version,
                    major_bump=False,
                    auto_upgrade_allowed=True,
                    source_file=new_p.source_file,
                )
            )
        elif old_p is not None and new_p is None:
            changes.append(
                DependencyChange(
                    ecosystem=old_p.ecosystem,
                    name=old_p.name,
                    change_type="removed",
                    old_version=old_p.version,
                    new_version=None,
                    major_bump=False,
                    auto_upgrade_allowed=True,
                    source_file=old_p.source_file,
                )
            )
        elif old_p is not None and new_p is not None and old_p.version != new_p.version:
            cmp_val = _compare_versions(old_p.version, new_p.version)
            old_t = _parse_version_tuple(old_p.version)
            new_t = _parse_version_tuple(new_p.version)
            major_bump = bool(
                old_t is not None and new_t is not None and new_t[0] > old_t[0]
            )
            if cmp_val is None:
                ctype: Literal["added", "removed", "upgraded", "downgraded", "changed"] = "changed"
            elif cmp_val < 0:
                ctype = "upgraded"
            else:
                ctype = "downgraded"
            auto_ok = True if not major_bump else bool(allow_major_auto_upgrade)
            changes.append(
                DependencyChange(
                    ecosystem=new_p.ecosystem,
                    name=new_p.name,
                    change_type=ctype,
                    old_version=old_p.version,
                    new_version=new_p.version,
                    major_bump=major_bump,
                    auto_upgrade_allowed=auto_ok,
                    source_file=new_p.source_file,
                )
            )
            if major_bump:
                findings.append(
                    DependencyFinding(
                        rule_id="DEP-MAJOR-UPGRADE",
                        severity="medium",
                        ecosystem=new_p.ecosystem,
                        package=new_p.name,
                        version=new_p.version,
                        file=new_p.source_file,
                        title="Breaking major dependency upgrade",
                        message=(
                            f"Major version change for {new_p.ecosystem}:{new_p.name} "
                            f"({old_p.version} -> {new_p.version}); "
                            f"auto_upgrade_allowed={auto_ok}."
                        ),
                        auto_upgrade_allowed=auto_ok,
                        evidence={
                            "old_version": old_p.version,
                            "new_version": new_p.version,
                            "major_bump": True,
                        },
                    )
                )

    # 2. Deterministic advisory matching on head packages
    matched_pairs = match_advisories(head_pkgs, advisories, cache=cache)
    advisories_matched: list[AdvisoryRecord] = []
    seen_adv_ids: set[tuple[str, str, str]] = set()
    for pkg, adv in matched_pairs:
        dedup_k = (adv.advisory_id, pkg.ecosystem, pkg.name.lower())
        if dedup_k in seen_adv_ids:
            continue
        seen_adv_ids.add(dedup_k)
        advisories_matched.append(adv)
        fix_hint = f" Upgrade to >= {adv.fixed_version}." if adv.fixed_version else ""
        findings.append(
            DependencyFinding(
                rule_id="DEP-VULN",
                severity=adv.severity,
                ecosystem=pkg.ecosystem,
                package=pkg.name,
                version=pkg.version,
                file=pkg.source_file,
                title=f"Known vulnerability {adv.advisory_id} in {pkg.name}",
                message=(
                    f"{adv.advisory_id} affects {pkg.ecosystem}:{pkg.name}@{pkg.version} "
                    f"(range {adv.affected_range}). {adv.summary}{fix_hint}"
                ).strip(),
                advisory_id=adv.advisory_id,
                fixed_version=adv.fixed_version,
                auto_upgrade_allowed=False,
                evidence={"affected_range": adv.affected_range, "url": adv.url},
            )
        )

    # 3. License policy, blocked/deprecated packages, confusion, unpinned actions
    denied_set = {str(x).strip() for x in (denied_licenses or ()) if str(x or "").strip()}
    blocked_set = {str(x).strip().lower() for x in (blocked_packages or ()) if str(x or "").strip()}
    deprecated_set = {str(x).strip().lower() for x in (deprecated_packages or ()) if str(x or "").strip()}
    prefix_tuple = tuple(str(x).strip() for x in (internal_prefixes or ()) if str(x or "").strip())

    for pkg in head_pkgs:
        pkg_key = (pkg.ecosystem, _norm_pkg_name(pkg.ecosystem, pkg.name))
        violated = _license_violates(pkg.license, denied_set)
        if violated:
            findings.append(
                DependencyFinding(
                    rule_id="DEP-LICENSE",
                    severity="high",
                    ecosystem=pkg.ecosystem,
                    package=pkg.name,
                    version=pkg.version,
                    file=pkg.source_file,
                    title=f"Disallowed license ({pkg.license}) on {pkg.name}",
                    message=(
                        f"{pkg.ecosystem}:{pkg.name}@{pkg.version} declares license "
                        f"{pkg.license!r}, which violates denied license policy ({violated})."
                    ),
                    evidence={"license": pkg.license, "denied_rule": violated},
                )
            )

        def _matches_policy_list(pkg_rec: DependencyRecord, raw_entries: set[str]) -> bool:
            pkg_norm = _norm_pkg_name(pkg_rec.ecosystem, pkg_rec.name)
            pkg_low = pkg_rec.name.lower()
            for raw_entry in raw_entries:
                if ":" in raw_entry:
                    eco_part, name_part = raw_entry.split(":", 1)
                    if eco_part.strip().lower() != pkg_rec.ecosystem:
                        continue
                    if _norm_pkg_name(pkg_rec.ecosystem, name_part.strip()) == pkg_norm:
                        return True
                else:
                    if raw_entry == pkg_low or _norm_pkg_name(pkg_rec.ecosystem, raw_entry) == pkg_norm:
                        return True
            return False

        is_blocked = _matches_policy_list(pkg, blocked_set)
        is_deprecated = _matches_policy_list(pkg, deprecated_set)
        if is_blocked or is_deprecated:
            findings.append(
                DependencyFinding(
                    rule_id="DEP-BLOCKED" if is_blocked else "DEP-DEPRECATED",
                    severity="high" if is_blocked else "medium",
                    ecosystem=pkg.ecosystem,
                    package=pkg.name,
                    version=pkg.version,
                    file=pkg.source_file,
                    title=(
                        f"Blocked package {pkg.name}" if is_blocked else f"Deprecated package {pkg.name}"
                    ),
                    message=(
                        f"{pkg.ecosystem}:{pkg.name}@{pkg.version} is marked "
                        f"{'blocked' if is_blocked else 'deprecated'} by dependency policy."
                    ),
                    evidence={"policy": "blocked" if is_blocked else "deprecated"},
                )
            )

        if pkg_key in added_keys and _looks_like_dependency_confusion(pkg, prefix_tuple):
            findings.append(
                DependencyFinding(
                    rule_id="DEP-CONFUSION",
                    severity="high",
                    ecosystem=pkg.ecosystem,
                    package=pkg.name,
                    version=pkg.version,
                    file=pkg.source_file,
                    title=f"Potential dependency confusion risk: {pkg.name}",
                    message=(
                        f"Newly added unscoped package {pkg.ecosystem}:{pkg.name}@{pkg.version} "
                        "matches internal/private naming patterns and may be vulnerable to "
                        "public registry dependency confusion."
                    ),
                    evidence={"unscoped_internal_pattern": True},
                )
            )

        if pkg.ecosystem == "github_actions" and not pkg.pinned:
            findings.append(
                DependencyFinding(
                    rule_id="DEP-UNPINNED-ACTION",
                    severity="high",
                    ecosystem="github_actions",
                    package=pkg.name,
                    version=pkg.version,
                    file=pkg.source_file,
                    title=f"Unpinned GitHub Action: {pkg.name}@{pkg.version}",
                    message=(
                        f"GitHub Action {pkg.name}@{pkg.version} in {pkg.source_file} is not "
                        "pinned to a full 40-character commit SHA."
                    ),
                    evidence={"ref": pkg.version, "sha_pinned": False},
                )
            )

    # 4. Suspicious npm lifecycle script additions/changes (e.g. postinstall)
    base_scripts = _extract_npm_scripts(base_files or {})
    head_scripts = _extract_npm_scripts(head_files or {})
    for path, scripts in head_scripts.items():
        old_scripts = base_scripts.get(path, {})
        for script_name, cmd in scripts.items():
            if script_name.lower() not in _LIFECYCLE_SCRIPT_KEYS:
                continue
            if old_scripts.get(script_name) == cmd:
                continue
            is_exec_suspicious = bool(_SUSPICIOUS_SCRIPT_EXEC_RE.search(cmd))
            findings.append(
                DependencyFinding(
                    rule_id="DEP-LIFECYCLE-SCRIPT",
                    severity="critical" if is_exec_suspicious else "high",
                    ecosystem="npm",
                    package=f"scripts.{script_name}",
                    version="0.0.0",
                    file=path,
                    title=f"Suspicious npm lifecycle script `{script_name}`",
                    message=(
                        f"npm lifecycle script `{script_name}` was added or modified in {path}: "
                        f"{cmd[:160]}"
                    ),
                    evidence={
                        "script": script_name,
                        "suspicious_exec": is_exec_suspicious,
                        "previous": old_scripts.get(script_name),
                    },
                )
            )

    sbom = generate_sbom(head_pkgs, repo=repo)
    summary = {
        "base_package_count": len(base_pkgs),
        "head_package_count": len(head_pkgs),
        "change_count": len(changes),
        "finding_count": len(findings),
        "vulnerability_count": sum(1 for f in findings if f.rule_id == "DEP-VULN"),
        "license_violation_count": sum(1 for f in findings if f.rule_id == "DEP-LICENSE"),
        "unpinned_action_count": sum(1 for f in findings if f.rule_id == "DEP-UNPINNED-ACTION"),
        "major_upgrade_count": sum(1 for c in changes if c.major_bump),
        "ecosystems": sorted({p.ecosystem for p in head_pkgs}),
    }
    report = DependencyImpactReport(
        packages_base=base_pkgs,
        packages_head=head_pkgs,
        changes=changes,
        findings=findings,
        advisories_matched=advisories_matched,
        sbom=sbom,
        sarif={},
        summary=summary,
        deterministic=True,
    )
    report.sarif = generate_sarif(report)
    return report
