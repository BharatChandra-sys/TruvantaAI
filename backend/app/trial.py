# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
A few free checks before sign-in.

Requiring an account before the first check costs installs, so /check/stream
lets a visitor try it a few times. The checks use the same free-tier model and
search quota as everyone else's, so two limits bound the cost:

  TRIAL_CHECKS_PER_IP   per address per UTC day (default 3)
  TRIAL_CHECKS_PER_DAY  all anonymous checks together per UTC day (default 150)

An address can be faked, so the daily total is the real ceiling: the worst a
caller can do is use up the anonymous pool, never the signed-in users' share.
Set either to 0 to turn the trial off. Counts live in memory (one worker) and
reset on restart.
"""
import os
import threading
from datetime import datetime, timezone

_lock = threading.Lock()
_day = None
_per_ip: dict = {}
_total = 0


def _limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def take(ip: str) -> bool:
    """Use one trial check for this address. False when it, or the day's pool, is used up."""
    global _day, _per_ip, _total
    per_ip, per_day = _limit("TRIAL_CHECKS_PER_IP", 3), _limit("TRIAL_CHECKS_PER_DAY", 150)
    if per_ip == 0 or per_day == 0:
        return False
    today = datetime.now(timezone.utc).date()
    with _lock:
        if _day != today:
            _day, _per_ip, _total = today, {}, 0
        if _total >= per_day or _per_ip.get(ip, 0) >= per_ip:
            return False
        _per_ip[ip] = _per_ip.get(ip, 0) + 1
        _total += 1
        return True
