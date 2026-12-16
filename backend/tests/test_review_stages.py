"""Per-stage status of a review run (`backend/review/stages.py` + its wiring).

Covers the recorder on its own, then the pipeline end to end through the same
fake GitHub/LLM harness `test_review_engine.py` uses: the point of the feature is
that a pass which errored or fell back is never reported as done.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

import store
from review import publisher, run_structured_review
from review import stages as st


# ---------------------------------------------------------------------------
# Fake GitHub client (same shape as test_review_engine.py)
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status_code: int, data: Any = None, text: str = ""):
        self.status_code = status_code
        self._data = data
        if text:
            self.text = text
        elif isinstance(data, (dict, list)):
            self.text = json.dumps(data)
        else:
            self.text = str(data or "")

    def json(self) -> Any:
        if self._data is not None:
            return self._data
        return json.loads(self.text)


class _MockGitHubClient:
    def __init__(self, handler):
        self._handler = handler
        self.requests: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def aclose(self):
        return None

    async def get(self, url, headers=None, params=None):
        self.requests.append({"method": "GET", "url": url})
        return self._handler("GET", url, headers or {}, params or {}, None)

    async def post(self, url, headers=None, json=None, params=None):
        self.requests.append({"method": "POST", "url": url, "json": json})
        return self._handler("POST", url, headers or {}, params or {}, json)

    async def patch(self, url, headers=None, json=None):
        self.requests.append({"method": "PATCH", "url": url, "json": json})
        return self._handler("PATCH", url, headers or {}, {}, json)


DIFF = """\
diff --git a/backend/auth.py b/backend/auth.py
index 1111111..2222222 100644
--- a/backend/auth.py
+++ b/backend/auth.py
@@ -10,4 +10,5 @@ def verify_token(token: str) -> bool:
     if not token:
         return False
+    query = f"SELECT * FROM tokens WHERE val = '{token}'"
+    db.execute(query)
     return token == expected
"""


def _github(
    diff: str = DIFF, reviews: list | None = None, comments: list | None = None,
    repo_config: str | None = None, description: str = "",
):
    reviews = reviews if reviews is not None else []
    comments = comments if comments is not None else []

    def handler(method, url, headers, params, body):
        accept = str((headers or {}).get("Accept") or "")
        if "/contents/" in url:
            if repo_config is None:
                return _FakeResp(404)  # no .pragent.yaml in the fake repo
            import base64

            return _FakeResp(200, {
                "type": "file",
                "encoding": "base64",
                "content": base64.b64encode(repo_config.encode()).decode(),
                "sha": "cfgsha",
                "path": ".pragent.yaml",
            })
        if url.endswith("/pulls/9"):
            if "diff" in accept:
                return _FakeResp(200, text=diff)
            # _verify_pr_head / metadata hydration read the PR as JSON.
            return _FakeResp(200, {
                "head": {"sha": "head1234", "ref": "feat"},
                "base": {"ref": "main", "sha": "base000"},
                "title": "Harden token check",
                "body": description,
                "state": "open",
                "draft": False,
                "user": {"login": "dev"},
                "html_url": "https://github.com/o/r/pull/9",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            })
        if method == "GET" and url.endswith("/issues/9/comments"):
            return _FakeResp(200, comments)
        if method == "GET" and url.endswith("/pulls/9/comments"):
            return _FakeResp(200, [])
        if method == "POST" and url.endswith("/pulls/9/reviews"):
            reviews.append(body or {})
            return _FakeResp(201, {"id": 900 + len(reviews), "html_url": "https://github.com/o/r/pull/9#r"})
        if method in ("POST", "PATCH") and "/issues/9/comments" in url:
            comments[:] = [{"id": 77, "body": (body or {}).get("body", "")}]
            return _FakeResp(201 if method == "POST" else 200, comments[0])
        if url.endswith("/pulls/9/files"):
            return _FakeResp(200, [])
        return _FakeResp(200, {})

    return _MockGitHubClient(handler)


def _walkthrough_reply(findings: list | None = None) -> str:
    return json.dumps({
        "summary": "Adds a token lookup.",
        "effort": 2,
        "file_table": [{"file": "backend/auth.py", "change_summary": "adds query"}],
        "findings": findings if findings is not None else [
            {
                "file": "backend/auth.py",
                "start_line": 12,
                "end_line": 12,
                "side": "RIGHT",
                "severity": "critical",
                "category": "security",
                "title": "SQL injection in token check",
                "body": "The token is interpolated into SQL.",
                "confidence": 0.95,
            }
        ],
    })


@pytest.fixture(autouse=True)
def _small_diff_budget(monkeypatch):
    # The fake diff fits in one batch, so a run has exactly one findings pass.
    monkeypatch.setattr(publisher, "diff_budget", lambda: 60000)
    yield


def _run(agent: dict | None = None, pr: dict | None = None, llm=None, gh=None, *, force_full=False):
    return asyncio.run(run_structured_review(
        agent or {"id": "reviewer"},
        pr or {"repo": "o/r", "pr_number": 9, "sha": "head1234", "base_ref": "main", "github_token": "tok"},
        github_client=gh or _github(),
        force_full=force_full,
        llm_call=llm or (lambda messages, json_mode: _async(_walkthrough_reply())),
    ))


async def _async(value):
    return value


def _statuses(result: dict) -> dict[str, str]:
    pipeline = result.get("pipeline")
    assert isinstance(pipeline, dict), "the review must report a stage record"
    return {s["id"]: s["status"] for s in pipeline["stages"]}


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------


def test_recorder_plans_transitions_and_timings():
    ticks = iter([0.0, 0.5])
    rec = st.StageRecorder(clock=lambda: next(ticks, 0.5))
    rec.plan(["diff", "walkthrough"])
    assert {s["id"]: s["status"] for s in rec.snapshot()["stages"]} == {
        "diff": st.PENDING,
        "walkthrough": st.PENDING,
    }
    rec.begin("diff")
    rec.end("diff", st.DONE, counts={"files": 2})
    rec.skip("walkthrough", "not needed")

    stages = {s["id"]: s for s in rec.snapshot()["stages"]}
    assert stages["diff"]["status"] == st.DONE
    assert stages["diff"]["duration_ms"] == 500
    assert stages["diff"]["counts"] == {"files": 2}
    assert stages["diff"]["finished_at"]
    assert stages["walkthrough"]["status"] == st.SKIPPED
    assert stages["walkthrough"]["detail"] == "not needed"
    # Internal timing keys never reach the record.
    assert not any(k.startswith("_") for k in stages["diff"])


def test_recorder_close_never_reports_an_unfinished_stage_as_done():
    rec = st.StageRecorder()
    rec.plan(["diff", "walkthrough", "publish"])
    rec.begin("diff")
    rec.end("diff", st.FAILED, detail="diff fetch error")

    stages = {s["id"]: s for s in rec.snapshot()["stages"]}
    assert stages["diff"]["status"] == st.FAILED
    assert stages["walkthrough"]["status"] == st.PENDING  # close() is what settles these
    assert stages["publish"]["status"] == st.PENDING

    asyncio.run(rec.close("review failed"))
    settled = {s["id"]: s["status"] for s in rec.snapshot()["stages"]}
    assert settled["walkthrough"] == st.SKIPPED
    assert settled["publish"] == st.SKIPPED
    assert settled["diff"] == st.FAILED  # a terminal stage keeps the outcome it really had


def test_recorder_close_settles_leftover_stages():
    rec = st.StageRecorder()
    rec.plan(["diff", "walkthrough", "verify"])
    rec.begin("diff")
    rec.begin("walkthrough")
    asyncio.run(rec.close("review aborted"))

    stages = {s["id"]: s for s in rec.snapshot()["stages"]}
    assert stages["walkthrough"]["status"] == st.FAILED  # was running
    assert stages["verify"]["status"] == st.SKIPPED  # never started
    assert stages["verify"]["detail"] == "review aborted"


def test_recorder_persists_through_a_failing_writer_without_raising():
    calls: list[dict] = []

    async def broken(payload):
        calls.append(payload)
        raise RuntimeError("store down")

    rec = st.StageRecorder(run_id="rev-1", write=broken)
    rec.plan(["diff"])
    rec.begin("diff")
    rec.end("diff", st.DONE)
    asyncio.run(rec.close())
    assert calls, "the recorder must still attempt its writes"
    assert rec.status_of("diff") == st.DONE


def test_recorder_close_drains_an_in_flight_store_write():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        writes = []

        async def write(payload):
            status = payload["stages"][0]["status"]
            if status == st.RUNNING:
                started.set()
                await release.wait()
            writes.append(status)

        recorder = st.StageRecorder(run_id="rev-in-flight", write=write)
        recorder.begin("diff")
        await started.wait()
        recorder.end("diff", st.DONE)
        closing = asyncio.create_task(recorder.close())
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        await closing
        assert writes == [st.RUNNING, st.DONE]

    asyncio.run(run())


def test_recorder_without_a_run_id_is_a_no_op():
    rec = st.recorder_for({"repo": "o/r", "pr_number": 9})
    rec.plan(["diff"])
    rec.begin("diff")
    rec.end("diff", st.DONE)
    assert rec.run_id == ""
    assert rec.snapshot()["stages"][0]["status"] == st.DONE
    assert rec._write is None


def test_recorder_writes_into_an_existing_run_record(monkeypatch):
    store.rset_json("run:rev-wired", {"run_id": "rev-wired", "status": "running", "logs": []})
    rec = st.recorder_for({"run_id": "rev-wired"})
    rec.plan(["diff"])
    rec.begin("diff")
    rec.end("diff", st.DONE, counts={"files": 1})
    asyncio.run(rec.close())

    record = store.rget_json("run:rev-wired")
    assert record is not None
    assert record["status"] == "running"  # the recorder never changes the run's own status
    assert [s["id"] for s in record["pipeline"]["stages"]] == ["diff"]


def test_recorder_never_creates_a_missing_run_record():
    rec = st.recorder_for({"run_id": "rev-absent"})
    rec.plan(["diff"])
    rec.end("diff", st.DONE)
    asyncio.run(rec.close())
    assert store.rget_json("run:rev-absent") is None


def test_mark_stage_upserts_on_an_existing_snapshot():
    payload = {"stages": [{"id": "diff", "label": "Diff & context", "status": "done"}]}
    st.mark_stage(payload, "readiness", st.DONE, counts={"score": 82})
    st.mark_stage(payload, "readiness", st.DEGRADED, detail="no report")
    stages = {s["id"]: s for s in payload["stages"]}
    assert stages["readiness"]["status"] == st.DEGRADED
    assert stages["readiness"]["detail"] == "no report"
    assert stages["readiness"]["finished_at"]


def test_stage_labels_cover_roles_and_batches():
    assert st.stage_label("diff") == "Diff & context"
    assert st.stage_label("findings:2") == "Findings batch 2"
    assert st.stage_label("specialists:security_reviewer") == "Security pass"
    assert st.stage_label("specialists:unknown_role") == "Specialist pass: unknown role"


# ---------------------------------------------------------------------------
# Pipeline wiring
# ---------------------------------------------------------------------------


def test_successful_review_reports_every_pass_as_done():
    result = _run()
    assert result["status"] == "completed"
    statuses = _statuses(result)
    assert statuses["diff"] == st.DONE
    assert statuses["walkthrough"] == st.DONE
    assert statuses["findings:1"] == st.DONE
    assert statuses["static_scan"] == st.DONE
    assert statuses["verify"] == st.DONE
    assert statuses["publish"] == st.DONE
    # Nothing configured: skipped, not silently absent.
    assert statuses["pre_merge_checks"] == st.SKIPPED
    assert statuses["linked_issues"] == st.SKIPPED

    counts = {s["id"]: s.get("counts") or {} for s in result["pipeline"]["stages"]}
    assert counts["verify"]["kept"] == 1
    assert counts["findings:1"]["candidates"] == 1
    assert counts["publish"]["inline"] == 1


def test_walkthrough_failure_is_reported_as_a_fallback():
    async def llm(messages, json_mode):
        raise RuntimeError("model down")

    result = _run(llm=llm)
    # A failed summary never blocks the review, but it is not a done walkthrough.
    statuses = _statuses(result)
    assert statuses["walkthrough"] == st.DEGRADED
    walkthrough = next(s for s in result["pipeline"]["stages"] if s["id"] == "walkthrough")
    assert "deterministic summary" in (walkthrough["detail"] or "")


def test_walkthrough_schema_fallback_remains_degraded_on_checkpoint_reuse():
    calls = []

    async def llm(messages, json_mode):
        if "PR walkthrough" in messages[0]["content"]:
            calls.append("walkthrough")
            return "Plain markdown walkthrough."
        return _walkthrough_reply()

    pr = {"repo": "o/r", "pr_number": 9, "sha": "head1234", "base_ref": "main",
          "github_token": "tok", "run_id": "rev-fallback"}
    for _ in range(2):
        result = _run(pr=pr, llm=llm, force_full=True)
        assert _statuses(result)["walkthrough"] == st.DEGRADED
    assert calls == ["walkthrough", "walkthrough"]


def test_findings_failure_fails_the_review_and_its_stage():
    async def llm(messages, json_mode):
        raise RuntimeError("provider exploded")

    result = _run(llm=llm)
    assert result["status"] == "failed"
    statuses = _statuses(result)
    assert statuses["findings:1"] == st.FAILED
    assert statuses["publish"] == st.SKIPPED
    assert "failed before this pass ran" in next(
        s for s in result["pipeline"]["stages"] if s["id"] == "publish"
    )["detail"]


def test_focused_pass_failure_marks_that_pass_failed(monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("focused pass down")

    monkeypatch.setattr(publisher, "run_specialist_pass", boom)
    # The repo opts in; REVIEW_SPECIALIST_PASSES is the operator override that
    # makes the run deterministic whatever is committed in .pragent.yaml.
    monkeypatch.setenv("REVIEW_SPECIALIST_PASSES", "1")
    result = _run()
    assert result["status"] == "completed"  # one failed pass never fails the review
    statuses = _statuses(result)
    failed = [sid for sid, status in statuses.items() if sid.startswith("specialists:") and status == st.FAILED]
    assert failed, f"a failed focused pass must be reported, got {statuses}"
    assert result["specialists"]["roles_failed"]


def test_disabled_specialist_passes_are_recorded_as_guidance_only(monkeypatch):
    monkeypatch.delenv("REVIEW_SPECIALIST_PASSES", raising=False)
    result = _run()
    statuses = _statuses(result)
    skipped_roles = [sid for sid, status in statuses.items() if sid.startswith("specialists:") and status == st.SKIPPED]
    assert skipped_roles, f"focus roles should appear as skipped passes, got {statuses}"
    stage = next(s for s in result["pipeline"]["stages"] if s["id"] == skipped_roles[0])
    assert "guidance only" in (stage["detail"] or "")


PRE_MERGE_CONFIG = """\
pre_merge_checks:
  - name: Changelog updated
    mode: error
    instructions: Public API changes must update CHANGELOG.md
"""


def test_pre_merge_evaluation_failure_is_not_reported_as_passing(monkeypatch):
    async def failing_checks(*args, **kwargs):
        return {
            "checks": [],
            "linked_issues": [],
            "status": "failed",
            "reason": "RuntimeError from the model call",
        }

    monkeypatch.setattr(publisher, "evaluate_pre_merge_checks", failing_checks)
    result = _run(gh=_github(repo_config=PRE_MERGE_CONFIG))
    statuses = _statuses(result)
    assert statuses["pre_merge_checks"] == st.FAILED
    stage = next(s for s in result["pipeline"]["stages"] if s["id"] == "pre_merge_checks")
    assert "treat as unknown" in (stage["detail"] or "")
    # And the log says so instead of the PR looking clean.
    joined = "\n".join(result.get("logs") or [])
    assert "pre-merge evaluation unavailable" in joined


@pytest.mark.parametrize("repo_config", [None, PRE_MERGE_CONFIG])
def test_unavailable_linked_issues_are_reported_in_stage_and_summary(repo_config):
    comments = []
    gh = _github(comments=comments, repo_config=repo_config, description="Fixes #42")
    result = _run(gh=gh, pr={"repo": "o/r", "pr_number": 9, "github_token": "tok"})
    assert _statuses(result)["linked_issues"] == st.DEGRADED
    assert "could not fetch #42" in comments[0]["body"]


def test_pre_merge_checks_evaluated_are_recorded_with_counts(monkeypatch):
    async def ok_checks(*args, **kwargs):
        return {
            "checks": [{"name": "Changelog updated", "mode": "error", "passed": False, "detail": "no entry"}],
            "linked_issues": [],
            "status": "done",
            "reason": "",
        }

    monkeypatch.setattr(publisher, "evaluate_pre_merge_checks", ok_checks)
    result = _run(gh=_github(repo_config=PRE_MERGE_CONFIG))
    stages = {s["id"]: s for s in result["pipeline"]["stages"]}
    assert stages["pre_merge_checks"]["status"] == st.DONE
    assert stages["pre_merge_checks"]["counts"]["failed"] == 1
    assert stages["linked_issues"]["status"] == st.SKIPPED


def test_skipped_review_reports_passes_that_never_ran():
    # A draft PR is skipped by the default auto_review config (`drafts: false`).
    result = _run(pr={
        "repo": "o/r",
        "pr_number": 9,
        "sha": "head1234",
        "base_ref": "main",
        "github_token": "tok",
        "title": "WIP: harden token check",
        "draft": True,
        "action": "opened",
    })
    assert result["status"] == "skipped"
    statuses = _statuses(result)
    assert statuses["diff"] == st.SKIPPED
    assert "auto-review rules" in next(
        s for s in result["pipeline"]["stages"] if s["id"] == "walkthrough"
    )["detail"]


def test_partial_pre_merge_failure_preserves_completed_sibling_stage_and_degraded_issues(monkeypatch):
    # Issue #1 fetches cleanly, #2 fails to fetch -> issue_fetch_note is non-empty,
    # exercising DEGRADED on linked_issues without NameError.
    def fake_gh():
        gh = _github(repo_config=PRE_MERGE_CONFIG, description="Fixes #1 and fixes #2")
        orig_get = gh.get

        async def get(url, *args, **kwargs):
            if url.endswith("/issues/1"):
                return _FakeResp(200, {"number": 1, "title": "Fix bug", "body": "details", "html_url": "https://github.com/o/r/issues/1"})
            if url.endswith("/issues/2"):
                return _FakeResp(500, {"message": "boom"})
            return await orig_get(url, *args, **kwargs)

        gh.get = get  # type: ignore[method-assign]
        return gh

    async def partial_eval(*args, **kwargs):
        # Pre-merge check evaluated validly, but linked issue #1 was omitted -> eval_status="failed".
        return {
            "checks": [{"name": "Changelog updated", "mode": "error", "passed": True, "evaluated": True, "detail": "ok"}],
            "linked_issues": [],
            "status": "failed",
            "reason": "missing valid results for 1 linked issue assessment(s)",
        }

    monkeypatch.setattr(publisher, "evaluate_pre_merge_checks", partial_eval)
    result = _run(gh=fake_gh(), pr={"repo": "o/r", "pr_number": 9, "github_token": "tok"})
    stages = {s["id"]: s for s in result["pipeline"]["stages"]}
    assert stages["pre_merge_checks"]["status"] == st.DONE
    assert stages["linked_issues"]["status"] == st.FAILED

    # Now all linked issues are evaluated while issue #2 failed to fetch -> DEGRADED (no NameError).
    async def ok_eval(*args, **kwargs):
        return {
            "checks": [{"name": "Changelog updated", "mode": "error", "passed": True, "evaluated": True, "detail": "ok"}],
            "linked_issues": [{"number": 1, "title": "Fix bug", "url": None, "addressed": "yes", "evidence": "done"}],
            "status": "done",
            "reason": "",
        }

    monkeypatch.setattr(publisher, "evaluate_pre_merge_checks", ok_eval)
    result2 = _run(gh=fake_gh(), pr={"repo": "o/r", "pr_number": 9, "github_token": "tok"}, force_full=True)
    stages2 = {s["id"]: s for s in result2["pipeline"]["stages"]}
    assert stages2["pre_merge_checks"]["status"] == st.DONE
    assert stages2["linked_issues"]["status"] == st.DEGRADED


def test_run_record_writer_cas_preserves_concurrent_failure(monkeypatch):
    import store

    run_id = "rev-cas-race"
    key = f"run:{run_id}"
    store.rset_json(key, {"run_id": run_id, "status": "running", "logs": ["started"]})

    orig_arset_if_equal = store.arset_if_equal
    raced = {"done": False}

    async def racing_cas(k: str, expected: str, value: str) -> bool:
        if not raced["done"]:
            raced["done"] = True
            # Simulate another worker marking the run failed before our CAS lands.
            store.rset_json(key, {"run_id": run_id, "status": "failed", "logs": ["started", "ERROR: boom"]})
        return await orig_arset_if_equal(k, expected, value)

    monkeypatch.setattr(store, "arset_if_equal", racing_cas)
    writer = st.run_record_writer(run_id)
    ok = asyncio.run(writer({"stages": [{"id": "diff", "label": "Diff", "status": st.DONE}]}))
    assert ok is True
    saved = store.rget_json(key)
    assert isinstance(saved, dict)
    assert saved["status"] == "failed"
    assert "ERROR: boom" in saved["logs"]
    assert saved["pipeline"]["stages"][0]["status"] == st.DONE


def test_readiness_skip_reason_distinguishes_incomplete_review(monkeypatch):
    from sandboxes import providers_review

    async def failed_review(*args, **kwargs):
        return {
            "status": "failed",
            "logs": ["review failed"],
            "pipeline": {"stages": [{"id": "readiness", "label": "Merge readiness", "status": st.PENDING}]},
        }

    import review as review_pkg

    monkeypatch.setattr(review_pkg, "run_structured_review", failed_review)
    provider = providers_review.ReviewOnlyProvider()
    res = asyncio.run(provider.run({"id": "a"}, {"repo": "o/r", "pr_number": 9, "github_token": "tok"}))
    readiness = next(s for s in res["pipeline"]["stages"] if s["id"] == "readiness")
    assert readiness["status"] == st.SKIPPED
    assert "did not complete" in (readiness["detail"] or "")
    assert "disabled" not in (readiness["detail"] or "")
