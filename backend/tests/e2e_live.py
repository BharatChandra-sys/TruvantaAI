# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
End-to-end check against a real server process, over real HTTP.

    cd backend && python tests/e2e_live.py

Starts uvicorn on a throwaway SQLite file (never DATABASE_URL from .env), then
walks the paths a user takes: sign up, the free trial, a real fact-check, the
not-a-claim answer, feedback, the admin routes and the rate limiter. It makes
three real fact-checks, so it spends a little search and model quota.
Exit code 0 means every step passed.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

import requests

BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PORT = int(os.getenv("E2E_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}"
ADMIN_EMAIL = "admin-e2e@example.org"
CLAIM = "The Great Wall of China is visible from the Moon with the naked eye."
results = []


def step(name, ok, detail=""):
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail else ""), flush=True)


def events(res):
    """Parse a server-sent-events body into [(event, data)]."""
    out = []
    for block in res.text.replace("\r\n", "\n").split("\n\n"):
        ev, data = "message", []
        for line in block.split("\n"):
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data.append(line[5:].strip())
        if data or ev != "message":
            try:
                out.append((ev, json.loads("\n".join(data)) if data else None))
            except ValueError:
                out.append((ev, "\n".join(data)))
    return out


def signup(email):
    r = requests.post(f"{BASE}/auth/signup", json={"email": email, "password": "e2e-pass-123", "name": "e2e"}, timeout=30)
    return r.json()["token"] if r.ok else None


def main():
    db = os.path.join(tempfile.mkdtemp(prefix="truvanta-e2e-"), "e2e.db")
    env = dict(os.environ, DATABASE_URL=f"sqlite:///{db}", JWT_SECRET="e2e-secret", ENVIRONMENT="test",
               SKIP_TRAIN_ON_STARTUP="true", REDIS_ENABLED="false", ADMIN_EMAILS=ADMIN_EMAIL,
               TRIAL_CHECKS_PER_IP="2", TRIAL_CHECKS_PER_DAY="50", ENABLE_DOCS="false")
    # The server's output goes to a file: a pipe nobody reads fills up and blocks the server mid-request.
    server_log = os.path.join(os.path.dirname(db), "server.log")
    log_file = open(server_log, "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=BACKEND, env=env, stdout=log_file, stderr=subprocess.STDOUT, text=True)
    print("server log:", server_log, flush=True)
    try:
        for _ in range(120):
            try:
                if requests.get(f"{BASE}/health/ping", timeout=2).ok:
                    break
            except requests.RequestException:
                time.sleep(1)
        else:
            step("server starts", False, "no /health/ping after 120 s")
            return
        step("server starts", True)

        # 1. not a claim: answered at once, nothing searched, no trial check used
        r = requests.post(f"{BASE}/check/stream", json={"message": "hello"}, timeout=30)
        ev = [e for e, _ in events(r)]
        step("greeting gets a not_claim answer", r.ok and "not_claim" in ev and "verdict" not in ev, str(ev))

        # 2. the free trial: two real checks, then sign-in is asked for
        for i in (1, 2):
            t0 = time.time()
            r = requests.post(f"{BASE}/check/stream", json={"message": CLAIM, "check": True}, timeout=120)
            ev = events(r)
            names = [e for e, _ in ev]
            verdict = next((d for e, d in ev if e == "verdict"), None)
            step(f"visitor check {i} streams sources and a verdict", r.ok and "sources" in names and bool(verdict),
                 f"{round(time.time() - t0, 1)}s, verdict={verdict and verdict.get('verdict')}, events={sorted(set(names))}")
            if i == 1:
                step("verdict is fake for a false claim", bool(verdict) and verdict.get("verdict") == "fake",
                     str(verdict and verdict.get("verdict")))
        r = requests.post(f"{BASE}/check/stream", json={"message": CLAIM}, timeout=30)
        step("third visitor check asks for sign-in", r.status_code == 401 and r.json().get("detail") == "free_checks_used", str(r.status_code))

        # 3. sign up and check as an account (no trial limit)
        email = f"user-{uuid.uuid4().hex[:8]}@example.org"
        token = signup(email)
        step("sign up returns a token", bool(token))
        auth = {"Authorization": f"Bearer {token}"}
        r = requests.post(f"{BASE}/check/stream", json={"message": "Water boils at 100 degrees Celsius at sea level.", "check": True},
                          headers=auth, timeout=120)
        ev = events(r)
        verdict = next((d for e, d in ev if e == "verdict"), None)
        step("signed-in check returns a verdict", r.ok and bool(verdict), str(verdict and verdict.get("verdict")))

        # 4. feedback
        body = {"claim_text": CLAIM, "predicted": "real", "actual": "fake"}
        r = requests.post(f"{BASE}/feedback", json=body, timeout=30)
        step("anonymous feedback is refused", r.status_code in (401, 403), str(r.status_code))
        r = requests.post(f"{BASE}/feedback", json=body, headers=auth, timeout=30)
        step("signed-in feedback is accepted", r.status_code == 200, str(r.status_code))
        r = requests.post(f"{BASE}/feedback", json={**body, "actual": "maybe"}, headers=auth, timeout=30)
        step("feedback with a bad label is rejected", r.status_code in (400, 422), str(r.status_code))

        # 5. admin routes
        r = requests.get(f"{BASE}/ab/tests", headers=auth, timeout=30)
        step("ordinary account cannot use /ab admin routes", r.status_code == 403, str(r.status_code))
        r = requests.delete(f"{BASE}/cache/clear", headers=auth, timeout=30)
        step("ordinary account cannot clear the cache", r.status_code == 403, str(r.status_code))
        admin = signup(ADMIN_EMAIL)
        r = requests.get(f"{BASE}/ab/tests", headers={"Authorization": f"Bearer {admin}"}, timeout=30)
        step("listed admin can use /ab", r.status_code == 200, str(r.status_code))

        # 6. rate limiter cannot be dodged with made-up tokens
        codes = [requests.post(f"{BASE}/feedback", json=body, headers={"Authorization": f"Bearer fake-{i}"}, timeout=30).status_code
                 for i in range(30)]
        step("made-up tokens still hit the rate limit", 429 in codes, f"{codes.count(429)} of 30 limited")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    print(f"\n{sum(results)}/{len(results)} passed")


if __name__ == "__main__":
    main()
    sys.exit(0 if results and all(results) else 1)
