# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Regressions for names that were used but never defined (ruff F821)."""
import pytest

from app import middleware
from app.analysis import ai


@pytest.fixture(autouse=True)
def _fresh_limiter():
    middleware._store.clear()


def test_huggingface_url_is_defined_and_used(monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return [{"generated_text": '{"verdict": "fake"}'}]

    def fake_post(url, **kw):
        seen["url"] = url
        return Resp()

    monkeypatch.setattr(ai, "_http", type("H", (), {"post": staticmethod(fake_post)}))
    monkeypatch.setattr(ai, "_get_keys", lambda: {})
    monkeypatch.setattr(ai, "_parse_structured", lambda raw: {"ok": True})
    assert ai._call_huggingface("claim") == {"ok": True}
    assert seen["url"] == ai.HUGGINGFACE_URL.strip() and seen["url"].startswith("https://")


def test_ensemble_collects_a_success_without_name_error(monkeypatch):
    monkeypatch.setattr(ai, "_get_keys", lambda: {
        "gemini_proxy": "", "gemini": "", "groq": "k", "openrouter": "", "cerebras": ""})
    monkeypatch.setattr(ai.registry, "provider_available", lambda name: True)
    monkeypatch.setattr(ai, "_call_groq", lambda text: {"_model": "m"})
    successes, errors = ai._run_all_parallel("claim")
    assert [s["_source"] for s in successes] == ["groq"] and not errors


def test_ab_assign_works_for_an_anonymous_visitor(client):
    import json
    from app.models import ABTest
    from database import get_db
    from app.main import app
    db = next(app.dependency_overrides[get_db]())
    db.add(ABTest(name="exp-1", status="active",
                  variants=json.dumps({"control": {}, "treatment": {"x": 1}}),
                  traffic_split=json.dumps({"control": 0.5, "treatment": 0.5})))
    db.commit()
    first = client.get("/ab/assign")
    assert first.status_code == 200, first.text
    body = first.json()
    assert len(body) == 1 and body[0]["variant"] in ("control", "treatment")
    # stable on a second call (reads the stored assignment)
    assert client.get("/ab/assign").json() == body
