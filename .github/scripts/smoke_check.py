# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Smoke-test a running backend without using quota or touching user data.

  python .github/scripts/smoke_check.py https://factcheckai-coq3.onrender.com [--commit SHA] [--wait 1500]

With --commit, it first waits (up to --wait seconds) until /health reports
that commit, so it checks the new build rather than the old one still serving.
Every request here is free: the greeting is answered by the claim gate before
any search or model call, and the signed-out requests are refused at the door.
Standard library only, so it runs anywhere Python does.
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request

UA = {"User-Agent": "truvanta-ci-smoke/1", "X-Client": "ci-smoke"}


def call(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(UA, **({"Content-Type": "application/json"} if data else {}))
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def wait_for_commit(base, commit, wait):
    want = commit[:12]
    deadline, last = time.time() + wait, None
    while time.time() < deadline:
        try:
            status, text = call("GET", f"{base}/health", timeout=90)   # a sleeping free instance takes ~60 s to wake
            live = json.loads(text).get("commit", "") if text.startswith("{") else ""
        except Exception as e:                                         # noqa: BLE001 - keep polling through restarts
            status, live = f"error {type(e).__name__}", ""
        if live == want:
            print(f"live commit is {live}")
            return True
        if (status, live) != last:
            print(f"waiting for {want}: /health {status}, live commit {live or 'not reported'}")
            last = (status, live)
        time.sleep(20)
    print(f"::error::{want} was not live after {wait} s (last /health: {last})")
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("base")
    ap.add_argument("--commit")
    ap.add_argument("--wait", type=int, default=1500)
    a = ap.parse_args()
    base = a.base.rstrip("/")

    if a.commit and not wait_for_commit(base, a.commit, a.wait):
        sys.exit(1)

    checks = []

    def check(name, ok, detail):
        checks.append(ok)
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"  ({detail})"))

    s, t = call("GET", f"{base}/health/ping", timeout=90)
    check("GET /health/ping is 200", s == 200, f"{s} {t[:200]}")

    s, t = call("POST", f"{base}/check/stream", {"message": "hello there"})
    check("a greeting gets the not-a-claim answer", s == 200 and "event: not_claim" in t, f"{s} {t[:200]}")

    s, t = call("POST", f"{base}/message", {"message": "The Eiffel Tower is in Berlin."})
    check("POST /message signed out is 401", s == 401, f"{s} {t[:200]}")

    s, t = call("GET", f"{base}/history/checks")
    check("GET /history/checks signed out is 401", s == 401, f"{s} {t[:200]}")

    s, t = call("POST", f"{base}/feedback", {"claim_text": "x" * 20, "predicted": "real", "actual": "fake"})
    check("POST /feedback signed out is 401", s == 401, f"{s} {t[:200]}")

    s, t = call("GET", f"{base}/cache/stats")
    check("admin route signed out is refused", s in (401, 403, 404), f"{s} {t[:200]}")

    print(f"\n{sum(checks)}/{len(checks)} smoke checks passed")
    sys.exit(0 if all(checks) else 1)


if __name__ == "__main__":
    main()
