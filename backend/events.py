"""GitHub event router: one handler per ``X-GitHub-Event``.

``pull_request`` commit events (opened / reopened / synchronize / labeled)
keep their existing path in ``main.github_webhook`` (triage, debounce, runs).
Everything else lands here. In Phase 0 the handlers *record* what happened
so later phases can act on it:

* a capped per-PR activity log (``pract:``) — reviews, threads, CI results,
  comments, merges — the raw signal for the merge-readiness score;
* a ``prdirty:`` marker that tells the scorer to recompute;
* GitHub App installation ids per repo (token minting);
* ``.pragent.yaml`` cache invalidation on pushes that touch it.

Handlers register with ``@on("event")``; ``route()`` dispatches and dedupes
redeliveries by ``X-GitHub-Delivery``.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

try:  # cwd=backend
    import gh_http
except ImportError:  # pragma: no cover - repo-root import layout
    from backend import gh_http  # type: ignore[no-redef]
try:  # cwd=backend
    import datamodel as dm
    import github_app
    import store
    import tenancy
except ImportError:  # pragma: no cover - `uvicorn backend.main:app` from repo root
    from backend import datamodel as dm  # type: ignore[no-redef]
    from backend import github_app  # type: ignore[no-redef]
    from backend import store  # type: ignore[no-redef]
    from backend import tenancy  # type: ignore[no-redef]

log = logging.getLogger("pr-agent.events")

CONFIG_FILES = (".pragent.yaml", ".pragent.yml", ".coderabbit.yaml", ".coderabbit.yml")
OWN_CHECK_RUN_NAME = "PR Agent · Merge readiness"
OWN_STATUS_CONTEXT = "pr-agent/merge-readiness"
# Bot senders are ignored for conversational events (no reply loops), but not
# for CI results: check suites and statuses are usually posted by bots.
_BOT_SENSITIVE = {"issue_comment", "pull_request_review_comment", "pull_request_review"}
_MENTION_RE_CACHE: dict[str, re.Pattern[str]] = {}


@dataclass
class EventContext:
    event: str
    action: str
    payload: dict[str, Any]
    delivery: str = ""
    repo: str = ""
    sender_is_bot: bool = False
    auth_source: str = ""
    result: dict[str, Any] = field(default_factory=dict)


Handler = Callable[[EventContext], Awaitable[dict[str, Any]]]
_HANDLERS: dict[str, list[Handler]] = {}


def on(event: str) -> Callable[[Handler], Handler]:
    def deco(fn: Handler) -> Handler:
        _HANDLERS.setdefault(event, []).append(fn)
        return fn

    return deco


def handled_events() -> list[str]:
    return sorted(_HANDLERS)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _str(obj: Any, *path: str) -> str:
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return ""
        cur = cur.get(key)
    return cur if isinstance(cur, str) else ""


_BOT_LOGIN_SUFFIX = "[bot]"


def _author_is_bot(user: Any) -> bool:
    """True when a GitHub ``user`` object denotes a bot (type or [bot] login)."""
    if not isinstance(user, dict):
        return False
    return user.get("type") == "Bot" or str(user.get("login") or "").lower().endswith(_BOT_LOGIN_SUFFIX)


def _int(obj: Any, *path: str) -> int:
    cur = obj
    for key in path:
        if not isinstance(cur, dict):
            return 0
        cur = cur.get(key)
    try:
        return int(cur) if not isinstance(cur, bool) else 0
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Shared recording helpers
# ---------------------------------------------------------------------------


def mark_dirty(repo: str, pr_number: int) -> str | None:
    """Stamp `prdirty:{repo}:{pr}` with a unique token so compare-and-delete
    after recomputation never clears a newer invalidation."""
    if not dm.valid_repo(repo) or pr_number <= 0:
        return None
    token = f"{_now()}:{uuid.uuid4().hex[:8]}"
    store.rset(dm.dirty_key(repo, pr_number), token, ex=dm.DIRTY_TTL_S)
    return token


def _activity_entry_is_bot(entry: Any) -> bool:
    """True when a stored activity entry was authored by a bot."""
    if not isinstance(entry, dict):
        return False
    if entry.get("is_bot") is True:
        return True
    if str(entry.get("author_type") or "") == "Bot":
        return True
    for key in ("author", "author_login", "login", "sender", "user"):
        val = entry.get(key)
        login = ""
        if isinstance(val, dict):
            login = str(val.get("login") or "")
        elif isinstance(val, str):
            login = val
        if login.lower().endswith(_BOT_LOGIN_SUFFIX):
            return True
    return False


def _trim_activity_newest_first(
    newest_first: list[dict[str, Any]], cap: int
) -> list[dict[str, Any]]:
    """Trim to ``cap`` entries, evicting the oldest BOT entries first.

    Human entries are only evicted (oldest first) when every retained entry
    is human, so a bot flood cannot evict human activity that thread/review
    state derivation still needs.
    """
    retained = list(newest_first)
    excess = len(retained) - max(1, int(cap))
    if excess <= 0:
        return retained
    idx = len(retained) - 1
    while excess > 0 and idx >= 0:
        if _activity_entry_is_bot(retained[idx]):
            del retained[idx]
            excess -= 1
        idx -= 1
    while excess > 0 and retained:
        retained.pop()  # oldest remaining (all human)
        excess -= 1
    return retained


def record_pr_activity(repo: str, pr_number: int, entry: dict[str, Any], *, dirty: bool = True) -> None:
    if not dm.valid_repo(repo) or pr_number <= 0:
        return
    entry = {"at": _now(), **entry}
    key = dm.activity_key(repo, pr_number)
    cap = dm.ACTIVITY_CAP
    existing: list[dict[str, Any]] | None = None
    try:
        rows = store.rlrange_json(key, 0, cap - 1)
        existing = [r for r in rows if isinstance(r, dict)]
    except Exception:
        existing = None
    if existing is not None and len(existing) >= cap:
        # Full: rebuild under a lock, evicting oldest bots first (see
        # _trim_activity_newest_first) instead of blindly dropping the tail.
        done = False
        try:
            with store.key_lock(f"activity:{key}"):
                try:
                    rows = store.rlrange_json(key, 0, cap - 1)
                    current = [r for r in rows if isinstance(r, dict)]
                except Exception:
                    current = existing
                retained = _trim_activity_newest_first([entry] + current, cap)
                store.rdelete(key)
                for item in reversed(retained):
                    store.rlpush_json_capped(key, item, cap, ex=dm.ACTIVITY_TTL_S)
                done = True
        except Exception:
            done = False
        if not done:
            store.rlpush_json_capped(key, entry, cap, ex=dm.ACTIVITY_TTL_S)
    else:
        store.rlpush_json_capped(key, entry, cap, ex=dm.ACTIVITY_TTL_S)
    if dirty:
        mark_dirty(repo, pr_number)


def pr_activity(repo: str, pr_number: int, limit: int = 50) -> list[dict[str, Any]]:
    rows = store.rlrange_json(dm.activity_key(repo, pr_number), 0, max(0, limit - 1))
    return [r for r in rows if isinstance(r, dict)]


def is_dirty(repo: str, pr_number: int) -> bool:
    return store.rget(dm.dirty_key(repo, pr_number)) is not None


_MAX_PRS_PER_HEAD = 20


def remember_head(repo: str, pr_number: int, sha: str) -> None:
    """Map a head sha to its PR(s). Several open PRs can share one head (the same
    branch proposed into two bases), so the value is a small list, not one PR."""
    if not (sha and dm.valid_repo(repo) and pr_number > 0):
        return
    prs = prs_for_head(repo, sha)
    if pr_number not in prs:
        prs = (prs + [pr_number])[-_MAX_PRS_PER_HEAD:]
    store.rset_json(dm.prhead_key(repo, sha), prs, ex=dm.PRHEAD_TTL_S)


def prs_for_head(repo: str, sha: str) -> list[int]:
    if not sha or not dm.valid_repo(repo):
        return []
    raw = store.rget_json(dm.prhead_key(repo, sha))
    # Older entries hold a single PR number.
    items = raw if isinstance(raw, list) else [raw]
    out: list[int] = []
    for item in items:
        try:
            num = int(item)
        except (TypeError, ValueError):
            continue
        if num > 0 and num not in out:
            out.append(num)
    return out


def mentions_agent(body: str) -> bool:
    """True when a comment addresses the agent (``@pr-agent`` or the App's @slug)."""
    names = {"pr-agent"}
    slug = github_app.app_slug()
    if slug:
        names.update({slug, f"{slug}[bot]"})
    key = "|".join(sorted(names))
    pattern = _MENTION_RE_CACHE.get(key)
    if pattern is None:
        alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
        pattern = re.compile(rf"(?<![\w@])@(?:{alts})(?![\w-])", re.IGNORECASE)
        _MENTION_RE_CACHE[key] = pattern
    return bool(pattern.search(body or ""))


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def note_installation(payload: dict[str, Any], repo: str) -> None:
    """Every App delivery carries ``installation.id``: cache it for the repo.

    Never caches installations that are known to be suspended/deleted or belong
    to a revoked tenant.
    """
    inst = _int(payload, "installation", "id")
    if not (inst and dm.valid_repo(repo)):
        return
    rec = tenancy.get_installation(inst)
    if rec is not None and (rec.status != "active" or tenancy.is_tenant_revoked(rec.tenant_id)):
        return
    github_app.remember_installation(repo, inst)


def _claim_delivery(delivery: str) -> bool:
    key = dm.delivery_key(delivery)
    if key is None:
        return True
    return store.rset(key, "1", ex=dm.DELIVERY_TTL_S, nx=True)


def release_delivery(delivery: str) -> None:
    key = dm.delivery_key(delivery)
    if key is not None:
        store.rdelete(key)


async def route(
    event: str,
    payload: dict[str, Any],
    delivery: str = "",
    *,
    auth_source: str = "",
) -> dict[str, Any]:
    action = payload.get("action") if isinstance(payload.get("action"), str) else ""
    repo = _str(payload, "repository", "full_name")
    ctx = EventContext(
        event=event,
        action=action,
        payload=payload,
        delivery=delivery,
        repo=repo if dm.valid_repo(repo) else "",
        sender_is_bot=_str(payload, "sender", "type") == "Bot",
        auth_source=auth_source,
    )
    base = {"event": event, "action": action}
    if ctx.repo and auth_source in ("app", "unsigned") and event != "repository":
        await asyncio.to_thread(note_installation, payload, ctx.repo)
    handlers = _HANDLERS.get(event)
    if not handlers:
        return {**base, "skipped": "unhandled-event"}
    if ctx.sender_is_bot and event in _BOT_SENSITIVE:
        # External (bot) reviewers are *collected* — their handlers only record
        # PR activity (issue/review comments do not mark dirty, reviews do) —
        # but they must never trigger privileged actions. Claiming the delivery
        # first keeps redeliveries from recording the same activity twice.
        # ``skipped="bot"`` preserves the historical response shape (see
        # test_events.py), ``mentions_agent`` is stripped so main.py never
        # routes a bot mention to chat, and _comment_trigger_target /
        # _handle_chat_mention additionally reject skipped=="bot".
        if not await asyncio.to_thread(_claim_delivery, delivery):
            return {**base, "duplicate": True}
        bot_out: dict[str, Any] = dict(base)
        for handler in handlers:
            try:
                bot_out.update(await handler(ctx) or {})
            except Exception as exc:
                log.exception("event %s/%s bot handler %s failed", event, action, getattr(handler, "__name__", "?"))
                bot_out.setdefault("errors", []).append(type(exc).__name__)
        bot_out["skipped"] = "bot"
        bot_out["bot_collected"] = bool(bot_out.get("recorded"))
        if "mentions_agent" in bot_out:
            bot_out["mentions_agent"] = False
        return bot_out
    if not await asyncio.to_thread(_claim_delivery, delivery):
        return {**base, "duplicate": True}
    out: dict[str, Any] = dict(base)
    for handler in handlers:
        try:
            out.update(await handler(ctx) or {})
        except Exception as exc:  # one broken handler must not 500 the webhook
            log.exception("event %s/%s handler %s failed", event, action, getattr(handler, "__name__", "?"))
            out.setdefault("errors", []).append(type(exc).__name__)
    return out


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _sync_tenant_id(tenant_id: str | None) -> str:
    tid = str(tenant_id or "").strip()
    if not tid or tid in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", tid):
        return ""
    return tid


def sync_installed_repos_to_agents(
    added: list[str] | None = None,
    removed: list[str] | None = None,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """Automatically attach newly installed GitHub App repos to an agent (creating
    a Default reviewer if none exists) and detach uninstalled/removed repos.

    ``tenant_id`` (optional, minimal Phase-0 hardening): when a non-default
    tenant is supplied — only main.py's authenticated auto-configure caller
    can supply one; installation webhooks carry no Clerk tenant mapping —
    repo attachment is scoped to that tenant's reviewers and a created
    default reviewer is stamped with it (under a tenant-specific id so it
    cannot collide with another tenant's default). Candidate repos are
    additionally restricted to repos already in that tenant's agents'
    ``target_repos`` (union) — a tenant with no agents/repos yet gets
    nothing attached, so another org's installed repo can never be pulled
    into this tenant's reviewer. ``None``/``"default"`` preserves the legacy
    cross-agent behaviour. Detach on removal stays global: an uninstalled
    repo is detached everywhere. A full tenancy rewrite (mapping GitHub
    installations to tenants) is deferred.
    """
    scoped_tid = _sync_tenant_id(tenant_id)
    if scoped_tid == "default":
        scoped_tid = ""
    clean_add = [r for r in (added or []) if dm.valid_repo(r)]
    clean_rm = {r.lower() for r in (removed or []) if dm.valid_repo(r)}
    if not clean_add and not clean_rm:
        return {"agent_created": False, "newly_enabled": [], "removed": [], "total_enabled": 0}

    with store.key_lock("agents:autosync"):
        keys = sorted(store.rkeys("agent:*"))
        agents = [cfg for cfg in store.rget_json_many(keys) if isinstance(cfg, dict)] if keys else []
        agent_created = False

        # Detach removed repos across all agents
        detached: list[str] = []
        if clean_rm:
            for ag in agents:
                old_targets = [str(r) for r in (ag.get("target_repos") or []) if isinstance(r, str)]
                next_targets = [r for r in old_targets if r.lower() not in clean_rm]
                if len(next_targets) != len(old_targets):
                    detached.extend(r for r in old_targets if r.lower() in clean_rm)
                    ag["target_repos"] = next_targets
                    kind = str(ag.get("agent_kind") or "code").lower()
                    if not next_targets and kind in ("design", "impeccable"):
                        addon = ag.get(kind)
                        ag[kind] = {**(addon if isinstance(addon, dict) else {}), "enabled": False}
                    aid = str(ag.get("id") or "").strip()
                    if aid:
                        store.rset_json(f"agent:{aid}", ag)

        # New repositories get a code reviewer. Visual capture is configured per add-on.
        reviewers = [
            ag
            for ag in agents
            if str(ag.get("agent_kind") or "code").lower() not in ("design", "impeccable")
            and (not scoped_tid or str(ag.get("tenant_id") or "default") == scoped_tid)
        ]
        # Tenant scope: only repos this tenant already targets (union over
        # ALL of the tenant's agents) are eligible candidates. With no
        # tenant agents/repos yet this empties the candidate set, so sync
        # attaches nothing rather than claiming arbitrary installations.
        if scoped_tid:
            tenant_existing = {
                str(r).lower()
                for ag in agents
                if str(ag.get("tenant_id") or "default") == scoped_tid
                for r in (ag.get("target_repos") or [])
                if isinstance(r, str)
            }
            clean_add = [r for r in clean_add if r.lower() in tenant_existing]

        newly_enabled: list[str] = []
        covered = {
            str(r).lower()
            for ag in reviewers
            for r in (ag.get("target_repos") or [])
            if isinstance(r, str)
        }
        missing = [r for r in clean_add if r.lower() not in covered]
        if missing:
            if not reviewers:
                default_id = "default-reviewer"
                if scoped_tid:
                    # Hash suffix: sanitized tenant ids collide ("org_a" vs
                    # ".org_a"); sha256[:12] cannot.
                    suffix = hashlib.sha256(scoped_tid.encode("utf-8")).hexdigest()[:12]
                    default_id = f"default-reviewer-{suffix}"
                default_agent: dict[str, Any] = {
                    "id": default_id,
                    "enabled": True,
                    "tenant_id": scoped_tid or "default",
                    "name": "Default reviewer",
                    "system_prompt": "",
                    "target_repos": list(dict.fromkeys(missing)),
                    "trigger": "on_commit",
                    "trigger_label": None,
                    "runtime_mode": "review_only",
                    "profile": "chill",
                    "memory_enabled": True,
                    "merge_gate": "advisory",
                    "score_threshold": 85,
                    "path_instructions": [],
                    "tools": ["security"],
                    "chat_enabled": True,
                    "autofix": "suggest",
                }
                if store.rset_json(f"agent:{default_id}", default_agent, nx=True):
                    agents.append(default_agent)
                    reviewers.append(default_agent)
                    agent_created = True
                    newly_enabled = list(default_agent["target_repos"])
                else:
                    log.warning("Default code reviewer creation skipped: agent:%s already exists.", default_id)
            else:
                target = reviewers[0]
                old_targets = [str(r) for r in (target.get("target_repos") or []) if isinstance(r, str)]
                seen_low = {r.lower() for r in old_targets}
                for repo_name in missing:
                    if repo_name.lower() not in seen_low:
                        old_targets.append(repo_name)
                        seen_low.add(repo_name.lower())
                        newly_enabled.append(repo_name)
                target["target_repos"] = old_targets
                aid = str(target.get("id") or "default-reviewer").strip()
                target["id"] = aid
                store.rset_json(f"agent:{aid}", target)

        total_covered = {
            str(r).lower()
            for ag in agents
            for r in (ag.get("target_repos") or [])
            if isinstance(r, str)
        }
        return {
            "agent_created": agent_created,
            "agent_name": str(reviewers[0].get("name") or "Default reviewer") if reviewers else None,
            "newly_enabled": newly_enabled,
            "removed": detached,
            "total_enabled": len(total_covered),
        }


def _extract_repo_items(raw_repos: Any) -> tuple[list[str], dict[str, int]]:
    """Extract valid repository ``full_name`` values and immutable numeric GitHub repo IDs."""
    names: list[str] = []
    repo_ids: dict[str, int] = {}
    for item in (raw_repos or []):
        if not isinstance(item, dict):
            continue
        name = _str(item, "full_name")
        if not dm.valid_repo(name):
            continue
        names.append(name)
        rid = _int(item, "id")
        if rid > 0:
            repo_ids[name.lower()] = rid
    return names, repo_ids


@on("installation")
async def _installation(ctx: EventContext) -> dict[str, Any]:
    inst = _int(ctx.payload, "installation", "id")
    inst_obj = ctx.payload.get("installation") if isinstance(ctx.payload.get("installation"), dict) else {}
    account_login = _str(inst_obj, "account", "login")
    account_type = _str(inst_obj, "account", "type")
    permissions = inst_obj.get("permissions") if isinstance(inst_obj.get("permissions"), dict) else None

    names, repo_ids = _extract_repo_items(ctx.payload.get("repositories"))
    existing = await asyncio.to_thread(tenancy.get_installation, inst) if inst > 0 else None
    to_remove: list[str] = []
    evicted = 0

    if ctx.action in ("deleted", "suspend"):
        if inst > 0:
            evicted = github_app.evict_installation_token(inst)
        all_names: list[str] = list(names)
        seen_low = {n.lower() for n in all_names}
        if existing is not None:
            for stored_repo in existing.repositories:
                if stored_repo.lower() not in seen_low and dm.valid_repo(stored_repo):
                    all_names.append(stored_repo)
                    seen_low.add(stored_repo.lower())
        if inst > 0 and existing is not None:
            target_status = "deleted" if ctx.action == "deleted" else "suspended"
            await asyncio.to_thread(tenancy.set_installation_status, inst, target_status)
        for name in all_names:
            await asyncio.to_thread(github_app.forget_installation, name)
            if ctx.action == "deleted":
                to_remove.append(name)
    elif ctx.action == "created":
        # Never trust any unverified tenant_id in the webhook body; only refresh
        # an already-bound installation record under its authoritative tenant_id.
        active_ok = True
        if inst > 0 and existing is not None:
            if await asyncio.to_thread(tenancy.is_tenant_revoked, existing.tenant_id):
                active_ok = False
            else:
                await asyncio.to_thread(
                    tenancy.bind_installation,
                    inst,
                    existing.tenant_id,
                    account_login=account_login or existing.account_login,
                    account_type=account_type or existing.account_type,
                    permissions=permissions,
                    repos=names if names else None,
                    repo_ids=repo_ids or None,
                )
        if active_ok:
            for name in names:
                await asyncio.to_thread(github_app.remember_installation, name, inst)
    elif ctx.action == "unsuspend":
        updated = await asyncio.to_thread(tenancy.set_installation_status, inst, "active") if inst > 0 else None
        if updated is None:
            for name in names:
                await asyncio.to_thread(github_app.remember_installation, name, inst)
        elif updated.status == "active":
            if names or repo_ids:
                updated = await asyncio.to_thread(tenancy.add_installation_repos, inst, names, repo_ids or None) or updated
            remember_set = list(dict.fromkeys([*names, *updated.repositories]))
            for name in remember_set:
                if dm.valid_repo(name):
                    await asyncio.to_thread(github_app.remember_installation, name, inst)
    elif ctx.action == "new_permissions_accepted":
        active_ok = True
        if inst > 0 and existing is not None:
            if permissions is not None:
                await asyncio.to_thread(tenancy.update_installation_permissions, inst, permissions)
            if names or repo_ids:
                await asyncio.to_thread(tenancy.add_installation_repos, inst, names, repo_ids or None)
            active_ok = (
                existing.status == "active"
                and not await asyncio.to_thread(tenancy.is_tenant_revoked, existing.tenant_id)
            )
        if active_ok:
            for name in names:
                await asyncio.to_thread(github_app.remember_installation, name, inst)

    sync_out = (
        await asyncio.to_thread(sync_installed_repos_to_agents, [], to_remove)
        if to_remove
        else {}
    )
    out: dict[str, Any] = {"repos": len(names)}
    if evicted:
        out["tokens_evicted"] = evicted
    if sync_out:
        out["auto_configured"] = sync_out
    return out


@on("installation_repositories")
async def _installation_repositories(ctx: EventContext) -> dict[str, Any]:
    inst = _int(ctx.payload, "installation", "id")
    added, added_ids = _extract_repo_items(ctx.payload.get("repositories_added"))
    removed, removed_ids = _extract_repo_items(ctx.payload.get("repositories_removed"))
    existing = await asyncio.to_thread(tenancy.get_installation, inst) if inst > 0 else None

    if added:
        if inst > 0 and existing is not None:
            await asyncio.to_thread(tenancy.add_installation_repos, inst, added, added_ids or None)
        active_ok = existing is None or (
            existing.status == "active"
            and not await asyncio.to_thread(tenancy.is_tenant_revoked, existing.tenant_id)
        )
        if active_ok:
            for name in added:
                await asyncio.to_thread(github_app.remember_installation, name, inst)
    if removed:
        if inst > 0 and existing is not None:
            await asyncio.to_thread(tenancy.remove_installation_repos, inst, removed, removed_ids or None)
        for name in removed:
            await asyncio.to_thread(github_app.forget_installation, name)
    sync_out = (
        await asyncio.to_thread(sync_installed_repos_to_agents, [], removed)
        if removed
        else {}
    )
    return {"added": len(added), "removed": len(removed), **({"auto_configured": sync_out} if sync_out else {})}


def _old_repo_from_repository_event(payload: dict[str, Any], action: str, new_repo: str, repo_id: int | None) -> str:
    """Derive the prior ``owner/name`` for a ``repository`` rename/transfer webhook."""
    explicit = _str(payload, "changes", "repository", "full_name", "from")
    if dm.valid_repo(explicit):
        return explicit
    if action == "renamed":
        old_short = _str(payload, "changes", "repository", "name", "from")
        if old_short and "/" in new_repo:
            owner = new_repo.split("/", 1)[0]
            candidate = f"{owner}/{old_short}"
            if dm.valid_repo(candidate):
                return candidate
    elif action == "transferred":
        old_owner = (
            _str(payload, "changes", "owner", "from", "organization", "login")
            or _str(payload, "changes", "owner", "from", "user", "login")
        )
        if old_owner and "/" in new_repo:
            short = new_repo.split("/", 1)[1]
            candidate = f"{old_owner}/{short}"
            if dm.valid_repo(candidate):
                return candidate
    if repo_id:
        id_rec = store.rget_json(f"ghrepo-id:{int(repo_id)}")
        if isinstance(id_rec, dict):
            prev = str(id_rec.get("repo") or "")
            if dm.valid_repo(prev):
                return prev
    return ""


def _replace_agent_repo_target(old_repo: str, new_repo: str, *, owner_tenant_id: str | None = None) -> dict[str, Any]:
    """Replace an explicit repo target on a verified same-installation rename for the owning tenant's agents,
    while removing the old name from any other tenant's agents."""
    old_low = old_repo.strip().lower()
    new_clean = new_repo.strip()
    new_low = new_clean.lower()
    if not old_low or not new_clean or old_low == new_low:
        return {}
    scoped_owner = tenancy.sanitize_tenant_id(owner_tenant_id) if owner_tenant_id else ""
    replaced_agents = 0
    removed_agents = 0
    with store.key_lock("agent-auto-config"):
        keys = sorted(store.rkeys("agent:*"))
        recs = store.rget_json_many(keys) if keys else []
        for k, ag in zip(keys, recs):
            if not isinstance(ag, dict):
                continue
            targets = ag.get("target_repos")
            if not isinstance(targets, list) or not targets:
                continue
            if not any(isinstance(r, str) and r.strip().lower() == old_low for r in targets):
                continue
            ag_tid = tenancy.sanitize_tenant_id(str(ag.get("tenant_id") or "default"))
            keep_new = (not scoped_owner) or (ag_tid == scoped_owner)
            new_targets: list[str] = []
            seen: set[str] = set()
            for r in targets:
                if not isinstance(r, str):
                    continue
                rl = r.strip().lower()
                if rl == old_low:
                    if keep_new and new_low not in seen:
                        new_targets.append(new_clean)
                        seen.add(new_low)
                elif rl and rl not in seen:
                    new_targets.append(r)
                    seen.add(rl)
            ag["target_repos"] = new_targets
            store.rset_json(k, ag)
            if keep_new:
                replaced_agents += 1
            else:
                removed_agents += 1
    return {
        "renamed_from": old_repo,
        "renamed_to": new_clean,
        "replaced_agents": replaced_agents,
        "removed_agents": removed_agents,
    }


_REPO_OWNERSHIP_ACTIONS = frozenset({"renamed", "transferred", "deleted"})


@on("repository")
async def _repository(ctx: EventContext) -> dict[str, Any]:
    """Handle repository lifecycle webhooks (rename, transfer, delete, archive, visibility)."""
    if ctx.action in _REPO_OWNERSHIP_ACTIONS and ctx.auth_source == "repo":
        log.warning("events: rejecting repository/%s authenticated only with repo secret", ctx.action)
        return {"skipped": "app-auth-required", "action": ctx.action}
    repo_obj = ctx.payload.get("repository") if isinstance(ctx.payload.get("repository"), dict) else {}
    repo_name = _str(repo_obj, "full_name")
    repo_name = repo_name if dm.valid_repo(repo_name) else ""
    repo_id = _int(repo_obj, "id") or None
    inst_id = _int(ctx.payload, "installation", "id") or None

    if ctx.action == "renamed":
        old_repo = await asyncio.to_thread(_old_repo_from_repository_event, ctx.payload, "renamed", repo_name, repo_id)
        target_inst = inst_id
        if target_inst is None and old_repo:
            prev_map = await asyncio.to_thread(store.rget_json, f"ghrepo-tenant:{old_repo.lower()}")
            if isinstance(prev_map, dict) and prev_map.get("installation_id"):
                target_inst = prev_map.get("installation_id")
        if target_inst is None and repo_id:
            prev_id = await asyncio.to_thread(store.rget_json, f"ghrepo-id:{repo_id}")
            if isinstance(prev_id, dict) and prev_id.get("installation_id"):
                target_inst = prev_id.get("installation_id")

        transfer = await asyncio.to_thread(
            tenancy.handle_repo_transfer,
            old_repo,
            repo_name,
            repo_id=repo_id,
            new_installation_id=target_inst,
        )
        if old_repo:
            await asyncio.to_thread(github_app.forget_installation, old_repo)
        if transfer.get("rebound") and transfer.get("new_installation_id") and repo_name:
            await asyncio.to_thread(github_app.remember_installation, repo_name, transfer["new_installation_id"])
        elif repo_name:
            await asyncio.to_thread(github_app.forget_installation, repo_name)
        same_inst_rebind = bool(
            transfer.get("rebound")
            and repo_name
            and transfer.get("new_installation_id") is not None
            and transfer.get("old_installation_id") == transfer.get("new_installation_id")
            and transfer.get("new_tenant_id")
            and (
                not transfer.get("old_tenant_id")
                or transfer.get("old_tenant_id") == transfer.get("new_tenant_id")
            )
        )
        if old_repo and old_repo.lower() != repo_name.lower():
            if same_inst_rebind:
                sync_out = await asyncio.to_thread(
                    _replace_agent_repo_target,
                    old_repo,
                    repo_name,
                    owner_tenant_id=str(transfer.get("new_tenant_id") or ""),
                )
            else:
                sync_out = await asyncio.to_thread(sync_installed_repos_to_agents, [], [old_repo])
        else:
            sync_out = {}
        out: dict[str, Any] = {"old_repo": old_repo, "new_repo": repo_name, "transfer": transfer}
        if sync_out:
            out["auto_configured"] = sync_out
        return out

    if ctx.action == "transferred":
        old_repo = await asyncio.to_thread(
            _old_repo_from_repository_event, ctx.payload, "transferred", repo_name, repo_id
        )
        prev_inst_id: int | None = None
        if old_repo:
            prev_map = await asyncio.to_thread(store.rget_json, f"ghrepo-tenant:{old_repo.lower()}")
            if isinstance(prev_map, dict) and prev_map.get("installation_id"):
                try:
                    prev_inst_id = int(prev_map["installation_id"])
                except (TypeError, ValueError):
                    prev_inst_id = None
        if prev_inst_id is None and repo_id:
            prev_id = await asyncio.to_thread(store.rget_json, f"ghrepo-id:{repo_id}")
            if isinstance(prev_id, dict) and prev_id.get("installation_id"):
                try:
                    prev_inst_id = int(prev_id["installation_id"])
                except (TypeError, ValueError):
                    prev_inst_id = None

        # Cross-owner transfer: never let the old owner's installation carry over
        # onto the new owner's repository.
        old_owner = old_repo.split("/", 1)[0].lower() if "/" in old_repo else ""
        new_owner = repo_name.split("/", 1)[0].lower() if "/" in repo_name else ""
        target_inst: int | None = inst_id
        if target_inst is not None and prev_inst_id is not None and target_inst == prev_inst_id:
            if old_owner and new_owner and old_owner != new_owner:
                target_inst = None
        if target_inst is not None and new_owner:
            cand = await asyncio.to_thread(tenancy.get_installation, target_inst)
            if cand is not None and cand.account_login and cand.account_login.lower() != new_owner:
                target_inst = None

        transfer = await asyncio.to_thread(
            tenancy.handle_repo_transfer,
            old_repo,
            repo_name,
            repo_id=repo_id,
            new_installation_id=target_inst,
        )
        if old_repo:
            await asyncio.to_thread(github_app.forget_installation, old_repo)
        if transfer.get("rebound") and transfer.get("new_installation_id") and repo_name:
            await asyncio.to_thread(github_app.remember_installation, repo_name, transfer["new_installation_id"])
        else:
            if repo_name:
                await asyncio.to_thread(github_app.forget_installation, repo_name)
            if prev_inst_id is not None:
                github_app.evict_installation_token(prev_inst_id)

        detach = [r for r in (old_repo, None if transfer.get("rebound") else repo_name) if r]
        sync_out = await asyncio.to_thread(sync_installed_repos_to_agents, [], detach) if detach else {}
        out = {"old_repo": old_repo, "new_repo": repo_name, "transfer": transfer}
        if sync_out:
            out["auto_configured"] = sync_out
        return out

    if ctx.action == "deleted":
        if repo_name:
            await asyncio.to_thread(github_app.forget_installation, repo_name)
        owner_inst = inst_id
        if owner_inst is None and repo_name:
            prev_map = await asyncio.to_thread(store.rget_json, f"ghrepo-tenant:{repo_name.lower()}")
            if isinstance(prev_map, dict) and prev_map.get("installation_id"):
                owner_inst = prev_map.get("installation_id")
        if owner_inst is None and repo_id:
            prev_id = await asyncio.to_thread(store.rget_json, f"ghrepo-id:{repo_id}")
            if isinstance(prev_id, dict) and prev_id.get("installation_id"):
                owner_inst = prev_id.get("installation_id")
        if owner_inst is not None and repo_name:
            await asyncio.to_thread(
                tenancy.remove_installation_repos,
                owner_inst,
                [repo_name],
                {repo_name.lower(): repo_id} if repo_id else None,
            )
        elif repo_name:
            await asyncio.to_thread(
                tenancy.handle_repo_transfer,
                repo_name,
                "",
                repo_id=repo_id,
                new_installation_id=None,
            )
        sync_out = (
            await asyncio.to_thread(sync_installed_repos_to_agents, [], [repo_name])
            if repo_name
            else {}
        )
        out = {"repo": repo_name, "removed": bool(repo_name)}
        if sync_out:
            out["auto_configured"] = sync_out
        return out

    if ctx.action == "archived":
        if repo_name:
            await asyncio.to_thread(store.rdelete, dm.repo_config_key(repo_name))
        return {"repo": repo_name, "archived": True}

    if ctx.action in ("privatized", "publicized"):
        if repo_name:
            await asyncio.to_thread(store.rdelete, dm.repo_config_key(repo_name))
        return {"repo": repo_name, "private": ctx.action == "privatized"}

    return {"repo": repo_name, "skipped": "unhandled-action"}


@on("pull_request")
async def _pull_request(ctx: EventContext) -> dict[str, Any]:
    pr = ctx.payload.get("pull_request") if isinstance(ctx.payload.get("pull_request"), dict) else {}
    number = _int(pr, "number")
    if not ctx.repo or number <= 0:
        return {"recorded": 0}
    sha = _str(pr, "head", "sha")
    entry: dict[str, Any] = {"kind": "pull_request", "action": ctx.action, "sha": sha}
    if ctx.action == "closed":
        entry["merged"] = bool(pr.get("merged"))
        entry["merge_sha"] = _str(pr, "merge_commit_sha")
    if ctx.action in ("labeled", "unlabeled"):
        entry["label"] = _str(ctx.payload, "label", "name")
    await asyncio.to_thread(remember_head, ctx.repo, number, sha)
    # A closed PR needs no readiness recompute; everything else may change it.
    await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry, dirty=ctx.action != "closed")
    if ctx.action == "closed":
        await asyncio.to_thread(store.rdelete, dm.dirty_key(ctx.repo, number))
        sibling_prs: list[int] = []
        if sha:
            sha_low = sha.strip().lower()
            for sib_pr in await asyncio.to_thread(prs_for_head, ctx.repo, sha):
                if sib_pr == number:
                    continue
                sib_inbox = await asyncio.to_thread(store.rget_json, f"prinbox:{ctx.repo.lower()}:{sib_pr}")
                if isinstance(sib_inbox, dict):
                    sib_state = str(sib_inbox.get("state") or "open").strip().lower()
                    if sib_state in ("closed", "merged"):
                        continue
                    sib_sha = str(sib_inbox.get("head_sha") or "").strip().lower()
                    if sib_sha and sib_sha != sha_low:
                        continue
                await asyncio.to_thread(mark_dirty, ctx.repo, sib_pr)
                sibling_prs.append(sib_pr)
        out_closed: dict[str, Any] = {"recorded": 1, "prs": [number]}
        if sibling_prs:
            out_closed["sibling_prs"] = sibling_prs
        return out_closed
    return {"recorded": 1, "prs": [number]}


@on("issue_comment")
async def _issue_comment(ctx: EventContext) -> dict[str, Any]:
    issue = ctx.payload.get("issue") if isinstance(ctx.payload.get("issue"), dict) else {}
    # Present (as an object) only for comments on pull requests; match the edge
    # worker, which treats any object as a PR even when it is empty.
    if not isinstance(issue.get("pull_request"), dict):
        return {"skipped": "not-a-pull-request"}
    number = _int(issue, "number")
    if not ctx.repo or number <= 0:
        return {"recorded": 0}
    comment = ctx.payload.get("comment") if isinstance(ctx.payload.get("comment"), dict) else {}
    body = _str(comment, "body")
    entry = {
        "kind": "comment",
        "action": ctx.action,
        "comment_id": _int(comment, "id"),
        "author": _str(comment, "user", "login"),
        "author_type": _str(comment, "user", "type"),
        "is_bot": _author_is_bot(comment.get("user")),
        "association": _str(comment, "author_association"),
        "mentions_agent": mentions_agent(body),
    }
    await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry, dirty=False)
    return {"recorded": 1, "prs": [number], "mentions_agent": entry["mentions_agent"]}


@on("pull_request_review")
async def _pull_request_review(ctx: EventContext) -> dict[str, Any]:
    pr = ctx.payload.get("pull_request") if isinstance(ctx.payload.get("pull_request"), dict) else {}
    review = ctx.payload.get("review") if isinstance(ctx.payload.get("review"), dict) else {}
    number = _int(pr, "number")
    if not ctx.repo or number <= 0:
        return {"recorded": 0}
    entry = {
        "kind": "review",
        "action": ctx.action,
        "review_id": _int(review, "id"),
        "state": _str(review, "state").lower(),
        "author": _str(review, "user", "login"),
        "author_type": _str(review, "user", "type"),
        "is_bot": _author_is_bot(review.get("user")),
        "association": _str(review, "author_association"),
        "commit_id": _str(review, "commit_id"),
    }
    await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry)
    return {"recorded": 1, "prs": [number]}


@on("pull_request_review_comment")
async def _pull_request_review_comment(ctx: EventContext) -> dict[str, Any]:
    pr = ctx.payload.get("pull_request") if isinstance(ctx.payload.get("pull_request"), dict) else {}
    comment = ctx.payload.get("comment") if isinstance(ctx.payload.get("comment"), dict) else {}
    number = _int(pr, "number")
    if not ctx.repo or number <= 0:
        return {"recorded": 0}
    entry = {
        "kind": "review_comment",
        "action": ctx.action,
        "comment_id": _int(comment, "id"),
        "in_reply_to": _int(comment, "in_reply_to_id") or None,
        "path": _str(comment, "path"),
        "author": _str(comment, "user", "login"),
        "author_type": _str(comment, "user", "type"),
        "is_bot": _author_is_bot(comment.get("user")),
        "association": _str(comment, "author_association"),
        "commit_id": _str(comment, "commit_id"),
        "mentions_agent": mentions_agent(_str(comment, "body")),
    }
    await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry, dirty=False)
    return {"recorded": 1, "prs": [number], "mentions_agent": entry["mentions_agent"]}


_WRITE_PERMISSIONS = frozenset({"admin", "maintain", "write"})
_GITHUB_API = "https://api.github.com"
# Cache permission briefly for thread resolution. Branch writes bypass the
# cache. A denial expires sooner, and lookup failures are never cached.
_PERM_ALLOW_TTL_S = 300
_PERM_DENY_TTL_S = 60


def _perm_cache_key(repo: str, actor: str) -> str:
    return f"ghperm:{repo.lower()}:{actor.lower()}"


async def _actor_has_write_permission(repo: str, actor: str, *, fresh: bool = False) -> bool:
    """Verify ``actor`` holds write/maintain/admin permission on ``repo`` via GitHub API.

    Fails closed when no GitHub token is configured, the actor is empty/bot,
    or the permission lookup fails.
    """
    clean_actor = str(actor or "").strip()
    if not clean_actor or clean_actor.lower().endswith(_BOT_LOGIN_SUFFIX) or not dm.valid_repo(repo):
        return False
    try:
        token, _ = await github_app.token_for_repo(repo)
    except Exception:
        return False
    if not token:
        return False
    cache_key = _perm_cache_key(repo, clean_actor)
    if not fresh:
        try:
            cached = await store.arget(cache_key)
        except Exception:
            cached = None
        if cached in ("1", "0"):
            return cached == "1"
    try:
        url = f"{_GITHUB_API}/repos/{repo}/collaborators/{urllib.parse.quote(clean_actor, safe='')}/permission"
        async with gh_http.client(timeout=10.0) as client:
            resp = await client.get(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        if resp.status_code != 200:
            return False
        data = resp.json()
        perm = str(data.get("permission") or "").strip().lower() if isinstance(data, dict) else ""
        allowed = perm in _WRITE_PERMISSIONS
        try:
            await store.arset(
                cache_key, "1" if allowed else "0", ex=_PERM_ALLOW_TTL_S if allowed else _PERM_DENY_TTL_S
            )
        except Exception as exc:
            log.debug("events: could not cache permission for %s on %s (%s)", clean_actor, repo, type(exc).__name__)
        return allowed
    except Exception as exc:
        log.warning("events: collaborator permission check failed for %s on %s (%s)", clean_actor, repo, type(exc).__name__)
        return False


def _thread_event_version_key(repo: str, pr_number: int, comment_id: int) -> str:
    return f"threadver:{repo.lower()}:{int(pr_number)}:{int(comment_id)}"


def _thread_state_lock_key(repo: str, pr_number: int, comment_id: int) -> str:
    return f"threadlock:{repo.lower()}:{int(pr_number)}:{int(comment_id)}"


def _sync_thread_finding_state(
    repo: str,
    pr_number: int,
    comment_id: int,
    action: str,
    actor: str,
    *,
    event_version: int | None = None,
) -> dict[str, Any] | None:
    """Keep stored finding lifecycle in sync when a PR review thread is resolved/unresolved.

    Only transitions ``open -> resolved`` on resolve and ``resolved -> open`` on
    unresolve using an atomic expected-state check so ``outdated`` and
    ``dismissed`` findings stay out of the active lifecycle. Rejects stale
    updates when ``event_version`` has been superseded by a newer thread event.
    """
    if comment_id <= 0 or action not in ("resolved", "unresolved"):
        return None
    try:
        try:
            from review import find_finding_by_comment_id, set_finding_state
        except ImportError:  # pragma: no cover
            from backend.review import find_finding_by_comment_id, set_finding_state  # type: ignore[no-redef]
        with store.key_lock(_thread_state_lock_key(repo, pr_number, comment_id)):
            if event_version is not None:
                latest_raw = store.rget(_thread_event_version_key(repo, pr_number, comment_id))
                if latest_raw is not None:
                    try:
                        if int(latest_raw) > int(event_version):
                            log.debug(
                                "events: ignoring stale thread %s (v%d < v%s) for %s#%d comment %d",
                                action,
                                event_version,
                                latest_raw,
                                repo,
                                pr_number,
                                comment_id,
                            )
                            return None
                    except (TypeError, ValueError):
                        pass
            found = find_finding_by_comment_id(repo, pr_number, comment_id)
            if not isinstance(found, dict):
                return None
            fp = str(found.get("fingerprint") or "").strip()
            if not fp:
                return None
            if action == "resolved":
                updated = set_finding_state(
                    repo, pr_number, fp, "resolved", by=actor or None, expected_states=("open",)
                )
                return {"fingerprint": fp, "state": "resolved"} if updated else None
            if action == "unresolved":
                updated = set_finding_state(
                    repo, pr_number, fp, "open", by=actor or None, expected_states=("resolved",)
                )
                return {"fingerprint": fp, "state": "open"} if updated else None
    except Exception as exc:
        log.warning("events: thread finding sync failed for %s#%d (%s)", repo, pr_number, type(exc).__name__)
    return None


@on("pull_request_review_thread")
async def _pull_request_review_thread(ctx: EventContext) -> dict[str, Any]:
    pr = ctx.payload.get("pull_request") if isinstance(ctx.payload.get("pull_request"), dict) else {}
    thread = ctx.payload.get("thread") if isinstance(ctx.payload.get("thread"), dict) else {}
    number = _int(pr, "number")
    if not ctx.repo or number <= 0:
        return {"recorded": 0}
    comments = thread.get("comments") if isinstance(thread.get("comments"), list) else []
    first = comments[0] if comments and isinstance(comments[0], dict) else {}
    first_comment_id = _int(first, "id")
    actor = _str(ctx.payload, "sender", "login")
    entry = {
        "kind": "thread",
        "action": ctx.action,  # resolved | unresolved
        "thread_node_id": _str(thread, "node_id"),
        "path": _str(first, "path"),
        "first_comment_id": first_comment_id,
        "by": actor,
        "author": actor,
        "author_type": "Bot" if ctx.sender_is_bot else _str(ctx.payload, "sender", "type"),
        "is_bot": bool(ctx.sender_is_bot),
    }
    # Record a monotonic event version BEFORE any async GitHub permission lookup
    # so an older `resolved` event cannot override a later `unresolved` event.
    event_version: int | None = None
    if first_comment_id > 0 and ctx.action in ("resolved", "unresolved") and not ctx.sender_is_bot:
        event_version = await asyncio.to_thread(
            store.rincr,
            _thread_event_version_key(ctx.repo, number, first_comment_id),
            1,
            ex=dm.FINDING_TTL_S,
        )
    # Record activity first without marking dirty yet so a concurrent dirty sweep
    # cannot read pre-update finding state and clear the only dirty marker.
    await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry, dirty=False)
    finding_updated: dict[str, Any] | None = None
    if ctx.action == "resolved":
        if not ctx.sender_is_bot and await _actor_has_write_permission(ctx.repo, actor):
            finding_updated = await asyncio.to_thread(
                _sync_thread_finding_state,
                ctx.repo,
                number,
                first_comment_id,
                ctx.action,
                actor,
                event_version=event_version,
            )
    elif ctx.action == "unresolved" and not ctx.sender_is_bot:
        # Mirror the resolved path: a bot must not reopen a resolved finding
        # (activity above is still recorded). Non-bot unresolved keeps its
        # existing behaviour (no write-permission gate), as before.
        finding_updated = await asyncio.to_thread(
            _sync_thread_finding_state,
            ctx.repo,
            number,
            first_comment_id,
            ctx.action,
            actor,
            event_version=event_version,
        )
    # Mark dirty AFTER the finding update completes so subsequent recomputes observe it.
    await asyncio.to_thread(mark_dirty, ctx.repo, number)
    out: dict[str, Any] = {"recorded": 1, "prs": [number]}
    if finding_updated:
        out["finding_updated"] = finding_updated
    return out


def _check_prs(obj: dict[str, Any]) -> list[int]:
    prs = obj.get("pull_requests") if isinstance(obj.get("pull_requests"), list) else []
    return sorted({_int(p, "number") for p in prs if isinstance(p, dict)} - {0})


def _is_own_check(obj: dict[str, Any]) -> bool:
    """Our own merge-readiness check must not mark the PR dirty again (loop).

    When our GitHub App identity (slug or id) is known, require the check's
    publishing app to match so an external app reusing OWN_CHECK_RUN_NAME is
    never dropped.
    """
    slug = github_app.app_slug()
    app_id = (os.getenv("GITHUB_APP_ID") or "").strip()
    run_slug = _str(obj, "app", "slug")
    run_app_id = _int(obj, "app", "id")
    if slug:
        if run_slug:
            return run_slug == slug
        return _str(obj, "name") == OWN_CHECK_RUN_NAME
    if app_id.isdigit() and run_app_id > 0:
        return str(run_app_id) == app_id
    return _str(obj, "name") == OWN_CHECK_RUN_NAME


@on("check_suite")
async def _check_suite(ctx: EventContext) -> dict[str, Any]:
    suite = ctx.payload.get("check_suite") if isinstance(ctx.payload.get("check_suite"), dict) else {}
    if ctx.action != "completed" or not ctx.repo or _is_own_check(suite):
        return {"recorded": 0}
    prs = _check_prs(suite)
    entry = {
        "kind": "check_suite",
        "app": _str(suite, "app", "slug"),
        "conclusion": _str(suite, "conclusion"),
        "sha": _str(suite, "head_sha"),
    }
    for number in prs:
        await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry)
    return {"recorded": len(prs), "prs": prs}


@on("check_run")
async def _check_run(ctx: EventContext) -> dict[str, Any]:
    run = ctx.payload.get("check_run") if isinstance(ctx.payload.get("check_run"), dict) else {}
    if ctx.action != "completed" or not ctx.repo or _is_own_check(run):
        return {"recorded": 0}
    prs = _check_prs(run)
    entry = {
        "kind": "check_run",
        "name": _str(run, "name"),
        "app": _str(run, "app", "slug"),
        "conclusion": _str(run, "conclusion"),
        "sha": _str(run, "head_sha"),
        "url": _str(run, "html_url"),
    }
    for number in prs:
        await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry)
    return {"recorded": len(prs), "prs": prs}


@on("status")
async def _status(ctx: EventContext) -> dict[str, Any]:
    context = _str(ctx.payload, "context")
    if context == OWN_STATUS_CONTEXT:
        return {"recorded": 0, "skipped": "own-status"}
    sha = _str(ctx.payload, "sha")
    if not ctx.repo or not sha:
        return {"recorded": 0}
    prs = await asyncio.to_thread(prs_for_head, ctx.repo, sha)
    if not prs:
        return {"recorded": 0, "skipped": "unknown-head"}
    entry = {
        "kind": "status",
        "context": context,
        "state": _str(ctx.payload, "state"),
        "sha": sha,
        "url": _str(ctx.payload, "target_url"),
    }
    for number in prs:
        await asyncio.to_thread(record_pr_activity, ctx.repo, number, entry)
    return {"recorded": len(prs), "prs": prs}


@on("push")
async def _push(ctx: EventContext) -> dict[str, Any]:
    if not ctx.repo:
        return {"recorded": 0}
    ref = _str(ctx.payload, "ref")
    default = _str(ctx.payload, "repository", "default_branch")
    if not default or ref != f"refs/heads/{default}":
        return {"skipped": "not-default-branch"}
    touched: set[str] = set()
    for commit in ctx.payload.get("commits") or []:
        if isinstance(commit, dict):
            for bucket in ("added", "modified", "removed"):
                touched.update(p for p in (commit.get(bucket) or []) if isinstance(p, str))
    invalidated = bool(touched & set(CONFIG_FILES))
    if invalidated:
        # Config is read from the base branch only; drop the cache so the next
        # review picks up the new rules.
        await asyncio.to_thread(
            store.rdelete,
            dm.repo_config_key(ctx.repo),
            dm.repo_config_absent_key(ctx.repo, default),
            dm.repo_config_probe_key(ctx.repo, default),
        )
    return {"config_invalidated": invalidated}
