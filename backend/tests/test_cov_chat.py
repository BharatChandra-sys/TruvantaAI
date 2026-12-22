# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""analysis/chat.py: follow-up detection, claim-vs-chat detection and provider fallbacks."""
import pytest

from app.analysis import chat

HIST = [{"role": "user", "content": "The Moon is made of cheese"},
        {"role": "assistant", "content": "That is false."}]


# ── is_followup ─────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "why?", "Why is that false?", "what about the second source", "Are you sure?", "tell me more",
    "Is that true for children?", "and the other one?", "Who said that?", "explain", "Which source?",
])
def test_followups_are_recognised(text):
    assert chat.is_followup(text, HIST)


@pytest.mark.parametrize("text", [
    "This vaccine causes autism.", "The Eiffel Tower is in Berlin", "Paris is the capital of France",
    "", "   ", None,
])
def test_new_claims_are_not_followups(text):
    assert not chat.is_followup(text, HIST)


def test_followup_needs_an_earlier_assistant_message():
    assert not chat.is_followup("why?", [])
    assert not chat.is_followup("why?", None)
    assert not chat.is_followup("why?", [{"role": "user", "content": "hi"}])
    assert not chat.is_followup("why?", ["garbage", 5, None])


def test_long_text_is_never_a_followup():
    assert chat.is_followup(" ".join(["why"] * chat.FOLLOWUP_WORDS), HIST)
    assert not chat.is_followup(" ".join(["why"] * (chat.FOLLOWUP_WORDS + 1)), HIST)


def test_opener_must_be_a_whole_word():
    assert not chat.is_followup("Andorra is a country", HIST)       # starts with "and" but is not it
    assert not chat.is_followup("Understanding the market is hard", HIST)


def test_question_with_pronoun_but_no_question_mark_is_not_a_followup():
    assert chat.is_followup("is it safe?", HIST)
    assert not chat.is_followup("it is safe", HIST)


# ── quick responses ─────────────────────────────────────────

@pytest.mark.parametrize("text,needle", [("hi", "Hello"), ("  Hello!! ", "Hello"), ("THANKS", "welcome"),
                                         ("bye", "Goodbye"), ("who are you?", "TruvantaAI"), ("help", "fact-check")])
def test_quick_responses(text, needle):
    assert needle.lower() in chat._quick_response(text).lower()


@pytest.mark.parametrize("text", ["hi there, is the earth flat?", "hello world is a program", "", "helpful tips"])
def test_quick_response_must_match_the_whole_message(text):
    assert chat._quick_response(text) is None


def test_run_chat_quick_path_makes_no_model_call(monkeypatch):
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: pytest.fail("no provider should be called"))
    assert "Hello" in chat.run_chat("hi", [])


# ── is_claim tiers ──────────────────────────────────────────

def test_greeting_is_not_a_claim_and_skips_models(monkeypatch):
    monkeypatch.setattr(chat, "_tfidf_is_claim", lambda t: pytest.fail("tier 2 must not run"))
    assert chat.is_claim("hello") is False


def test_tfidf_answer_is_used_when_available(monkeypatch):
    monkeypatch.setattr(chat, "_tfidf_is_claim", lambda t: True)
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: pytest.fail("AI must not run"))
    assert chat.is_claim("The sky is green and everyone knows it") is True


def test_ai_fallback_parses_the_one_word_answer(monkeypatch):
    monkeypatch.setattr(chat, "_tfidf_is_claim", lambda t: None)
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": None, "minimax": None})
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: [("X", lambda: " Claim.\n")])
    assert chat.is_claim("some text here") is True
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: [("X", lambda: "other")])
    assert chat.is_claim("some text here") is False


def test_all_providers_failing_means_chat_not_claim(monkeypatch):
    monkeypatch.setattr(chat, "_tfidf_is_claim", lambda t: None)
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": None, "minimax": None})
    def boom(): raise RuntimeError("429")
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: [("A", boom), ("B", boom)])
    assert chat.is_claim("some text here") is False


def test_no_providers_configured_means_chat(monkeypatch):
    monkeypatch.setattr(chat, "_tfidf_is_claim", lambda t: None)
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": None, "minimax": None})
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: [])
    assert chat.is_claim("some text here") is False


def test_tfidf_rules_reject_questions_and_short_text(monkeypatch):
    from app.analysis import ml
    monkeypatch.setattr(ml, "_load_tfidf", lambda: True)
    monkeypatch.setattr(ml, "_model", object(), raising=False)
    monkeypatch.setattr(ml, "_vectorizer", object(), raising=False)
    assert chat._tfidf_is_claim("What is the capital of France today") is False
    assert chat._tfidf_is_claim("I think it is fine really") is False
    assert chat._tfidf_is_claim("too short") is False
    assert chat._tfidf_is_claim("The moon landing was staged by NASA?") is False


def test_tfidf_unavailable_or_crashing_returns_none(monkeypatch):
    from app.analysis import ml
    monkeypatch.setattr(ml, "_load_tfidf", lambda: False)
    assert chat._tfidf_is_claim("The moon landing was staged by NASA") is None
    monkeypatch.setattr(ml, "_load_tfidf", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert chat._tfidf_is_claim("The moon landing was staged by NASA") is None


def test_tfidf_confidence_threshold(monkeypatch):
    from app.analysis import ml

    class Vec:
        def transform(self, x): return x

    class Mod:
        def __init__(self, p): self.p = p
        def predict(self, X): return [1]
        def predict_proba(self, X): return [[1 - self.p, self.p]]
    monkeypatch.setattr(ml, "_load_tfidf", lambda: True)
    monkeypatch.setattr(ml, "_vectorizer", Vec(), raising=False)
    monkeypatch.setattr(ml, "_model", Mod(0.9), raising=False)
    assert chat._tfidf_is_claim("The moon landing was staged by NASA") is True
    monkeypatch.setattr(ml, "_model", Mod(0.55), raising=False)
    assert chat._tfidf_is_claim("The moon landing was staged by NASA") is False


# ── _first_success ──────────────────────────────────────────

def test_first_success_skips_failures_and_returns_the_working_one():
    def bad(): raise ValueError("down")
    assert chat._first_success([("bad", bad), ("ok", lambda: "answer")]) == "answer"


def test_first_success_reports_every_provider_error():
    def bad1(): raise ValueError("one down")
    def bad2(): raise ValueError("two down")
    with pytest.raises(RuntimeError) as e:
        chat._first_success([("A", bad1), ("B", bad2)])
    assert "A: one down" in str(e.value) and "B: two down" in str(e.value)


def test_first_success_with_no_providers():
    with pytest.raises(RuntimeError, match="No AI providers"):
        chat._first_success([])


def test_first_success_does_not_wait_for_a_slow_provider():
    import threading, time
    gate = threading.Event()
    t0 = time.monotonic()
    out = chat._first_success([("slow", lambda: gate.wait(3) or "slow"), ("fast", lambda: "fast")])
    gate.set()
    assert out == "fast" and time.monotonic() - t0 < 2


# ── run_chat ────────────────────────────────────────────────

def test_run_chat_sends_system_prompt_history_then_the_message(monkeypatch):
    seen = {}
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": None, "minimax": None})
    def reg(msgs, **k):
        seen["msgs"] = msgs
        return [("X", lambda: "reply")]
    monkeypatch.setattr(chat, "_registry_fns", reg)
    assert chat.run_chat("why is that false?", HIST) == "reply"
    m = seen["msgs"]
    assert m[0]["role"] == "system" and m[-1] == {"role": "user", "content": "why is that false?"}
    assert [x["content"] for x in m[1:-1]] == [h["content"] for h in HIST]


def test_run_chat_degrades_to_a_friendly_message_when_everything_fails(monkeypatch):
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": None, "minimax": None})
    monkeypatch.setattr(chat, "_registry_fns", lambda *a, **k: [])
    out = chat.run_chat("tell me about vaccines", [])
    assert "trouble connecting" in out and "Traceback" not in out


def test_call_openai_compat_raises_a_classifiable_error_on_http_failure(monkeypatch):
    class R:
        status_code = 429
        text = "quota exceeded " * 300
    monkeypatch.setattr(chat._http, "post", lambda *a, **k: R())
    with pytest.raises(chat.ModelCallError) as e:
        chat._call_openai_compat("http://x", "k", "m", [])
    assert "429" in str(e.value) or getattr(e.value, "status", 429) == 429


def test_call_openai_compat_returns_trimmed_text(monkeypatch):
    class R:
        status_code = 200
        def json(self): return {"choices": [{"message": {"content": "  hi \n"}}]}
    monkeypatch.setattr(chat._http, "post", lambda *a, **k: R())
    assert chat._call_openai_compat("http://x", "k", "m", []) == "hi"


def test_gemini_without_a_key_raises(monkeypatch):
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": "", "minimax": ""})
    with pytest.raises(ValueError):
        chat._call_gemini([{"role": "user", "content": "x"}])
    with pytest.raises(ValueError):
        chat._call_minimax_chat([{"role": "user", "content": "x"}])


def test_gemini_maps_roles_and_folds_the_system_prompt_into_the_first_user_turn(monkeypatch):
    sent = {}
    class R:
        def raise_for_status(self): pass
        def json(self): return {"candidates": [{"content": {"parts": [{"text": " ok "}]}}]}
    def post(url, **kw):
        sent["url"], sent["json"] = url, kw["json"]
        return R()
    monkeypatch.setattr(chat, "_get_keys", lambda: {"gemini": "KEY", "minimax": ""})
    monkeypatch.setattr("app.analysis.ai_config.discover_gemini_models", lambda k: ["g-1"])
    monkeypatch.setattr(chat._http, "post", post)
    out = chat._call_gemini([{"role": "system", "content": "SYS"}, {"role": "user", "content": "q"},
                             {"role": "assistant", "content": "a"}, {"role": "user", "content": "q2"}])
    assert out == "ok"
    roles = [c["role"] for c in sent["json"]["contents"]]
    assert roles == ["user", "model", "user"]
    assert sent["json"]["contents"][0]["parts"][0]["text"].startswith("SYS")
