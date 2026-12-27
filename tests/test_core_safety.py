"""Regression tests for the middleware, URL normaliser and sitemap."""
import importlib.util
import pathlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


mw = _load("perf_mw", "app/core/performance/middleware.py")


def _client():
    calls = {"n": 0}
    app = FastAPI()

    @app.get("/api/v1/courses")
    def courses():
        calls["n"] += 1
        return {"n": calls["n"]}

    app.add_middleware(mw.StaticCacheMiddleware)
    app.add_middleware(mw.ResponseCacheMiddleware, ttl=60, paths=["/api/v1/courses"])
    app.add_middleware(mw.TimingMiddleware)
    return TestClient(app)


def test_anonymous_get_is_cached():
    c = _client()
    a, b = c.get("/api/v1/courses"), c.get("/api/v1/courses")
    assert a.headers["x-cache"] == "MISS" and b.headers["x-cache"] == "HIT"
    assert a.json() == b.json()
    assert "x-response-time" in b.headers


def test_authenticated_requests_never_share_cache():
    c = _client()
    a = c.get("/api/v1/courses", headers={"Authorization": "Bearer a"})
    b = c.get("/api/v1/courses", headers={"Authorization": "Bearer b"})
    assert a.json() != b.json() and "x-cache" not in a.headers


def test_cookie_requests_bypass_cache():
    c = _client()
    c.cookies.set("session", "x")
    assert "x-cache" not in c.get("/api/v1/courses").headers


@pytest.mark.parametrize("raw,expected", [
    ("meet.google.com/x", "https://meet.google.com/x"),
    (" https://a.b/c ", "https://a.b/c"),
    ("", None), (None, None),
])
def test_normalize_web_url(raw, expected):
    src = (ROOT / "app/schemas/courses.py").read_text()
    ns = {"Optional": __import__("typing").Optional}
    exec(src[src.index("def normalize_web_url"):src.index("class ScheduleCreate")], ns)
    assert ns["normalize_web_url"](raw) == expected


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "ftp://x", "data:text/html,x"])
def test_normalize_web_url_rejects_non_web(bad):
    src = (ROOT / "app/schemas/courses.py").read_text()
    ns = {"Optional": __import__("typing").Optional}
    exec(src[src.index("def normalize_web_url"):src.index("class ScheduleCreate")], ns)
    with pytest.raises(ValueError):
        ns["normalize_web_url"](bad)
