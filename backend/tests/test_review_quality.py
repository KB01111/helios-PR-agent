"""Quality and efficiency evaluation of the review agent.

Seeded-defect PRs run through the real orchestrator (diff parsing, budgeting, passes A/B, verifier, publisher,
GitHub payloads). By default the model is a *scripted adversarial model*: it reports every seeded defect and also
the mistakes real models make (hallucinated lines, fenced patches, duplicates, low-confidence guesses, nit floods,
findings on deleted code). That measures what the pipeline guarantees. With REVIEW_EVAL_LIVE=1 and a provider key
the same cases run against the configured real model and the scores are printed (recall is asserted loosely).
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field

import pytest

from review import run_structured_review
from test_review_engine import _FakeResp, _MockGitHubClient

LIVE = os.environ.get("REVIEW_EVAL_LIVE") == "1"


@dataclass
class Case:
    name: str
    files: dict[str, list[tuple[str, str | None]]]  # path -> [(line, defect title | None)]
    profile: str = "chill"
    tools: list[str] = field(default_factory=list)
    body: str = ""


def _diff(files: dict[str, list[tuple[str, str | None]]]) -> str:
    out = []
    for path, lines in files.items():
        out.append(f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(lines)} @@\n")
        out.extend(f"+{text}\n" for text, _ in lines)
    return "".join(out)


def _truth(case: Case) -> list[tuple[str, int, str]]:
    return [(p, i + 1, title) for p, lines in case.files.items() for i, (_, title) in enumerate(lines) if title]


CASES = [
    Case("off_by_one", {"src/pager.py": [
        ("def page_items(items, page, size):", None),
        ("    start = page * size", None),
        ("    end = start + size + 1", "off-by-one slices an extra item"),
        ("    return items[start:end]", None)]}),
    Case("sql_injection", {"api/users.py": [
        ("def find_user(db, name):", None),
        ("    q = f\"SELECT * FROM users WHERE name = '{name}'\"", "SQL injection via string formatting"),
        ("    return db.execute(q).fetchall()", None)]}),
    Case("missing_await", {"web/save.ts": [
        ("export async function save(doc: Doc) {", None),
        ("  validate(doc);", None),
        ("  db.write(doc.id, doc);", "missing await: errors are swallowed and callers see success"),
        ("  return { ok: true };", None),
        ("}", None)]}),
    Case("clean_refactor", {"src/util.py": [
        ("def total(prices):", None), ("    return sum(prices)", None),
        ("", None), ("def average(prices):", None),
        ("    return total(prices) / len(prices) if prices else 0", None)]}),
    Case("multi_file", {
        "svc/cache.py": [("CACHE = {}", None), ("def get(k):", None),
                         ("    return CACHE[k]", "KeyError on cache miss"), ("def put(k, v):", None), ("    CACHE[k] = v", None)],
        "svc/README.md": [("# Cache", None), ("In-memory cache.", None)]}),
    Case("secret_in_code", {"cfg/settings.py": [
        ("import os", None),
        ("AWS_KEY = \"AKIAIOSFODNN7EXAMPLE\"", "hard-coded AWS access key"),
        ("REGION = os.environ.get('REGION', 'eu-west-1')", None)]}, tools=["secrets"]),
]


def _scripted_model(case: Case, calls: list[dict], latency: float = 0.0):
    """Reports the seeded defects plus the typical failure modes of a real model."""
    truth = _truth(case)
    first_file = next(iter(case.files))
    n = len(case.files[first_file])

    async def llm(messages, json_mode):
        system, user = messages[0]["content"], messages[-1]["content"]
        calls.append({"walk": "PR walkthrough" in system, "chars": sum(len(m["content"]) for m in messages)})
        if latency:
            await asyncio.sleep(latency)
        if "PR walkthrough" in system:
            return json.dumps({"summary": f"Adds {', '.join(case.files)}.", "effort": 1})
        if "auditing another reviewer" in system:  # Pass D fact-check: confirm everything
            n_findings = user.count("### Finding ")
            return json.dumps({"verdicts": [
                {"id": i, "verdict": "CONFIRMED", "reason": "seeded"} for i in range(n_findings)
            ]})
        found = []
        for path, line, title in truth:
            found.append({"file": path, "start_line": line, "end_line": line, "side": "RIGHT", "severity": "major",
                          "category": "bug", "title": title, "body": "Concrete impact.", "confidence": 0.9,
                          "suggestion_patch": "```python\nfixed_line()\n```"})
        noise = [
            {"file": first_file, "start_line": n + 40, "end_line": n + 40, "title": "Hallucinated line", "body": "x", "confidence": 0.95, "severity": "critical", "category": "bug"},
            {"file": "does/not/exist.py", "start_line": 1, "end_line": 1, "title": "Hallucinated file", "body": "x", "confidence": 0.95, "severity": "major", "category": "bug"},
            {"file": first_file, "start_line": 1, "end_line": 1, "title": "Maybe a problem", "body": "unsure", "confidence": 0.3, "severity": "major", "category": "bug"},
            {"file": first_file, "start_line": 1, "end_line": 1, "side": "LEFT", "title": "Deleted line concern", "body": "x", "confidence": 0.9, "severity": "major", "category": "bug"},
            *[{"file": first_file, "start_line": 1, "end_line": 1, "title": f"Rename variable {i}", "body": "style", "confidence": 0.9 - i * 0.01, "severity": "nit", "category": "style"} for i in range(8)],
        ]
        if found:  # the same defect reported twice
            found.append(dict(found[0]))
        return json.dumps({"findings": found + noise})

    return llm


def _run(case: Case, llm=None, pr: int = 1, **ctx):
    diff = _diff(case.files)
    posted: list[dict] = []

    def github(method, url, headers, params, body):
        if "/contents/" in url:
            return _FakeResp(404)
        if url.endswith(f"/pulls/{pr}"):
            return _FakeResp(200, text=diff)
        if method == "POST" and url.endswith("/reviews"):
            posted.append(body)
            return _FakeResp(200, {"id": 1})
        return _FakeResp(200, []) if method == "GET" else _FakeResp(201, {"id": 2})

    result = asyncio.run(run_structured_review(
        {"id": "reviewer", "profile": case.profile, "tools": case.tools},
        {"repo": "o/r", "pr_number": pr, "sha": f"sha{pr}", "base_ref": "main", "github_token": "tok",
         "title": case.name, "body": case.body, **ctx},
        github_client=_MockGitHubClient(github), llm_call=llm,
    ))
    return result, posted


def _score(case: Case, findings: list[dict]):
    truth = _truth(case)
    hits, matched = 0, set()
    for path, line, _ in truth:
        for i, f in enumerate(findings):
            if f["file"] == path and f["start_line"] - 2 <= line <= f["end_line"] + 2 and i not in matched:
                hits += 1
                matched.add(i)
                break
    leaked = [f for i, f in enumerate(findings) if i not in matched]
    return hits, len(truth), leaked


@pytest.mark.skipif(LIVE, reason="scripted-model checks")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_pipeline_keeps_every_seeded_defect_and_drops_the_noise(case):
    calls: list[dict] = []
    result, posted = _run(case, _scripted_model(case, calls))
    assert result["status"] == "completed"
    findings = result["new_findings"]
    hits, total, leaked = _score(case, findings)
    assert hits == total, f"missed a seeded defect: {findings}"
    assert leaked == [], f"noise reached the PR: {[f['title'] for f in leaked]}"
    assert len(findings) == total  # duplicates collapsed
    for f in findings:
        assert "`" not in (f.get("suggestion_patch") or ""), "suggestion patch still carries markdown fences"
    # Every inline comment targets a line that exists in the diff (GitHub would 422 otherwise).
    valid = {p: set(range(1, len(lines) + 1)) for p, lines in case.files.items()}
    for review in posted:
        for c in review.get("comments", []):
            assert c["line"] in valid[c["path"]] and c.get("side", "RIGHT") == "RIGHT"
    if total == 0:
        assert result["findings"] == [] and not posted


def test_chill_drops_style_nits_while_assertive_keeps_a_capped_number():
    base = CASES[0]
    counts = {}
    for pr, profile in ((7, "chill"), (8, "assertive")):
        case = Case(base.name, base.files, profile=profile)
        res, _ = _run(case, _scripted_model(case, []), pr=pr)
        counts[profile] = sum(1 for f in res["new_findings"] if f["severity"] == "nit")
    assert counts == {"chill": 0, "assertive": 6}


def test_reviewing_the_same_head_twice_never_reposts_findings():
    case = CASES[1]
    first, posted1 = _run(case, _scripted_model(case, []), pr=3)
    assert first["status"] == "completed" and posted1
    again, posted2 = _run(case, _scripted_model(case, []), pr=3, force_full=True)
    assert posted2 == [] or all(not r.get("comments") for r in posted2)


def test_pr_description_reaches_the_findings_pass():
    case = Case("intent", CASES[0].files, body="Return exactly `size` items per page.")
    seen = []

    async def llm(messages, _):
        seen.append(messages[-1]["content"])
        return json.dumps({"summary": "s", "effort": 1, "findings": []})

    _run(case, llm, pr=9)
    assert any("Return exactly `size` items per page." in m and "Line-numbered diff" in m for m in seen)


def test_efficiency_parallel_passes_cut_latency_and_tokens_stay_bounded(capsys, monkeypatch):
    case = CASES[4]
    latency = 0.25
    timings, sizes = {}, {}
    for label, conc in (("sequential", "1"), ("parallel", "3")):
        monkeypatch.setenv("REVIEW_CONCURRENCY", conc)
        calls: list[dict] = []
        t0 = time.monotonic()
        res, _ = _run(case, _scripted_model(case, calls, latency), pr=20 + int(conc))
        timings[label] = time.monotonic() - t0
        sizes[label] = (len(calls), sum(c["chars"] for c in calls))
        assert res["status"] == "completed"
    with capsys.disabled():
        print(f"\nefficiency: sequential={timings['sequential']:.2f}s calls={sizes['sequential'][0]} | "
              f"parallel={timings['parallel']:.2f}s calls={sizes['parallel'][0]} | chars={sizes['parallel'][1]}")
    assert sizes["sequential"] == sizes["parallel"]  # same work, no extra calls
    # one walkthrough + one findings call + one fact-check call for a small PR
    assert sizes["parallel"][0] == 3
    assert timings["parallel"] < timings["sequential"] * 0.75


def test_large_pr_token_cost_is_bounded_and_walkthrough_is_cheaper(capsys, monkeypatch):
    monkeypatch.setenv("REVIEW_DIFF_MAX_CHARS", "30000")
    monkeypatch.setenv("REVIEW_WALKTHROUGH_MAX_CHARS", "8000")
    big = Case("big", {f"src/m{i}.py": [(f"value_{j} = compute({j}) + {i}", None) for j in range(400)] for i in range(12)})
    calls: list[dict] = []
    res, _ = _run(big, _scripted_model(big, calls), pr=30)
    assert res["status"] == "completed"
    walk = [c["chars"] for c in calls if c["walk"]]
    find = [c["chars"] for c in calls if not c["walk"]]
    full = len(_diff(big.files))
    with capsys.disabled():
        print(f"\nlarge PR: diff={full} chars, walkthrough call={walk}, findings calls={find} (batches={len(find)})")
    assert len(walk) == 1 and walk[0] < 12000, "walkthrough must not resend the whole diff"
    assert max(find) < 40000, "each findings prompt stays within the configured budget"
    assert sum(walk) + sum(find) < full * 1.6, "total prompt volume stays near one pass over the diff"


@pytest.mark.skipif(not LIVE, reason="set REVIEW_EVAL_LIVE=1 with a provider key to score the real model")
@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_live_model_scores(case, capsys):
    t0 = time.monotonic()
    result, _ = _run(case, None)
    hits, total, leaked = _score(case, result.get("new_findings") or [])
    with capsys.disabled():
        print(f"\nLIVE {case.name}: status={result['status']} recall={hits}/{total} extra={len(leaked)} "
              f"{[f['title'] for f in leaked]} {time.monotonic() - t0:.1f}s")
    assert result["status"] == "completed"
    if total == 0:
        assert not [f for f in leaked if f["severity"] in ("critical", "major")], "false positive on a clean PR"
    else:
        assert hits / total >= 0.5, f"{case.name}: recall {hits}/{total} is below 50%"


@pytest.mark.skipif(LIVE, reason="scripted-model checks")
def test_defect_in_the_last_file_of_a_huge_pr_is_still_reviewed(monkeypatch):
    """Coverage: a model that can only flag what it is shown must still see every changed line."""
    monkeypatch.setenv("REVIEW_DIFF_MAX_CHARS", "30000")
    files = {f"src/m{i}.py": [(f"value_{j} = compute({j}) + {i}", None) for j in range(400)] for i in range(12)}
    files["src/m11.py"][250] = ("token = request.args['t']  # used unescaped in SQL below", "unsanitised input")
    case = Case("huge", files)
    marker = "used unescaped in SQL below"
    truth_line = 251

    async def llm(messages, _):
        system, user = messages[0]["content"], messages[-1]["content"]
        if "PR walkthrough" in system:
            return json.dumps({"summary": "s", "effort": 3})
        out = []
        if marker in user:
            out.append({"file": "src/m11.py", "start_line": truth_line, "end_line": truth_line, "title": "unsanitised input",
                        "body": "b", "confidence": 0.9, "severity": "major", "category": "security"})
        return json.dumps({"findings": out})

    res, _ = _run(case, llm, pr=40)
    assert res["status"] == "completed"
    assert any(f["file"] == "src/m11.py" and f["start_line"] == truth_line for f in res["new_findings"])
