# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Visitors get a few free checks; text that isn't a claim never reaches search."""
import pytest

from app import middleware, trial
from app.analysis.claim_gate import not_a_claim_reason
from app.routes import stream_routes

CLAIM = {"message": "The Great Wall of China is visible from the Moon."}


@pytest.fixture(autouse=True)
def _fresh_trial(monkeypatch):
    middleware._store.clear()    # the per-minute limiter's counts would otherwise carry over between tests
    monkeypatch.setattr(trial, "_day", None)
    monkeypatch.setenv("TRIAL_CHECKS_PER_IP", "3")
    monkeypatch.setenv("TRIAL_CHECKS_PER_DAY", "150")
    seen = []
    def fake_run(claim, user_id, fresh=False):
        seen.append((claim, user_id, fresh))
        yield 'event: verdict\ndata: {"verdict": "fake"}\n\n'
    monkeypatch.setattr(stream_routes, "_run", fake_run)
    return seen


def test_visitor_gets_a_few_checks_then_is_asked_to_sign_in(client):
    codes = [client.post("/check/stream", json=CLAIM).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 401, 401]
    assert client.post("/check/stream", json=CLAIM).json()["detail"] == "free_checks_used"


def test_the_daily_pool_caps_all_visitors_together(client, monkeypatch):
    monkeypatch.setenv("TRIAL_CHECKS_PER_DAY", "2")
    # a different address each time, as someone faking X-Forwarded-For would
    codes = [client.post("/check/stream", json=CLAIM, headers={"X-Forwarded-For": f"8.8.8.{i}"}).status_code
             for i in range(5)]
    assert codes == [200, 200, 401, 401, 401]


def test_trial_can_be_switched_off(client, monkeypatch):
    monkeypatch.setenv("TRIAL_CHECKS_PER_IP", "0")
    assert client.post("/check/stream", json=CLAIM).status_code == 401


def test_a_bad_token_is_refused_not_treated_as_a_visitor(client):
    res = client.post("/check/stream", json=CLAIM, headers={"Authorization": "Bearer made-up"})
    assert res.status_code == 401


def test_visitors_cannot_force_a_fresh_check(client, _fresh_trial, monkeypatch):
    monkeypatch.setattr(stream_routes, "ALLOW_FRESH", True)
    client.post("/check/stream", json={**CLAIM, "fresh": True})
    assert _fresh_trial[0][1] is None and _fresh_trial[0][2] is False


@pytest.mark.parametrize("text", ["lol", "https://example.com/a", "hello", "???", "What is the capital of France?"])
def test_non_claims_get_an_explanation_and_cost_nothing(client, _fresh_trial, text):
    res = client.post("/check/stream", json={"message": text})
    assert res.status_code == 200 and "event: not_claim" in res.text
    assert _fresh_trial == []                                   # nothing was searched
    assert client.post("/check/stream", json=CLAIM).status_code == 200   # trial untouched


@pytest.mark.parametrize("text", [
    "Is the Great Wall of China visible from space?",     # yes/no questions are checkable
    "I think vaccines cause autism.",                      # an opinion wrapped around a claim
    "COVID 5G",                                            # short, but has a number
    "Water boils at 100 degrees Celsius at sea level.",
    "The earth is flat",
])
def test_things_that_may_be_claims_still_go_through(text):
    assert not_a_claim_reason(text) is None


def test_reasons_are_readable():
    assert "question" in not_a_claim_reason("Why is the sky blue?")
    assert "link" in not_a_claim_reason("www.example.com")
    assert "short" in not_a_claim_reason("Paris France")
