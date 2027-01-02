"""Multi-provider AI completion with automatic fallback. Every AI feature in the app goes through here.

A request walks an ordered chain of (provider, model) pairs and returns the first usable answer. Providers are
interleaved (best model of each provider first, then the second-best of each, ...) so that one provider being down,
out of credit or rate limited never costs more than one failed attempt before the next provider is tried.

Failures are remembered: a model that fails is put on a short cool-down; a failure that affects the whole account
(no credit / quota exhausted, bad key) puts the whole provider on cool-down so its other models are skipped too.
Cooling models are still a last resort, so the chain never gives up while something might work.
For JSON tasks an unparseable or empty answer also counts as a failure and moves on to the next model.

Providers (each is used only when its key is configured):
  anthropic                 ANTHROPIC_API_KEY
  openai                    OPENAI_API_KEY
  google (Gemini)           GOOGLE_API_KEY
  openrouter, groq, mistral, deepseek, together, xai  (OpenAI-compatible)   <NAME>_API_KEY
  any other OpenAI-compatible endpoint                AI_OPENAI_COMPAT="name|base_url|API_KEY_ENV|model1,model2;..."

Tuning (all optional):
  AI_MODEL_CHAIN="anthropic:claude-sonnet-4-20250514,openai:gpt-4o-mini,google:gemini-2.0-flash"  exact order, wins over everything
  AI_MODELS_<PROVIDER>="model1,model2"   replace a provider's model list, e.g. AI_MODELS_OPENAI="gpt-4o-mini,gpt-4.1-mini"
  AI_PROVIDER_ORDER="anthropic,openai,google,..."   provider priority

Any feature (or an admin tool) can run against chosen providers only: pass `only=["google"]` or `only=["openai:gpt-4o"]`
to run_chain / complete_json / complete_text / acomplete_chat.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

TIMEOUT_S = 45.0
HAIKU = "claude-haiku-4-5-20251001"
OPENAI_DEFAULT = "gpt-4o-mini"
GOOGLE_DEFAULT = "gemini-2.0-flash"

DEFAULT_MODELS: Dict[str, List[str]] = {
    "anthropic": [],                      # filled from config default_model + HAIKU
    "openai": [OPENAI_DEFAULT, "gpt-4.1-mini", "gpt-4o"],
    "google": [GOOGLE_DEFAULT, "gemini-2.5-flash", "gemini-1.5-flash"],
    "openrouter": ["openai/gpt-4o-mini", "google/gemini-2.0-flash-001"],
    "groq": ["llama-3.3-70b-versatile"],
    "mistral": ["mistral-small-latest"],
    "deepseek": ["deepseek-chat"],
    "together": ["meta-llama/Llama-3.3-70B-Instruct-Turbo"],
    "xai": ["grok-3-mini"],
}
# OpenAI-compatible hosts: name -> (base_url, api key env var)
COMPAT: Dict[str, Tuple[str, str]] = {
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "mistral": ("https://api.mistral.ai/v1", "MISTRAL_API_KEY"),
    "deepseek": ("https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
    "together": ("https://api.together.xyz/v1", "TOGETHER_API_KEY"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
}
PROVIDER_ORDER = ["anthropic", "openai", "google", "openrouter", "groq", "mistral", "deepseek", "together", "xai"]


class AIUnavailable(Exception):
    """Every model in the chain failed (or none is configured)."""


@dataclass(frozen=True)
class Candidate:
    provider: str
    model: str
    api_key: str
    base_url: str = ""

    @property
    def id(self) -> str:
        return f"{self.provider}:{self.model}"


# model id -> monotonic time until which it is skipped; provider -> same; and the last error seen per model
_cooldown: dict = {}
_provider_cooldown: dict = {}
_last_error: dict = {}


def _env(*names: str) -> str:
    """First non-empty environment value among `names`; every name is also tried with the project's APP_ prefix."""
    for n in names:
        for key in (n, f"APP_{n}"):
            v = (os.environ.get(key) or "").strip()
            if v and v != "None":
                return v
    return ""


def _parse_compat_env() -> Dict[str, Tuple[str, str, List[str]]]:
    """AI_OPENAI_COMPAT="name|base_url|KEY_ENV|m1,m2;name2|..." -> {name: (base_url, key_env, models)}"""
    out = {}
    for chunk in filter(None, (os.environ.get("AI_OPENAI_COMPAT") or "").split(";")):
        bits = [x.strip() for x in chunk.split("|")]
        if len(bits) >= 3 and bits[0] and bits[1] and bits[2]:
            out[bits[0].lower()] = (bits[1], bits[2], [m.strip() for m in (bits[3] if len(bits) > 3 else "").split(",") if m.strip()])
    return out


def _keys(cfg=None) -> dict:
    if cfg is None:
        from app.core.config import get_app_config
        cfg = get_app_config()
    ai = cfg.ai_config
    keys = {
        "anthropic": getattr(ai, "anthropic_api_key", None) or _env("ANTHROPIC_API_KEY", "CLAUDE_API_KEY"),
        "openai": getattr(ai, "openai_api_key", None) or _env("OPENAI_API_KEY"),
        "google": getattr(ai, "google_api_key", None) or _env("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_AI_API_KEY"),
    }
    for name, (_, env) in COMPAT.items():
        keys[name] = _env(env)
    for name, (_, env, _m) in _parse_compat_env().items():
        keys[name] = _env(env)
    return keys


def _models_for(provider: str, ai) -> List[str]:
    override = os.environ.get(f"AI_MODELS_{provider.upper()}", "")
    if override.strip():
        return [m.strip() for m in override.split(",") if m.strip()]
    if provider == "anthropic":
        return [getattr(ai, "default_model", "") or "", HAIKU]
    custom = _parse_compat_env().get(provider)
    if custom and custom[2]:
        return custom[2]
    return DEFAULT_MODELS.get(provider, [])


def _base_url(provider: str) -> str:
    if provider in COMPAT:
        return COMPAT[provider][0]
    custom = _parse_compat_env().get(provider)
    return custom[0] if custom else ""


def build_chain(api_key: Optional[str] = None, prefer_model: Optional[str] = None, cfg=None,
                only: Optional[Sequence[str]] = None) -> List[Candidate]:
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
            chain.append(Candidate(provider, model, key, _base_url(provider)))

    spec = getattr(ai, "model_chain", None) or os.environ.get("AI_MODEL_CHAIN", "")
    if spec:
        for part in spec.split(","):
            if ":" in part:
                prov, model = part.strip().split(":", 1)
                add(prov.strip().lower(), model.strip())
    else:
        if prefer_model:
            add("anthropic", prefer_model)
        order = [p.strip().lower() for p in (os.environ.get("AI_PROVIDER_ORDER") or "").split(",") if p.strip()]
        providers = order + [p for p in PROVIDER_ORDER + sorted(_parse_compat_env()) if p not in order]
        lists = {p: _models_for(p, ai) for p in providers}
        depth = max((len(v) for v in lists.values()), default=0)
        for i in range(depth):                       # round-robin: 1st model of every provider, then the 2nd, ...
            for p in providers:
                if i < len(lists[p]):
                    add(p, lists[p][i])
    if only:
        want = {o.strip().lower() for o in only}
        chain = [c for c in chain if c.provider in want or c.id.lower() in want]
    return chain


def _classify(exc: Exception) -> Tuple[float, bool]:
    """(cool-down seconds, whether the whole provider account is affected)."""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if "insufficient_quota" in text or "no credits" in text or "credit balance" in text or "billing" in text or "exceeded your current quota" in text:
        return 1800.0, True   # out of credit: skip the whole provider for a while
    if status in (401, 403) or "authentication" in name or "permission" in name or "api key" in text:
        return 600.0, True    # bad key: don't hammer
    if status == 404 or "notfound" in name or "not_found" in text or ("model" in text and "not" in text):
        return 600.0, False   # model retired / not enabled
    if status == 429 or "ratelimit" in name or "rate limit" in text or "quota" in text or "resource_exhausted" in text:
        return 90.0, False
    if status in (500, 502, 503, 504, 529) or "overload" in text or "timeout" in name or "connection" in name:
        return 45.0, False
    return 20.0, False


def _cooldown_for(exc: Exception) -> float:   # kept for callers/tests that use the old helper
    return _classify(exc)[0]


def _invoke(c: Candidate, system: str, messages: List[dict], max_tokens: int) -> str:
    """One provider call with a message list [{'role': 'user'|'assistant', 'content': str}]."""
    if c.provider == "anthropic":
        import anthropic
        client = anthropic.Anthropic(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0)
        kw = {"system": system} if system else {}
        r = client.messages.create(model=c.model, max_tokens=max_tokens, messages=messages, **kw)
        return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    if c.provider == "google":
        import httpx
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{c.model}:generateContent"
        body = {"contents": [{"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]} for m in messages],
                "generationConfig": {"maxOutputTokens": max_tokens}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        resp = httpx.post(url, headers={"x-goog-api-key": c.api_key}, json=body, timeout=TIMEOUT_S)
        resp.raise_for_status()
        parts = resp.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts)
    # openai and every OpenAI-compatible host
    from openai import OpenAI
    kw = {"base_url": c.base_url} if c.base_url else {}
    client = OpenAI(api_key=c.api_key, timeout=TIMEOUT_S, max_retries=0, **kw)
    msgs = ([{"role": "system", "content": system}] if system else []) + messages
    r = client.chat.completions.create(model=c.model, max_tokens=max_tokens, messages=msgs)
    return r.choices[0].message.content or ""


def _call_sync(c: Candidate, system: str, prompt: str, max_tokens: int) -> str:
    return _invoke(c, system, [{"role": "user", "content": prompt}], max_tokens)


def _order(chain: List[Candidate]) -> List[Candidate]:
    now = time.monotonic()

    def until(c: Candidate) -> float:
        return max(_cooldown.get(c.id, 0), _provider_cooldown.get(c.provider, 0))
    ready = [c for c in chain if until(c) <= now]
    cooling = sorted((c for c in chain if until(c) > now), key=until)
    return ready + cooling          # cooling models are still a last resort, soonest-to-recover first


def run_chain(system: str, prompt: str, max_tokens: int = 1024,
              accept: Optional[Callable[[str], Any]] = None,
              api_key: Optional[str] = None, prefer_model: Optional[str] = None,
              caller: Optional[Callable] = None, only: Optional[Sequence[str]] = None) -> Tuple[Any, str]:
    """Return (result, "provider:model"). `accept(text)` may parse/validate and raise or return falsy to reject."""
    caller = caller or _call_sync
    chain = build_chain(api_key=api_key, prefer_model=prefer_model)
    if only:
        want = {o.strip().lower() for o in only}
        chain = [c for c in chain if c.provider in want or c.id.lower() in want]
    if not chain:
        raise AIUnavailable("No AI provider is configured" + (f" for {', '.join(only)}" if only else ""))
    errors = []
    tried_providers_dead = set()
    for c in _order(chain):
        if c.provider in tried_providers_dead:          # this request already learned the whole account is unusable
            continue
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
            secs, whole = _classify(exc)
            now = time.monotonic()
            _cooldown[c.id] = now + secs
            if whole:
                _provider_cooldown[c.provider] = now + secs
                tried_providers_dead.add(c.provider)
            _last_error[c.id] = f"{type(exc).__name__}: {str(exc)[:160]}"
            errors.append(f"{c.id} -> {_last_error[c.id]}")
            logger.warning("AI model %s failed: %s", c.id, _last_error[c.id])
    skipped = missing_providers()
    hint = (" | Not attempted (no API key set): " + ", ".join(skipped)
            + ". Add their keys to .env (see .env.example) to enable fallback.") if skipped and not only else ""
    raise AIUnavailable("All AI models failed: " + "; ".join(errors) + hint)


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
                  prefer_model: Optional[str] = None, only: Optional[Sequence[str]] = None) -> Tuple[Any, str]:
    def accept(text: str):
        data = parse_json(text, expect)
        return validate(data) if validate else data
    return run_chain(system, prompt, max_tokens, accept=accept, api_key=api_key, prefer_model=prefer_model, only=only)


def complete_text(prompt: str, max_tokens: int = 1024, system: str = "", api_key: Optional[str] = None,
                  only: Optional[Sequence[str]] = None) -> Tuple[str, str]:
    return run_chain(system, prompt, max_tokens, api_key=api_key, only=only)


async def acomplete_chat(system: str, messages: List[dict], max_tokens: int = 1024,
                         only: Optional[Sequence[str]] = None) -> Tuple[str, str]:
    """Async multi-turn chat with the same fallback chain (runs the sync SDK calls in a worker thread)."""
    from fastapi.concurrency import run_in_threadpool

    def caller(c: Candidate, sys_: str, prompt: str, mt: int) -> str:
        return _invoke(c, sys_, messages, mt)

    return await run_in_threadpool(run_chain, system, "", max_tokens, None, None, None, caller, only)


def status() -> List[dict]:
    """Chain + health for admins (no secrets)."""
    now = time.monotonic()
    out = []
    for c in build_chain():
        cd = max(_cooldown.get(c.id, 0), _provider_cooldown.get(c.provider, 0))
        out.append({"model": c.id, "provider": c.provider, "healthy": cd <= now,
                    "retry_in_s": max(0, int(cd - now)) if cd > now else 0,
                    "last_error": _last_error.get(c.id)})
    return out


def providers_configured() -> List[str]:
    return sorted({c.provider for c in build_chain()})


def missing_providers() -> List[str]:
    """Known providers that have no API key and therefore cannot be used as a fallback."""
    have = {c.provider for c in build_chain()}
    try:
        names = list(PROVIDER_ORDER) + [n for n in _parse_compat_env() if n not in PROVIDER_ORDER]
    except Exception:  # noqa: BLE001
        names = list(PROVIDER_ORDER)
    return [n for n in names if n not in have]
