# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Client IP behind proxies, and password-reset guessing limits."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import middleware
from app.main import app
from app.middleware import _client_ip
from app.models import PasswordResetOTP
from app.routes import auth_routes
from database import get_db


def _req(peer, xff=None):
    headers = {"X-Forwarded-For": xff} if xff is not None else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer) if peer else None, headers=headers)


# ── client IP ────────────────────────────────────────────────

@pytest.mark.parametrize("peer, xff, expected", [
    # A direct caller's header is ignored: it could say anything.
    ("81.2.69.160", "1.2.3.4", "81.2.69.160"),
    ("testclient", "1.2.3.4", "testclient"),
    # Behind a private load balancer: the entry it appended (rightmost) wins,
    # whatever the client put in front of it.
    ("10.0.0.5", "81.2.69.160", "81.2.69.160"),
    ("10.0.0.5", "6.6.6.6, 81.2.69.160", "81.2.69.160"),
    ("10.0.0.5", "6.6.6.6, 7.7.7.7, 81.2.69.160", "81.2.69.160"),
    # Cloudflare in the chain is skipped, so users don't all share its address.
    ("10.0.0.5", "81.2.69.160, 162.158.1.2", "81.2.69.160"),
    ("10.0.0.5", "6.6.6.6, 81.2.69.160, 172.70.9.9, 10.1.2.3", "81.2.69.160"),
    ("10.0.0.5", "2a00:1450:4001::1, 2606:4700::1", "2a00:1450:4001::1"),
    # Ports and brackets are tolerated.
    ("10.0.0.5", "81.2.69.160:4711", "81.2.69.160"),
    ("10.0.0.5", "[2a00:1450:4001::7]:443", "2a00:1450:4001::7"),
    # Junk right after our proxies: stop, don't believe anything further left.
    ("10.0.0.5", "6.6.6.6, not-an-ip", "10.0.0.5"),
    # Only proxies, or no header: fall back to the peer.
    ("10.0.0.5", "10.9.9.9", "10.0.0.5"),
    ("10.0.0.5", None, "10.0.0.5"),
    (None, None, "unknown"),
])
def test_client_ip(peer, xff, expected):
    assert _client_ip(_req(peer, xff)) == expected


# ── password reset ───────────────────────────────────────────

@pytest.fixture(autouse=True)
def _limiter():
    middleware._store.clear()
    yield
    middleware._store.clear()


@pytest.fixture()
def sent(monkeypatch):
    mails = []
    monkeypatch.setattr("app.routes.auth_routes.send_otp_email", lambda email, otp: mails.append((email, otp)))
    return mails


@pytest.fixture()
def db(client):
    gen = app.dependency_overrides[get_db]()
    s = next(gen)
    yield s
    s.close()


EMAIL = "rae@example.org"


def _signup(client):
    assert client.post("/auth/signup", json={"email": EMAIL, "password": "secret123", "name": "Rae"}).status_code == 200


def _reset(client, otp, password="brand-new-1"):
    return client.post("/auth/reset-password", json={"email": EMAIL, "otp": otp, "new_password": password})


def _wrong(real, n):
    out, i = [], 0
    while len(out) < n:
        if f"{i:06d}" != real:
            out.append(f"{i:06d}")
        i += 1
    return out


def test_a_code_dies_after_max_wrong_guesses_even_if_the_next_guess_is_right(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": EMAIL})
    real = sent[-1][1]
    for guess in _wrong(real, auth_routes.MAX_CODE_GUESSES):
        middleware._store.clear()                       # take the per-IP limit out of the picture
        assert _reset(client, guess).status_code == 400
    middleware._store.clear()
    res = _reset(client, real)
    assert res.status_code == 429 and "new code" in res.json()["detail"]


def test_wrong_guesses_are_counted_on_the_code(client, sent, db):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": EMAIL})
    _reset(client, _wrong(sent[-1][1], 1)[0])
    _reset(client, _wrong(sent[-1][1], 2)[1])
    row = db.query(PasswordResetOTP).filter(PasswordResetOTP.email == EMAIL).one()
    assert row.failed_attempts == 2 and row.used is False


def test_a_right_code_within_the_limit_still_works_and_is_single_use(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": EMAIL})
    real = sent[-1][1]
    for guess in _wrong(real, auth_routes.MAX_CODE_GUESSES - 1):
        assert _reset(client, guess).status_code == 400
    assert _reset(client, real).status_code == 200
    middleware._store.clear()
    assert _reset(client, real).status_code == 400      # used up
    assert client.post("/auth/login", json={"email": EMAIL, "password": "brand-new-1"}).status_code == 200


def test_a_new_code_replaces_a_dead_one(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": EMAIL})
    for guess in _wrong(sent[-1][1], auth_routes.MAX_CODE_GUESSES):
        middleware._store.clear()
        _reset(client, guess)
    middleware._store.clear()
    client.post("/auth/forgot-password", json={"email": EMAIL})
    assert _reset(client, sent[-1][1]).status_code == 200


def test_codes_per_email_are_capped_per_hour_counting_used_ones(client, sent):
    _signup(client)
    codes = []
    for _ in range(auth_routes.CODES_PER_HOUR + 1):
        middleware._store.clear()                       # per-IP limit off; the per-email cap must hold alone
        codes.append(client.post("/auth/forgot-password", json={"email": EMAIL}).status_code)
    assert codes[:auth_routes.CODES_PER_HOUR] == [200] * auth_routes.CODES_PER_HOUR
    assert codes[-1] == 429
    assert len(sent) == auth_routes.CODES_PER_HOUR


def test_codes_older_than_an_hour_do_not_count(client, sent, db):
    _signup(client)
    old = datetime.utcnow() - timedelta(hours=2)
    for i in range(auth_routes.CODES_PER_HOUR):
        db.add(PasswordResetOTP(email=EMAIL, otp=f"{i:06d}", used=True, created_at=old, expires_at=old + timedelta(minutes=10)))
    db.commit()
    assert client.post("/auth/forgot-password", json={"email": EMAIL}).status_code == 200


def test_an_expired_code_is_refused(client, sent, db):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": EMAIL})
    row = db.query(PasswordResetOTP).filter(PasswordResetOTP.email == EMAIL).one()
    row.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    assert _reset(client, sent[-1][1]).status_code == 400
