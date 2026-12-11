"""Event router: non-review GitHub events are recorded, deduped and never break
the existing pull_request review path."""
import pytest
from fastapi.testclient import TestClient

import datamodel as dm
import events
import main
import store

REPO = "o/r"
SHA = "c" * 40


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(main, "GITHUB_WEBHOOK_SECRET", "")
    return TestClient(main.app)


def send(client, event, payload, delivery=None):
    headers = {"X-GitHub-Event": event}
    if delivery:
        headers["X-GitHub-Delivery"] = delivery
    return client.post("/webhooks/github", json=payload, headers=headers)


def pr_payload(action, number=7, sha=SHA, **extra):
    pr = {"number": number, "title": "t", "head": {"sha": sha, "ref": "feat"}, **extra}
    return {"action": action, "pull_request": pr, "repository": {"full_name": REPO}, "sender": {"type": "User"}}


def test_ping_and_unhandled_events_are_acked(client):
    assert send(client, "ping", {"zen": "x"}).json() == {"pong": True}  # nosec B101
    body = send(client, "star", {"action": "created", "repository": {"full_name": REPO}}).json()
    assert body["skipped"] == "unhandled-event"  # nosec B101


def test_closed_pr_is_recorded_and_clears_the_readiness_marker(client):
    store.rset(dm.dirty_key(REPO, 7), "x")
    body = send(client, "pull_request", pr_payload("closed", merged=True, merge_commit_sha="m" * 40), "d1").json()
    assert body["skipped"] == "closed" and body["recorded"] == 1  # nosec B101
    act = events.pr_activity(REPO, 7)
    assert act[0]["kind"] == "pull_request" and act[0]["merged"] is True  # nosec B101
    assert not events.is_dirty(REPO, 7)  # nosec B101


def test_review_thread_and_check_events_mark_the_pr_dirty(client):
    review = {**pr_payload("submitted"), "review": {"id": 1, "state": "APPROVED", "user": {"login": "amy"}}}
    assert send(client, "pull_request_review", review, "d2").json()["recorded"] == 1  # nosec B101
    thread = {**pr_payload("resolved"), "thread": {"node_id": "T1", "comments": [{"id": 9, "path": "a.py"}]}}
    assert send(client, "pull_request_review_thread", thread, "d3").json()["recorded"] == 1  # nosec B101
    suite = {
        "action": "completed",
        "check_suite": {"conclusion": "failure", "head_sha": SHA, "app": {"slug": "github-actions"},
                        "pull_requests": [{"number": 7}, {"number": 8}]},
        "repository": {"full_name": REPO},
        "sender": {"type": "Bot"},  # CI results come from bots and must still count
    }
    assert send(client, "check_suite", suite, "d4").json()["prs"] == [7, 8]  # nosec B101
    kinds = [a["kind"] for a in events.pr_activity(REPO, 7)]
    assert kinds == ["check_suite", "thread", "review"]  # newest first  # nosec B101
    assert events.pr_activity(REPO, 7)[2]["state"] == "approved"  # nosec B101
    assert events.is_dirty(REPO, 7) and events.is_dirty(REPO, 8)  # nosec B101


def test_own_check_runs_do_not_loop(client, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "my-agent")
    run = {
        "action": "completed",
        "check_run": {"name": "PR Agent · Merge readiness", "app": {"slug": "my-agent"},
                      "pull_requests": [{"number": 7}]},
        "repository": {"full_name": REPO},
    }
    assert send(client, "check_run", run, "d5").json()["recorded"] == 0  # nosec B101
    assert not events.is_dirty(REPO, 7)  # nosec B101


def test_status_events_map_to_the_pr_through_its_head_sha(client):
    send(client, "pull_request", pr_payload("ready_for_review"), "d6")  # records head -> PR
    status = {"sha": SHA, "state": "failure", "context": "ci/lint", "repository": {"full_name": REPO}}
    assert send(client, "status", status, "d7").json()["prs"] == [7]  # nosec B101
    unknown = {**status, "sha": "f" * 40}
    assert send(client, "status", unknown, "d8").json()["skipped"] == "unknown-head"  # nosec B101


def test_comments_detect_mentions_and_skip_bots_and_plain_issues(client, monkeypatch):
    monkeypatch.setenv("GITHUB_APP_SLUG", "helios-review")
    base = {"action": "created", "repository": {"full_name": REPO}, "sender": {"type": "User"}}
    on_pr = {**base, "issue": {"number": 7, "pull_request": {}},
             "comment": {"id": 1, "body": "@helios-review please re-check", "user": {"login": "amy"}}}
    assert send(client, "issue_comment", on_pr, "d9").json()["mentions_agent"] is True  # nosec B101
    plain = {**on_pr, "comment": {"id": 2, "body": "email me@pr-agent.dev", "user": {"login": "amy"}}}
    assert send(client, "issue_comment", plain, "d10").json()["mentions_agent"] is False  # nosec B101
    issue = {**base, "issue": {"number": 3}, "comment": {"id": 3, "body": "@pr-agent hi"}}
    assert send(client, "issue_comment", issue, "d11").json()["skipped"] == "not-a-pull-request"  # nosec B101
    bot = {**on_pr, "sender": {"type": "Bot"}}
    assert send(client, "issue_comment", bot, "d12").json()["skipped"] == "bot"  # nosec B101
    assert not events.is_dirty(REPO, 7)  # comments alone do not change readiness  # nosec B101


def test_redeliveries_are_recorded_once(client):
    review = {**pr_payload("submitted"), "review": {"id": 1, "state": "commented"}}
    send(client, "pull_request_review", review, "same")
    assert send(client, "pull_request_review", review, "same").json()["duplicate"] is True  # nosec B101
    assert len(events.pr_activity(REPO, 7)) == 1  # nosec B101


def test_installation_events_maintain_the_installation_cache(client):
    created = {"action": "created", "installation": {"id": 42},
               "repositories": [{"full_name": "o/a"}, {"full_name": "o/b"}]}
    send(client, "installation", created, "i1")
    assert store.rget("ghinst:o/a") == "42" and store.rget("ghinst:o/b") == "42"  # nosec B101
    change = {"action": "removed", "installation": {"id": 42},
              "repositories_added": [{"full_name": "o/c"}], "repositories_removed": [{"full_name": "o/a"}]}
    send(client, "installation_repositories", change, "i2")
    assert store.rget("ghinst:o/a") is None and store.rget("ghinst:o/c") == "42"  # nosec B101
    # Any App delivery refreshes the cache for its repo.
    review = {**pr_payload("submitted"), "installation": {"id": 77}, "review": {"state": "commented"}}
    send(client, "pull_request_review", review, "i3")
    assert store.rget("ghinst:o/r") == "77"  # nosec B101


def test_default_branch_push_touching_config_drops_the_cache(client):
    store.rset_json(dm.repo_config_key(REPO), {"cached": True})
    push = {"ref": "refs/heads/main", "repository": {"full_name": REPO, "default_branch": "main"},
            "commits": [{"modified": ["src/a.py"]}]}
    assert send(client, "push", push, "p1").json()["config_invalidated"] is False  # nosec B101
    push["commits"].append({"added": [".pragent.yaml"]})
    assert send(client, "push", push, "p2").json()["config_invalidated"] is True  # nosec B101
    assert store.rget(dm.repo_config_key(REPO)) is None  # nosec B101
    other = {**push, "ref": "refs/heads/feat"}
    assert send(client, "push", other, "p3").json()["skipped"] == "not-default-branch"  # nosec B101


def test_a_failing_handler_reports_instead_of_500(client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(events, "record_pr_activity", boom)
    review = {**pr_payload("submitted"), "review": {"state": "commented"}}
    resp = send(client, "pull_request_review", review, "e1")
    assert resp.status_code == 202 and resp.json()["errors"] == ["RuntimeError"]  # nosec B101


def test_activity_endpoint(client):
    review = {**pr_payload("submitted"), "review": {"id": 1, "state": "approved"}}
    send(client, "pull_request_review", review, "a1")
    body = client.get(f"/repos/{REPO}/pulls/7/activity").json()
    assert body["readiness_stale"] is True and body["activity"][0]["kind"] == "review"  # nosec B101
    assert client.get("/repos/o/r/pulls/0/activity").status_code == 400  # nosec B101


def test_activity_log_is_capped():
    for i in range(dm.ACTIVITY_CAP + 5):
        events.record_pr_activity(REPO, 1, {"kind": "x", "i": i})
    rows = events.pr_activity(REPO, 1, limit=500)
    assert len(rows) == dm.ACTIVITY_CAP and rows[0]["i"] == dm.ACTIVITY_CAP + 4  # nosec B101


def test_bot_flood_does_not_evict_human_activity():
    from merge.signals import _threads_from_activity

    events.record_pr_activity(
        REPO, 77,
        {"kind": "review_comment", "action": "created", "comment_id": 101, "in_reply_to": None,
         "author": "alice", "author_type": "User", "is_bot": False},
    )
    for i in range(2 * dm.ACTIVITY_CAP):
        events.record_pr_activity(
            REPO, 77,
            {"kind": "review_comment", "action": "created", "comment_id": 1000 + i, "in_reply_to": None,
             "author": "spam-bot[bot]", "author_type": "Bot", "is_bot": True},
        )
    rows = events.pr_activity(REPO, 77, limit=500)
    assert len(rows) == dm.ACTIVITY_CAP  # nosec B101
    human = [r for r in rows if r.get("comment_id") == 101 and r.get("author") == "alice"]
    assert len(human) == 1  # nosec B101
    unresolved, _resolved = _threads_from_activity(rows)
    assert unresolved == 1  # nosec B101


def test_review_comment_activity_carries_commit_id(client):
    payload = {
        **pr_payload("created", number=7),
        "comment": {
            "id": 501, "body": "nit", "commit_id": SHA, "path": "a.py",
            "user": {"login": "amy", "type": "User"}, "author_association": "MEMBER",
        },
    }
    assert send(client, "pull_request_review_comment", payload, "rc-commit-1").json()["recorded"] == 1  # nosec B101
    entries = [a for a in events.pr_activity(REPO, 7) if a.get("kind") == "review_comment"]
    assert entries and entries[0]["commit_id"] == SHA  # nosec B101


def test_webhooks_signed_with_either_the_repo_or_the_app_secret_are_accepted(monkeypatch):
    import hashlib
    import hmac
    import json as _json

    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "repo-secret")
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "app-secret")
    client = TestClient(main.app)
    raw = _json.dumps({"zen": "x"}).encode()

    def post(secret):
        sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return client.post("/webhooks/github", content=raw,
                           headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": sig,
                                    "Content-Type": "application/json"})

    assert post("repo-secret").status_code == 202  # nosec B101
    assert post("app-secret").status_code == 202  # nosec B101
    assert post("other").status_code == 401  # nosec B101


def test_status_reaches_every_pr_that_shares_the_head_sha(client):
    send(client, "pull_request", pr_payload("ready_for_review", number=7), "s1")
    send(client, "pull_request", pr_payload("ready_for_review", number=9), "s2")
    store.rset(dm.prhead_key(REPO, "e" * 40), "7")  # legacy single-number entry still reads
    status = {"sha": SHA, "state": "success", "context": "ci", "repository": {"full_name": REPO}}
    assert send(client, "status", status, "s3").json()["prs"] == [7, 9]  # nosec B101
    assert events.prs_for_head(REPO, "e" * 40) == [7]  # nosec B101


def test_github_config_test_fails_when_a_configured_app_is_rejected(monkeypatch):
    import asyncio

    async def pat():  # webhook secret set, no PAT: the PAT half reports ok
        return {"provider": "github", "ok": True, "configured": True, "details": "secret only", "token_valid": None}  # nosec B105 - dict key named token_valid, value is None

    async def app_rejected():
        return {"configured": True, "ok": False, "details": "App JWT rejected (HTTP 401)"}

    async def app_ok():
        return {"configured": True, "ok": True, "details": "App 'x' authenticated"}

    monkeypatch.setattr(main, "_test_github_pat", pat)
    monkeypatch.setattr(main, "_test_github_app", app_rejected)
    assert asyncio.run(main._test_github())["ok"] is False  # nosec B101
    monkeypatch.setattr(main, "_test_github_app", app_ok)
    assert asyncio.run(main._test_github())["ok"] is True  # nosec B101


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_comment_partial_runs_fail_before_delivery_release(monkeypatch, cleanup_fails):
    import asyncio
    from fastapi import BackgroundTasks

    monkeypatch.setattr(main, "_comment_trigger_target", lambda *_: (REPO, 7, {}, {}))
    async def keys(*_): return ["agent"]
    async def configs(*_): return [{"id": "agent"}]
    async def meta(*_): return (SHA, "feat", "title")
    async def create(*args):
        args[-2].extend(["first", "second"])
        raise RuntimeError("partial creation")
    calls = []
    def fail(run_id, _):
        calls.append(run_id)
        if cleanup_fails: raise RuntimeError("cleanup unavailable")
    monkeypatch.setattr(main.store, "arkeys", keys)
    monkeypatch.setattr(main.store, "arget_json_many", configs)
    monkeypatch.setattr(main, "_fetch_pr_head_meta", meta)
    monkeypatch.setattr(main, "_create_runs", create)
    monkeypatch.setattr(main, "_fail_run", fail)
    monkeypatch.setattr(events, "release_delivery", lambda delivery: calls.append(delivery))
    with pytest.raises(RuntimeError, match="partial creation"):
        asyncio.run(main._handle_issue_comment_trigger({}, {}, "delivery", BackgroundTasks()))
    assert calls == ["first", "second", "delivery"]  # nosec B101
