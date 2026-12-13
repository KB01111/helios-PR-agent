"""Production scheduling for the External Review Collector.

``collector.collect()`` is a pure polling library (injected fetcher/clock).
This module drives it per PR head in the live backend:

1. The webhook shadow hook calls :func:`mark_pending` after a manifest is
   built (one ``wfcollect-pending:{repo}:{pr}`` key, value = head SHA).
2. The backend's periodic reaper loop calls :func:`sweep`, which leases each
   pending head (``wfcollect-lease:...`` NX, TTL > max collection window) and
   starts a bounded number of background collection tasks.
3. Each task polls GitHub reviews + review comments for that head through
   ``collect()`` (30 s poll interval by default to protect API quota),
   persists a summary at ``wfcollect:{repo}:{pr}:{head}`` (bounded TTL) and
   appends an ``external_review_collected`` ledger event. The pending key is
   cleared only if it still points at the same head (a newer push re-queues).

Every failure is logged and leaves the PR re-collectable; nothing here can
change webhook dispatch, review output, or published readiness. External
review text is carried as sanitized data only (see ``collector``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Awaitable, Callable, Iterable

from .collector import ABSOLUTE_MAX_WAIT_S, ProviderState, collect, detect_provider

log = logging.getLogger("pr-agent.workflow.scheduler")

PENDING_PREFIX = "wfcollect-pending:"
RESULT_TTL_S = 14 * 24 * 3600
PENDING_TTL_S = 24 * 3600
_LEASE_TTL_S = ABSOLUTE_MAX_WAIT_S + 120
_GITHUB_API = "https://api.github.com"

# Strong references so in-flight collection tasks are not garbage-collected.
_IN_FLIGHT: set[asyncio.Task[Any]] = set()


def _store() -> Any:
    try:
        import store as store_module
    except ImportError:  # pragma: no cover - repo-root import layout
        from backend import store as store_module  # type: ignore[no-redef]
    return store_module


def enabled() -> bool:
    """Scheduling follows the workflow switch; ``HELIOS_COLLECTOR_ENABLED=0`` disables it alone."""
    for env in ("HELIOS_WORKFLOW_ENABLED", "HELIOS_COLLECTOR_ENABLED"):
        if os.getenv(env, "").strip().lower() in ("0", "false"):
            return False
    return True


def pending_key(repo: str, pr_number: int) -> str:
    return f"{PENDING_PREFIX}{repo.lower()}:{int(pr_number)}"


def result_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfcollect:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def _lease_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfcollect-lease:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


def mark_pending(repo: str, pr_number: int, head_sha: str, *, risk: str = "normal") -> None:
    """Queue (or re-point) collection for the PR's current head."""
    if not enabled() or not head_sha:
        return
    _store().rset_json(
        pending_key(repo, pr_number),
        {"head_sha": head_sha.lower(), "risk": str(risk or "normal")},
        ex=PENDING_TTL_S,
    )


def load_result(repo: str, pr_number: int, head_sha: str) -> dict[str, Any] | None:
    raw = _store().rget_json(result_key(repo, pr_number, head_sha))
    return raw if isinstance(raw, dict) else None


def _own_logins() -> list[str]:
    raw = os.getenv("HELIOS_BOT_LOGINS", "").strip() or "pr-agent[bot]"
    logins = [x.strip().lower() for x in raw.split(",") if x.strip()]
    try:
        try:
            import github_app
        except ImportError:  # pragma: no cover
            from backend import github_app  # type: ignore[no-redef]
        slug = str(github_app.app_slug() or "").strip().lower()
        if slug:
            logins += [slug, f"{slug}[bot]"]
    except Exception:
        pass
    return logins


def _derive_provider_states(
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    *,
    head_sha: str | None = None,
    own_logins: Iterable[str] | None = None,
) -> dict[str, ProviderState]:
    """Derive external bot provider states from raw GitHub reviews and review comments."""
    own = {str(x).strip().lower() for x in (own_logins if own_logins is not None else _own_logins()) if str(x).strip()}
    target_head = (head_sha or "").strip().lower()
    states: dict[str, ProviderState] = {}

    def _record(row: dict[str, Any], *, is_review: bool) -> None:
        user = row.get("user") if isinstance(row.get("user"), dict) else {}
        login = str(user.get("login") or "").strip()
        if not login or login.lower() in own:
            return
        if str(user.get("type") or "") == "User":
            return
        provider = detect_provider(login)
        if provider == "human":
            return
        commit_id = str(row.get("commit_id") or row.get("original_commit_id") or "").strip().lower()
        if target_head and commit_id and commit_id != target_head:
            return
        if is_review:
            review_state = str(row.get("state") or "").strip().upper()
            st = ProviderState.IN_PROGRESS if review_state == "PENDING" else ProviderState.COMPLETED
        else:
            st = ProviderState.IN_PROGRESS
        if provider not in states or st == ProviderState.COMPLETED:
            states[provider] = st

    for row in reviews:
        _record(row, is_review=True)
    for row in comments:
        _record(row, is_review=False)
    return states


def github_fetcher(
    http: Any,
    repo: str,
    pr_number: int,
    token: str,
    *,
    head_sha: str | None = None,
    own_logins: Iterable[str] | None = None,
) -> Callable[[], Awaitable[tuple[list[dict[str, Any]], dict[str, ProviderState]]]]:
    """Fetcher returning ``(rows, provider_states)`` for reviews + review comments (all pages)."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    async def _fetch() -> tuple[list[dict[str, Any]], dict[str, ProviderState]]:
        reviews: list[dict[str, Any]] = []
        comments: list[dict[str, Any]] = []
        for path, bucket in (("reviews", reviews), ("comments", comments)):
            endpoint = f"{_GITHUB_API}/repos/{repo}/pulls/{int(pr_number)}/{path}"
            url = endpoint
            for page in range(100):
                resp = await http.get(url, headers=headers, params={"per_page": 100} if page == 0 else None)
                if resp.status_code != 200:
                    raise RuntimeError(f"GitHub {path} collection failed: HTTP {resp.status_code}")
                rows = resp.json()
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise ValueError(f"Invalid GitHub {path} page")
                bucket.extend(rows)
                url = resp.links.get("next", {}).get("url")
                if not url:
                    break
                if not url.startswith(_GITHUB_API + "/"):
                    raise ValueError(f"Unexpected GitHub {path} pagination URL")
            else:
                raise RuntimeError(f"Incomplete GitHub {path} coverage: page limit reached")
        states = _derive_provider_states(
            reviews, comments, head_sha=head_sha, own_logins=own_logins,
        )
        return reviews + comments, states

    return _fetch


def _summarize(result: Any, head_sha: str) -> dict[str, Any]:
    providers = {str(k): str(getattr(v, "value", v)) for k, v in (result.providers or {}).items()}
    by_sev: dict[str, int] = {}
    for f in result.findings:
        sev = str(getattr(f, "severity", "") or "unknown").lower()
        by_sev[sev] = by_sev.get(sev, 0) + 1
    return {
        "head_sha": head_sha.lower(),
        "complete": bool(result.complete),
        "decided_by": result.decided_by,
        "providers": providers,
        "incomplete_sources": list(result.incomplete_sources),
        "finding_count": len(result.findings),
        "findings_by_severity": by_sev,
        "needs_revalidation": bool(result.needs_revalidation),
        "duplicates_dropped": int(result.duplicates_dropped),
    }


async def run_collection(
    repo: str,
    pr_number: int,
    head_sha: str,
    *,
    fetcher: Callable[[], Awaitable[Any]],
    risk: str = "normal",
    poll_interval_s: float | None = None,
    expected_providers: Iterable[str] | None = None,
    collect_fn: Callable[..., Awaitable[Any]] = collect,
) -> dict[str, Any]:
    """Run one collection for ``head_sha`` and persist its summary + ledger event."""
    st = _store()
    interval = poll_interval_s if poll_interval_s is not None else float(
        os.getenv("HELIOS_COLLECTOR_POLL_S", "30") or 30
    )
    collect_kwargs: dict[str, Any] = {
        "risk": risk,
        "poll_interval_s": max(1.0, interval),
        "own_logins": _own_logins(),
        "current_head": head_sha.lower(),
    }
    if expected_providers is not None:
        collect_kwargs["expected_providers"] = list(expected_providers)
    result = await collect_fn(fetcher, **collect_kwargs)
    summary = _summarize(result, head_sha)
    try:
        from .context import Ledger, LedgerEvent, StoreAdapter

        Ledger(StoreAdapter(st)).append_event(
            repo,
            int(pr_number),
            head_sha,
            LedgerEvent(
                event_id=f"collected:{head_sha.lower()}",
                kind="external_review_collected",
                idempotency_key=f"collected:{head_sha.lower()}",
                payload={
                    "complete": summary["complete"],
                    "decided_by": summary["decided_by"],
                    "providers": summary["providers"],
                    "finding_count": summary["finding_count"],
                    "summary": "external review collection finished",
                },
            ),
        )
    except Exception as exc:
        log.debug("collector ledger append failed for %s#%s (%s)", repo, pr_number, type(exc).__name__)
        raise
    st.rset_json(result_key(repo, pr_number, head_sha), summary, ex=RESULT_TTL_S)
    pkey = pending_key(repo, pr_number)
    raw_current = st.rget(pkey)
    if raw_current is not None:
        try:
            current = json.loads(raw_current)
        except (TypeError, ValueError):
            current = None
        if isinstance(current, dict) and str(current.get("head_sha") or "") == head_sha.lower():
            st.rdelete_if_equal(pkey, raw_current)
    return summary


async def sweep(
    token_for_repo: Callable[[str], Awaitable[tuple[str, str]]],
    *,
    http_factory: Callable[[], Any] | None = None,
    max_in_flight: int | None = None,
) -> int:
    """Start background collections for leased pending heads; returns how many started."""
    if not enabled():
        return 0
    st = _store()
    limit = max_in_flight or int(os.getenv("HELIOS_COLLECTOR_MAX_IN_FLIGHT", "3") or 3)
    started = 0
    try:
        keys = await asyncio.to_thread(st.rkeys, f"{PENDING_PREFIX}*")
    except Exception as exc:
        log.warning("collector sweep: listing pending keys failed (%s)", type(exc).__name__)
        return 0
    for key in keys:
        if len(_IN_FLIGHT) >= limit:
            break
        key_s = key.decode() if isinstance(key, bytes) else str(key)
        rest = key_s[len(PENDING_PREFIX):]
        repo, _, pr_raw = rest.rpartition(":")
        try:
            pr_number = int(pr_raw)
        except ValueError:
            continue
        entry = st.rget_json(key_s)
        if not isinstance(entry, dict) or not entry.get("head_sha") or "/" not in repo:
            continue
        head_sha = str(entry["head_sha"])
        if not st.rset(_lease_key(repo, pr_number, head_sha), "1", ex=_LEASE_TTL_S, nx=True):
            continue  # another worker (or an earlier sweep) owns this head
        try:
            token, _kind = await token_for_repo(repo)
        except Exception:
            token = ""
        if not token:
            st.rdelete(_lease_key(repo, pr_number, head_sha))
            continue

        async def _task(repo: str = repo, pr_number: int = pr_number, head_sha: str = head_sha,
                        token: str = token, risk: str = str(entry.get("risk") or "normal")) -> None:
            try:
                try:
                    import gh_http
                except ImportError:  # pragma: no cover
                    from backend import gh_http  # type: ignore[no-redef]
                factory = http_factory or (lambda: gh_http.client(timeout=20.0))
                async with factory() as http:
                    await run_collection(
                        repo, pr_number, head_sha,
                        fetcher=github_fetcher(http, repo, pr_number, token, head_sha=head_sha),
                        risk=risk,
                    )
            except Exception as exc:
                log.warning("collector: collection failed for %s#%s (%s)", repo, pr_number, type(exc).__name__)
                st.rdelete(_lease_key(repo, pr_number, head_sha))  # allow a retry next sweep

        task = asyncio.create_task(_task())
        _IN_FLIGHT.add(task)
        task.add_done_callback(_IN_FLIGHT.discard)
        started += 1
    return started


def describe(repo: str, pr_number: int, head_sha: str) -> dict[str, Any]:
    """Collection state for the dashboard: result, pending, or not scheduled."""
    result = load_result(repo, pr_number, head_sha) if head_sha else None
    if result is not None:
        return {"state": "collected", **result}
    pending = _store().rget_json(pending_key(repo, pr_number))
    if isinstance(pending, dict) and str(pending.get("head_sha") or "") == (head_sha or "").lower():
        return {"state": "pending", "head_sha": head_sha.lower()}
    return {"state": "not_scheduled" if enabled() else "disabled"}


__all__ = [
    "describe",
    "enabled",
    "github_fetcher",
    "load_result",
    "mark_pending",
    "pending_key",
    "result_key",
    "run_collection",
    "sweep",
]
