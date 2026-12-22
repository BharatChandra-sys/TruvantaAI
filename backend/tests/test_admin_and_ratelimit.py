# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Admin-only routes stay closed to ordinary accounts, and the rate limiter
counts a caller by a verified account, never by a header the caller made up."""
import pytest
from starlette.requests import Request

from app.auth import create_token, get_current_user
from app.main import app
from app.middleware import _caller
from app.models import User

ADMIN_ROUTES = [
    ("post", "/cache/invalidate/model/v1"),
    ("post", "/cache/invalidate/claim?claim_text=abc"),
    ("delete", "/cache/clear"),
    ("get", "/ab/tests"),
    ("get", "/ab/results/1"),
    ("delete", "/ab/tests/1"),
    ("patch", "/ab/tests/1"),
]


def _as(email):
    app.dependency_overrides[get_current_user] = lambda: User(id=5, email=email, name="x")


def _call(client, method, path):
    kwargs = {"json": {}} if method in ("post", "patch") else {}
    return getattr(client, method)(path, **kwargs)


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
def test_ordinary_account_is_refused_when_no_admins_are_configured(client, monkeypatch, method, path):
    monkeypatch.delenv("ADMIN_EMAILS", raising=False)
    _as("someone@example.org")
    assert _call(client, method, path).status_code == 403


@pytest.mark.parametrize("method,path", ADMIN_ROUTES)
def test_ordinary_account_is_refused_when_admins_are_configured(client, monkeypatch, method, path):
    monkeypatch.setenv("ADMIN_EMAILS", "boss@example.org")
    _as("someone@example.org")
    assert _call(client, method, path).status_code == 403


def test_listed_admin_gets_through(client, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "x@example.org, Boss@Example.org")
    _as("boss@example.org")
    assert client.get("/ab/tests").status_code == 200


def test_signed_out_is_refused(client):
    assert client.get("/ab/tests").status_code in (401, 403)


# ── rate-limit key ───────────────────────────────────────────

def _req(auth=None, ip="9.9.9.9"):
    headers = [(b"authorization", auth.encode())] if auth else []
    return Request({"type": "http", "method": "POST", "path": "/feedback", "headers": headers,
                    "client": (ip, 1), "query_string": b""})


def test_made_up_tokens_all_count_against_the_same_caller():
    keys = {_caller(_req(f"Bearer made-up-{i}"), "/feedback") for i in range(50)}
    assert keys == {"9.9.9.9"}


def test_real_token_counts_per_account_not_per_ip():
    a, b = create_token(1), create_token(2)
    assert _caller(_req(f"Bearer {a}", ip="1.1.1.1"), "/feedback") == "u:1"
    assert _caller(_req(f"Bearer {a}", ip="2.2.2.2"), "/feedback") == "u:1"
    assert _caller(_req(f"Bearer {b}"), "/feedback") == "u:2"


def test_sign_in_routes_always_count_by_ip():
    assert _caller(_req(f"Bearer {create_token(1)}"), "/auth/login") == "9.9.9.9"
