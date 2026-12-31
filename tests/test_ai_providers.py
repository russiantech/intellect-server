import json
import pytest

from app.services import ai_providers as ap
from app.services import ai_grading as g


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
