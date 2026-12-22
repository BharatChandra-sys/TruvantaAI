# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
Which user_feedback rows are allowed to train the model.

One account (or one anonymous request) must never be able to change the
model. A correction counts only when:

  * it comes from our own news collection (source "system"), or
  * at least MIN_VOTERS different accounts, each at least MIN_ACCOUNT_AGE old
    when they voted, corrected the same claim and at least MIN_AGREEMENT of
    them chose the same label.

Rows from anonymous or legacy sources are never used. Training and the
"is it time to retrain" check both call trusted_corrections(), so they can't
disagree about what counts.
"""
import re
from collections import defaultdict
from datetime import timedelta
from typing import Dict, List

MIN_VOTERS = 3
MIN_AGREEMENT = 0.67
MIN_ACCOUNT_AGE = timedelta(hours=24)

_SPACE = re.compile(r"\s+")


def claim_key(text: str) -> str:
    """Same claim, different spacing or case, one key."""
    return _SPACE.sub(" ", (text or "").strip().lower())[:1000]


def trusted_corrections(db) -> List[Dict]:
    """[{"text", "label" (1 fake, 0 real), "source"}] for every claim that may train the model."""
    from app.models import UserFeedback, User

    out: List[Dict] = []

    for r in db.query(UserFeedback).filter(
            UserFeedback.source == "system",
            UserFeedback.predicted != UserFeedback.actual).all():
        if r.actual in ("fake", "real") and r.claim_text:
            out.append({"text": r.claim_text, "label": 1 if r.actual == "fake" else 0,
                        "source": "system"})

    votes = defaultdict(dict)   # claim key -> {user_id: (label, original text, created_at)}
    rows = (db.query(UserFeedback, User.created_at)
              .join(User, User.id == UserFeedback.user_id)
              .filter(UserFeedback.source == "user",
                      UserFeedback.predicted != UserFeedback.actual)
              .order_by(UserFeedback.created_at).all())
    for fb, joined in rows:
        if fb.actual not in ("fake", "real") or not fb.claim_text:
            continue
        if joined and fb.created_at and fb.created_at - joined < MIN_ACCOUNT_AGE:
            continue            # brand-new accounts don't get a vote
        # Newest vote from each account wins, so one account counts once.
        votes[claim_key(fb.claim_text)][fb.user_id] = (
            1 if fb.actual == "fake" else 0, fb.claim_text)

    for ballots in votes.values():
        if len(ballots) < MIN_VOTERS:
            continue
        labels = [b[0] for b in ballots.values()]
        fake_share = sum(labels) / len(labels)
        if fake_share >= MIN_AGREEMENT:
            label = 1
        elif 1 - fake_share >= MIN_AGREEMENT:
            label = 0
        else:
            continue            # the voters disagree, so nobody gets to decide
        text = next(iter(ballots.values()))[1]
        out.append({"text": text, "label": label, "source": "user"})

    return out


def trusted_count(db) -> int:
    return len(trusted_corrections(db))
