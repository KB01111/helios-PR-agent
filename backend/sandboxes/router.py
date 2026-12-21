"""SandboxRouter: quota-aware routing across sandbox providers."""
from __future__ import annotations

import datetime
import importlib.util
import logging
import math
import os
import platform
import shutil
import sys
import time
from typing import Any

log = logging.getLogger(__name__)

LIMIT = 18000  # 5h CPU-seconds per provider per calendar month
FAILOVER_THRESHOLD = 0.9
FAILOVER_CUTOFF = LIMIT * FAILOVER_THRESHOLD  # 16200

MODE_TO_PROVIDER = {
    "interactive": "upstash_box",
    "ephemeral": "vercel_sandbox",
    "review_only": "review_only",
}


_PREFERENCE_ALIASES = {
    "vercel": "vercel_sandbox",
    "vercel_sandbox": "vercel_sandbox",
    "box": "upstash_box",
    "upstash_box": "upstash_box",
    "codesandbox": "codesandbox",
    "review_only": "review_only",
}


def _provider_preference() -> str | None:
    """Configured default sandbox provider, or ``None`` for auto/unset/unknown.

    Reads ``SANDBOX_DEFAULT_PROVIDER`` (short ``vercel``/``box`` and long
    provider names accepted). ``auto``/unset means: preserve the historical
    requested-mode-first routing exactly.
    """
    raw = (os.environ.get("SANDBOX_DEFAULT_PROVIDER") or "").strip().lower()
    if not raw or raw == "auto":
        return None
    return _PREFERENCE_ALIASES.get(raw)


def _provider_configured(provider: str) -> bool:
    """True when ``provider`` has credentials configured (token presence only)."""
    if provider == "vercel_sandbox":
        return bool((os.environ.get("VERCEL_TOKEN") or os.environ.get("VERCEL_API_TOKEN") or "").strip())
    if provider == "codesandbox":
        return bool(
            (
                os.environ.get("CODESANDBOX_API_TOKEN")
                or os.environ.get("CODESANDBOX_TOKEN")
                or os.environ.get("CSB_API_KEY")
                or ""
            ).strip()
        )
    if provider == "upstash_box":
        return bool((os.environ.get("UPSTASH_BOX_API_KEY") or "").strip())
    return provider == "review_only"


def _month_key(provider: str) -> str:
    ym = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m")
    return f"quota:{provider}:{ym}"


_EXECUTION_PROVIDERS: tuple[str, ...] = (
    "vercel_sandbox",
    "upstash_box",
    "codesandbox",
    "local",
)

_RUNTIME_COMPATIBILITY: dict[str, dict[str, float]] = {
    "vercel_sandbox": {
        "node": 1.0,
        "javascript": 1.0,
        "typescript": 1.0,
        "python": 0.85,
        "go": 0.75,
        "rust": 0.70,
        "dotnet": 0.50,
    },
    "upstash_box": {
        "node": 1.0,
        "javascript": 1.0,
        "typescript": 1.0,
        "python": 0.85,
        "go": 0.80,
        "rust": 0.75,
        "dotnet": 0.60,
    },
    "codesandbox": {
        "node": 1.0,
        "javascript": 1.0,
        "typescript": 1.0,
        "python": 0.90,
        "rust": 0.85,
        "go": 0.85,
        "dotnet": 0.75,
    },
    "local": {
        "python": 0.95,
        "node": 0.85,
        "javascript": 0.85,
        "typescript": 0.85,
        "rust": 0.85,
        "go": 0.85,
        "dotnet": 0.85,
    },
}

_COST_SCORE: dict[str, float] = {
    "local": 1.0,
    "vercel_sandbox": 0.85,
    "upstash_box": 0.80,
    "codesandbox": 0.70,
}

_DEFAULT_RELIABILITY: dict[str, float] = {
    "vercel_sandbox": 0.80,
    "upstash_box": 0.80,
    "codesandbox": 0.80,
    "local": 0.85,
}

# Explicit provider capability declarations (never assume every sandbox supports browser execution).
PROVIDER_CAPABILITIES: dict[str, dict[str, bool]] = {
    "vercel_sandbox": {
        "execution": True,
        "browser_execution": True,
        "playwright": True,
        "artifact_extraction": True,
        "network_isolation": True,
    },
    "upstash_box": {
        "execution": True,
        "browser_execution": True,
        "playwright": True,
        "artifact_extraction": True,
        "network_isolation": True,
    },
    "codesandbox": {
        "execution": True,
        # Disabled by default until runtime/browser/artifact/security verification flag is enabled.
        "browser_execution": False,
        "playwright": False,
        "artifact_extraction": False,
        "network_isolation": True,
    },
    "local": {
        "execution": True,
        "browser_execution": True,
        "playwright": True,
        "artifact_extraction": True,
        "network_isolation": False,
    },
    "review_only": {
        "execution": False,
        "browser_execution": False,
        "playwright": False,
        "artifact_extraction": False,
        "network_isolation": False,
    },
}


def provider_capabilities(provider: str) -> dict[str, bool]:
    """Return effective runtime capabilities for ``provider`` (accounting for feature flags)."""
    name = str(provider or "").strip().lower()
    caps = dict(PROVIDER_CAPABILITIES.get(name, {}))
    if name == "codesandbox":
        verified = (os.environ.get("HELIOS_CODESANDBOX_BROWSER_VERIFIED") or "").strip() == "1"
        caps["browser_execution"] = verified
        caps["playwright"] = verified
        caps["artifact_extraction"] = verified
    return caps


def provider_supports_browser(provider: str) -> bool:
    """True only when ``provider`` has verified browser/Playwright execution & artifact extraction."""
    caps = provider_capabilities(provider)
    return bool(caps.get("browser_execution") and caps.get("playwright") and caps.get("artifact_extraction"))


def _module_available(name: str) -> bool:
    if name in sys.modules:
        return sys.modules[name] is not None
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def select_execution_provider(
    *,
    quota_remaining: dict[str, float | None] | None = None,
    runtime: str = "python",
    isolation: str = "standard",
    reliability_scores: dict[str, float] | None = None,
    estimated_duration_s: float = 60,
    allow_local: bool = False,
    requires_browser: bool = False,
) -> dict[str, Any]:
    """Select the highest-scoring execution-capable provider for verification gates.

    Scores available providers across five factors:
    - quota remaining (0.25)
    - runtime compatibility (0.25)
    - historical reliability (0.25)
    - isolation strength (0.15)
    - cost efficiency (0.10)

    ``review_only`` is NEVER returned as an execution-capable provider. When no
    execution-capable provider is eligible, returns ``provider=None`` and
    ``execution_capable=False`` so verification gates fail closed.
    """
    runtime_norm = str(runtime or "python").strip().lower()
    isolation_norm = str(isolation or "standard").strip().lower()
    try:
        raw_est = float(estimated_duration_s if estimated_duration_s is not None else 60.0)
        est_s = max(0.0, raw_est) if math.isfinite(raw_est) else 60.0
    except (TypeError, ValueError):
        est_s = 60.0
    reliabilities = reliability_scores or {}

    bwrap_active = (
        (os.environ.get("HELIOS_LOCAL_SANDBOX") or "").strip().lower() == "bwrap"
        and platform.system().lower() == "linux"
        and bool(shutil.which("bwrap"))
    )

    candidates: list[dict[str, Any]] = []
    for name in _EXECUTION_PROVIDERS:
        reasons: list[str] = []
        eligible = True

        # 0. Browser capability gate when visual/Playwright execution is required.
        if requires_browser and not provider_supports_browser(name):
            eligible = False
            reasons.append("browser_execution_unsupported")

        # 1. Availability / configuration checks (never fabricate availability).
        if name == "local":
            if not allow_local:
                eligible = False
                reasons.append("local_not_allowed")
            elif isolation_norm == "strict" and not bwrap_active:
                eligible = False
                reasons.append("local_lacks_strict_isolation")
        elif name == "vercel_sandbox":
            if not _provider_configured("vercel_sandbox"):
                eligible = False
                reasons.append("credentials_missing")
        elif name == "upstash_box":
            if not _provider_configured("upstash_box"):
                eligible = False
                reasons.append("credentials_missing")
            elif not _module_available("upstash_box"):
                eligible = False
                reasons.append("sdk_missing")
        elif name == "codesandbox":
            if not _provider_configured("codesandbox"):
                eligible = False
                reasons.append("credentials_missing")
            elif (os.environ.get("HELIOS_CODESANDBOX_EXEC") or "").strip() != "1":
                eligible = False
                reasons.append("exec_flag_disabled")
            else:
                try:
                    from .providers_codesandbox_cloud import (
                        _availability_reason as _csb_availability_reason,
                        _default_helper_path as _csb_default_helper_path,
                        _resolve_node_bin as _csb_resolve_node_bin,
                        codesandbox_token as _csb_token,
                    )
                except ImportError:  # pragma: no cover
                    from backend.sandboxes.providers_codesandbox_cloud import (  # type: ignore[no-redef]
                        _availability_reason as _csb_availability_reason,
                        _default_helper_path as _csb_default_helper_path,
                        _resolve_node_bin as _csb_resolve_node_bin,
                        codesandbox_token as _csb_token,
                    )
                csb_reason = _csb_availability_reason(
                    _csb_token(), _csb_resolve_node_bin(), _csb_default_helper_path()
                )
                if csb_reason:
                    eligible = False
                    reasons.append(csb_reason)

        # 2. Quota scoring & gating.
        if name == "local":
            quota_score = 1.0
        else:
            if quota_remaining is not None and name in quota_remaining:
                raw_rem = quota_remaining[name]
                if raw_rem is None or isinstance(raw_rem, bool):
                    eligible = False
                    reasons.append("quota_unreadable")
                    quota_score = 0.0
                    rem = None
                else:
                    try:
                        rem = float(raw_rem)
                    except (TypeError, ValueError):
                        rem = float("nan")
                    if not math.isfinite(rem):
                        eligible = False
                        reasons.append("quota_unreadable")
                        quota_score = 0.0
                        rem = None
            else:
                rem = float(LIMIT)
            if rem is not None:
                if rem <= 0.0 or (est_s > 0.0 and rem < est_s):
                    eligible = False
                    reasons.append("insufficient_quota")
                    quota_score = 0.0
                else:
                    quota_score = min(1.0, max(0.0, rem / float(LIMIT)))

        # 3. Runtime compatibility.
        runtime_table = _RUNTIME_COMPATIBILITY.get(name, {})
        runtime_score = float(runtime_table.get(runtime_norm, 0.75))

        # 4. Historical reliability.
        if name in reliabilities:
            raw_rel = reliabilities[name]
            try:
                rel_val = float(raw_rel) if not isinstance(raw_rel, bool) else float("nan")
            except (TypeError, ValueError):
                rel_val = float("nan")
            if not math.isfinite(rel_val) or rel_val <= 0.0:
                eligible = False
                reasons.append("reliability_zero")
                reliability_score = 0.0
            else:
                reliability_score = min(1.0, max(0.0, rel_val))
        else:
            reliability_score = _DEFAULT_RELIABILITY.get(name, 0.8)

        # 5. Isolation score.
        if name == "local":
            if bwrap_active:
                isolation_score = 0.90 if isolation_norm == "strict" else 1.0
            elif isolation_norm == "strict":
                isolation_score = 0.0
            elif isolation_norm == "none":
                isolation_score = 0.90
            else:
                isolation_score = 0.55
        else:
            isolation_score = 1.0

        # 6. Cost score.
        cost_score = _COST_SCORE.get(name, 0.75)

        total = (
            0.25 * quota_score
            + 0.25 * runtime_score
            + 0.25 * reliability_score
            + 0.15 * isolation_score
            + 0.10 * cost_score
        )
        score = round(total, 4) if eligible else 0.0
        candidates.append(
            {
                "provider": name,
                "score": score,
                "eligible": eligible,
                "reasons": reasons,
                "breakdown": {
                    "quota": round(quota_score, 4),
                    "runtime": round(runtime_score, 4),
                    "reliability": round(reliability_score, 4),
                    "isolation": round(isolation_score, 4),
                    "cost": round(cost_score, 4),
                },
            }
        )

    candidates.sort(key=lambda c: (c["eligible"], c["score"], c["provider"]), reverse=True)
    eligible_candidates = [c for c in candidates if c["eligible"]]
    if not eligible_candidates:
        all_reasons = [
            f"{c['provider']}: {', '.join(c['reasons'])}"
            for c in candidates
            if c.get("reasons")
        ]
        return {
            "provider": None,
            "execution_capable": False,
            "score": 0.0,
            "candidates": candidates,
            "reasons": all_reasons or ["no_execution_capable_provider_available"],
            "fallback_reason": "no_execution_capable_provider_available",
        }

    winner = eligible_candidates[0]
    return {
        "provider": winner["provider"],
        "execution_capable": True,
        "score": winner["score"],
        "candidates": candidates,
        "reasons": [f"selected {winner['provider']} (score {winner['score']})"],
        "capabilities": provider_capabilities(winner["provider"]),
        "fallback_reason": "",
    }


class SandboxRouter:
    """Route PR agent runs to the cheapest available sandbox.

    ``store`` may be:
    - an object with ``incr_quota(provider, seconds)`` / ``get_quota(provider)``,
    - a raw Redis client with ``incrbyfloat``/``get``,
    - or ``None`` (in-memory counters).
    """

    def __init__(self, store: Any | None = None, limit: int | None = None) -> None:
        self.store = store
        self._mem: dict[str, float] = {}
        self.limit = max(1, int(limit if limit is not None else LIMIT))
        self.failover_cutoff = self.limit * FAILOVER_THRESHOLD

    def select_execution_provider(
        self,
        *,
        quota_remaining: dict[str, float | None] | None = None,
        runtime: str = "python",
        isolation: str = "standard",
        reliability_scores: dict[str, float] | None = None,
        estimated_duration_s: float = 60,
        allow_local: bool = False,
        requires_browser: bool = False,
    ) -> dict[str, Any]:
        """Score execution-capable providers using this router's live quota counters."""
        if quota_remaining is None:
            resolved_quota: dict[str, float | None] = {}
            for p in ("vercel_sandbox", "upstash_box", "codesandbox"):
                usage, ok = self._try_get_usage(p)
                resolved_quota[p] = max(0.0, float(self.limit) - usage) if ok else None
            quota_remaining = resolved_quota
        return select_execution_provider(
            quota_remaining=quota_remaining,
            runtime=runtime,
            isolation=isolation,
            reliability_scores=reliability_scores,
            estimated_duration_s=estimated_duration_s,
            allow_local=allow_local,
            requires_browser=requires_browser,
        )

    # -- quota helpers -------------------------------------------------
    def _try_get_usage(self, provider: str) -> tuple[float, bool]:
        """Return ``(usage, ok)``; ``ok=False`` when the backing store read fails."""
        if self.store is None:
            val = self._mem.get(_month_key(provider), 0.0)
            return (val, True) if (math.isfinite(val) and val >= 0.0) else (0.0, False)
        if hasattr(self.store, "get_quota"):
            try:
                val = float(self.store.get_quota(provider) or 0)
                return (val, True) if (math.isfinite(val) and val >= 0.0) else (0.0, False)
            except Exception:
                return 0.0, False
        try:  # raw Redis-like
            val = float(self.store.get(_month_key(provider)) or 0)
            return (val, True) if (math.isfinite(val) and val >= 0.0) else (0.0, False)
        except Exception:
            return 0.0, False

    def _get_usage(self, provider: str) -> float:
        usage, _ok = self._try_get_usage(provider)
        return usage

    def _add_usage(self, provider: str, seconds: float) -> None:
        try:
            secs = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(secs) or secs <= 0.0:
            return
        if self.store is None:
            key = _month_key(provider)
            self._mem[key] = self._mem.get(key, 0.0) + secs
            return
        if hasattr(self.store, "incr_quota"):
            try:
                self.store.incr_quota(provider, secs)
                return
            except Exception as exc:
                log.warning("quota incr_quota failed: %s", exc)
                return
        try:  # raw Redis-like
            if hasattr(self.store, "incrbyfloat"):
                self.store.incrbyfloat(_month_key(provider), secs)
            elif hasattr(self.store, "incrby"):
                self.store.incrby(_month_key(provider), int(secs))
        except Exception as exc:
            log.warning("quota redis incr failed: %s", exc)

    # -- design add-on -------------------------------------------------
    async def _run_design(self, agent_config: dict, pr_context: dict) -> dict:
        """Design agents use their own orchestrator and never fall back to code review."""
        try:
            from design.config import settings_from
            from design.provider import DesignReviewProvider
        except ImportError:  # pragma: no cover - repo-root layout
            from backend.design.config import settings_from  # type: ignore[no-redef]
            from backend.design.provider import DesignReviewProvider  # type: ignore[no-redef]

        logs: list[str] = []
        settings = settings_from(agent_config)
        mode = str(agent_config.get("runtime_mode") or "review_only").lower()
        choice = str(getattr(settings, "sandbox", "auto") or "auto").lower()
        if choice == "none":
            desired = "review_only"
        elif choice == "vercel":
            desired = "vercel_sandbox"
        elif choice == "box":
            desired = "upstash_box"
        elif choice == "codesandbox":
            # The design capture path supports vercel/box sandboxes only;
            # CodeSandbox has no screenshot-capture runtime here (its REST
            # API cannot import/exec), so degrade honestly to text review.
            desired = "review_only"
            logs.append("router: design sandbox=codesandbox has no capture path; text-only design review.")
        else:
            desired = MODE_TO_PROVIDER.get(mode, "review_only")
        provider = desired if settings.screenshots else "review_only"
        if provider != "review_only" and self._get_usage(provider) >= self.failover_cutoff:
            logs.append(f"router: {provider} reached the quota threshold. Design review uses the diff.")
            provider = "review_only"
        logs.append(f"router: design agent -> capture={provider} (mode={mode}, sandbox={choice}).")

        try:
            result = await DesignReviewProvider().run(
                agent_config, pr_context, capture_provider=provider)
        except Exception as exc:
            return {
                "provider": "review_only",
                "sandbox_provider": None,
                "status": "failed",
                "logs": logs + [f"router: design provider raised {type(exc).__name__}"],
                "diff": "",
                "cpu_seconds": 0.0,
                "pr_comment_posted": False,
                "screenshots": [],
            }

        cpu = float(result.get("cpu_seconds") or 0.0)
        used_sandbox = provider != "review_only" and cpu > 0 and result.get("capture_attempted")
        if used_sandbox:
            self._add_usage(provider, cpu)
        result["logs"] = logs + result.get("logs", [])
        result["sandbox_provider"] = provider if used_sandbox else None
        result["provider"] = provider if used_sandbox else "review_only"
        result.setdefault("status", "completed")
        result.setdefault("diff", "")
        result.setdefault("cpu_seconds", 0.0)
        result.setdefault("pr_comment_posted", False)
        result.setdefault("design_review", None)
        result.setdefault("screenshots", [])
        return result

    # -- impeccable add-on ---------------------------------------------
    async def _run_impeccable(self, agent_config: dict, pr_context: dict) -> dict:
        """Impeccable agents run a deterministic scanner and never fall back to code review."""
        try:
            from impeccable.provider import ImpeccableReviewProvider, auto_scan_provider, settings_from
        except ImportError:  # pragma: no cover - repo-root layout
            from backend.impeccable.provider import (  # type: ignore[no-redef]
                ImpeccableReviewProvider, auto_scan_provider, settings_from)

        logs: list[str] = []
        settings = settings_from(agent_config)
        provider = auto_scan_provider(agent_config, settings)
        if provider == "codesandbox":
            # ImpeccableReviewProvider/run_scan support only vercel/box/local
            # (CodeSandbox exec is SDK-only, with no REST runtime here).
            logs.append("router: impeccable codesandbox scan is not supported by the scan runner; falling back to local.")
            provider = "local"
        if provider in ("vercel_sandbox", "upstash_box", "codesandbox") and self._get_usage(provider) >= self.failover_cutoff:
            logs.append(f"router: {provider} reached the quota threshold. Impeccable scan runs locally.")
            provider = "local"
        logs.append(f"router: impeccable agent -> scan={provider} (sandbox={settings.sandbox}).")
        try:
            result = await ImpeccableReviewProvider().run(agent_config, pr_context, scan_provider=provider)
        except Exception as exc:
            return {
                "provider": "review_only", "sandbox_provider": None, "status": "failed",
                "logs": logs + [f"router: impeccable provider raised {type(exc).__name__}"],
                "diff": "", "cpu_seconds": 0.0, "pr_comment_posted": False,
            }
        cpu = float(result.get("cpu_seconds") or 0.0)
        used_sandbox = provider in ("vercel_sandbox", "upstash_box", "codesandbox") and cpu > 0 and result.get("capture_attempted")
        if used_sandbox:
            self._add_usage(provider, cpu)
        result["logs"] = logs + result.get("logs", [])
        result["sandbox_provider"] = provider if used_sandbox else None
        result["provider"] = provider if used_sandbox else "review_only"
        return result

    # -- main entry ----------------------------------------------------
    async def run_pr_agent(self, agent_config: dict, pr_context: dict) -> dict:
        if str(agent_config.get("agent_kind") or "code").lower() == "impeccable":
            return await self._run_impeccable(agent_config, pr_context)
        if str(agent_config.get("agent_kind") or "code").lower() == "design":
            return await self._run_design(agent_config, pr_context)

        from .providers_box import UpstashBoxProvider
        from .providers_codesandbox import CodeSandboxProvider
        from .providers_review import ReviewOnlyProvider
        from .providers_vercel import VercelSandboxProvider

        logs: list[str] = []
        mode = (agent_config.get("runtime_mode") or "review_only").lower()
        requested = MODE_TO_PROVIDER.get(mode, "review_only")

        box_usage = self._get_usage("upstash_box")
        vercel_usage = self._get_usage("vercel_sandbox")
        codesandbox_usage = self._get_usage("codesandbox")
        preference = _provider_preference()

        # Failover: 90%+ usage reroutes to the other provider; both full -> review_only.
        # Preferred-provider chain (ephemeral runs only, when
        # SANDBOX_DEFAULT_PROVIDER names a sandbox): [primary, the other of
        # vercel_sandbox/upstash_box, codesandbox, review_only], skipping
        # duplicates and any provider at/above the 90% cutoff. Codesandbox
        # joins the chain only when the preference names it (as primary
        # there, so the later slot de-duplicates); when the preference is
        # unset/auto the historical branch below runs unchanged.
        provider = requested
        if requested == "vercel_sandbox" and preference == "review_only":
            provider = "review_only"
            logs.append("router: SANDBOX_DEFAULT_PROVIDER=review_only -> ephemeral runs stay review-only (0 CPU).")
        elif requested == "vercel_sandbox" and preference in ("codesandbox", "vercel_sandbox", "upstash_box"):
            usage_by_provider = {
                "upstash_box": box_usage,
                "vercel_sandbox": vercel_usage,
                "codesandbox": codesandbox_usage,
            }
            chain: list[str] = []

            def _add_to_chain(name: str) -> None:
                if name != "review_only" and name not in chain:
                    chain.append(name)

            _add_to_chain(preference)
            _add_to_chain("upstash_box" if preference == "vercel_sandbox" else "vercel_sandbox")
            if preference == "codesandbox":
                _add_to_chain("codesandbox")
            provider = "review_only"
            for candidate in chain:
                usage = usage_by_provider.get(candidate, 0.0)
                if usage >= self.failover_cutoff:
                    logs.append(
                        f"router: {candidate} quota {usage:.0f}/{self.limit} >= 90% "
                        "-> failover."
                    )
                    continue
                provider = candidate
                break
            if provider == "review_only":
                logs.append("router: preferred chain exhausted at >= 90% -> fallback review_only (0 CPU).")
            else:
                logs.append(
                    f"router: mode={mode} preference={preference} -> {provider} "
                    f"(box {box_usage:.0f}/{self.limit}, vercel {vercel_usage:.0f}/{self.limit}, "
                    f"codesandbox {codesandbox_usage:.0f}/{self.limit})."
                )
        elif (
            requested == "vercel_sandbox"
            and preference is None
            and not _provider_configured("vercel_sandbox")
            and _provider_configured("codesandbox")
        ):
            # Auto routing with only CodeSandbox configured: use it instead of
            # dispatching to an unconfigured Vercel (which would silently
            # review-fallback inside the provider). Quota still applies.
            if codesandbox_usage < self.failover_cutoff:
                provider = "codesandbox"
                logs.append(
                    f"router: mode={mode} -> vercel_sandbox has no token; using configured "
                    f"codesandbox (codesandbox {codesandbox_usage:.0f}/{self.limit})."
                )
            elif box_usage < self.failover_cutoff:
                provider = "upstash_box"
                logs.append("router: codesandbox quota >= 90% -> failover to upstash_box.")
            else:
                provider = "review_only"
                logs.append("router: codesandbox quota >= 90% and box unavailable -> fallback review_only (0 CPU).")
        elif requested == "upstash_box" and box_usage >= self.failover_cutoff:
            if vercel_usage < self.failover_cutoff:
                provider = "vercel_sandbox"
                logs.append(
                    f"router: upstash_box quota {box_usage:.0f}/{self.limit} >= 90% "
                    "-> failover to vercel_sandbox."
                )
            else:
                provider = "review_only"
                logs.append("router: both providers >= 90% -> fallback review_only (0 CPU).")
        elif requested == "vercel_sandbox" and vercel_usage >= self.failover_cutoff:
            if box_usage < self.failover_cutoff:
                provider = "upstash_box"
                logs.append(
                    f"router: vercel_sandbox quota {vercel_usage:.0f}/{self.limit} >= 90% "
                    "-> failover to upstash_box."
                )
            else:
                provider = "review_only"
                logs.append("router: both providers >= 90% -> fallback review_only (0 CPU).")
        else:
            logs.append(
                f"router: mode={mode} -> {provider} "
                f"(box {box_usage:.0f}/{self.limit}, vercel {vercel_usage:.0f}/{self.limit})."
            )

        instances = {
            "upstash_box": UpstashBoxProvider(),
            "vercel_sandbox": VercelSandboxProvider(),
            "codesandbox": CodeSandboxProvider(),
            "review_only": ReviewOnlyProvider(),
        }

        # Dispatch with exception fallback to review_only.
        started = time.monotonic()
        try:
            result = await instances[provider].run(agent_config, pr_context)
            elapsed = time.monotonic() - started
            # Only bill real sandbox execution. Review-only fallbacks report
            # status "completed_fallback" and must stay at 0 CPU-seconds.
            if (
                not result.get("cpu_seconds")
                and provider != "review_only"
                and str(result.get("status", "")) == "completed"
            ):
                result["cpu_seconds"] = round(elapsed, 2)
        except Exception as exc:
            elapsed = time.monotonic() - started
            logs.append(f"router: {provider} raised {type(exc).__name__} — fallback review_only.")
            if provider == "review_only":
                return {
                    "provider": "review_only",
                    "status": "failed",
                    "logs": logs + [f"router: review_only failed: {exc}"],
                    "diff": "",
                    "cpu_seconds": 0.0,
                    "pr_comment_posted": False,
                }
            try:
                result = await instances["review_only"].run(agent_config, pr_context)
                result["provider"] = "review_only"
                result["cpu_seconds"] = 0.0
            except Exception as exc2:
                return {
                    "provider": "review_only",
                    "status": "failed",
                    "logs": logs + [f"router: fallback failed: {exc2}"],
                    "diff": "",
                    "cpu_seconds": 0.0,
                    "pr_comment_posted": False,
                }

        # A successful sandbox exec supplies evidence; the review provider
        # supplies the PR diff, findings and publication outcome.
        reviewed_after_exec = (
            provider in ("upstash_box", "vercel_sandbox")
            and result.get("provider") == provider
            and result.get("status") == "completed"
        )
        if reviewed_after_exec:
            execution_result = result
            executed_sha = str(execution_result.get("executed_sha") or "").lower()
            review_context = (
                {**pr_context, "sha": executed_sha, "pin_review_head": True}
                if executed_sha else pr_context
            )
            try:
                result = await instances["review_only"].run(agent_config, review_context)
            except Exception as exc:
                result = {
                    "status": "failed",
                    "logs": [f"router: review after sandbox execution raised {type(exc).__name__}."],
                }
            result.update(
                provider=provider,
                cpu_seconds=execution_result.get("cpu_seconds", 0.0),
                logs=execution_result.get("logs", []) + result.get("logs", []),
            )
            if executed_sha and executed_sha == str(result.get("reviewed_sha") or "").lower():
                result["execution"] = {"sha": executed_sha, "exit_code": 0, "stdout": execution_result.get("diff", "")}
            else:
                result["logs"].append("router: sandbox evidence omitted because review and execution revisions did not match.")

        # Merge router logs, track quota (successful sandbox runs only).
        result["logs"] = logs + result.get("logs", [])
        cpu = float(result.get("cpu_seconds") or 0.0)
        _status = str(result.get("status", ""))
        _result_provider = result.get("provider")
        if (
            _result_provider in ("upstash_box", "vercel_sandbox", "codesandbox")
            and cpu > 0
            and (
                reviewed_after_exec
                or _status == "completed"
                or (
                    _result_provider == "codesandbox"
                    and _status == "completed_fallback"
                    and isinstance(result.get("execution"), dict)
                    and result["execution"].get("exit_code") == 0
                )
            )
        ):
            self._add_usage(_result_provider, cpu)

        result.setdefault("provider", provider)
        result.setdefault("status", "completed")
        result.setdefault("logs", logs)
        result.setdefault("diff", "")
        result.setdefault("cpu_seconds", 0.0)
        result.setdefault("pr_comment_posted", False)
        return result


async def run_pr_agent(
    agent_config: dict,
    pr_context: dict,
    store: Any | None = None,
    limit: int | None = None,
) -> dict:
    """Module-level convenience wrapper used by backend/main.py dispatch.

    Lazily binds to the shared ``store`` module when no explicit store is
    passed, so quota counters land in Redis (or the memory fallback).
    """
    if store is None:
        try:
            import store as _store  # cwd=backend
        except ImportError:
            try:
                from backend import store as _store  # repo-root layout
            except ImportError:
                _store = None
        store = _store
    return await SandboxRouter(store, limit=limit).run_pr_agent(agent_config, pr_context)
