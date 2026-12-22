# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Chat sessions and messages: ownership, paging, titles and stored evidence."""
import json
from datetime import datetime, timedelta

import pytest

from app import middleware
from app.auth import create_token, get_current_user
from app.main import app
from app.models import ChatMessage, ChatSession, User
from app.routes.history_routes import _compact_articles, _csv_cell, _msg_dict, save_message
from database import get_db


@pytest.fixture(autouse=True)
def _limiter():
    middleware._store.clear()
    yield
    middleware._store.clear()


@pytest.fixture()
def world(client):
    db = next(app.dependency_overrides[get_db]())
    a = User(email="a@example.org", name="A")
    b = User(email="b@example.org", name="B")
    db.add_all([a, b])
    db.commit()
    sa = ChatSession(user_id=a.id, title="A chat")
    sb = ChatSession(user_id=b.id, title="B secret chat")
    db.add_all([sa, sb])
    db.commit()
    db.add(ChatMessage(session_id=sb.id, role="user", content="B's private question"))
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: a
    yield client, db, a, b, sa, sb
    db.close()


def test_listing_shows_only_my_sessions(world):
    client, db, a, b, sa, sb = world
    body = client.get("/history/sessions").json()
    assert [s["id"] for s in body["sessions"]] == [sa.id] and body["total"] == 1


def test_another_users_session_is_a_404_for_every_verb(world):
    client, db, a, b, sa, sb = world
    assert client.get(f"/history/sessions/{sb.id}/messages").status_code == 404
    assert client.delete(f"/history/sessions/{sb.id}").status_code == 404
    assert client.patch(f"/history/sessions/{sb.id}/title", json={"title": "hacked"}).status_code == 404
    db.refresh(sb)
    assert sb.title == "B secret chat" and db.query(ChatSession).filter_by(id=sb.id).count() == 1


def test_missing_session_is_404(world):
    client = world[0]
    assert client.get("/history/sessions/99999/messages").status_code == 404


def test_non_integer_session_id_is_422(world):
    assert world[0].get("/history/sessions/abc/messages").status_code == 422


def test_create_rename_delete_roundtrip(world):
    client, db, a, *_ = world
    sid = client.post("/history/sessions").json()["id"]
    assert client.patch(f"/history/sessions/{sid}/title", json={"title": "t" * 200}).json()["title"] == "t" * 80
    assert client.delete(f"/history/sessions/{sid}").json() == {"ok": True}
    assert client.get(f"/history/sessions/{sid}/messages").status_code == 404


def test_rename_without_a_title_keeps_the_old_one(world):
    client, db, a, b, sa, sb = world
    assert client.patch(f"/history/sessions/{sa.id}/title", json={}).json()["title"] == "A chat"


@pytest.mark.xfail(strict=True, reason="BUG: history_routes.rename_session takes a bare dict, so {\"title\": 123} raises TypeError (HTTP 500) instead of 4xx")
def test_rename_with_a_non_string_title_is_rejected_cleanly(world):
    client, db, a, b, sa, sb = world
    res = client.patch(f"/history/sessions/{sa.id}/title", json={"title": 12345})
    assert res.status_code in (400, 422)


def test_deleting_a_session_deletes_its_messages(world):
    client, db, a, b, sa, sb = world
    save_message(db, sa.id, "user", "hello there")
    client.delete(f"/history/sessions/{sa.id}")
    assert db.query(ChatMessage).filter_by(session_id=sa.id).count() == 0


def test_bulk_delete_only_removes_my_sessions(world):
    client, db, a, b, sa, sb = world
    res = client.post("/history/sessions/bulk-delete", json={"session_ids": [sa.id, sb.id, 4040]})
    assert res.json() == {"deleted": 1}
    assert db.query(ChatSession).filter_by(id=sb.id).count() == 1


def test_bulk_delete_with_nothing(world):
    client = world[0]
    assert client.post("/history/sessions/bulk-delete", json={}).json() == {"deleted": 0}
    assert client.post("/history/sessions/bulk-delete", json={"session_ids": []}).json() == {"deleted": 0}


@pytest.mark.xfail(strict=True, reason="BUG: history_routes.bulk_delete_sessions takes a bare dict, so {\"session_ids\": \"1\"} raises ArgumentError (HTTP 500) instead of 4xx")
def test_bulk_delete_with_a_non_list(world):
    client = world[0]
    assert client.post("/history/sessions/bulk-delete", json={"session_ids": "1"}).status_code in (200, 400, 422)


def test_session_paging_is_capped_at_100(world):
    client, db, a, *_ = world
    for i in range(105):
        db.add(ChatSession(user_id=a.id, title=f"s{i}"))
    db.commit()
    body = client.get("/history/sessions?limit=5000").json()
    assert len(body["sessions"]) == 100 and body["limit"] == 100 and body["total"] == 106
    assert len(client.get("/history/sessions?limit=3&offset=2").json()["sessions"]) == 3


def test_negative_paging_values_do_not_crash(world):
    client = world[0]
    assert client.get("/history/sessions?limit=-1").status_code in (200, 422)
    assert client.get("/history/sessions?offset=-5").status_code in (200, 422)


def test_messages_come_back_in_order_and_are_paged(world):
    client, db, a, b, sa, sb = world
    base = datetime.utcnow()
    for i in range(5):
        db.add(ChatMessage(session_id=sa.id, role="user", content=f"m{i}", created_at=base + timedelta(seconds=i)))
    db.commit()
    body = client.get(f"/history/sessions/{sa.id}/messages?limit=2&offset=1").json()
    assert [m["content"] for m in body["messages"]] == ["m1", "m2"] and body["total"] == 5
    assert len(client.get(f"/history/sessions/{sa.id}/messages?limit=99999").json()["messages"]) == 5


def test_first_user_message_titles_the_session_once(world):
    client, db, a, b, sa, sb = world
    sid = client.post("/history/sessions").json()["id"]
    save_message(db, sid, "assistant", "ignored for title")
    assert db.get(ChatSession, sid).title == "New Chat"
    save_message(db, sid, "user", "x" * 100)
    assert db.get(ChatSession, sid).title == "x" * 60
    save_message(db, sid, "user", "second message")
    assert db.get(ChatSession, sid).title == "x" * 60


def test_title_override_wins_for_uploads(world):
    client, db, a, b, sa, sb = world
    sid = client.post("/history/sessions").json()["id"]
    save_message(db, sid, "user", "content", {"title_override": "report.pdf"})
    assert db.get(ChatSession, sid).title == "report.pdf"


def test_save_message_stores_a_verdict_and_keeps_article_objects(world):
    client, db, a, b, sa, sb = world
    arts = [{"url": "https://e.org/1", "title": "T", "source": "e.org", "stance": "support", "junk": object()}]
    m = save_message(db, sa.id, "assistant", "It is false", {"is_claim": True, "verdict": "fake", "confidence": 0.9,
                                                              "evidence_articles": arts})
    d = _msg_dict(m)
    assert d["verdict"] == "fake" and d["is_claim"] is True
    assert d["evidence"] == ["https://e.org/1"] and d["evidence_articles"][0]["title"] == "T"
    assert "junk" not in d["evidence_articles"][0]


def test_compact_articles_limits_and_filters():
    arts = [{"url": f"https://e.org/{i}", "title": "t"} for i in range(20)] + [{"title": "no url"}, "str", None]
    out = _compact_articles(arts)
    assert len(out) == 8 and all("url" in a for a in out)
    assert _compact_articles(None) == [] and _compact_articles([{"url": "u", "title": {"x": 1}}]) == [{"url": "u"}]


def test_msg_dict_survives_corrupt_evidence_json(world):
    client, db, a, b, sa, sb = world
    m = ChatMessage(session_id=sa.id, role="assistant", content="x", evidence="{not json", created_at=datetime.utcnow())
    db.add(m); db.commit()
    assert _msg_dict(m)["evidence"] == []
    m.evidence = json.dumps(["http://a", {"url": "http://b"}, {"no": "url"}, ""])
    d = _msg_dict(m)
    assert d["evidence"] == ["http://a", "http://b"] and len(d["evidence_articles"]) == 2


@pytest.mark.parametrize("raw,expected", [("=1+1", "'=1+1"), ("+1", "'+1"), ("-1", "'-1"), ("@x", "'@x"),
                                          ("\tx", "'\tx"), ("\rx", "'\rx"), ("safe", "safe"), (None, ""), (0, "0")])
def test_csv_formula_injection_is_neutralised(raw, expected):
    assert _csv_cell(raw) == expected


def test_history_requires_sign_in(client):
    app.dependency_overrides.pop(get_current_user, None)
    for path in ("/history/sessions", "/history/checks", "/history/checks/export", "/history/sessions/1/messages"):
        assert client.get(path).status_code in (401, 403), path


def test_checks_validation(world):
    client = world[0]
    assert client.get("/history/checks?verdict=maybe").status_code == 422
    assert client.get("/history/checks?limit=0").status_code == 422
    assert client.get("/history/checks?limit=201").status_code == 422
    assert client.get("/history/checks?offset=-1").status_code == 422
    assert client.get("/history/checks?q=" + "x" * 101).status_code == 422


def test_export_has_header_and_neutralises_formulas(world):
    client, db, a, *_ = world
    from app.models import ClaimRecord
    db.add(ClaimRecord(user_id=a.id, claim_hash="h", claim_text="=cmd|' /C calc'!A0", verdict="fake", confidence=0.8,
                       created_at=datetime.utcnow()))
    db.commit()
    res = client.get("/history/checks/export")
    assert res.headers["content-type"].startswith("text/csv")
    lines = res.text.strip().splitlines()
    assert lines[0] == "checked_at,verdict,confidence,claim" and "'=cmd" in lines[1]
