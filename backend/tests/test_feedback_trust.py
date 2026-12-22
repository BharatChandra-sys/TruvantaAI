# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""POST /feedback must not let one caller steer the model that retraining produces."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database import Base, get_db
from app.analysis import feedback_trust as ft
from app.auth import get_current_user
from app.main import app
from app.models import User, UserFeedback

CLAIM = "The moon landing in 1969 was staged in a film studio."


# ── the endpoint ─────────────────────────────────────────────

@pytest.fixture()
def signed_in(client, monkeypatch):
    monkeypatch.setattr("app.analysis.continuous_learning.maybe_retrain",
                        lambda db: {"triggered": False})
    app.dependency_overrides[get_current_user] = lambda: User(id=7, email="a@example.org", name="A")
    return client


def _rows():
    db = next(app.dependency_overrides[get_db]())
    try:
        return db.query(UserFeedback).all()
    finally:
        db.close()


def _body(**kw):
    return {"claim_text": CLAIM, "predicted": "real", "actual": "fake", **kw}


def test_anonymous_feedback_is_refused_and_stores_nothing(client):
    res = client.post("/feedback", json=_body())
    assert res.status_code in (401, 403)
    assert _rows() == []


def test_signed_in_feedback_is_stored_with_the_account(signed_in):
    assert signed_in.post("/feedback", json=_body()).status_code == 200
    (row,) = _rows()
    assert row.user_id == 7 and row.source == "user" and row.actual == "fake"


def test_repeat_vote_replaces_the_old_one(signed_in):
    signed_in.post("/feedback", json=_body(actual="fake"))
    signed_in.post("/feedback", json=_body(actual="real", predicted="fake"))
    (row,) = _rows()
    assert (row.predicted, row.actual) == ("fake", "real")


def test_one_account_cannot_file_unlimited_corrections(signed_in, monkeypatch):
    # The per-minute rate limiter would answer first at the real cap of 30.
    monkeypatch.setattr("app.api._FEEDBACK_PER_DAY", 5)
    codes = [signed_in.post("/feedback", json=_body(claim_text=f"Claim number {i} is false.")).status_code
             for i in range(8)]
    assert codes.count(200) == 5 and codes.count(429) == 3
    assert len(_rows()) == 5


@pytest.mark.parametrize("patch", [
    {"actual": "uncertain"}, {"predicted": "maybe"}, {"claim_text": "short"},
    {"claim_text": "x" * 1001}, {"confidence": 7},
])
def test_bad_input_is_rejected(signed_in, patch):
    assert signed_in.post("/feedback", json=_body(**patch)).status_code in (400, 422)


# ── which rows may train ─────────────────────────────────────

@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _user(db, uid, age_hours=500):
    db.add(User(id=uid, email=f"u{uid}@example.org", created_at=datetime.utcnow() - timedelta(hours=age_hours)))
    db.commit()


def _vote(db, uid, actual="fake", text=CLAIM, source="user", predicted="real", hours_ago=0):
    db.add(UserFeedback(user_id=uid, claim_text=text, predicted=predicted, actual=actual,
                        source=source, created_at=datetime.utcnow() - timedelta(hours=hours_ago)))
    db.commit()


def test_one_account_spamming_never_trains(db):
    _user(db, 1)
    for i in range(500):
        _vote(db, 1, text=f"Made up claim {i} that is entirely false.")
    assert ft.trusted_count(db) == 0


def test_two_accounts_are_not_enough(db):
    for uid in (1, 2):
        _user(db, uid); _vote(db, uid)
    assert ft.trusted_count(db) == 0


def test_three_agreeing_accounts_count_once(db):
    for uid in (1, 2, 3):
        _user(db, uid); _vote(db, uid)
    (row,) = ft.trusted_corrections(db)
    assert row["label"] == 1 and row["source"] == "user"


def test_same_claim_with_different_spacing_and_case_is_one_claim(db):
    for uid, text in ((1, CLAIM), (2, CLAIM.upper()), (3, "  " + CLAIM.replace(" ", "  "))):
        _user(db, uid); _vote(db, uid, text=text)
    assert ft.trusted_count(db) == 1


def test_a_split_vote_decides_nothing(db):
    for uid, actual in ((1, "fake"), (2, "fake"), (3, "real")):
        _user(db, uid); _vote(db, uid, actual=actual, predicted="uncertain")
    assert ft.trusted_count(db) == 0


def test_brand_new_accounts_do_not_get_a_vote(db):
    for uid in (1, 2, 3):
        _user(db, uid, age_hours=1); _vote(db, uid)
    assert ft.trusted_count(db) == 0


def test_anonymous_and_legacy_rows_never_train(db):
    for i in range(100):
        db.add(UserFeedback(user_id=None, claim_text=f"Anonymous claim {i} is false.",
                            predicted="real", actual="fake", source="legacy"))
    db.commit()
    assert ft.trusted_count(db) == 0


def test_our_own_collection_still_trains(db):
    db.add(UserFeedback(user_id=None, claim_text="[0123456789abcdef] Reuters report text here.",
                        predicted="uncertain", actual="real", source="system"))
    db.commit()
    (row,) = ft.trusted_corrections(db)
    assert row["label"] == 0 and row["source"] == "system"


def test_agreeing_votes_that_confirm_the_prediction_are_not_corrections(db):
    for uid in (1, 2, 3):
        _user(db, uid); _vote(db, uid, actual="fake", predicted="fake")
    assert ft.trusted_count(db) == 0
