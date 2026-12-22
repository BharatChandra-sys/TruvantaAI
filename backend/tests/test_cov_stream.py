# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""POST /check/stream: input limits, tokens, the SSE event sequence and failure paths."""
import json
import uuid

import pytest

from app import auth, middleware, trial
from app.auth import create_token
from app.cache import cache
from app.routes import stream_routes

PASSAGE = {"kind": "reference", "title": "Sun", "url": "https://en.wikipedia.org/wiki/Sun",
           "source": "Wikipedia", "text": "The Sun", "rating": "", "low_trust": False}
FACTCHECK = {"kind": "fact_check", "title": "Moon claim", "url": "https://fc.example/a",
             "source": "FC", "text": "Moon", "rating": "False", "low_trust": False}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    middleware._store.clear()
    monkeypatch.setattr(trial, "_day", None)
    monkeypatch.setenv("TRIAL_CHECKS_PER_IP", "3")
    monkeypatch.setenv("TRIAL_CHECKS_PER_DAY", "150")
    monkeypatch.setattr(stream_routes, "_persist", lambda *a, **k: None)
    yield
    middleware._store.clear()


def _events(text):
    """Parse an SSE body into [(event, data)], failing on any malformed frame."""
    out = []
    for frame in text.split("\n\n"):
        if not frame.strip():
            continue
        lines = frame.split("\n")
        assert lines[0].startswith("event: "), frame
        assert lines[1].startswith("data: "), frame
        out.append((lines[0][7:], json.loads(lines[1][6:])))
    return out


def _stub_pipeline(monkeypatch, passages=(), grounded=None, knowledge=None, search=None):
    import app.analysis.ai as ai
    import app.analysis.search as srch
    monkeypatch.setattr(srch, "iter_search",
                        search or (lambda text: iter([("found", list(passages)), ("done", list(passages))] if passages
                                                       else [("done", [])])))
    monkeypatch.setattr(srch, "factcheck_verdict", lambda text, p: None)
    monkeypatch.setattr(ai, "run_grounded_analysis", lambda c, p: grounded)
    monkeypatch.setattr(ai, "run_knowledge_analysis", lambda c: knowledge)
    monkeypatch.setattr("app.retrieval.memory.lookup", lambda t: {"instant": None, "passages": []})
    monkeypatch.setattr("app.analysis.multilingual.normalize_claim", lambda t: (t, "English", False))


def _claim():
    return f"The Sun is a star number {uuid.uuid4().hex[:8]} in our galaxy."


# ── request validation ──────────────────────────────────────

def test_message_over_2000_chars_is_rejected(client):
    res = client.post("/check/stream", json={"message": "a" * 2001})
    assert res.status_code == 400 and "too long" in res.json()["detail"].lower()


def test_message_of_exactly_2000_chars_is_accepted(client, monkeypatch):
    monkeypatch.setattr(stream_routes, "_run", lambda c, u, fresh=False: iter([stream_routes._sse("done", {"ms": 0})]))
    res = client.post("/check/stream", json={"message": "The earth is round. " * 100})
    assert len("The earth is round. " * 100) <= 2000
    assert res.status_code == 200


@pytest.mark.parametrize("body", [{}, {"message": None}, {"message": 5}, {"message": ""}, {"message": "   "},
                                  {"message": "<b></b>"}])
def test_empty_or_wrong_typed_message_is_422(client, body):
    assert client.post("/check/stream", json=body).status_code == 422


def test_html_tags_are_stripped_before_the_claim_is_checked(client, monkeypatch):
    seen = []
    monkeypatch.setattr(stream_routes, "_run",
                        lambda c, u, fresh=False: seen.append(c) or iter([stream_routes._sse("done", {"ms": 0})]))
    client.post("/check/stream", json={"message": "<script>x</script>The Great Wall is visible from the Moon."})
    assert seen and "<" not in seen[0]


def test_not_claim_response_is_valid_sse_with_a_reason(client):
    res = client.post("/check/stream", json={"message": "lol"})
    assert res.headers["content-type"].startswith("text/event-stream")
    assert res.headers["cache-control"] == "no-cache"
    ev = _events(res.text)
    assert [e for e, _ in ev] == ["not_claim", "done"] and ev[0][1]["reason"]


# ── tokens ──────────────────────────────────────────────────

def test_expired_token_is_refused(client):
    from datetime import timedelta
    tok = auth.create_access_token({"sub": "1"}, timedelta(minutes=-5))
    res = client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."},
                      headers={"Authorization": f"Bearer {tok}"})
    assert res.status_code == 401 and "expired" in res.json()["detail"].lower()


def test_token_signed_with_another_secret_is_refused(client):
    from jose import jwt
    tok = jwt.encode({"sub": "1"}, "not-the-secret", algorithm="HS256")
    res = client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."},
                      headers={"Authorization": f"Bearer {tok}"})
    assert res.status_code == 401


def test_token_without_a_numeric_subject_is_refused(client):
    for sub in (None, "abc"):
        tok = auth.create_access_token({"sub": sub} if sub else {"x": 1})
        res = client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."},
                          headers={"Authorization": f"Bearer {tok}"})
        assert res.status_code == 401, sub


def test_token_for_a_deleted_user_is_refused(client, monkeypatch):
    import database
    from app.main import app
    gen = app.dependency_overrides[database.get_db]
    monkeypatch.setattr(database, "SessionLocal", lambda: next(gen()))   # the test's in-memory DB
    monkeypatch.setattr(auth, "_confirmed_users", {})
    tok = create_token(987654)          # no such user in the database
    res = client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."},
                      headers={"Authorization": f"Bearer {tok}"})
    assert res.status_code == 401


def test_signed_in_user_does_not_spend_a_trial_check(client, monkeypatch):
    monkeypatch.setitem(auth._confirmed_users, 4242, 10 ** 12)    # account already confirmed
    monkeypatch.setattr(stream_routes, "_run",
                        lambda c, u, fresh=False: iter([stream_routes._sse("verdict", {"user": u})]))
    tok = create_token(4242)
    for _ in range(5):
        res = client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."},
                          headers={"Authorization": f"Bearer {tok}"})
        assert res.status_code == 200 and _events(res.text)[0][1]["user"] == 4242


def test_rate_limit_stops_the_16th_check_in_a_minute(client, monkeypatch):
    monkeypatch.setitem(auth._confirmed_users, 4243, 10 ** 12)
    monkeypatch.setattr(stream_routes, "_run", lambda c, u, fresh=False: iter([stream_routes._sse("done", {"ms": 0})]))
    h = {"Authorization": f"Bearer {create_token(4243)}"}
    codes = [client.post("/check/stream", json={"message": "The Earth orbits the Sun every year."}, headers=h).status_code
             for _ in range(16)]
    assert codes[:15] == [200] * 15 and codes[15] == 429


def test_fresh_is_honoured_only_for_signed_in_users_when_enabled(client, monkeypatch):
    seen = []
    monkeypatch.setattr(stream_routes, "_run",
                        lambda c, u, fresh=False: seen.append(fresh) or iter([stream_routes._sse("done", {"ms": 0})]))
    monkeypatch.setitem(auth._confirmed_users, 4244, 10 ** 12)
    h = {"Authorization": f"Bearer {create_token(4244)}"}
    body = {"message": "The Earth orbits the Sun every year.", "fresh": True}
    monkeypatch.setattr(stream_routes, "ALLOW_FRESH", False)
    client.post("/check/stream", json=body, headers=h)
    monkeypatch.setattr(stream_routes, "ALLOW_FRESH", True)
    client.post("/check/stream", json=body, headers=h)
    assert seen == [False, True]


# ── the event sequence from _run ────────────────────────────

def test_full_sequence_is_start_sources_judging_verdict_done(monkeypatch):
    grounded = {"verdict": "real", "confidence": 0.9, "explanation": "Yes [1].", "stances": {1: "support"},
                "ai_score": 0.1, "model": "m"}
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded)
    names = [e for e, _ in map(lambda s: _events(s)[0], stream_routes._run(_claim(), None))]
    assert names[0] == "start" and names[-1] == "done"
    assert names.index("sources") < names.index("judging") < names.index("verdict") < names.index("done")
    assert "error" not in names


def test_verdict_event_carries_the_contract_the_card_needs(monkeypatch):
    grounded = {"verdict": "real", "confidence": 0.9, "explanation": "Yes [1].", "stances": {1: "support"},
                "ai_score": 0.1, "model": "m"}
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded)
    v = next(d for e, d in (_events(s)[0] for s in stream_routes._run(_claim(), None)) if e == "verdict")
    for key in ("verdict", "confidence", "explanation", "evidence_articles", "evidence_score", "ai_score",
                "grounded", "basis", "is_claim"):
        assert key in v, key
    assert v["verdict"] in ("real", "fake", "uncertain") and 0.0 <= v["confidence"] <= 1.0


def test_confidence_is_clamped_into_the_documented_range(monkeypatch):
    for raw, lo, hi in ((5.0, 0.97, 0.97), (0.01, 0.55, 0.55)):
        grounded = {"verdict": "fake", "confidence": raw, "explanation": "No [1].", "stances": {1: "refute"},
                    "ai_score": 0.9, "model": "m"}
        _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded)
        v = next(d for e, d in (_events(s)[0] for s in stream_routes._run(_claim(), None)) if e == "verdict")
        assert lo <= v["confidence"] <= hi


def test_first_fact_check_is_announced_once_with_a_stance(monkeypatch):
    def search(text):
        yield "found", [FACTCHECK]
        yield "found", [dict(FACTCHECK, url="https://fc.example/b")]
        yield "done", [FACTCHECK]
    _stub_pipeline(monkeypatch, passages=[FACTCHECK], grounded=None, search=search)
    evs = [_events(s)[0] for s in stream_routes._run(_claim(), None)]
    fcs = [d for e, d in evs if e == "factcheck"]
    assert len(fcs) == 1 and fcs[0]["stance"] and fcs[0]["rating"] == "False"


def test_sources_events_hide_internal_fields(monkeypatch):
    _stub_pipeline(monkeypatch, passages=[dict(PASSAGE, text="SECRET BODY", embedding=[1, 2])], grounded=None)
    for s in stream_routes._run(_claim(), None):
        e, d = _events(s)[0]
        if e == "sources":
            for item in d["items"]:
                assert "text" not in item and "embedding" not in item


def test_no_sources_and_no_model_is_uncertain_not_a_guess(monkeypatch):
    _stub_pipeline(monkeypatch, passages=[], grounded=None, knowledge=None)
    v = next(d for e, d in (_events(s)[0] for s in stream_routes._run(_claim(), None)) if e == "verdict")
    assert v["verdict"] == "uncertain" and v["confidence"] == 0.5 and v["grounded"] is False


def test_search_crash_becomes_an_error_event_not_an_exception(monkeypatch):
    def boom(text):
        raise RuntimeError("search down")
        yield
    _stub_pipeline(monkeypatch, search=boom)
    evs = [_events(s)[0] for s in stream_routes._run(_claim(), None)]
    assert evs[-1][0] == "error" and "failed" in evs[-1][1]["message"].lower()
    assert "search down" not in json.dumps(evs)          # internals aren't leaked to the client


def test_model_exception_falls_back_to_a_verdict_without_error(monkeypatch):
    import app.analysis.ai as ai
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=None)

    def boom(c, p):
        raise RuntimeError("provider 500")
    monkeypatch.setattr(ai, "run_grounded_analysis", boom)
    names = [_events(s)[0][0] for s in stream_routes._run(_claim(), None)]
    assert "verdict" in names and "error" not in names and names[-1] == "done"


def test_model_timeout_still_ends_with_verdict_and_done(monkeypatch):
    import time
    import app.analysis.ai as ai
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=None)
    monkeypatch.setattr(stream_routes, "_MODEL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(ai, "run_grounded_analysis", lambda c, p: time.sleep(1.0))
    names = [_events(s)[0][0] for s in stream_routes._run(_claim(), None)]
    assert names[-2:] == ["verdict", "done"]


def test_memory_lookup_failure_does_not_break_the_check(monkeypatch):
    grounded = {"verdict": "real", "confidence": 0.8, "explanation": "Yes [1].", "stances": {1: "support"},
                "ai_score": 0.1, "model": "m"}
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded)

    def boom(t):
        raise RuntimeError("pgvector down")
    monkeypatch.setattr("app.retrieval.memory.lookup", boom)
    names = [_events(s)[0][0] for s in stream_routes._run(_claim(), None)]
    assert "verdict" in names and "error" not in names


def test_instant_memory_answer_skips_search_and_model(monkeypatch):
    import app.analysis.search as srch
    _stub_pipeline(monkeypatch)
    hit = {"verdict": "fake", "confidence": 0.95, "explanation": "Known.", "basis": "sources",
           "evidence_articles": [PASSAGE]}
    monkeypatch.setattr("app.retrieval.memory.lookup", lambda t: {"instant": hit, "passages": []})

    def no_search(text):
        raise AssertionError("search must not run")
        yield
    monkeypatch.setattr(srch, "iter_search", no_search)
    evs = [_events(s)[0] for s in stream_routes._run(_claim(), None)]
    assert [e for e, _ in evs] == ["start", "sources", "verdict", "done"]
    assert evs[2][1]["verdict"] == "fake" and evs[2][1]["is_claim"] is True


def test_cached_verdict_is_replayed_and_flagged(monkeypatch):
    claim = _claim()
    key = "stream:" + __import__("hashlib").sha256(" ".join(claim.lower().split()).encode()).hexdigest()
    cache.set(key, {"verdict": "real", "confidence": 0.9, "evidence_articles": [PASSAGE]}, 60)
    evs = [_events(s)[0] for s in stream_routes._run("  " + claim.upper() + "  ", None)]
    # same claim ignoring case and spacing: served from cache
    assert [e for e, _ in evs] == ["start", "sources", "verdict", "done"] and evs[2][1]["cached"] is True


def test_fresh_bypasses_the_cache(monkeypatch):
    claim = _claim()
    key = "stream:" + __import__("hashlib").sha256(" ".join(claim.lower().split()).encode()).hexdigest()
    cache.set(key, {"verdict": "real", "confidence": 0.9, "evidence_articles": []}, 60)
    _stub_pipeline(monkeypatch, passages=[], grounded=None)
    v = next(d for e, d in (_events(s)[0] for s in stream_routes._run(claim, None, fresh=True)) if e == "verdict")
    assert not v.get("cached") and v["verdict"] == "uncertain"


def test_uncertain_result_is_cached_only_briefly_and_settled_for_a_day(monkeypatch):
    ttls = []
    real_set = cache.set
    monkeypatch.setattr(stream_routes.cache, "set", lambda k, v, ttl=0: ttls.append((k, v["verdict"], ttl)) or True)
    grounded = {"verdict": "fake", "confidence": 0.9, "explanation": "No [1].", "stances": {1: "refute"},
                "ai_score": 0.9, "model": "m"}
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded)
    list(stream_routes._run(_claim(), None))
    assert ttls and ttls[-1][1] == "fake" and ttls[-1][2] == stream_routes.DECIDED_CACHE_TTL
    ttls.clear()
    grounded = dict(grounded, verdict="uncertain", stances={1: "support"})
    _stub_pipeline(monkeypatch, passages=[PASSAGE], grounded=grounded, knowledge=None)
    list(stream_routes._run(_claim(), None))
    assert all(t[2] == stream_routes.STREAM_CACHE_TTL for t in ttls if t[1] == "uncertain")


def test_verdict_from_score_boundaries():
    f = stream_routes._verdict_from_score
    assert f(None) == ("uncertain", 0.5)
    assert f(0.6)[0] == "fake" and f(0.4)[0] == "real" and f(0.5) == ("uncertain", 0.5)
    assert f(1.0) == ("fake", 0.9) and f(0.0) == ("real", 0.9)


def test_sse_encodes_unicode_and_stays_one_frame():
    frame = stream_routes._sse("verdict", {"t": "नमस्ते\nline2"})
    assert frame.count("\n\n") == 1 and frame.endswith("\n\n")
    assert json.loads(frame.split("data: ", 1)[1])["t"] == "नमस्ते\nline2"
