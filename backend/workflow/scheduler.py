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
import re
import uuid
from typing import Any, Awaitable, Callable, Iterable

from .collector import (
    ABSOLUTE_MAX_WAIT_S,
    ExternalFinding,
    ProviderState,
    _dedupe_key,
    apply_review_event,
    collect,
    detect_provider,
    ext_findings_lock,
    handle_late_finding,
    merge_provenance,
    normalize_signal,
)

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


def findings_key(repo: str, pr_number: int, head_sha: str) -> str:
    return f"wfext:{repo.lower()}:{int(pr_number)}:{head_sha.lower()}"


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


def load_findings(repo: str, pr_number: int, head_sha: str) -> list[dict[str, Any]]:
    """Load persisted normalized ExternalFinding records for ``(repo, pr, head_sha)``."""
    raw = _store().rget_json(findings_key(repo, pr_number, head_sha))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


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


_LINK_NEXT_RE = re.compile(r'<([^>]+)>\s*;\s*rel=["\']?next["\']?', re.IGNORECASE)


def _next_link(headers: Any) -> str | None:
    if not headers:
        return None
    link = None
    if hasattr(headers, "get"):
        link = headers.get("link") or headers.get("Link")
    if not link:
        return None
    match = _LINK_NEXT_RE.search(str(link))
    return match.group(1) if match else None


def _is_rate_limited_response(resp: Any) -> bool:
    status = getattr(resp, "status_code", 0)
    if status == 429:
        return True
    if status != 403:
        return False
    headers = getattr(resp, "headers", None) or {}
    remaining = headers.get("x-ratelimit-remaining") or headers.get("X-RateLimit-Remaining")
    if str(remaining or "").strip() == "0":
        return True
    try:
        text = str(getattr(resp, "text", "") or "").strip().lower()
    except Exception:
        text = ""
    if not text or text == "{}" or "rate limit" in text or "secondary rate" in text or "abuse" in text:
        return True
    return False


def _derive_provider_states(
    reviews: list[dict[str, Any]],
    comments: list[dict[str, Any]],
    *,
    issue_comments: list[dict[str, Any]] | None = None,
    check_runs: list[dict[str, Any]] | None = None,
    head_sha: str | None = None,
    own_logins: Iterable[str] | None = None,
) -> dict[str, ProviderState]:
    """Derive external bot provider states from raw GitHub reviews, comments, and check runs."""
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
    for row in (issue_comments or []):
        _record(row, is_review=False)
    for run in (check_runs or []):
        app = run.get("app") if isinstance(run.get("app"), dict) else {}
        slug = str(app.get("slug") or app.get("name") or "").strip()
        if not slug or slug.lower() in own or f"{slug.lower()}[bot]" in own:
            continue
        provider = detect_provider(slug)
        if provider in ("human", "generic_bot"):
            continue
        run_status = str(run.get("status") or "").strip().lower()
        st = ProviderState.COMPLETED if run_status == "completed" else ProviderState.IN_PROGRESS
        if provider not in states or st == ProviderState.COMPLETED:
            states[provider] = st
    return states


def github_fetcher(
    http: Any,
    repo: str,
    pr_number: int,
    token: str,
    *,
    head_sha: str | None = None,
    own_logins: Iterable[str] | None = None,
    max_pages: int = 5,
    max_requests: int = 20,
) -> Callable[[], Awaitable[tuple[list[dict[str, Any]], dict[str, ProviderState]]]]:
    """Fetcher returning ``(rows, provider_states)`` across PR reviews, review comments,
    issue comments, and (when ``head_sha`` is set) check runs + commit statuses.

    Follows ``Link: <...>; rel="next"`` pagination within explicit ``max_pages``
    (per endpoint) and ``max_requests`` (per fetch) budgets, and maps HTTP 403/429
    rate limits gracefully to ``ProviderState.RATE_LIMITED``.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    page_limit = max(1, int(max_pages))
    req_limit = max(1, int(max_requests))

    async def _fetch() -> tuple[list[dict[str, Any]], dict[str, ProviderState]]:
        reviews: list[dict[str, Any]] = []
        comments: list[dict[str, Any]] = []
        issue_comments: list[dict[str, Any]] = []
        check_runs: list[dict[str, Any]] = []
        annotations: list[dict[str, Any]] = []
        statuses: list[dict[str, Any]] = []
        requests_used = 0
        rate_limited = False
        endpoint_failed = False

        async def _get_paginated(
            initial_url: str,
            *,
            extract: Callable[[Any], list[dict[str, Any]]],
            source_type: str,
            bucket: list[dict[str, Any]],
            extra_fields: dict[str, Any] | None = None,
        ) -> None:
            nonlocal requests_used, rate_limited, endpoint_failed
            url: str | None = initial_url
            pages = 0
            while url and pages < page_limit and requests_used < req_limit and not rate_limited:
                requests_used += 1
                pages += 1
                kwargs: dict[str, Any] = {"headers": headers}
                if pages == 1:
                    kwargs["params"] = {"per_page": 100}
                resp = await http.get(url, **kwargs)
                if _is_rate_limited_response(resp):
                    rate_limited = True
                    return
                if getattr(resp, "status_code", 0) != 200:
                    endpoint_failed = True
                    return
                try:
                    payload = resp.json()
                except Exception:
                    endpoint_failed = True
                    return
                for item in extract(payload):
                    row = dict(item)
                    row.setdefault("source_type", source_type)
                    if extra_fields:
                        for k, v in extra_fields.items():
                            row.setdefault(k, v)
                    bucket.append(row)
                url = _next_link(getattr(resp, "headers", None))

        def _list_extract(payload: Any) -> list[dict[str, Any]]:
            return [r for r in payload if isinstance(r, dict)] if isinstance(payload, list) else []

        own_set = {
            str(x).strip().lower()
            for x in (own_logins if own_logins is not None else _own_logins())
            if str(x).strip()
        }

        def _check_runs_extract(payload: Any) -> list[dict[str, Any]]:
            if isinstance(payload, dict) and isinstance(payload.get("check_runs"), list):
                out: list[dict[str, Any]] = []
                for r in payload["check_runs"]:
                    if not isinstance(r, dict):
                        continue
                    app = r.get("app") if isinstance(r.get("app"), dict) else {}
                    slug = str(app.get("slug") or "").strip().lower()
                    if slug and (slug in own_set or f"{slug}[bot]" in own_set):
                        continue
                    if str(r.get("name") or "").strip() == "PR Agent / Merge Readiness":
                        continue
                    out.append(r)
                return out
            return []

        def _statuses_extract(payload: Any) -> list[dict[str, Any]]:
            if isinstance(payload, dict) and isinstance(payload.get("statuses"), list):
                sha = payload.get("sha") or head_sha
                out: list[dict[str, Any]] = []
                for r in payload["statuses"]:
                    if isinstance(r, dict):
                        copy = dict(r)
                        if sha:
                            copy.setdefault("sha", sha)
                        out.append(copy)
                return out
            return []

        await _get_paginated(
            f"{_GITHUB_API}/repos/{repo}/pulls/{int(pr_number)}/reviews",
            extract=_list_extract,
            source_type="pull_request_review",
            bucket=reviews,
        )
        await _get_paginated(
            f"{_GITHUB_API}/repos/{repo}/pulls/{int(pr_number)}/comments",
            extract=_list_extract,
            source_type="pull_request_review_comment",
            bucket=comments,
        )
        await _get_paginated(
            f"{_GITHUB_API}/repos/{repo}/issues/{int(pr_number)}/comments",
            extract=_list_extract,
            source_type="issue_comment",
            bucket=issue_comments,
        )
        if head_sha and not rate_limited and requests_used < req_limit:
            await _get_paginated(
                f"{_GITHUB_API}/repos/{repo}/commits/{head_sha}/check-runs",
                extract=_check_runs_extract,
                source_type="check_run",
                bucket=check_runs,
                extra_fields={"head_sha": head_sha},
            )
            for run in check_runs:
                output = run.get("output") if isinstance(run.get("output"), dict) else {}
                raw_anns = output.get("annotations") if isinstance(output.get("annotations"), list) else []
                ann_extra: dict[str, Any] = {
                    "check_run_id": run.get("id"),
                    "name": run.get("name"),
                    "head_sha": run.get("head_sha") or head_sha,
                    "html_url": run.get("html_url") or run.get("details_url"),
                }
                if isinstance(run.get("app"), dict):
                    ann_extra["app"] = run["app"]
                if raw_anns:
                    for ann in raw_anns:
                        if isinstance(ann, dict):
                            ann_row = dict(ann)
                            ann_row["source_type"] = "check_run_annotation"
                            for k, v in ann_extra.items():
                                ann_row.setdefault(k, v)
                            annotations.append(ann_row)
                else:
                    try:
                        ann_count = int(output.get("annotations_count") or 0)
                    except (TypeError, ValueError):
                        ann_count = 0
                    ann_url = str(output.get("annotations_url") or "").strip()
                    if (
                        ann_count > 0
                        and ann_url.startswith(f"{_GITHUB_API}/")
                        and not rate_limited
                        and requests_used < req_limit
                    ):
                        await _get_paginated(
                            ann_url,
                            extract=_list_extract,
                            source_type="check_run_annotation",
                            bucket=annotations,
                            extra_fields=ann_extra,
                        )
            await _get_paginated(
                f"{_GITHUB_API}/repos/{repo}/commits/{head_sha}/status",
                extract=_statuses_extract,
                source_type="commit_status",
                bucket=statuses,
                extra_fields={"head_sha": head_sha},
            )

        states = _derive_provider_states(
            reviews,
            comments,
            issue_comments=issue_comments,
            check_runs=check_runs,
            head_sha=head_sha,
            own_logins=own_logins,
        )
        if rate_limited:
            states["github_api"] = ProviderState.RATE_LIMITED
        elif endpoint_failed:
            # Non-terminal state prevents collect() from marking partial failed reads as complete.
            states["github_api"] = ProviderState.IN_PROGRESS
        all_rows = reviews + comments + issue_comments + check_runs + annotations + statuses
        return all_rows, states

    return _fetch


def _summarize(result: Any, head_sha: str) -> dict[str, Any]:
    providers = {str(k): str(getattr(v, "value", v)) for k, v in (result.providers or {}).items()}
    by_sev: dict[str, int] = {}
    for f in result.findings:
        sev = str(getattr(f, "severity", "") or "unknown").lower()
        by_sev[sev] = by_sev.get(sev, 0) + 1
    incomplete_sources = list(result.incomplete_sources)
    no_providers_clean = (
        result.decided_by == "no_providers" and not incomplete_sources and not providers
    )
    return {
        "head_sha": head_sha.lower(),
        "complete": bool(result.complete) or no_providers_clean,
        "decided_by": result.decided_by,
        "providers": providers,
        "incomplete_sources": incomplete_sources,
        "finding_count": len(result.findings),
        "findings_by_severity": by_sev,
        "needs_revalidation": bool(result.needs_revalidation),
        "duplicates_dropped": int(result.duplicates_dropped),
        **({"skipped_no_providers": True} if no_providers_clean else {}),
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
    polled_findings = list(result.findings or [])
    fkey = findings_key(repo, pr_number, head_sha)
    with ext_findings_lock(st, fkey):
        # Reconcile polled findings with any webhook-ingested additions/edits/deletions
        # written concurrently during collection so webhook evidence is never lost.
        existing_dicts = load_findings(repo, pr_number, head_sha)
        existing_items: list[ExternalFinding] = []
        for item in existing_dicts:
            try:
                existing_items.append(ExternalFinding.model_validate(item))
            except Exception:
                continue
        by_key: dict[tuple[Any, ...], ExternalFinding] = {}
        ordered_items: list[ExternalFinding] = []
        for pf in polled_findings:
            pk = _dedupe_key(pf)
            if pk is not None:
                by_key[pk] = pf
            ordered_items.append(pf)
        for ef in existing_items:
            ek = _dedupe_key(ef)
            if ek is not None and ek in by_key:
                # Preserve explicit webhook DELETED tombstone or newer edit revision.
                if ef.validation_status == "DELETED":
                    idx = ordered_items.index(by_key[ek])
                    ordered_items[idx] = ef
                    by_key[ek] = ef
            else:
                if ek is not None:
                    by_key[ek] = ef
                ordered_items.append(ef)
        active = [f for f in ordered_items if f.validation_status != "DELETED"]
        deleted = [f for f in ordered_items if f.validation_status == "DELETED"]
        merged_findings = merge_provenance(active) + deleted
        st.rset_json(
            fkey,
            [f.model_dump(mode="json") for f in merged_findings],
            ex=RESULT_TTL_S,
        )
    summary = _summarize(result, head_sha)
    summary["finding_count"] = len([f for f in merged_findings if f.validation_status != "DELETED"])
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
        lease_k = _lease_key(repo, pr_number, head_sha)
        lease_token = uuid.uuid4().hex
        if not st.rset(lease_k, lease_token, ex=_LEASE_TTL_S, nx=True):
            continue  # another worker (or an earlier sweep) owns this head
        try:
            token, _kind = await token_for_repo(repo)
        except Exception:
            token = ""
        if not token:
            st.rdelete_if_equal(lease_k, lease_token)
            continue

        async def _task(repo: str = repo, pr_number: int = pr_number, head_sha: str = head_sha,
                        token: str = token, risk: str = str(entry.get("risk") or "normal"),
                        lease_k: str = lease_k, lease_token: str = lease_token) -> None:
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
            finally:
                try:
                    st.rdelete_if_equal(lease_k, lease_token)
                except Exception as exc:
                    log.debug("collector lease release skipped (%s)", type(exc).__name__)

        task = asyncio.create_task(_task())
        _IN_FLIGHT.add(task)
        task.add_done_callback(_IN_FLIGHT.discard)
        started += 1
    return started


def ingest_webhook_event(
    repo: str,
    pr_number: int,
    head_sha: str,
    event_action: str,
    payload: dict[str, Any],
    *,
    taskmaster: Any = None,
    ledger: Any = None,
) -> dict[str, Any]:
    """Ingest a webhook-delivered external review/comment/check/status event.

    Handles ``created``, ``edited``, ``deleted``, ``submitted``, and late
    arrivals after collection has already completed for ``head_sha``.
    Persists updated normalized findings at ``wfext:{repo}:{pr}:{head}`` and,
    when a blocking finding arrives after collection completed, triggers
    :func:`handle_late_finding` to reopen/invalidate ``MERGE_READY`` state.
    """
    st = _store()
    action = str(event_action or (payload.get("action") if isinstance(payload, dict) else "") or "created").strip().lower()
    raw = dict(payload) if isinstance(payload, dict) else {}
    raw["action"] = action

    fkey = findings_key(repo, pr_number, head_sha)
    with ext_findings_lock(st, fkey):
        existing_dicts = load_findings(repo, pr_number, head_sha)
        existing_items: list[ExternalFinding] = []
        for item in existing_dicts:
            try:
                existing_items.append(ExternalFinding.model_validate(item))
            except Exception:
                continue

        probe = normalize_signal(raw)
        probe_key = _dedupe_key(probe)
        match_idx: int | None = None
        for idx, cur in enumerate(existing_items):
            cur_key = _dedupe_key(cur)
            if probe_key is not None and cur_key == probe_key:
                match_idx = idx
                break
            if probe.external_comment_id is not None and cur.external_comment_id == probe.external_comment_id and cur.provider == probe.provider:
                match_idx = idx
                break
            if probe.external_review_id is not None and cur.external_review_id == probe.external_review_id and cur.provider == probe.provider and cur.external_comment_id is None and probe.external_comment_id is None:
                match_idx = idx
                break
            if probe.fingerprint and cur.fingerprint == probe.fingerprint and cur.provider == probe.provider:
                match_idx = idx
                break

        matched_existing = existing_items[match_idx] if match_idx is not None else None
        updated = apply_review_event(matched_existing, raw)
        if match_idx is not None:
            existing_items[match_idx] = updated
        else:
            existing_items.append(updated)

        # Preserve deleted items distinctly; merge provenance across active items.
        active = [f for f in existing_items if f.validation_status != "DELETED"]
        deleted = [f for f in existing_items if f.validation_status == "DELETED"]
        merged = merge_provenance(active) + deleted
        st.rset_json(
            findings_key(repo, pr_number, head_sha),
            [f.model_dump(mode="json") for f in merged],
            ex=RESULT_TTL_S,
        )

    already_collected = load_result(repo, pr_number, head_sha) is not None
    is_late = already_collected and action != "deleted"
    late_result: dict[str, Any] | None = None
    if is_late:
        late_result = handle_late_finding(
            repo,
            pr_number,
            head_sha,
            updated,
            taskmaster=taskmaster,
            ledger=ledger,
            store_mod=st,
        )
        new_tid = str((late_result or {}).get("new_task_id") or "").strip()
        if late_result and late_result.get("reopened") and new_tid:
            try:
                try:
                    import durable as _durable
                except ImportError:  # pragma: no cover
                    from backend import durable as _durable  # type: ignore[no-redef]
                if _durable.enabled() and os.getenv("HELIOS_WORKFLOW_SHADOW_ONLY", "").strip().lower() not in ("1", "true", "yes"):
                    _durable.stage_workflow(
                        new_tid,
                        {"repo": repo, "pr_number": int(pr_number), "head_sha": head_sha},
                    )
                    _durable.submit_workflow(new_tid)
            except Exception as exc:
                log.warning("collector: durable submit for reopened task %s failed (%s)", new_tid, type(exc).__name__)

    return {
        "action": action,
        "finding": updated.model_dump(mode="json"),
        "total_findings": len(merged),
        "late": is_late,
        "reopened": bool(late_result and late_result.get("reopened")),
        "late_result": late_result,
    }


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
    "findings_key",
    "github_fetcher",
    "ingest_webhook_event",
    "load_findings",
    "load_result",
    "mark_pending",
    "pending_key",
    "result_key",
    "run_collection",
    "sweep",
]
