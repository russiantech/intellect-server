import os

from app.core.media import absolutize, rewrite


def test_rewrite_rules():
    base, api = "https://api.example.com", "http://localhost:8000"
    f = lambda v, k=None, p=None: absolutize(v, base, api, k, p)
    assert f("/uploads/courses/thumbnails/a.png") == "https://api.example.com/uploads/courses/thumbnails/a.png"
    assert f("http://localhost:8000/uploads/avatars/u.png") == "https://api.example.com/uploads/avatars/u.png"
    assert f("http://127.0.0.1:9000/uploads/x/y.webp") == "https://api.example.com/uploads/x/y.webp"
    assert f("http://localhost:8000/uploads/z.png") == "https://api.example.com/uploads/z.png"
    assert f("https://xyz.supabase.co/storage/v1/object/public/a.png") == "https://xyz.supabase.co/storage/v1/object/public/a.png"
    assert f("abc.png", "thumbnail") == "https://api.example.com/uploads/courses/thumbnails/abc.png"
    assert f("abc.png", "image", {"username": "ada"}) == "https://api.example.com/uploads/avatars/abc.png"
    assert f("abc.png", "image", {"title": "Cat"}) == "abc.png"        # ambiguous: left alone
    assert f("default.svg", "image", {"username": "a"}) == "default.svg"
    assert rewrite({"items": [{"thumbnail": "/uploads/courses/thumbnails/q.png", "n": 1}]}, base, api)["items"][0]["thumbnail"].startswith(base)


def test_middleware_rewrites_api_json_and_honours_media_base_url():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.core.media import MediaUrlMiddleware

    app = FastAPI()
    app.add_middleware(MediaUrlMiddleware)

    @app.get("/api/v1/x")
    def x():
        return {"items": [{"thumbnail": "http://localhost:8000/uploads/courses/thumbnails/t.png", "title": "keep /uploads/ text"}]}

    @app.get("/other")
    def other():
        return {"thumbnail": "/uploads/a.png"}

    os.environ["MEDIA_BASE_URL"] = "https://media.example.com"
    try:
        c = TestClient(app)
        r = c.get("/api/v1/x")
        assert r.json()["items"][0]["thumbnail"] == "https://media.example.com/uploads/courses/thumbnails/t.png"
        assert r.json()["items"][0]["title"] == "keep /uploads/ text"
        assert int(r.headers["content-length"]) == len(r.content)
        assert c.get("/other").json()["thumbnail"] == "/uploads/a.png"      # only /api/ is touched
    finally:
        os.environ.pop("MEDIA_BASE_URL", None)
