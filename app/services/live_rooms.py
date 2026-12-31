"""
Live-room provider configuration (Jitsi).

Why this exists: the free public server (meet.jit.si) refuses to be embedded in other sites
("meet.jit.si refused to connect"), so an in-app room needs one of:

  1. 8x8 JaaS (Jitsi as a Service)  -> JAAS_APP_ID + JAAS_KID + JAAS_PRIVATE_KEY (RS256 PEM)
  2. Your own Jitsi deployment      -> LIVE_JITSI_DOMAIN=meet.example.com
        optional token auth         -> JITSI_APP_ID + JITSI_APP_SECRET (HS256, prosody token plugin)
  3. Neither configured             -> public meet.jit.si: NOT embeddable; the client opens it in a new tab.

No credential is ever invented: when nothing is configured the room is reported `embeddable: false`.
Tokens are minted per user, per room, and expire shortly after the session ends.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import jwt  # PyJWT

PUBLIC_DOMAIN = "meet.jit.si"
JAAS_DOMAIN = "8x8.vc"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _jaas_key() -> str:
    return _env("JAAS_PRIVATE_KEY").replace("\\n", "\n")


def provider_mode() -> str:
    """'jaas' | 'self_hosted' | 'public'."""
    if _env("JAAS_APP_ID") and _env("JAAS_KID") and _jaas_key():
        return "jaas"
    dom = _env("LIVE_JITSI_DOMAIN")
    if dom and dom.lower() != PUBLIC_DOMAIN:
        return "self_hosted"
    return "public"


def _exp(end_time: Optional[datetime]) -> int:
    now = int(time.time())
    if end_time is not None:
        e = end_time if end_time.tzinfo else end_time.replace(tzinfo=timezone.utc)
        return max(now + 3600, int(e.timestamp()) + 2 * 3600)
    return now + 6 * 3600


def build_room(*, room: str, user_id: int, display_name: str, moderator: bool,
               end_time: Optional[datetime] = None) -> Dict[str, Any]:
    """Everything the client needs to open the room. Never raises for missing config."""
    mode = provider_mode()
    name = display_name or "Guest"

    if mode == "jaas":
        app_id = _env("JAAS_APP_ID")
        now = int(time.time())
        claims = {
            "aud": "jitsi", "iss": "chat", "sub": app_id, "room": room,
            "nbf": now - 10, "exp": _exp(end_time),
            "context": {
                "user": {"id": str(user_id), "name": name, "moderator": "true" if moderator else "false"},
                "features": {
                    "recording": "true" if moderator else "false",
                    "livestreaming": "false", "transcription": "false", "outbound-call": "false",
                },
            },
        }
        token = jwt.encode(claims, _jaas_key(), algorithm="RS256", headers={"kid": _env("JAAS_KID"), "typ": "JWT"})
        return {"mode": mode, "embeddable": True, "domain": JAAS_DOMAIN,
                "room": f"{app_id}/{room}", "jwt": token,
                "external_api_url": f"https://{JAAS_DOMAIN}/{app_id}/external_api.js",
                "can_record": moderator}

    if mode == "self_hosted":
        dom = _env("LIVE_JITSI_DOMAIN")
        token = None
        app_id, secret = _env("JITSI_APP_ID"), _env("JITSI_APP_SECRET")
        if app_id and secret:
            now = int(time.time())
            token = jwt.encode({
                "aud": app_id, "iss": app_id, "sub": dom, "room": room, "nbf": now - 10, "exp": _exp(end_time),
                "context": {"user": {"id": str(user_id), "name": name, "moderator": "true" if moderator else "false"}},
                "moderator": moderator,
            }, secret, algorithm="HS256")
        return {"mode": mode, "embeddable": True, "domain": dom, "room": room, "jwt": token,
                "external_api_url": f"https://{dom}/external_api.js", "can_record": moderator}

    return {"mode": "public", "embeddable": False, "domain": PUBLIC_DOMAIN, "room": room, "jwt": None,
            "external_api_url": None, "can_record": False}
