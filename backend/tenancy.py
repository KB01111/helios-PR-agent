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

from pydantic import BaseModel, Field, ValidationError

try:  # cwd=backend
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import store  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.tenancy")

__all__ = [
    "Role",
    "InstallationStatus",
    "InstallationRecord",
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
    "bind_installation",
    "get_installation",
    "list_tenant_installations",
    "list_tenant_repos",
    "resolve_tenant_for_installation",
    "resolve_tenant_for_repo",
    "set_installation_status",
    "update_installation_permissions",
    "add_installation_repos",
    "remove_installation_repos",
    "handle_repo_transfer",
    "revoke_tenant",
    "is_tenant_revoked",
    "migrate_legacy_to_tenant",
    "agent_tenant",
    "visible_agents",
    "owns_agent",
    "tenant_repo_union",
    "installation_allowed",
    "tenant_can_claim_repo",
    "repo_allowed",
]

Role = Literal["admin", "member", "viewer"]
InstallationStatus = Literal["active", "suspended", "deleted"]

DEFAULT_TENANT = "default"
_TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")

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
    (r"POST", r"^/sandboxes/smoke-test$"),
    (r"POST", r"^/workflow/learning/[^/]+/approve$"),
    (r"POST", r"^/workflow/learning/[^/]+/rollback$"),
    (r"POST", r"^/tenancy/installations/bind$"),
    (r"POST", r"^/tenancy/migrate-legacy$"),
    (r"PUT", r"(?:^|/)visual/config$"),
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
# Authoritative Installation-to-Tenant mapping & tenant revocation
# ---------------------------------------------------------------------------


class InstallationRecord(BaseModel):
    """Authoritative GitHub App installation -> tenant binding stored in Redis."""

    installation_id: int
    tenant_id: str
    account_login: str = ""
    account_type: str = ""
    status: InstallationStatus = "active"
    permissions: dict[str, str] = Field(default_factory=dict)
    repositories: list[str] = Field(default_factory=list)
    repo_ids: dict[str, int] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_now_iso)
    updated_at: str = Field(default_factory=_now_iso)
    revoked_at: str | None = None


def _valid_installation_id(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _valid_repo_id(raw: Any) -> int | None:
    return _valid_installation_id(raw)


def _norm_repo(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if not text or not _REPO_RE.fullmatch(text):
        return ""
    owner, name = text.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return ""
    return text


def _require_valid_tenant_id(raw: Any) -> str:
    tid = str(raw or "").strip()
    if not tid or tid in (".", "..") or not _TENANT_RE.match(tid):
        raise ValueError("invalid tenant_id")
    return tid


def _installation_key(installation_id: int) -> str:
    return f"ghinstrec:{int(installation_id)}"


def _tenant_installations_key(tenant_id: str) -> str:
    return f"ghinst-tenant:{sanitize_tenant_id(tenant_id)}"


def _repo_tenant_key(repo: str) -> str:
    return f"ghrepo-tenant:{repo.strip().lower()}"


def _repo_id_key(repo_id: int) -> str:
    return f"ghrepo-id:{int(repo_id)}"


def _tenant_revoked_key(tenant_id: str) -> str:
    return f"tenantrevoked:{sanitize_tenant_id(tenant_id)}"


def _norm_permissions(permissions: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(permissions, dict):
        return {}
    return {str(k): str(v) for k, v in permissions.items() if str(k).strip()}


def _norm_repo_ids(repo_ids: dict[str, int] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(repo_ids, dict):
        return out
    for raw_repo, raw_id in repo_ids.items():
        r = _norm_repo(raw_repo)
        rid = _valid_repo_id(raw_id)
        if r and rid is not None:
            out[r] = rid
    return out


def _get_repo_mapping(repo_low: str) -> dict[str, Any] | None:
    if not repo_low:
        return None
    raw = store.rget_json(_repo_tenant_key(repo_low))
    return raw if isinstance(raw, dict) else None


def _get_repo_id_mapping(repo_id: int | None) -> dict[str, Any] | None:
    rid = _valid_repo_id(repo_id)
    if rid is None:
        return None
    raw = store.rget_json(_repo_id_key(rid))
    return raw if isinstance(raw, dict) else None


def _read_tenant_installation_ids(tenant_id: str) -> list[int]:
    raw = store.rget_json(_tenant_installations_key(tenant_id))
    if not isinstance(raw, list):
        return []
    seen: set[int] = set()
    out: list[int] = []
    for item in raw:
        iid = _valid_installation_id(item)
        if iid is not None and iid not in seen:
            seen.add(iid)
            out.append(iid)
    return sorted(out)


def _add_tenant_installation_id(tenant_id: str, installation_id: int) -> None:
    tid = sanitize_tenant_id(tenant_id)
    with store.key_lock(f"ghinst-tenant-lock:{tid}"):
        ids = _read_tenant_installation_ids(tid)
        if installation_id not in ids:
            ids.append(installation_id)
            ids.sort()
            store.rset_json(_tenant_installations_key(tid), ids)


def _remove_tenant_installation_id(tenant_id: str, installation_id: int) -> None:
    tid = sanitize_tenant_id(tenant_id)
    with store.key_lock(f"ghinst-tenant-lock:{tid}"):
        ids = [i for i in _read_tenant_installation_ids(tid) if i != installation_id]
        store.rset_json(_tenant_installations_key(tid), ids)


def _write_repo_mappings(rec: InstallationRecord, repos: Iterable[str]) -> None:
    for r in repos:
        r_low = _norm_repo(r)
        if not r_low:
            continue
        rid = rec.repo_ids.get(r_low)
        store.rset_json(
            _repo_tenant_key(r_low),
            {
                "installation_id": rec.installation_id,
                "tenant_id": rec.tenant_id,
                "repo_id": rid,
            },
        )
        if rid is not None:
            store.rset_json(
                _repo_id_key(rid),
                {
                    "repo": r_low,
                    "installation_id": rec.installation_id,
                    "tenant_id": rec.tenant_id,
                },
            )


def _mark_repo_orphaned(
    repo_low: str,
    *,
    repo_id: int | None = None,
    only_if_installation: int | None = None,
    transferred_to: str | None = None,
) -> None:
    now = _now_iso()
    if repo_low:
        existing = _get_repo_mapping(repo_low)
        if only_if_installation is None or (
            isinstance(existing, dict) and existing.get("installation_id") == only_if_installation
        ):
            payload: dict[str, Any] = {
                "installation_id": None,
                "tenant_id": None,
                "repo_id": repo_id if repo_id is not None else (existing.get("repo_id") if isinstance(existing, dict) else None),
                "orphaned": True,
                "revoked_at": now,
            }
            if transferred_to:
                payload["transferred_to"] = transferred_to
            store.rset_json(_repo_tenant_key(repo_low), payload)
    rid = _valid_repo_id(repo_id)
    if rid is not None:
        existing_id = _get_repo_id_mapping(rid)
        if only_if_installation is None or (
            isinstance(existing_id, dict) and existing_id.get("installation_id") == only_if_installation
        ):
            store.rset_json(
                _repo_id_key(rid),
                {
                    "repo": transferred_to or repo_low or (str(existing_id.get("repo") or "") if isinstance(existing_id, dict) else ""),
                    "installation_id": None,
                    "tenant_id": None,
                    "orphaned": True,
                    "revoked_at": now,
                },
            )


def _evict_tokens_best_effort(installation_ids: Iterable[int]) -> None:
    try:
        try:  # cwd=backend
            import github_app
        except ImportError:  # pragma: no cover
            from backend import github_app  # type: ignore[no-redef]
        for iid in installation_ids:
            github_app.evict_installation_token(iid)
    except Exception as exc:
        log.debug("tenancy: best-effort token eviction skipped (%s)", type(exc).__name__)


def is_tenant_revoked(tenant_id: str) -> bool:
    """True when ``tenant_id`` has been explicitly revoked."""
    raw = str(tenant_id or "").strip()
    if not raw:
        return False
    tid = sanitize_tenant_id(raw)
    rev = store.rget_json(_tenant_revoked_key(tid))
    if isinstance(rev, dict) and rev.get("revoked") is True:
        return True
    rec = get_tenant(tid)
    return bool(isinstance(rec, dict) and rec.get("revoked") is True)


def get_installation(installation_id: int) -> InstallationRecord | None:
    """Fetch the authoritative :class:`InstallationRecord` for ``installation_id``."""
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return None
    raw = store.rget_json(_installation_key(iid))
    if not isinstance(raw, dict):
        return None
    try:
        return InstallationRecord.model_validate(raw)
    except ValidationError:
        return None


def bind_installation(
    installation_id: int,
    tenant_id: str,
    *,
    account_login: str = "",
    account_type: str = "",
    permissions: dict[str, Any] | None = None,
    repos: list[str] | None = None,
    repo_ids: dict[str, int] | None = None,
    allow_reassign: bool = False,
) -> InstallationRecord:
    """Create or update the authoritative installation -> tenant binding."""
    iid = _valid_installation_id(installation_id)
    if iid is None:
        raise ValueError("installation_id must be a positive integer")
    tid = _require_valid_tenant_id(tenant_id)
    if is_tenant_revoked(tid):
        raise ValueError(f"tenant {tid} is revoked")

    ensure_tenant(tid)
    now = _now_iso()

    with store.key_lock(f"ghinst-lock:{iid}"):
        existing = get_installation(iid)
        old_tenant = existing.tenant_id if existing is not None else None
        if (
            not allow_reassign
            and old_tenant is not None
            and old_tenant not in (DEFAULT_TENANT, tid)
        ):
            raise PermissionError(f"installation {iid} is already owned by another tenant")
        old_repos = set(existing.repositories) if existing is not None else set()
        old_repo_ids = dict(existing.repo_ids) if existing is not None else {}

        next_repo_ids = dict(old_repo_ids) if repos is None else {}
        incoming_ids = _norm_repo_ids(repo_ids)
        next_repo_ids.update(incoming_ids)

        if repos is not None:
            repo_set = {_norm_repo(r) for r in repos}
            repo_set.update(incoming_ids.keys())
            repo_set.discard("")
            # Carry over known repo_ids for retained repos if not explicitly overwritten
            for r in repo_set:
                if r not in next_repo_ids and r in old_repo_ids:
                    next_repo_ids[r] = old_repo_ids[r]
            next_repos = sorted(repo_set)
        else:
            repo_set = set(old_repos)
            repo_set.update(incoming_ids.keys())
            repo_set.discard("")
            next_repos = sorted(repo_set)

        final_repo_ids = {r: next_repo_ids[r] for r in next_repos if r in next_repo_ids}
        preserved_status: InstallationStatus = existing.status if existing is not None else "active"
        preserved_revoked_at = existing.revoked_at if existing is not None else None

        with store.key_lock("ghrepo-bind-lock"):
            if not allow_reassign:
                for r in next_repos:
                    existing_map = store.rget_json(_repo_tenant_key(r))
                    if isinstance(existing_map, dict) and not existing_map.get("orphaned"):
                        owner_tid = str(existing_map.get("tenant_id") or "").strip()
                        if owner_tid and owner_tid not in (DEFAULT_TENANT, tid):
                            raise PermissionError(f"repository {r} is already bound to another tenant")
                for r, rid in final_repo_ids.items():
                    existing_id_map = store.rget_json(_repo_id_key(rid))
                    if isinstance(existing_id_map, dict) and not existing_id_map.get("orphaned"):
                        id_owner_tid = str(existing_id_map.get("tenant_id") or "").strip()
                        if id_owner_tid and id_owner_tid not in (DEFAULT_TENANT, tid):
                            raise PermissionError(f"repository id {rid} ({r}) is already bound to another tenant")

            next_perms = (
                _norm_permissions(permissions)
                if permissions is not None
                else (dict(existing.permissions) if existing is not None else {})
            )
            rec = InstallationRecord(
                installation_id=iid,
                tenant_id=tid,
                account_login=str(account_login or (existing.account_login if existing else "")).strip(),
                account_type=str(account_type or (existing.account_type if existing else "")).strip(),
                status=preserved_status,
                permissions=next_perms,
                repositories=next_repos,
                repo_ids=final_repo_ids,
                created_at=existing.created_at if existing is not None else now,
                updated_at=now,
                revoked_at=preserved_revoked_at,
            )
            store.rset_json(_installation_key(iid), rec.model_dump())

            if old_tenant and old_tenant != tid:
                _remove_tenant_installation_id(old_tenant, iid)
            _add_tenant_installation_id(tid, iid)

            # Detach any repos dropped from this installation during re-bind
            dropped = old_repos - set(rec.repositories)
            for r in dropped:
                _mark_repo_orphaned(r, repo_id=old_repo_ids.get(r), only_if_installation=iid)

            if rec.status == "active":
                _write_repo_mappings(rec, rec.repositories)
            return rec


def list_tenant_installations(tenant_id: str) -> list[InstallationRecord]:
    """All :class:`InstallationRecord` entries indexed under ``tenant_id``."""
    tid = sanitize_tenant_id(tenant_id)
    ids = _read_tenant_installation_ids(tid)
    if not ids:
        return []
    raws = store.rget_json_many([_installation_key(iid) for iid in ids])
    records: list[InstallationRecord] = []
    for raw in raws:
        if not isinstance(raw, dict):
            continue
        try:
            rec = InstallationRecord.model_validate(raw)
        except ValidationError:
            continue
        if rec.tenant_id == tid:
            records.append(rec)
    records.sort(key=lambda r: r.installation_id)
    return records


def list_tenant_repos(tenant_id: str) -> set[str]:
    """Lowercased repos across all *active* installations owned by ``tenant_id``."""
    tid = sanitize_tenant_id(tenant_id)
    if is_tenant_revoked(tid):
        return set()
    repos: set[str] = set()
    for rec in list_tenant_installations(tid):
        if rec.status != "active":
            continue
        for r in rec.repositories:
            clean = _norm_repo(r)
            if clean:
                repos.add(clean)
    return repos


def resolve_tenant_for_installation(
    installation_id: int | None,
    *,
    allow_legacy_fallback: bool = False,
) -> str | None:
    """Resolve the authoritative tenant for ``installation_id``.

    ONLY resolves from verified stored installation records. Returns ``None`` if
    the installation is suspended/deleted, its tenant is revoked, or no binding
    exists (unless ``allow_legacy_fallback=True`` for an *unbound* installation).
    Never falls back when an installation is known to be suspended/deleted or
    its tenant is revoked.
    """
    iid = _valid_installation_id(installation_id)
    if iid is None:
        if allow_legacy_fallback and not is_tenant_revoked(DEFAULT_TENANT):
            return DEFAULT_TENANT
        return None
    rec = get_installation(iid)
    if rec is None:
        if allow_legacy_fallback and not is_tenant_revoked(DEFAULT_TENANT):
            return DEFAULT_TENANT
        return None
    if rec.status != "active":
        return None
    if is_tenant_revoked(rec.tenant_id):
        return None
    return rec.tenant_id


def resolve_tenant_for_repo(
    repo: str,
    *,
    repo_id: int | None = None,
    installation_id: int | None = None,
) -> str | None:
    """Resolve the authoritative tenant owning ``repo`` (failing closed on conflict/orphan/revocation)."""
    repo_low = _norm_repo(repo)
    rid = _valid_repo_id(repo_id)
    iid = _valid_installation_id(installation_id)

    repo_mapping = _get_repo_mapping(repo_low) if repo_low else None
    id_mapping = _get_repo_id_mapping(rid) if rid is not None else None

    if installation_id is not None:
        if iid is None:
            return None
        inst_rec = get_installation(iid)
        inst_tid = resolve_tenant_for_installation(iid)
        if inst_rec is None or inst_tid is None:
            return None
        # Reject orphaned records unless explicitly present on this active installation
        if isinstance(repo_mapping, dict) and repo_mapping.get("orphaned"):
            if repo_low not in inst_rec.repositories:
                return None
        if isinstance(id_mapping, dict) and id_mapping.get("orphaned"):
            if rid is not None and rid not in inst_rec.repo_ids.values():
                return None
        # Reject conflicts with another active installation's mapping
        for mapping in (repo_mapping, id_mapping):
            if not isinstance(mapping, dict) or mapping.get("orphaned"):
                continue
            m_tid = mapping.get("tenant_id")
            m_iid = _valid_installation_id(mapping.get("installation_id"))
            if m_tid and m_tid != inst_tid:
                if m_iid is None or resolve_tenant_for_installation(m_iid) is not None:
                    return None
        # If the installation tracks an explicit repo list, require membership
        if inst_rec.repositories:
            in_repos = bool(repo_low and repo_low in inst_rec.repositories)
            in_ids = bool(rid is not None and rid in inst_rec.repo_ids.values())
            if not (in_repos or in_ids):
                return None
        return inst_tid

    # No installation_id passed: resolve via immutable repo_id first, then repo name
    if isinstance(id_mapping, dict):
        if id_mapping.get("orphaned"):
            return None
        m_iid = _valid_installation_id(id_mapping.get("installation_id"))
        m_tid = str(id_mapping.get("tenant_id") or "")
        resolved = resolve_tenant_for_installation(m_iid)
        if resolved is None or (m_tid and resolved != m_tid):
            return None
        if isinstance(repo_mapping, dict):
            if repo_mapping.get("orphaned"):
                return None
            r_tid = str(repo_mapping.get("tenant_id") or "")
            if r_tid and r_tid != resolved:
                return None
        return resolved

    if isinstance(repo_mapping, dict):
        if repo_mapping.get("orphaned"):
            return None
        m_iid = _valid_installation_id(repo_mapping.get("installation_id"))
        m_tid = str(repo_mapping.get("tenant_id") or "")
        resolved = resolve_tenant_for_installation(m_iid)
        if resolved is None or (m_tid and resolved != m_tid):
            return None
        inst_rec = get_installation(m_iid) if m_iid is not None else None
        if inst_rec is None:
            return None
        if inst_rec.repositories and repo_low and repo_low not in inst_rec.repositories:
            return None
        return resolved

    return None


def set_installation_status(
    installation_id: int,
    status: InstallationStatus,
) -> InstallationRecord | None:
    """Transition an installation between ``active``, ``suspended``, and ``deleted``."""
    if status not in ("active", "suspended", "deleted"):
        raise ValueError(f"invalid installation status: {status!r}")
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return None
    with store.key_lock(f"ghinst-lock:{iid}"):
        rec = get_installation(iid)
        if rec is None:
            return None
        # Deleted installations are terminal: a delayed unsuspend webhook must never reactivate them.
        if rec.status == "deleted" and status != "deleted":
            log.warning(
                "tenancy: refusing to transition deleted installation %d to %s",
                iid,
                status,
            )
            return rec
        # Never reactivate an installation whose tenant is revoked.
        if status == "active" and is_tenant_revoked(rec.tenant_id):
            log.warning(
                "tenancy: refusing to activate installation %d for revoked tenant %s",
                iid,
                rec.tenant_id,
            )
            return rec
        now = _now_iso()
        rec.status = status
        rec.updated_at = now
        if status in ("suspended", "deleted"):
            rec.revoked_at = now
        else:
            rec.revoked_at = None
        store.rset_json(_installation_key(iid), rec.model_dump())
        if status == "active":
            _write_repo_mappings(rec, rec.repositories)
        elif status in ("suspended", "deleted"):
            _evict_tokens_best_effort([iid])
        return rec


def update_installation_permissions(
    installation_id: int,
    permissions: dict[str, Any],
) -> InstallationRecord | None:
    """Update granted GitHub App permissions on an installation record."""
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return None
    with store.key_lock(f"ghinst-lock:{iid}"):
        rec = get_installation(iid)
        if rec is None:
            return None
        rec.permissions = _norm_permissions(permissions)
        rec.updated_at = _now_iso()
        store.rset_json(_installation_key(iid), rec.model_dump())
        return rec


def add_installation_repos(
    installation_id: int,
    repos: list[str],
    repo_ids: dict[str, int] | None = None,
) -> InstallationRecord | None:
    """Attach repositories (and optional immutable GitHub repo IDs) to an installation."""
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return None
    with store.key_lock(f"ghinst-lock:{iid}"):
        rec = get_installation(iid)
        if rec is None:
            return None
        incoming_ids = _norm_repo_ids(repo_ids)
        repo_set = set(rec.repositories)
        added_clean: list[str] = []
        for raw_r in list(repos or []) + list(incoming_ids.keys()):
            r = _norm_repo(raw_r)
            if r:
                if r not in repo_set:
                    repo_set.add(r)
                if r not in added_clean:
                    added_clean.append(r)
        rec.repositories = sorted(repo_set)
        rec.repo_ids.update(incoming_ids)
        rec.updated_at = _now_iso()
        store.rset_json(_installation_key(iid), rec.model_dump())
        if rec.status != "deleted":
            _write_repo_mappings(rec, added_clean)
        return rec


def remove_installation_repos(
    installation_id: int,
    repos: list[str],
    repo_ids: dict[str, int] | None = None,
) -> InstallationRecord | None:
    """Detach repositories from an installation and fail-close their repo mappings."""
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return None
    with store.key_lock(f"ghinst-lock:{iid}"):
        rec = get_installation(iid)
        if rec is None:
            return None
        incoming_ids = _norm_repo_ids(repo_ids)
        to_remove = {_norm_repo(r) for r in (repos or [])}
        to_remove.update(incoming_ids.keys())
        to_remove.discard("")

        removed_ids: dict[str, list[int]] = {}
        for r in to_remove:
            stored_id = rec.repo_ids.pop(r, None)
            ev_id = incoming_ids.get(r)
            ids_for_repo: list[int] = []
            if ev_id is not None:
                ids_for_repo.append(ev_id)
            if stored_id is not None and stored_id not in ids_for_repo:
                ids_for_repo.append(stored_id)
            removed_ids[r] = ids_for_repo

        rec.repositories = [r for r in rec.repositories if r not in to_remove]
        rec.updated_at = _now_iso()
        store.rset_json(_installation_key(iid), rec.model_dump())

        for r in to_remove:
            ids_for_repo = removed_ids.get(r) or []
            if not ids_for_repo:
                _mark_repo_orphaned(r, repo_id=None, only_if_installation=iid)
            else:
                _mark_repo_orphaned(r, repo_id=ids_for_repo[0], only_if_installation=iid)
                for extra_id in ids_for_repo[1:]:
                    _mark_repo_orphaned("", repo_id=extra_id, only_if_installation=iid)
        return rec


def handle_repo_transfer(
    old_repo: str,
    new_repo: str,
    *,
    repo_id: int | None = None,
    new_installation_id: int | None = None,
) -> dict[str, Any]:
    """Handle a repository rename or cross-org transfer safely (fail-closed).

    Detaches ``old_repo`` from its prior installation. Rebinds ``new_repo`` ONLY
    when ``new_installation_id`` resolves to an active, non-revoked tenant;
    otherwise marks the repo orphaned/revoked so unauthorized access fails closed.
    """
    old_low = _norm_repo(old_repo)
    new_low = _norm_repo(new_repo)
    rid = _valid_repo_id(repo_id)

    old_mapping = _get_repo_mapping(old_low) if old_low else None
    id_mapping = _get_repo_id_mapping(rid) if rid is not None else None

    if not old_low and isinstance(id_mapping, dict):
        old_low = _norm_repo(id_mapping.get("repo"))
        if old_low:
            old_mapping = _get_repo_mapping(old_low)

    known_repo_id = rid
    if known_repo_id is None and isinstance(old_mapping, dict):
        known_repo_id = _valid_repo_id(old_mapping.get("repo_id"))

    old_inst_id = _valid_installation_id(
        (old_mapping.get("installation_id") if isinstance(old_mapping, dict) else None)
        or (id_mapping.get("installation_id") if isinstance(id_mapping, dict) else None)
    )
    old_tenant_id = (
        str(old_mapping.get("tenant_id") or "") if isinstance(old_mapping, dict) else ""
    ) or (str(id_mapping.get("tenant_id") or "") if isinstance(id_mapping, dict) else "")
    old_tenant_id_out: str | None = old_tenant_id or None

    # 1. Detach old mapping from previous installation
    if old_inst_id is not None and old_low:
        remove_installation_repos(
            old_inst_id,
            [old_low],
            repo_ids={old_low: known_repo_id} if known_repo_id is not None else None,
        )
    if old_low:
        _mark_repo_orphaned(
            old_low,
            repo_id=known_repo_id,
            transferred_to=new_low or None,
        )

    # 2. Rebind ONLY if new_installation_id is active and bound to a non-revoked tenant
    target_iid = _valid_installation_id(new_installation_id)
    target_tenant = resolve_tenant_for_installation(target_iid) if target_iid is not None else None
    if new_low and target_iid is not None and target_tenant is not None:
        add_installation_repos(
            target_iid,
            [new_low],
            repo_ids={new_low: known_repo_id} if known_repo_id is not None else None,
        )
        return {
            "old_repo": old_low,
            "new_repo": new_low,
            "repo_id": known_repo_id,
            "old_installation_id": old_inst_id,
            "old_tenant_id": old_tenant_id_out,
            "new_installation_id": target_iid,
            "new_tenant_id": target_tenant,
            "rebound": True,
            "orphaned": False,
        }

    # 3. Otherwise mark orphaned/revoked so unauthorized access fails closed
    if new_low:
        _mark_repo_orphaned(new_low, repo_id=known_repo_id)
    elif known_repo_id is not None:
        _mark_repo_orphaned("", repo_id=known_repo_id)

    if old_inst_id is not None:
        _evict_tokens_best_effort([old_inst_id])

    return {
        "old_repo": old_low,
        "new_repo": new_low,
        "repo_id": known_repo_id,
        "old_installation_id": old_inst_id,
        "old_tenant_id": old_tenant_id_out,
        "new_installation_id": target_iid,
        "new_tenant_id": None,
        "rebound": False,
        "orphaned": True,
    }


def revoke_tenant(tenant_id: str, *, reason: str = "revoked") -> dict[str, Any]:
    """Revoke a tenant, suspend all of its installations, and evict cached tokens."""
    tid = _require_valid_tenant_id(tenant_id)
    now = _now_iso()
    clean_reason = str(reason or "revoked").strip() or "revoked"

    store.rset_json(
        _tenant_revoked_key(tid),
        {
            "tenant_id": tid,
            "revoked": True,
            "reason": clean_reason,
            "revoked_at": now,
        },
    )
    existing = get_tenant(tid) or ensure_tenant(tid)
    updated_tenant = dict(existing, revoked=True, revoked_at=now, revoked_reason=clean_reason)
    store.rset_json(_tenant_key(tid), updated_tenant)

    installation_ids: list[int] = []
    for inst in list_tenant_installations(tid):
        installation_ids.append(inst.installation_id)
        if inst.status != "deleted":
            set_installation_status(inst.installation_id, "suspended")

    _evict_tokens_best_effort(installation_ids)

    return {
        "tenant_id": tid,
        "revoked": True,
        "reason": clean_reason,
        "revoked_at": now,
        "installation_ids": installation_ids,
    }


def migrate_legacy_to_tenant(tenant_id: str) -> dict[str, Any]:
    """Adopt ``default``-owned agents and unbound cached installations into ``tenant_id``."""
    tid = _require_valid_tenant_id(tenant_id)
    if tid == DEFAULT_TENANT:
        raise ValueError("target tenant_id must not be 'default'")
    if is_tenant_revoked(tid):
        raise ValueError(f"tenant {tid} is revoked")

    ensure_tenant(tid)

    with store.key_lock("legacy-migrate-lock"):
        # 1. Adopt default/unstamped agents without touching other tenants' agents
        migrated_agents: list[str] = []
        agent_keys = sorted(store.rkeys("agent:*"))
        if agent_keys:
            agent_recs = store.rget_json_many(agent_keys)
            for key, ag in zip(agent_keys, agent_recs):
                if not isinstance(ag, dict):
                    continue
                if agent_tenant(ag) == DEFAULT_TENANT:
                    updated = dict(ag, tenant_id=tid)
                    store.rset_json(key, updated)
                    aid = str(updated.get("id") or key.split("agent:", 1)[-1])
                    migrated_agents.append(aid)

        # 2. Adopt default-bound InstallationRecords
        migrated_installations: set[int] = set()
        migrated_repos: set[str] = set()
        for inst in list_tenant_installations(DEFAULT_TENANT):
            rec = bind_installation(
                inst.installation_id,
                tid,
                account_login=inst.account_login,
                account_type=inst.account_type,
                permissions=inst.permissions,
                repos=list(inst.repositories),
                repo_ids=dict(inst.repo_ids),
            )
            migrated_installations.add(rec.installation_id)
            migrated_repos.update(rec.repositories)

        # 3. Adopt unbound legacy ghinst:{owner/repo} cache entries
        cached_keys = sorted(store.rkeys("ghinst:*"))
        if cached_keys:
            raw_vals = store.rget_many(cached_keys)
            by_inst: dict[int, list[str]] = {}
            for key, raw_val in zip(cached_keys, raw_vals):
                repo_name = _norm_repo(key.split("ghinst:", 1)[-1])
                iid = _valid_installation_id(raw_val)
                if repo_name and iid is not None:
                    by_inst.setdefault(iid, []).append(repo_name)
            for iid, repo_list in sorted(by_inst.items()):
                existing = get_installation(iid)
                if existing is None:
                    rec = bind_installation(iid, tid, repos=repo_list)
                    migrated_installations.add(rec.installation_id)
                    migrated_repos.update(rec.repositories)
                elif existing.tenant_id == tid:
                    rec = add_installation_repos(iid, repo_list)
                    if rec is not None:
                        migrated_installations.add(rec.installation_id)
                        migrated_repos.update(repo_list)
                # Never steal an installation already bound to a different non-default tenant

    return {
        "tenant_id": tid,
        "migrated_agents": migrated_agents,
        "migrated_installations": sorted(migrated_installations),
        "migrated_repos": sorted(migrated_repos),
    }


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
    tid = getattr(ctx, "tenant_id", DEFAULT_TENANT)
    if is_tenant_revoked(tid):
        return []
    if getattr(ctx, "legacy", False) or tid == DEFAULT_TENANT:
        return items
    return [a for a in items if isinstance(a, dict) and agent_tenant(a) == tid]


def owns_agent(ctx: TenantContext, cfg: Any) -> bool:
    tid = getattr(ctx, "tenant_id", DEFAULT_TENANT)
    if is_tenant_revoked(tid):
        return False
    if getattr(ctx, "legacy", False) or tid == DEFAULT_TENANT:
        return True
    return agent_tenant(cfg) == tid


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


def installation_allowed(ctx: TenantContext, installation_id: int | None) -> bool:
    """Whether ``ctx`` is permitted to use ``installation_id`` (fail-closed)."""
    tid = getattr(ctx, "tenant_id", DEFAULT_TENANT)
    if is_tenant_revoked(tid):
        return False
    iid = _valid_installation_id(installation_id)
    if iid is None:
        return False
    rec = get_installation(iid)
    if getattr(ctx, "legacy", False) or tid == DEFAULT_TENANT:
        if rec is None:
            return True
        return rec.status == "active" and not is_tenant_revoked(rec.tenant_id)
    return resolve_tenant_for_installation(iid) == tid


def _repo_has_authoritative_record(repo_low: str) -> tuple[bool, str | None]:
    """Return ``(has_record, resolved_tenant_or_none)`` for ``repo_low``."""
    mapping = _get_repo_mapping(repo_low)
    if mapping is not None:
        return True, resolve_tenant_for_repo(repo_low)
    raw_cached = store.rget(f"ghinst:{repo_low}")
    cached_iid = _valid_installation_id(raw_cached)
    if cached_iid is not None and get_installation(cached_iid) is not None:
        return True, resolve_tenant_for_installation(cached_iid)
    return False, None


def tenant_can_claim_repo(
    ctx: TenantContext,
    repo: Any,
    *,
    require_installation: bool = False,
) -> bool:
    """Whether ``ctx`` may claim/bind ``repo`` in agent configuration.

    Revoked tenants always fail closed. If an installation record exists for
    ``repo``, a non-legacy tenant can ONLY claim it if that installation is
    ``active`` and belongs to ``ctx.tenant_id``.
    """
    tid = getattr(ctx, "tenant_id", DEFAULT_TENANT)
    if is_tenant_revoked(tid):
        return False
    repo_low = _norm_repo(repo)
    if not repo_low:
        return False
    if getattr(ctx, "legacy", False) or tid == DEFAULT_TENANT:
        return True
    has_record, resolved = _repo_has_authoritative_record(repo_low)
    if has_record:
        return resolved == tid
    if require_installation:
        return False
    return True


def repo_allowed(ctx: TenantContext, repo: Any, agents: Iterable[Any] = ()) -> bool:
    """Whether ``ctx`` may act on ``repo`` given its visible ``agents`` and installations."""
    tid = getattr(ctx, "tenant_id", DEFAULT_TENANT)
    if is_tenant_revoked(tid):
        return False
    if getattr(ctx, "legacy", False) or tid == DEFAULT_TENANT:
        return True
    repo_low = _norm_repo(repo)
    if not repo_low:
        return False
    has_record, resolved = _repo_has_authoritative_record(repo_low)
    if has_record:
        return resolved == tid
    return repo_low in tenant_repo_union(agents)
