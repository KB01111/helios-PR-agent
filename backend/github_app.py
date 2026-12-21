"""GitHub credentials for backend API calls: GitHub App first, PAT fallback.

A GitHub App gives the agent its own bot identity and is the only way to
create Check Runs (the merge-readiness gate). When the App is configured the
backend mints a short-lived *installation token* per repository; otherwise it
uses the classic ``GITHUB_TOKEN`` (PAT) exactly as before.

Env:
  GITHUB_APP_ID                 numeric App id
  GITHUB_APP_PRIVATE_KEY        PEM text (literal ``\\n`` sequences are accepted)
  GITHUB_APP_PRIVATE_KEY_PATH   or a path to the .pem file
  GITHUB_APP_SLUG               optional; used for @mentions and status output
  GITHUB_TOKEN                  PAT fallback

Installation tokens are cached in process memory only (never in Redis): they
are bearer credentials and expire after one hour anyway. Installation ids are
not secret and are cached in the shared store (``ghinst:{owner/repo}``) so
every worker can resolve them without an extra API call.

Hosted vs BYO mode (env-driven, backwards compatible):
  * Hosted (shared public App): the operator creates ONE public GitHub App
    once; its credentials live only on this backend's env
    (``HOSTED_GITHUB_APP_SLUG`` carries its slug) and every customer org just
    installs it. No per-tenant App credentials ever exist.
  * BYO (per-deployment private App): each deployment creates its own private
    App via the manifest flow and configures it with the classic
    ``GITHUB_APP_ID`` / ``GITHUB_APP_PRIVATE_KEY`` env vars.

``HOSTED_GITHUB_APP_SLUG`` / ``HOSTED_MODE`` / ``GITHUB_APP_PUBLIC`` select
hosted mode; without them behaviour is exactly the historical BYO mode.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]


try:  # cwd=backend
    import store
    import tenancy
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import store  # type: ignore[no-redef]
    from backend import tenancy  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.github-app")

GITHUB_API = "https://api.github.com"
_INSTALL_KEY = "ghinst:{repo}"
_INSTALL_TTL_S = 7 * 24 * 3600
# Refresh installation tokens this long before GitHub's expiry.
_TOKEN_SKEW_S = 300

_token_cache: dict[int, tuple[str, float]] = {}
_token_lock = threading.Lock()
_discovered_slug: str = ""
_discovered_public: bool = False

HOSTED_SLUG_ENV = "HOSTED_GITHUB_APP_SLUG"


class GitHubAppError(RuntimeError):
    """The App is configured but a token could not be obtained."""


class _TokenDeniedError(GitHubAppError):
    """Access was explicitly denied by tenancy/installation policy (fail closed)."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def app_id() -> str:
    return (os.getenv("GITHUB_APP_ID") or "").strip()


def app_slug() -> str:
    env_slug = (os.getenv("GITHUB_APP_SLUG") or "").strip()
    if env_slug:
        return env_slug
    with _token_lock:
        return _discovered_slug


def remember_app_slug(slug: Any) -> None:
    """Cache the live App slug discovered from ``GET /app`` when ``GITHUB_APP_SLUG`` is unset."""
    global _discovered_slug
    clean = str(slug or "").strip()
    if clean:
        with _token_lock:
            _discovered_slug = clean


def _env_truthy(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def hosted_slug() -> str:
    """Slug of the operator's shared public App (``HOSTED_GITHUB_APP_SLUG``), or ""."""
    return (os.getenv(HOSTED_SLUG_ENV) or "").strip()


def is_hosted() -> bool:
    """Hosted/shared-App mode: a public App slug is configured, or the
    ``HOSTED_MODE`` / ``GITHUB_APP_PUBLIC`` env switches are on."""
    return bool(hosted_slug()) or _env_truthy("HOSTED_MODE") or _env_truthy("GITHUB_APP_PUBLIC")


def is_public() -> bool:
    """Whether the configured App is public (anyone may install it)."""
    if _env_truthy("GITHUB_APP_PUBLIC") or hosted_slug():
        return True
    with _token_lock:
        return bool(_discovered_public)


def app_mode() -> str:
    """``hosted`` (one shared public App) | ``byo`` (per-deployment App)."""
    return "hosted" if is_hosted() else "byo"


def _private_key() -> str:
    raw = (os.getenv("GITHUB_APP_PRIVATE_KEY") or "").strip()
    if raw:
        # .env files and CI secrets often carry the PEM on one line.
        return raw.replace("\\n", "\n")
    path = (os.getenv("GITHUB_APP_PRIVATE_KEY_PATH") or "").strip()
    if path:
        try:
            return Path(path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            log.warning("github_app: private key file unreadable (%s)", type(exc).__name__)
    return ""


def app_configured() -> bool:
    return bool(app_id() and _private_key())


def pat_token() -> str:
    return (os.getenv("GITHUB_TOKEN") or "").strip()


def auth_mode() -> str:
    """``app`` | ``pat`` | ``none`` — what backend GitHub calls will use."""
    if app_configured():
        return "app"
    if pat_token():
        return "pat"
    return "none"


# ---------------------------------------------------------------------------
# App JWT + installation tokens
# ---------------------------------------------------------------------------


def app_jwt(now: float | None = None) -> str:
    """RS256 JWT identifying the App (valid ~9 minutes, clock-skew tolerant)."""
    if not app_configured():
        raise GitHubAppError("GitHub App is not configured")
    try:
        import jwt  # PyJWT[crypto]
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise GitHubAppError("PyJWT[crypto] is not installed") from exc
    issued = int(now if now is not None else time.time())
    payload = {"iat": issued - 60, "exp": issued + 9 * 60, "iss": app_id()}
    try:
        return jwt.encode(payload, _private_key(), algorithm="RS256")
    except Exception as exc:
        # Never chain: the exception text can include key material.
        raise GitHubAppError(f"could not sign App JWT ({type(exc).__name__})") from None


def _app_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {app_jwt()}",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def remember_installation(repo: str, installation_id: Any) -> None:
    """Cache the installation id carried by an App webhook delivery."""
    try:
        inst = int(installation_id)
    except (TypeError, ValueError):
        return
    if inst <= 0 or not repo:
        return
    try:
        store.rset(_INSTALL_KEY.format(repo=repo.lower()), str(inst), ex=_INSTALL_TTL_S)
    except Exception as exc:
        log.warning("github_app: could not cache installation for %s: %s", repo, exc)


def forget_installation(repo: str) -> None:
    try:
        store.rdelete(_INSTALL_KEY.format(repo=repo.lower()))
    except Exception as exc:
        log.warning("github_app: could not drop installation for %s: %s", repo, exc)


def cached_installation(repo: str) -> int | None:
    raw = store.rget(_INSTALL_KEY.format(repo=repo.lower()))
    try:
        return int(raw) if raw else None
    except ValueError:
        return None


async def installation_id_for(repo: str, client: httpx.AsyncClient | None = None) -> int | None:
    """Installation id for ``owner/name``: cache first, then ``GET /repos/{repo}/installation``."""
    cached = await asyncio.to_thread(cached_installation, repo)
    if cached:
        return cached
    own = client is None
    client = client or gh_http.client(timeout=15.0)
    try:
        resp = await client.get(f"{GITHUB_API}/repos/{repo}/installation", headers=_app_headers())
        if resp.status_code == 404:
            return None  # App not installed on this repo
        if resp.status_code != 200:
            raise GitHubAppError(f"installation lookup HTTP {resp.status_code}")
        try:
            payload = resp.json()
        except Exception:
            raise GitHubAppError("installation lookup returned invalid JSON") from None
        inst = payload.get("id") if isinstance(payload, dict) else None
        await asyncio.to_thread(remember_installation, repo, inst)
        return int(inst) if inst and not isinstance(inst, bool) else None
    finally:
        if own and hasattr(client, "aclose"):
            await client.aclose()


def _cached_token(installation_id: int) -> str | None:
    with _token_lock:
        item = _token_cache.get(installation_id)
        if item and item[1] - _TOKEN_SKEW_S > time.time():
            return item[0]
        _token_cache.pop(installation_id, None)
        return None


def _parse_expiry(stamp: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return time.time() + 50 * 60  # GitHub issues 60-minute tokens


def evict_installation_token(installation_id: int | None = None) -> int:
    """Evict cached token(s) from process memory.

    When ``installation_id`` is ``None``, clears all cached installation tokens.
    Returns the number of evicted entries.
    """
    if installation_id is None:
        with _token_lock:
            count = len(_token_cache)
            _token_cache.clear()
            return count
    if isinstance(installation_id, bool):
        return 0
    try:
        inst = int(installation_id)
    except (TypeError, ValueError):
        return 0
    with _token_lock:
        return 1 if _token_cache.pop(inst, None) is not None else 0


def _check_installation_access(installation_id: int, tenant_id: str | None = None) -> None:
    """Enforce installation status, tenant revocation, and tenant ownership (fail-closed)."""
    rec = tenancy.get_installation(installation_id)
    if rec is not None:
        if rec.status != "active":
            evict_installation_token(installation_id)
            raise _TokenDeniedError(f"installation {installation_id} is {rec.status}")
        if tenancy.is_tenant_revoked(rec.tenant_id):
            evict_installation_token(installation_id)
            raise _TokenDeniedError(f"tenant {rec.tenant_id} is revoked")
        if tenant_id is not None:
            expected = tenancy.sanitize_tenant_id(tenant_id)
            if expected != tenancy.DEFAULT_TENANT and rec.tenant_id != expected:
                raise _TokenDeniedError(
                    f"installation {installation_id} belongs to {rec.tenant_id}, not {expected}"
                )
    elif tenant_id is not None:
        expected = tenancy.sanitize_tenant_id(tenant_id)
        if expected != tenancy.DEFAULT_TENANT:
            raise _TokenDeniedError(f"installation {installation_id} is not bound to tenant {expected}")


def _check_repo_mapping_access(repo: str, tenant_id: str | None = None) -> None:
    """Check stored repo-to-tenant mappings when no live installation id was cached."""
    if tenant_id is not None:
        expected = tenancy.sanitize_tenant_id(tenant_id)
        if tenancy.is_tenant_revoked(expected):
            raise _TokenDeniedError(f"tenant {expected} is revoked")
    repo_low = str(repo or "").strip().lower()
    if not repo_low:
        return
    mapping = store.rget_json(f"ghrepo-tenant:{repo_low}")
    if not isinstance(mapping, dict):
        return
    if mapping.get("orphaned"):
        raise _TokenDeniedError(f"repository {repo_low} is orphaned/revoked")
    raw_iid = mapping.get("installation_id")
    if raw_iid is not None and not isinstance(raw_iid, bool):
        try:
            iid = int(raw_iid)
        except (TypeError, ValueError):
            iid = 0
        if iid > 0:
            _check_installation_access(iid, tenant_id=tenant_id)
            return
    if tenant_id is not None:
        expected = tenancy.sanitize_tenant_id(tenant_id)
        m_tid = str(mapping.get("tenant_id") or "")
        if expected != tenancy.DEFAULT_TENANT and m_tid != expected:
            raise _TokenDeniedError(f"repository {repo_low} does not belong to tenant {expected}")


async def installation_token(installation_id: int, client: httpx.AsyncClient | None = None) -> str:
    try:
        rec = await asyncio.to_thread(tenancy.get_installation, installation_id)
        if rec is not None and (
            rec.status != "active" or await asyncio.to_thread(tenancy.is_tenant_revoked, rec.tenant_id)
        ):
            evict_installation_token(installation_id)
            raise _TokenDeniedError(f"installation {installation_id} is not active or tenant is revoked")
    except _TokenDeniedError:
        raise
    except Exception as exc:
        # Fail closed when installation policy cannot be read (distinct from rec is None / unbound).
        evict_installation_token(installation_id)
        raise _TokenDeniedError(
            f"installation {installation_id} policy check failed ({type(exc).__name__})"
        ) from exc
    cached = _cached_token(installation_id)
    if cached:
        return cached
    own = client is None
    client = client or gh_http.client(timeout=15.0)
    try:
        resp = await client.post(
            f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
            headers=_app_headers(),
        )
        if resp.status_code not in (200, 201):
            raise GitHubAppError(f"installation token HTTP {resp.status_code}")
        try:
            data = resp.json()
        except Exception:
            raise GitHubAppError("installation token response was not valid JSON") from None
        token = data.get("token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token:
            raise GitHubAppError("installation token missing from response")
        with _token_lock:
            _token_cache[installation_id] = (token, _parse_expiry(data.get("expires_at")))
        return token
    finally:
        if own:
            await client.aclose()


async def token_for_repo(repo: str, *, tenant_id: str | None = None) -> tuple[str, str]:
    """``(token, kind)`` for API calls against ``repo``; kind is ``app``/``pat``/``none``.

    App mode falls back to the PAT when the App is not installed on the repo or
    GitHub refuses a token, so enabling the App never breaks existing single-tenant
    setups. When an installation record exists and is suspended/deleted, its tenant
    is revoked, the repo is orphaned, or a caller-supplied ``tenant_id`` does not
    own the installation, this fails closed (never falls back to global PAT).
    """
    strict_tenant = (
        tenant_id is not None and tenancy.sanitize_tenant_id(tenant_id) != tenancy.DEFAULT_TENANT
    )
    if tenant_id is not None:
        try:
            if await asyncio.to_thread(tenancy.is_tenant_revoked, tenant_id):
                log.warning("github_app: tenant %s is revoked; failing closed for %s", tenant_id, repo)
                return "", "none"
        except Exception as exc:
            if strict_tenant:
                log.warning("github_app: tenant check failed (%s) for %s; failing closed", type(exc).__name__, repo)
                return "", "none"

    if app_configured() and repo:
        try:
            await asyncio.to_thread(_check_repo_mapping_access, repo, tenant_id)
            inst = await installation_id_for(repo)
            if inst:
                await asyncio.to_thread(_check_installation_access, inst, tenant_id)
                return await installation_token(inst), "app"
            if strict_tenant:
                log.warning("github_app: no active installation for %s (tenant=%s); failing closed", repo, tenant_id)
                return "", "none"
            log.info("github_app: not installed on %s; using PAT fallback", repo)
        except _TokenDeniedError as exc:
            log.warning("github_app: access denied for %s (%s); failing closed", repo, exc)
            return "", "none"
        except GitHubAppError as exc:
            if strict_tenant:
                log.warning("github_app: %s for %s (tenant=%s); failing closed", exc, repo, tenant_id)
                return "", "none"
            log.warning("github_app: %s for %s; using PAT fallback", exc, repo)
        except Exception as exc:  # network errors, or the installation cache (Redis) failing
            if strict_tenant:
                log.warning("github_app: %s for %s (tenant=%s); failing closed", type(exc).__name__, repo, tenant_id)
                return "", "none"
            log.warning("github_app: %s for %s; using PAT fallback", type(exc).__name__, repo)
    elif repo:
        try:
            await asyncio.to_thread(_check_repo_mapping_access, repo, tenant_id)
        except _TokenDeniedError as exc:
            log.warning("github_app: access denied for %s (%s); failing closed", repo, exc)
            return "", "none"
        except Exception:
            if strict_tenant:
                return "", "none"
    if strict_tenant:
        return "", "none"
    pat = pat_token()
    return (pat, "pat") if pat else ("", "none")


def clear_token_cache() -> None:
    global _discovered_slug, _discovered_public
    with _token_lock:
        _token_cache.clear()
        _discovered_slug = ""
        _discovered_public = False


# ---------------------------------------------------------------------------
# Health: is the App set up the way the agent needs it?
# ---------------------------------------------------------------------------

# Mirrors src-tauri/src/github_app.rs (build_manifest / APP_EVENTS).
REQUIRED_PERMISSIONS: dict[str, str] = {
    "metadata": "read",
    "contents": "read",
    "pull_requests": "write",
    "issues": "write",
    "checks": "write",
    "statuses": "write",
}
REQUIRED_EVENTS: tuple[str, ...] = (
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "pull_request_review_thread",
    "issue_comment",
    "check_suite",
    "check_run",
    "status",
    "push",
)
_PERM_RANK = {"read": 1, "write": 2, "admin": 3}


def public_https_url(url: str) -> str:
    """Normalised ``https://host[/path]`` that GitHub can reach, or ``ValueError``."""
    import ipaddress
    from urllib.parse import urlsplit

    raw = (url or "").strip().rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("the webhook base URL must be https://")
    if parts.username or parts.password or parts.query or parts.fragment or any(c.isspace() for c in raw):
        raise ValueError("the webhook base URL must not contain credentials, a query, a fragment or spaces")
    host = parts.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("GitHub cannot deliver webhooks to localhost")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return raw
    if not ip.is_global:
        raise ValueError("GitHub cannot deliver webhooks to a private address")
    return raw


def _permission_gaps(granted: dict[str, Any]) -> list[str]:
    gaps = []
    for name, need in REQUIRED_PERMISSIONS.items():
        have = str((granted or {}).get(name) or "")
        if _PERM_RANK.get(have, 0) < _PERM_RANK[need]:
            gaps.append(f"permission {name}: needs {need}, has {have or 'none'}")
    return gaps


def _check_app_info(data: dict[str, Any], out: dict[str, Any], problems: list[str]) -> None:
    global _discovered_public
    slug = data.get("slug")
    if isinstance(slug, str) and slug.strip():
        remember_app_slug(slug)
    out.update(slug=slug, name=data.get("name"), html_url=data.get("html_url"))
    if isinstance(data.get("public"), bool):
        with _token_lock:
            _discovered_public = bool(data["public"])
        out["public"] = bool(data["public"])
    out["install_url"] = install_url()
    problems.extend(_permission_gaps(data.get("permissions") or {}))
    events = set(data.get("events") or [])
    missing = [e for e in REQUIRED_EVENTS if e not in events]
    if missing:
        problems.append("not subscribed to events: " + ", ".join(missing))


def _check_hook(resp: Any, out: dict[str, Any], problems: list[str]) -> None:
    if resp.status_code != 200:
        problems.append(f"could not read the App webhook config (HTTP {resp.status_code})")
        return
    hook_url = str((resp.json() or {}).get("url") or "")
    out["webhook_url"] = hook_url
    if not hook_url or "example.com" in hook_url:
        problems.append("the App's webhook URL is a placeholder; use 'Fix webhook URL'")
    if not (os.getenv("GITHUB_APP_WEBHOOK_SECRET") or "").strip():
        problems.append("GITHUB_APP_WEBHOOK_SECRET is not set on the backend, so deliveries cannot be verified")


def _check_installations(resp: Any, out: dict[str, Any], problems: list[str]) -> None:
    if resp.status_code != 200:
        problems.append(f"could not list installations (HTTP {resp.status_code})")
        return
    installs = [
        {
            "id": i.get("id"),
            "account": (i.get("account") or {}).get("login"),
            "repository_selection": i.get("repository_selection"),
            "suspended": bool(i.get("suspended_at")),
        }
        for i in (resp.json() or [])
        if isinstance(i, dict)
    ]
    out["installations"] = installs
    if not installs:
        problems.append("the App is not installed on any account or repository yet")
    if any(i["suspended"] for i in installs):
        problems.append("an installation is suspended")


async def health(client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Live check of the App: auth, permissions, events, webhook URL, installations.

    Never raises; ``problems`` lists everything the user should fix and ``ok``
    is true only when that list is empty.
    """
    if not app_configured():
        return {
            "configured": False, "ok": False,
            "problems": ["GitHub App credentials are not set on the backend"],
            "mode": app_mode(), "public": is_public(),
            "hosted_slug": hosted_slug() or None,
            "install_url": install_url() if is_hosted() else None,
        }
    own = client is None
    client = client or gh_http.client(timeout=15.0)
    out: dict[str, Any] = {
        "configured": True, "ok": False, "problems": [],
        "mode": app_mode(), "public": is_public(),
        "hosted_slug": hosted_slug() or None, "install_url": install_url(),
    }
    problems: list[str] = out["problems"]
    try:
        headers = _app_headers()
        resp = await client.get(f"{GITHUB_API}/app", headers=headers)
        if resp.status_code != 200:
            problems.append(f"GitHub rejected the App credentials (HTTP {resp.status_code})")
            return out
        _check_app_info(resp.json() or {}, out, problems)
        _check_hook(await client.get(f"{GITHUB_API}/app/hook/config", headers=headers), out, problems)
        _check_installations(
            await client.get(f"{GITHUB_API}/app/installations", headers=headers, params={"per_page": 100}),
            out,
            problems,
        )
    except GitHubAppError as exc:
        problems.append(str(exc))
    except Exception as exc:
        problems.append(f"GitHub API unreachable ({type(exc).__name__})")
    finally:
        if own:
            await client.aclose()
    out["install_url"] = install_url()
    out["public"] = is_public()
    out["ok"] = not problems
    return out


async def set_webhook_url(base_url: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Point the App's webhook at ``<base_url>/webhooks/github`` (JSON, secret kept in sync)."""
    base = public_https_url(base_url)
    url = f"{base}/webhooks/github"
    body: dict[str, Any] = {"url": url, "content_type": "json", "insecure_ssl": "0"}
    secret = (os.getenv("GITHUB_APP_WEBHOOK_SECRET") or "").strip()
    if secret:
        body["secret"] = secret
    own = client is None
    client = client or gh_http.client(timeout=15.0)
    try:
        resp = await client.patch(f"{GITHUB_API}/app/hook/config", headers=_app_headers(), json=body)
        if resp.status_code != 200:
            raise GitHubAppError(f"GitHub refused the webhook update (HTTP {resp.status_code})")
        return {"url": url, "secret_synced": bool(secret)}
    finally:
        if own:
            await client.aclose()


# ---------------------------------------------------------------------------
# Repository discovery (web dashboard: "set the agent up for more repos")
# ---------------------------------------------------------------------------

_MAX_INSTALLATIONS = 100
_MAX_REPO_PAGES = 10  # 1000 repos per installation is plenty for a personal App


def install_url() -> str | None:
    """Where a user picks more repositories for the App (``None`` until the slug is known).

    In hosted mode the shared App's slug wins: installs must go to the public
    App every org shares, never to a BYO App slug that may also be configured.
    """
    slug = hosted_slug() if is_hosted() else ""
    slug = slug or app_slug()
    return f"https://github.com/apps/{slug}/installations/new" if slug else None


def _repo_summary(repo: dict[str, Any], installation: dict[str, Any]) -> dict[str, Any]:
    return {
        "full_name": repo.get("full_name"),
        "private": bool(repo.get("private")),
        "archived": bool(repo.get("archived")),
        "default_branch": repo.get("default_branch"),
        "html_url": repo.get("html_url"),
        "installation_id": installation.get("id"),
        "account": (installation.get("account") or {}).get("login"),
    }


async def list_repositories(
    client: httpx.AsyncClient | None = None,
    *,
    allowed_installation_ids: set[int] | None = None,
) -> dict[str, Any]:
    """Every repository the App can access, across all (or allowed) installations.

    When ``allowed_installation_ids`` is provided, only installations whose numeric
    id is in that set are queried (preventing cross-tenant repository discovery).
    Never raises; per-installation failures are reported in ``problems`` so one
    suspended installation does not hide the rest.
    """
    if not app_configured():
        return {"configured": False, "install_url": None, "repositories": [], "problems": [
            "GitHub App credentials are not set on the backend"]}
    allowed_ids: set[int] | None = None
    if allowed_installation_ids is not None:
        allowed_ids = set()
        for raw_id in allowed_installation_ids:
            if isinstance(raw_id, bool):
                continue
            try:
                iid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if iid > 0:
                allowed_ids.add(iid)
        if not allowed_ids:
            return {"configured": True, "install_url": install_url(), "repositories": [], "problems": []}
    own = client is None
    client = client or gh_http.client(timeout=15.0)
    repos: list[dict[str, Any]] = []
    problems: list[str] = []
    try:
        headers = _app_headers()
        if not app_slug():
            info = await client.get(f"{GITHUB_API}/app", headers=headers)
            if info.status_code == 200:
                remember_app_slug((info.json() or {}).get("slug"))
        installs: list[dict[str, Any]] = []
        seen_iids: set[int] = set()
        max_inst_pages = 20
        for inst_page in range(1, max_inst_pages + 1):
            inst_url = (
                f"{GITHUB_API}/app/installations?per_page={_MAX_INSTALLATIONS}"
                if inst_page == 1
                else f"{GITHUB_API}/app/installations?per_page={_MAX_INSTALLATIONS}&page={inst_page}"
            )
            resp = await client.get(inst_url, headers=headers)
            if resp.status_code != 200:
                if inst_page == 1:
                    problems.append(f"could not list installations (HTTP {resp.status_code})")
                break
            batch = [i for i in (resp.json() or []) if isinstance(i, dict)]
            for inst in batch:
                raw_iid = inst.get("id")
                if isinstance(raw_iid, bool):
                    continue
                try:
                    iid = int(raw_iid)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                if iid in seen_iids:
                    continue
                seen_iids.add(iid)
                if allowed_ids is None or iid in allowed_ids:
                    installs.append(inst)
            if allowed_ids is not None and allowed_ids.issubset(seen_iids):
                break
            if len(batch) < _MAX_INSTALLATIONS:
                break
        if allowed_ids is not None:
            missing_ids = sorted(allowed_ids - seen_iids)
            for iid in missing_ids:
                r_one = await client.get(f"{GITHUB_API}/app/installations/{iid}", headers=headers)
                if r_one.status_code == 200:
                    one_obj = r_one.json()
                    if isinstance(one_obj, dict):
                        installs.append(one_obj)
                        seen_iids.add(iid)
        for inst in installs:
            login = (inst.get("account") or {}).get("login") or inst.get("id")
            if inst.get("suspended_at"):
                problems.append(f"installation on {login} is suspended")
                continue
            try:
                token = await installation_token(int(inst["id"]), client)
            except (GitHubAppError, KeyError, TypeError, ValueError) as exc:
                problems.append(f"installation on {login}: {exc}")
                continue
            inst_headers = {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            }
            for page in range(1, _MAX_REPO_PAGES + 1):
                r = await client.get(
                    f"{GITHUB_API}/installation/repositories?per_page=100&page={page}", headers=inst_headers
                )
                if r.status_code != 200:
                    problems.append(f"installation on {login}: listing repositories failed (HTTP {r.status_code})")
                    break
                batch = [x for x in ((r.json() or {}).get("repositories") or []) if isinstance(x, dict)]
                for repo in batch:
                    summary = _repo_summary(repo, inst)
                    if summary["full_name"]:
                        repos.append(summary)
                        await asyncio.to_thread(remember_installation, str(summary["full_name"]), inst.get("id"))
                if len(batch) < 100:
                    break
    except GitHubAppError as exc:
        problems.append(str(exc))
    except Exception as exc:
        problems.append(f"GitHub API unreachable ({type(exc).__name__})")
    finally:
        if own:
            await client.aclose()
    repos.sort(key=lambda r: str(r["full_name"]).lower())
    return {"configured": True, "install_url": install_url(), "repositories": repos, "problems": problems}


async def list_repositories_for_installations(
    allowed_installation_ids: set[int] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """List repositories restricted to ``allowed_installation_ids`` (tenant-scoped discovery)."""
    return await list_repositories(client=client, allowed_installation_ids=allowed_installation_ids)
