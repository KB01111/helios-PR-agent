"""Configuration self-check: finds the misconfigurations that otherwise fail silently, and says how to fix each.

Surfaced in ``/config/status`` and logged at startup. Read-only and never raises; no secret values are returned.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path
from typing import Any

import httpx

try:
    import durable
    import store
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import durable as durable  # type: ignore[no-redef]
    from backend import store as store  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.doctor")

PROBE_TIMEOUT_S = 3.0
_CACHE_TTL_S = 30.0
_cache: tuple[float, list[dict[str, str]]] | None = None


def _problem(pid: str, severity: str, message: str, fix: str) -> dict[str, str]:
    return {"id": pid, "severity": severity, "message": message, "fix": fix}


def _store_problems() -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    wanted_redis = bool(os.getenv("REDIS_URL", "").strip() or os.getenv("UPSTASH_REDIS_REST_URL", "").strip())
    mode = store.backend_mode()
    if mode == "memory":
        if wanted_redis:
            out.append(_problem(
                "redis_unusable", "error",
                "Redis is configured but the backend fell back to process memory.",
                "Check REDIS_URL (scheme redis:// or rediss://, password, host reachable from the backend).",
            ))
        else:
            out.append(_problem(
                "redis_missing", "warning",
                "No Redis configured: agents, runs, memory and findings are lost on every restart.",
                "Set REDIS_URL (or the Upstash REST settings).",
            ))
    elif not store.ping():
        out.append(_problem(
            "redis_down", "error",
            "Redis is configured but did not answer a ping.",
            "Check the Redis host, port, password and firewall.",
        ))
    return out


def _worker_backend_state(health: Any) -> str:
    """What the worker's /healthz says about its own link to this backend: ok | unauthorized | unreachable | unknown."""
    try:
        state = health.json().get("backend")
    except Exception:
        return "unknown"
    return state if state in ("ok", "unauthorized", "unreachable") else "unknown"


def _probe_worker() -> list[dict[str, str]]:
    base, token = durable.worker_url(), durable.worker_token()
    try:
        health = httpx.get(f"{base}/healthz", timeout=PROBE_TIMEOUT_S)
        if health.status_code != 200:
            return [_problem("durable_unhealthy", "error", f"Durable worker /healthz returned HTTP {health.status_code}.",
                             "Check the worker logs.")]
        reported = _worker_backend_state(health)
        stats = httpx.get(f"{base}/v1/stats", headers={"Authorization": f"Bearer {token}"}, timeout=PROBE_TIMEOUT_S)
    except Exception as exc:
        return [_problem("durable_unreachable", "error", f"Durable worker not reachable at PI_DURABLE_URL ({type(exc).__name__}).",
                         "Start the worker and make sure the backend can reach that URL. Runs fall back to in-process meanwhile.")]
    if reported == "unauthorized":
        return [_problem("durable_token_mismatch", "error", "The durable worker says the backend rejected its token.",
                         "Use the same PI_DURABLE_TOKEN value on the backend and the worker.")]
    if reported == "unreachable":
        return [_problem("durable_worker_cannot_reach_backend", "error",
                         "The durable worker is up but cannot reach this backend, so it cannot deliver runs.",
                         "Check the worker's BACKEND_URL and the network between them.")]
    if stats.status_code == 401:
        return [_problem("durable_token_mismatch", "error", "The durable worker rejected PI_DURABLE_TOKEN.",
                         "Use the same PI_DURABLE_TOKEN value on the backend and the worker.")]
    if stats.status_code != 200:
        return [_problem("durable_unhealthy", "error", f"Durable worker /v1/stats returned HTTP {stats.status_code}.",
                         "Check the worker logs.")]
    return []


def _durable_problems() -> list[dict[str, str]]:
    has_url = bool(os.getenv("PI_DURABLE_URL", "").strip())
    has_token = bool(os.getenv("PI_DURABLE_TOKEN", "").strip())
    if not has_url and not has_token:
        return []  # feature off, nothing to check
    if has_url != has_token:
        missing = "PI_DURABLE_TOKEN" if has_url else "PI_DURABLE_URL"
        return [_problem("durable_partial", "error",
                         f"Durable runs are half configured: {missing} is not set, so the worker is NOT used.",
                         f"Set {missing}, or unset the other one to turn the feature off.")]
    problems: list[dict[str, str]] = []
    if store.backend_mode() == "memory":
        problems.append(_problem(
            "durable_needs_redis", "error",
            "Durable runs need Redis: job payloads are kept in the store, and in-process memory does not survive a restart.",
            "Configure REDIS_URL.",
        ))
    problems.extend(_probe_worker())
    return problems


def _sandbox_problems() -> list[dict[str, str]]:
    """CodeSandbox cloud-exec readiness: only when relevant config is present; never raises."""
    out: list[dict[str, str]] = []
    try:
        provider = (os.getenv("SANDBOX_DEFAULT_PROVIDER") or "").strip().lower()
        has_token = any(
            (os.getenv(name) or "").strip()
            for name in ("CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN", "CSB_API_KEY")
        )
        if provider == "codesandbox" and not has_token:
            out.append(_problem(
                "sandbox_provider_unconfigured", "error",
                "SANDBOX_DEFAULT_PROVIDER=codesandbox but no CodeSandbox API token is configured.",
                "Set CODESANDBOX_API_TOKEN (or CSB_API_KEY) on the backend, or change SANDBOX_DEFAULT_PROVIDER.",
            ))
        if has_token:
            if (os.getenv("HELIOS_CODESANDBOX_EXEC") or "").strip() != "1":
                out.append(_problem(
                    "codesandbox_exec_disabled", "warning",
                    "A CodeSandbox token is configured but cloud execution is disabled (HELIOS_CODESANDBOX_EXEC != 1).",
                    "Set HELIOS_CODESANDBOX_EXEC=1 (Settings or backend env) on the operations (Dokploy) backend to enable CodeSandbox execution.",
                ))
            elif not shutil.which(os.getenv("HELIOS_NODE_BIN") or "node"):
                out.append(_problem(
                    "codesandbox_node_missing", "error",
                    "CodeSandbox execution is enabled but Node.js was not found on the backend.",
                    "Install Node.js in the backend image (or set HELIOS_NODE_BIN to the node binary).",
                ))
            else:
                helper_override = (os.getenv("HELIOS_CODESANDBOX_HELPER") or "").strip()
                if helper_override:
                    if not Path(helper_override).is_file():
                        out.append(_problem(
                            "codesandbox_helper_missing", "error",
                            "The configured CodeSandbox helper file was not found.",
                            "Set HELIOS_CODESANDBOX_HELPER to an existing helper file.",
                        ))
                elif not (Path(__file__).parent / "sandboxes" / "node_modules" / "@codesandbox" / "sdk").exists():
                    out.append(_problem(
                        "codesandbox_sdk_missing", "error",
                        "CodeSandbox execution is enabled but the @codesandbox/sdk package is missing from the backend.",
                        "Rebuild the backend image, or run npm ci in backend/sandboxes.",
                    ))
    except Exception:
        return out
    return out


def diagnose(*, fresh: bool = False) -> dict[str, Any]:
    """Cached for 30 s so polling the status endpoint cannot hammer Redis or the worker."""
    global _cache
    now = time.monotonic()
    if not fresh and _cache and now - _cache[0] < _CACHE_TTL_S:
        problems = _cache[1]
    else:
        problems = []
        for check in (_store_problems, _durable_problems, _sandbox_problems):
            try:
                problems.extend(check())
            except Exception as exc:  # a broken check must not break the endpoint
                problems.append(_problem("doctor_error", "warning", f"{check.__name__} failed: {type(exc).__name__}", "See logs."))
        _cache = (now, problems)
    return {"ok": not any(p["severity"] == "error" for p in problems), "problems": problems}


def log_startup() -> None:
    result = diagnose(fresh=True)
    if not result["problems"]:
        log.info("config doctor: all checks passed")
    for p in result["problems"]:
        level = logging.ERROR if p["severity"] == "error" else logging.WARNING
        log.log(level, "config doctor [%s]: %s Fix: %s", p["id"], p["message"], p["fix"])


def reset_for_tests() -> None:
    global _cache
    _cache = None
