"""Independent fix verification (`backend/autofix/verify.py`).

The verifier is the second opinion a fix must earn before it is reported as
verified, so the tests pin the contract: strict verdicts, no invented success,
provider trouble is "unavailable" rather than a fake pass, and the prompt never
carries an unredacted secret back to the model.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from autofix import verify as fix_verify  # noqa: E402

REPO = "acme/app"
PR = 7
FINDING = {
    "file": "app.py",
    "start_line": 2,
    "end_line": 2,
    "severity": "critical",
    "category": "bug",
    "title": "Wrong arithmetic operator",
    "body": "Should add instead of subtract.",
}
ORIGINAL = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"


@pytest.fixture(autouse=True)
def _llm_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("LLM_MODEL", "meta/muse-ember-1.1:free")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
    yield


def _client(reply: str | None, status: int = 200, captured: list[dict] | None = None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode())
        if captured is not None:
            captured.append(body)
        if status != 200:
            return httpx.Response(status, json={"error": "boom"})
        return httpx.Response(200, json={"choices": [{"message": {"content": reply or ""}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_verify_accepts_a_fix_with_the_required_shape():
    captured: list[dict] = []
    reply = json.dumps({"verdict": "fixed", "confidence": 0.91, "objections": []})

    async def run():
        async with _client(reply, captured=captured) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=FIXED, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.verdict == "fixed"  # nosec B101
    assert verdict.verified is True  # nosec B101
    assert verdict.confidence == pytest.approx(0.91)  # nosec B101
    # The prompt carries the reported finding, the code and the candidate diff.
    system, user = captured[0]["messages"][0]["content"], captured[0]["messages"][1]["content"]
    assert fix_verify.VERIFY_MARKER in system  # nosec B101
    assert "Wrong arithmetic operator" in user  # nosec B101
    assert "-    return a - b" in user and "+    return a + b" in user  # nosec B101


def test_verify_unchanged_content_is_not_verified_without_an_llm_call():
    calls: list[dict] = []

    async def run():
        async with _client(json.dumps({"verdict": "fixed"}), captured=calls) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=ORIGINAL, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.verdict == "not_fixed"  # nosec B101
    assert verdict.verified is False  # nosec B101
    assert calls == []  # no point paying for a verdict on an empty diff  # nosec B101


def test_verify_provider_failure_is_unavailable_not_a_pass():
    async def run():
        async with _client("", status=500) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=FIXED, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.available is False  # nosec B101
    assert verdict.verified is False  # nosec B101
    assert "HTTP 500" in verdict.reason  # nosec B101


def test_verify_unparseable_answer_keeps_objections_and_is_not_verified():
    async def run():
        async with _client("Sure! I think this looks fine.") as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=FIXED, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.verdict == "partial"  # nosec B101
    assert verdict.verified is False  # nosec B101
    assert verdict.objections  # nosec B101


@pytest.mark.parametrize("objections", [1, False, {"unexpected": "shape"}, ["valid", 1], None])
def test_malformed_objections_cannot_verify_a_fix(objections):
    reply = json.dumps({"verdict": "fixed", "confidence": 0.99, "objections": objections})

    async def run():
        async with _client(reply) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=FIXED, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.verdict == "partial"  # nosec B101
    assert verdict.reason == "invalid verdict schema"  # nosec B101
    assert verdict.verified is False  # nosec B101
    assert verdict.objections  # nosec B101


def test_diff_preserves_changes_to_line_terminators():
    diff, _ = fix_verify._diff("hello", "hello\n")
    assert "-hello\n\\ No newline at end of file\n+hello" in diff  # nosec B101
    diff, _ = fix_verify._diff("hello\r\nworld\n", "hello\nworld\n")
    assert "-hello\r\n+hello\n world" in diff  # nosec B101


def test_verify_normalizes_aliases_and_clamps_confidence():
    reply = json.dumps({"verdict": "PASS", "confidence": 4.2, "objections": "  spacing\tissue  "})

    async def run():
        async with _client(reply) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=FIXED, client=http,
            )

    verdict = __import__("asyncio").run(run())
    assert verdict.verdict == "fixed"  # nosec B101
    assert verdict.confidence == 1.0  # nosec B101
    assert verdict.objections == ["spacing issue"]  # nosec B101


def test_verify_redacts_secret_shapes_before_the_model_sees_them():
    captured: list[dict] = []
    leaky = 'def add(a, b):\n    api_key = "sk-or-v1-abcdef0123456789abcdef0123456789"\n    return a + b\n'
    reply = json.dumps({"verdict": "partial", "confidence": 0.4, "objections": ["needs a test"]})

    async def run():
        async with _client(reply, captured=captured) as http:
            return await fix_verify.verify_fix(
                repo=REPO, pr_number=PR, file_path="app.py",
                findings=[FINDING], original=ORIGINAL, proposed=leaky, client=http,
            )

    __import__("asyncio").run(run())
    prompt = captured[0]["messages"][1]["content"]
    assert "sk-or-v1-abcdef0123456789abcdef0123456789" not in prompt  # nosec B101
    assert "[REDACTED" in prompt  # nosec B101


def test_verification_enabled_env_switch(monkeypatch):
    monkeypatch.delenv("REVIEW_FIX_VERIFICATION", raising=False)
    assert fix_verify.verification_enabled() is True  # default on  # nosec B101
    monkeypatch.setenv("REVIEW_FIX_VERIFICATION", "0")
    assert fix_verify.verification_enabled() is False  # nosec B101
