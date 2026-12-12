"""Config doctor: every silent misconfiguration is reported with a fix, and a healthy setup reports nothing."""
import pytest

import doctor
import durable
import store


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("PI_DURABLE_URL", "PI_DURABLE_TOKEN", "REDIS_URL", "UPSTASH_REDIS_REST_URL",
                 "SANDBOX_DEFAULT_PROVIDER", "CODESANDBOX_API_TOKEN", "CODESANDBOX_TOKEN",
                 "CSB_API_KEY", "HELIOS_CODESANDBOX_EXEC", "HELIOS_NODE_BIN"):
        monkeypatch.delenv(name, raising=False)
    doctor.reset_for_tests()
    yield
    doctor.reset_for_tests()


def ids(result):
    return {p["id"] for p in result["problems"]}


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def worker(monkeypatch, healthz=200, stats=200, boom=None, backend="ok"):
    def fake_get(url, **kw):
        if boom:
            raise boom
        if url.endswith("/healthz"):
            return Resp(healthz, {"ok": True, "backend": backend})
        return Resp(stats)

    monkeypatch.setattr(doctor.httpx, "get", fake_get)


def with_redis(monkeypatch, up=True):
    monkeypatch.setenv("REDIS_URL", "redis://x")
    monkeypatch.setattr(store, "backend_mode", lambda: "redis")
    monkeypatch.setattr(store, "ping", lambda: up)


def test_memory_store_without_redis_is_a_warning_not_an_error():
    r = doctor.diagnose(fresh=True)
    assert ids(r) == {"redis_missing"}
    assert r["ok"] is True


def test_redis_configured_but_unusable_is_an_error(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://bad")
    r = doctor.diagnose(fresh=True)
    assert "redis_unusable" in ids(r) and r["ok"] is False


def test_redis_not_answering_is_an_error(monkeypatch):
    with_redis(monkeypatch, up=False)
    assert "redis_down" in ids(doctor.diagnose(fresh=True))


def test_healthy_redis_and_no_durable_has_no_problems(monkeypatch):
    with_redis(monkeypatch)
    r = doctor.diagnose(fresh=True)
    assert r == {"ok": True, "problems": []}


@pytest.mark.parametrize("name,value", [("PI_DURABLE_URL", "http://w:1"), ("PI_DURABLE_TOKEN", "t")])
def test_half_configured_durable_is_reported(monkeypatch, name, value):
    with_redis(monkeypatch)
    monkeypatch.setenv(name, value)
    r = doctor.diagnose(fresh=True)
    assert ids(r) == {"durable_partial"} and r["ok"] is False


def test_durable_without_redis_is_an_error(monkeypatch):
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch)
    assert "durable_needs_redis" in ids(doctor.diagnose(fresh=True))


def test_unreachable_worker(monkeypatch):
    with_redis(monkeypatch)
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch, boom=ConnectionError("refused"))
    assert ids(doctor.diagnose(fresh=True)) == {"durable_unreachable"}


def test_token_mismatch(monkeypatch):
    with_redis(monkeypatch)
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch, stats=401)
    r = doctor.diagnose(fresh=True)
    assert ids(r) == {"durable_token_mismatch"}
    assert "same PI_DURABLE_TOKEN" in r["problems"][0]["fix"]


def test_worker_up_but_cannot_reach_the_backend(monkeypatch):
    with_redis(monkeypatch)
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch, backend="unreachable")
    r = doctor.diagnose(fresh=True)
    assert ids(r) == {"durable_worker_cannot_reach_backend"} and r["ok"] is False


def test_worker_reports_its_token_was_rejected_by_the_backend(monkeypatch):
    with_redis(monkeypatch)
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch, backend="unauthorized")
    assert ids(doctor.diagnose(fresh=True)) == {"durable_token_mismatch"}


def test_correct_setup_is_clean(monkeypatch):
    with_redis(monkeypatch)
    monkeypatch.setenv("PI_DURABLE_URL", "http://w:1")
    monkeypatch.setenv("PI_DURABLE_TOKEN", "t")
    worker(monkeypatch)
    assert doctor.diagnose(fresh=True) == {"ok": True, "problems": []}


def test_result_is_cached_between_polls(monkeypatch):
    with_redis(monkeypatch)
    doctor.diagnose(fresh=True)
    monkeypatch.setattr(store, "ping", lambda: pytest.fail("must come from the cache"))
    assert doctor.diagnose()["ok"] is True


def test_url_without_scheme_is_normalised(monkeypatch):
    monkeypatch.setenv("PI_DURABLE_URL", "durable:8787/")
    assert durable.worker_url() == "http://durable:8787"


def test_config_status_includes_the_doctor(monkeypatch):
    from fastapi.testclient import TestClient

    import main

    monkeypatch.delenv("BACKEND_API_TOKEN", raising=False)
    body = TestClient(main.app).get("/config/status").json()
    assert body["doctor"]["problems"][0]["id"] == "redis_missing"
