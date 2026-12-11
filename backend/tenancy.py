"""Multi-tenancy primitives for the hosted PR-Agent backend.

The web dashboard (a separate Worker) authenticates users via Clerk, derives
the tenant (Clerk org id, or ``"default"`` for the legacy single-operator
setup), the role (``admin``/``member``/``viewer``) and the user id, and
forwards them to this backend server-to-server as ``X-PR-Agent-Tenant`` /
``X-PR-Agent-Role`` / ``X-PR-Agent-User`` headers. Those headers are
trustworthy only because they arrive after the backend-token check in
``main.py``; this module merely provides the pure logic (plus the tenant
registry / membership / audit records in the shared store) that ``main.py``
enforces.

Scoping rule (strict): in hosted mode an agent created by a tenant is stamped
with that ``tenant_id``. Unstamped/legacy agents belong to the ``"default"``
tenant only, so a non-default tenant sees *only* agents stamped with its own
id — a tenant with no agents sees an empty list. The legacy single-operator
deployment (no tenant header, or tenant ``"default"``) sees everything, which
keeps pre-tenancy setups working unchanged.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Literal

try:  # cwd=backend
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import store  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.tenancy")

__all__ = [
    "Role",
    "TenantContext",
    "normalize_role",
    "sanitize_tenant_id",
    "context_from_headers",
    "can_access",
    "is_admin_only",
    "ensure_tenant",
    "get_tenant",
    "upsert_member",
    "list_members",
    "record_audit",
    "list_audit",
    "agent_tenant",
    "visible_agents",
    "owns_agent",
    "tenant_repo_union",
    "repo_allowed",
]

Role = Literal["admin", "member", "viewer"]

DEFAULT_TENANT = "default"
_TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")

_TENANT_HEADER = "X-PR-Agent-Tenant"
_ROLE_HEADER = "X-PR-Agent-Role"
_USER_HEADERS = ("X-PR-Agent-User", "X-PR-Agent-Dashboard-User")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_tenant_id(raw: Any) -> str:
    """Return ``raw`` if it is a safe tenant id, else ``"default"``."""
    tid = str(raw or "").strip()
    if tid in (".", "..") or not _TENANT_RE.match(tid):
        return DEFAULT_TENANT
    return tid


def normalize_role(raw: Any) -> Role:
    """Map a role string to ``admin``/``member``/``viewer`` by exact match.

    The ``org:`` prefix is stripped, then only exact ``admin``/``member`` map
    to those roles; explicit viewer names (``viewer``, ``guest``, ``read_only``,
    ``readonly``, ``read``) and every unknown custom role fail closed to
    ``viewer``. Substring matching is deliberately avoided: ``org:billing_admin``
    or ``org:non_admin`` must not become admin. Empty/missing stays ``member``
    (the Worker assigns it only when an org session carries no role claim).
    """
    text = str(raw or "").strip().lower()
    if not text:
        return "member"
    if text.startswith("org:"):
        text = text[4:]
    if text == "admin":
        return "admin"
    if text == "member":
        return "member"
    return "viewer"


@dataclass
class TenantContext:
    tenant_id: str = DEFAULT_TENANT
    user_id: str = ""
    role: str = "member"
    legacy: bool = True

    @property
    def is_default_tenant(self) -> bool:
        return self.legacy or self.tenant_id == DEFAULT_TENANT


def _get_header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        for candidate in (name, name.lower(), name.upper()):
            try:
                val = getter(candidate)
            except Exception:
                val = None
            if val is not None:
                return str(val)
    items = getattr(headers, "items", None)
    if callable(items):
        wanted = name.lower()
        try:
            for key, val in items():
                if str(key).lower() == wanted:
                    return str(val)
        except Exception:
            return None
    return None


def context_from_headers(headers: Any) -> TenantContext:
    """Build a :class:`TenantContext` from forwarded dashboard headers.

    ``legacy`` is True only when the tenant header is absent entirely (the
    pre-tenancy single-operator deployment); a present-but-invalid tenant id
    sanitizes to ``"default"`` but is not legacy.
    """
    raw_tenant = _get_header(headers, _TENANT_HEADER)
    legacy = raw_tenant is None or str(raw_tenant).strip() == ""
    tenant_id = DEFAULT_TENANT if legacy else sanitize_tenant_id(raw_tenant)
    raw_user = ""
    for name in _USER_HEADERS:
        val = _get_header(headers, name)
        if val is not None and str(val).strip():
            raw_user = str(val).strip()
            break
    return TenantContext(
        tenant_id=tenant_id,
        user_id=raw_user,
        role=normalize_role(_get_header(headers, _ROLE_HEADER)),
        legacy=legacy,
    )


# ---------------------------------------------------------------------------
# Permission matrix (defense in depth — main.py is the enforcement point)
# ---------------------------------------------------------------------------

_SAFE_METHODS = frozenset({"GET", "HEAD"})

# Methods/paths only an admin may touch. Patterns are regexes matched against
# the normalized path (no query string, no trailing slash except root).
_ADMIN_ONLY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"PUT", r"^/config/settings$"),
    (r"POST", r"^/config/test$"),
    (r"POST", r"^/agents$"),
    (r"PUT", r"^/agents/[^/]+$"),
    (r"DELETE", r"^/agents/[^/]+$"),
    (r"DELETE", r"(?:^|/)memory/[^/]+$"),
    (r"POST", r"(?:^|/)memory/[^/]+/approve$"),
    (r"POST", r"(?:^|/)memory/merge$"),
    (r"POST", r"(?:^|/)memory/decay$"),
    (r"DELETE", r"(?:^|/)wiki/index$"),
    (r"POST", r"^/runs/[^/]+/approve$"),
)


def _normalize_path(path: Any) -> str:
    p = str(path or "").split("?", 1)[0].strip()
    if not p.startswith("/"):
        p = "/" + p if p else "/"
    if len(p) > 1:
        p = p.rstrip("/")
    return p


def is_admin_only(method: Any, path: Any) -> bool:
    """True when ``method``+``path`` is in the admin-only set."""
    m = str(method or "").upper()
    p = _normalize_path(path)
    # Any /github-app/* mutation (POST/PUT/PATCH/DELETE — in practice the
    # routes are POST) is admin-only.
    if m not in _SAFE_METHODS and (p == "/github-app" or p.startswith("/github-app/")):
        return True
    return any(m == meth and re.search(pat, p) for meth, pat in _ADMIN_ONLY_PATTERNS)


def can_access(role: Any, method: Any, path: Any) -> bool:
    """Permission matrix mirror: viewer read-only, member everything except
    the admin-only set, admin everything."""
    normalized = normalize_role(role)
    m = str(method or "").upper()
    if normalized == "admin":
        return True
    if normalized == "viewer":
        return m in _SAFE_METHODS
    # member (and anything unrecognized, which normalizes to member)
    if m in _SAFE_METHODS or m == "OPTIONS":
        return True
    return not is_admin_only(m, path)


# ---------------------------------------------------------------------------
# Tenant registry + membership (shared store)
# ---------------------------------------------------------------------------


def _tenant_key(tenant_id: str) -> str:
    return f"tenantrec:{sanitize_tenant_id(tenant_id)}"


def _member_key(tenant_id: str, user_id: str) -> str:
    return f"tenantmember:{sanitize_tenant_id(tenant_id)}:{user_id}"


def get_tenant(tenant_id: str) -> dict | None:
    rec = store.rget_json(_tenant_key(tenant_id))
    return rec if isinstance(rec, dict) else None


def ensure_tenant(tenant_id: str, name: str = "") -> dict:
    """Create the tenant record if absent; never overwrites ``created_at``.

    Returns the stored record. A later call may fill in ``name`` when the
    existing record has none.
    """
    tid = sanitize_tenant_id(tenant_id)
    rec = {"id": tid, "name": str(name or ""), "created_at": _now_iso()}
    if store.rset_json(_tenant_key(tid), rec, nx=True):
        return rec
    existing = get_tenant(tid)
    if existing is None:
        return rec
    if str(name or "") and not existing.get("name"):
        existing = dict(existing, name=str(name))
        store.rset_json(_tenant_key(tid), existing)
    return existing


def upsert_member(tenant_id: str, user_id: str, role: Any) -> dict:
    tid = sanitize_tenant_id(tenant_id)
    rec = {
        "tenant_id": tid,
        "user_id": str(user_id or ""),
        "role": normalize_role(role),
        "updated_at": _now_iso(),
    }
    store.rset_json(_member_key(tid, rec["user_id"]), rec)
    return rec


def list_members(tenant_id: str) -> list[dict]:
    tid = sanitize_tenant_id(tenant_id)
    keys = store.rkeys(f"tenantmember:{tid}:*")
    members = [r for r in store.rget_json_many(keys) if isinstance(r, dict)]
    members.sort(key=lambda r: str(r.get("user_id") or ""))
    return members


# ---------------------------------------------------------------------------
# Audit log (newest first, capped)
# ---------------------------------------------------------------------------


def _ctx_field(ctx: Any, name: str, default: Any = None) -> Any:
    if isinstance(ctx, dict):
        return ctx.get(name, default)
    return getattr(ctx, name, default)


def record_audit(ctx: Any, action: str, target: str, detail: Any = None) -> None:
    """Append an audit entry for the tenant. Never raises."""
    try:
        tid = sanitize_tenant_id(_ctx_field(ctx, "tenant_id", DEFAULT_TENANT))
        entry = {
            "ts": _now_iso(),
            "tenant_id": tid,
            "user_id": str(_ctx_field(ctx, "user_id", "") or ""),
            "role": str(_ctx_field(ctx, "role", "") or ""),
            "action": str(action or ""),
            "target": str(target or ""),
            "detail": detail,
        }
        store.rlpush_json_capped(f"audit:{tid}", entry, 500)
    except Exception as exc:  # audit must never break the request path
        log.warning("tenancy: audit record failed (%s)", type(exc).__name__)


def list_audit(tenant_id: str, limit: int = 100) -> list[dict]:
    tid = sanitize_tenant_id(tenant_id)
    n = max(1, int(limit or 100))
    entries = store.rlrange_json(f"audit:{tid}", 0, n - 1)
    return [e for e in entries if isinstance(e, dict)]


# ---------------------------------------------------------------------------
# Agent scoping + repo allowance
# ---------------------------------------------------------------------------


def agent_tenant(cfg: Any) -> str:
    if not isinstance(cfg, dict):
        return DEFAULT_TENANT
    raw = cfg.get("tenant_id")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TENANT
    return sanitize_tenant_id(raw)


def visible_agents(ctx: TenantContext, agents: Iterable[Any]) -> list:
    """Agents visible to ``ctx``.

    Legacy/default tenant sees all. A non-default tenant sees only agents
    stamped with its own ``tenant_id``; unstamped legacy agents belong to the
    default tenant and are *not* shared, so a fresh tenant sees an empty list
    until it creates its own agents.
    """
    items = list(agents or [])
    if getattr(ctx, "legacy", False) or getattr(ctx, "tenant_id", DEFAULT_TENANT) == DEFAULT_TENANT:
        return items
    tid = ctx.tenant_id
    return [a for a in items if isinstance(a, dict) and agent_tenant(a) == tid]


def owns_agent(ctx: TenantContext, cfg: Any) -> bool:
    if getattr(ctx, "legacy", False) or getattr(ctx, "tenant_id", DEFAULT_TENANT) == DEFAULT_TENANT:
        return True
    return agent_tenant(cfg) == ctx.tenant_id


def tenant_repo_union(agents_for_tenant: Iterable[Any]) -> set[str]:
    """Explicit ``target_repos`` (lowercased) across ``agents_for_tenant``.

    Fail-closed access derivation for restricted tenants: only explicit
    repository names grant access. ``"*"`` and empty target lists contribute
    nothing (they mean match-all for *webhook routing* in legacy mode, but must
    never widen a restricted tenant's read scope), and no agents means deny-all.
    """
    union: set[str] = set()
    for cfg in agents_for_tenant or []:
        if not isinstance(cfg, dict):
            continue
        for repo in cfg.get("target_repos") or []:
            if not isinstance(repo, str):
                continue
            clean = repo.strip().lower()
            if clean and clean != "*":
                union.add(clean)
    return union


def repo_allowed(ctx: TenantContext, repo: Any, agents: Iterable[Any]) -> bool:
    """Whether ``ctx`` may act on ``repo`` given its visible ``agents``."""
    if getattr(ctx, "legacy", False) or getattr(ctx, "tenant_id", DEFAULT_TENANT) == DEFAULT_TENANT:
        return True
    return str(repo or "").strip().lower() in tenant_repo_union(agents)
