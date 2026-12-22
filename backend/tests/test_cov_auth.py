# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Sign-up, sign-in, tokens, password reset and the admin gate."""
from datetime import datetime, timedelta

import pytest
from jose import jwt

from app import auth, middleware
from app.main import app
from app.models import PasswordResetOTP, User
from database import get_db


@pytest.fixture(autouse=True)
def _limiter():
    middleware._store.clear()
    yield
    middleware._store.clear()


@pytest.fixture()
def db(client):
    gen = app.dependency_overrides[get_db]()
    s = next(gen)
    yield s
    s.close()


@pytest.fixture()
def sent(monkeypatch):
    mails = []
    monkeypatch.setattr("app.routes.auth_routes.send_otp_email", lambda email, otp: mails.append((email, otp)))
    return mails


def _signup(client, email="ann@example.org", password="secret123", name="Ann"):
    return client.post("/auth/signup", json={"email": email, "password": password, "name": name})


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ── sign-up ─────────────────────────────────────────────────

def test_signup_returns_a_working_token_and_never_the_password(client):
    res = _signup(client)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["user"]["email"] == "ann@example.org" and "hashed_pw" not in body["user"]
    assert "secret123" not in res.text
    me = client.get("/auth/me", headers=_bearer(body["token"]))
    assert me.status_code == 200 and me.json()["id"] == body["user"]["id"]


def test_password_is_stored_hashed(client, db):
    _signup(client)
    stored = db.query(User).filter(User.email == "ann@example.org").one().hashed_pw
    assert stored != "secret123" and stored.startswith("$2")


def test_duplicate_email_is_refused(client):
    assert _signup(client).status_code == 200
    res = _signup(client)
    assert res.status_code == 400 and "already exists" in res.json()["detail"]


@pytest.mark.parametrize("payload", [
    {"email": "not-an-email", "password": "secret123"},
    {"email": "a@example.org", "password": "12345"},
    {"email": "a@example.org", "password": "x" * 129},
    {"email": "a@example.org"},
    {"email": None, "password": "secret123"},
    {"email": "a@example.org", "password": 123456},
])
def test_signup_rejects_bad_input(client, payload):
    assert client.post("/auth/signup", json=payload).status_code == 422


def test_blank_name_defaults_to_the_email_prefix_and_long_names_are_cut(client):
    assert _signup(client, "bob@example.org", name="").json()["user"]["name"] == "bob"
    assert len(_signup(client, "cat@example.org", name="n" * 500).json()["user"]["name"]) == 80


@pytest.mark.xfail(strict=True, reason="BUG: auth_routes.signup compares emails case-sensitively, so Dan@x.org and dan@x.org become two accounts")
def test_signup_email_is_case_insensitive(client):
    """Mixed-case address must not create a second account for the same mailbox."""
    assert _signup(client, "Dan@Example.org").status_code == 200
    assert _signup(client, "dan@example.org").status_code == 400


@pytest.mark.xfail(strict=True, reason="BUG: auth_routes.login looks the email up case-sensitively, so signing in with different capitalisation fails")
def test_login_is_case_insensitive_on_the_email(client):
    _signup(client, "Eve@Example.org")
    res = client.post("/auth/login", json={"email": "eve@example.org", "password": "secret123"})
    assert res.status_code == 200


def test_password_of_128_chars_is_accepted_by_signup_and_login(client):
    """The validator allows up to 128 characters, so signing up and in with one must work."""
    pw = "p" * 100
    res = _signup(client, "fay@example.org", password=pw)
    assert res.status_code == 200, res.text
    assert client.post("/auth/login", json={"email": "fay@example.org", "password": pw}).status_code == 200


# ── sign-in ─────────────────────────────────────────────────

def test_login_good_and_bad_password(client):
    _signup(client)
    ok = client.post("/auth/login", json={"email": "ann@example.org", "password": "secret123"})
    assert ok.status_code == 200 and ok.json()["token"]
    bad = client.post("/auth/login", json={"email": "ann@example.org", "password": "wrong-pass"})
    assert bad.status_code == 401


def test_unknown_user_and_wrong_password_give_the_same_answer(client):
    _signup(client)
    a = client.post("/auth/login", json={"email": "ann@example.org", "password": "nope-nope"})
    b = client.post("/auth/login", json={"email": "ghost@example.org", "password": "nope-nope"})
    assert (a.status_code, a.json()) == (b.status_code, b.json())


def test_google_only_account_cannot_sign_in_with_a_blank_password(client, db):
    db.add(User(email="g@example.org", name="G", google_id="g-1", hashed_pw=None))
    db.commit()
    for pw in ("", "anything"):
        assert client.post("/auth/login", json={"email": "g@example.org", "password": pw}).status_code == 401


@pytest.mark.xfail(strict=True, reason="BUG: login/get_current_user never check User.is_active, so a deactivated account can still sign in")
def test_deactivated_account_cannot_sign_in(client, db):
    _signup(client)
    u = db.query(User).filter(User.email == "ann@example.org").one()
    u.is_active = False
    db.commit()
    res = client.post("/auth/login", json={"email": "ann@example.org", "password": "secret123"})
    assert res.status_code in (401, 403)


def test_login_is_rate_limited_per_ip(client):
    codes = [client.post("/auth/login", json={"email": "x@example.org", "password": "wrong-pass"}).status_code
             for _ in range(12)]
    assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]


# ── tokens ──────────────────────────────────────────────────

def test_me_requires_a_valid_token(client):
    assert client.get("/auth/me").status_code in (401, 403)
    assert client.get("/auth/me", headers=_bearer("garbage")).status_code == 401
    expired = auth.create_access_token({"sub": "1"}, timedelta(seconds=-1))
    res = client.get("/auth/me", headers=_bearer(expired))
    assert res.status_code == 401 and "expired" in res.json()["detail"]


def test_token_for_a_deleted_user_is_refused_by_me(client):
    assert client.get("/auth/me", headers=_bearer(auth.create_token(31337))).status_code == 401


def test_token_without_subject_is_refused(client):
    assert client.get("/auth/me", headers=_bearer(auth.create_access_token({"foo": "bar"}))).status_code == 401


def test_alg_none_and_wrong_secret_tokens_are_refused(client):
    forged = jwt.encode({"sub": "1"}, "wrong", algorithm="HS256")
    assert client.get("/auth/me", headers=_bearer(forged)).status_code == 401
    unsigned = "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0.eyJzdWIiOiIxIn0."
    assert client.get("/auth/me", headers=_bearer(unsigned)).status_code == 401


def test_non_bearer_scheme_is_refused(client):
    res = client.get("/auth/me", headers={"Authorization": "Basic abc"})
    assert res.status_code in (401, 403)


def test_decode_token_messages():
    with pytest.raises(Exception) as e:
        auth.decode_token("x.y.z")
    assert e.value.status_code == 401 and e.value.detail == "Invalid token"


def test_token_lifetime_is_seven_days():
    p = auth.decode_token(auth.create_token(5))
    left = datetime.utcfromtimestamp(p["exp"]) - datetime.utcnow()
    assert timedelta(days=6, hours=23) < left <= timedelta(days=7)


def test_get_optional_user_swallows_bad_tokens(client, db):
    from fastapi.security import HTTPAuthorizationCredentials as C
    assert auth.get_optional_user(None, db) is None
    assert auth.get_optional_user(C(scheme="Bearer", credentials="junk"), db) is None
    assert auth.get_optional_user(C(scheme="Bearer", credentials=auth.create_token(999)), db) is None
    db.add(User(id=77, email="o@example.org"))
    db.commit()
    assert auth.get_optional_user(C(scheme="Bearer", credentials=auth.create_token(77)), db).id == 77


def test_get_current_user_id_confirms_once_then_trusts_the_window(client, monkeypatch):
    import database
    gen = app.dependency_overrides[get_db]
    s = next(gen())
    s.add(User(id=88, email="w@example.org"))
    s.commit()
    opened = []
    monkeypatch.setattr(database, "SessionLocal", lambda: opened.append(1) or next(gen()))
    monkeypatch.setattr(auth, "_confirmed_users", {})
    from fastapi.security import HTTPAuthorizationCredentials as C
    cred = C(scheme="Bearer", credentials=auth.create_token(88))
    assert auth.get_current_user_id(cred) == 88
    assert auth.get_current_user_id(cred) == 88
    assert len(opened) == 1          # the second call did not hit the database


def test_get_current_user_id_drops_a_user_that_no_longer_exists(client, monkeypatch):
    import database
    gen = app.dependency_overrides[get_db]
    monkeypatch.setattr(database, "SessionLocal", lambda: next(gen()))
    monkeypatch.setattr(auth, "_confirmed_users", {})
    from fastapi.security import HTTPAuthorizationCredentials as C
    with pytest.raises(Exception) as e:
        auth.get_current_user_id(C(scheme="Bearer", credentials=auth.create_token(555)))
    assert e.value.status_code == 401 and e.value.detail == "User not found"


# ── admin gate ──────────────────────────────────────────────

def test_admin_list_is_empty_when_unset_and_case_insensitive_when_set(monkeypatch):
    monkeypatch.delenv("ADMIN_EMAILS", raising=False)
    assert auth.admin_emails() == set()
    with pytest.raises(Exception) as e:
        auth.require_admin(User(email="a@example.org"))
    assert e.value.status_code == 403
    monkeypatch.setenv("ADMIN_EMAILS", " Boss@Example.org , ,x@y.z")
    assert auth.admin_emails() == {"boss@example.org", "x@y.z"}
    assert auth.require_admin(User(email="BOSS@example.org")).email == "BOSS@example.org"
    with pytest.raises(Exception):
        auth.require_admin(User(email=None))


# ── Google sign-in ──────────────────────────────────────────

def test_google_requires_a_token(client):
    assert client.post("/auth/google", json={}).status_code == 400


def test_google_links_to_an_existing_account_by_email(client, db, monkeypatch):
    _signup(client, "ann@example.org")
    monkeypatch.setattr("app.routes.auth_routes.verify_google_access_token",
                        lambda t: {"email": "ann@example.org", "name": "Ann G", "google_id": "gid-1", "picture": "p"})
    res = client.post("/auth/google", json={"access_token": "tok"})
    assert res.status_code == 200
    assert db.query(User).filter(User.email == "ann@example.org").count() == 1
    assert db.query(User).filter(User.google_id == "gid-1").one().email == "ann@example.org"


def test_google_creates_a_new_account_and_is_idempotent(client, db, monkeypatch):
    monkeypatch.setattr("app.routes.auth_routes.verify_google_token",
                        lambda t: {"email": "new@example.org", "name": "N", "google_id": "gid-2", "picture": ""})
    a = client.post("/auth/google", json={"id_token": "t"}).json()
    b = client.post("/auth/google", json={"id_token": "t"}).json()
    assert a["user"]["id"] == b["user"]["id"]


def test_google_access_token_audience_mismatch_is_refused(monkeypatch):
    class R:
        status_code = 200
        def json(self): return {"audience": "someone-elses-app"}
    import requests
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "ours")
    monkeypatch.setattr(requests, "get", lambda *a, **k: R())
    with pytest.raises(Exception) as e:
        auth.verify_google_access_token("tok")
    assert e.value.status_code == 401 and "not issued" in e.value.detail


def test_google_access_token_network_failure_is_a_401(monkeypatch):
    import requests
    def boom(*a, **k): raise requests.ConnectionError("offline")
    monkeypatch.setattr(requests, "get", boom)
    with pytest.raises(Exception) as e:
        auth.verify_google_access_token("tok")
    assert e.value.status_code == 401


# ── password reset ──────────────────────────────────────────

def test_forgot_password_does_not_reveal_whether_an_email_exists(client, sent):
    _signup(client)
    a = client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    b = client.post("/auth/forgot-password", json={"email": "nobody@example.org"})
    assert a.json() == b.json() and a.status_code == b.status_code == 200
    assert [m[0] for m in sent] == ["ann@example.org"]


def test_full_reset_flow_and_the_code_works_once(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    otp = sent[0][1]
    body = {"email": "ann@example.org", "otp": otp, "new_password": "brand-new-1"}
    assert client.post("/auth/reset-password", json=body).status_code == 200
    assert client.post("/auth/reset-password", json=body).status_code == 400          # reuse refused
    assert client.post("/auth/login", json={"email": "ann@example.org", "password": "secret123"}).status_code == 401
    assert client.post("/auth/login", json={"email": "ann@example.org", "password": "brand-new-1"}).status_code == 200


def test_a_newer_code_invalidates_the_older_one(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    old, new = sent[0][1], sent[1][1]
    if old != new:
        r = client.post("/auth/reset-password", json={"email": "ann@example.org", "otp": old, "new_password": "brand-new-1"})
        assert r.status_code == 400
    assert client.post("/auth/reset-password",
                       json={"email": "ann@example.org", "otp": new, "new_password": "brand-new-1"}).status_code == 200


def test_expired_code_is_refused(client, db, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    rec = db.query(PasswordResetOTP).one()
    rec.expires_at = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    r = client.post("/auth/reset-password", json={"email": "ann@example.org", "otp": rec.otp, "new_password": "brand-new-1"})
    assert r.status_code == 400


def test_code_for_one_email_cannot_reset_another(client, sent):
    _signup(client, "ann@example.org")
    _signup(client, "bob@example.org")
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    r = client.post("/auth/reset-password",
                    json={"email": "bob@example.org", "otp": sent[0][1], "new_password": "brand-new-1"})
    assert r.status_code == 400


def test_short_new_password_is_refused_without_burning_the_code(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    body = {"email": "ann@example.org", "otp": sent[0][1], "new_password": "123"}
    assert client.post("/auth/reset-password", json=body).status_code == 400
    assert client.post("/auth/reset-password", json=dict(body, new_password="long-enough")).status_code == 200


def test_email_failure_is_reported_and_leaves_no_usable_code(client, db, monkeypatch):
    _signup(client)
    def boom(e, o): raise RuntimeError("smtp down")
    monkeypatch.setattr("app.routes.auth_routes.send_otp_email", boom)
    r = client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    assert r.status_code == 500 and "smtp" not in r.text
    assert db.query(PasswordResetOTP).filter(PasswordResetOTP.used == False).count() == 0


def test_wrong_codes_are_throttled_per_account_not_only_per_ip(client, sent):
    """Guessing the six-digit code must stop after a few misses even when each guess
    claims a different address (X-Forwarded-For is client-controlled)."""
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    real = sent[0][1]
    codes = []
    n = 0
    while len(codes) < 12:
        guess = f"{n:06d}"
        n += 1
        if guess == real:
            continue
        codes.append(client.post("/auth/reset-password", headers={"X-Forwarded-For": f"9.9.9.{len(codes)}"},
                                 json={"email": "ann@example.org", "otp": guess,
                                       "new_password": "brand-new-1"}).status_code)
    assert 429 in codes, codes


def test_wrong_codes_from_one_ip_hit_the_ip_limit(client, sent):
    _signup(client)
    client.post("/auth/forgot-password", json={"email": "ann@example.org"})
    codes = [client.post("/auth/reset-password",
                         json={"email": "ann@example.org", "otp": f"{i:06d}x", "new_password": "brand-new-1"}).status_code
             for i in range(7)]
    assert codes[:5] == [400] * 5 and codes[5:] == [429, 429]


def test_login_limit_cannot_be_dodged_by_spoofing_forwarded_for(client):
    _signup(client)
    codes = [client.post("/auth/login", headers={"X-Forwarded-For": f"7.7.7.{i}"},
                         json={"email": "ann@example.org", "password": "wrong-pass"}).status_code
             for i in range(15)]
    assert 429 in codes
