# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""A user's own past checks: search, filter by verdict, export."""
import csv
import io
from datetime import datetime, timedelta

import pytest

from database import get_db
from app.auth import get_current_user
from app.main import app
from app.models import ClaimRecord, User


def _add(db, user_id, text, verdict, minutes_ago=0, confidence=0.9):
    db.add(ClaimRecord(user_id=user_id, claim_hash=str(abs(hash(text + str(user_id)))), claim_text=text,
                       verdict=verdict, confidence=confidence, created_at=datetime.utcnow() - timedelta(minutes=minutes_ago)))


@pytest.fixture()
def history(client):
    db = next(app.dependency_overrides[get_db]())
    _add(db, 1, "The Great Wall is visible from the Moon", "fake", 5)
    _add(db, 1, "Water boils at 100 C at sea level", "real", 4)
    _add(db, 1, "Vaccines cause autism", "fake", 3)
    _add(db, 1, "Is 100% pure juice healthy?", "uncertain", 2)
    _add(db, 1, "=HYPERLINK(\"http://evil.example\",\"click\")", "fake", 1)
    _add(db, 2, "Another user's private claim about the Moon", "fake", 1)
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: User(id=1, email="a@example.org", name="A")
    yield client
    db.close()


def _items(res):
    assert res.status_code == 200, res.text
    return [i["claim"] for i in res.json()["items"]]


def test_lists_only_my_checks_newest_first(history):
    items = _items(history.get("/history/checks"))
    assert len(items) == 5 and items[0].startswith("=HYPERLINK")
    assert not any("private" in i for i in items)


def test_filter_by_verdict(history):
    assert sorted(_items(history.get("/history/checks?verdict=real"))) == ["Water boils at 100 C at sea level"]
    assert len(_items(history.get("/history/checks?verdict=fake"))) == 3


def test_search_is_case_insensitive_and_scoped_to_me(history):
    assert _items(history.get("/history/checks?q=moon")) == ["The Great Wall is visible from the Moon"]


def test_percent_and_underscore_in_a_search_are_literal(history):
    assert _items(history.get("/history/checks?q=100%25")) == ["Is 100% pure juice healthy?"]
    assert _items(history.get("/history/checks?q=_")) == []


def test_total_and_paging(history):
    body = history.get("/history/checks?limit=2&offset=2").json()
    assert body["total"] == 5 and len(body["items"]) == 2


def test_bad_filters_are_rejected(history):
    assert history.get("/history/checks?verdict=maybe").status_code == 422
    assert history.get("/history/checks?limit=999").status_code == 422


def test_export_is_a_csv_that_cannot_run_formulas(history):
    res = history.get("/history/checks/export?verdict=fake")
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/csv")
    assert "attachment" in res.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(res.text)))
    assert rows[0] == ["checked_at", "verdict", "confidence", "claim"] and len(rows) == 4
    assert any(r[3].startswith("'=HYPERLINK") for r in rows[1:])
    assert not any(r[3].startswith("=") for r in rows[1:])


def test_signed_out_is_refused(client):
    assert client.get("/history/checks").status_code in (401, 403)
    assert client.get("/history/checks/export").status_code in (401, 403)
