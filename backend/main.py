"""PR-Agent cloud backend — always-on event brain.

Deploy: `fastapi deploy` (exposes module-level `app`), or locally:
    uvicorn main:app --reload --port 8000

Responsibilities:
  * Receive GitHub webhooks, verify HMAC, debounce, match agent configs.
  * Queue runs and dispatch them in the background via sandboxes/router.py.
  * Serve agent CRUD, run history, SSE event stream, quota, health.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import BackgroundTasks, Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

# Load local .env files before importing store: store snapshots the Redis env
# vars at import time. Real process env always wins over file values, and
# backend/.env (written by the desktop Integrations tab) wins over repo-root
# .env because it is loaded first.
try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - dependency is declared in requirements
    load_dotenv = None  # type: ignore[assignment]

if load_dotenv is not None:
    _BACKEND_DIR = Path(__file__).resolve().parent
    for _env_path in (_BACKEND_DIR / ".env", _BACKEND_DIR.parent / ".env"):
        if _env_path.is_file():
            load_dotenv(_env_path, override=False, interpolate=False)

try:
    # Works when cwd=backend (`uvicorn main:app`) or with PYTHONPATH=backend.
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import store as store  # type: ignore[no-redef]

try:
    import decision_flow  # calibrated decision layer (idempotent triage + escalation)
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import decision_flow as decision_flow  # type: ignore[no-redef]

try:
    import autofix as autofix_mod  # AI coding agent fixes (preview / stacked PR / push)
    import chat as chat_mod  # @pr-agent PR thread commands & Q&A
    import datamodel as dm
    import doctor  # config self-check (Redis, durable worker wiring)
    import durable  # Pi Durable worker bridge (crash-safe run delivery)
    import events  # GitHub event router (non-review events, activity log)
    import github_app
    import memory as memory_mod  # repo-specific memory & dismissal learning
    import merge as merge_mod  # merge-readiness scorer, publisher & PR inbox
    import review as review_mod  # structured multi-pass review engine
    import runtime_settings  # provider/model/keys saved from the desktop app (cloud, Redis-backed)
    import tenancy  # multi-tenancy: tenant/role context, RBAC matrix, audit log
    import wiki as wiki_mod  # opt-in per-repo Repo Wiki indexing & Q&A
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import autofix as autofix_mod  # type: ignore[no-redef]
    from backend import chat as chat_mod  # type: ignore[no-redef]
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import doctor as doctor  # type: ignore[no-redef]
    from backend import durable as durable  # type: ignore[no-redef]
    from backend import events as events  # type: ignore[no-redef]
    from backend import github_app as github_app  # type: ignore[no-redef]
    from backend import memory as memory_mod  # type: ignore[no-redef]
    from backend import merge as merge_mod  # type: ignore[no-redef]
    from backend import review as review_mod  # type: ignore[no-redef]
    from backend import runtime_settings as runtime_settings  # type: ignore[no-redef]
    from backend import tenancy as tenancy  # type: ignore[no-redef]
    from backend import wiki as wiki_mod  # type: ignore[no-redef]
try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]

try:
    from sandboxes.providers_review import (
        LLM_PROVIDERS,
        ReviewOnlyProvider,
        _sanitize_error_snippet,
        adapt_llm_payload,
        llm_chat_request,
        llm_key_for,
        normalize_openrouter_model,
        resolve_llm_provider,
    )
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend.sandboxes.providers_review import (  # type: ignore[no-redef]
        LLM_PROVIDERS,
        ReviewOnlyProvider,
        _sanitize_error_snippet,
        adapt_llm_payload,
        llm_chat_request,
        llm_key_for,
        normalize_openrouter_model,
        resolve_llm_provider,
    )

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("pr-agent.backend")

# ---------------------------------------------------------------------------
# Config (env)
# ---------------------------------------------------------------------------

GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")

# --- Deployment hardening (1-click config) ---
# Comma-separated CORS allowlist, e.g. ALLOWED_ORIGINS=https://app.example.com,tauri://localhost
# Empty/unset = [] (no cross-origin access; production-safe default).
def _allowed_origins() -> list[str]:
    raw = os.getenv("ALLOWED_ORIGINS", "").strip()
    if not raw:
        return []
    if raw == "*":
        return ["*"]  # explicit opt-in only
    return [p.strip() for p in raw.split(",") if p.strip()]


ALLOWED_ORIGINS = _allowed_origins()

# Optional bearer token protecting mutating + config-test endpoints.
# Empty/unset = no auth (local dev). Set in production: BACKEND_API_TOKEN=<random>.
BACKEND_API_TOKEN = os.getenv("BACKEND_API_TOKEN", "").strip()


def _get_api_token() -> str:
    """Lazy read so tests / deploys can set BACKEND_API_TOKEN after import."""
    return os.getenv("BACKEND_API_TOKEN", "").strip() or BACKEND_API_TOKEN


def _constant_time_equal(left: str, right: str) -> bool:
    """Compare credentials without raising on non-ASCII input."""
    try:
        return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
    except (AttributeError, UnicodeEncodeError, TypeError):
        return False


def _review_operator_ok(request: Request, repo: str) -> bool:
    token = os.getenv("BACKEND_REVIEW_TOKEN", "").strip()
    scope = os.getenv("BACKEND_REVIEW_REPO", "").strip().lower()
    auth = (request.headers.get("Authorization") or "").strip()
    return bool(token and scope == repo.lower() and _constant_time_equal(auth, f"Bearer {token}"))


def _auth_ok(request: Request, *, allow_query_token: bool = False) -> bool:
    token = _get_api_token()
    if not token:
        return True
    auth = (request.headers.get("Authorization") or "").strip()
    if auth and _constant_time_equal(auth, f"Bearer {token}"):
        return True
    # EventSource cannot set headers, so only the SSE endpoint opts into a
    # short-lived, single-use ?ticket= (never the long-lived API token), which
    # keeps credentials out of URLs and proxy logs.
    if not allow_query_token:
        return False
    return _consume_stream_ticket(request.query_params.get("ticket", ""))


_STREAM_TICKET_TTL_S = 60
_STREAM_TICKET_RE = re.compile(r"^[0-9a-f]{32,128}$")
_MAX_WEBHOOK_BODY_BYTES = 5 * 1024 * 1024


def _stream_ticket_key(ticket: str) -> str:
    return f"streamticket:{ticket}"


def _consume_stream_ticket(ticket: str) -> bool:
    if not ticket or not _STREAM_TICKET_RE.fullmatch(ticket):
        return False
    # Atomic single-use consume in Redis / shared store (multi-worker safe).
    return store.rdelete(_stream_ticket_key(ticket)) > 0


def _consume_stream_ticket_with_ctx(ticket: str) -> tuple[bool, tenancy.TenantContext | None]:
    if not ticket or not _STREAM_TICKET_RE.fullmatch(ticket):
        return False, None
    key = _stream_ticket_key(ticket)
    raw = store.rget(key)
    if store.rdelete(key) <= 0:
        return False, None
    # Single-record ticket: must carry valid JSON tenant context (including explicit legacy scope).
    if not isinstance(raw, str) or not raw.startswith("{"):
        return False, None
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("tenant_id"):
            return False, None
        return True, tenancy.TenantContext(
            tenant_id=str(data["tenant_id"]),
            role=str(data.get("role") or "viewer"),
            user_id=str(data.get("user_id") or ""),
            legacy=bool(data.get("legacy", False)),
        )
    except Exception:
        return False, None


def _auth_ok_with_stream_ctx(request: Request, *, allow_query_token: bool = False) -> tuple[bool, tenancy.TenantContext | None]:
    token = _get_api_token()
    if not token:
        return True, None
    auth = (request.headers.get("Authorization") or "").strip()
    if auth and _constant_time_equal(auth, f"Bearer {token}"):
        return True, None
    if not allow_query_token:
        return False, None
    return _consume_stream_ticket_with_ctx(request.query_params.get("ticket", ""))


def _require_auth(request: Request) -> None:
    if not _auth_ok(request):
        raise HTTPException(status_code=401, detail="invalid or missing API token")


def _get_webhook_secret() -> str:
    return os.getenv("GITHUB_WEBHOOK_SECRET", "") or GITHUB_WEBHOOK_SECRET


def _get_llm_provider() -> str:
    return resolve_llm_provider(os.getenv("LLM_PROVIDER"))


def _get_llm_model() -> str:
    provider = _get_llm_provider()
    configured = (os.getenv("LLM_MODEL", "") or "").strip()
    # A blank value, or a stale OpenRouter route after switching providers, should
    # fall back to the selected provider's default instead of sending an
    # OpenRouter model id to Command Code / OpenCode Go.
    if not configured or (provider != "openrouter" and configured.startswith("openrouter/")):
        return LLM_PROVIDERS[provider]["default_model"]
    if provider == "openrouter":
        return normalize_openrouter_model(configured)
    return configured


def _get_quota_limit() -> int:
    try:
        return int(os.getenv("QUOTA_LIMIT", "") or QUOTA_LIMIT)
    except ValueError:
        return 18_000

# 5h of vCPU-seconds per provider per month.
QUOTA_LIMIT = 18_000

DEBOUNCE_TTL_S = 45

# Only these PR actions may trigger runs. Anything else is acked+skipped.
VALID_PR_ACTIONS = {"opened", "reopened", "synchronize", "ready_for_review", "labeled"}

# GitHub repository names are `owner/name`; validate before using them in
# downstream API URLs or sandbox shell commands.
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")

# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class PathInstruction(BaseModel):
    path: str = Field(min_length=1, max_length=200, description="Glob, e.g. src/**/*.ts")
    instructions: str = Field(min_length=1, max_length=2000)


_TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")


def _valid_agent_id(value: str) -> bool:
    return bool(_AGENT_ID_RE.fullmatch(value)) and value not in (".", "..")

# Agent settings added for the review engine, repo memory and merge readiness.
# Agents stored before they existed read back with these defaults.
AGENT_V2_DEFAULTS: dict[str, Any] = {
    "schema_version": 2,
    "enabled": True,
    "tenant_id": "default",
    "profile": "chill",
    "memory_enabled": True,
    "merge_gate": "advisory",
    "score_threshold": 85,
    "path_instructions": [],
    "tools": [],
    "chat_enabled": True,
    "autofix": "suggest",
    "agent_kind": "code",
    "design": dm.DesignSettings().model_dump(),
    "impeccable": dm.ImpeccableSettings().model_dump(),
}


class AgentConfig(BaseModel):
    enabled: bool = True
    id: str = Field(default="", description="Unique id; auto-generated if empty")
    name: str = Field(default="Untitled agent")
    system_prompt: str = Field(default="")
    target_repos: list[str] = Field(default_factory=list)
    trigger: Literal["on_commit", "on_label", "manual"] = "on_commit"
    trigger_label: str | None = None
    runtime_mode: Literal["review_only", "interactive", "ephemeral"] = "review_only"
    # --- v2: review engine / memory / merge readiness ---
    schema_version: int = 2
    tenant_id: str = Field(default="default", description="Owning tenant (Clerk org id); stamped from tenant headers on create")
    profile: Literal["chill", "assertive"] = Field(
        default="chill", description="chill = fewer, higher-confidence comments")
    memory_enabled: bool = Field(default=True, description="Use and grow repo-specific memory")
    merge_gate: Literal["off", "advisory", "required"] = Field(
        default="advisory", description="advisory = neutral check; required = fails below threshold")
    score_threshold: int = Field(default=85, ge=0, le=100)
    path_instructions: list[PathInstruction] = Field(default_factory=list, max_length=50)
    tools: list[str] = Field(default_factory=list, max_length=20, description="Linters/scanners to run")
    chat_enabled: bool = True
    autofix: Literal["off", "suggest", "stacked", "push"] = Field(
        default="suggest", description="suggest = suggestion blocks only; stacked = fix PR; push = commit to the PR branch")
    # --- design add-on: frontend UI / theme / design review ---
    agent_kind: Literal["code", "design", "impeccable"] = Field(
        default="code",
        description="design = UI/theme add-on with screenshots; impeccable = deterministic Impeccable UI-quality scan. Both post separate non-blocking reviews")
    design: dm.DesignSettings = Field(default_factory=dm.DesignSettings)
    impeccable: dm.ImpeccableSettings = Field(default_factory=dm.ImpeccableSettings)

    @model_validator(mode="after")
    def _valid_id(self):
        if self.id and not _valid_agent_id(self.id):
            raise ValueError("agent id must match ^[A-Za-z0-9_.-]{1,80}$ and cannot contain '..'")
        return self

    @model_validator(mode="after")
    def _require_trigger_label(self):
        if self.trigger == "on_label" and not (self.trigger_label or "").strip():
            raise ValueError("trigger_label is required when trigger is on_label")
        return self

    @model_validator(mode="after")
    def _valid_target_repos(self):
        for target in self.target_repos:
            value = str(target or "").strip()
            if value == "*":
                continue
            if not _REPO_RE.fullmatch(value):
                raise ValueError("target_repos entries must be 'owner/name' or '*'")
            owner, name = value.split("/", 1)
            if owner in (".", "..") or name in (".", ".."):
                raise ValueError("target_repos entries must be 'owner/name' or '*'")
        return self

    @model_validator(mode="after")
    def _valid_tools(self):
        bad = [t for t in self.tools if not _TOOL_RE.fullmatch(t)]
        if bad:
            raise ValueError("tools must be lowercase names (a-z, 0-9, '-', '_')")
        return self


def _agent_v2(cfg: dict[str, Any]) -> dict[str, Any]:
    """Fill v2 settings missing from agents stored by older versions."""
    out = dict(cfg)
    for key, default in AGENT_V2_DEFAULTS.items():
        if key not in out:
            out[key] = copy.deepcopy(default)
    return out


class PRContext(BaseModel):
    repo: str
    pr_number: int
    sha: str
    action: str
    label: str | None = None
    title: str = ""
    head_ref: str = ""
    base_ref: str = ""
    base_sha: str = ""
    body: str = ""
    draft: bool = False
    force_full: bool = False
    test_command: str = ""


def _repo_test_command(repo: str) -> str:
    """First test command from the server-side repo profile, or ``""``.

    Server-derived only (never webhook input): sandbox providers interpolate
    this into a shell command, so a profile entry containing newlines/control
    characters, or longer than 500 chars, is rejected wholesale. Never raises.
    """
    result = ""
    try:
        profile = memory_mod.get_repo_profile(repo)
        if isinstance(profile, dict):
            commands = profile.get("test_commands")
            if isinstance(commands, (list, tuple)):
                for entry in commands:
                    value = str(entry or "").strip()
                    if not value:
                        continue
                    if len(value) <= 500 and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                        result = value
                    break
    except Exception:
        result = ""
    return result


class ApproveBody(BaseModel):
    approved_by: str | None = None


# ---------------------------------------------------------------------------
# App (lifespan cleanly cancels background tasks on shutdown)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _lifespan(application: FastAPI):
    tasks: list[asyncio.Task[None]] = []
    if not _lightweight_only():
        # Import the router once up front: concurrent first-time imports from
        # worker threads can hit Python's import-lock deadlock detection.
        try:
            try:
                import sandboxes.router  # noqa: F401  (cwd=backend)
            except ImportError:
                import backend.sandboxes.router  # type: ignore[no-redef]  # noqa: F401
        except Exception as exc:
            log.warning("router preload failed: %s", exc)
        await asyncio.to_thread(runtime_settings.refresh, True)
        await asyncio.to_thread(doctor.log_startup)  # surface silent misconfiguration in the logs at boot
        _reap_stale_queued_runs()
        try:  # restore open-evaluation markers lost to a crash (or predating the index)
            await asyncio.to_thread(store.eval_reindex)
        except Exception as exc:
            log.warning("evaluation reindex failed: %s", exc)
        reap_task = asyncio.create_task(_reap_loop())
        application.state.reap_task = reap_task
        tasks.append(reap_task)
    tasks.append(asyncio.create_task(runtime_settings.refresh_periodically()))
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="PR-Agent Cloud Backend", version="0.2.0", lifespan=_lifespan)


def _lightweight_only() -> bool:
    return os.getenv("PR_AGENT_LIGHTWEIGHT_ONLY", "").strip() == "1"


@app.middleware("http")
async def limit_lightweight_runtime(request: Request, call_next):
    if _lightweight_only() and (request.method not in {"GET", "HEAD"} or request.url.path not in {"/", "/health"}):
        return JSONResponse({"detail": "Review operations run on the Dokploy backend."}, status_code=503)
    return await call_next(request)


def _tenant_ctx(request: Request) -> tenancy.TenantContext:
    return tenancy.context_from_headers(request.headers)


def _tenant_restricted(ctx: tenancy.TenantContext) -> bool:
    return not ctx.legacy and ctx.tenant_id != "default"


def _visible_agents_sync(ctx: tenancy.TenantContext) -> list[dict[str, Any]]:
    keys = store.rkeys(_AGENT_KEY_PATTERN)
    configs = [c for c in store.rget_json_many(keys) if isinstance(c, dict)]
    return tenancy.visible_agents(ctx, [_agent_v2(c) for c in configs])


def _request_visible_agents(request: Request, ctx: tenancy.TenantContext) -> list[dict[str, Any]]:
    """Return visible agents, reusing the snapshot the tenancy middleware already loaded."""
    cached = getattr(request.state, "tenant_agents", None)
    if cached is not None:
        return cached
    agents = _visible_agents_sync(ctx)
    request.state.tenant_agents = agents
    return agents


def _cached_visible_agents(
    ctx: tenancy.TenantContext, cache: dict[str, Any] | None
) -> list[dict[str, Any]]:
    if cache is None:
        return _visible_agents_sync(ctx)
    agents = cache.get("agents")
    if agents is None:
        agents = _visible_agents_sync(ctx)
        cache["agents"] = agents
    return agents


_REPO_PATH_RE = re.compile(r"^/repos/([^/]+)/([^/]+)(?:/|$)")
_ORG_PATH_RE = re.compile(r"^/orgs/([^/]+)(?:/|$)")


def _tenant_path_allowed(
    ctx: tenancy.TenantContext,
    path: str,
    query: Any = None,
    agent_cache: dict[str, Any] | None = None,
) -> bool:
    """Resource-scope check for restricted tenants (sync; run via to_thread).

    Covers every proxied repo/org-scoped route centrally — memory, config,
    wiki, activity, pulls, findings — plus the analytics ``?repo=`` filter:
    a restricted tenant may only touch repositories explicitly enabled on its
    own agents, and org memory only for GitHub orgs that own enabled repos.
    Agent configs are only read for routes that need them, and cached in
    ``agent_cache`` for reuse by the endpoint on the same request.
    """
    if not _tenant_restricted(ctx):
        return True
    path_str = path or ""
    match = _REPO_PATH_RE.match(path_str)
    if match:
        agents = _cached_visible_agents(ctx, agent_cache)
        repo = f"{match.group(1)}/{match.group(2)}"
        return dm.valid_repo(repo) and tenancy.repo_allowed(ctx, repo, agents)
    org_match = _ORG_PATH_RE.match(path_str)
    if org_match:
        agents = _cached_visible_agents(ctx, agent_cache)
        org = org_match.group(1).strip().lower()
        if org == ctx.tenant_id.lower():
            return True
        owners = {r.split("/", 1)[0] for r in tenancy.tenant_repo_union(agents)}
        return org in owners
    if path_str == "/analytics" and query is not None:
        repo_q = str(query.get("repo") or "").strip()
        if repo_q:
            agents = _cached_visible_agents(ctx, agent_cache)
            return dm.valid_repo(repo_q) and tenancy.repo_allowed(ctx, repo_q, agents)
    return True


@app.middleware("http")
async def tenancy_guard(request: Request, call_next):
    """Defense-in-depth multi-tenancy enforcement for dashboard-proxied calls.

    The web Worker authenticates the user (Clerk), enforces the same RBAC
    matrix, and forwards X-PR-Agent-Tenant/-Role/-User with the server-side
    BACKEND_API_TOKEN. Headers are trusted only when that token check passes
    (or no token is configured, i.e. local dev). Requests without tenant
    headers (desktop app, webhooks, tests, internal durable callbacks) keep
    the legacy single-operator behavior untouched.
    """
    ctx = _tenant_ctx(request)
    if ctx.legacy:
        return await call_next(request)
    if _get_api_token() and not _auth_ok(request):
        return await call_next(request)  # endpoint produces the 401; never trust headers here
    if _tenant_restricted(ctx) and not tenancy.can_access(ctx.role, request.method, request.url.path):
        return JSONResponse(
            {"detail": f"role {ctx.role} may not perform this action"},
            status_code=403,
        )
    if _tenant_restricted(ctx):
        agent_cache: dict[str, Any] = {}
        try:
            allowed = await asyncio.to_thread(
                _tenant_path_allowed, ctx, request.url.path, request.query_params, agent_cache
            )
        except Exception as exc:  # a broken store must fail closed for scoped paths
            log.warning("tenancy path-scope check failed (%s)", type(exc).__name__)
            allowed = _REPO_PATH_RE.match(request.url.path) is None and _ORG_PATH_RE.match(request.url.path) is None
        if not allowed:
            return JSONResponse(
                {"detail": "repository or organization is not enabled for your tenant"},
                status_code=403,
            )
        if "agents" in agent_cache:
            request.state.tenant_agents = agent_cache["agents"]
    try:
        bookkeeping = [asyncio.to_thread(tenancy.ensure_tenant, ctx.tenant_id)]
        if ctx.user_id:
            bookkeeping.append(asyncio.to_thread(tenancy.upsert_member, ctx.tenant_id, ctx.user_id, ctx.role))
        if request.method not in ("GET", "HEAD"):
            bookkeeping.append(asyncio.to_thread(
                tenancy.record_audit, ctx,
                f"{request.method} {request.url.path}",
                request.url.path,
            ))
        for result in await asyncio.gather(*bookkeeping, return_exceptions=True):
            if isinstance(result, BaseException):
                raise result
    except Exception as exc:  # audit/registry must never break a review
        log.warning("tenancy guard bookkeeping failed (%s)", type(exc).__name__)
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,  # [] by default (secure); set ALLOWED_ORIGINS / "*" for dev
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


def _webhook_secrets() -> list[str]:
    """Repo webhooks sign with GITHUB_WEBHOOK_SECRET; a GitHub App has its own
    secret (GITHUB_APP_WEBHOOK_SECRET). Both are accepted so adding the App never
    breaks repos that still use a plain webhook."""
    app_secret = (os.getenv("GITHUB_APP_WEBHOOK_SECRET") or "").strip()
    return [s for s in (_get_webhook_secret(), app_secret) if s]


def _allow_unsigned_webhooks() -> bool:
    return os.getenv("ALLOW_UNSIGNED_WEBHOOKS", "").strip().lower() in ("1", "true", "yes")


_APP_ONLY_WEBHOOK_EVENTS = frozenset({"installation", "installation_repositories"})


def _verify_signature(raw: bytes, signature: str | None, *, event: str = "") -> str | None:
    """Verify X-Hub-Signature-256 and return which credential authenticated it.

    Returns:
      - ``"app"`` when authenticated with ``GITHUB_APP_WEBHOOK_SECRET``
      - ``"repo"`` when authenticated with the repository webhook secret
      - ``"unsigned"`` when no webhook secrets are configured in dev mode
      - ``None`` when verification fails

    Fails closed whenever a webhook secret is unreadable OR when
    ``BACKEND_API_TOKEN`` is configured in production (unless explicitly opted
    in via ``ALLOW_UNSIGNED_WEBHOOKS=1`` for local development).
    App-only lifecycle events (``installation``, ``installation_repositories``)
    require ``GITHUB_APP_WEBHOOK_SECRET`` whenever any webhook secret is set,
    preventing a repo-secret holder from forging installation cache entries.
    """
    repo_secret = _get_webhook_secret()
    app_secret = (os.getenv("GITHUB_APP_WEBHOOK_SECRET") or "").strip()
    secrets = [s for s in (repo_secret, app_secret) if s]
    if not secrets and runtime_settings.webhook_secret_locked():
        # A secret is stored but cannot be decrypted: never fall back to accepting unsigned.
        log.error("webhook: stored webhook secret is unreadable; rejecting until it is re-saved")
        return None
    if not secrets:
        if _get_api_token() and not _allow_unsigned_webhooks():
            log.error("webhook: BACKEND_API_TOKEN is set without a webhook secret; rejecting unsigned delivery")
            return None
        log.warning("webhook: no GITHUB_WEBHOOK_SECRET set — accepting unsigned (dev mode)")
        return "unsigned"
    if not signature:
        return None

    app_ok = False
    repo_ok = False
    if app_secret:
        app_mac = hmac.new(app_secret.encode(), raw, hashlib.sha256).hexdigest()
        app_ok = _constant_time_equal(f"sha256={app_mac}", signature)
    if event in _APP_ONLY_WEBHOOK_EVENTS:
        return "app" if app_ok else None
    if repo_secret:
        repo_mac = hmac.new(repo_secret.encode(), raw, hashlib.sha256).hexdigest()
        repo_ok = _constant_time_equal(f"sha256={repo_mac}", signature)
    if app_ok:
        return "app"
    if repo_ok:
        return "repo"
    return None


async def _read_bounded_body(request: Request, max_bytes: int = _MAX_WEBHOOK_BODY_BYTES) -> bytes:
    """Read request body capped at ``max_bytes`` (5 MiB) to prevent memory exhaustion."""
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                raise HTTPException(status_code=413, detail="webhook payload exceeds 5 MiB limit")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="webhook payload exceeds 5 MiB limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _agent_matches(agent: dict[str, Any], repo: str, action: str, label: str | None) -> bool:
    if agent.get("enabled") is False:
        return False
    kind = str(agent.get("agent_kind") or "code").lower()
    addon = agent.get(kind) if dm.is_addon_kind(kind) else None
    if isinstance(addon, dict) and addon.get("enabled") is False:
        return False
    targets = agent.get("target_repos") or []
    if targets and repo not in targets and "*" not in targets:
        return False
    trigger = agent.get("trigger", "on_commit")
    if action == "labeled":
        # Only on_label agents whose label matches fire on label events.
        # Empty/missing label never matches (prevents wildcard runs).
        if not label:
            return False
        return trigger == "on_label" and (agent.get("trigger_label") or "") == label
    if action in ("opened", "reopened", "synchronize", "ready_for_review"):
        return trigger == "on_commit"
    return False


_AGENT_KEY_PATTERN = "agent:*"
_COMMENT_ASSOC_ALLOWED = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_REVIEW_CMD_RE = re.compile(r"^\s*/review(?:\s|$)", re.IGNORECASE)


def _comment_trigger_target(
    payload: dict[str, Any], res: dict[str, Any]
) -> tuple[str, int, dict[str, Any], dict[str, Any]] | None:
    if not (res.get("recorded") and res.get("action") == "created") or res.get("duplicate"):
        return None
    # Bot comments are collected as activity by events.route (skipped="bot")
    # but must never trigger privileged runs/chat commands.
    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    if res.get("skipped") == "bot" or str(sender.get("type") or "") == "Bot":
        return None
    comment = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    comment_user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    if str(comment_user.get("type") or "") == "Bot":
        return None
    assoc = str(comment.get("author_association") or "").upper()
    if assoc not in _COMMENT_ASSOC_ALLOWED:
        return None
    body_text = str(comment.get("body") or "")
    if chat_mod.SELF_MARKER_PREFIX in body_text or "<!-- pr-agent-finding:" in body_text:
        return None
    if not res.get("mentions_agent") and not _REVIEW_CMD_RE.match(body_text):
        return None
    repository = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    repo = str(repository.get("full_name") or "")
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    try:
        pr_number = int(issue.get("number") or 0)
    except (TypeError, ValueError):
        pr_number = 0
    if not repo or pr_number <= 0 or not _REPO_RE.fullmatch(repo):
        return None
    owner, name = repo.split("/", 1)
    if owner in (".", "..") or name in (".", ".."):
        return None
    return repo, pr_number, issue, comment


def _match_comment_agents(agent_configs: list[Any], repo: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for cfg in agent_configs:
        if not isinstance(cfg, dict) or cfg.get("enabled") is False or cfg.get("chat_enabled", True) is False:
            continue
        # Design-family reviews are automatic add-ons, not chat participants.
        if dm.is_addon_kind(cfg.get("agent_kind")):
            continue
        targets = cfg.get("target_repos") or []
        if not targets or repo in targets or "*" in targets:
            matched.append({**cfg, "runtime_mode": "review_only"})
    return matched


async def _fetch_pr_head_meta(repo: str, pr_number: int, fallback_title: str) -> tuple[str, str, str]:
    sha = ""
    head_ref = ""
    title = fallback_title
    try:

        gh_tok, _ = await github_app.token_for_repo(repo)
        if gh_tok:
            async with gh_http.client(timeout=15.0) as client:
                pr_resp = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                    headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {gh_tok}"},
                )
            if pr_resp.status_code == 200:
                pr_data = pr_resp.json() or {}
                head = pr_data.get("head") if isinstance(pr_data.get("head"), dict) else {}
                sha = str(head.get("sha") or "")
                head_ref = str(head.get("ref") or "")
                title = str(pr_data.get("title") or title)
    except Exception as exc:
        log.warning("comment trigger PR lookup failed for %s#%d: %s", repo, pr_number, type(exc).__name__)
    return sha, head_ref, title


async def _handle_issue_comment_trigger(
    payload: dict[str, Any], res: dict[str, Any], delivery: str, tasks: BackgroundTasks
) -> dict[str, Any]:
    """Trigger a review_only run when an authorized user @mentions the agent or posts /review."""
    target = _comment_trigger_target(payload, res)
    if target is None:
        return res
    repo, pr_number, issue, comment = target
    run_ids: list[str] = []
    try:
        agent_keys = await store.arkeys(_AGENT_KEY_PATTERN)
        agent_configs = await store.arget_json_many(agent_keys)
        matched = _match_comment_agents(agent_configs, repo)
        if not matched:
            return res
        if res.get("mentions_agent"):
            policy = await _effective_readiness_config(repo, matched[0], pr_number=pr_number)
            if not policy["chat_enabled"]:
                return {**res, "chat_skipped": "disabled-by-repo"}
        sha, head_ref, title = await _fetch_pr_head_meta(repo, pr_number, str(issue.get("title") or ""))
        comment_id = comment.get("id") or delivery or uuid.uuid4().hex[:8]
        action = f"comment:{comment_id}"
        pr_ctx = PRContext(
            repo=repo,
            pr_number=pr_number,
            sha=sha,
            action=action,
            label=None,
            title=title,
            head_ref=head_ref,
            test_command=await asyncio.to_thread(_repo_test_command, repo),
        )
        await _create_runs(matched, repo, pr_number, sha, action, pr_ctx, run_ids, tasks)
        return {**res, "runs": run_ids}
    except Exception:
        for rid in run_ids:
            try:
                await asyncio.to_thread(_fail_run, rid, "comment processing aborted before dispatch")
            except Exception as exc:
                log.warning("could not fail run=%s during cleanup: %s", rid, exc)
        try:
            await asyncio.to_thread(events.release_delivery, delivery)
        except Exception as exc:
            log.warning("could not release delivery=%s after comment trigger failure: %s", delivery, exc)
        raise


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int((os.getenv(name) or "").strip() or default))
    except ValueError:
        return default


# Leading-edge debounce: CI runs emit one check_run per job, so a short window
# turned every CI run into several full readiness passes. Anything dropped here
# stays marked dirty and the sweeper picks it up.
_READINESS_DEBOUNCE_S = _env_int("READINESS_DEBOUNCE_S", 30, minimum=1)
# A recompute that keeps raising must not be retried every sweep for the
# lifetime of the dirty marker (7 days): give up after this many failures.
_READINESS_MAX_FAILURES = _env_int("READINESS_MAX_FAILURES", 5, minimum=1)
_READINESS_FAIL_TTL_S = 6 * 3600
# Dirty PRs recomputed per sweep tick (every REAP_INTERVAL_S).
_DIRTY_SWEEP_BATCH = _env_int("READINESS_SWEEP_BATCH", 10, minimum=1)


def _readiness_fail_key(repo: str, pr_number: int, dirty_token: str) -> str:
    return f"readinessfail:{repo.lower()}:{int(pr_number)}:{dirty_token}"


async def _find_repo_agent(repo: str) -> dict[str, Any] | None:
    """Return the first enabled code reviewer targeting ``repo``."""
    try:
        keys = await store.arkeys(_AGENT_KEY_PATTERN)
        configs = await store.arget_json_many(keys)
    except Exception:
        return None
    for cfg in configs:
        if not isinstance(cfg, dict) or cfg.get("enabled") is False:
            continue
        if dm.is_addon_kind(cfg.get("agent_kind")):
            continue
        targets = cfg.get("target_repos") or []
        if not targets or repo in targets or "*" in targets:
            return _agent_v2(cfg)
    return None


async def _fetch_pr_snapshot(
    repo: str,
    pr_number: int,
    *,
    tenant_id: str | None = None,
) -> dict[str, Any] | None:
    """Fetch a PR's metadata snapshot once via GitHub API for consistent policy & signal evaluation."""
    if not dm.valid_repo(repo) or pr_number <= 0:
        return None
    if github_app.auth_mode() != "none":
        try:

            token, _ = await github_app.token_for_repo(repo, tenant_id=tenant_id)
            if token:
                async with gh_http.client(timeout=15.0) as client:
                    resp = await client.get(
                        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                        headers={
                            "Accept": "application/vnd.github+json",
                            "Authorization": f"Bearer {token}",
                            "X-GitHub-Api-Version": "2022-11-28",
                        },
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        return data
        except Exception as exc:
            log.debug("PR snapshot lookup failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)
    return None


async def _resolve_pr_base_ref(repo: str, pr_number: int) -> str:
    """Resolve a PR's target base branch ref via GitHub API (best-effort)."""
    data = await _fetch_pr_snapshot(repo, pr_number)
    base = data.get("base") if isinstance(data, dict) else None
    if isinstance(base, dict) and isinstance(base.get("ref"), str) and base["ref"].strip():
        return base["ref"].strip()
    return ""


async def _effective_readiness_config(
    repo: str,
    agent_cfg: dict[str, Any] | None = None,
    base_ref: str = "",
    *,
    pr_number: int | None = None,
    pr_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge the repo's agent v2 config with the PR base-branch `.pragent.yaml`.

    For PR evaluations, always resolve the base ref from the live PR snapshot
    (``pr_data`` when provided, or a single GitHub API fetch) rather than
    trusting a potentially stale webhook ref. If the base ref or matching
    policy cannot be established, marks ``_policy_incomplete = True`` so a
    required gate never publishes ``success`` using fallback settings.
    """
    base_agent = (
        _agent_v2(agent_cfg)
        if isinstance(agent_cfg, dict)
        else (await _find_repo_agent(repo) or dict(AGENT_V2_DEFAULTS))
    )
    resolved_base = ""
    policy_incomplete = False
    if pr_number and pr_number > 0:
        snapshot = pr_data if isinstance(pr_data, dict) else await _fetch_pr_snapshot(repo, int(pr_number))
        base_obj = snapshot.get("base") if isinstance(snapshot, dict) else None
        if isinstance(base_obj, dict) and isinstance(base_obj.get("ref"), str):
            resolved_base = base_obj["ref"].strip()
        if not resolved_base:
            policy_incomplete = True
    else:
        resolved_base = (base_ref or "").strip()

    repo_cfg: review_mod.RepoConfig | None = None
    try:
        cached = await store.arget_json(dm.repo_config_key(repo))
        if (
            resolved_base
            and isinstance(cached, dict)
            and isinstance(cached.get("config"), dict)
            and cached.get("ref") == resolved_base
        ):
            repo_cfg = review_mod.RepoConfig.model_validate(cached["config"])
        elif resolved_base and github_app.auth_mode() != "none":
            token, _ = await github_app.token_for_repo(repo)
            if token:
                repo_cfg = await review_mod.load_repo_config(repo, resolved_base, token, use_absent_cache=True)
            elif pr_number and pr_number > 0:
                policy_incomplete = True
        elif resolved_base and pr_number and pr_number > 0:
            policy_incomplete = True
        elif not pr_number and isinstance(cached, dict) and isinstance(cached.get("config"), dict):
            # Non-PR caller with no explicit base_ref: use cached repo config as before.
            repo_cfg = review_mod.RepoConfig.model_validate(cached["config"])
    except Exception as exc:
        log.debug("readiness repo config merge skipped for %s (%s)", repo, type(exc).__name__)
        if pr_number and pr_number > 0:
            policy_incomplete = True
    merged = review_mod.merge_agent_and_repo_config(base_agent, repo_cfg)
    if policy_incomplete:
        merged["_policy_incomplete"] = True
    return merged


async def _resolve_readiness_inputs(
    repo: str,
    pr_number: int,
    agent_cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Fetch one PR snapshot and derive the effective readiness config from that same snapshot."""
    pr_snapshot = await _fetch_pr_snapshot(repo, pr_number)
    merged_cfg = await _effective_readiness_config(
        repo, agent_cfg, pr_number=pr_number, pr_data=pr_snapshot
    )
    return merged_cfg, pr_snapshot


async def _bg_recompute_readiness(repo: str, pr_number: int, base_ref: str = "") -> None:
    """Best-effort background merge-readiness recomputation for one PR."""
    dirty_token = None
    try:
        dirty_token = await store.arget(dm.dirty_key(repo, pr_number))
        merged_cfg, pr_snapshot = await _resolve_readiness_inputs(repo, pr_number)
        raw_weights = merged_cfg.get("weights")
        weights = raw_weights if isinstance(raw_weights, dict) and raw_weights else None
        await merge_mod.recompute_pr_readiness(
            repo, pr_number, agent_config=merged_cfg, weights=weights, pr_data=pr_snapshot
        )
        # If a newer event marked the PR dirty while this recompute was in flight,
        # publish_readiness preserved the newer dirty marker via compare-and-delete.
        # Clear the debounce key so the next sweep or event can process it promptly.
        if await asyncio.to_thread(events.is_dirty, repo, pr_number):
            debounce_key = f"readinessdebounce:{repo.lower()}:{int(pr_number)}"
            await store.ardelete(debounce_key)
        if dirty_token is not None:
            await store.ardelete(_readiness_fail_key(repo, pr_number, dirty_token))
    except Exception as exc:
        log.warning("readiness recompute failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)
        if dirty_token is not None:
            await _note_readiness_failure(repo, pr_number, dirty_token)


async def _note_readiness_failure(repo: str, pr_number: int, dirty_token: str) -> None:
    """Count failures for one dirty token; clear it once its budget is spent."""
    try:
        fail_key = _readiness_fail_key(repo, pr_number, dirty_token)
        failures = await store.arincr(fail_key, 1, ex=_READINESS_FAIL_TTL_S)
        if failures >= _READINESS_MAX_FAILURES:
            log.warning(
                "readiness recompute for %s#%d failed %d times; clearing its dirty marker",
                repo,
                pr_number,
                failures,
            )
            await asyncio.to_thread(store.rdelete_if_equal, dm.dirty_key(repo, pr_number), dirty_token)
            await store.ardelete(fail_key)
    except Exception as exc:
        log.debug("readiness failure bookkeeping skipped for %s#%d (%s)", repo, pr_number, type(exc).__name__)


async def _schedule_readiness_recompute(
    repo: str,
    pr_number: int,
    tasks: BackgroundTasks | None = None,
    *,
    bypass_debounce: bool = False,
    base_ref: str = "",
) -> bool:
    """Schedule a debounced background merge-readiness recompute when GitHub auth is available."""
    if not dm.valid_repo(repo) or pr_number <= 0:
        return False
    if github_app.auth_mode() == "none":
        return False
    debounce_key = f"readinessdebounce:{repo.lower()}:{int(pr_number)}"
    if bypass_debounce:
        await store.arset(debounce_key, "1", ex=_READINESS_DEBOUNCE_S)
    elif not await store.arset(debounce_key, "1", ex=_READINESS_DEBOUNCE_S, nx=True):
        return False
    if tasks is not None:
        tasks.add_task(_bg_recompute_readiness, repo, int(pr_number), base_ref)
    else:
        asyncio.create_task(_bg_recompute_readiness(repo, int(pr_number), base_ref))
    return True


async def _sweep_dirty_prs() -> None:
    """Background sweeper for PRs marked dirty (`prdirty:{repo}:{pr}`) and deferred close markers."""
    try:
        await asyncio.to_thread(merge_mod.publisher.flush_pending_closes)
    except Exception as exc:
        log.warning("pending close sweep failed: %s", exc)
    if github_app.auth_mode() == "none":
        return
    if not gh_http.background_budget_ok():
        log.info("dirty PR sweep deferred: GitHub API budget is low or cooling down")
        return
    try:
        keys = await store.arkeys("prdirty:*")
    except Exception as exc:
        log.warning("dirty PR sweep could not list keys: %s", exc)
        return
    for key in keys[:_DIRTY_SWEEP_BATCH]:
        rest = key[len("prdirty:"):]
        if ":" not in rest:
            continue
        repo, raw_pr = rest.rsplit(":", 1)
        try:
            pr_number = int(raw_pr)
        except ValueError:
            continue
        if not dm.valid_repo(repo) or pr_number <= 0:
            continue
        if not gh_http.background_budget_ok():
            break  # a recompute in this sweep hit the limit; stop early
        debounce_key = f"readinessdebounce:{repo.lower()}:{pr_number}"
        if await store.arset(debounce_key, "1", ex=_READINESS_DEBOUNCE_S, nx=True):
            await _bg_recompute_readiness(repo, pr_number)


async def _fetch_pr_comments_for_learning(repo: str, pr_number: int) -> list[dict[str, Any]]:
    """Best-effort fetch of PR issue & review comments for merged-PR learning extraction."""

    token, _ = await github_app.token_for_repo(repo)
    if not token:
        return []
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    out: list[dict[str, Any]] = []
    try:
        async with gh_http.client(timeout=15.0) as client:
            for url in (
                f"https://api.github.com/repos/{repo}/issues/{pr_number}/comments",
                f"https://api.github.com/repos/{repo}/pulls/{pr_number}/comments",
            ):
                resp = await client.get(url, headers=headers, params={"per_page": 100})
                if resp.status_code != 200:
                    continue
                batch = resp.json()
                if not isinstance(batch, list):
                    continue
                for c in batch:
                    if not isinstance(c, dict):
                        continue
                    user = c.get("user") if isinstance(c.get("user"), dict) else {}
                    if str(user.get("type") or "") == "Bot":
                        continue
                    assoc = str(c.get("author_association") or "").strip().upper()
                    if assoc not in _COMMENT_ASSOC_ALLOWED:
                        continue
                    body_text = str(c.get("body") or "")
                    if (
                        chat_mod.SELF_MARKER_PREFIX in body_text
                        or "<!-- pr-agent-finding:" in body_text
                    ):
                        continue
                    out.append({
                        "body": body_text,
                        "path": str(c.get("path") or ""),
                        "author": str(user.get("login") or ""),
                        "association": assoc,
                    })
    except Exception as exc:
        log.warning("merged PR comment fetch failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)
    return out


async def _bg_extract_merged_learnings(
    repo: str, pr_number: int, base_ref: str, agent_cfg: dict[str, Any] | None
) -> None:
    """Extract candidate repo learnings from a merged PR's review conversation."""
    try:
        if agent_cfg and agent_cfg.get("memory_enabled") is False:
            return
        auto_approve = False
        token, _ = await github_app.token_for_repo(repo)
        if token and base_ref:
            repo_cfg = await review_mod.load_repo_config(repo, base_ref, token)
            merged_cfg = review_mod.merge_agent_and_repo_config(agent_cfg or {}, repo_cfg)
            if not merged_cfg.get("memory_enabled", True):
                return
            auto_approve = bool((merged_cfg.get("memory") or {}).get("auto_approve", False))
        comments = await _fetch_pr_comments_for_learning(repo, pr_number)
        if not comments:
            comments = events.pr_activity(repo, pr_number, limit=100)
        if comments:
            await asyncio.to_thread(
                memory_mod.extract_learnings_from_merged_pr,
                repo,
                pr_number,
                comments,
                auto_approve=auto_approve,
            )
    except Exception as exc:
        log.warning("merged PR learning extraction failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)


# Merge-triggered wiki refreshes are coalesced: at most one per repo per window.
# Merges inside the window leave a pending marker that the reaper loop turns
# into one trailing refresh, so the wiki still ends up at the latest merge.
_WIKI_REFRESH_WINDOW_S = _env_int("WIKI_REFRESH_WINDOW_S", 600, minimum=1)
_WIKI_PENDING_TTL_S = 24 * 3600


def _wiki_refresh_lock_key(repo: str) -> str:
    return f"wikirefresh:{repo.lower()}"


def _wiki_pending_key(repo: str) -> str:
    return f"wikipending:{repo.lower()}"


async def _bg_refresh_wiki_on_merge(repo: str) -> None:
    """Refresh Repo Wiki index in the background after a PR merges, ONLY when
    the repo has explicitly opted in (enabled=True and auto_update_on_merge=True)."""
    try:
        settings = await asyncio.to_thread(wiki_mod.get_wiki_settings, repo)
        if not (settings.get("enabled") and settings.get("auto_update_on_merge")):
            return
        pending = f"{repo}:{uuid.uuid4().hex}"
        await store.arset(_wiki_pending_key(repo), pending, ex=_WIKI_PENDING_TTL_S)
        if gh_http.background_budget_ok() and await store.arset(
            _wiki_refresh_lock_key(repo), "1", ex=_WIKI_REFRESH_WINDOW_S, nx=True
        ):
            await _refresh_pending_wiki(repo, pending)
    except Exception as exc:
        log.warning("wiki auto-refresh on merge failed for %s (%s)", repo, type(exc).__name__)


async def _sweep_pending_wiki_refreshes() -> None:
    """Run the trailing refresh for repos whose merges landed inside a refresh window."""
    if not gh_http.background_budget_ok():
        return
    try:
        keys = await store.arkeys("wikipending:*")
    except Exception as exc:
        log.warning("wiki pending sweep could not list keys: %s", exc)
        return
    for key in keys[:5]:
        pending = await store.arget(key)
        if pending is None:
            continue
        # Older pending markers contain only the repository name.
        repo = pending.split(":", 1)[0]
        if not dm.valid_repo(repo) or key != _wiki_pending_key(repo):
            await asyncio.to_thread(store.rdelete_if_equal, key, pending)
            continue
        if await store.arset(_wiki_refresh_lock_key(repo), "1", ex=_WIKI_REFRESH_WINDOW_S, nx=True):
            try:
                settings = await asyncio.to_thread(wiki_mod.get_wiki_settings, repo)
                if settings.get("enabled") and settings.get("auto_update_on_merge"):
                    await _refresh_pending_wiki(repo, pending)
                else:
                    await asyncio.to_thread(store.rdelete_if_equal, key, pending)
            except Exception as exc:
                log.warning("wiki trailing refresh failed for %s (%s)", repo, type(exc).__name__)


async def _refresh_pending_wiki(repo: str, pending: str) -> None:
    # Leave the marker available for retry if indexing fails. A successful
    # refresh only consumes the marker for the merge it started with.
    await wiki_mod.index_repo(repo, force=False)
    await asyncio.to_thread(store.rdelete_if_equal, _wiki_pending_key(repo), pending)


async def _drafts_allowed_for_repo(repo: str, base_ref: str) -> bool:
    """Consult cached or base-branch `.pragent.yaml` `auto_review.drafts` (defaults to False)."""
    if not dm.valid_repo(repo):
        return False
    try:
        cached = await store.arget_json(dm.repo_config_key(repo))
        if (
            isinstance(cached, dict)
            and isinstance(cached.get("config"), dict)
            and (not base_ref or cached.get("ref") == base_ref)
        ):
            ar = cached["config"].get("auto_review")
            if isinstance(ar, dict) and "drafts" in ar:
                return bool(ar["drafts"])
        if base_ref and github_app.auth_mode() != "none":
            token, _ = await github_app.token_for_repo(repo)
            if token:
                rc = await review_mod.load_repo_config(repo, base_ref, token, use_absent_cache=True)
                return bool(rc.auto_review.drafts)
    except Exception as exc:
        log.debug("draft config lookup failed for %s (%s)", repo, type(exc).__name__)
    return False


async def _run_manual_review_for_pr(
    repo: str,
    pr_number: int,
    *,
    force_full: bool = False,
    agent_cfg: dict[str, Any] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Run the structured review engine + readiness recompute inline and persist a run record.

    This synchronous API path intentionally returns the structured review
    inline; sandbox routing (``dispatch_run``/``SandboxRouter``) happens on
    the queued path in ``trigger_manual_pr_review``.
    """
    cfg = _agent_v2(agent_cfg) if isinstance(agent_cfg, dict) else (await _find_repo_agent(repo) or _agent_v2({
        "id": "manual",
        "name": "PR Agent",
        "runtime_mode": "review_only",
    }))
    run_id = run_id or _new_id("rev-")
    now = _now_iso()
    record: dict[str, Any] = {
        "run_id": run_id,
        "agent_id": cfg.get("id") or "manual",
        "tenant_id": tenancy.agent_tenant(cfg),
        "repo": repo,
        "pr_number": int(pr_number),
        "sha": "",
        "action": "manual",
        "status": "running",
        "created_at": now,
        "started_at": now,
        "logs": [],
    }
    await store.arset_json(f"run:{run_id}", record)
    pr_ctx = {
        "repo": repo,
        "pr_number": int(pr_number),
        "sha": "",
        "action": "manual",
        "force_full": bool(force_full),
        "run_id": run_id,
    }
    try:
        result = await ReviewOnlyProvider().run(cfg, pr_ctx)
    except Exception as exc:
        log.exception("manual review failed for %s#%d: %s", repo, pr_number, exc)
        current = await store.arget_json(f"run:{run_id}")
        if isinstance(current, dict):
            record.update(current)
        record.update({
            "status": "failed",
            "finished_at": _now_iso(),
            "logs": [*(record.get("logs") or []), f"ERROR: {type(exc).__name__}: {exc}"],
        })
        await store.arset_json(f"run:{run_id}", record)
        return {
            "status": "failed",
            "run_id": run_id,
            "review_posted": False,
            "pr_comment_posted": False,
            "findings_count": 0,
            "walkthrough": None,
            "summary": None,
            "readiness": None,
            "logs": f"ERROR: {type(exc).__name__}",
        }

    result_logs = result.get("logs") if isinstance(result.get("logs"), list) else []
    new_or_all = result.get("new_findings") if isinstance(result.get("new_findings"), list) else (
        result.get("findings") if isinstance(result.get("findings"), list) else []
    )
    walkthrough = result.get("walkthrough") if isinstance(result.get("walkthrough"), dict) else None
    readiness = result.get("readiness") if isinstance(result.get("readiness"), dict) else None
    specialists = result.get("specialists") if isinstance(result.get("specialists"), dict) else None
    current = await store.arget_json(f"run:{run_id}")
    if isinstance(current, dict):
        record.update(current)
    record.update({
        "status": result.get("status", "completed"),
        "provider": result.get("provider", "review_only"),
        "sha": str(result.get("last_reviewed_sha") or ""),
        "diff": result.get("diff"),
        "cpu_seconds": float(result.get("cpu_seconds") or 0.0),
        "pr_comment_posted": bool(result.get("pr_comment_posted", False)),
        "review_posted": bool(result.get("review_posted", False)),
        "findings_count": len(new_or_all),
        "walkthrough": walkthrough,
        "readiness": readiness,
        "finished_at": _now_iso(),
        "logs": [str(item) for item in [*(record.get("logs") or []), *result_logs]],
    })
    if specialists is not None:
        record["specialists"] = specialists
    if isinstance(result.get("pipeline"), dict):
        record["pipeline"] = result["pipeline"]
    await store.arset_json(f"run:{run_id}", record)
    return {
        "status": record["status"],
        "run_id": run_id,
        "review_posted": record["review_posted"],
        "pr_comment_posted": record["pr_comment_posted"],
        "findings_count": record["findings_count"],
        "walkthrough": walkthrough,
        "summary": walkthrough.get("summary") if walkthrough else None,
        "readiness": readiness,
        "logs": "\n".join(str(item) for item in result_logs),
    }


async def _bg_handle_chat_mention(
    repo: str,
    pr_number: int,
    *,
    body: str,
    author: str,
    association: str,
    comment_id: int,
    path: str,
    in_reply_to: int | None,
    is_review_comment: bool,
    sender_is_bot: bool,
    agent_cfg: dict[str, Any],
) -> None:
    """Execute `@pr-agent` mention handling in the background."""
    async def _trigger_review(r: str, pr_n: int) -> dict[str, Any]:
        return await _run_manual_review_for_pr(r, pr_n, force_full=True, agent_cfg=agent_cfg)

    async def _recompute_readiness(r: str, pr_n: int) -> dict[str, Any] | None:
        merged_cfg, pr_snapshot = await _resolve_readiness_inputs(r, pr_n, agent_cfg)
        raw_weights = merged_cfg.get("weights")
        weights = raw_weights if isinstance(raw_weights, dict) and raw_weights else None
        out = await merge_mod.recompute_pr_readiness(
            r, pr_n, agent_config=merged_cfg, weights=weights, pr_data=pr_snapshot
        )
        return out.get("report") if isinstance(out, dict) else None

    try:
        await chat_mod.handle_pr_mention(
            repo,
            pr_number,
            body=body,
            author=author,
            association=association,
            comment_id=comment_id,
            path=path,
            in_reply_to=in_reply_to,
            is_review_comment=is_review_comment,
            sender_is_bot=sender_is_bot,
            trigger_review_fn=_trigger_review,
            recompute_readiness_fn=_recompute_readiness,
            autofix_mode=str(agent_cfg.get("autofix") or "suggest"),
        )
    except Exception as exc:
        log.warning("chat mention handler failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)


async def _handle_chat_mention(
    event: str, payload: dict[str, Any], res: dict[str, Any], delivery: str, tasks: BackgroundTasks
) -> dict[str, Any]:
    """Route `@pr-agent` / `@<app-slug>` mentions on issue or review comments to `chat.handle_pr_mention`."""
    if res.get("skipped") == "bot":
        return res
    if not (res.get("recorded") and res.get("action") == "created") or res.get("duplicate"):
        return res
    repository = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
    repo = str(repository.get("full_name") or "")
    if not dm.valid_repo(repo):
        return res
    is_review_comment = event == "pull_request_review_comment"
    if is_review_comment:
        pr_obj = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
        pr_number = int(pr_obj.get("number") or 0)
    else:
        issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
        pr_number = int(issue.get("number") or 0)
    if pr_number <= 0:
        return res

    comment = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
    assoc = str(comment.get("author_association") or "").upper()
    if assoc not in _COMMENT_ASSOC_ALLOWED:
        return res

    try:
        agent_keys = await store.arkeys(_AGENT_KEY_PATTERN)
        agent_configs = await store.arget_json_many(agent_keys)
    except Exception:
        try:
            await asyncio.to_thread(events.release_delivery, delivery)
        except Exception as exc:
            log.warning("could not release delivery=%s after chat lookup failure: %s", delivery, exc)
        raise
    matched = _match_comment_agents(agent_configs, repo)
    if not matched:
        return {**res, "chat_skipped": "no-chat-enabled-agent"}

    sender = payload.get("sender") if isinstance(payload.get("sender"), dict) else {}
    user = comment.get("user") if isinstance(comment.get("user"), dict) else {}
    sender_is_bot = str(sender.get("type") or "") == "Bot" or str(user.get("type") or "") == "Bot"
    if sender_is_bot:
        return {**res, "chat_skipped": "bot"}

    body_text = str(comment.get("body") or "")
    if (
        chat_mod.SELF_MARKER_PREFIX in body_text
        or "<!-- pr-agent-finding:" in body_text
    ):
        return {**res, "chat_skipped": "self_reply"}

    author = str(user.get("login") or sender.get("login") or "")
    try:
        comment_id = int(comment.get("id") or 0)
    except (TypeError, ValueError):
        comment_id = 0
    raw_reply = comment.get("in_reply_to_id")
    try:
        in_reply_to = int(raw_reply) if raw_reply else None
    except (TypeError, ValueError):
        in_reply_to = None
    path = str(comment.get("path") or "") if is_review_comment else ""

    policy = await _effective_readiness_config(
        repo, matched[0], pr_number=pr_number, pr_data=pr_obj if is_review_comment and pr_obj.get("base") else None,
    )
    if not policy["chat_enabled"]:
        return {**res, "chat_skipped": "disabled-by-repo"}

    tasks.add_task(
        _bg_handle_chat_mention,
        repo,
        pr_number,
        body=body_text,
        author=author,
        association=assoc,
        comment_id=comment_id,
        path=path,
        in_reply_to=in_reply_to,
        is_review_comment=is_review_comment,
        sender_is_bot=sender_is_bot,
        agent_cfg=_agent_v2(matched[0]),
    )
    return {**res, "chat_queued": True}


# ---------------------------------------------------------------------------
# Background dispatch (lazy router import to avoid startup cycles)
# ---------------------------------------------------------------------------


def _run_worker_count() -> int:
    try:
        return max(1, min(int(os.getenv("RUN_WORKERS", "4")), 32))
    except ValueError:
        return 4


# Dedicated pool: a slow provider must not exhaust Starlette's shared sync
# threadpool and stall /health, /agents, /runs, etc.
_RUN_EXECUTOR = ThreadPoolExecutor(
    max_workers=_run_worker_count(), thread_name_prefix="pr-agent-run"
)


_MAX_PENDING_RUNS = int(os.getenv("RUN_QUEUE_MAX", "200") or 200)
_pending_runs = 0
_pending_lock = threading.Lock()


def _fail_run(run_id: str, message: str, retries: int = 3, *, only_if_active: bool = False) -> None:
    for attempt in range(retries):
        if _fail_run_once(run_id, message, only_if_active=only_if_active):
            return
        time.sleep(0.2 * (attempt + 1))
    if only_if_active:
        return  # never delete or overwrite a record we were only allowed to fail conditionally
    # Last resort so an undispatched record can't linger as "queued".
    try:
        store.rdelete(f"run:{run_id}")
    except Exception as exc:
        log.warning("could not remove undispatched run=%s: %s (reaper will fail it)", run_id, exc)


def _fail_run_once(run_id: str, message: str, *, only_if_active: bool = False) -> bool:
    key = f"run:{run_id}"
    try:
        if only_if_active:
            # Compare-and-set: a result stored by the pipeline between our read and write is never overwritten.
            for _ in range(5):
                raw = store.rget(key)
                try:
                    current = json.loads(raw) if raw else None
                except ValueError:
                    current = None
                if not isinstance(current, dict) or current.get("status") not in ("queued", "running"):
                    return True  # missing or already terminal: nothing to fail
                logs = current.get("logs")
                logs = [str(i) for i in logs] if isinstance(logs, list) else []
                logs.append(f"ERROR: {message}")
                current.update({"status": "failed", "finished_at": _now_iso(), "logs": logs})
                if store.rset_if_equal(key, raw, json.dumps(current, separators=(",", ":"))):
                    return True
            return False
        current = store.rget_json(key)
        if not isinstance(current, dict):
            current = {}
        logs = current.get("logs")
        logs = [str(i) for i in logs] if isinstance(logs, list) else []
        logs.append(f"ERROR: {message}")
        current.update({"status": "failed", "finished_at": _now_iso(), "logs": logs})
        store.rset_json(key, current)
        return True
    except Exception as exc:
        log.warning("could not persist failure for run=%s: %s", run_id, exc)
        return False


def _dispatch_tracked(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str) -> None:
    global _pending_runs
    try:
        dispatch_run(agent_cfg, pr, run_id)
    finally:
        with _pending_lock:
            _pending_runs -= 1


def _enqueue_local(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str, lease: Any = None) -> bool:
    """Run in this process's bounded thread pool. Lost on restart (the reaper fails it); see ``durable``.

    ``lease`` is a ``durable.Heartbeat`` already held for this run; it is released when the run ends or cannot start.
    """
    global _pending_runs
    with _pending_lock:
        full = _pending_runs >= _MAX_PENDING_RUNS
        if not full:
            _pending_runs += 1
    if full:
        log.error("dispatch run=%s rejected: queue full (%d)", run_id, _MAX_PENDING_RUNS)
        if lease is not None:
            lease.stop()
        _fail_run(run_id, "run queue is full; try again later")
        return False
    try:
        if lease is not None:
            _RUN_EXECUTOR.submit(_run_with_lease, agent_cfg, pr, run_id, lease)
        else:
            _RUN_EXECUTOR.submit(_dispatch_tracked, agent_cfg, pr, run_id)
    except RuntimeError as exc:  # executor already shut down
        with _pending_lock:
            _pending_runs -= 1
        log.error("dispatch run=%s could not be queued: %s", run_id, exc)
        if lease is not None:
            lease.stop()
        _fail_run(run_id, f"could not be queued: {exc}")
        return False
    return True


def enqueue_dispatch(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str) -> bool | None:
    """Enqueue a run without blocking the request; the backlog is bounded.

    With a Pi Durable worker configured the run is persisted and handed to it, so it survives restarts. If the
    worker did not accept it, this process executes it, but only after winning the run's lease so the worker and
    the fallback can never both execute it. Returns True only when the durable worker accepted the run (crash-safe);
    False means the local queue accepted it, and None means neither queue accepted it.
    Blocking (HTTP to the worker): never call this on the event loop.
    """
    lease = None
    if durable.enabled():
        handoff = durable.dispatch(agent_cfg, pr, run_id)
        if handoff.accepted:
            return True
        lease = handoff.lease
        log.warning("durable worker unavailable for run=%s; dispatching in-process", run_id)
    return False if _enqueue_local(agent_cfg, pr, run_id, lease) else None


def _run_with_lease(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str, lease: Any) -> None:
    try:
        _dispatch_tracked(agent_cfg, pr, run_id)
    finally:
        lease.stop()


def durable_ensure(run_id: str) -> str:
    """Idempotently make sure ``run_id`` is being executed. Returns the state the durable worker acts on."""
    global _pending_runs
    record = store.rget_json(f"run:{run_id}")
    if not isinstance(record, dict):
        return "missing"
    status = record.get("status")
    if status == "failed":
        return "failed"
    if status not in ("queued", "running"):
        return "done"
    job = durable.load(run_id)
    if job is None:
        return "missing"
    # Taken before queueing and kept alive from now on, so waiting for a free executor thread cannot let it lapse.
    lease = durable.Heartbeat.acquire(run_id)
    if lease is None:
        return "running"  # another live execution holds the lease
    # The run may have finished (and released its lease) between the status read above and this claim.
    # Re-read under the lease so a completed review is never submitted a second time.
    latest = store.rget_json(f"run:{run_id}")
    latest_status = latest.get("status") if isinstance(latest, dict) else None
    if latest_status not in ("queued", "running"):
        lease.stop()
        return "failed" if latest_status == "failed" else "done"
    with _pending_lock:
        full = _pending_runs >= _MAX_PENDING_RUNS
        if not full:
            _pending_runs += 1
    if full:
        lease.stop()
        return "busy"
    try:
        _RUN_EXECUTOR.submit(_run_with_lease, *job, run_id, lease)
    except RuntimeError:
        with _pending_lock:
            _pending_runs -= 1
        lease.stop()
        return "busy"
    return "started"


def dispatch_run(agent_cfg: dict[str, Any], pr: dict[str, Any], run_id: str) -> None:
    """Run the PR agent synchronously (called via BackgroundTasks)."""
    log.info("dispatch run=%s agent=%s repo=%s pr=%s", run_id, agent_cfg.get("id"), pr.get("repo"), pr.get("pr_number"))
    # The review engine checkpoints paid LLM output per run, so a durable replay of this run resumes cheaply.
    pr = {**pr, "run_id": run_id}
    if not pr.get("test_command") and pr.get("repo"):
        # Safety net for durable/manual jobs staged before test_command existed.
        pr["test_command"] = _repo_test_command(str(pr["repo"]))
    runtime_settings.refresh()  # pick up provider/model/keys saved from the desktop app
    try:
        started = store.rget_json(f"run:{run_id}")
        if isinstance(started, dict):
            started["status"] = "running"
            started["started_at"] = _now_iso()
            store.rset_json(f"run:{run_id}", started)
        result: dict[str, Any] = {}
        try:
            # Prefer the unified SandboxRouter; tolerate both import layouts.
            router = None
            try:
                from sandboxes.router import SandboxRouter  # cwd=backend
            except ImportError:
                from backend.sandboxes.router import SandboxRouter  # type: ignore[no-redef]
            try:
                import store as _store
            except ImportError:
                from backend import store as _store  # type: ignore[no-redef]
            router = SandboxRouter(_store, limit=_get_quota_limit())
        except Exception as exc:
            log.warning("dispatch run=%s: SandboxRouter unavailable (%s); review_only fallback", run_id, exc)
            router = None

        if router is not None:
            maybe = router.run_pr_agent(agent_cfg, pr)
            if asyncio.iscoroutine(maybe):  # support async router impls
                maybe = asyncio.run(maybe)
            result = dict(maybe or {})
        else:
            result = {"status": "completed", "provider": "review_only", "logs": ["router missing; recorded as review_only"]}

        result_logs = result.get("logs")
        if not isinstance(result_logs, list):
            result_logs = [str(result_logs)] if result_logs else []

        current = store.rget_json(f"run:{run_id}")
        if not isinstance(current, dict):
            current = {}
        current_logs = current.get("logs")
        if not isinstance(current_logs, list):
            current_logs = []

        new_or_all_findings = (
            result.get("new_findings")
            if isinstance(result.get("new_findings"), list)
            else (result.get("findings") if isinstance(result.get("findings"), list) else [])
        )
        patch: dict[str, Any] = {
            # SandboxRouter accounts for sandbox usage before returning the result.
            "status": result.get("status", "completed"),
            "provider": result.get("provider", agent_cfg.get("runtime_mode", "review_only")),
            "diff": result.get("diff"),
            "cpu_seconds": result.get("cpu_seconds", 0),
            "pr_comment_posted": bool(result.get("pr_comment_posted", False)),
            "review_posted": bool(result.get("review_posted", False)),
            "findings_count": len(new_or_all_findings),
            "finished_at": _now_iso(),
            "logs": [str(item) for item in current_logs + result_logs],
        }
        sha = result.get("reviewed_sha") or pr.get("sha") or current.get("sha") or result.get("last_reviewed_sha")
        if sha:
            patch["sha"] = str(sha)
        if isinstance(result.get("walkthrough"), dict):
            patch["walkthrough"] = result["walkthrough"]
        if isinstance(result.get("readiness"), dict):
            patch["readiness"] = result["readiness"]
        if isinstance(result.get("design_review"), dict):
            patch["design_review"] = result["design_review"]
        if isinstance(result.get("specialists"), dict):
            patch["specialists"] = result["specialists"]
        if isinstance(result.get("pipeline"), dict):
            # Per-stage status for the review passes (the live record is written
            # as they run; this guarantees the terminal state survives).
            patch["pipeline"] = result["pipeline"]
        if isinstance(result.get("impeccable_review"), dict):
            patch["impeccable_review"] = result["impeccable_review"]
        if isinstance(result.get("screenshots"), list):
            patch["screenshots"] = result["screenshots"]
        if isinstance(result.get("design_coverage"), dict):
            patch["design_coverage"] = result["design_coverage"]
        if isinstance(result.get("execution"), dict):
            patch["execution"] = result["execution"]
        if result.get("design_comment_url"):
            patch["design_comment_url"] = result["design_comment_url"]
        if result.get("sandbox_provider"):
            patch["sandbox_provider"] = result["sandbox_provider"]
        current.update(patch)
        store.rset_json(f"run:{run_id}", current)
        log.info("dispatch run=%s finished status=%s", run_id, patch["status"])
    except Exception as exc:  # never let background errors go silent
        log.exception("dispatch run=%s failed: %s", run_id, exc)
        try:
            current = store.rget_json(f"run:{run_id}")
            if not isinstance(current, dict):
                current = {}
            current.update({"status": "failed", "finished_at": _now_iso()})
            logs = current.get("logs")
            if not isinstance(logs, list):
                logs = []
            logs.append(f"ERROR: {exc}")
            current["logs"] = [str(item) for item in logs]
            store.rset_json(f"run:{run_id}", current)
        except Exception as persist_exc:
            log.warning("could not persist failure state for run=%s: %s", run_id, persist_exc)


# Queued runs are held only in this process. After a restart, records older
# than this deadline are marked failed instead of staying queued forever.
STALE_QUEUED_S = 15 * 60
STALE_RUNNING_S = 60 * 60
REAP_INTERVAL_S = 60


def _reap_stale_queued_runs() -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_QUEUED_S)
    try:
        keys = store.rkeys("run:*")
        for k, rec in zip(keys, store.rget_json_many(keys)):
            if not isinstance(rec, dict) or rec.get("status") not in ("queued", "running"):
                continue
            is_running = rec.get("status") == "running"
            run_cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_RUNNING_S) if is_running else cutoff
            owned = durable.enabled() and durable.has_job(str(rec.get("run_id") or ""))
            if owned:
                if durable.lease_alive(str(rec.get("run_id"))):
                    continue  # an executing thread is heartbeating: a long review is not stale
                # Queued or interrupted mid-run, either way the worker re-delivers it until its own deadline, so
                # the generic 15 min / 60 min cutoffs must not fail it first (e.g. after a backend restart).
                run_cutoff = datetime.now(timezone.utc) - timedelta(seconds=durable.max_age_seconds() + 3600)
            stamp = rec.get("started_at") if is_running and rec.get("started_at") else rec.get("created_at", "")
            try:
                created = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            except ValueError:
                created = None
            if created is None:
                continue
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created >= run_cutoff:
                continue
            rec["status"] = "failed"
            rec["finished_at"] = _now_iso()
            logs = rec.get("logs")
            if not isinstance(logs, list):
                logs = []
            logs = [str(item) for item in logs]
            logs.append("ERROR: run was interrupted by a backend restart before dispatch completed")
            rec["logs"] = logs
            store.rset_json(k, rec)
            log.warning("reaped stale queued run=%s", rec.get("run_id"))
    except Exception as exc:
        log.warning("stale-run reaper failed: %s", exc)


def _reconcile_taskmaster_orphans() -> int:
    try:  # cwd=backend layout
        from workflow.taskmaster import StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.taskmaster import StoreTaskBackend, TaskMaster  # type: ignore[no-redef]
    reclaimed = TaskMaster(StoreTaskBackend(store)).reconcile_orphans()
    return len(reclaimed)


async def _reap_loop() -> None:
    # Runs after startup too, so runs whose dispatch was lost in a restart are
    # failed once they pass the deadline without needing another restart.
    while True:
        await asyncio.sleep(REAP_INTERVAL_S)
        await asyncio.to_thread(_reap_stale_queued_runs)
        try:  # hand the durable worker any run staged but never accepted (crash between the two steps)
            await asyncio.to_thread(durable.resubmit_orphans)
        except Exception as exc:
            log.warning("durable orphan resubmit failed: %s", exc)
        try:  # Helios: reclaim expired TaskMaster leases
            await asyncio.to_thread(_reconcile_taskmaster_orphans)
        except Exception as exc:
            log.warning("workflow taskmaster orphan reconciliation failed: %s", exc)
        try:  # cloud fallback: decide deferred PRs the desktop did not pick up in time
            await decision_flow.sweep()
        except Exception as exc:
            log.warning("decision sweep failed: %s", exc)
        try:  # catch any dirty PRs whose readiness recompute was deferred/debounced
            await _sweep_dirty_prs()
        except Exception as exc:
            log.warning("dirty PR readiness sweep failed: %s", exc)
        try:  # trailing Repo Wiki refresh for merges coalesced into one window
            await _sweep_pending_wiki_refreshes()
        except Exception as exc:
            log.warning("wiki pending refresh sweep failed: %s", exc)
        try:  # one global analytics snapshot per day (trend history)
            await asyncio.to_thread(_record_daily_global_analytics)
        except Exception as exc:
            log.warning("analytics daily snapshot failed: %s", exc)
        try:  # Helios: drive external-review collection for queued PR heads
            try:
                from workflow import scheduler as wf_scheduler
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
            await wf_scheduler.sweep(github_app.token_for_repo)
        except Exception as exc:
            log.warning("workflow collector sweep failed: %s", exc)


# ---------------------------------------------------------------------------
# Workflow Taskmaster & webhook lifecycle wiring
# ---------------------------------------------------------------------------


def _workflow_enabled() -> bool:
    """HELIOS_WORKFLOW_ENABLED per-call check: default on, "0"/"false" disables."""
    return os.getenv("HELIOS_WORKFLOW_ENABLED", "").strip().lower() not in ("0", "false")


def _workflow_shadow_only() -> bool:
    """When HELIOS_WORKFLOW_SHADOW_ONLY=1/true, keep tasks parked at NEW."""
    return os.getenv("HELIOS_WORKFLOW_SHADOW_ONLY", "").strip().lower() in ("1", "true", "yes")


def _parse_positive_int(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _build_initial_task_graph(task: Any, *, base_sha: str | None = None) -> Any:
    """Build the initial 8-node scoped DAG for a workflow task."""
    try:  # cwd=backend layout
        from workflow.orchestrator import SubTaskSpec, TaskGraph
        from workflow.taskmaster import Stage
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.orchestrator import SubTaskSpec, TaskGraph  # type: ignore[no-redef]
        from backend.workflow.taskmaster import Stage  # type: ignore[no-redef]

    common: dict[str, Any] = {
        "task_id": task.task_id,
        "tenant_id": str(getattr(task, "tenant_id", "default") or "default"),
        "installation_id": getattr(task, "installation_id", None),
        "repo_id": getattr(task, "repo_id", None),
        "repo": task.repo,
        "pr_number": int(task.pr_number),
        "head_sha": task.head_sha,
        "base_sha": base_sha or getattr(task, "base_sha", None),
        "generation": int(getattr(task, "generation", 1) or 1),
    }
    specs = [
        SubTaskSpec(
            subtask_id="snapshot",
            stage=Stage.SNAPSHOTTING.value,
            assigned_agent="risk_and_task_planner",
            mission="Capture PR head/base metadata and context manifest snapshot.",
            allowed_tools=["github_read", "git_snapshot"],
            dependencies=[],
            **common,
        ),
        SubTaskSpec(
            subtask_id="collect_external_reviews",
            stage=Stage.COLLECTING_EXTERNAL_REVIEWS.value,
            assigned_agent="review_aggregator",
            mission="Collect and normalize external reviewer comments, reviews, and check annotations.",
            allowed_tools=["github_read", "external_collector"],
            dependencies=["snapshot"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="build_context",
            stage=Stage.BUILDING_CONTEXT.value,
            assigned_agent="risk_and_task_planner",
            mission="Build bounded diff, symbol, and repository memory context.",
            allowed_tools=["github_read", "context_index", "repo_memory_read"],
            dependencies=["snapshot"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="analyze_impact",
            stage=Stage.ANALYZING_IMPACT.value,
            assigned_agent="risk_and_task_planner",
            mission="Compute blast radius, risk band, and specialist activation plan.",
            allowed_tools=["impact_analyzer", "code_graph"],
            dependencies=["build_context"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="specialist_review",
            stage=Stage.REVIEWING.value,
            assigned_agent="correctness_reviewer",
            mission="Execute specialist review passes and static security/lint scanners.",
            allowed_tools=["diff_read", "code_read", "static_scanner"],
            dependencies=["build_context", "analyze_impact"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="validate_findings",
            stage=Stage.VALIDATING_FINDINGS.value,
            assigned_agent="finding_validator",
            mission="Independently validate internal and external findings with deterministic prechecks.",
            allowed_tools=["code_read", "static_scanner", "finding_validator"],
            dependencies=["collect_external_reviews", "specialist_review"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="verify",
            stage=Stage.VERIFYING_FIX.value,
            assigned_agent="independent_fix_verifier",
            mission="Verify PR head and candidate fixes via CI and sandbox execution.",
            allowed_tools=["sandbox_exec", "ci_read"],
            dependencies=["validate_findings"],
            **common,
        ),
        SubTaskSpec(
            subtask_id="reconcile_gate",
            stage=Stage.RECONCILING.value,
            assigned_agent="risk_and_task_planner",
            mission="Reconcile all evidence and evaluate the deterministic merge gate.",
            allowed_tools=["gate_evaluator", "github_check_publish"],
            dependencies=["verify"],
            **common,
        ),
    ]
    return TaskGraph(task_id=task.task_id, nodes=specs)


def _workflow_shadow_hook(repo: str, pr_number: int, head_sha: str, base_sha: str, payload: dict[str, Any]) -> None:
    """Production Taskmaster + TaskGraph lifecycle hook (kept under legacy name
    ``_workflow_shadow_hook`` for backward compatibility with tests).

    Never raises to caller semantics: any failure is logged by the caller and
    must not change webhook response/dispatch. Idempotent across redeliveries.
    """
    if not _workflow_enabled() or not head_sha:
        return
    try:  # cwd=backend layout
        from workflow import scheduler as wf_scheduler
        from workflow.context import SHADOW_FILES_GAP, Ledger, LedgerEvent, StoreAdapter, build_manifest
        from workflow.orchestrator import SubTaskStatus, TaskGraph
        from workflow.taskmaster import Stage, StoreTaskBackend, TaskMaster, TaskRecord
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        from backend.workflow.context import SHADOW_FILES_GAP, Ledger, LedgerEvent, StoreAdapter, build_manifest  # type: ignore[no-redef]
        from backend.workflow.orchestrator import SubTaskStatus, TaskGraph  # type: ignore[no-redef]
        from backend.workflow.taskmaster import Stage, StoreTaskBackend, TaskMaster, TaskRecord  # type: ignore[no-redef]

    payload_dict = payload if isinstance(payload, dict) else {}
    _pr_payload = payload_dict.get("pull_request") if isinstance(payload_dict.get("pull_request"), dict) else None
    if not base_sha and isinstance(_pr_payload, dict):
        base_obj = _pr_payload.get("base")
        if isinstance(base_obj, dict):
            base_sha = str(base_obj.get("sha") or "").strip()

    # Resolve installation_id, repo_id, and authoritative tenant_id (NEVER trust payload.get("tenant_id"))
    inst_obj = payload_dict.get("installation")
    installation_id = _parse_positive_int(inst_obj.get("id") if isinstance(inst_obj, dict) else None)
    repo_obj = payload_dict.get("repository")
    repo_id = _parse_positive_int(repo_obj.get("id") if isinstance(repo_obj, dict) else None)

    tenant_id = "default"
    if installation_id is not None:
        resolved = tenancy.resolve_tenant_for_installation(installation_id)
        if resolved:
            tenant_id = resolved
    if tenant_id == "default":
        resolved_repo_tenant = tenancy.resolve_tenant_for_repo(repo, repo_id=repo_id)
        if resolved_repo_tenant:
            tenant_id = resolved_repo_tenant

    changed_files = payload_dict.get("files")
    manifest = build_manifest(
        repo=repo,
        pr_number=int(pr_number),
        base_sha=base_sha or "",
        head_sha=head_sha,
        changed_files=changed_files if isinstance(changed_files, list) else [],
        coverage_gaps=[SHADOW_FILES_GAP],
    )
    ledger = Ledger(StoreAdapter(store))
    # Never overwrite a stored manifest for the same (head, base) pair with a possibly
    # emptier shadow rebuild; rebuild fresh when the base SHA changed.
    try:
        existing_manifest = ledger.load_manifest(repo, int(pr_number), head_sha)
    except Exception:
        existing_manifest = None
    same_base = (
        existing_manifest is not None
        and (
            not base_sha
            or not str(getattr(existing_manifest, "base_sha", "") or "")
            or str(getattr(existing_manifest, "base_sha", "") or "") == base_sha
        )
    )
    if existing_manifest is None or not same_base:
        ledger.persist_manifest(manifest)
    else:
        manifest = existing_manifest

    backend = StoreTaskBackend(store)
    taskmaster = TaskMaster(backend)
    pointer_raw = store.rget(f"wfhead:{repo.lower()}:{int(pr_number)}")
    existing_head = None
    existing_base = None
    if pointer_raw:
        try:
            pointer = json.loads(pointer_raw)
        except (TypeError, ValueError):
            pointer = None
        if isinstance(pointer, dict):
            existing_head = str(pointer.get("head_sha") or "") or None
            existing_base = str(pointer.get("base_sha") or "") or None

    # Out-of-order redelivery guard: a payload whose PR updated_at predates
    # the last processed event must never supersede the current head (a
    # genuine A->B->A force-push carries a NEWER updated_at and proceeds).
    _event_at = str(_pr_payload.get("updated_at") or "") if isinstance(_pr_payload, dict) else ""
    _order_key = f"wfhead-event:{repo.lower()}:{int(pr_number)}"
    if _event_at:
        try:
            _stored_at = store.rget(_order_key) or ""
            if _stored_at and _event_at < _stored_at:
                return
        except Exception as exc:
            log.debug("workflow shadow: ordering-state read failed: %s", exc)

    base_changed = False
    if existing_head and existing_head != head_sha:
        taskmaster.supersede_on_new_head(repo, int(pr_number), head_sha, manifest_hash=manifest.context_hash)
    elif existing_head and existing_head == head_sha and base_sha:
        cur_for_base = taskmaster.current_task(repo, int(pr_number))
        prev_base = existing_base or (str(cur_for_base.base_sha or "") if cur_for_base is not None else "")
        if prev_base and prev_base != base_sha:
            base_changed = True
            try:
                taskmaster.supersede_on_base_change(
                    repo, int(pr_number), head_sha, base_sha, manifest_hash=manifest.context_hash
                )
            except TypeError:
                taskmaster.supersede_on_base_change(repo, int(pr_number), head_sha, base_sha)

    def _stage_value(rec: Any) -> str:
        stage = getattr(rec, "stage", None)
        return str(getattr(stage, "value", stage) or "")

    def _current_task_for_head() -> Any:
        try:
            current_fn = getattr(taskmaster, "current_task", None)
            if callable(current_fn):
                for args in ((repo, int(pr_number), head_sha), (repo, int(pr_number))):
                    try:
                        rec = current_fn(*args)
                    except TypeError:
                        continue
                    except Exception:
                        break
                    if rec is not None and str(getattr(rec, "head_sha", "") or "") == head_sha:
                        return rec
        except Exception as exc:
            log.debug("workflow shadow: current-task resolution failed: %s", exc)
        try:
            raw = store.rget(f"wfhead:{repo.lower()}:{int(pr_number)}")
            if not raw:
                return None
            ptr = json.loads(raw)
            if not isinstance(ptr, dict):
                return None
            ptr_task_id = str(ptr.get("task_id") or "")
            if not ptr_task_id:
                return None
            rec = None
            get_task = getattr(taskmaster, "get_task", None)
            if callable(get_task):
                rec = get_task(ptr_task_id)
            if rec is None:
                load = getattr(taskmaster, "_load", None)
                if callable(load):
                    rec = load(ptr_task_id)
            if rec is not None and str(getattr(rec, "head_sha", "") or "") == head_sha:
                return rec
        except Exception:
            return None
        return None

    task = _current_task_for_head()
    if task is None:
        task, _created = taskmaster.ensure_task(
            repo,
            int(pr_number),
            head_sha,
            manifest_hash=manifest.context_hash,
            budget_mode="BALANCED",
            tenant_id=tenant_id,
            installation_id=installation_id,
            repo_id=repo_id,
            base_sha=base_sha or None,
            budget_allocation={"mode": "BALANCED"},
        )
        if task is not None and _stage_value(task) == "SUPERSEDED":
            resolved = _current_task_for_head()
            if resolved is not None and _stage_value(resolved) != "SUPERSEDED":
                task = resolved
            else:
                return
    elif _stage_value(task) == "SUPERSEDED":
        return
    else:
        # Backfill authoritative tenancy / base_sha metadata on replacement tasks under task lock.
        meta_updates: dict[str, Any] = {}
        if tenant_id != "default" and getattr(task, "tenant_id", "default") == "default":
            meta_updates["tenant_id"] = tenant_id
        if installation_id is not None and getattr(task, "installation_id", None) is None:
            meta_updates["installation_id"] = installation_id
        if repo_id is not None and getattr(task, "repo_id", None) is None:
            meta_updates["repo_id"] = repo_id
        if base_sha and not getattr(task, "base_sha", None):
            meta_updates["base_sha"] = base_sha
        if base_changed and getattr(task, "manifest_hash", None) != manifest.context_hash:
            meta_updates["manifest_hash"] = manifest.context_hash
        if not getattr(task, "budget_mode", None):
            meta_updates["budget_mode"] = "BALANCED"
        if not getattr(task, "budget_allocation", None):
            meta_updates["budget_allocation"] = {"mode": meta_updates.get("budget_mode") or getattr(task, "budget_mode", None) or "BALANCED"}
        if meta_updates:
            try:
                if hasattr(taskmaster, "update_metadata"):
                    updated_task = taskmaster.update_metadata(task.task_id, **meta_updates)
                    if updated_task is not None:
                        task = updated_task
                else:
                    with backend.lock(f"wflock:{task.task_id}"):
                        latest = taskmaster.get_task(task.task_id) or task
                        for k, v in meta_updates.items():
                            setattr(latest, k, v)
                        latest.version += 1
                        taskmaster._save(latest)
                        task = latest
            except Exception as exc:
                log.debug("workflow: metadata backfill failed: %s", exc)

    # Persist initial TaskGraph (wfgraph:{task_id}) if not already created.
    try:
        with backend.lock(f"wfgraph-lock:{task.task_id}"):
            if TaskGraph.load(backend, task.task_id) is None:
                _build_initial_task_graph(task, base_sha=base_sha or getattr(task, "base_sha", None)).save(backend)
    except Exception as exc:
        log.debug("workflow: task graph init failed for %s (%s)", task.task_id, type(exc).__name__)

    # Live Taskmaster progression: NEW -> SNAPSHOTTING -> COLLECTING_EXTERNAL_REVIEWS / BUILDING_CONTEXT
    # unless HELIOS_WORKFLOW_SHADOW_ONLY=1 keeps tasks parked at NEW.
    if not _workflow_shadow_only() and _stage_value(task) == "NEW":
        try:
            snap_res = taskmaster.transition(
                task.task_id,
                Stage.SNAPSHOTTING,
                expected_version=int(task.version),
                reason="webhook_snapshot_started",
            )
            if isinstance(snap_res, TaskRecord):
                task = snap_res
                next_stage = (
                    Stage.COLLECTING_EXTERNAL_REVIEWS
                    if wf_scheduler.enabled()
                    else Stage.BUILDING_CONTEXT
                )
                next_res = taskmaster.transition(
                    task.task_id,
                    next_stage,
                    expected_version=int(task.version),
                    reason="workflow_live_progression",
                )
                if isinstance(next_res, TaskRecord):
                    task = next_res
                with backend.lock(f"wfgraph-lock:{task.task_id}"):
                    latest_task = taskmaster.get_task(task.task_id)
                    if (
                        latest_task is not None
                        and not latest_task.cancelled
                        and _stage_value(latest_task) != "SUPERSEDED"
                    ):
                        graph = TaskGraph.load(backend, task.task_id)
                        if graph is not None:
                            now_ts = _now_iso()
                            snap_node = graph.get("snapshot")
                            if snap_node is not None and snap_node.status is not SubTaskStatus.CANCELLED:
                                snap_node.status = SubTaskStatus.COMPLETED
                                snap_node.started_at = snap_node.started_at or now_ts
                                snap_node.completed_at = now_ts
                            active_id = (
                                "collect_external_reviews"
                                if next_stage is Stage.COLLECTING_EXTERNAL_REVIEWS
                                else "build_context"
                            )
                            active_node = graph.get(active_id)
                            if active_node is not None and active_node.status is SubTaskStatus.PLANNED:
                                active_node.status = SubTaskStatus.RUNNING
                                active_node.started_at = now_ts
                            graph.save(backend)
        except Exception as exc:
            log.debug("workflow: stage progression skipped for %s (%s)", task.task_id, type(exc).__name__)

    ledger.append_event(
        repo,
        int(pr_number),
        head_sha,
        LedgerEvent(
            event_id=f"manifest:{head_sha}",
            kind="manifest_built",
            idempotency_key=f"manifest:{head_sha}",
            payload={
                "stage": _stage_value(task) or "NEW",
                "manifest_hash": manifest.context_hash,
                "generation": int(getattr(task, "generation", 1) or 1),
                "tenant_id": str(getattr(task, "tenant_id", tenant_id) or "default"),
                "base_sha": base_sha or getattr(task, "base_sha", None) or "",
                "summary": "workflow shadow manifest built",
            },
        ),
    )
    if _event_at:
        try:
            store.rset(_order_key, _event_at, ex=30 * 24 * 3600)
        except Exception as exc:
            log.debug("workflow shadow: ordering-state write failed: %s", exc)
    # Queue external-review collection for this head (driven by _reap_loop).
    try:
        wf_scheduler.mark_pending(
            repo, int(pr_number), head_sha, risk=str(getattr(manifest, "risk_band", "") or "normal")
        )
    except Exception as exc:
        log.debug("workflow shadow: collector scheduling failed: %s", exc)
    # Submit workflow tick to Pi Durable when durable mode is enabled (skip in shadow-only mode).
    if durable.enabled() and not _workflow_shadow_only():
        try:
            durable.stage_workflow(
                task.task_id,
                {
                    "repo": repo,
                    "pr_number": int(pr_number),
                    "head_sha": head_sha,
                    "base_sha": base_sha or getattr(task, "base_sha", None) or "",
                    "tenant_id": str(getattr(task, "tenant_id", tenant_id) or "default"),
                },
            )
            durable.submit_workflow(task.task_id)
        except Exception as exc:
            log.warning("workflow: durable submit failed for %s (%s)", task.task_id, type(exc).__name__)


def _resolve_pr_head_from_store(repo: str, pr_number: int) -> str:
    """Resolve current PR head SHA from wfhead pointer or stored readiness report."""
    try:
        raw = store.rget(f"wfhead:{repo.lower()}:{int(pr_number)}")
        if raw:
            ptr = json.loads(raw)
            if isinstance(ptr, dict) and ptr.get("head_sha"):
                return str(ptr["head_sha"]).strip()
    except Exception:
        pass
    try:
        rep = merge_mod.get_stored_readiness(repo, int(pr_number))
        if isinstance(rep, dict) and rep.get("head_sha"):
            return str(rep["head_sha"]).strip()
    except Exception:
        pass
    return ""


def _own_bot_logins() -> set[str]:
    own: set[str] = {"pr-agent[bot]", "pr-agent"}
    for raw in (
        os.getenv("GITHUB_APP_SLUG") or "",
        github_app.app_slug() or "",
        github_app.hosted_slug() if hasattr(github_app, "hosted_slug") else "",
    ):
        slug = str(raw).strip().lower()
        if slug:
            own.add(slug)
            own.add(f"{slug}[bot]")
    return own


def _ingest_workflow_webhook_event(event: str, payload: dict[str, Any], res: dict[str, Any]) -> None:
    """Best-effort ingestion of external review, comment, and CI webhook events
    into Scheduler, Taskmaster, Ledger, and CI failure diagnosis."""
    if not _workflow_enabled() or not isinstance(payload, dict):
        return
    if res.get("duplicate"):
        return
    repo_obj = payload.get("repository")
    repo_ev = str(repo_obj.get("full_name") or "").strip() if isinstance(repo_obj, dict) else ""
    if not repo_ev or not dm.valid_repo(repo_ev):
        return

    try:  # cwd=backend layout
        from workflow import ci_repair as wf_ci_repair
        from workflow import scheduler as wf_scheduler
        from workflow.context import Ledger, LedgerEvent, StoreAdapter
        from workflow.taskmaster import StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow import ci_repair as wf_ci_repair  # type: ignore[no-redef]
        from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        from backend.workflow.context import Ledger, LedgerEvent, StoreAdapter  # type: ignore[no-redef]
        from backend.workflow.taskmaster import StoreTaskBackend, TaskMaster  # type: ignore[no-redef]

    action = str(payload.get("action") or "").strip().lower()
    taskmaster = TaskMaster(StoreTaskBackend(store))
    ledger = Ledger(StoreAdapter(store))

    if event in ("pull_request_review", "pull_request_review_comment", "issue_comment"):
        pr_num = 0
        head_sha = ""
        signal_row: dict[str, Any] = {}
        author_login = ""

        if event == "pull_request_review":
            pr_obj = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
            review_obj = payload.get("review") if isinstance(payload.get("review"), dict) else {}
            pr_num = _parse_positive_int(pr_obj.get("number")) or 0
            head_sha = str(
                review_obj.get("commit_id")
                or (pr_obj.get("head") or {}).get("sha")
                or ""
            ).strip()
            user_obj = review_obj.get("user") if isinstance(review_obj.get("user"), dict) else {}
            author_login = str(user_obj.get("login") or "").strip().lower()
            signal_row = {**review_obj, "source_type": "pull_request_review", "action": action or "submitted"}
        elif event == "pull_request_review_comment":
            pr_obj = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
            comment_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
            pr_num = _parse_positive_int(pr_obj.get("number")) or 0
            head_sha = str(
                comment_obj.get("commit_id")
                or comment_obj.get("original_commit_id")
                or (pr_obj.get("head") or {}).get("sha")
                or ""
            ).strip()
            user_obj = comment_obj.get("user") if isinstance(comment_obj.get("user"), dict) else {}
            author_login = str(user_obj.get("login") or "").strip().lower()
            signal_row = {**comment_obj, "source_type": "pull_request_review_comment", "action": action or "created"}
        else:  # issue_comment (PRs only)
            issue_obj = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
            if not issue_obj.get("pull_request"):
                return
            comment_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
            pr_num = _parse_positive_int(issue_obj.get("number")) or 0
            user_obj = comment_obj.get("user") if isinstance(comment_obj.get("user"), dict) else {}
            author_login = str(user_obj.get("login") or "").strip().lower()
            signal_row = {**comment_obj, "source_type": "issue_comment", "action": action or "created"}

        if not pr_num:
            return
        if author_login and author_login in _own_bot_logins():
            return
        if not head_sha:
            head_sha = _resolve_pr_head_from_store(repo_ev, pr_num)
        if not head_sha:
            return
        signal_row.setdefault("commit_id", head_sha)
        wf_scheduler.ingest_webhook_event(
            repo_ev,
            pr_num,
            head_sha,
            action or "created",
            signal_row,
            taskmaster=taskmaster,
            ledger=ledger,
        )
        return

    if event in ("check_run", "check_suite", "status"):
        head_sha = ""
        job_name = ""
        job_id = ""
        status_str = ""
        conclusion = ""
        logs_excerpt = ""
        failed = False
        pr_nums: set[int] = {int(p) for p in (res.get("prs") or []) if _parse_positive_int(p)}

        if event == "check_run":
            cr = payload.get("check_run") if isinstance(payload.get("check_run"), dict) else {}
            if merge_mod.is_own_check_run(cr):
                return
            head_sha = str(cr.get("head_sha") or "").strip()
            job_name = str(cr.get("name") or "check_run").strip()
            job_id = str(cr.get("id") or "")
            status_str = str(cr.get("status") or "").strip().lower()
            conclusion = str(cr.get("conclusion") or "").strip().lower()
            output = cr.get("output") if isinstance(cr.get("output"), dict) else {}
            logs_excerpt = "\n".join(
                str(x) for x in (output.get("title"), output.get("summary"), output.get("text")) if x
            )
            failed = status_str == "completed" and conclusion in ("failure", "timed_out", "action_required")
            for p in cr.get("pull_requests") or []:
                if isinstance(p, dict) and _parse_positive_int(p.get("number")):
                    pr_nums.add(int(p["number"]))
        elif event == "check_suite":
            cs = payload.get("check_suite") if isinstance(payload.get("check_suite"), dict) else {}
            head_sha = str(cs.get("head_sha") or "").strip()
            app_obj = cs.get("app") if isinstance(cs.get("app"), dict) else {}
            job_name = str(app_obj.get("name") or app_obj.get("slug") or "check_suite").strip()
            job_id = str(cs.get("id") or "")
            status_str = str(cs.get("status") or "").strip().lower()
            conclusion = str(cs.get("conclusion") or "").strip().lower()
            logs_excerpt = f"check_suite {job_name} concluded with {conclusion or status_str}"
            failed = status_str == "completed" and conclusion in ("failure", "timed_out", "action_required")
            for p in cs.get("pull_requests") or []:
                if isinstance(p, dict) and _parse_positive_int(p.get("number")):
                    pr_nums.add(int(p["number"]))
        else:  # status
            if merge_mod.is_own_status(payload):
                return
            head_sha = str(payload.get("sha") or "").strip()
            job_name = str(payload.get("context") or "commit_status").strip()
            job_id = str(payload.get("id") or "")
            conclusion = str(payload.get("state") or "").strip().lower()
            status_str = "completed" if conclusion != "pending" else "in_progress"
            logs_excerpt = str(payload.get("description") or "").strip()
            failed = conclusion in ("failure", "error")

        if not head_sha:
            return
        for p in events.prs_for_head(repo_ev, head_sha):
            pr_nums.add(int(p))
        if not pr_nums:
            # Also match any wfhead pointer for this repo pointing at head_sha
            try:
                for key in store.rkeys(f"wfhead:{repo_ev.lower()}:*"):
                    raw_ptr = store.rget(key)
                    if not raw_ptr:
                        continue
                    ptr = json.loads(raw_ptr)
                    if isinstance(ptr, dict) and str(ptr.get("head_sha") or "").lower() == head_sha.lower():
                        pr_part = str(key).rsplit(":", 1)[-1]
                        if _parse_positive_int(pr_part):
                            pr_nums.add(int(pr_part))
            except Exception:
                pass

        for pr_num in sorted(pr_nums):
            idem = f"ci:{event}:{job_id or job_name}:{conclusion or status_str}:{head_sha.lower()}"
            ledger.append_event(
                repo_ev,
                pr_num,
                head_sha,
                LedgerEvent(
                    event_id=idem,
                    kind="ci_check_observed",
                    idempotency_key=idem,
                    payload={
                        "event": event,
                        "job_name": job_name,
                        "job_id": job_id or None,
                        "status": status_str,
                        "conclusion": conclusion,
                        "failed": failed,
                        "summary": f"CI {job_name}: {conclusion or status_str}",
                    },
                ),
            )
            if not failed:
                continue
            cur_head = _resolve_pr_head_from_store(repo_ev, pr_num)
            if cur_head and cur_head.lower() != head_sha.lower():
                continue
            changed_files: list[str] = []
            try:
                man = ledger.load_manifest(repo_ev, pr_num, head_sha)
                if man is not None:
                    changed_files = [str(f) for f in (getattr(man, "changed_files", None) or [])]
            except Exception:
                changed_files = []
            ci_ctx = wf_ci_repair.CIFailureContext(
                job_name=job_name or event,
                job_id=job_id or None,
                head_sha=head_sha,
                logs_excerpt=logs_excerpt,
            )
            diag = wf_ci_repair.classify_ci_failure(ci_ctx, changed_files=changed_files)
            ci_key = f"wfci:{repo_ev.lower()}:{pr_num}:{head_sha.lower()}"
            store.rset_json(
                ci_key,
                {
                    "repo": repo_ev,
                    "pr_number": pr_num,
                    "head_sha": head_sha,
                    "job_name": job_name,
                    "job_id": job_id or None,
                    "conclusion": conclusion,
                    "status": "diagnosed",
                    "observed_at": _now_iso(),
                    "diagnosis": diag.model_dump(mode="json"),
                },
                ex=14 * 24 * 3600,
            )


# ---------------------------------------------------------------------------
# Webhooks
# ---------------------------------------------------------------------------


@app.post("/webhooks/github", status_code=202)
async def github_webhook(request: Request, tasks: BackgroundTasks) -> JSONResponse:
    raw = await _read_bounded_body(request)
    sig = request.headers.get("X-Hub-Signature-256")
    # Webhook secrets and App credentials may live in the cloud settings.
    await asyncio.to_thread(runtime_settings.refresh)
    event = (request.headers.get("X-GitHub-Event") or "").strip()
    delivery = (request.headers.get("X-GitHub-Delivery") or "").strip()
    sig_source = _verify_signature(raw, sig, event=event)
    if not sig_source:
        raise HTTPException(status_code=401, detail="bad webhook signature")

    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="invalid JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid payload")

    if event == "ping":
        return JSONResponse({"pong": True}, status_code=202)

    # Authoritative installation -> tenant check (fail closed on suspended/deleted
    # installations or revoked tenants; NEVER trust any tenant_id field in body).
    # Allow installation lifecycle events through so unsuspend/delete sync runs.
    if event not in ("installation", "installation_repositories"):
        _inst_obj = payload.get("installation")
        _inst_id = _parse_positive_int(_inst_obj.get("id") if isinstance(_inst_obj, dict) else None)
        if _inst_id is not None:
            _inst_rec = await asyncio.to_thread(tenancy.get_installation, _inst_id)
            if _inst_rec is not None:
                _resolved_tenant = await asyncio.to_thread(tenancy.resolve_tenant_for_installation, _inst_id)
                _revoked = await asyncio.to_thread(tenancy.is_tenant_revoked, _inst_rec.tenant_id)
                if _resolved_tenant is None or _inst_rec.status != "active" or _revoked:
                    return JSONResponse(
                        {"status": "ignored", "reason": "installation_suspended_or_revoked"},
                        status_code=202,
                    )

    if event and event != "pull_request":
        # Reviews, threads, comments, CI results, pushes, App installs: recorded
        # by the event router (activity log, readiness marker, installations).
        res = await events.route(event, payload, delivery, auth_source=sig_source)
        # Guarded Helios workflow ingestion (external review findings, late-finding
        # reopen, CI outcome ledger & failure diagnosis). Never alters webhook response.
        if event in (
            "pull_request_review",
            "pull_request_review_comment",
            "issue_comment",
            "check_run",
            "check_suite",
            "status",
        ):
            try:
                await asyncio.to_thread(_ingest_workflow_webhook_event, event, payload, res)
            except Exception as exc:
                log.debug("webhook: workflow event ingest failed (%s/%s)", event, type(exc).__name__)
        if event == "issue_comment":
            comment_obj = payload.get("comment") if isinstance(payload.get("comment"), dict) else {}
            comment_body = str(comment_obj.get("body") or "")
            if _REVIEW_CMD_RE.match(comment_body):
                res = await _handle_issue_comment_trigger(payload, res, delivery, tasks)
            elif res.get("mentions_agent") and res.get("action") == "created" and not res.get("duplicate"):
                res = await _handle_chat_mention(event, payload, res, delivery, tasks)
            else:
                res = await _handle_issue_comment_trigger(payload, res, delivery, tasks)
        elif event == "pull_request_review_comment":
            if res.get("mentions_agent") and res.get("action") == "created" and not res.get("duplicate"):
                res = await _handle_chat_mention(event, payload, res, delivery, tasks)
        elif event in ("check_suite", "check_run", "status", "pull_request_review", "pull_request_review_thread"):
            if res.get("recorded", 0) > 0 and not res.get("duplicate"):
                repo_obj = payload.get("repository")
                repo_ev = str(repo_obj.get("full_name") or "") if isinstance(repo_obj, dict) else ""
                pr_payload_obj = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
                base_obj = pr_payload_obj.get("base") if isinstance(pr_payload_obj.get("base"), dict) else {}
                ev_base_ref = str(base_obj.get("ref") or "")
                bypass = bool(event == "pull_request_review_thread" and res.get("finding_updated"))
                for pr_num in res.get("prs") or []:
                    await _schedule_readiness_recompute(
                        repo_ev, int(pr_num), tasks, bypass_debounce=bypass, base_ref=ev_base_ref
                    )
        return JSONResponse(res, status_code=202)

    pr = payload.get("pull_request")
    raw_action = payload.get("action", "")
    action = raw_action if isinstance(raw_action, str) else ""
    repository_obj = payload.get("repository")
    repo_raw = (repository_obj.get("full_name") if isinstance(repository_obj, dict) else "") or ""
    if sig_source in ("app", "unsigned") and isinstance(repo_raw, str) and _REPO_RE.fullmatch(repo_raw):
        await asyncio.to_thread(events.note_installation, payload, repo_raw)
    activity: dict[str, Any] = {}
    if isinstance(pr, dict) and pr:
        # Every PR action (closed, ready_for_review, ...) feeds the activity log,
        # including bot-authored PRs; failures never block the review path.
        try:
            activity = await events.route("pull_request", payload, delivery, auth_source=sig_source)
        except Exception as exc:
            log.warning("webhook: activity recording failed (%s)", type(exc).__name__)

    if isinstance(pr, dict) and action == "closed" and dm.valid_repo(repo_raw):
        try:
            closed_pr_num = int(pr.get("number") or 0)
        except (TypeError, ValueError):
            closed_pr_num = 0
        if closed_pr_num > 0:
            merged = bool(pr.get("merged"))
            head_obj_closed = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            closed_sha = str(head_obj_closed.get("sha") or "").strip()
            try:
                await asyncio.to_thread(
                    merge_mod.mark_pr_closed,
                    repo_raw,
                    closed_pr_num,
                    merged=merged,
                    head_sha=closed_sha,
                )
            except Exception as exc:
                log.warning("webhook: mark_pr_closed failed for %s#%d (%s)", repo_raw, closed_pr_num, type(exc).__name__)
            sibling_prs: set[int] = {
                int(p) for p in (activity.get("sibling_prs") or []) if isinstance(p, int) and p > 0
            }
            if closed_sha:
                sibling_prs.update(
                    await asyncio.to_thread(
                        merge_mod.publisher.open_siblings_for_head, repo_raw, closed_sha, closed_pr_num
                    )
                )
            for sib_pr in sorted(sibling_prs):
                await _schedule_readiness_recompute(
                    repo_raw, sib_pr, tasks, bypass_debounce=True
                )
            if merged:
                base_obj_closed = pr.get("base") if isinstance(pr.get("base"), dict) else {}
                base_ref_closed = str(base_obj_closed.get("ref") or "")
                repo_agent = await _find_repo_agent(repo_raw)
                if repo_agent is None or repo_agent.get("memory_enabled", True):
                    tasks.add_task(_bg_extract_merged_learnings, repo_raw, closed_pr_num, base_ref_closed, repo_agent)
                # Repo Wiki auto-refresh: strictly opt-in per repo
                wiki_cfg = await asyncio.to_thread(wiki_mod.get_wiki_settings, repo_raw)
                if wiki_cfg.get("enabled") and wiki_cfg.get("auto_update_on_merge"):
                    tasks.add_task(_bg_refresh_wiki_on_merge, repo_raw)

    sender = payload.get("sender")
    if isinstance(sender, dict) and sender.get("type") == "Bot":
        return JSONResponse({"skipped": "bot"}, status_code=202)

    if isinstance(pr, dict) and pr.get("draft") is True and action in ("opened", "reopened", "synchronize"):
        base_obj_draft = pr.get("base") if isinstance(pr.get("base"), dict) else {}
        base_ref_draft = str(base_obj_draft.get("ref") or "")
        if not await _drafts_allowed_for_repo(repo_raw, base_ref_draft):
            draft_body: dict[str, Any] = {"skipped": "draft"}
            if activity.get("recorded"):
                draft_body["recorded"] = activity["recorded"]
            return JSONResponse(draft_body, status_code=202)

    if not isinstance(pr, dict) or not pr or action not in VALID_PR_ACTIONS:
        if (
            isinstance(pr, dict)
            and action != "closed"
            and dm.valid_repo(repo_raw)
            and activity.get("recorded")
        ):
            for pr_num in activity.get("prs") or []:
                await _schedule_readiness_recompute(repo_raw, int(pr_num), tasks)
        body: dict[str, Any] = {"skipped": action or "no-pull_request"}
        if activity.get("recorded"):
            body["recorded"] = activity["recorded"]
        return JSONResponse(body, status_code=202)

    repository = payload.get("repository")
    repo = (repository.get("full_name") if isinstance(repository, dict) else "") or ""
    repo = repo if isinstance(repo, str) else ""
    try:
        pr_number = int(pr.get("number", 0))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="invalid pr_number")
    head = pr.get("head")
    sha = (head.get("sha") if isinstance(head, dict) else "") or ""
    sha = sha if isinstance(sha, str) else ""
    head_ref = (head.get("ref") if isinstance(head, dict) else "") or ""
    head_ref = head_ref if isinstance(head_ref, str) else ""
    base = pr.get("base")
    base_ref = (base.get("ref") if isinstance(base, dict) else "") or ""
    base_ref = base_ref if isinstance(base_ref, str) else ""
    base_sha = (base.get("sha") if isinstance(base, dict) else "") or ""
    base_sha = base_sha if isinstance(base_sha, str) else ""
    title = pr.get("title") if isinstance(pr.get("title"), str) else ""
    pr_body = pr.get("body") if isinstance(pr.get("body"), str) else ""
    pr_draft = bool(pr.get("draft", False))
    label_obj = payload.get("label")
    label = (label_obj.get("name") if isinstance(label_obj, dict) else None) if action == "labeled" else None
    label = label if isinstance(label, str) and label else None
    if action == "labeled" and not label:
        return JSONResponse({"skipped": "labeled-without-label"}, status_code=202)
    if not repo or not pr_number:
        raise HTTPException(status_code=400, detail="missing repo/pr_number")
    if not _REPO_RE.fullmatch(repo):
        raise HTTPException(status_code=400, detail="invalid repository name")
    _owner, _name = repo.split("/", 1)
    if _owner in (".", "..") or _name in (".", ".."):
        raise HTTPException(status_code=400, detail="invalid repository name")

    # Workflow shadow hook: placed before agent matching / decision-flow gate
    # so the (idempotent) shadow manifest+task is built for every valid PR
    # event, including ones that match no agent or are handled by the gate.
    # Guarded: failures are logged and never change the webhook response.
    try:
        await asyncio.to_thread(_workflow_shadow_hook, repo, pr_number, sha, base_sha, payload)
    except Exception as exc:
        log.warning("webhook: workflow shadow hook failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)

    # Resolve authoritative webhook tenant for repo + installation so restricted
    # tenant agents NEVER run on another tenant's or unbound webhook.
    _wh_inst_obj = payload.get("installation")
    _wh_inst_id = _parse_positive_int(_wh_inst_obj.get("id") if isinstance(_wh_inst_obj, dict) else None)
    _wh_repo_id = _parse_positive_int(repository.get("id") if isinstance(repository, dict) else None)
    _wh_tenant = await asyncio.to_thread(
        tenancy.resolve_tenant_for_repo, repo, repo_id=_wh_repo_id, installation_id=_wh_inst_id
    )
    if _wh_tenant is None and _wh_inst_id is not None:
        _wh_tenant = await asyncio.to_thread(tenancy.resolve_tenant_for_installation, _wh_inst_id)

    # Visual auto-trigger hook: best-effort background before/after UI
    # verification for code-changing PR actions, independent of agent matching.
    # Failures are contained inside the task and never affect the webhook response.
    # Scheduled via asyncio.create_task (NOT BackgroundTasks): Starlette runs
    # BackgroundTasks sequentially after the response, so a visual run (budget
    # up to 3600s) queued there would delay _create_runs/enqueue_dispatch at
    # ~2895/~2979 and readiness recompute. See _schedule_bg_visual_verify.
    # Bot-authored PRs are intentionally excluded from the AUTO trigger: the
    # sender-Bot early return (~2727) fires before tenant/sha/base_ref are
    # resolved, and restructuring that matching just for this hook is not
    # worth it. The manual endpoint (trigger_pull_visual_verify) remains an
    # explicit force-run for such PRs.
    if action in ("opened", "reopened", "synchronize", "ready_for_review") and sha:
        _head_repo_obj = head.get("repo") if isinstance(head, dict) else None
        _head_repo_full = _head_repo_obj.get("full_name") if isinstance(_head_repo_obj, dict) else None
        _head_repo_full = _head_repo_full if isinstance(_head_repo_full, str) and _head_repo_full else None
        if _wh_inst_id is not None and _wh_tenant is None:
            # Fail-closed (mirrors the agent path ~2828): an installation-bound
            # webhook with no resolved tenant must not run visual verification.
            log.warning(
                "visual auto-trigger skipped for %s#%s: installation %s has no resolved tenant",
                repo, pr_number, _wh_inst_id,
            )
        elif not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
            log.warning("visual auto-trigger skipped for %s#%s: invalid head sha", repo, pr_number)
        else:
            _schedule_bg_visual_verify(
                repo, pr_number, sha.lower(), _wh_tenant,
                base_ref=base_ref, head_repo=_head_repo_full,
            )

    # Load agent configs first: don't consume the debounce window for events
    # that match no agent (and scope it to the action/label + authoritative tenant).
    agent_keys = await store.arkeys(_AGENT_KEY_PATTERN)
    agent_configs = await store.arget_json_many(agent_keys)
    agents = [cfg for cfg in agent_configs if isinstance(cfg, dict)]
    matched = []
    for a in agents:
        if not _agent_matches(a, repo, action, label):
            continue
        a_tid = tenancy.agent_tenant(a)
        if _wh_tenant is not None:
            # Known authoritative tenant for this repo/installation: only match that tenant's agents
            # (or legacy default agents when the installation belongs to default).
            if a_tid != _wh_tenant:
                continue
        else:
            # Unbound/legacy webhook: never match restricted non-default tenant agents
            # unless the repo has no conflicting installation record and legacy mode is active.
            if a_tid != tenancy.DEFAULT_TENANT and _wh_inst_id is not None:
                continue
        matched.append(a)
    log.info("webhook %s #%d action=%s: %d agents, %d matched", repo, pr_number, action, len(agents), len(matched))
    if not matched:
        return JSONResponse({"accepted": True, "runs": [], "matched": 0}, status_code=202)

    # Calibrated decision layer. Idempotent on (repo, pr_number, head_sha), so a
    # desktop that wakes up later never triggers a duplicate review. Returns None
    # to continue with the legacy flow below (labeled events, layer disabled, or
    # PR files unavailable).
    code_agents = [a for a in matched if not dm.is_addon_kind(a.get("agent_kind"))]
    gate = await decision_flow.gate_webhook(
        {
            "repo": repo,
            "pr_number": pr_number,
            "sha": sha,
            "action": action,
            "label": label,
            "title": title,
            "head_ref": head_ref,
            "base_ref": base_ref,
            "base_sha": base_sha,
            "body": pr_body,
            "draft": pr_draft,
        },
        code_agents,
    ) if code_agents else None
    if gate is not None:
        matched = [a for a in matched if dm.is_addon_kind(a.get("agent_kind"))]
        if not matched:
            return JSONResponse(gate, status_code=202)

    # Debounce: one trigger per PR/action/label per 45s.
    # Keyed by head SHA so a newer push is never swallowed, while redeliveries
    # of the same event (same SHA) are still deduplicated.
    debounce_key = f"debounce:{repo}:{pr_number}:{action}:{label or ''}:{sha}"
    # Two-state claim: a short-lived "pending" lease while runs are being
    # created (lapses fast even if cleanup fails), promoted to "done" for the
    # full window only once every run record is stored.
    claim = f"pending:{uuid.uuid4().hex}"
    if not await store.arset(debounce_key, claim, ex=_CLAIM_LEASE_S, nx=True):
        state = await asyncio.to_thread(store.rget, debounce_key)
        if state == "done":
            return JSONResponse({"debounced": True}, status_code=202)
        # pending, or the lease lapsed between the two reads: ask the caller to retry
        return JSONResponse({"in_progress": True, "retry": True}, status_code=409)

    pr_ctx = PRContext(
        repo=repo,
        pr_number=pr_number,
        sha=sha,
        action=action,
        label=label,
        title=title,
        head_ref=head_ref,
        base_ref=base_ref,
        base_sha=base_sha,
        body=pr_body,
        draft=pr_draft,
        test_command=await asyncio.to_thread(_repo_test_command, repo),
    )
    run_ids: list[str] = []
    try:
        await _create_runs(matched, repo, pr_number, sha, action, pr_ctx, run_ids, tasks)
    except Exception:
        # Partial write: nothing was enqueued, so fail the records already
        # written (no stuck "queued" runs), then release the claim so GitHub's
        # retry can recreate every run.
        for rid in run_ids:
            try:
                await asyncio.to_thread(_fail_run, rid, "webhook processing aborted before dispatch")
            except Exception as exc:  # the stale-run reaper is the backstop
                log.warning("could not fail run=%s during cleanup: %s", rid, exc)
        try:
            # Only release a claim we still own (our lease may have lapsed).
            if await asyncio.to_thread(store.rget, debounce_key) == claim:
                await asyncio.to_thread(store.rdelete, debounce_key)
        except Exception as exc:
            log.warning("could not release debounce key: %s", exc)
        raise

    try:
        if await asyncio.to_thread(store.rget, debounce_key) == claim:
            await store.arset(debounce_key, "done", ex=DEBOUNCE_TTL_S)
    except Exception as exc:  # lease just lapses; worst case one duplicate set of runs
        log.warning("could not promote debounce claim: %s", exc)
    return JSONResponse({
        **(gate or {}),
        "accepted": True,
        "runs": [*(gate or {}).get("runs", []), *run_ids],
    }, status_code=202)


_CLAIM_LEASE_S = 60


async def _create_runs(matched, repo, pr_number, sha, action, pr_ctx, run_ids, tasks, extra=None) -> None:  # type: ignore[no-untyped-def]
    pending: list[tuple[dict[str, Any], str]] = []
    for agent_cfg in matched:
        # Deterministic per (event, agent): if two handlers overlap (e.g. a
        # lease expired mid-processing) they target the same record, so the
        # nx write below keeps each agent's run unique.
        ident = f"{repo}:{pr_number}:{action}:{pr_ctx.label or ''}:{sha}:{agent_cfg.get('id')}"
        run_id = hashlib.sha256(ident.encode()).hexdigest()[:12]
        record = {
            "run_id": run_id,
            "agent_id": agent_cfg.get("id"),
            "agent_kind": agent_cfg.get("agent_kind", "code"),
            "tenant_id": tenancy.agent_tenant(agent_cfg),
            "repo": repo,
            "pr_number": pr_number,
            "sha": sha,
            "action": action,
            "status": "queued",
            "created_at": _now_iso(),
            "logs": [],
        }
        if extra:
            record.update(extra)  # e.g. eval_id + the decision that produced this run
        key = f"run:{run_id}"
        if not await store.arset_json(key, record, nx=True):
            existing = await store.arget_json(key)
            if not (isinstance(existing, dict) and existing.get("status") == "failed"):
                continue  # already created (and dispatched) by another delivery
            # A previously failed/aborted attempt: exactly one overlapping
            # handler wins the per-attempt nx claim and recreates the run.
            attempt = int(existing.get("attempt", 0) or 0) + 1
            if not await store.arset(f"runretry:{run_id}:{attempt}", "1", ex=60, nx=True):
                continue
            record["attempt"] = attempt
            try:
                await store.arset_json(key, record)
            except Exception:
                # Release the attempt claim so the next delivery can retry.
                try:
                    await asyncio.to_thread(store.rdelete, f"runretry:{run_id}:{attempt}")
                except Exception as exc:
                    log.warning("could not release retry claim for run=%s: %s", run_id, exc)
                raise
        run_ids.append(run_id)
        pending.append((agent_cfg, run_id))
    # Dispatch only once every record is persisted.
    for agent_cfg, run_id in pending:
        if isinstance(tasks, _DirectTasks):
            # Inline callers are on the event loop; enqueue_dispatch may block on the durable worker's HTTP call.
            await asyncio.to_thread(enqueue_dispatch, agent_cfg, pr_ctx.model_dump(), run_id)
        else:
            tasks.add_task(enqueue_dispatch, agent_cfg, pr_ctx.model_dump(), run_id)


class _DirectTasks:
    """BackgroundTasks stand-in for non-request contexts (sweeper, escalation
    resolve): ``enqueue_dispatch`` only submits to the executor, so run it inline."""

    def add_task(self, fn, *args) -> None:  # type: ignore[no-untyped-def]
        fn(*args)


async def _dispatch_agents(agents: list[dict[str, Any]], pr: dict[str, Any], extra: dict[str, Any]) -> list[str]:
    ctx = PRContext(**pr)
    run_ids: list[str] = []
    await _create_runs(agents, ctx.repo, ctx.pr_number, ctx.sha, ctx.action, ctx, run_ids, _DirectTasks(), extra)
    return run_ids


# ---------------------------------------------------------------------------
# Agent CRUD
# ---------------------------------------------------------------------------


def _validate_restricted_targets(ctx: tenancy.TenantContext, targets: Any) -> None:
    """Restricted tenants may only bind explicit, App-installed repositories.

    Repo access derives from agent ``target_repos``, so the write path is the
    trust boundary: no ``"*"``/empty wildcards, and in GitHub App mode each
    repo must have a server-side installation record (populated from GitHub
    webhooks/listings — a fact the tenant cannot forge via this API).
    """
    if not _tenant_restricted(ctx):
        return
    cleaned = [str(t or "").strip() for t in (targets or []) if str(t or "").strip()]
    if not cleaned or "*" in cleaned:
        raise HTTPException(
            status_code=422,
            detail="restricted tenants must list explicit repositories (no empty list or '*')",
        )
    disallowed = [t for t in cleaned if not tenancy.tenant_can_claim_repo(ctx, t)]
    if disallowed:
        raise HTTPException(
            status_code=403,
            detail="repositories belong to another tenant or revoked installation: " + ", ".join(disallowed),
        )
    if github_app.auth_mode() == "app":
        missing = [t for t in cleaned if not github_app.cached_installation(t)]
        if missing:
            raise HTTPException(
                status_code=422,
                detail="install the GitHub App on these repositories first: " + ", ".join(missing),
            )


@app.post("/agents")
def create_agent(agent: AgentConfig, request: Request) -> dict[str, Any]:
    _require_auth(request)
    data = agent.model_dump()
    ctx = _tenant_ctx(request)
    if not ctx.legacy:
        data["tenant_id"] = ctx.tenant_id  # server-stamped: clients cannot spoof another tenant
    _validate_restricted_targets(ctx, data.get("target_repos"))
    # Atomic create-if-absent (nx) so concurrent creates never overwrite.
    if data["id"]:
        if not store.rset_json(f"agent:{data['id']}", data, nx=True):
            raise HTTPException(status_code=409, detail="agent id already exists")
        return data
    slug = "".join(c.lower() if c.isalnum() else "-" for c in data["name"]).strip("-") or "agent"
    for _ in range(5):
        data["id"] = f"{slug}-{uuid.uuid4().hex[:6]}"
        if store.rset_json(f"agent:{data['id']}", data, nx=True):
            return data
    raise HTTPException(status_code=409, detail="could not allocate a unique agent id")


@app.get("/agents")
def list_agents(request: Request) -> list[dict[str, Any]]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    out = _visible_agents_sync(ctx)
    out.sort(key=lambda a: str(a.get("id")))
    return out


@app.get("/agents/{agent_id}")
def get_agent(agent_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    if not _valid_agent_id(agent_id):
        raise HTTPException(status_code=400, detail="invalid agent id")
    cfg = store.rget_json(f"agent:{agent_id}")
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=404, detail="agent not found")
    if not tenancy.owns_agent(_tenant_ctx(request), _agent_v2(cfg)):
        raise HTTPException(status_code=404, detail="agent not found")
    return _agent_v2(cfg)


@app.put("/agents/{agent_id}")
def update_agent(agent_id: str, agent: AgentConfig, request: Request) -> dict[str, Any]:
    _require_auth(request)
    if not _valid_agent_id(agent_id):
        raise HTTPException(status_code=400, detail="invalid agent id")
    existing = store.rget_json(f"agent:{agent_id}")
    if not isinstance(existing, dict):
        raise HTTPException(status_code=404, detail="agent not found")
    ctx = _tenant_ctx(request)
    if not tenancy.owns_agent(ctx, _agent_v2(existing)):
        raise HTTPException(status_code=404, detail="agent not found")
    data = agent.model_dump()
    if not ctx.legacy:
        data["tenant_id"] = ctx.tenant_id  # tenant ownership is immutable via API
    # Clients that predate the v2 settings send only the v1 fields: keep the
    # stored v2 values instead of silently resetting them to defaults.
    for key in AGENT_V2_DEFAULTS:
        if key not in agent.model_fields_set and key in existing:
            data[key] = existing[key]
    _validate_restricted_targets(ctx, data.get("target_repos"))
    data["id"] = agent_id  # URL id wins
    store.rset_json(f"agent:{agent_id}", data)
    return data


@app.delete("/agents/{agent_id}")
def delete_agent(agent_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    if not _valid_agent_id(agent_id):
        raise HTTPException(status_code=400, detail="invalid agent id")
    existing = store.rget_json(f"agent:{agent_id}")
    if isinstance(existing, dict) and not tenancy.owns_agent(_tenant_ctx(request), _agent_v2(existing)):
        raise HTTPException(status_code=404, detail="agent not found")
    if store.rdelete(f"agent:{agent_id}") == 0:
        # Memory fallback returns 1/0; SDK/REST path too. Missing -> 404.
        if not isinstance(store.rget_json(f"agent:{agent_id}"), dict):
            raise HTTPException(status_code=404, detail="agent not found")
    return {"deleted": agent_id}


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


def _run_visible(ctx: tenancy.TenantContext, rec: dict[str, Any], tenant_agents: list[dict[str, Any]]) -> bool:
    if not _tenant_restricted(ctx):
        return True
    owner = str(rec.get("tenant_id") or "")
    if owner:
        return owner == ctx.tenant_id
    # Legacy runs predate tenant stamping: visible only when the repo is
    # enabled for this tenant (or the tenant has no repo restrictions yet).
    return tenancy.repo_allowed(ctx, str(rec.get("repo") or ""), tenant_agents)


@app.get("/runs")
def list_runs(request: Request, limit: int = Query(default=50, ge=1, le=500)) -> list[dict[str, Any]]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    keys = store.rkeys("run:*")
    records = store.rget_json_many(keys)
    out = [rec for rec in records if isinstance(rec, dict)]
    if _tenant_restricted(ctx):
        agents = _visible_agents_sync(ctx)
        out = [rec for rec in out if _run_visible(ctx, rec, agents)]
    out.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return out[:limit]


@app.get("/runs/{run_id}")
def get_run(run_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    rec = store.rget_json(f"run:{run_id}")
    if not isinstance(rec, dict):
        raise HTTPException(status_code=404, detail="run not found")
    ctx = _tenant_ctx(request)
    if _tenant_restricted(ctx) and not _run_visible(ctx, rec, _visible_agents_sync(ctx)):
        raise HTTPException(status_code=404, detail="run not found")
    return rec


@app.post("/runs/{run_id}/approve")
def approve_run(run_id: str, request: Request, body: ApproveBody = Body(default_factory=ApproveBody)) -> dict[str, Any]:
    _require_auth(request)
    rec = store.rget_json(f"run:{run_id}")
    if not isinstance(rec, dict):
        raise HTTPException(status_code=404, detail="run not found")
    ctx = _tenant_ctx(request)
    if _tenant_restricted(ctx) and not _run_visible(ctx, rec, _visible_agents_sync(ctx)):
        raise HTTPException(status_code=404, detail="run not found")
    if rec.get("status") != "queued":
        raise HTTPException(status_code=409, detail="only queued runs can be approved")
    rec["status"] = "approved"
    rec["approved_by"] = body.approved_by
    rec["approved_at"] = _now_iso()
    store.rset_json(f"run:{run_id}", rec)
    return rec


# ---------------------------------------------------------------------------
# PR activity (recorded by the event router; input to merge readiness)
# ---------------------------------------------------------------------------


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/activity")
def pr_activity(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    _require_auth(request)
    repo = f"{owner}/{name}"
    if not _REPO_RE.fullmatch(repo) or owner in (".", "..") or name in (".", ".."):
        raise HTTPException(status_code=400, detail="invalid repository name")
    if pr_number <= 0:
        raise HTTPException(status_code=400, detail="invalid pr_number")
    return {
        "repo": repo,
        "pr_number": pr_number,
        "readiness_stale": events.is_dirty(repo, pr_number),
        "activity": events.pr_activity(repo, pr_number, limit),
    }


# ---------------------------------------------------------------------------
# 1-click configuration: status + connectivity tests (never leaks secrets)
# ---------------------------------------------------------------------------


class ConfigTestBody(BaseModel):
    provider: str = Field(
        description="One of: github, redis, vercel, upstash_box, codesandbox, openrouter, commandcode, opencode_go, opencode_zen"
    )


def _configured(value: str | None, min_len: int = 1) -> bool:
    return bool(value and len(value.strip()) >= min_len)


@app.get("/config/status")
def config_status(request: Request) -> dict[str, Any]:
    """Which providers are configured. Returns booleans/mode only — never secret values."""
    _require_auth(request)
    runtime_settings.refresh()
    vercel_token = os.getenv("VERCEL_TOKEN", "") or os.getenv("VERCEL_API_TOKEN", "")
    cloud = runtime_settings.describe()
    return {
        "settings": {
            "persistent": cloud["persistent"],
            "encryption": cloud["encryption"],
            "cloud_keys": cloud["cloud_keys"],
            "errors": cloud["errors"],
        },
        "github": {
            "webhook_secret_set": _configured(_get_webhook_secret()),
            "token_set": _configured(os.getenv("GITHUB_TOKEN", "")),
            "app_configured": github_app.app_configured(),
            "app_webhook_secret_set": _configured(os.getenv("GITHUB_APP_WEBHOOK_SECRET", "")),
            "app_slug": github_app.app_slug() or None,
            "auth_mode": github_app.auth_mode(),
            "events": events.handled_events(),
        },
        "redis": {
            "configured": store.redis_configured(),
            "mode": store.backend_mode(),
            "source": store.redis_source(),
        },
        "upstash_box": {
            "configured": _configured(os.getenv("UPSTASH_BOX_API_KEY", ""), min_len=8),
        },
        "vercel": {
            "configured": _configured(vercel_token, min_len=8),
            "team_set": _configured(os.getenv("VERCEL_TEAM_ID", "")),
        },
        "codesandbox": {
            "configured": _configured(
                os.getenv("CODESANDBOX_API_TOKEN", "")
                or os.getenv("CODESANDBOX_TOKEN", "")
                or os.getenv("CSB_API_KEY", ""),
                min_len=8,
            ),
            "team_set": _configured(os.getenv("CODESANDBOX_TEAM_ID", "")),
            "exec_enabled": (os.getenv("HELIOS_CODESANDBOX_EXEC", "").strip() == "1"),
        },
        "sandbox_default_provider": (os.getenv("SANDBOX_DEFAULT_PROVIDER", "") or "auto").strip().lower(),
        "openrouter": {
            "configured": _configured(os.getenv("OPENROUTER_API_KEY", ""), min_len=8),
        },
        "commandcode": {
            "configured": _configured(llm_key_for("commandcode")[0], min_len=8),
        },
        "opencode_go": {
            "configured": _configured(llm_key_for("opencode_go")[0], min_len=8),
        },
        "opencode_zen": {
            "configured": _configured(llm_key_for("opencode_zen")[0], min_len=8),
        },
        "doctor": doctor.diagnose(),
        "llm_provider": _get_llm_provider(),
        "model": _get_llm_model(),
        "auth_required": bool(_get_api_token()),
        "allowed_origins": ALLOWED_ORIGINS,
    }


async def _test_github_app() -> dict[str, Any]:
    """Live check of the GitHub App credentials (``GET /app`` with the App JWT)."""

    if not github_app.app_configured():
        return {"configured": False, "ok": None, "details": "GITHUB_APP_ID / private key not set"}
    try:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {github_app.app_jwt()}",
        }
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get("https://api.github.com/app", headers=headers)
        if resp.status_code == 200:
            data = resp.json() or {}
            if data.get("slug"):
                github_app.remember_app_slug(data.get("slug"))
            return {
                "configured": True, "ok": True, "slug": data.get("slug"),
                "installations": data.get("installations_count"),
                "details": f"App '{data.get('slug', '?')}' authenticated",
            }
        return {"configured": True, "ok": False, "details": f"App JWT rejected (HTTP {resp.status_code})"}
    except github_app.GitHubAppError as exc:
        return {"configured": True, "ok": False, "details": str(exc)}
    except Exception as exc:
        return {"configured": True, "ok": False, "details": f"GitHub API unreachable ({type(exc).__name__})"}


async def _test_github() -> dict[str, Any]:
    result = await _test_github_pat()
    app_check = await _test_github_app()
    result["app"] = app_check
    if app_check.get("configured"):
        # A configured App must itself work (a webhook secret alone used to make
        # this pass); a PAT that is present must not be rejected either.
        result["ok"] = bool(app_check.get("ok")) and result.get("token_valid") is not False
        result["configured"] = True
        result["details"] = f"{result['details']}; {app_check['details']}"
    return result


async def _test_github_pat() -> dict[str, Any]:

    secret_set = _configured(_get_webhook_secret())
    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        return {
            "provider": "github",
            "ok": secret_set,
            "configured": secret_set,
            "details": "webhook secret set; no GITHUB_TOKEN to live-check"
            if secret_set
            else "GITHUB_WEBHOOK_SECRET and GITHUB_TOKEN both missing",
            "webhook_secret_set": secret_set,
            "token_valid": None,
        }
    try:
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get(
                "https://api.github.com/user",
                headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
            )
        if resp.status_code == 200:
            login = (resp.json() or {}).get("login", "?")
            return {
                "provider": "github", "ok": True, "configured": True,
                "details": f"token valid (login: {login}); webhook secret "
                + ("set" if secret_set else "MISSING"),
                "webhook_secret_set": secret_set, "token_valid": True, "login": login,
            }
        if resp.status_code in (401, 403):
            return {
                "provider": "github", "ok": False, "configured": True,
                "details": f"token rejected by GitHub API (HTTP {resp.status_code})",
                "webhook_secret_set": secret_set, "token_valid": False,
            }
        return {
            "provider": "github", "ok": False, "configured": True,
            "details": f"GitHub API unexpected HTTP {resp.status_code}",
            "webhook_secret_set": secret_set, "token_valid": None,
        }
    except Exception as exc:
        return {
            "provider": "github", "ok": False, "configured": True,
            "details": f"GitHub API unreachable ({type(exc).__name__})",
            "webhook_secret_set": secret_set, "token_valid": None,
        }


async def _test_redis() -> dict[str, Any]:
    import time

    started = time.monotonic()
    mode = store.backend_mode()
    source = store.redis_source()
    configured = store.redis_configured()
    error_type = ""
    try:
        ping_ok = await asyncio.to_thread(store.ping)
    except Exception as exc:  # defensive: ping() normally never raises
        ping_ok = False
        error_type = type(exc).__name__
    ms = round((time.monotonic() - started) * 1000)
    target = f"mode={mode}" + (f", source={source}" if source else "")
    if not configured:
        return {
            "provider": "redis", "ok": False, "configured": False,
            "details": f"Redis not configured ({ms} ms, {target}); using in-memory store",
            "mode": mode, "source": source, "latency_ms": ms,
        }
    if ping_ok:
        return {
            "provider": "redis", "ok": True, "configured": True,
            "details": f"Redis ping ok ({ms} ms, {target})",
            "mode": mode, "source": source, "latency_ms": ms,
        }
    hint = "check REDIS_URL connectivity" if source == "REDIS_URL" else "check Upstash connectivity"
    return {
        "provider": "redis", "ok": False, "configured": True,
        "details": f"Redis ping failed ({error_type or 'unavailable'}, {target}); {hint}",
        "mode": mode, "source": source, "latency_ms": ms,
    }


async def _test_vercel() -> dict[str, Any]:

    token = (os.getenv("VERCEL_TOKEN", "") or os.getenv("VERCEL_API_TOKEN", "")).strip()
    if not _configured(token, min_len=8):
        return {
            "provider": "vercel", "ok": False, "configured": False,
            "details": "VERCEL_TOKEN missing — add it on the Integrations card",
        }
    params: dict[str, str] = {}
    team_id = os.getenv("VERCEL_TEAM_ID", "").strip()
    if team_id:
        params["teamId"] = team_id
    try:
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get(
                "https://api.vercel.com/v2/user",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
        if resp.status_code == 200:
            data = resp.json() or {}
            user = (data.get("user") or {}).get("username") or data.get("username") or "?"
            return {
                "provider": "vercel", "ok": True, "configured": True,
                "details": f"Vercel token valid (user: {user})", "user": user,
            }
        if resp.status_code in (401, 403):
            return {
                "provider": "vercel", "ok": False, "configured": True,
                "details": f"Vercel token rejected (HTTP {resp.status_code}) — check/rotate it",
            }
        return {
            "provider": "vercel", "ok": False, "configured": True,
            "details": f"Vercel API unexpected HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "provider": "vercel", "ok": False, "configured": True,
            "details": f"Vercel API unreachable ({type(exc).__name__})",
        }


async def _test_upstash_box() -> dict[str, Any]:

    key = os.getenv("UPSTASH_BOX_API_KEY", "").strip()
    if not _configured(key, min_len=8):
        return {
            "provider": "upstash_box", "ok": False, "configured": False,
            "details": "UPSTASH_BOX_API_KEY missing — add it on the Integrations card",
        }
    # Non-destructive probe. Only a 2xx proves the key/endpoint work; never
    # report healthy just because the host answered with 404/405.
    # Never sends the key anywhere except the Box API over TLS, never echoes it.
    last_status: int | None = None
    async with gh_http.client(timeout=10.0) as client:
        for url in ("https://api.upstash.com/v2/box", "https://api.upstash.com/v2/boxes"):
            resp = None
            try:
                resp = await client.get(url, headers={"Authorization": f"Bearer {key}"})
            except Exception as exc:
                log.debug("upstash box probe %s failed: %s", url, exc)
            if resp is None:
                continue  # try the next endpoint, else report offline
            last_status = resp.status_code
            if 200 <= resp.status_code < 300:
                return {
                    "provider": "upstash_box", "ok": True, "configured": True,
                    "details": f"Box API reachable ({url} HTTP {resp.status_code}), key accepted",
                }
            if resp.status_code in (401, 403):
                return {
                    "provider": "upstash_box", "ok": False, "configured": True,
                    "details": "Box API rejected the key (HTTP 401/403) — check/rotate it",
                }
    if last_status is not None:
        return {
            "provider": "upstash_box", "ok": False, "configured": True,
            "details": f"Box API answered HTTP {last_status} but no probe endpoint "
            "confirmed the key; check the Box API path/key",
            "reachable": True,
        }
    return {
        "provider": "upstash_box", "ok": False, "configured": True,
        "details": "key present (format ok); Box API not reachable from here — "
        "run Status on the Upstash Box card for a live check",
        "reachable": False,
    }


async def _test_codesandbox() -> dict[str, Any]:
    """CodeSandbox connectivity check.

    CodeSandbox has no documented lightweight REST "whoami" endpoint (exec and
    user APIs are SDK-only), so this mirrors the Upstash Box probe: a token
    missing/short is reported unconfigured; otherwise a non-destructive GET
    probe decides. Only a 2xx proves the token works; 401/403 means rejected;
    any other answer means reachable-but-unconfirmed (never healthy by guess).
    """

    try:
        from sandboxes.providers_codesandbox import codesandbox_api_base, codesandbox_token
    except ImportError:  # pragma: no cover - repo-root layout
        from backend.sandboxes.providers_codesandbox import codesandbox_api_base, codesandbox_token  # type: ignore[no-redef]

    token = codesandbox_token()
    if not _configured(token, min_len=8):
        return {
            "provider": "codesandbox", "ok": False, "configured": False,
            "details": "CODESANDBOX_API_TOKEN missing — add it in Settings → External sandboxes",
        }
    base = codesandbox_api_base()
    last_status: int | None = None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with gh_http.client(timeout=10.0) as client:
        for url in (f"{base}/sandboxes", f"{base}/users/me"):
            resp = None
            try:
                resp = await client.get(url, headers=headers)
            except Exception as exc:
                log.debug("codesandbox probe %s failed: %s", url, exc)
            if resp is None:
                continue
            last_status = resp.status_code
            if 200 <= resp.status_code < 300:
                return {
                    "provider": "codesandbox", "ok": True, "configured": True,
                    "details": f"CodeSandbox API reachable ({url} HTTP {resp.status_code}), token accepted",
                }
            if resp.status_code in (401, 403):
                return {
                    "provider": "codesandbox", "ok": False, "configured": True,
                    "details": "CodeSandbox API rejected the token (HTTP 401/403) — check/rotate it",
                }
    if last_status is not None:
        return {
            "provider": "codesandbox", "ok": False, "configured": True,
            "details": f"CodeSandbox API answered HTTP {last_status} but no probe endpoint "
            "confirmed the token (CodeSandbox exposes no REST whoami); sandbox creation is "
            "verified on first use",
            "reachable": True,
        }
    return {
        "provider": "codesandbox", "ok": False, "configured": True,
        "details": "token present (format ok); CodeSandbox API not reachable from here",
        "reachable": False,
    }


async def _test_openrouter() -> dict[str, Any]:

    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not _configured(key, min_len=8):
        return {
            "provider": "openrouter", "ok": False, "configured": False,
            "details": "OPENROUTER_API_KEY missing — add it on the Integrations card",
        }
    try:
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {key}"},
            )
        if resp.status_code == 200:
            return {
                "provider": "openrouter", "ok": True, "configured": True,
                "details": "OpenRouter key valid",
            }
        if resp.status_code in (401, 403):
            return {
                "provider": "openrouter", "ok": False, "configured": True,
                "details": f"OpenRouter key rejected (HTTP {resp.status_code})",
            }
        return {
            "provider": "openrouter", "ok": False, "configured": True,
            "details": f"OpenRouter API unexpected HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "provider": "openrouter", "ok": False, "configured": True,
            "details": f"OpenRouter API unreachable ({type(exc).__name__})",
        }


async def _test_openai_compatible(provider: str, models_url: str) -> dict[str, Any]:

    label = LLM_PROVIDERS[provider]["label"]
    envs = " or ".join(LLM_PROVIDERS[provider]["key_envs"])
    key, _ = llm_key_for(provider)
    if not _configured(key, min_len=8):
        return {
            "provider": provider, "ok": False, "configured": False,
            "details": f"{envs} missing — add it on the Integrations card",
        }
    try:
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get(
                models_url,
                headers={"Authorization": f"Bearer {key}"},
            )
        if resp.status_code == 200:
            return {
                "provider": provider, "ok": True, "configured": True,
                "details": f"{label} key valid",
            }
        if resp.status_code in (401, 403):
            return {
                "provider": provider, "ok": False, "configured": True,
                "details": f"{label} key rejected (HTTP {resp.status_code})",
            }
        return {
            "provider": provider, "ok": False, "configured": True,
            "details": f"{label} API unexpected HTTP {resp.status_code}",
        }
    except Exception as exc:
        return {
            "provider": provider, "ok": False, "configured": True,
            "details": f"{label} API unreachable ({type(exc).__name__})",
        }


async def _test_commandcode() -> dict[str, Any]:
    return await _test_openai_compatible("commandcode", "https://api.commandcode.ai/provider/v1/models")


async def _test_opencode_go() -> dict[str, Any]:
    return await _test_openai_compatible("opencode_go", "https://opencode.ai/inference/go/v1/models")


async def _test_opencode_zen() -> dict[str, Any]:
    """Zen's model list is public, so validate the key with a tiny real completion."""

    provider = "opencode_zen"
    label = LLM_PROVIDERS[provider]["label"]
    envs = " or ".join(LLM_PROVIDERS[provider]["key_envs"])
    key, _ = llm_key_for(provider)
    if not _configured(key, min_len=8):
        return {
            "provider": provider, "ok": False, "configured": False,
            "details": f"{envs} missing — paste your OpenCode API key on the Settings page",
        }
    model = _get_llm_model() if _get_llm_provider() == provider else LLM_PROVIDERS[provider]["default_model"]
    url, extra_headers, send_model = llm_chat_request(provider, model, "config/test", 0)
    payload = adapt_llm_payload(
        url,
        {
            "model": send_model,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            "max_tokens": 64,
        },
    )
    try:
        async with gh_http.client(timeout=45.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", **extra_headers},
                json=payload,
            )
    except Exception as exc:
        return {
            "provider": provider, "ok": False, "configured": True,
            "details": f"{label} API unreachable ({type(exc).__name__})",
        }
    if resp.status_code == 200:
        return {
            "provider": provider, "ok": True, "configured": True,
            "details": f"{label} key valid — {send_model} responded",
        }
    if resp.status_code in (401, 403):
        return {
            "provider": provider, "ok": False, "configured": True,
            "details": f"{label} key rejected (HTTP {resp.status_code})",
        }
    snippet = _sanitize_error_snippet(resp, key, max_chars=120)
    hint = " (free quota used up — try again later)" if resp.status_code == 429 else ""
    return {
        "provider": provider, "ok": False, "configured": True,
        "details": f"{label} model {send_model} returned HTTP {resp.status_code}{hint}"
        + (f": {snippet}" if snippet else ""),
    }


class SettingsBody(BaseModel):
    values: dict[str, str | None] = Field(
        description="Setting name -> new value. null or an empty string removes the stored value."
    )


@app.get("/config/settings")
def get_cloud_settings(request: Request) -> dict[str, Any]:
    """Provider/model and which secrets are saved in the cloud. Secret values are never returned."""
    _require_auth(request)
    runtime_settings.refresh(force=True)
    return runtime_settings.describe()


@app.put("/config/settings")
def put_cloud_settings(body: SettingsBody, request: Request) -> dict[str, Any]:
    """Save provider, model, API keys and GitHub App credentials to the cloud backend.

    Stored in the shared store (secrets encrypted) and applied immediately: no
    redeploy or restart is needed. Platform-operator only in multi-tenant mode.
    """
    _require_auth(request)
    ctx = _require_admin(request)
    if _tenant_restricted(ctx):
        raise HTTPException(status_code=403, detail="platform operator privileges required for global settings")
    # An encryption key alone must not open anonymous writes: with no API token the
    # route is open, so only non-secret settings may be changed.
    if not _get_api_token() and any(k in runtime_settings.SECRET_KEYS for k in body.values):
        raise HTTPException(status_code=409, detail="set BACKEND_API_TOKEN on the backend before saving secrets to it")
    try:
        return runtime_settings.update(dict(body.values))
    except runtime_settings.SettingsNotReady as exc:
        raise HTTPException(status_code=409, detail=str(exc))  # backend cannot store secrets yet
    except runtime_settings.SettingsError as exc:
        raise HTTPException(status_code=422, detail=str(exc))  # bad input


class WebhookFixBody(BaseModel):
    base_url: str = Field(description="Public https base URL of this backend, e.g. https://app.fastapicloud.dev")


@app.get("/github-app/health")
async def github_app_health(request: Request) -> dict[str, Any]:
    """Live check of the GitHub App: credentials, permissions, events, webhook URL, installations."""
    _require_auth(request)
    await asyncio.to_thread(runtime_settings.refresh)
    res = await github_app.health()
    ctx = _tenant_ctx(request)
    if _tenant_restricted(ctx) and isinstance(res, dict):
        insts = await asyncio.to_thread(tenancy.list_tenant_installations, ctx.tenant_id)
        allowed_ids = {rec.installation_id for rec in insts if rec.status == "active"}
        filtered = [
            item for item in (res.get("installations") or [])
            if isinstance(item, dict) and _parse_positive_int(item.get("id")) in allowed_ids
        ]
        res = dict(res)
        res["installations"] = filtered
        res["installation_count"] = len(filtered)
        res.pop("webhook_url", None)
    return res


@app.get("/github-app/repositories")
async def github_app_repositories(request: Request) -> dict[str, Any]:
    """Repositories the GitHub App can access (tenant-scoped for restricted tenants) plus the URL to add more."""
    _require_auth(request)
    await asyncio.to_thread(runtime_settings.refresh)
    ctx = _tenant_ctx(request)
    if _tenant_restricted(ctx):
        insts = await asyncio.to_thread(tenancy.list_tenant_installations, ctx.tenant_id)
        allowed_ids = {rec.installation_id for rec in insts if rec.status == "active"}
        return await github_app.list_repositories_for_installations(allowed_ids)
    return await github_app.list_repositories()


@app.post("/github-app/webhook")
async def github_app_fix_webhook(body: WebhookFixBody, request: Request) -> dict[str, Any]:
    """Point the App's webhook at this backend (platform-operator only in multi-tenant mode)."""
    _require_auth(request)
    ctx = _require_admin(request)
    if _tenant_restricted(ctx):
        raise HTTPException(status_code=403, detail="platform operator privileges required to modify app webhook")
    await asyncio.to_thread(runtime_settings.refresh)
    if not github_app.app_configured():
        raise HTTPException(status_code=409, detail="GitHub App credentials are not set on the backend")
    try:
        return await github_app.set_webhook_url(body.base_url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except github_app.GitHubAppError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


class AutoConfigureAppBody(BaseModel):
    base_url: str | None = None
    force_webhook: bool = False
    enable_repos: bool = False


@app.post("/github-app/auto-configure")
async def github_app_auto_configure(
    request: Request,
    body: AutoConfigureAppBody = Body(default_factory=AutoConfigureAppBody),
) -> dict[str, Any]:
    """Automatically verify GitHub App health, fix webhook URL if needed, discover
    installed repositories, and attach them to a default reviewer agent."""
    _require_auth(request)
    await asyncio.to_thread(runtime_settings.refresh)
    health = await github_app.health()
    if not health.get("configured"):
        return {
            "configured": False,
            "ok": False,
            "slug": None,
            "name": None,
            "webhook_fixed": False,
            "webhook_url": None,
            "agent_created": False,
            "agent_name": None,
            "installed_count": 0,
            "newly_enabled": [],
            "total_enabled": 0,
            "install_url": None,
            "problems": health.get("problems") or ["GitHub App credentials are not set on the backend"],
        }

    _ctx = _tenant_ctx(request)
    problems: list[str] = []
    webhook_fixed = False
    webhook_url = str(health.get("webhook_url") or "")
    target_base = (body.base_url or "").strip()
    is_placeholder = (not webhook_url) or ("example.com" in webhook_url) or (not webhook_url.startswith("https://"))
    if not _tenant_restricted(_ctx) and target_base and (
        is_placeholder or (body.force_webhook and webhook_url != f"{target_base.rstrip('/')}/webhooks/github")
    ):
        try:
            fixed = await github_app.set_webhook_url(target_base)
            webhook_url = str(fixed.get("url") or webhook_url)
            webhook_fixed = True
        except (ValueError, github_app.GitHubAppError) as exc:
            problems.append(str(exc))

    if _tenant_restricted(_ctx):
        insts = await asyncio.to_thread(tenancy.list_tenant_installations, _ctx.tenant_id)
        allowed_ids = {rec.installation_id for rec in insts if rec.status == "active"}
        repos_info = await github_app.list_repositories_for_installations(allowed_ids)
    else:
        repos_info = await github_app.list_repositories()
    installed = [r for r in (repos_info.get("repositories") or []) if isinstance(r, dict)]
    problems.extend(repos_info.get("problems") or [])

    sync_out: dict[str, Any] = {"agent_created": False, "agent_name": None, "newly_enabled": [], "total_enabled": 0}
    if body.enable_repos:
        non_archived = [
            str(r.get("full_name") or "")
            for r in installed
            if not r.get("archived") and r.get("full_name")
        ]
        sync_out = await asyncio.to_thread(
            events.sync_installed_repos_to_agents,
            non_archived,
            [],
            # Legacy/default callers keep the historical unscoped sync.
            tenant_id=None if _ctx.legacy or _ctx.tenant_id == "default" else _ctx.tenant_id,
        )

    if webhook_fixed:
        health = await github_app.health()

    all_problems = list(dict.fromkeys([*(health.get("problems") or []), *problems]))
    return {
        "configured": True,
        "ok": len(all_problems) == 0,
        "slug": health.get("slug"),
        "name": health.get("name"),
        "webhook_fixed": webhook_fixed,
        "webhook_url": health.get("webhook_url") or webhook_url or None,
        "agent_created": bool(sync_out.get("agent_created")),
        "agent_name": sync_out.get("agent_name"),
        "installed_count": len(installed),
        "newly_enabled": list(sync_out.get("newly_enabled") or []),
        "total_enabled": int(sync_out.get("total_enabled") or 0),
        "install_url": repos_info.get("install_url"),
        "problems": all_problems,
    }


@app.post("/config/test")
async def config_test(body: ConfigTestBody, request: Request) -> dict[str, Any]:
    """Live connectivity check for one provider. Never returns secret values."""
    _require_auth(request)
    provider = (body.provider or "").strip().lower()
    if provider == "github":
        return await _test_github()
    if provider == "redis":
        return await _test_redis()
    if provider == "vercel":
        return await _test_vercel()
    if provider in ("upstash_box", "upstash-box", "box"):
        return await _test_upstash_box()
    if provider in ("codesandbox", "code-sandbox"):
        return await _test_codesandbox()
    if provider == "openrouter":
        return await _test_openrouter()
    if provider == "commandcode":
        return await _test_commandcode()
    if provider == "opencode_go":
        return await _test_opencode_go()
    if provider == "opencode_zen":
        return await _test_opencode_zen()
    raise HTTPException(
        status_code=400,
        detail="unknown provider (use: github, redis, vercel, upstash_box, codesandbox, openrouter, commandcode, opencode_go, opencode_zen)",
    )


# ---------------------------------------------------------------------------
# SSE event stream
# ---------------------------------------------------------------------------


@app.post("/events/ticket")
def events_ticket(request: Request) -> dict[str, Any]:
    """Mint a 60s single-use ticket in Redis for EventSource (multi-worker safe, tenant-bound)."""
    _require_auth(request)
    ctx = _tenant_ctx(request)
    ticket = uuid.uuid4().hex + uuid.uuid4().hex
    payload = json.dumps({
        "tenant_id": ctx.tenant_id,
        "role": ctx.role,
        "user_id": ctx.user_id,
        "legacy": ctx.legacy,
    })
    store.rset(_stream_ticket_key(ticket), payload, ex=_STREAM_TICKET_TTL_S)
    return {"ticket": ticket, "expires_in": _STREAM_TICKET_TTL_S}


def _digest(rec: dict[str, Any]) -> str:
    """Fixed-size fingerprint so open streams don't retain whole run records."""
    return hashlib.sha1(json.dumps(rec, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


@app.get("/events/stream")
async def events_stream(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
) -> StreamingResponse:
    """SSE stream: replay recent runs on connect, then push new/updated runs live.

    Auth: if BACKEND_API_TOKEN is set, requires `Authorization: Bearer <token>`
    or a single-use `?ticket=<ticket>` from POST /events/ticket (EventSource
    cannot set headers). Strictly tenant-filtered for restricted tenants.
    """
    ok, ticket_ctx = _auth_ok_with_stream_ctx(request, allow_query_token=True)
    if not ok:
        raise HTTPException(status_code=401, detail="invalid or missing API token")
    stream_ctx = ticket_ctx if ticket_ctx is not None else _tenant_ctx(request)

    async def _visible_recs(records: list[Any]) -> list[dict[str, Any]]:
        if not _tenant_restricted(stream_ctx):
            return [rec for rec in records if isinstance(rec, dict)]
        vis_agents = await asyncio.to_thread(_visible_agents_sync, stream_ctx)
        return [
            rec for rec in records
            if isinstance(rec, dict) and _run_visible(stream_ctx, rec, vis_agents)
        ]

    async def gen():  # type: ignore[no-untyped-def]
        snapshots: dict[str, str] = {}
        # 1. Seed snapshots with visible runs so the first poll only emits real
        # changes, then replay just the most recent `limit` records.
        try:
            keys = await store.arkeys("run:*")
            records = await store.arget_json_many(keys)
            recs = await _visible_recs(records)
            recs.sort(key=lambda r: str(r.get("created_at", "")))
            for rec in recs:
                rid = str(rec.get("run_id", ""))
                if rid:
                    snapshots[rid] = _digest(rec)
            for rec in recs[-limit:]:
                blob = json.dumps(rec, separators=(",", ":"))
                yield f"data: {blob}\n\n"
        except Exception as exc:
            log.warning("sse replay failed: %s", exc)
        # 2. Live updates: push new runs AND status/log changes to visible runs.
        while True:
            try:
                keys = await store.arkeys("run:*")
                records = await store.arget_json_many(keys)
                vis_agents = (
                    await asyncio.to_thread(_visible_agents_sync, stream_ctx)
                    if _tenant_restricted(stream_ctx)
                    else None
                )
                changed: list[dict[str, Any]] = []
                live_ids: set[str] = set()
                for k, rec in zip(keys, records):
                    if not isinstance(rec, dict):
                        continue
                    if vis_agents is not None and not _run_visible(stream_ctx, rec, vis_agents):
                        continue
                    rid = str(rec.get("run_id", "") or k.split("run:", 1)[-1])
                    live_ids.add(rid)
                    digest = _digest(rec)
                    if snapshots.get(rid) != digest:
                        snapshots[rid] = digest
                        changed.append(rec)
                # Keep the snapshot map bounded by the records that still exist.
                for stale in set(snapshots) - live_ids:
                    snapshots.pop(stale, None)
                for rec in sorted(changed, key=lambda r: str(r.get("created_at", ""))):
                    yield f"data: {json.dumps(rec, separators=(',', ':'))}\n\n"
                if not changed:
                    yield ": ping\n\n"
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.warning("sse poll failed: %s", exc)
                yield ": ping\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Quota / health
# ---------------------------------------------------------------------------


@app.get("/quota")
def quota(request: Request) -> dict[str, Any]:
    _require_auth(request)
    limit = _get_quota_limit()
    ym = datetime.now(timezone.utc).strftime("%Y-%m")

    def _used(key: str) -> float:
        try:
            val = store.rget(key)
            return float(val) if val is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    ub = _used(f"quota:upstash_box:{ym}")
    vs = _used(f"quota:vercel_sandbox:{ym}")
    cs = _used(f"quota:codesandbox:{ym}")
    return {
        "upstash_box": {"used": ub, "limit": limit, "remaining": max(0, limit - ub)},
        "vercel_sandbox": {"used": vs, "limit": limit, "remaining": max(0, limit - vs)},
        "codesandbox": {"used": cs, "limit": limit, "remaining": max(0, limit - cs)},
        "total_limit": limit * 3,
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    # Report the last applied settings; the lifespan refreshes them outside the probe.
    return {
        "ok": True,
        "store": store.backend_mode(),
        "redis_source": store.redis_source(),
        "model": _get_llm_model(),
        "durable": {"enabled": durable.enabled()},
        "github": _github_budget_summary(),
    }


def _github_budget_summary() -> dict[str, Any]:
    snap = gh_http.snapshot()
    return {"cooling_down": snap["cooling_down"], "background_budget_ok": snap["background_budget_ok"]}


@app.get("/github/rate-limit")
async def github_rate_limit(request: Request) -> dict[str, Any]:
    """GitHub API budget as seen by this process: per-credential limits, cooldowns, ETag cache hits."""
    _require_auth(request)
    return gh_http.snapshot()


# ---------------------------------------------------------------------------
# Internal: Pi Durable worker callbacks (authenticated with PI_DURABLE_TOKEN, never BACKEND_API_TOKEN)
# ---------------------------------------------------------------------------


def _require_durable(request: Request, run_id: str) -> None:
    if not durable.enabled():
        raise HTTPException(status_code=503, detail="durable worker is not configured")
    if not durable.verify_token(request.headers.get("Authorization")):
        raise HTTPException(status_code=401, detail="invalid or missing durable token")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", run_id):
        raise HTTPException(status_code=400, detail="invalid run id")


@app.post("/internal/durable/runs/{run_id}/ensure")
async def durable_ensure_run(run_id: str, request: Request) -> dict[str, str]:
    _require_durable(request, run_id)
    return {"state": await asyncio.to_thread(durable_ensure, run_id)}


@app.post("/internal/durable/runs/{run_id}/give-up")
async def durable_give_up(run_id: str, request: Request, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, bool]:
    _require_durable(request, run_id)
    reason = str(body.get("reason") or "durable worker gave up")[:200]
    # Conditional: a run that completed in the meantime keeps its result.
    await asyncio.to_thread(_fail_run, run_id, f"durable delivery abandoned: {reason}", only_if_active=True)
    await asyncio.to_thread(durable.discard_job, run_id)
    return {"ok": True}


def _require_durable_workflow(request: Request, task_id: str) -> None:
    if not durable.enabled():
        raise HTTPException(status_code=503, detail="durable worker is not configured")
    if not durable.verify_token(request.headers.get("Authorization")):
        raise HTTPException(status_code=401, detail="invalid or missing durable token")
    if not task_id or ".." in task_id or not re.fullmatch(r"[A-Za-z0-9_.:/#-]{1,256}", task_id):
        raise HTTPException(status_code=400, detail="invalid workflow task id")


def _durable_workflow_tick_sync(task_id: str) -> str:
    try:  # cwd=backend layout
        from workflow import scheduler as wf_scheduler
        from workflow.orchestrator import SubTaskStatus, TaskGraph
        from workflow.taskmaster import Stage, StoreTaskBackend, TaskMaster, TaskRecord
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        from backend.workflow.orchestrator import SubTaskStatus, TaskGraph  # type: ignore[no-redef]
        from backend.workflow.taskmaster import Stage, StoreTaskBackend, TaskMaster, TaskRecord  # type: ignore[no-redef]

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    rec = tm.get_task(task_id)
    if rec is None:
        return "missing"
    if rec.cancelled:
        return "cancelled"
    if rec.stage is Stage.SUPERSEDED:
        return "superseded"
    if rec.stage is Stage.MERGE_READY:
        return "done"

    # Reconcile orphan lease if expired before deciding whether the task is actively running.
    if rec.lease_token is not None:
        tm.reconcile_orphans()
        reloaded = tm.get_task(task_id)
        if reloaded is None:
            return "missing"
        rec = reloaded
        if rec.cancelled:
            return "cancelled"
        if rec.stage is Stage.SUPERSEDED:
            return "superseded"
        if rec.stage is Stage.MERGE_READY:
            return "done"
        if rec.lease_token is not None:
            return "running"

    # Respect shadow-only mode: never advance parked tasks from durable ticks.
    if _workflow_shadow_only() and rec.stage is Stage.NEW:
        return "waiting"

    # Advance safe deterministic transitions on tick.
    if rec.stage is Stage.NEW:
        snap = tm.transition(
            rec.task_id, Stage.SNAPSHOTTING, expected_version=int(rec.version), reason="durable_tick_snapshot"
        )
        if isinstance(snap, TaskRecord):
            rec = snap
            target = (
                Stage.COLLECTING_EXTERNAL_REVIEWS if wf_scheduler.enabled() else Stage.BUILDING_CONTEXT
            )
            nxt = tm.transition(
                rec.task_id, target, expected_version=int(rec.version), reason="durable_tick_advance"
            )
            if isinstance(nxt, TaskRecord):
                rec = nxt
        return "running"

    if rec.stage is Stage.SNAPSHOTTING:
        target = Stage.COLLECTING_EXTERNAL_REVIEWS if wf_scheduler.enabled() else Stage.BUILDING_CONTEXT
        nxt = tm.transition(
            rec.task_id, target, expected_version=int(rec.version), reason="durable_tick_resume_snapshot"
        )
        if isinstance(nxt, TaskRecord):
            rec = nxt
        return "running"

    if rec.stage is Stage.COLLECTING_EXTERNAL_REVIEWS:
        coll = wf_scheduler.load_result(rec.repo, rec.pr_number, rec.head_sha)
        if isinstance(coll, dict) and coll.get("complete"):
            nxt = tm.transition(
                rec.task_id,
                Stage.BUILDING_CONTEXT,
                expected_version=int(rec.version),
                reason="external_collection_complete",
            )
            if isinstance(nxt, TaskRecord):
                rec = nxt
                with backend.lock(f"wfgraph-lock:{rec.task_id}"):
                    latest = tm.get_task(rec.task_id)
                    if latest is not None and not latest.cancelled and latest.stage is not Stage.SUPERSEDED:
                        graph = TaskGraph.load(backend, rec.task_id)
                        if graph is not None:
                            now_ts = _now_iso()
                            col_node = graph.get("collect_external_reviews")
                            if col_node is not None and col_node.status is not SubTaskStatus.CANCELLED:
                                col_node.status = SubTaskStatus.COMPLETED
                                col_node.completed_at = now_ts
                            ctx_node = graph.get("build_context")
                            if ctx_node is not None and ctx_node.status is SubTaskStatus.PLANNED:
                                ctx_node.status = SubTaskStatus.RUNNING
                                ctx_node.started_at = now_ts
                            graph.save(backend)
                return "running"
        return "waiting"

    if rec.stage in (Stage.AWAITING_CI, Stage.HUMAN_REQUIRED, Stage.BLOCKED, Stage.REPAIR_REQUIRED):
        return "waiting"

    # Active non-terminal stage (e.g. BUILDING_CONTEXT or later) with no live lease yet:
    # keep polling in waiting state so orphan reconciliation and downstream progress are tracked
    # until a terminal state or durable deadline.
    return "waiting"


@app.post("/internal/durable/workflows/{task_id:path}/tick")
async def durable_workflow_tick(task_id: str, request: Request) -> dict[str, str]:
    _require_durable_workflow(request, task_id)
    state = await asyncio.to_thread(_durable_workflow_tick_sync, task_id)
    return {"state": state}


@app.post("/internal/durable/workflows/{task_id:path}/give-up")
async def durable_workflow_give_up(
    task_id: str,
    request: Request,
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, bool]:
    _require_durable_workflow(request, task_id)
    reason = str(body.get("reason") or "durable worker gave up")[:200]
    await asyncio.to_thread(
        durable.record_durable_dlq,
        "workflow",
        task_id,
        reason,
        payload=body if isinstance(body, dict) else None,
    )
    await asyncio.to_thread(durable.discard_workflow, task_id, raise_on_error=True)
    return {"ok": True}


@app.get("/")
def root() -> dict[str, Any]:
    return {"ok": True, "service": "pr-agent-backend", "docs": "/docs"}


# ---------------------------------------------------------------------------
# Phase 1 / 2 / 4 REST API: Repo Memory, PR Inbox, Readiness, Findings, Review & Config
# ---------------------------------------------------------------------------


def _require_repo(owner: str, name: str) -> str:
    repo = f"{owner}/{name}"
    if not dm.valid_repo(repo):
        raise HTTPException(status_code=400, detail="invalid repository name")
    return repo


def _require_pr_number(pr_number: int) -> int:
    if pr_number <= 0:
        raise HTTPException(status_code=400, detail="invalid pr_number")
    return int(pr_number)


def _require_mem_id(mem_id: str) -> str:
    if not memory_mod.valid_memory_id(mem_id):
        raise HTTPException(status_code=400, detail="invalid memory id")
    return mem_id


class MemoryCreateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: str | None = Field(default=None, description="Forbidden on create; auto-generated by server")
    kind: dm.MemoryKind = "learning"
    text: str = Field(min_length=1, max_length=dm.MEMORY_TEXT_MAX)
    scope_globs: list[str] = Field(default_factory=lambda: ["**"], max_length=20)
    blocking: bool = False
    status: Literal["active", "pending", "archived"] = "active"
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    author: str | None = Field(default=None, max_length=80)


class MemoryUpdateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    kind: dm.MemoryKind | None = None
    text: str | None = Field(default=None, min_length=1, max_length=dm.MEMORY_TEXT_MAX)
    scope_globs: list[str] | None = Field(default=None, max_length=20)
    blocking: bool | None = None
    status: Literal["active", "pending", "archived"] | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)


class MemoryImportBody(BaseModel):
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=dm.MEMORY_MAX_ENTRIES_PER_REPO)


class FindingStateBody(BaseModel):
    state: Literal["dismissed", "resolved", "open"]
    reason: str | None = Field(default=None, max_length=500)


class ManualReviewBody(BaseModel):
    force_full: bool = False
    queued: bool = False


@app.get("/repos/{owner}/{name}/memory")
def get_repo_memory(
    owner: str,
    name: str,
    request: Request,
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    items = memory_mod.list_memories(repo, status=status or None, kind=kind or None)
    profile = memory_mod.get_repo_profile(repo)
    return {"repo": repo, "items": items, "profile": profile}


@app.post("/repos/{owner}/{name}/memory")
def create_repo_memory(owner: str, name: str, body: MemoryCreateBody, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    # Never allow callers to supply an explicit id on POST (would overwrite existing entries).
    if body.id is not None and str(body.id).strip():
        raise HTTPException(status_code=422, detail="id cannot be supplied when creating a memory entry")
    payload = body.model_dump(exclude={"id"})
    payload["source"] = "manual"
    try:
        return memory_mod.add_memory(repo, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/repos/{owner}/{name}/memory/bootstrap")
async def bootstrap_repo_memory(owner: str, name: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    await asyncio.to_thread(runtime_settings.refresh)
    try:
        return await memory_mod.bootstrap_repo(repo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/repos/{owner}/{name}/memory/import")
def import_repo_memory(owner: str, name: str, body: MemoryImportBody, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    # Strip caller-supplied ids so imports cannot overwrite arbitrary existing entries.
    sanitized = [{k: v for k, v in item.items() if k != "id"} for item in body.items if isinstance(item, dict)]
    return memory_mod.import_memories(repo, sanitized)


@app.get("/repos/{owner}/{name}/memory/markdown")
def get_repo_memory_markdown(owner: str, name: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    return {"repo": repo, "markdown": memory_mod.render_memory_markdown(repo)}


class MemoryRecallBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    changed_paths: list[str] = Field(default_factory=list, max_length=200)
    diff_text: str = Field(default="", max_length=50_000)
    max_chars: int = Field(default=6000, ge=200, le=20_000)
    include_pending: bool = False
    include_org: bool = True


class MemoryMergeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    keep_id: str = Field(min_length=1, max_length=64)
    merge_ids: list[str] = Field(min_length=1, max_length=20)
    text: str | None = Field(default=None, max_length=dm.MEMORY_TEXT_MAX)
    scope_globs: list[str] | None = Field(default=None, max_length=20)
    blocking: bool | None = None
    archive_merged: bool = True


class MemoryDecayBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    stale_days: int = Field(default=14, ge=1, le=365)
    decay_step: float = Field(default=0.15, ge=0.01, le=0.9)
    archive_below: float = Field(default=0.35, ge=0.0, le=0.95)
    dry_run: bool = False


@app.post("/repos/{owner}/{name}/memory/recall")
def simulate_repo_memory_recall(
    owner: str, name: str, body: MemoryRecallBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    return memory_mod.simulate_retrieval(
        repo,
        body.changed_paths,
        body.diff_text,
        max_chars=body.max_chars,
        include_pending=body.include_pending,
        include_org=body.include_org,
    )


@app.get("/repos/{owner}/{name}/memory/hygiene")
def get_repo_memory_hygiene(
    owner: str,
    name: str,
    request: Request,
    stale_days: int = Query(default=14, ge=1, le=365),
    overlap_threshold: float = Query(default=0.45, ge=0.1, le=0.95),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    return memory_mod.analyze_hygiene(
        repo, stale_days=stale_days, overlap_threshold=overlap_threshold
    )


@app.post("/repos/{owner}/{name}/memory/merge")
def merge_repo_memories(
    owner: str, name: str, body: MemoryMergeBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    try:
        return memory_mod.merge_memories(
            repo,
            body.keep_id,
            body.merge_ids,
            text=body.text,
            scope_globs=body.scope_globs,
            blocking=body.blocking,
            archive_merged=body.archive_merged,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/repos/{owner}/{name}/memory/decay")
def decay_repo_memories(
    owner: str, name: str, body: MemoryDecayBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    return memory_mod.decay_stale_memories(
        repo,
        stale_days=body.stale_days,
        decay_step=body.decay_step,
        archive_below=body.archive_below,
        dry_run=body.dry_run,
    )


@app.patch("/repos/{owner}/{name}/memory/{mem_id}")
def patch_repo_memory(
    owner: str, name: str, mem_id: str, body: MemoryUpdateBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    clean_id = _require_mem_id(mem_id)
    patch = body.model_dump(exclude_none=True)
    try:
        updated = memory_mod.update_memory(repo, clean_id, patch)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="memory entry not found")
    return updated


@app.delete("/repos/{owner}/{name}/memory/{mem_id}")
def delete_repo_memory(owner: str, name: str, mem_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    clean_id = _require_mem_id(mem_id)
    if not memory_mod.delete_memory(repo, clean_id):
        raise HTTPException(status_code=404, detail="memory entry not found")
    return {"deleted": True}


@app.post("/repos/{owner}/{name}/memory/{mem_id}/approve")
def approve_repo_memory(owner: str, name: str, mem_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    clean_id = _require_mem_id(mem_id)
    approved = memory_mod.approve_memory(repo, clean_id)
    if approved is None:
        raise HTTPException(status_code=404, detail="memory entry not found")
    return approved


@app.get("/prs/inbox")
def get_pr_inbox(
    request: Request,
    repo: str | None = Query(default=None),
    state: str = Query(default="open"),
    band: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    clean_repo = (repo or "").strip() or None
    if clean_repo is not None and not dm.valid_repo(clean_repo):
        raise HTTPException(status_code=400, detail="invalid repository name")
    items = merge_mod.list_inbox_prs(repo=clean_repo, state=state or "open", band=band or None)
    ctx = _tenant_ctx(request)
    if _tenant_restricted(ctx):
        agents = _request_visible_agents(request, ctx)
        items = [it for it in items if tenancy.repo_allowed(ctx, str(it.get("repo") or ""), agents)]
    return {"items": items}


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/readiness")
async def get_pull_readiness(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    if _tenant_restricted(_tenant_ctx(request)):
        await store.to_thread(_require_tenant_repo, request, repo)
    else:
        _require_tenant_repo(request, repo)
    report, findings, activity_stale, checks_rec = await asyncio.gather(
        asyncio.to_thread(merge_mod.get_stored_readiness, repo, pr_num),
        asyncio.to_thread(review_mod.list_pr_findings, repo, pr_num),
        asyncio.to_thread(events.is_dirty, repo, pr_num),
        asyncio.to_thread(review_mod.get_custom_check_results, repo, pr_num),
    )
    checks_rec = checks_rec or {}
    return {
        "report": report,
        "findings": findings,
        "activity_stale": activity_stale,
        "pre_merge_checks": checks_rec.get("checks") or [],
        "linked_issues": checks_rec.get("linked_issues") or [],
    }


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/workflow")
def get_pull_workflow(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    """Designer-contract workflow view (read-only, advisory/shadow).

    Mirrors the readiness handler's auth/tenant pattern. GET never mutates:
    the TaskMaster record is read via the wfhead pointer, the ledger and
    manifest are only read, and findings/gate are derived views. When no
    task, no ledger events and no stored readiness exist this is a 404
    (the web client maps that to "unavailable"), exactly the missing-state
    case; optional sections are wrapped individually so one broken section
    degrades to its empty/null contract value instead of a 500.
    """
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)

    storage_read_failed = False

    # --- stored readiness (same source as the readiness endpoint) ---
    report: dict[str, Any] | None = None
    try:
        stored = merge_mod.get_stored_readiness(repo, pr_num)
        report = stored if isinstance(stored, dict) else None
    except Exception as exc:
        storage_read_failed = True
        log.warning("workflow: stored readiness read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)
    report_head = str(report.get("head_sha") or "").strip() or None if report else None

    # --- TaskMaster record via wfhead pointer -> task_id -> record (read-only) ---
    task = None
    pointer_head: str | None = None
    try:
        try:
            from workflow.taskmaster import StoreTaskBackend, TaskMaster
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.taskmaster import StoreTaskBackend, TaskMaster  # type: ignore[no-redef]
        taskmaster = TaskMaster(StoreTaskBackend(store))
        pointer: dict[str, Any] | None = None
        for candidate_repo in dict.fromkeys([repo, repo.lower()]):
            raw_pointer = store.rget(f"wfhead:{candidate_repo}:{pr_num}")
            if not raw_pointer:
                continue
            try:
                parsed_pointer = json.loads(raw_pointer)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed_pointer, dict):
                pointer = parsed_pointer
                break
        task_id = str(pointer.get("task_id") or "") if pointer else ""
        pointer_head = str(pointer.get("head_sha") or "").strip() or None if pointer else None
        if task_id:
            task = taskmaster.get_task(task_id)
        if task is None and report_head:
            task = taskmaster.get_task(taskmaster.task_id_for(repo, pr_num, report_head))
    except Exception as exc:
        storage_read_failed = True
        log.warning("workflow: task read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- ledger events + manifest (per head; task/pointer head first, then
    # report head — a stale report must not shadow the current head) ---
    raw_events: list[Any] = []
    projected = None
    manifest_obj = None
    coverage_complete: bool | None = None
    coverage_gaps: list[str] = []
    task_head = str(task.head_sha) if task else None
    head_candidates = [
        h for h in dict.fromkeys(
            [task_head, pointer_head, report_head]
        ) if h
    ]
    try:
        try:
            from workflow.context import Ledger, StoreAdapter, manifest_key
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.context import Ledger, StoreAdapter, manifest_key  # type: ignore[no-redef]
        ledger = Ledger(StoreAdapter(store))
        for candidate_head in head_candidates:
            try:
                candidate_events = ledger.events(repo, pr_num, candidate_head)
            except Exception:
                candidate_events = []
            if candidate_events and not raw_events:
                raw_events = candidate_events
                try:
                    projected = ledger.project(repo, pr_num, candidate_head)
                except Exception:
                    projected = None
            if manifest_obj is None:
                try:
                    manifest_obj = ledger.load_manifest(repo, pr_num, candidate_head)
                except Exception:
                    manifest_obj = None
            if raw_events and manifest_obj is not None:
                break
        if manifest_obj is not None:
            manifest_gaps = [str(x) for x in (getattr(manifest_obj, "coverage_gaps", None) or [])]
            coverage_obj = getattr(manifest_obj, "coverage", None)
            if coverage_obj is not None:
                coverage_complete = bool(getattr(coverage_obj, "complete", False))
                manifest_gaps += [str(x) for x in (getattr(coverage_obj, "omitted", None) or [])]
            else:
                # ContextManifest may not carry an IndexCoverage object; a raw
                # stored "coverage" block (seeded outside the model) wins,
                # otherwise the recorded gaps are the only honest signal.
                raw_coverage = None
                try:
                    raw_manifest = store.rget_json(
                        manifest_key(repo, pr_num, str(getattr(manifest_obj, "head_sha", "") or ""))
                    )
                    if isinstance(raw_manifest, dict) and isinstance(raw_manifest.get("coverage"), dict):
                        raw_coverage = raw_manifest["coverage"]
                except Exception:
                    raw_coverage = None
                if isinstance(raw_coverage, dict):
                    coverage_complete = bool(raw_coverage.get("complete"))
                    manifest_gaps += [str(x) for x in (raw_coverage.get("omitted") or [])]
                else:
                    coverage_complete = not manifest_gaps
            coverage_gaps = list(dict.fromkeys(manifest_gaps))
    except Exception as exc:
        storage_read_failed = True
        log.warning("workflow: ledger/manifest read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    events_out: list[dict[str, Any]] = []
    for ev in raw_events:
        payload = ev.payload if isinstance(getattr(ev, "payload", None), dict) else {}
        events_out.append({
            "kind": str(getattr(ev, "kind", "") or ""),
            "at": getattr(ev, "at", None),
            "summary": str(payload.get("summary") or payload.get("reason") or ""),
        })

    # Single-head snapshot: task/pointer head wins over a stale report head.
    head_sha = (
        task_head
        or pointer_head
        or report_head
        or (str(projected.head_sha) if projected is not None else None)
        or (head_candidates[0] if head_candidates else None)
    )

    # --- external providers observed in PR activity ---
    external_providers: list[dict[str, Any]] = []
    try:
        try:
            from workflow.collector import detect_provider
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.collector import detect_provider  # type: ignore[no-redef]
        own_slugs = {
            s.lower()
            for s in {
                (os.getenv("GITHUB_APP_SLUG") or "").strip(),
                (github_app.app_slug() or "").strip(),
                (github_app.hosted_slug() or "").strip()
                if hasattr(github_app, "hosted_slug")
                else "",
            }
            if s
        }
        provider_states: dict[str, str] = {}
        for entry in events.pr_activity(repo, pr_num, limit=100) or []:
            if not isinstance(entry, dict):
                continue
            kind = str(entry.get("kind") or "")
            if kind not in ("review", "review_comment"):
                continue
            login = ""
            for key in ("author", "sender", "user", "author_login", "login"):
                val = entry.get(key)
                if isinstance(val, dict) and val.get("login"):
                    login = str(val["login"])
                    break
                if isinstance(val, str) and val:
                    login = val
                    break
            login_low = login.lower()
            # Own Helios App is never external evidence.
            if "pr-agent" in login_low or any(
                login_low in (slug, f"{slug}[bot]") for slug in own_slugs
            ):
                continue
            # A human author (type "User", or is_bot explicitly False with a
            # non-Bot type) stays human even if the login matches a provider.
            author_type = str(entry.get("author_type") or "")
            if author_type == "User":
                continue
            if entry.get("is_bot") is False and author_type and author_type != "Bot":
                continue
            entry_commit = str(entry.get("commit_id") or "")
            if entry_commit and head_sha and entry_commit.lower() != str(head_sha).lower():
                continue  # review of an older head is not current-head evidence
            provider = detect_provider(login)
            if provider == "human":
                continue
            state = "COMPLETED" if kind == "review" else "IN_PROGRESS"
            if provider not in provider_states:
                provider_states[provider] = state
            elif state == "COMPLETED":
                provider_states[provider] = "COMPLETED"
        external_providers = [
            {"provider": p, "state": s} for p, s in provider_states.items()
        ]
    except Exception as exc:
        log.warning("workflow: external provider scan failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- persisted sandbox verification & provider health ---
    latest_sandbox: dict[str, Any] | None = None
    provider_health_summary: dict[str, Any] | None = None
    sandbox_passed_on_head = False
    try:
        if head_sha:
            raw_sb = store.rget_json(f"wfsandbox:{repo.lower()}:{pr_num}:{head_sha.lower()}")
            if isinstance(raw_sb, dict):
                latest_sandbox = raw_sb
        try:
            from sandboxes.execution import execution_gate_satisfied, provider_health_check
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.sandboxes.execution import execution_gate_satisfied, provider_health_check  # type: ignore[no-redef]
        provider_health_summary = provider_health_check()
        if isinstance(latest_sandbox, dict) and head_sha:
            candidate_res = latest_sandbox.get("result") if isinstance(latest_sandbox.get("result"), dict) else latest_sandbox
            sandbox_passed_on_head = bool(execution_gate_satisfied(candidate_res, expected_sha=head_sha))
    except Exception as exc:
        log.debug("workflow: sandbox verification read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- gate (only when a stored readiness report exists) ---
    gate_out: dict[str, Any] | None = None
    _stored_collection: dict[str, Any] | None = None
    if head_sha:
        try:
            try:
                from workflow import scheduler as _wf_sched
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow import scheduler as _wf_sched  # type: ignore[no-redef]
            _stored_collection = _wf_sched.load_result(repo, pr_num, head_sha)
        except Exception:
            _stored_collection = None
    if report is not None and report_head and head_sha and report_head == head_sha:
        try:
            try:
                from workflow.gate import evaluate_gate
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow.gate import evaluate_gate  # type: ignore[no-redef]
            sig_dict = report.get("signals") if isinstance(report.get("signals"), dict) else {}
            open_blockers: list[dict[str, str]] = []
            failing_checks: list[Any] = list(sig_dict.get("failing_checks") or report.get("failing_checks") or [])
            pending_checks: list[Any] = list(sig_dict.get("pending_checks") or report.get("pending_checks") or [])
            has_conflicts = bool(sig_dict.get("has_conflicts") or report.get("has_conflicts"))
            changes_requested = int(sig_dict.get("changes_requested", report.get("changes_requested", 0)) or 0)
            unresolved_threads = int(sig_dict.get("unresolved_threads", report.get("unresolved_threads", 0)) or 0)
            approvals_on_head = int(
                sig_dict.get("head_approvals", sig_dict.get("approvals", report.get("approvals_on_head", 0))) or 0
            )
            required_approvals = int(report.get("required_approvals", 0) or 0)
            safety_flagged = bool(report.get("safety_flagged") is True or sig_dict.get("safety_flagged") is True)
            safety_approved = bool(
                report.get("safety_approved") is True or sig_dict.get("safety_human_approved") is True
            )

            for item in report.get("items") or []:
                if not isinstance(item, dict) or item.get("done"):
                    continue
                code = str(item.get("code") or "").strip()
                code_low = code.lower()
                if "safety" in code_low:
                    safety_flagged = True
                if code_low == "failing_check" and not sig_dict.get("failing_checks"):
                    failing_checks.append({"name": str(item.get("text") or code)})
                    continue
                if code_low == "pending_check" and not sig_dict.get("pending_checks"):
                    pending_checks.append({"name": str(item.get("text") or code)})
                    continue
                if code_low in ("conflict", "merge_conflicts"):
                    has_conflicts = True
                    continue
                if code_low == "changes_requested":
                    changes_requested = max(changes_requested, 1)
                    continue
                if code_low == "unresolved_thread" and not sig_dict.get("unresolved_threads"):
                    unresolved_threads += 1
                    continue
                if str(item.get("kind") or "") == "blocker":
                    open_blockers.append({
                        "code": code or str(item.get("text") or "blocker"),
                        "text": str(item.get("text") or code or "blocker"),
                        "severity": "blocker",
                        "kind": "blocker",
                    })
            exposed_incomplete = report.get(
                "incomplete_signals",
                report.get("incomplete", sig_dict.get("incomplete_signals") if "incomplete_signals" in sig_dict else None),
            )
            if isinstance(exposed_incomplete, list):
                incomplete_signals = [str(x) for x in exposed_incomplete if str(x).strip()]
            else:
                incomplete_signals = ["readiness_signals_unknown"]
            external_complete = bool(external_providers) and all(
                p.get("state") == "COMPLETED" for p in external_providers
            )
            stored_complete = bool(
                isinstance(_stored_collection, dict) and _stored_collection.get("complete")
            )
            any_in_progress = any(p.get("state") == "IN_PROGRESS" for p in external_providers)

            passed_checks = int(sig_dict.get("passed_checks", report.get("passed_checks", 0)) or 0)
            verification_level: str | None = None
            if sandbox_passed_on_head and not failing_checks and not pending_checks:
                verification_level = "full"
            elif passed_checks > 0 and not failing_checks and not pending_checks:
                verification_level = "targeted"

            eff_risk_gate = str(
                report.get("risk_band")
                or (getattr(task, "risk_band", None) if task else None)
                or (getattr(manifest_obj, "risk_band", None) if manifest_obj else None)
                or "normal"
            ).strip().lower()
            required_vlevel = "full" if eff_risk_gate in ("high", "critical") else "targeted"
            verification_evidence_ok = (
                True
                if (verification_level == "full" or (required_vlevel == "targeted" and verification_level == "targeted"))
                else False
            )

            vis_ctx = _tenant_ctx(request)
            vis_base_ref = str(
                sig_dict.get("base_ref") or report.get("base_ref") or ""
            ).strip() or None
            vis_base_sha = str(
                sig_dict.get("base_sha") or report.get("base_sha") or ""
            ).strip() or None
            vis_cfg, vis_cfg_err = _load_repo_visual_config_with_error(repo, base_ref=vis_base_ref)
            vis_policy_mode = (
                "enforce"
                if vis_cfg_err
                else ("off" if vis_cfg.get("enabled") is False else str(vis_cfg.get("mode") or "advisory"))
            )
            vis_report = None
            if not vis_cfg_err and vis_policy_mode != "off":
                try:
                    vmod = _visual_mod()
                    vis_report = vmod.load_visual_report(
                        store,
                        repo,
                        pr_num,
                        head_sha=(report_head or head_sha or None),
                        tenant_id=vis_ctx.tenant_id,
                    )
                    if vis_report is None:
                        vis_report = vmod.load_visual_report(store, repo, pr_num, tenant_id=vis_ctx.tenant_id)
                except Exception:
                    vis_report = None

            decision = evaluate_gate(
                head_sha=report_head or head_sha or "",
                current_head_sha=(str(task.head_sha) if task else None) or pointer_head or None,
                failing_checks=failing_checks,
                pending_checks=pending_checks,
                open_blockers=open_blockers,
                approvals_on_head=approvals_on_head,
                required_approvals=required_approvals,
                changes_requested=changes_requested,
                unresolved_threads=unresolved_threads,
                required_threads_resolved=bool(sig_dict.get("required_threads_resolved", report.get("required_threads_resolved", False))),
                safety_flagged=safety_flagged,
                safety_approved=safety_approved,
                incomplete_signals=incomplete_signals,
                manifest_complete=bool(coverage_complete) if coverage_complete is not None else False,
                collection_complete=(external_complete or stored_complete) and not any_in_progress,
                verification_level=verification_level,
                verification_evidence_ok=verification_evidence_ok,
                has_conflicts=has_conflicts,
                visual_verification=vis_report,
                visual_policy_mode=vis_policy_mode,
                current_base_sha=vis_base_sha,
            )
            gate_out = {
                "status": str(getattr(decision.status, "value", decision.status)),
                "blockers": [{"code": b.code, "text": b.text} for b in decision.blockers],
                "incomplete": list(decision.incomplete),
            }
        except Exception as exc:
            log.warning("workflow: gate evaluation failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- external findings & validation verdicts ---
    external_findings: list[dict[str, Any]] = []
    validation_verdicts: list[dict[str, Any]] = []
    verdict_by_fp: dict[str, dict[str, Any]] = {}
    if head_sha:
        try:
            try:
                from workflow import scheduler as wf_sched_ext
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow import scheduler as wf_sched_ext  # type: ignore[no-redef]
            loaded_ext = wf_sched_ext.load_findings(repo, pr_num, head_sha)
            external_findings = []
            for ef in loaded_ext:
                if not isinstance(ef, dict):
                    continue
                lr = ef.get("line_range") if isinstance(ef.get("line_range"), dict) else {}
                item = dict(ef)
                item.setdefault("id", str(ef.get("fingerprint") or ef.get("external_comment_id") or ef.get("external_review_id") or ""))
                item.setdefault("file_path", ef.get("file"))
                item.setdefault("line", lr.get("start"))
                ev_list = ef.get("evidence") if isinstance(ef.get("evidence"), list) else []
                item.setdefault("summary", ef.get("root_cause") or (ev_list[0] if ev_list else ""))
                external_findings.append(item)
        except Exception as exc:
            log.debug("workflow: external findings read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)
        try:
            try:
                from workflow import validator as wf_validator
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow import validator as wf_validator  # type: ignore[no-redef]
            loaded_verdicts = wf_validator.load_verdicts(repo, pr_num, head_sha, store_mod=store)
            validation_verdicts = [v.model_dump(mode="json") for v in loaded_verdicts]
            for vd in validation_verdicts:
                fp_key = str(vd.get("fingerprint") or "").strip()
                if fp_key:
                    verdict_by_fp[fp_key] = vd
        except Exception as exc:
            log.debug("workflow: validation verdicts read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- unified findings (same stored-findings helper as readiness, enriched) ---
    unified_findings: list[dict[str, Any]] = []
    try:
        stored_findings = review_mod.list_pr_findings(repo, pr_num)
        try:
            from workflow.findings import unify
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.findings import unify  # type: ignore[no-redef]
        for finding in unify(stored_findings or [], head_sha=head_sha)[:50]:
            raw_f = getattr(finding, "finding", None)
            raw_f = raw_f if isinstance(raw_f, dict) else {}
            fp = str(getattr(finding, "fingerprint", "") or getattr(finding, "root_cause_key", "") or "")
            sources = [str(s) for s in (getattr(finding, "sources", None) or []) if str(s).strip()]
            ev_ids = list(getattr(finding, "evidence_ids", None) or [])
            val_state = str(
                getattr(getattr(finding, "validation_state", ""), "value", getattr(finding, "validation_state", ""))
            )
            matched_verdict = verdict_by_fp.get(fp)
            if matched_verdict and val_state in ("", "UNVERIFIED"):
                val_state = str(matched_verdict.get("state") or val_state)
            ev_summary = str(raw_f.get("evidence_summary") or "")
            if not ev_summary and matched_verdict and matched_verdict.get("reasoning_summary"):
                ev_summary = str(matched_verdict["reasoning_summary"])
            elif not ev_summary and ev_ids:
                ev_summary = f"{len(ev_ids)} evidence item(s)"
            unified_findings.append({
                "id": str(raw_f.get("id") or fp),
                "fingerprint": fp,
                "title": str(getattr(finding, "title", "") or ""),
                "file": str(getattr(finding, "file", "") or ""),
                "severity": str(getattr(finding, "severity", "") or ""),
                "validation_state": val_state,
                "remediation_state": str(getattr(getattr(finding, "remediation_state", ""), "value", getattr(finding, "remediation_state", ""))),
                "evidence_count": len(ev_ids),
                "source_provider": str(
                    raw_f.get("provider") or raw_f.get("source") or (sources[0] if sources else "internal")
                ),
                "provenance": [{"provider": s} for s in sources],
                "suggested_repair": (
                    raw_f.get("suggested_repair")
                    or raw_f.get("suggestion_patch")
                    or raw_f.get("suggested_fix")
                    or None
                ),
                "fix_commit_sha": raw_f.get("fix_commit_sha") or raw_f.get("fixed_in_sha") or None,
                "evidence_summary": ev_summary,
            })
    except Exception as exc:
        log.warning("workflow: unified findings failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)
        unified_findings = []

    if task is None and not raw_events and report is None:
        if storage_read_failed:
            raise HTTPException(status_code=503, detail="storage unavailable")
        raise HTTPException(status_code=404, detail="workflow state not available")

    collection: dict[str, Any] | None = None
    if head_sha:
        try:
            try:
                from workflow import scheduler as wf_scheduler
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
            collection = wf_scheduler.describe(repo, pr_num, head_sha)
        except Exception as exc:
            log.debug("workflow: collection state read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    gate_mode_source = "default"
    pr_base_ref = ""
    try:
        try:
            from workflow.gate import gate_mode
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow.gate import gate_mode  # type: ignore[no-redef]
        repo_workflow_gate: Any = None
        cached_rc = store.rget_json(dm.repo_config_key(repo))
        inbox_rec = store.rget_json(merge_mod.inbox_key(repo, pr_num))
        if isinstance(inbox_rec, dict):
            pr_base_ref = str(inbox_rec.get("base_ref") or "").strip()
        if isinstance(cached_rc, dict) and isinstance(cached_rc.get("config"), dict):
            cached_ref = str(cached_rc.get("ref") or "").strip()
            if not pr_base_ref or not cached_ref or cached_ref == pr_base_ref:
                repo_workflow_gate = cached_rc["config"].get("workflow_gate")
        if repo_workflow_gate is None:
            repo_low = repo.lower()
            for agent_cfg in _request_visible_agents(request, _tenant_ctx(request)):
                if agent_cfg.get("enabled") is False or dm.is_addon_kind(agent_cfg.get("agent_kind")):
                    continue
                targets = [str(r).strip().lower() for r in (agent_cfg.get("target_repos") or [])]
                if (not targets or repo_low in targets or "*" in targets) and agent_cfg.get("workflow_gate") is not None:
                    repo_workflow_gate = agent_cfg.get("workflow_gate")
                    break
        if str(repo_workflow_gate or "").strip().lower() in ("shadow", "enforce"):
            gate_mode_source = "repo"
        gate_mode_value = gate_mode(repo_workflow_gate)
    except ValueError:
        gate_mode_value = "enforce"
        gate_out = {"status": "ERROR", "blockers": [], "incomplete": ["workflow_gate_error"]}
    except Exception:
        gate_mode_value = "shadow"

    risk_band = None
    for source in (report, task, manifest_obj):
        if source is None:
            continue
        val = source.get("risk_band") if isinstance(source, dict) else getattr(source, "risk_band", None)
        if val:
            risk_band = str(val)
            break

    # --- task graph (wfgraph:{task_id}) ---
    task_graph_out: dict[str, Any] | None = None
    if task is not None:
        try:
            try:
                from workflow.orchestrator import TaskGraph
                from workflow.taskmaster import StoreTaskBackend
            except ImportError:  # pragma: no cover - repo-root import layout
                from backend.workflow.orchestrator import TaskGraph  # type: ignore[no-redef]
                from backend.workflow.taskmaster import StoreTaskBackend  # type: ignore[no-redef]
            loaded_graph = TaskGraph.load(StoreTaskBackend(store), task.task_id)
            if loaded_graph is not None:
                task_graph_out = loaded_graph.to_dict()
        except Exception as exc:
            log.debug("workflow: task graph read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- recent fixes ---
    fixes_out: list[dict[str, Any]] = []
    try:
        fixes_out = list(autofix_mod.list_fix_runs(repo, pr_num) or [])[:20]
    except Exception as exc:
        log.debug("workflow: fix runs read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- CI repair snapshot (hoist diagnosis fields for dashboard consumers while keeping nested diagnosis) ---
    ci_repair_out: dict[str, Any] | None = None
    if head_sha:
        try:
            raw_ci = store.rget_json(f"wfci:{repo.lower()}:{pr_num}:{head_sha.lower()}")
            if isinstance(raw_ci, dict):
                ci_repair_out = dict(raw_ci)
                diag = raw_ci.get("diagnosis") if isinstance(raw_ci.get("diagnosis"), dict) else {}
                for k in ("failure_class", "attributable_to_pr", "root_cause_summary", "failure_signature", "repairable", "escalation_reason"):
                    if k not in ci_repair_out and k in diag:
                        ci_repair_out[k] = diag[k]
        except Exception as exc:
            log.debug("workflow: ci repair read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- cached branch protection enforcement audit ---
    enforcement_out: dict[str, Any] | None = None
    try:
        for branch_cand in dict.fromkeys([pr_base_ref, "main", "master"]):
            if not branch_cand:
                continue
            raw_enf = store.rget_json(f"wf-enforce:{repo.lower()}:{branch_cand}")
            if isinstance(raw_enf, dict):
                enforcement_out = raw_enf
                break
    except Exception as exc:
        log.debug("workflow: enforcement audit read failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- active specialists ---
    active_specialists: list[dict[str, Any]] = []
    try:
        try:
            from workflow import specialists as wf_spec
        except ImportError:  # pragma: no cover - repo-root import layout
            from backend.workflow import specialists as wf_spec  # type: ignore[no-redef]
        changed_paths = list(getattr(manifest_obj, "changed_files", None) or [])
        path_band, path_flags = wf_spec.classify_paths(changed_paths)
        eff_risk = risk_band or path_band or "normal"
        role_flags = wf_spec._role_flags(path_flags)
        focused = set(wf_spec.focus_roles(risk_band=eff_risk, flags=path_flags))
        has_confirmed = any(
            str(v.get("state") or "") == "CONFIRMED" for v in validation_verdicts
        ) or any(str(f.get("validation_state") or "") == "CONFIRMED" for f in unified_findings)
        selected_roles = wf_spec.select_roles(
            risk_band=eff_risk,
            flags=role_flags,
            has_external_findings=bool(external_findings or external_providers),
            has_conflicts=bool(report and report.get("has_conflicts")),
            has_confirmed_findings=has_confirmed,
            fix_requested=bool(fixes_out),
        )
        desc_map = getattr(wf_spec, "ALL_ROLE_DESCRIPTIONS", wf_spec.ROLE_DESCRIPTIONS)
        active_specialists = [
            {
                "role": role,
                "description": str(desc_map.get(role) or wf_spec.ROLE_DESCRIPTIONS.get(role) or ""),
                "focused": role in focused,
            }
            for role in selected_roles
        ]
    except Exception as exc:
        log.debug("workflow: specialist resolution failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)

    # --- budget (BudgetLedger accounting when active; preserves legacy minimal dict for bare seeded tasks) ---
    budget_out: dict[str, Any] | None = None
    if task is not None:
        has_ledger_or_alloc = bool(getattr(task, "budget_allocation", None)) or (
            store.rget(f"wf-budget:workflow:{task.task_id}") is not None
        )
        if has_ledger_or_alloc:
            try:
                try:
                    from workflow.budgets import BudgetLedger
                    from workflow.taskmaster import StoreTaskBackend
                except ImportError:  # pragma: no cover - repo-root import layout
                    from backend.workflow.budgets import BudgetLedger  # type: ignore[no-redef]
                    from backend.workflow.taskmaster import StoreTaskBackend  # type: ignore[no-redef]
                ledger_inst = BudgetLedger(StoreTaskBackend(store))
                summary = ledger_inst.workflow_budget_summary(
                    task.task_id,
                    budget_mode=str(getattr(task, "budget_mode", None) or "BALANCED"),
                    risk_band=str(risk_band or "normal"),
                )
                budget_out = {
                    "mode": summary["mode"],
                    "remaining": summary["remaining_calls"],
                    "spent": {
                        "agent_tasks": summary["spent_agent_tasks"],
                        "calls": summary["spent_calls"],
                        "tokens": summary["spent_tokens"],
                        "diff_chars": summary["spent_diff_chars"],
                    },
                    "llm_calls": summary["spent_calls"],
                    "input_tokens": summary["input_tokens"],
                    "output_tokens": summary["output_tokens"],
                    "known_cost_usd": summary["known_cost_usd"],
                    "unknown_cost_calls": summary["unknown_cost_calls"],
                    "cost_complete": summary["cost_complete"],
                    "github_api_requests": summary["github_api_requests"],
                    "sandbox_seconds": summary["sandbox_seconds"],
                    "remaining_calls": summary["remaining_calls"],
                    "remaining_tokens": summary["remaining_tokens"],
                    "remaining_agent_tasks": summary["remaining_agent_tasks"],
                    "exhausted": summary["exhausted"],
                }
            except Exception as exc:
                log.debug("workflow: budget summary failed for %s#%d (%s)", repo, pr_num, type(exc).__name__)
                budget_out = {
                    "mode": (str(task.budget_mode) if getattr(task, "budget_mode", None) else None),
                    "remaining": None,
                }
        else:
            budget_out = {
                "mode": (str(task.budget_mode) if getattr(task, "budget_mode", None) else None),
                "remaining": None,
            }

    base_sha_out = (
        str(getattr(task, "base_sha", None) or getattr(manifest_obj, "base_sha", None) or "").strip() or None
    )
    tenant_id_out = str(getattr(task, "tenant_id", None) or _tenant_ctx(request).tenant_id or "default")

    return {
        "stage": (
            str(getattr(getattr(task, "stage", None), "value", getattr(task, "stage", ""))) if task
            else (str(projected.stage) if projected is not None else None)
        ) or None,
        "head_sha": head_sha,
        "base_sha": base_sha_out,
        "tenant_id": tenant_id_out,
        "status": str(getattr(task, "status", None) or "") or None if task else None,
        "cancelled": bool(getattr(task, "cancelled", False)) if task else False,
        "generation": (
            int(task.generation) if task
            else (int(projected.generation) if projected is not None else None)
        ),
        "risk_band": risk_band,
        "coverage_complete": coverage_complete,
        "coverage_gaps": coverage_gaps,
        "external_providers": external_providers,
        "external_findings": external_findings,
        "validation_verdicts": validation_verdicts,
        "unified_findings": unified_findings,
        "active_specialists": active_specialists,
        "task_graph": task_graph_out,
        "fixes": fixes_out,
        "sandbox_verification": {
            "available": bool(
                isinstance(provider_health_summary, dict)
                and any(
                    isinstance(v, dict) and v.get("available")
                    for v in (provider_health_summary.get("providers") or {}).values()
                )
            ),
            "last_result": (
                {
                    **latest_sandbox,
                    "outcome": (
                        "verified"
                        if latest_sandbox.get("ok") and latest_sandbox.get("execution_gate_satisfied") is True
                        else (
                            str(latest_sandbox.get("status") or ("passed" if latest_sandbox.get("ok") else "failed"))
                        )
                    ),
                }
                if isinstance(latest_sandbox, dict)
                else None
            ),
            "providers": (
                provider_health_summary.get("providers")
                if isinstance(provider_health_summary, dict)
                else {}
            ),
            "latest": latest_sandbox,
            "provider_health": provider_health_summary,
        },
        "ci_repair": ci_repair_out,
        "enforcement": enforcement_out,
        "gate": gate_out,
        # Effective mode: cached repo `.pragent.yaml` / agent `workflow_gate` > HELIOS_GATE_MODE > shadow.
        "gate_mode": gate_mode_value,
        "gate_mode_source": gate_mode_source,
        "collection": collection,
        "events": events_out,
        "budget": budget_out,
        "visual": _load_visual_summary_for_pr(repo, pr_num, _tenant_ctx(request)),
    }


def _require_admin(request: Request) -> tenancy.TenantContext:
    """Require admin role for non-legacy callers; legacy single-operator callers pass."""
    ctx = _tenant_ctx(request)
    if not ctx.legacy and ctx.role != "admin":
        raise HTTPException(status_code=403, detail=f"role {ctx.role} may not perform this admin action")
    return ctx


class WorkflowCancelBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reason: str = Field(default="operator_cancelled", max_length=200)


class WorkflowVerifyBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    provider: str = Field(default="auto", max_length=64)
    deeper: bool = False


class WorkflowBudgetBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    mode: str = Field(min_length=1, max_length=32)


class SandboxSmokeTestBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    provider: str = Field(default="auto", max_length=64)


class LearningApproveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    approver: str | None = Field(default=None, max_length=120)


class LearningRollbackBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    actor: str | None = Field(default=None, max_length=120)
    reason: str = Field(default="", max_length=500)


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/workflow/reconcile")
def reconcile_pull_workflow(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    try:
        from workflow import scheduler as wf_scheduler
        from workflow.context import Ledger, LedgerEvent, StoreAdapter
        from workflow.taskmaster import TERMINAL_STAGES, StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        from backend.workflow.context import Ledger, LedgerEvent, StoreAdapter  # type: ignore[no-redef]
        from backend.workflow.taskmaster import TERMINAL_STAGES, StoreTaskBackend, TaskMaster  # type: ignore[no-redef]

    tm = TaskMaster(StoreTaskBackend(store))
    reclaimed = tm.reconcile_orphans()
    task = tm.current_task(repo, pr_num)
    if task is None:
        raise HTTPException(status_code=404, detail="workflow state not available")
    durable_attempted = False
    durable_submitted: bool | None = None
    if task.stage not in TERMINAL_STAGES and not task.cancelled:
        wf_scheduler.mark_pending(repo, pr_num, task.head_sha)
        if durable.enabled() and not _workflow_shadow_only():
            durable_attempted = True
            try:
                durable.stage_workflow(
                    task.task_id,
                    {
                        "repo": repo,
                        "pr_number": pr_num,
                        "head_sha": task.head_sha,
                        "base_sha": getattr(task, "base_sha", None) or "",
                        "tenant_id": str(getattr(task, "tenant_id", "default") or "default"),
                    },
                )
                durable_submitted = bool(durable.submit_workflow(task.task_id))
            except Exception as exc:
                durable_submitted = False
                log.warning("workflow reconcile durable submit failed (%s)", type(exc).__name__)
    dispatch_failed = durable_attempted and not durable_submitted
    Ledger(StoreAdapter(store)).append_event(
        repo,
        pr_num,
        task.head_sha,
        LedgerEvent(
            event_id=f"reconcile:{uuid.uuid4().hex[:10]}",
            kind="workflow_reconciled",
            idempotency_key=f"reconcile:{uuid.uuid4().hex[:10]}",
            payload={
                "task_id": task.task_id,
                "stage": task.stage.value,
                "durable_submitted": durable_submitted,
                "durable_dispatch_failed": dispatch_failed,
                "summary": (
                    "workflow reconciled by operator (durable dispatch queued for orphan retry)"
                    if dispatch_failed
                    else "workflow reconciled by operator"
                ),
            },
        ),
    )
    return {
        "ok": not dispatch_failed,
        "partial": dispatch_failed,
        "state_updated": True,
        "durable_submitted": durable_submitted,
        "durable_dispatch_failed": dispatch_failed,
        "repo": repo,
        "pr_number": pr_num,
        "task_id": task.task_id,
        "stage": task.stage.value,
        "status": task.status,
        "orphans_cleared": len(reclaimed),
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/workflow/retry")
def retry_pull_workflow(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    try:
        from workflow import scheduler as wf_scheduler
        from workflow.context import Ledger, LedgerEvent, StoreAdapter
        from workflow.orchestrator import DeadLetterQueue, SubTaskStatus, TaskGraph
        from workflow.taskmaster import TERMINAL_STAGES, Stage, StoreTaskBackend, TaskMaster, TaskRecord
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow import scheduler as wf_scheduler  # type: ignore[no-redef]
        from backend.workflow.context import Ledger, LedgerEvent, StoreAdapter  # type: ignore[no-redef]
        from backend.workflow.orchestrator import DeadLetterQueue, SubTaskStatus, TaskGraph  # type: ignore[no-redef]
        from backend.workflow.taskmaster import TERMINAL_STAGES, Stage, StoreTaskBackend, TaskMaster, TaskRecord  # type: ignore[no-redef]

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    tm.reconcile_orphans()
    task = tm.current_task(repo, pr_num)
    if task is None:
        raise HTTPException(status_code=404, detail="workflow state not available")
    if task.stage in TERMINAL_STAGES:
        raise HTTPException(status_code=409, detail=f"cannot retry workflow in terminal stage {task.stage.value}")
    if task.cancelled:
        raise HTTPException(status_code=409, detail="cannot retry cancelled workflow")

    if task.stage in (Stage.REPAIR_REQUIRED, Stage.BLOCKED, Stage.HUMAN_REQUIRED):
        res = tm.transition(
            task.task_id,
            Stage.BUILDING_CONTEXT,
            expected_version=int(task.version),
            reason="operator_retry",
        )
        if isinstance(res, TaskRecord):
            task = res
    elif task.stage is Stage.SNAPSHOTTING:
        next_stage = Stage.COLLECTING_EXTERNAL_REVIEWS if wf_scheduler.enabled() else Stage.BUILDING_CONTEXT
        res = tm.transition(
            task.task_id,
            next_stage,
            expected_version=int(task.version),
            reason="operator_retry_resume_snapshot",
        )
        if isinstance(res, TaskRecord):
            task = res

    replayed: list[str] = []
    dlq = DeadLetterQueue(backend)
    for entry in dlq.list_dead_letters(limit=100):
        if entry.task_id == task.task_id and not entry.replayed:
            dlq.replay_dead_letter(entry.key)
            replayed.append(entry.subtask_id)

    with backend.lock(f"wfgraph-lock:{task.task_id}"):
        graph = TaskGraph.load(backend, task.task_id)
        if graph is not None:
            changed = False
            for nid, node in graph.nodes.items():
                if node.status in (SubTaskStatus.FAILED, SubTaskStatus.DEAD_LETTER, SubTaskStatus.CANCELLED):
                    node.status = SubTaskStatus.PLANNED
                    node.error = None
                    node.completed_at = None
                    changed = True
                    if nid not in replayed:
                        replayed.append(nid)
            if changed:
                graph.save(backend)

    wf_scheduler.mark_pending(repo, pr_num, task.head_sha)
    durable_attempted = False
    durable_submitted: bool | None = None
    if durable.enabled() and not _workflow_shadow_only():
        durable_attempted = True
        try:
            durable.stage_workflow(
                task.task_id,
                {
                    "repo": repo,
                    "pr_number": pr_num,
                    "head_sha": task.head_sha,
                    "base_sha": getattr(task, "base_sha", None) or "",
                    "tenant_id": str(getattr(task, "tenant_id", "default") or "default"),
                },
            )
            durable_submitted = bool(durable.submit_workflow(task.task_id))
        except Exception as exc:
            durable_submitted = False
            log.warning("workflow retry durable submit failed (%s)", type(exc).__name__)
    dispatch_failed = durable_attempted and not durable_submitted
    Ledger(StoreAdapter(store)).append_event(
        repo,
        pr_num,
        task.head_sha,
        LedgerEvent(
            event_id=f"retry:{uuid.uuid4().hex[:10]}",
            kind="workflow_retried",
            idempotency_key=f"retry:{uuid.uuid4().hex[:10]}",
            payload={
                "task_id": task.task_id,
                "stage": task.stage.value,
                "replayed": replayed,
                "durable_submitted": durable_submitted,
                "durable_dispatch_failed": dispatch_failed,
                "summary": (
                    "workflow retried by operator (durable dispatch queued for orphan retry)"
                    if dispatch_failed
                    else "workflow retried by operator"
                ),
            },
        ),
    )
    return {
        "ok": not dispatch_failed,
        "partial": dispatch_failed,
        "state_updated": True,
        "durable_submitted": durable_submitted,
        "durable_dispatch_failed": dispatch_failed,
        "repo": repo,
        "pr_number": pr_num,
        "task_id": task.task_id,
        "stage": task.stage.value,
        "status": task.status,
        "replayed_subtasks": replayed,
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/workflow/cancel")
def cancel_pull_workflow(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    body: WorkflowCancelBody = Body(default_factory=WorkflowCancelBody),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    try:
        from workflow.context import Ledger, LedgerEvent, StoreAdapter
        from workflow.orchestrator import SubTaskStatus, TaskGraph
        from workflow.taskmaster import StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.context import Ledger, LedgerEvent, StoreAdapter  # type: ignore[no-redef]
        from backend.workflow.orchestrator import SubTaskStatus, TaskGraph  # type: ignore[no-redef]
        from backend.workflow.taskmaster import StoreTaskBackend, TaskMaster  # type: ignore[no-redef]

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = tm.current_task(repo, pr_num)
    if task is None:
        raise HTTPException(status_code=404, detail="workflow state not available")
    res = tm.cancel_task(task.task_id, reason=body.reason)
    if isinstance(res, dict) and res.get("conflict"):
        raise HTTPException(status_code=409, detail=str(res.get("detail") or res.get("conflict")))

    with backend.lock(f"wfgraph-lock:{res.task_id}"):
        graph = TaskGraph.load(backend, res.task_id)
        if graph is not None:
            for nid, node in list(graph.nodes.items()):
                if node.status in (SubTaskStatus.PLANNED, SubTaskStatus.RUNNING):
                    graph.mark_cancelled(nid, reason=body.reason)
            graph.save(backend)

    if durable.enabled():
        try:
            durable.cancel_workflow(res.task_id)
            durable.discard_workflow(res.task_id)
        except Exception as exc:
            log.warning("workflow cancel durable call failed (%s)", type(exc).__name__)
    Ledger(StoreAdapter(store)).append_event(
        repo,
        pr_num,
        res.head_sha,
        LedgerEvent(
            event_id=f"cancel:{uuid.uuid4().hex[:10]}",
            kind="workflow_cancelled",
            idempotency_key=f"cancel:{uuid.uuid4().hex[:10]}",
            payload={"task_id": res.task_id, "reason": body.reason, "summary": f"workflow cancelled: {body.reason}"},
        ),
    )
    return {
        "ok": True,
        "repo": repo,
        "pr_number": pr_num,
        "task_id": res.task_id,
        "stage": res.stage.value,
        "status": res.status,
        "cancelled": res.cancelled,
        "cancel_reason": res.cancel_reason,
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/workflow/verify")
async def verify_pull_workflow(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    body: WorkflowVerifyBody = Body(default_factory=WorkflowVerifyBody),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    raw_provider = str(body.provider or "").strip().lower() or "auto"
    _remote_providers = frozenset({"codesandbox", "vercel", "upstash_box", "box"})
    if _tenant_restricted(ctx):
        if raw_provider in ("local", "local_bwrap"):
            raise HTTPException(status_code=403, detail="local host execution requires platform operator privileges")
        if raw_provider == "auto":
            eff_provider = "codesandbox"
        elif raw_provider in _remote_providers:
            eff_provider = raw_provider
        else:
            raise HTTPException(status_code=400, detail=f"unsupported remote sandbox provider: {raw_provider}")
    else:
        eff_provider = raw_provider
    try:
        from sandboxes.execution import run_operator_smoke_test
        from workflow.budgets import BudgetLedger, UsageEvent
        from workflow.context import Ledger, LedgerEvent, StoreAdapter
        from workflow.taskmaster import StoreTaskBackend, TaskMaster
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.sandboxes.execution import run_operator_smoke_test  # type: ignore[no-redef]
        from backend.workflow.budgets import BudgetLedger, UsageEvent  # type: ignore[no-redef]
        from backend.workflow.context import Ledger, LedgerEvent, StoreAdapter  # type: ignore[no-redef]
        from backend.workflow.taskmaster import StoreTaskBackend, TaskMaster  # type: ignore[no-redef]

    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = await asyncio.to_thread(tm.current_task, repo, pr_num)
    head_sha = task.head_sha if task is not None else await asyncio.to_thread(_resolve_pr_head_from_store, repo, pr_num)
    if not head_sha:
        raise HTTPException(status_code=404, detail="workflow state not available")

    # Never accept arbitrary user-supplied shell/argv commands over HTTP; run the fixed
    # server-defined probe and mark it explicitly as a provider smoke test (never full PR checkout verification).
    smoke = await run_operator_smoke_test(provider=eff_provider, command=None, commit_sha=head_sha)
    smoke = dict(smoke)
    smoke["verification_kind"] = "provider_smoke_test"
    smoke["smoke_test"] = True
    smoke["verified_pr_checkout"] = False
    await asyncio.to_thread(
        store.rset_json,
        f"wfsandbox:{repo.lower()}:{pr_num}:{head_sha.lower()}",
        smoke,
        ex=14 * 24 * 3600,
    )
    if task is not None:
        try:
            await asyncio.to_thread(
                BudgetLedger(backend).record,
                UsageEvent(
                    tenant_id=str(getattr(task, "tenant_id", "default") or "default"),
                    repo=repo,
                    pr_key=f"{repo}#{pr_num}",
                    workflow_id=task.task_id,
                    provider=str(smoke.get("provider") or ""),
                    sandbox_seconds=float(smoke.get("duration_s") or 0.0),
                ),
            )
        except Exception as exc:
            log.debug("workflow verify budget record failed (%s)", type(exc).__name__)
    await asyncio.to_thread(
        Ledger(StoreAdapter(store)).append_event,
        repo,
        pr_num,
        head_sha,
        LedgerEvent(
            event_id=f"verify:{uuid.uuid4().hex[:10]}",
            kind="verification_smoke_executed",
            idempotency_key=f"verify:{uuid.uuid4().hex[:10]}",
            payload={
                "provider": smoke.get("provider"),
                "smoke_ok": bool(smoke.get("ok")),
                "pr_verified": False,
                "verification_kind": "provider_smoke_test",
                "status": smoke.get("status"),
                "summary": f"provider smoke test ({smoke.get('provider')}): {smoke.get('status')} (PR commit not checked out)",
            },
        ),
    )
    return {
        "ok": False,
        "smoke_ok": bool(smoke.get("ok")),
        "pr_verified": False,
        "verification_kind": "provider_smoke_test",
        "repo": repo,
        "pr_number": pr_num,
        "head_sha": head_sha,
        "verification": smoke,
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/workflow/budget")
def set_pull_workflow_budget(
    owner: str,
    name: str,
    pr_number: int,
    body: WorkflowBudgetBody,
    request: Request,
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    try:
        from workflow.budgets import BudgetLedger
        from workflow.taskmaster import BudgetMode, StoreTaskBackend, TaskMaster, budget_for
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.budgets import BudgetLedger  # type: ignore[no-redef]
        from backend.workflow.taskmaster import BudgetMode, StoreTaskBackend, TaskMaster, budget_for  # type: ignore[no-redef]

    try:
        mode = BudgetMode(body.mode.strip().upper())
    except ValueError:
        raise HTTPException(
            status_code=422,
            detail="mode must be one of: BUDGET, BALANCED, PRECISE, ULTRA",
        )
    backend = StoreTaskBackend(store)
    tm = TaskMaster(backend)
    task = tm.current_task(repo, pr_num)
    if task is None:
        raise HTTPException(status_code=404, detail="workflow state not available")
    with backend.lock(f"wflock:{task.task_id}"):
        rec = tm.get_task(task.task_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="workflow state not available")
        cfg = budget_for(mode, "normal")
        rec.budget_mode = mode.value
        rec.budget_allocation = cfg.model_dump(mode="json")
        rec.version += 1
        tm._save(rec)
        task = rec
    summary = BudgetLedger(backend).workflow_budget_summary(task.task_id, budget_mode=mode.value)
    return {
        "ok": True,
        "repo": repo,
        "pr_number": pr_num,
        "task_id": task.task_id,
        "mode": mode.value,
        "budget": summary,
    }


@app.get("/repos/{owner}/{name}/merge-gate/enforcement")
async def get_merge_gate_enforcement(
    owner: str,
    name: str,
    request: Request,
    branch: str = Query(default="main", min_length=1, max_length=200),
    required_check_name: str | None = Query(default=None, min_length=1, max_length=200),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    _require_tenant_repo(request, repo)
    await asyncio.to_thread(runtime_settings.refresh)
    ctx = _tenant_ctx(request)
    tenant_arg = ctx.tenant_id if _tenant_restricted(ctx) else None
    token, token_kind = await github_app.token_for_repo(repo, tenant_id=tenant_arg)
    try:
        from workflow.gate import inspect_branch_protection_enforcement
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.gate import inspect_branch_protection_enforcement  # type: ignore[no-redef]
    async with gh_http.client(timeout=15.0) as http:
        audit = await inspect_branch_protection_enforcement(
            http,
            repo,
            branch,
            required_check_name=required_check_name,
            publication_type="app" if token_kind == "app" else "pat",
            token=token or None,
        )
    out = audit.model_dump(mode="json")
    try:
        await asyncio.to_thread(store.rset_json, f"wf-enforce:{repo.lower()}:{branch}", out, ex=3600)
    except Exception as exc:
        log.debug("merge-gate enforcement cache write failed (%s)", type(exc).__name__)
    return out


@app.post("/sandboxes/smoke-test")
async def post_sandbox_smoke_test(
    request: Request,
    body: SandboxSmokeTestBody = Body(default_factory=SandboxSmokeTestBody),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    if _tenant_restricted(ctx):
        raise HTTPException(status_code=403, detail="platform operator privileges required for sandbox smoke tests")
    try:
        from sandboxes.execution import provider_health_check, run_operator_smoke_test
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.sandboxes.execution import provider_health_check, run_operator_smoke_test  # type: ignore[no-redef]
    # Fixed server-defined smoke probe only; client command overrides are never accepted.
    smoke = await run_operator_smoke_test(provider=body.provider, command=None)
    health = provider_health_check()
    return {
        "ok": bool(smoke.get("ok")),
        "smoke_test": smoke,
        "provider_health": health,
    }


@app.get("/workflow/reputation")
def get_workflow_reputation(request: Request) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    try:
        from workflow.reviewer_memory import DIMENSIONS, ReviewerMemory
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.reviewer_memory import DIMENSIONS, ReviewerMemory  # type: ignore[no-redef]
    snap_key = f"wfrepmem:tenant:{ctx.tenant_id}" if _tenant_restricted(ctx) else "wfrepmem:snapshot"
    mem = ReviewerMemory.load_from_store(store, key=snap_key)
    snap = mem.snapshot()
    reviewers_list = [
        {
            "provider": prov,
            "confirmed": int(st.get("confirmed_unique", 0)),
            "false_positives": int(st.get("false_positives", 0)),
            "duplicates": int(st.get("duplicates", 0)),
            "total": int(st.get("total", 0)),
            "precision": mem.precision(prov),
            "smoothed_precision": mem.smoothed_precision(prov),
            "duplicate_rate": mem.duplicate_rate(prov),
        }
        for prov, st in sorted(snap.items())
    ]
    return {
        "tenant_id": ctx.tenant_id,
        "providers": snap,
        "reviewers": reviewers_list,
        "dimensions": {dim: mem.dimension_snapshot(dim) for dim in DIMENSIONS},
        "routing_hints": mem.routing_hints(),
    }


@app.get("/workflow/learning")
def list_workflow_learning(
    request: Request,
    status: str | None = Query(default=None),
    repo: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    try:
        from workflow.learning import LearningEngine
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.learning import LearningEngine  # type: ignore[no-redef]
    engine = LearningEngine(store_mod=store)
    items = engine.list_proposals(
        tenant_id=ctx.tenant_id,
        status=status or None,
        source_repo=repo or None,
    )
    return {
        "tenant_id": ctx.tenant_id,
        "items": [p.model_dump(mode="json") for p in items],
    }


@app.post("/workflow/learning/{proposal_id}/approve")
def approve_workflow_learning(
    proposal_id: str,
    request: Request,
    body: LearningApproveBody = Body(default_factory=LearningApproveBody),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    try:
        from workflow.learning import LearningEngine
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.learning import LearningEngine  # type: ignore[no-redef]
    engine = LearningEngine(store_mod=store)
    # Restricted tenants always record authenticated ctx.user_id (never forged body.approver)
    # and can never bypass the offline evaluation gate via client-supplied policy_allows_auto.
    approver = (
        (ctx.user_id or ctx.tenant_id or "operator").strip()
        if not ctx.legacy
        else (body.approver or ctx.user_id or "operator").strip()
    )
    try:
        proposal = engine.approve_proposal(
            proposal_id,
            approver=approver,
            policy_allows_auto=False,
            tenant_id=ctx.tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"ok": True, "proposal": proposal.model_dump(mode="json")}


@app.post("/workflow/learning/{proposal_id}/rollback")
def rollback_workflow_learning(
    proposal_id: str,
    request: Request,
    body: LearningRollbackBody = Body(default_factory=LearningRollbackBody),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    try:
        from workflow.learning import LearningEngine
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.workflow.learning import LearningEngine  # type: ignore[no-redef]
    engine = LearningEngine(store_mod=store)
    actor = (
        (ctx.user_id or ctx.tenant_id or "operator").strip()
        if not ctx.legacy
        else (body.actor or ctx.user_id or "operator").strip()
    )
    try:
        proposal = engine.rollback_proposal(
            proposal_id,
            actor=actor,
            reason=body.reason,
            tenant_id=ctx.tenant_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"ok": True, "proposal": proposal.model_dump(mode="json")}


def _require_tenant_repo(request: Request, repo: str) -> None:
    """403 when a restricted tenant tries to read a repo it has not enabled."""
    ctx = _tenant_ctx(request)
    if not _tenant_restricted(ctx):
        return
    if not tenancy.repo_allowed(ctx, repo, _request_visible_agents(request, ctx)):
        raise HTTPException(status_code=403, detail="repository is not enabled for your organization")


async def _detail_runs_async() -> list[dict[str, Any]]:
    try:
        keys = await store.arkeys("run:*")
        return [r for r in await store.arget_json_many(keys) if isinstance(r, dict)]
    except Exception:
        return []


def _detail_fixes_sync(repo: str, pr_num: int) -> list[dict[str, Any]]:
    try:
        return autofix_mod.list_fix_runs(repo, pr_num)
    except Exception:
        return []


def _detail_activity_sync(repo: str, pr_num: int) -> list[dict[str, Any]]:
    try:
        return events.pr_activity(repo, pr_num, limit=20)
    except Exception:
        return []


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/detail")
async def get_pull_detail(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    """Aggregate everything the web PR-detail page needs in one read.

    PR metadata (best-effort GitHub snapshot), readiness report + findings +
    pre-merge checks, the latest walkthrough-bearing run, the latest design
    run (screenshots/verdict), AI-fix history, and recent PR activity.
    """
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    _detail_ctx = _tenant_ctx(request)
    (
        checks_rec,
        stored_report,
        stored_findings,
        activity_stale,
        records,
        snapshot,
        fixes,
        activity,
        visual,
    ) = await asyncio.gather(
        asyncio.to_thread(review_mod.get_custom_check_results, repo, pr_num),
        asyncio.to_thread(merge_mod.get_stored_readiness, repo, pr_num),
        asyncio.to_thread(review_mod.list_pr_findings, repo, pr_num),
        asyncio.to_thread(events.is_dirty, repo, pr_num),
        _detail_runs_async(),
        _fetch_pr_snapshot(repo, pr_num),
        asyncio.to_thread(_detail_fixes_sync, repo, pr_num),
        asyncio.to_thread(_detail_activity_sync, repo, pr_num),
        asyncio.to_thread(_load_visual_summary_for_pr, repo, pr_num, _detail_ctx),
    )
    checks_rec = checks_rec or {}
    readiness = {
        "report": stored_report,
        "findings": stored_findings,
        "activity_stale": activity_stale,
        "pre_merge_checks": checks_rec.get("checks") or [],
        "linked_issues": checks_rec.get("linked_issues") or [],
    }
    pr_meta: dict[str, Any] | None = None
    if isinstance(snapshot, dict):
        head = snapshot.get("head") if isinstance(snapshot.get("head"), dict) else {}
        base = snapshot.get("base") if isinstance(snapshot.get("base"), dict) else {}
        user = snapshot.get("user") if isinstance(snapshot.get("user"), dict) else {}
        pr_meta = {
            "title": snapshot.get("title") or "",
            "author": user.get("login") or "",
            "state": snapshot.get("state") or "",
            "draft": bool(snapshot.get("draft")),
            "head_ref": head.get("ref") or "",
            "base_ref": base.get("ref") or "",
            "head_sha": head.get("sha") or "",
            "url": snapshot.get("html_url") or "",
            "created_at": snapshot.get("created_at") or "",
            "updated_at": snapshot.get("updated_at") or "",
        }
    # Latest runs for this PR: walkthrough (code review) + design add-on.
    walkthrough: dict[str, Any] | None = None
    latest_design_run: dict[str, Any] | None = None
    latest_code_review_run: dict[str, Any] | None = None
    pr_runs = [
        r for r in records
        if str(r.get("repo") or "").lower() == repo.lower() and int(r.get("pr_number") or 0) == pr_num
    ]
    # Same visibility rule as /runs/{run_id}: repo access alone must not leak
    # another tenant's walkthrough/design run for a shared repository.
    if _tenant_restricted(_detail_ctx):
        _visible = _request_visible_agents(request, _detail_ctx)
        pr_runs = [r for r in pr_runs if _run_visible(_detail_ctx, r, _visible)]
    pr_runs.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    for rec in pr_runs:
        if (
            str(rec.get("agent_kind") or "").lower() == "design"
            or isinstance(rec.get("design_review"), dict)
            or rec.get("screenshots")
        ):
            if latest_design_run is None:
                latest_design_run = rec
        elif not dm.is_addon_kind(rec.get("agent_kind")):
            if latest_code_review_run is None:
                latest_code_review_run = rec
            if walkthrough is None and isinstance(rec.get("walkthrough"), dict):
                walkthrough = rec["walkthrough"]
        if walkthrough is not None and latest_design_run is not None:
            break
    return {
        "repo": repo,
        "pr_number": pr_num,
        "pr": pr_meta,
        "readiness": readiness,
        "walkthrough": walkthrough,
        "latest_design_run": latest_design_run,
        "latest_code_review_run": latest_code_review_run,
        "latest_run": pr_runs[0] if pr_runs else None,
        "fixes": fixes,
        "activity": activity,
        "visual": visual,
    }


# ---------------------------------------------------------------------------
# Multi-tenancy: tenant identity, members, audit log (dashboard-proxied)
# ---------------------------------------------------------------------------


@app.get("/tenancy/me")
def get_tenancy_me(request: Request) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    tenant = None
    if not ctx.legacy:
        try:
            tenant = tenancy.get_tenant(ctx.tenant_id)
        except Exception:
            tenant = None
    return {
        "tenantId": ctx.tenant_id,
        "tenant_id": ctx.tenant_id,
        "userId": ctx.user_id,
        "user_id": ctx.user_id,
        "role": ctx.role,
        "legacy": ctx.legacy,
        "tenant": tenant,
    }


@app.get("/tenancy/members")
def get_tenancy_members(request: Request) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    items = tenancy.list_members(ctx.tenant_id) if not ctx.legacy else []
    return {"tenantId": ctx.tenant_id, "items": items}


@app.get("/tenancy/audit")
def get_tenancy_audit(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    items = [] if ctx.legacy else tenancy.list_audit(ctx.tenant_id, limit=limit)
    return {"tenantId": ctx.tenant_id, "items": items}


class BindInstallationBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    installation_id: int = Field(gt=0)
    tenant_id: str | None = None
    account_login: str = ""
    account_type: str = ""
    permissions: dict[str, Any] | None = None
    repos: list[str] | None = None
    repo_ids: dict[str, int] | None = None


class MigrateLegacyBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    tenant_id: str | None = None


@app.get("/tenancy/installations")
def get_tenancy_installations(request: Request) -> dict[str, Any]:
    _require_auth(request)
    ctx = _tenant_ctx(request)
    records = tenancy.list_tenant_installations(ctx.tenant_id)
    return {
        "tenantId": ctx.tenant_id,
        "tenant_id": ctx.tenant_id,
        "items": [r.model_dump() for r in records],
    }


@app.post("/tenancy/installations/bind")
def bind_tenancy_installation(body: BindInstallationBody, request: Request) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    if _tenant_restricted(ctx):
        # Initial binding and authoritative repo/installation metadata require platform operator
        # privileges (or a verified GitHub App installation callback), preventing unverified claims.
        raise HTTPException(
            status_code=403,
            detail="platform operator privileges required to bind installations",
        )
    target_tid = (body.tenant_id or "").strip() or ctx.tenant_id
    try:
        rec = tenancy.bind_installation(
            body.installation_id,
            target_tid,
            account_login=body.account_login,
            account_type=body.account_type,
            permissions=body.permissions,
            repos=body.repos,
            repo_ids=body.repo_ids,
            allow_reassign=True,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if rec.status == "active":
        for r in rec.repositories:
            github_app.remember_installation(r, rec.installation_id)
    return {
        "ok": True,
        "tenantId": rec.tenant_id,
        "tenant_id": rec.tenant_id,
        "installation": rec.model_dump(),
    }


@app.post("/tenancy/migrate-legacy")
def migrate_legacy_tenancy(
    request: Request,
    body: MigrateLegacyBody = Body(default_factory=MigrateLegacyBody),
) -> dict[str, Any]:
    _require_auth(request)
    ctx = _require_admin(request)
    if _tenant_restricted(ctx):
        raise HTTPException(status_code=403, detail="platform operator privileges required for legacy migration")
    target_tid = body.tenant_id or ctx.tenant_id
    try:
        res = tenancy.migrate_legacy_to_tenant(target_tid)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"ok": True, **res}


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/readiness/recompute")
async def recompute_pull_readiness(owner: str, name: str, pr_number: int, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    await asyncio.to_thread(runtime_settings.refresh)
    merged_cfg, pr_snapshot = await _resolve_readiness_inputs(repo, pr_num)
    raw_weights = merged_cfg.get("weights")
    weights = raw_weights if isinstance(raw_weights, dict) and raw_weights else None
    res = await merge_mod.recompute_pr_readiness(
        repo, pr_num, agent_config=merged_cfg, weights=weights, pr_data=pr_snapshot
    )
    return {
        "report": res["report"],
        "published": {
            "published": bool(res.get("published")),
            "merge_gate": res.get("merge_gate"),
            "auth_kind": res.get("auth_kind"),
            "check_run": res.get("check_run"),
            "commit_status": res.get("commit_status"),
            "comment": res.get("comment"),
        },
    }


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/findings")
def get_pull_findings(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    state: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    return {
        "repo": repo,
        "pr_number": pr_num,
        "findings": review_mod.list_pr_findings(repo, pr_num, state=state or None),
    }


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/findings.sarif")
def get_pull_findings_sarif(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    state: str | None = Query(default="open"),
) -> dict[str, Any]:
    """Stored findings as a SARIF 2.1.0 log (GitHub code-scanning upload format)."""
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    return review_mod.findings_to_sarif(review_mod.list_pr_findings(repo, pr_num, state=state or None))


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/findings/{fingerprint}/state")
async def update_pull_finding_state(
    owner: str,
    name: str,
    pr_number: int,
    fingerprint: str,
    body: FindingStateBody,
    request: Request,
    tasks: BackgroundTasks,
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    if not dm._FINGERPRINT_RE.fullmatch(fingerprint):
        raise HTTPException(status_code=400, detail="invalid fingerprint")
    fkey = dm.finding_key(repo, pr_num, fingerprint)
    existing = await store.arget_json(fkey)
    if not isinstance(existing, dict):
        raise HTTPException(status_code=404, detail="finding not found")

    memory_created: dict[str, Any] | None = None
    if body.state == "dismissed":
        dismissal = await asyncio.to_thread(
            memory_mod.record_finding_dismissal,
            repo,
            pr_num,
            fingerprint,
            finding=existing,
            reason=body.reason or "",
        )
        updated = await store.arget_json(fkey)
        if not isinstance(updated, dict):
            updated = {**existing, "state": "dismissed", "fingerprint": fingerprint}
        if isinstance(dismissal.get("memory"), dict):
            memory_created = dismissal["memory"]
    else:
        updated = await asyncio.to_thread(
            review_mod.set_finding_state,
            repo,
            pr_num,
            fingerprint,
            body.state,
            reason=body.reason,
        )
        if not isinstance(updated, dict):
            raise HTTPException(status_code=404, detail="finding not found")
        await store.arset(dm.dirty_key(repo, pr_num), _now_iso(), ex=dm.DIRTY_TTL_S)

    # Trigger readiness recompute so score & checklist reflect the finding change.
    tasks.add_task(_bg_recompute_readiness, repo, pr_num)
    return {"finding": updated, "memory_created": memory_created}


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/review")
async def trigger_manual_pr_review(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    tasks: BackgroundTasks,
    body: ManualReviewBody = Body(default_factory=ManualReviewBody),
) -> dict[str, Any]:
    if not _review_operator_ok(request, f"{owner}/{name}"):
        if os.getenv("BACKEND_REVIEW_TOKEN", "").strip() and not _get_api_token():
            raise HTTPException(status_code=401, detail="invalid or missing API token")
        _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    await asyncio.to_thread(runtime_settings.refresh)
    # Resolve the agent through the requesting tenant's visible agents only:
    # a global first-match could belong to another tenant and would overwrite
    # the queued record's tenant stamp when the review executes.
    _ctx = _tenant_ctx(request)
    _cfg = await _find_repo_agent(repo)
    if _tenant_restricted(_ctx) and (
        _cfg is None or tenancy.agent_tenant(_cfg) != _ctx.tenant_id
    ):
        _cfg = _agent_v2({"id": "manual", "name": "PR Agent", "tenant_id": _ctx.tenant_id, "runtime_mode": "review_only"})
    if body.queued:
        # Queued path: dispatch through enqueue_dispatch/SandboxRouter so the
        # agent's runtime_mode is honoured (ephemeral agents reach a billed
        # sandbox, with head sha + server-derived test_command). A
        # tenant-restricted manual default cfg is already review_only.
        # enqueue_dispatch itself falls back to in-process execution when the
        # durable worker is unavailable, matching webhook runs.
        run_id = _new_id("rev-")
        cfg = dict(_cfg or _agent_v2({"id": "manual", "name": "PR Agent"}))
        try:
            sha, _head_ref, _title = await _fetch_pr_head_meta(repo, pr_num, "")
        except Exception:
            sha = ""
        test_command = await asyncio.to_thread(_repo_test_command, repo)
        record: dict[str, Any] = {
            "run_id": run_id, "repo": repo, "pr_number": pr_num, "action": "manual",
            "sha": sha,
            "tenant_id": "default" if _ctx.legacy else _ctx.tenant_id,
            "agent_id": cfg.get("id") or "manual",
            "status": "queued", "created_at": _now_iso(), "logs": [],
        }
        await store.arset_json(f"run:{run_id}", record)
        pr_job = {"repo": repo, "pr_number": pr_num, "sha": sha, "action": "manual",
                  "force_full": bool(body.force_full), "test_command": test_command}
        accepted = await asyncio.to_thread(enqueue_dispatch, cfg, pr_job, run_id)
        if accepted is None:
            raise HTTPException(status_code=503, detail="Run could not be queued. Try again later.")
        return {"run_id": run_id, "status": "queued", "durable": bool(accepted)}
    # Synchronous API path intentionally returns the structured review inline;
    # sandbox routing happens on the queued path above.
    _sync_kwargs: dict[str, Any] = {"force_full": body.force_full}
    if _cfg is not None:
        _sync_kwargs["agent_cfg"] = _cfg
    return await _run_manual_review_for_pr(repo, pr_num, **_sync_kwargs)


@app.get("/repos/{owner}/{name}/config")
async def get_repo_config(
    owner: str,
    name: str,
    request: Request,
    ref: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    await asyncio.to_thread(runtime_settings.refresh)
    token, _ = await github_app.token_for_repo(repo)
    target_ref = (ref or "").strip()
    if not target_ref and token:
        try:

            async with gh_http.client(timeout=10.0) as client:
                r = await client.get(
                    f"https://api.github.com/repos/{repo}",
                    headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
                )
            if r.status_code == 200:
                target_ref = str((r.json() or {}).get("default_branch") or "").strip()
        except Exception:
            target_ref = ""
    if not target_ref:
        target_ref = "main"
    cfg, source = await review_mod.load_repo_config_with_source(repo, target_ref, token)
    return {"repo": repo, "config": cfg.model_dump(), "source": source, "filename": cfg._source_filename}


@app.get("/repos/{owner}/{name}/pulls")
async def list_repo_pulls(
    owner: str,
    name: str,
    request: Request,
    state: str = Query(default="open"),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    """List pull requests directly from GitHub for a repository so users can trigger reviews on any PR."""
    _require_auth(request)
    repo = _require_repo(owner, name)
    gh_state = state if state in ("open", "closed", "all") else "open"
    await asyncio.to_thread(runtime_settings.refresh)
    token, _ = await github_app.token_for_repo(repo)
    if not token:
        raise HTTPException(status_code=503, detail="no GitHub credentials configured for this repository")

    try:
        async with gh_http.client(timeout=15.0) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repo}/pulls",
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                params={"state": gh_state, "per_page": limit, "sort": "updated", "direction": "desc"},
            )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"GitHub request failed: {type(exc).__name__}")
    if resp.status_code != 200:
        raise HTTPException(status_code=resp.status_code if resp.status_code < 500 else 502, detail=f"GitHub returned HTTP {resp.status_code}")
    raw = resp.json()
    items: list[dict[str, Any]] = []
    if isinstance(raw, list):
        for pr in raw:
            if not isinstance(pr, dict):
                continue
            user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
            head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
            base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
            items.append({
                "number": pr.get("number"),
                "title": str(pr.get("title") or ""),
                "state": str(pr.get("state") or "open"),
                "draft": bool(pr.get("draft", False)),
                "author": str(user.get("login") or ""),
                "url": str(pr.get("html_url") or ""),
                "head_ref": str(head.get("ref") or ""),
                "base_ref": str(base.get("ref") or ""),
                "updated_at": str(pr.get("updated_at") or ""),
            })
    return {"repo": repo, "items": items}


ANALYTICS_HISTORY_TTL_S = 120 * 24 * 3600
_ANALYTICS_HISTORY_MAX_DAYS = 90


def _analytics_snapshot_key(scope: str, day: str) -> str:
    return f"analytics:daily:{scope}:{day}"


def _compact_analytics(payload: dict[str, Any], day: str) -> dict[str, Any]:
    prs = payload.get("prs") or {}
    findings = payload.get("findings") or {}
    memory = payload.get("memory") or {}
    runs = payload.get("runs") or {}
    return {
        "date": day,
        "prs_open": prs.get("open"),
        "prs_merged": prs.get("merged"),
        "avg_score": prs.get("avg_score"),
        "bands": prs.get("bands"),
        "findings_total": findings.get("total"),
        "findings_by_state": findings.get("by_state"),
        "signal_rate": findings.get("signal_rate"),
        "memory_total": memory.get("total"),
        "runs_completed": runs.get("completed"),
        "runs_failed": runs.get("failed"),
    }


def _record_analytics_snapshot(scope: str, payload: dict[str, Any]) -> bool:
    """Upsert today's compact snapshot for ``scope`` (last write of the day wins)."""
    day = datetime.now(timezone.utc).date().isoformat()
    try:
        store.rset_json(_analytics_snapshot_key(scope, day), _compact_analytics(payload, day),
                        ex=ANALYTICS_HISTORY_TTL_S)
        return True
    except Exception as exc:
        log.debug("analytics snapshot write failed for %s (%s)", scope, type(exc).__name__)
        return False


def _analytics_history(scope: str, days: int) -> list[dict[str, Any]]:
    """Daily snapshots for the last ``days`` days, oldest first (missing days omitted)."""
    today = datetime.now(timezone.utc).date()
    keys = [
        _analytics_snapshot_key(scope, (today - timedelta(days=offset)).isoformat())
        for offset in range(max(1, min(days, _ANALYTICS_HISTORY_MAX_DAYS)) - 1, -1, -1)
    ]
    try:
        return [rec for rec in store.rget_json_many(keys) if isinstance(rec, dict)]
    except Exception:
        return []


def _record_daily_global_analytics() -> None:
    """Reaper hook: capture one global snapshot per day even if nobody opens the page."""
    day = datetime.now(timezone.utc).date().isoformat()
    lock_key = f"analytics:daily-lock:{day}"
    token = uuid.uuid4().hex
    if not store.rset(lock_key, token, ex=26 * 3600, nx=True):
        return
    wrote = False
    try:
        wrote = _record_analytics_snapshot("all", _compute_analytics(None, None))
    finally:
        if not wrote:
            with suppress(Exception):
                store.rdelete_if_equal(lock_key, token)


@app.get("/analytics")
def get_analytics(
    request: Request,
    repo: str | None = Query(default=None),
    history_days: int = Query(default=30, ge=0, le=_ANALYTICS_HISTORY_MAX_DAYS),
) -> dict[str, Any]:
    """Aggregate PR readiness, review findings quality, memory, and run telemetry from Redis.

    ``history`` carries up to ``history_days`` daily snapshots (oldest first)
    so the dashboard can show trends, not just the current snapshot. Tenant-
    restricted views get no history until snapshot keys include the tenant.
    """
    _require_auth(request)
    clean_repo = (repo or "").strip() or None
    if clean_repo is not None and not dm.valid_repo(clean_repo):
        raise HTTPException(status_code=400, detail="invalid repository name")
    _actx = _tenant_ctx(request)
    payload = _compute_analytics(clean_repo, _actx)
    if not _tenant_restricted(_actx):
        scope = clean_repo.lower() if clean_repo else "all"
        _record_analytics_snapshot(scope, payload)
        payload["history"] = _analytics_history(scope, history_days) if history_days else []
    else:
        payload["history"] = []
    return payload


def _compute_analytics(clean_repo: str | None, _actx: tenancy.TenantContext | None) -> dict[str, Any]:
    repo_low = clean_repo.lower() if clean_repo else None

    # Restricted tenants only ever see their enabled repositories' data.
    _restricted = _actx is not None and _tenant_restricted(_actx)
    _visible_agents: list[dict[str, Any]] = []
    _allowed_repos: set[str] = set()
    if _restricted:
        _visible_agents = _visible_agents_sync(_actx)
        _allowed_repos = tenancy.tenant_repo_union(_visible_agents)
        if clean_repo and repo_low not in _allowed_repos:
            raise HTTPException(status_code=403, detail="repository is not enabled for your organization")

    # 1. PR Inbox & Readiness metrics
    all_prs = merge_mod.list_inbox_prs(repo=clean_repo, state="all")
    if _restricted and not clean_repo:
        all_prs = [pr for pr in all_prs if str(pr.get("repo") or "").lower() in _allowed_repos]
    bands = {"ready": 0, "ready_with_nits": 0, "needs_work": 0, "blocked": 0}
    open_prs = 0
    merged_prs = 0
    scores: list[int] = []
    for pr in all_prs:
        st = str(pr.get("state") or "open").lower()
        if st == "open":
            open_prs += 1
        elif st == "merged":
            merged_prs += 1
        b = str(pr.get("band") or "needs_work")
        if b in bands:
            bands[b] += 1
        try:
            scores.append(int(pr.get("score")))
        except (TypeError, ValueError):
            pass
    avg_score = round(sum(scores) / len(scores), 1) if scores else None

    # 2. Findings quality breakdown
    finding_prefix = f"finding:{repo_low}:*" if repo_low else "finding:*"
    f_keys = store.rkeys(finding_prefix)
    if _restricted and not clean_repo:
        f_keys = [k for k in f_keys if k[len("finding:"):].split(":", 1)[0].lower() in _allowed_repos]
    by_severity = {"critical": 0, "major": 0, "minor": 0, "nit": 0}
    by_category: dict[str, int] = {}
    by_state = {"open": 0, "resolved": 0, "dismissed": 0, "outdated": 0}
    by_source = {"llm": 0, "tool": 0, "memory": 0}
    total_findings = 0
    for rec in store.rget_json_many(f_keys) if f_keys else []:
        if not isinstance(rec, dict):
            continue
        total_findings += 1
        sev = str(rec.get("severity") or "minor").lower()
        if sev in by_severity:
            by_severity[sev] += 1
        cat = str(rec.get("category") or "maintainability").lower()
        by_category[cat] = by_category.get(cat, 0) + 1
        fst = str(rec.get("state") or "open").lower()
        if fst in by_state:
            by_state[fst] += 1
        src = str(rec.get("source") or "llm").lower()
        if src in by_source:
            by_source[src] += 1

    actionable = by_state["open"] + by_state["resolved"]
    denom = actionable + by_state["dismissed"]
    signal_rate = round((actionable / denom) * 100, 1) if denom > 0 else None

    # 3. Repo memory metrics
    mem_prefix = f"mem:{repo_low}:*" if repo_low else "mem:*"
    m_keys = store.rkeys(mem_prefix)
    if _restricted and not clean_repo:
        m_keys = [
            k for k in m_keys
            if (k.split(":", 2)[1].lower() if len(k.split(":", 2)) >= 2 else "") in _allowed_repos
        ]
    mem_status = {"active": 0, "pending": 0, "archived": 0}
    mem_kind = {"learning": 0, "dismissed_pattern": 0, "repo_fact": 0, "incident": 0}
    top_learnings: list[dict[str, Any]] = []
    for k, rec in zip(m_keys, store.rget_json_many(m_keys)) if m_keys else []:
        if not isinstance(rec, dict):
            continue
        mst = str(rec.get("status") or "active").lower()
        if mst in mem_status:
            mem_status[mst] += 1
        mk = str(rec.get("kind") or "learning").lower()
        if mk in mem_kind:
            mem_kind[mk] += 1
        if mst == "active":
            parts = k.split(":", 2)
            m_repo = parts[1] if len(parts) >= 2 else ""
            top_learnings.append({
                "id": str(rec.get("id") or ""),
                "repo": m_repo,
                "kind": mk,
                "text": str(rec.get("text") or "")[:160],
                "hits": int(rec.get("hits") or 0),
                "blocking": bool(rec.get("blocking", False)),
            })
    top_learnings.sort(key=lambda x: (-x["hits"], x["text"]))

    # 4. Run telemetry
    run_keys = store.rkeys("run:*")
    run_counts = {"total": 0, "completed": 0, "failed": 0, "queued": 0, "running": 0}
    for rec in store.rget_json_many(run_keys) if run_keys else []:
        if not isinstance(rec, dict):
            continue
        if repo_low and str(rec.get("repo") or "").lower() != repo_low:
            continue
        if _restricted and _actx is not None and not _run_visible(_actx, rec, _visible_agents):
            continue
        run_counts["total"] += 1
        rst = str(rec.get("status") or "").lower()
        if rst in ("completed", "succeeded", "done", "completed_no_comment"):
            run_counts["completed"] += 1
        elif rst in ("failed", "error"):
            run_counts["failed"] += 1
        elif rst == "queued":
            run_counts["queued"] += 1
        elif rst in ("running", "approved"):
            run_counts["running"] += 1

    return {
        "repo": clean_repo,
        "prs": {
            "total": len(all_prs),
            "open": open_prs,
            "merged": merged_prs,
            "avg_score": avg_score,
            "bands": bands,
        },
        "findings": {
            "total": total_findings,
            "by_severity": by_severity,
            "by_category": by_category,
            "by_state": by_state,
            "by_source": by_source,
            "signal_rate": signal_rate,
        },
        "memory": {
            "total": sum(mem_status.values()),
            "by_status": mem_status,
            "by_kind": mem_kind,
            "top_learnings": top_learnings[:6],
        },
        "runs": run_counts,
    }


# ---------------------------------------------------------------------------
# Org-wide shared memory routes
# ---------------------------------------------------------------------------


def _require_org(org: str) -> str:
    if not dm.valid_org(org):
        raise HTTPException(status_code=400, detail="invalid organization name")
    return org


@app.get("/orgs/{org}/memory")
def get_org_memory(
    org: str,
    request: Request,
    status: str | None = Query(default=None),
    kind: str | None = Query(default=None),
) -> dict[str, Any]:
    _require_auth(request)
    clean_org = _require_org(org)
    items = memory_mod.list_org_memories(clean_org, status=status or None, kind=kind or None)
    return {"org": clean_org, "items": items}


@app.post("/orgs/{org}/memory")
def create_org_memory(org: str, body: MemoryCreateBody, request: Request) -> dict[str, Any]:
    _require_auth(request)
    clean_org = _require_org(org)
    if body.id is not None and str(body.id).strip():
        raise HTTPException(status_code=422, detail="id cannot be supplied when creating a memory entry")
    payload = body.model_dump(exclude={"id"})
    payload["source"] = "manual"
    try:
        return memory_mod.add_org_memory(clean_org, payload)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.patch("/orgs/{org}/memory/{mem_id}")
def patch_org_memory(
    org: str, mem_id: str, body: MemoryUpdateBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    clean_org = _require_org(org)
    clean_id = _require_mem_id(mem_id)
    patch = body.model_dump(exclude_none=True)
    try:
        updated = memory_mod.update_org_memory(clean_org, clean_id, patch)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if updated is None:
        raise HTTPException(status_code=404, detail="org memory entry not found")
    return updated


@app.delete("/orgs/{org}/memory/{mem_id}")
def delete_org_memory_route(org: str, mem_id: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    clean_org = _require_org(org)
    clean_id = _require_mem_id(mem_id)
    if not memory_mod.delete_org_memory(clean_org, clean_id):
        raise HTTPException(status_code=404, detail="org memory entry not found")
    return {"deleted": True}


# ---------------------------------------------------------------------------
# Repo Wiki routes (strictly opt-in per repository)
# ---------------------------------------------------------------------------


class WikiSettingsBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool | None = None
    auto_update_on_merge: bool | None = None
    drift_alerts: bool | None = None
    sync_policy_changes: bool | None = None
    cadence: Literal["every_merge", "daily", "weekly"] | None = None
    ignored_paths: list[str] | str | None = None


class WikiIndexBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    force: bool = False


class WikiAskBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: str = Field(min_length=1, max_length=1000)


@app.get("/repos/{owner}/{name}/wiki")
def get_repo_wiki(owner: str, name: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    return wiki_mod.get_wiki_state(repo)


@app.put("/repos/{owner}/{name}/wiki/settings")
def put_repo_wiki_settings(
    owner: str, name: str, body: WikiSettingsBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    patch = body.model_dump(exclude_none=True)
    updated = wiki_mod.update_wiki_settings(repo, patch)
    return {"repo": repo, "settings": updated, "has_index": wiki_mod.get_wiki_index(repo) is not None}


@app.post("/repos/{owner}/{name}/wiki/index")
async def trigger_repo_wiki_index(
    owner: str,
    name: str,
    request: Request,
    body: WikiIndexBody = Body(default_factory=WikiIndexBody),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    await asyncio.to_thread(runtime_settings.refresh)
    try:
        index = await wiki_mod.index_repo(repo, force=body.force)
        return {"repo": repo, "index": index}
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/repos/{owner}/{name}/wiki/index")
def delete_repo_wiki_index(owner: str, name: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    cleared = wiki_mod.clear_wiki_index(repo)
    return {"repo": repo, "cleared": cleared}


@app.post("/repos/{owner}/{name}/wiki/ask")
async def ask_repo_wiki(
    owner: str, name: str, body: WikiAskBody, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    await asyncio.to_thread(runtime_settings.refresh)
    try:
        return await wiki_mod.ask_wiki(repo, body.question)
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------------------------
# AI Coding Agent Fix routes ("Fix-It-For-Me")
# ---------------------------------------------------------------------------


class PullFixBody(BaseModel):
    model_config = ConfigDict(extra="ignore")

    fingerprints: list[str] = Field(default_factory=list, max_length=50)
    scope: Literal["single", "all-critical", "all-major", "all", "instruction"] = "single"
    instruction: str = Field(default="", max_length=2000)
    mode: Literal["auto", "preview", "suggest", "stacked", "push"] = "preview"
    author: str | None = Field(default=None, max_length=80)


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/fix")
async def run_pull_ai_fix(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    body: PullFixBody = Body(default_factory=PullFixBody),
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    await asyncio.to_thread(runtime_settings.refresh)

    resolved_mode: dm.FixMode
    if body.mode == "auto":
        agent = await _find_repo_agent(repo)
        agent_autofix = str((agent or {}).get("autofix") or "suggest")
        resolved_mode = (
            agent_autofix if agent_autofix in ("stacked", "push", "suggest") else "preview"
        )  # type: ignore[assignment]
    else:
        resolved_mode = body.mode  # type: ignore[assignment]

    return await autofix_mod.run_pr_fix(
        repo,
        pr_num,
        fingerprints=body.fingerprints or None,
        scope=body.scope,
        instruction=body.instruction,
        mode=resolved_mode,
        author=body.author,
    )


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/fixes")
def list_pull_ai_fixes(
    owner: str, name: str, pr_number: int, request: Request
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    return {"repo": repo, "pr_number": pr_num, "items": autofix_mod.list_fix_runs(repo, pr_num)}


# ---------------------------------------------------------------------------
# Visual Intelligence & Automated UI Verification API
# ---------------------------------------------------------------------------


def _visual_mod():
    try:
        from design import visual as visual_mod
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.design import visual as visual_mod  # type: ignore[no-redef]
    return visual_mod


class VisualStorageUnavailableError(RuntimeError):
    """Raised when a repository's configured visual artifact storage backend is unavailable."""


def _visual_artifact_store(storage_cfg: Any = None):
    vmod = _visual_mod()
    provider: str | None = None
    retention_days = vmod.storage.DEFAULT_RETENTION_DAYS if hasattr(vmod, "storage") else 14
    max_bytes = vmod.storage.DEFAULT_TENANT_QUOTA_BYTES if hasattr(vmod, "storage") else (250 * 1024 * 1024)
    if isinstance(storage_cfg, dict):
        raw_p = str(storage_cfg.get("provider") or "").strip().lower()
        provider = raw_p or None
        if storage_cfg.get("retention_days") is not None:
            retention_days = max(1, int(storage_cfg["retention_days"]))
        if storage_cfg.get("max_bytes") is not None:
            max_bytes = max(1024 * 1024, int(storage_cfg["max_bytes"]))
    elif storage_cfg is not None:
        raw_p = str(getattr(storage_cfg, "provider", "") or "").strip().lower()
        provider = raw_p or None
        if getattr(storage_cfg, "retention_days", None) is not None:
            retention_days = max(1, int(getattr(storage_cfg, "retention_days")))
        if getattr(storage_cfg, "max_bytes", None) is not None:
            max_bytes = max(1024 * 1024, int(getattr(storage_cfg, "max_bytes")))

    r2_endpoint = (os.getenv("HELIOS_R2_ENDPOINT") or os.getenv("S3_ENDPOINT_URL") or "").strip()
    r2_bucket = (os.getenv("HELIOS_R2_BUCKET") or os.getenv("S3_BUCKET") or "").strip()
    r2_key = (os.getenv("HELIOS_R2_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID") or "").strip()
    r2_secret = (os.getenv("HELIOS_R2_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY") or "").strip()
    has_r2_creds = bool(r2_endpoint and r2_bucket and r2_key and r2_secret)

    backend = None
    if provider in ("r2", "s3"):
        if not has_r2_creds:
            raise VisualStorageUnavailableError(
                f"Configured visual artifact storage provider '{provider}' is unavailable: S3/R2 credentials are missing."
            )
        backend = vmod.S3R2ArtifactBackend(
            endpoint_url=r2_endpoint,
            bucket=r2_bucket,
            access_key_id=r2_key,
            secret_access_key=r2_secret,
            region=(os.getenv("HELIOS_R2_REGION") or "auto").strip(),
        )
    elif provider in ("github_actions", "github_branch"):
        raise VisualStorageUnavailableError(
            f"Configured visual artifact storage provider '{provider}' is unavailable for direct API artifact storage."
        )
    elif provider is None and has_r2_creds:
        backend = vmod.S3R2ArtifactBackend(
            endpoint_url=r2_endpoint,
            bucket=r2_bucket,
            access_key_id=r2_key,
            secret_access_key=r2_secret,
            region=(os.getenv("HELIOS_R2_REGION") or "auto").strip(),
        )

    return vmod.VisualArtifactStore(
        backend=backend,
        kv_store=store,
        retention_days=retention_days,
        tenant_quota_bytes=max_bytes,
    )


def _visual_config_key(repo: str) -> str:
    return f"viscfg:{repo.lower()}"


def _load_repo_visual_config_with_error(
    repo: str, *, base_ref: str | None = None
) -> tuple[dict[str, Any], str | None]:
    try:
        from review.config import VisualVerificationConfig
    except ImportError:  # pragma: no cover
        from backend.review.config import VisualVerificationConfig  # type: ignore[no-redef]
    saved = store.rget_json(_visual_config_key(repo))
    if isinstance(saved, dict):
        try:
            return VisualVerificationConfig.model_validate(saved).model_dump(mode="json"), None
        except Exception:
            pass
    # Fall back to cached base-branch `.pragent.yaml` (nested under `config`, matched to PR base_ref when supplied).
    cached_cfg = store.rget_json(dm.repo_config_key(repo))
    if isinstance(cached_cfg, dict):
        cached_ref = str(cached_cfg.get("ref") or "").strip()
        inner = cached_cfg.get("config") if isinstance(cached_cfg.get("config"), dict) else None
        ref_ok = (not base_ref) or (cached_ref == base_ref)
        if ref_ok and cached_cfg.get("invalid_visual"):
            err_msg = str(cached_cfg.get("visual_error") or "Invalid visual_verification policy in base-branch config.")
            return VisualVerificationConfig().model_dump(mode="json"), err_msg
        if ref_ok and isinstance(inner, dict) and isinstance(inner.get("visual_verification"), dict):
            try:
                return VisualVerificationConfig.model_validate(inner["visual_verification"]).model_dump(mode="json"), None
            except Exception as exc:
                return VisualVerificationConfig().model_dump(mode="json"), str(exc)
    return VisualVerificationConfig().model_dump(mode="json"), None


async def _ensure_base_branch_config_cached(
    repo: str, base_ref: str | None, *, tenant_id: str | None = None
) -> None:
    """Populate the base-branch `.pragent.yaml` cache so visual policy isn't defaulted.

    No-op when an explicit saved visual override exists, the cache already
    matches ``base_ref``, or no ref/token is available. Best-effort.
    """
    ref = (base_ref or "").strip()
    if not ref:
        return
    try:
        if await store.arget_json(_visual_config_key(repo)):
            return
        cached = await store.arget_json(dm.repo_config_key(repo))
        if isinstance(cached, dict) and cached.get("ref") == ref:
            return
        token, _kind = await github_app.token_for_repo(repo, tenant_id=tenant_id)
        if token:
            await review_mod.load_repo_config(repo, ref, token, use_absent_cache=True)
    except Exception as exc:
        log.warning(
            "visual policy: could not load base-branch config for %s@%s (%s: %s)",
            repo, ref, type(exc).__name__, exc,
        )


def _load_repo_visual_config(repo: str, *, base_ref: str | None = None) -> dict[str, Any]:
    cfg, _ = _load_repo_visual_config_with_error(repo, base_ref=base_ref)
    return cfg


def _visual_tenant_scope(ctx: tenancy.TenantContext) -> str:
    """Explicit owner tenant scope for every dashboard tenant (including 'default')."""
    return (ctx.tenant_id or "default").strip().lower() or "default"


def _load_visual_summary_for_pr(
    repo: str,
    pr_number: int,
    ctx: tenancy.TenantContext,
) -> dict[str, Any] | None:
    try:
        vmod = _visual_mod()
        tenant_scope = _visual_tenant_scope(ctx)
        report = vmod.load_visual_report(store, repo, pr_number, tenant_id=tenant_scope)
        if report is None:
            return None
        return {
            "report_id": report.report_id,
            "status": report.status.value,
            "policy_mode": report.policy_mode.value,
            "baseline_sha": report.revision.effective_baseline_sha,
            "target_base_sha": report.revision.base_sha,
            "head_sha": report.revision.head_sha,
            "comparison_strategy": report.revision.comparison_strategy.value,
            "evidence_digest": report.evidence_digest,
            "checkpoints_count": len(report.checkpoints),
            "changed_count": sum(
                1 for c in report.checkpoints
                if c.classification.value not in ("UNCHANGED",)
            ),
            "blocking_count": len(report.blocking_findings),
            "new_a11y_violations": len(report.accessibility.new_violations),
            "mandatory_complete": report.coverage.mandatory_complete,
            "approved": report.has_valid_approval(),
            "verified_non_ui": bool(
                report.status.value == "NOT_APPLICABLE"
                and report.policy_mode.value != "off"
                and (report.plan.skipped_non_ui if report.plan is not None else False)
            ),
            "updated_at": report.updated_at,
        }
    except Exception:
        return None


class VisualApproveBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    head_sha: str = Field(min_length=7, max_length=64)
    baseline_sha: str = Field(min_length=7, max_length=64)
    evidence_digest: str = Field(min_length=8, max_length=128)
    reason: str = Field(default="", max_length=500)


class VisualVerifyBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    comparison_strategy: Literal["target_branch", "merge_base", "merge_candidate"] | None = None
    provider: str | None = Field(default=None, max_length=64)
    intentional_redesign: bool = False


async def _make_visual_publisher(
    repo: str,
    *,
    tenant_id: str | None = None,
) -> tuple[dict[str, str] | None, Any]:
    """Build GitHub auth headers and an idempotent visual check/comment publisher."""
    token, auth_kind = await github_app.token_for_repo(repo, tenant_id=tenant_id)
    if not token:
        return None, None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    dashboard_base = (os.getenv("HELIOS_DASHBOARD_URL") or os.getenv("DASHBOARD_URL") or "").strip()
    vmod = _visual_mod()

    async def _publish(rep):
        async with gh_http.client(timeout=20.0) as client:
            return await vmod.publish_visual_report(
                client,
                report=rep,
                headers=headers,
                auth_kind=auth_kind or "app",
                dashboard_base_url=dashboard_base,
            )

    return headers, _publish


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/visual")
def get_pull_visual(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    head_sha: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    """Fetch typed visual verification evidence, history, and policy config for a PR."""
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    ctx = _tenant_ctx(request)
    tenant_scope = _visual_tenant_scope(ctx)

    vmod = _visual_mod()
    report = vmod.load_visual_report(store, repo, pr_num, head_sha=head_sha, tenant_id=tenant_scope)
    history = vmod.list_visual_history(store, repo, pr_num, tenant_id=tenant_scope)
    base_ref = report.revision.target_branch if report is not None else None
    cfg, cfg_err = _load_repo_visual_config_with_error(repo, base_ref=base_ref)
    out: dict[str, Any] = {
        "repo": repo,
        "pr_number": pr_num,
        "report": report.model_dump(mode="json") if report is not None else None,
        "history": history,
        "config": cfg,
    }
    if cfg_err:
        out["config_error"] = cfg_err
    return out


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/visual/history")
def get_pull_visual_history(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    ctx = _tenant_ctx(request)
    tenant_scope = _visual_tenant_scope(ctx)
    vmod = _visual_mod()
    return {
        "repo": repo,
        "pr_number": pr_num,
        "items": vmod.list_visual_history(store, repo, pr_num, tenant_id=tenant_scope),
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/visual/approve")
async def approve_pull_visual(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    body: VisualApproveBody,
) -> dict[str, Any]:
    """Authorize intentional visual changes bound to baseline SHA, head SHA, digest, and policy."""
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    ctx = _tenant_ctx(request)
    if not ctx.legacy and ctx.role == "viewer":
        raise HTTPException(status_code=403, detail="viewer role cannot approve visual changes")

    # Audit actor MUST come from the authenticated session, never from caller-supplied body fields.
    approver = str(ctx.user_id or ("operator" if ctx.legacy else "authenticated-user")).strip()[:120]
    tenant_scope = _visual_tenant_scope(ctx)
    vmod = _visual_mod()
    try:
        report = vmod.record_visual_approval(
            store,
            repo=repo,
            pr_number=pr_num,
            head_sha=body.head_sha,
            approved_by=approver,
            reason=body.reason,
            tenant_id=tenant_scope,
            expected_baseline_sha=body.baseline_sha,
            expected_evidence_digest=body.evidence_digest,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except vmod.VisualApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # Publish updated Check Run + sticky comment reflecting the approved state when GitHub auth is available.
    try:
        _, publish_fn = await _make_visual_publisher(repo, tenant_id=ctx.tenant_id)
        if publish_fn is not None:
            comment_url, check_id, conclusion = await publish_fn(report)
            if comment_url:
                report.comment_url = comment_url
            if check_id is not None:
                report.check_run_id = check_id
            if conclusion:
                report.check_run_conclusion = conclusion
            vmod.update_visual_publication_metadata(store, report)
    except Exception:
        pass

    if github_app.auth_mode() != "none":
        try:
            await _bg_recompute_readiness(repo, pr_num)
        except Exception:
            pass

    return {"ok": True, "report": report.model_dump(mode="json")}


class _VisualTriggerUnavailable(RuntimeError):
    """Raised when a PR's head SHA cannot be resolved for visual verification."""


async def _run_visual_verification(
    repo: str,
    pr_num: int,
    *,
    tenant_id: str | None = None,
    comparison_strategy: str | None = None,
    provider: str | None = None,
    intentional_redesign: bool = False,
    trigger: str = "api",
    expected_head_sha: str | None = None,
) -> dict[str, Any]:
    """Run the visual verification pipeline for one PR and publish its evidence.

    Shared by the manual API trigger and the automatic webhook hook (``trigger``
    distinguishes them: the auto path stays silent for non-UI PRs).
    """
    vmod = _visual_mod()
    try:
        from review.config import VisualVerificationConfig
    except ImportError:  # pragma: no cover
        from backend.review.config import VisualVerificationConfig  # type: ignore[no-redef]

    tenant_scope = (tenant_id or "default").strip().lower() or "default"
    snapshot = await _fetch_pr_snapshot(repo, pr_num, tenant_id=tenant_id)
    head_sha = ""
    head_repo = repo
    base_sha = ""
    merge_candidate_sha: str | None = None
    target_branch = "main"
    pr_title = ""
    pr_body = ""
    private_repo = True
    if isinstance(snapshot, dict):
        head_sha = str((snapshot.get("head") or {}).get("sha") or "")
        head_repo = str(((snapshot.get("head") or {}).get("repo") or {}).get("full_name") or repo)
        base_sha = str((snapshot.get("base") or {}).get("sha") or "")
        target_branch = str((snapshot.get("base") or {}).get("ref") or "main")
        pr_title = str(snapshot.get("title") or "")
        pr_body = str(snapshot.get("body") or "")
        private_repo = ((snapshot.get("base") or {}).get("repo") or {}).get("private") is not False
        raw_mc = str(snapshot.get("merge_commit_sha") or "").strip()
        if re.fullmatch(r"[a-fA-F0-9]{40}", raw_mc) and str(snapshot.get("mergeable_state") or "").lower() != "dirty":
            merge_candidate_sha = raw_mc

    await _ensure_base_branch_config_cached(repo, target_branch, tenant_id=tenant_id)
    cfg_dict, cfg_err = _load_repo_visual_config_with_error(repo, base_ref=target_branch)
    if comparison_strategy:
        cfg_dict["comparison_strategy"] = comparison_strategy
    cfg = VisualVerificationConfig.model_validate(cfg_dict)

    if expected_head_sha and head_sha.lower() != expected_head_sha.lower():
        # Automatic runs are bound to the claimed head: never fall back to
        # stored state for another revision (the caller releases its claim).
        raise _VisualTriggerUnavailable(
            "PR head %s does not match expected %s; skipping automatic visual verification."
            % (head_sha[:12] or "<unknown>", expected_head_sha[:12])
        )

    # Fallback to latest stored visual/readiness SHAs when GitHub snapshot is offline
    if not head_sha or not base_sha:
        existing = vmod.load_visual_report(store, repo, pr_num, tenant_id=tenant_scope)
        if existing is not None:
            head_sha = head_sha or existing.revision.head_sha
            base_sha = base_sha or existing.revision.base_sha
    if not head_sha:
        stored_readiness = merge_mod.get_stored_readiness(repo, pr_num)
        if isinstance(stored_readiness, dict):
            head_sha = str(stored_readiness.get("head_sha") or "")
    if not head_sha:
        raise _VisualTriggerUnavailable("Could not resolve PR head SHA for visual verification.")
    if not base_sha:
        base_sha = "0" * 40

    # Fetch commit-bound changed-file list via compare base_sha...head_sha (and resolve merge_base_sha).
    changed_files: list[dict[str, Any]] = []
    files_truncated = True
    merge_base_sha: str | None = None
    gh_headers, publish_fn = await _make_visual_publisher(repo, tenant_id=tenant_id)
    if publish_fn is not None and trigger == "auto":
        _vstat = vmod.VisualVerificationStatus
        _base_publish = publish_fn

        async def _auto_publish(rep):
            if getattr(rep, "status", None) is _vstat.NOT_APPLICABLE:
                return None, None, None
            return await _base_publish(rep)

        publish_fn = _auto_publish
    if gh_headers and re.fullmatch(r"[a-fA-F0-9]{40}", base_sha) and re.fullmatch(r"[a-fA-F0-9]{40}", head_sha):
        try:
            async with gh_http.client(timeout=20.0) as client:
                cmp_resp = await client.get(
                    f"https://api.github.com/repos/{repo}/compare/{base_sha}...{head_sha}",
                    headers=gh_headers,
                )
                if cmp_resp.status_code == 200:
                    cmp_data = cmp_resp.json()
                    if isinstance(cmp_data, dict) and isinstance(cmp_data.get("files"), list):
                        changed_files = cmp_data["files"]
                        raw_mb = str((cmp_data.get("merge_base_commit") or {}).get("sha") or "").strip()
                        if re.fullmatch(r"[a-fA-F0-9]{40}", raw_mb):
                            merge_base_sha = raw_mb
                        # GitHub compare caps files at 300 entries; mark truncated if at/above cap or below snapshot count.
                        snap_count = snapshot.get("changed_files") if isinstance(snapshot, dict) else None
                        files_truncated = len(changed_files) >= 300 or (
                            isinstance(snap_count, int) and snap_count > len(changed_files)
                        )
        except Exception:
            files_truncated = True

    strategy = vmod.ComparisonStrategy(cfg.comparison_strategy)
    unresolved_reason = ""
    if cfg_err:
        unresolved_reason = f"Invalid visual_verification policy in base-branch config: {cfg_err}"
    elif strategy is vmod.ComparisonStrategy.MERGE_BASE and not merge_base_sha:
        unresolved_reason = (
            "Could not resolve an immutable merge-base commit SHA for comparison_strategy='merge_base'."
        )
    elif strategy is vmod.ComparisonStrategy.MERGE_CANDIDATE and not merge_candidate_sha:
        unresolved_reason = (
            "Could not resolve a clean merge-candidate commit SHA for comparison_strategy='merge_candidate'."
        )

    art_store = None
    if not unresolved_reason:
        try:
            art_store = _visual_artifact_store(cfg.artifact_storage)
        except VisualStorageUnavailableError as exc:
            unresolved_reason = str(exc)

    revision = vmod.RevisionIdentity(
        repo=repo,
        head_repo=head_repo,
        target_branch=target_branch,
        base_sha=base_sha,
        merge_base_sha=merge_base_sha,
        head_sha=head_sha,
        merge_candidate_sha=merge_candidate_sha,
        comparison_strategy=strategy,
    )

    if unresolved_reason:
        report_id = "visrep-" + hashlib.sha256(
            f"{tenant_scope}:{repo.lower()}:{pr_num}:{base_sha}:{head_sha}:{strategy.value}".encode()
        ).hexdigest()[:16]
        incomplete_report = vmod.VisualVerificationReport(
            report_id=report_id,
            tenant_id=tenant_scope,
            repo=repo,
            pr_number=pr_num,
            revision=revision,
            policy_mode=vmod.VisualPolicyMode.ENFORCE if cfg_err else vmod.VisualPolicyMode(cfg.mode),
            policy_version=cfg.policy_version,
            status=vmod.VisualVerificationStatus.INCOMPLETE,
            coverage=vmod.VisualCoverageSummary(
                required_planned=1,
                required_completed=0,
                missing_reasons=[unresolved_reason],
                incomplete_file_list=files_truncated,
            ),
        )
        incomplete_report.evidence_digest = incomplete_report.compute_evidence_digest()
        if publish_fn is not None and incomplete_report.policy_mode is not vmod.VisualPolicyMode.OFF:
            c_url, c_id, c_conc = await publish_fn(incomplete_report)
            incomplete_report.comment_url = c_url
            incomplete_report.check_run_id = c_id
            incomplete_report.check_run_conclusion = c_conc
        vmod.save_visual_report(store, incomplete_report)
        if github_app.auth_mode() != "none":
            try:
                await _bg_recompute_readiness(repo, pr_num)
            except Exception:
                pass
        return {"ok": True, "report": incomplete_report.model_dump(mode="json"), "task_graph": None}

    async def _is_head_current() -> bool:
        try:
            fresh = await _fetch_pr_snapshot(repo, pr_num, tenant_id=tenant_id)
            if isinstance(fresh, dict):
                live_head = str((fresh.get("head") or {}).get("sha") or "")
                if live_head and live_head.lower() != head_sha.lower():
                    return False
        except Exception:
            pass
        return True

    report, graph = await vmod.run_visual_verification_pipeline(
        repo=repo,
        pr_number=pr_num,
        revision=revision,
        changed_files=changed_files,
        pr_context={"title": pr_title, "body": pr_body},
        config=cfg,
        tenant_id=tenant_scope,
        private_repo=private_repo,
        files_truncated=files_truncated,
        intentional_redesign=intentional_redesign,
        artifact_store=art_store,
        kv_store=store,
        preferred_provider=provider,
        github_headers=gh_headers,
        is_head_current=_is_head_current,
        publish_fn=publish_fn,
    )
    if github_app.auth_mode() != "none":
        try:
            await _bg_recompute_readiness(repo, pr_num)
        except Exception:
            pass
    return {
        "ok": True,
        "report": report.model_dump(mode="json"),
        "task_graph": graph.to_dict(),
    }


@app.post("/repos/{owner}/{name}/pulls/{pr_number}/visual/verify")
async def trigger_pull_visual_verify(
    owner: str,
    name: str,
    pr_number: int,
    request: Request,
    body: VisualVerifyBody = Body(default_factory=VisualVerifyBody),
) -> dict[str, Any]:
    """Authorized manual visual re-verification without requiring a new commit.

    Manual force-run: bypasses the automatic trigger's per-head dedupe key
    (``visauto:...`` in _bg_trigger_visual_verify) and pre-filter; re-running
    is safe because publishing is idempotent (sticky comment / check-run
    upsert keyed by repo+PR+revision).
    """
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    ctx = _tenant_ctx(request)
    if not ctx.legacy and ctx.role == "viewer":
        raise HTTPException(status_code=403, detail="viewer role cannot trigger visual verification")

    try:
        return await _run_visual_verification(
            repo,
            pr_num,
            tenant_id=ctx.tenant_id,
            comparison_strategy=body.comparison_strategy,
            provider=body.provider,
            intentional_redesign=body.intentional_redesign,
            trigger="api",
        )
    except _VisualTriggerUnavailable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _is_ui_change(changed: Any, ui_globs: Any = None) -> bool:
    """UI-impact pre-filter for the automatic trigger, mirroring the planner.

    Reuses the planner's ``_is_ui_impacting_file`` (which itself delegates to
    ``design.config.is_ui_file(path, ui_globs)`` plus asset/frontend-config
    rules) on both ``filename`` and ``previous_filename`` — exactly as the
    planner does — instead of a root-anchored regex that missed ``app/``,
    ``pages/``, ``components/``, ``frontend/``, ``apps/web/``, ``packages/ui/``,
    ``public/``, ``*.css`` and ``tailwind.config.*`` layouts.
    Accepts planner-shaped dicts or plain path strings (test doubles).
    """
    try:
        from design.visual.planner import _is_ui_impacting_file
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend.design.visual.planner import _is_ui_impacting_file  # type: ignore[no-redef]
    for entry in changed or []:
        item = entry if isinstance(entry, dict) else {"filename": str(entry or "")}
        if _is_ui_impacting_file(item, ui_globs=ui_globs)[0]:
            return True
    return False


async def _fetch_pr_changed_paths(repo: str, pr_num: int, *, token: str) -> list[dict[str, Any]] | None:
    """List changed paths for a PR (up to 3 pages); None when GitHub is unreachable.

    Returns planner-shaped ``{filename, previous_filename}`` entries. None is
    the fail-open sentinel (caller proceeds). A full 3rd page (100 entries)
    means the list may be truncated, so that is also fail-open (None) with a
    warning rather than concluding "no UI changes" from a partial list.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    paths: list[dict[str, Any]] = []
    truncated = False
    try:
        async with gh_http.client(timeout=15.0) as client:
            for page in (1, 2, 3):
                resp = await client.get(
                    f"https://api.github.com/repos/{repo}/pulls/{pr_num}/files",
                    headers=headers,
                    params={"per_page": 100, "page": page},
                )
                if resp.status_code != 200:
                    log.warning(
                        "visual auto-trigger: changed-files request for %s#%s failed status=%s",
                        repo, pr_num, resp.status_code,
                    )
                    return None
                batch = resp.json()
                if not isinstance(batch, list):
                    log.warning(
                        "visual auto-trigger: changed-files response for %s#%s was not a list (status=%s); proceeding fail-open",
                        repo, pr_num, resp.status_code,
                    )
                    return None
                if not batch:
                    break
                if not all(isinstance(f, dict) and str(f.get("filename") or "").strip() for f in batch):
                    log.warning(
                        "visual auto-trigger: changed-files response for %s#%s had a malformed entry; proceeding fail-open",
                        repo, pr_num,
                    )
                    return None
                paths.extend(
                    {
                        "filename": str(f.get("filename") or ""),
                        "previous_filename": str(f.get("previous_filename") or ""),
                    }
                    for f in batch
                )
                if len(batch) < 100:
                    break
                if page == 3:
                    truncated = True
    except Exception as exc:
        log.warning(
            "visual auto-trigger: changed-files request for %s#%s failed (%s: %s)",
            repo, pr_num, type(exc).__name__, exc,
        )
        return None
    if truncated:
        log.warning(
            "visual auto-trigger: changed-files list for %s#%s may be truncated (3 full pages); proceeding fail-open",
            repo, pr_num,
        )
        return None
    return paths


# Strong references to in-flight visual-auto tasks: asyncio holds only weak
# refs, so without this set a task could be garbage-collected ("task destroyed
# while pending") before it runs.
_bg_visual_tasks: set[asyncio.Task[Any]] = set()


def _schedule_bg_visual_verify(
    repo: str,
    pr_number: int,
    head_sha: str,
    tenant_id: str | None = None,
    *,
    base_ref: str | None = None,
    head_repo: str | None = None,
) -> asyncio.Task[Any] | None:
    """Schedule _bg_trigger_visual_verify off the request BackgroundTasks.

    Starlette runs BackgroundTasks sequentially, so queueing visual there
    would delay review dispatch/readiness by up to its 3600s budget. A
    detached task with a strong ref + done-callback (discard + error log)
    avoids that and the "task destroyed while pending" risk.
    """
    try:
        task = asyncio.create_task(
            _bg_trigger_visual_verify(
                repo, pr_number, head_sha, tenant_id,
                base_ref=base_ref, head_repo=head_repo,
            )
        )
    except Exception as exc:
        log.error(
            "visual auto-trigger scheduling failed for %s#%s: %s", repo, pr_number, exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        return None
    _bg_visual_tasks.add(task)

    def _done(done_task: asyncio.Task[Any]) -> None:
        _bg_visual_tasks.discard(done_task)
        if done_task.cancelled():
            return
        exc = done_task.exception()
        if exc is not None:
            log.error(
                "visual auto-trigger failed for %s#%s: %s", repo, pr_number, exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    task.add_done_callback(_done)
    return task


async def _bg_trigger_visual_verify(
    repo: str,
    pr_number: int,
    head_sha: str,
    tenant_id: str | None = None,
    *,
    base_ref: str | None = None,
    head_repo: str | None = None,
) -> None:
    """Best-effort automatic before/after UI verification for one PR head.

    Never raises: failures are logged so the webhook response is unaffected.
    Policy is re-checked by _run_visual_verification (single source); the
    config load here (with base_ref, matching _run) only gates the cheap
    pre-filter and sizes the dedupe TTL from execution_budget_s.
    """
    try:
        if not dm.valid_repo(repo) or pr_number <= 0:
            log.debug("visual auto-trigger skipped for %s#%s: invalid repo/pr", repo, pr_number)
            return
        if not re.fullmatch(r"[a-fA-F0-9]{40}", head_sha or ""):
            log.warning("visual auto-trigger skipped for %s#%s: invalid head sha", repo, pr_number)
            return
        head_sha = head_sha.lower()
        if head_repo and head_repo.lower() != repo.lower():
            log.warning(
                "visual auto-trigger skipped for %s#%s: fork head repo %s != base repo",
                repo, pr_number, head_repo,
            )
            return
        await _ensure_base_branch_config_cached(repo, base_ref, tenant_id=tenant_id)
        cfg, cfg_err = await asyncio.to_thread(
            _load_repo_visual_config_with_error, repo, base_ref=base_ref
        )
        if cfg_err:
            log.warning("visual auto-trigger skipped for %s#%s: invalid visual config (%s)", repo, pr_number, cfg_err)
            return
        if cfg.get("enabled") is False or str(cfg.get("mode") or "advisory") == "off":
            log.debug("visual auto-trigger skipped for %s#%s: visual policy off/disabled", repo, pr_number)
            return
        token, _auth_kind = await github_app.token_for_repo(repo, tenant_id=tenant_id)
        if not token:
            log.debug("visual auto-trigger skipped for %s#%s: no GitHub token for repo", repo, pr_number)
            return
        paths = await _fetch_pr_changed_paths(repo, pr_number, token=token)
        if paths is None:
            log.warning(
                "visual auto-trigger for %s#%s: changed paths unavailable, proceeding fail-open",
                repo, pr_number,
            )
        elif not _is_ui_change(paths, cfg.get("ui_globs")):
            log.debug("visual auto-trigger skipped for %s#%s: no UI-impacting changes", repo, pr_number)
            return
        # Idempotency: one automatic run per (repo, pr, head_sha). Claimed
        # only now — immediately before _run — so early skips above never burn
        # the window and a same-SHA redelivery after a skip can still run.
        # TTL covers the full execution budget plus margin (min 15m); if _run
        # raises, the claim is released so a retry can proceed.
        try:
            budget_s = int(cfg.get("execution_budget_s") or 600)
        except (TypeError, ValueError):
            budget_s = 600
        ttl_s = max(15 * 60, budget_s + 300)
        dedupe_key = f"visauto:{repo.lower()}:{int(pr_number)}:{head_sha}"
        if not await store.arset(dedupe_key, "1", ex=ttl_s, nx=True):
            log.debug("visual auto-trigger skipped for %s#%s: dedupe hit for head sha", repo, pr_number)
            return
        try:
            await _run_visual_verification(
                repo, pr_number, tenant_id=tenant_id, trigger="auto", expected_head_sha=head_sha
            )
        except Exception:
            try:
                await store.ardelete(dedupe_key)
            except Exception as del_exc:
                log.warning(
                    "visual auto-trigger could not release dedupe key for %s#%s (%s)",
                    repo, pr_number, del_exc,
                )
            raise
    except Exception as exc:
        log.error(
            "visual auto-trigger failed for %s#%s: %s", repo, pr_number, exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


@app.get("/repos/{owner}/{name}/pulls/{pr_number}/visual/artifacts/{artifact_id}")
def get_pull_visual_artifact(
    owner: str,
    name: str,
    pr_number: int,
    artifact_id: str,
    request: Request,
) -> Response:
    """Serve an authenticated, tenant-scoped visual artifact binary (PNG/JSON/trace)."""
    _require_auth(request)
    repo = _require_repo(owner, name)
    pr_num = _require_pr_number(pr_number)
    _require_tenant_repo(request, repo)
    ctx = _tenant_ctx(request)
    tenant_scope = _visual_tenant_scope(ctx)

    vmod = _visual_mod()
    cfg = _load_repo_visual_config(repo)
    try:
        art_store = _visual_artifact_store(cfg.get("artifact_storage"))
    except VisualStorageUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        ref, data = art_store.read_artifact(
            artifact_id,
            tenant_id=tenant_scope,
            repo=repo,
            pr_number=pr_num,
        )
    except vmod.ArtifactAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except vmod.ArtifactExpiredError as exc:
        meta = None
        try:
            meta = art_store.get_metadata(artifact_id, tenant_id=tenant_scope, repo=repo, pr_number=pr_num)
        except Exception:
            meta = None
        return JSONResponse(
            status_code=410,
            content={
                "detail": str(exc),
                "expired": True,
                "artifact": meta.model_dump(mode="json") if meta else None,
            },
        )
    except vmod.ArtifactValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return Response(
        content=data,
        media_type=ref.mime_type or "application/octet-stream",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Helios-Artifact-Hash": ref.content_hash,
        },
    )


@app.get("/repos/{owner}/{name}/visual/config")
def get_repo_visual_config(owner: str, name: str, request: Request) -> dict[str, Any]:
    _require_auth(request)
    repo = _require_repo(owner, name)
    _require_tenant_repo(request, repo)
    return {"repo": repo, "config": _load_repo_visual_config(repo)}


@app.put("/repos/{owner}/{name}/visual/config")
def put_repo_visual_config(
    owner: str,
    name: str,
    request: Request,
    payload: dict[str, Any] = Body(...),
) -> dict[str, Any]:
    _require_auth(request)
    _require_admin(request)
    repo = _require_repo(owner, name)
    _require_tenant_repo(request, repo)
    try:
        from review.config import VisualVerificationConfig
    except ImportError:  # pragma: no cover
        from backend.review.config import VisualVerificationConfig  # type: ignore[no-redef]
    raw = payload.get("config") if isinstance(payload.get("config"), dict) else payload
    try:
        validated = VisualVerificationConfig.model_validate(raw)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=f"Invalid visual verification config: {exc}") from exc
    dumped = validated.model_dump(mode="json")
    store.rset_json(_visual_config_key(repo), dumped)
    return {"repo": repo, "config": dumped}


# Decision layer routes: /autonomy, /daemon/*, /decisions/*
decision_flow.register(app, require_auth=_require_auth, dispatch_agents=_dispatch_agents)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
