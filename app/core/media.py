"""
Full, host-independent media URLs.

Uploads can be stored in the database as a bare filename, a root-relative path, or an absolute URL that
embedded whatever host the server ran on at upload time (often http://localhost:8000). This middleware
rewrites every such value in JSON API responses to `<MEDIA_BASE_URL or api_url>/uploads/<folder>/<file>`,
so the client never has to guess and it doesn't matter where the API is running.
External storage URLs (Supabase, S3, Cloudinary, ...) are left untouched.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

_LOCAL = re.compile(r"^https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\])(?::\d+)?(/uploads/.+)$", re.I)
_IMG = re.compile(r"^[\w\-.]+\.(?:png|jpe?g|webp|gif|svg|avif)$", re.I)


def media_base() -> str:
    explicit = (os.environ.get("MEDIA_BASE_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    from app.core.config import get_app_config
    return get_app_config().hosting_config.api_url.rstrip("/")


def _folder_for(key: str | None, parent: dict) -> str | None:
    if key == "thumbnail":
        return "courses/thumbnails"
    if key == "avatar" or (key == "image" and "username" in parent):
        return "avatars"
    return None


def absolutize(value: str, base: str, api_url: str, key: str | None = None, parent: dict | None = None) -> str:
    if not value or value == "default.svg":
        return value
    m = _LOCAL.match(value)
    if m:
        return base + m.group(1)
    if value.startswith("/uploads/"):
        return base + value
    if base != api_url and value.startswith(api_url + "/uploads/"):
        return base + value[len(api_url):]
    if "/" not in value and _IMG.match(value):
        folder = _folder_for(key, parent or {})
        if folder:
            return f"{base}/uploads/{folder}/{value}"
    return value


def rewrite(obj: Any, base: str, api_url: str, key: str | None = None, parent: dict | None = None) -> Any:
    if isinstance(obj, str):
        return absolutize(obj, base, api_url, key, parent)
    if isinstance(obj, list):
        return [rewrite(i, base, api_url, key, parent) for i in obj]
    if isinstance(obj, dict):
        return {k: rewrite(v, base, api_url, k, obj) for k, v in obj.items()}
    return obj


class MediaUrlMiddleware:
    """Pure-ASGI: buffers small JSON responses under /api/ and normalises media URLs in them."""
    MAX_BYTES = 3_000_000

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api/"):
            return await self.app(scope, receive, send)
        state = {"start": None, "chunks": [], "size": 0, "bypass": False}

        async def flush_passthrough():
            await send(state["start"])
            for c in state["chunks"]:
                await send({"type": "http.response.body", "body": c, "more_body": True})

        async def wrapped(message):
            if message["type"] == "http.response.start":
                headers = {k.lower(): v for k, v in message.get("headers", [])}
                ctype = headers.get(b"content-type", b"")
                if b"json" not in ctype or headers.get(b"content-encoding"):
                    state["bypass"] = True
                    return await send(message)
                state["start"] = message
                return
            if message["type"] != "http.response.body" or state["bypass"]:
                return await send(message)
            state["chunks"].append(message.get("body", b""))
            state["size"] += len(message.get("body", b""))
            if message.get("more_body") and state["size"] <= self.MAX_BYTES:
                return
            body = b"".join(state["chunks"])
            start = state["start"]
            if message.get("more_body"):          # too large: stream what we have unchanged
                await send(start)
                state["bypass"] = True
                return await send({"type": "http.response.body", "body": body, "more_body": True})
            try:
                from app.core.config import get_app_config
                api_url = get_app_config().hosting_config.api_url.rstrip("/")
                body = json.dumps(rewrite(json.loads(body), media_base(), api_url), ensure_ascii=False,
                                  separators=(",", ":")).encode()
            except Exception:                      # never break a response over a cosmetic rewrite
                pass
            headers = [(k, v) for k, v in start["headers"] if k.lower() != b"content-length"]
            headers.append((b"content-length", str(len(body)).encode()))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, wrapped)
