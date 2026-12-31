"""Multi-model AI completion with automatic fallback.

A request walks an ordered chain of (provider, model) pairs and returns the first usable answer.
A model that fails (rate limit, quota, overload, outage, timeout, bad key, unknown model) is put on a
short cool-down so the next requests skip it straight away; once the cool-down passes it is tried again.
For JSON tasks an unparseable / empty answer also counts as a failure and moves on to the next model.

Chain, in priority order:
  1. APP_AI_MODEL_CHAIN  ("anthropic:claude-sonnet-4-20250514,openai:gpt-4o-mini,google:gemini-2.0-flash")
  2. otherwise built from the configured keys: Anthropic (default model, then Haiku), OpenAI, Google.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Tuple

logger = logging.getLogger(__name__)

TIMEOUT_S = 45.0
HAIKU = "claude-haiku-4-5-20251001"
OPENAI_DEFAULT = "gpt-4o-mini"
GOOGLE_DEFAULT = "gemini-2.0-flash"


class AIUnavailable(Exception):
    """Every model in the chain failed (or none is configured)."""


@dataclass(frozen=True)
class Candidate:
    provider: str
    model: str
    api_key: str

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.model}"


# model id -> monotonic time until which it is skipped; and the last error seen
_cooldown: dict = {}
_last_error: dict = {}


def _keys(cfg=None) -> dict:
    if cfg is None:
        from app.core.config import get_app_config
        cfg = get_app_config()
    ai = cfg.ai_config
    return {
        "anthropic": getattr(ai, "anthropic_api_key", None) or os.environ.get("ANTHROPIC_API_KEY", ""),
        "openai": getattr(ai, "openai_api_key", None) or os.environ.get("OPENAI_API_KEY", ""),
        "google": getattr(ai, "google_api_key", None) or os.environ.get("GOOGLE_API_KEY", ""),
    }


def build_chain(api_key: Optional[str] = None, prefer_model: Optional[str] = None, cfg=None) -> List[Candidate]:
    if cfg is None:
        from app.core.config import get_app_config
        cfg = get_app_config()
    keys = _keys(cfg)
    if api_key:                      # an explicit key (legacy callers) is treated as the Anthropic key
        keys["anthropic"] = api_key
    ai = cfg.ai_config
    chain: List[Candidate] = []

    def add(provider: str, model: str):
        key = keys.get(provider)
        if key and model and all(c.id != f"{provider}:{model}" for c in chain):
            chain.append(Candidate(provider, model, key))

    spec = getattr(ai, "model_chain", None) or os.environ.get("AI_MODEL_CHAIN", "")
    if spec:
        for part in spec.split(","):
            if ":" in part:
                prov, model = part.strip().split(":", 1)
                add(prov.strip().lower(), model.strip())
    else:
        if prefer_model:
            add("anthropic", prefer_model)
        add("anthropic", getattr(ai, "default_model", "") or "")
        add("anthropic", HAIKU)
        add("openai", OPENAI_DEFAULT)
        add("google", GOOGLE_DEFAULT)
    return chain


def _cooldown_for(exc: Exception) -> float:
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403) or "authentication" in name or "permission" in name or "api key" in text:
        return 600.0          # bad key: don't hammer
    if status == 404 or "notfound" in name or "not_found" in text or "model" in text and "not" in text:
        return 600.0          # model retired / not enabled
    if status == 429 or "ratelimit" in name or "rate limit" in text or "quota" in text or "resource_exhausted" in text:
        return 90.0
    if status in (500, 502, 503, 504, 529) or "overload" in text or "timeout" in name or "connection" in name:
        return 45.0
    return 20.0


def _call_sync(c: Candidate, system: str, prompt: str, max_tokens: int) -> str:
    if c.provider == "anthropic":
        import anthropic
        client = anthropic.Anthropic(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0)
        kw = {"system": system} if system else {}
        r = client.messages.create(model=c.model, max_tokens=max_tokens, messages=[{"role": "user", "content": prompt}], **kw)
        return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    if c.provider == "openai":
        from openai import OpenAI
        client = OpenAI(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0)
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        r = client.chat.completions.create(model=c.model, max_tokens=max_tokens, messages=msgs)
        return r.choices[0].message.content or ""
    if c.provider == "google":
        import httpx
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{c.model}:generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        resp = httpx.post(url, params={"key": c.api_key}, json=body, timeout=TIMEOUT_S)
        resp.raise_for_status()
        parts = resp.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)
    raise ValueError(f"Unknown AI provider: {c.provider}")


def _order(chain: List[Candidate]) -> List[Candidate]:
    now = time.monotonic()
    ready = [c for c in chain if _cooldown.get(c.id, 0) <= now]
    cooling = sorted((c for c in chain if _cooldown.get(c.id, 0) > now), key=lambda c: _cooldown[c.id])
    return ready + cooling          # cooling models are still a last resort, soonest-to-recover first


def run_chain(system: str, prompt: str, max_tokens: int = 1024,
              accept: Optional[Callable[[str], Any]] = None,
              api_key: Optional[str] = None, prefer_model: Optional[str] = None,
              caller: Optional[Callable] = None) -> Tuple[Any, str]:
    """Return (result, "provider:model"). `accept(text)` may parse/validate and raise or return falsy to reject."""
    caller = caller or _call_sync
    chain = build_chain(api_key=api_key, prefer_model=prefer_model)
    if not chain:
        raise AIUnavailable("No AI provider is configured")
    errors = []
    for c in _order(chain):
        try:
            text = caller(c, system, prompt, max_tokens)
            result = accept(text) if accept else text
            if result is None or result == "" or result == [] or result is False:
                raise ValueError("empty or unusable answer")
            _last_error.pop(c.id, None)
            if errors:
                logger.warning("AI fallback: answered by %s after %s", c.id, "; ".join(errors))
            return result, c.id
        except Exception as exc:  # noqa: BLE001 - any provider failure moves us to the next model
            _cooldown[c.id] = time.monotonic() + _cooldown_for(exc)
            _last_error[c.id] = f"{type(exc).__name__}: {str(exc)[:160]}"
            errors.append(f"{c.id} -> {_last_error[c.id]}")
            logger.warning("AI model %s failed: %s", c.id, _last_error[c.id])
    raise AIUnavailable("All AI models failed: " + "; ".join(errors))


def strip_fences(text: str) -> str:
    text = (text or "").strip()
    if text.startswith("```"):
        parts = text.split("```")
        inner = parts[1] if len(parts) > 1 else text
        if inner.startswith("json"):
            inner = inner[4:]
        return inner.strip()
    return text


def parse_json(text: str, expect: type = list):
    """Parse a JSON answer, tolerating fences and surrounding prose. Raises if the shape is wrong."""
    t = strip_fences(text)
    try:
        data = json.loads(t)
    except Exception:
        open_c, close_c = ("[", "]") if expect is list else ("{", "}")
        i, j = t.find(open_c), t.rfind(close_c)
        if i < 0 or j <= i:
            raise
        data = json.loads(t[i:j + 1])
    if not isinstance(data, expect):
        raise ValueError(f"expected JSON {expect.__name__}")
    return data


def complete_json(prompt: str, max_tokens: int = 2000, expect: type = list, system: str = "",
                  validate: Optional[Callable[[Any], Any]] = None, api_key: Optional[str] = None,
                  prefer_model: Optional[str] = None) -> Tuple[Any, str]:
    def accept(text: str):
        data = parse_json(text, expect)
        return validate(data) if validate else data
    return run_chain(system, prompt, max_tokens, accept=accept, api_key=api_key, prefer_model=prefer_model)


def complete_text(prompt: str, max_tokens: int = 1024, system: str = "", api_key: Optional[str] = None) -> Tuple[str, str]:
    return run_chain(system, prompt, max_tokens, api_key=api_key)


async def acomplete_chat(system: str, messages: List[dict], max_tokens: int = 1024) -> Tuple[str, str]:
    """Async multi-turn chat with the same fallback chain (runs the sync SDK calls in a worker thread)."""
    from fastapi.concurrency import run_in_threadpool

    def flatten(msgs: List[dict]) -> str:
        if len(msgs) == 1:
            return msgs[0]["content"]
        return "\n".join(f"{'Student' if m['role'] == 'user' else 'Assistant'}: {m['content']}" for m in msgs) + "\nAssistant:"

    def caller(c: Candidate, sys_: str, prompt: str, mt: int) -> str:
        if c.provider == "anthropic":
            import anthropic
            client = anthropic.Anthropic(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0)
            r = client.messages.create(model=c.model, max_tokens=mt, system=sys_, messages=messages)
            return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        if c.provider == "openai":
            from openai import OpenAI
            client = OpenAI(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0)
            r = client.chat.completions.create(model=c.model, max_tokens=mt,
                                               messages=[{"role": "system", "content": sys_}] + messages)
            return r.choices[0].message.content or ""
        return _call_sync(c, sys_, flatten(messages), mt)

    return await run_in_threadpool(run_chain, system, "", max_tokens, None, None, None, caller)


def status() -> List[dict]:
    """Chain + health for admins (no secrets)."""
    now = time.monotonic()
    out = []
    for c in build_chain():
        cd = _cooldown.get(c.id, 0)
        out.append({"model": c.id, "healthy": cd <= now,
                    "retry_in_s": max(0, int(cd - now)) if cd > now else 0,
                    "last_error": _last_error.get(c.id)})
    return out
