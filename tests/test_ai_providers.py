import json
import pytest

from app.services import ai_providers as ap
from app.services import ai_grading as g


_real_build = ap.build_chain          # the autouse fixture below replaces ap.build_chain


class RateLimitError(Exception):
    status_code = 429


@pytest.fixture(autouse=True)
def chain(monkeypatch):
    ap._cooldown.clear(); ap._last_error.clear()
    cands = [ap.Candidate("anthropic", "big", "k"), ap.Candidate("anthropic", "haiku", "k"),
             ap.Candidate("openai", "mini", "k")]
    monkeypatch.setattr(ap, "build_chain", lambda api_key=None, prefer_model=None, cfg=None: list(cands))
    monkeypatch.setattr(g, "build_chain", ap.build_chain)
    yield cands
    ap._cooldown.clear(); ap._last_error.clear()


def script(monkeypatch, behaviour):
    calls = []
    def fake(c, system, prompt, mt):
        calls.append(c.id)
        out = behaviour[c.id]
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(ap, "_call_sync", fake)
    return calls


def test_rate_limited_primary_falls_to_next(monkeypatch):
    calls = script(monkeypatch, {"anthropic:big": RateLimitError("429"), "anthropic:haiku": "hello", "openai:mini": "x"})
    text, used = ap.complete_text("hi")
    assert (text, used) == ("hello", "anthropic:haiku")
    # the broken model is skipped on the next request (cooling down)
    calls.clear()
    ap.complete_text("again")
    assert calls == ["anthropic:haiku"]


def test_malformed_json_moves_to_next_model(monkeypatch):
    good = json.dumps([{"body": "Q?", "question_type": "mcq"}])
    calls = script(monkeypatch, {"anthropic:big": "not json at all", "anthropic:haiku": "```json\n" + good + "\n```", "openai:mini": good})
    data, used = ap.complete_json("p", expect=list)
    assert used == "anthropic:haiku" and data[0]["body"] == "Q?"
    assert calls[:2] == ["anthropic:big", "anthropic:haiku"]


def test_all_failing_raises_and_cooling_models_are_last_resort(monkeypatch):
    script(monkeypatch, {k: RuntimeError("down") for k in ("anthropic:big", "anthropic:haiku", "openai:mini")})
    with pytest.raises(ap.AIUnavailable):
        ap.complete_text("x")
    # all cooling now; once one recovers the chain still tries them rather than giving up
    script(monkeypatch, {"anthropic:big": "back", "anthropic:haiku": "x", "openai:mini": "x"})
    assert ap.complete_text("x")[0] in ("back", "x")


def test_generate_questions_uses_fallback_and_filters(monkeypatch):
    qs = json.dumps([{"body": "  ", "question_type": "mcq"}, {"body": "Real?", "question_type": "true_false"}])
    script(monkeypatch, {"anthropic:big": RateLimitError("429"), "anthropic:haiku": "[]", "openai:mini": qs})
    out = g.generate_assessment_questions("Lesson", "quiz", 2)
    assert [q["body"] for q in out] == ["Real?"]   # empty answer from haiku also falls through


def test_grade_single_answer_total_failure_is_safe(monkeypatch):
    script(monkeypatch, {k: RuntimeError("x") for k in ("anthropic:big", "anthropic:haiku", "openai:mini")})
    r = g.grade_single_answer("Q", "A", 5)
    assert r["score"] == 0 and "manual" in r["feedback"].lower()


def test_grade_single_answer_clamps(monkeypatch):
    script(monkeypatch, {"anthropic:big": json.dumps({"score": 99, "feedback": "ok"}), "anthropic:haiku": "", "openai:mini": ""})
    assert g.grade_single_answer("Q", "A", 5)["score"] == 5


# ── Round 11: provider interleaving, account-level cool-down, independent use ──
class QuotaError(Exception):
    status_code = 429


def _env(monkeypatch, **kw):
    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "OPENROUTER_API_KEY",
              "AI_MODEL_CHAIN", "AI_MODELS_OPENAI", "AI_PROVIDER_ORDER", "AI_OPENAI_COMPAT", "MYHOST_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in kw.items():
        monkeypatch.setenv(k, v)


class _Cfg:
    class ai_config:
        openai_api_key = anthropic_api_key = google_api_key = model_chain = None
        default_model = "claude-x"


def test_chain_interleaves_providers_and_adds_extra_models(monkeypatch):
    _env(monkeypatch, OPENAI_API_KEY="o", GOOGLE_API_KEY="g", GROQ_API_KEY="q", ANTHROPIC_API_KEY="a")
    ids = [c.id for c in _real_build(cfg=_Cfg)]
    assert ids[:4] == ["anthropic:claude-x", "openai:gpt-4o-mini", "google:gemini-2.0-flash", "groq:llama-3.3-70b-versatile"]
    assert "openai:gpt-4.1-mini" in ids and "google:gemini-2.5-flash" in ids
    assert ids.index("anthropic:claude-haiku-4-5-20251001") < ids.index("openai:gpt-4.1-mini")   # 2nd tier after every provider's 1st


def test_only_one_provider_configured_still_tries_its_models(monkeypatch):
    _env(monkeypatch, OPENAI_API_KEY="o")
    assert [c.id for c in _real_build(cfg=_Cfg)] == ["openai:gpt-4o-mini", "openai:gpt-4.1-mini", "openai:gpt-4o"]


def test_env_overrides_and_custom_openai_compatible_host(monkeypatch):
    _env(monkeypatch, OPENAI_API_KEY="o", AI_MODELS_OPENAI="m1", MYHOST_KEY="k",
         AI_OPENAI_COMPAT="myhost|https://llm.example.com/v1|MYHOST_KEY|alpha,beta", AI_PROVIDER_ORDER="myhost,openai")
    chain = _real_build(cfg=_Cfg)
    assert [c.id for c in chain] == ["myhost:alpha", "openai:m1", "myhost:beta"]
    assert chain[0].base_url == "https://llm.example.com/v1"


def test_only_filter_selects_provider_or_exact_model(monkeypatch):
    _env(monkeypatch, OPENAI_API_KEY="o", GOOGLE_API_KEY="g")
    assert {c.provider for c in _real_build(cfg=_Cfg, only=["google"])} == {"google"}
    assert [c.id for c in _real_build(cfg=_Cfg, only=["openai:gpt-4o"])] == ["openai:gpt-4o"]


def test_out_of_credit_provider_is_skipped_for_all_its_models(monkeypatch):
    cands = [ap.Candidate("openai", "a", "k"), ap.Candidate("openai", "b", "k"), ap.Candidate("google", "g", "k")]
    monkeypatch.setattr(ap, "build_chain", lambda api_key=None, prefer_model=None, cfg=None: list(cands))
    ap._cooldown.clear(); ap._provider_cooldown.clear()
    calls = script(monkeypatch, {"openai:a": QuotaError("You have no credits remaining"), "openai:b": "x", "google:g": "gemini answer"})
    assert ap.complete_text("hi") == ("gemini answer", "google:g")
    assert calls == ["openai:a", "google:g"]                 # openai:b was never attempted
    calls.clear()
    assert ap.complete_text("again")[1] == "google:g" and calls == ["google:g"]
    ap._provider_cooldown.clear()


def test_run_only_restricts_and_reports_missing_provider(monkeypatch):
    cands = [ap.Candidate("openai", "a", "k"), ap.Candidate("google", "g", "k")]
    monkeypatch.setattr(ap, "build_chain", lambda api_key=None, prefer_model=None, cfg=None: list(cands))
    ap._cooldown.clear(); ap._provider_cooldown.clear()
    calls = script(monkeypatch, {"openai:a": "o", "google:g": "g"})
    assert ap.complete_text("x", only=["google"])[1] == "google:g" and calls == ["google:g"]
    with pytest.raises(ap.AIUnavailable):
        ap.complete_text("x", only=["anthropic"])


def test_prefixed_keys_and_missing_provider_hint(monkeypatch):
    for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEY", "APP_OPENAI_API_KEY", "APP_ANTHROPIC_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("APP_GEMINI_API_KEY", "g-key")
    monkeypatch.setenv("GROQ_API_KEY", "q-key")
    monkeypatch.setattr(ap, "build_chain", lambda *a, **k: _real_build(cfg=_Cfg))
    have = {c.provider for c in ap.build_chain()}
    assert {"google", "groq"} <= have
    assert "anthropic" in ap.missing_providers() and "google" not in ap.missing_providers()
