# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
Cheap pre-check: is this highlighted text something we can fact-check at all?

It runs before any search or model call, so it must be conservative. A wrong
"not a claim" stops a real check; a missed one only costs one silly verdict.
So it rejects only text that clearly isn't a statement: nothing readable, a
bare link or address, a word or two, a greeting, or an open question
("What is…", "Why does…"). Yes/no questions ("Is the Earth flat?") and opinions
that contain a factual claim ("I think vaccines cause autism") still go through.
"""
import re
from typing import Optional

_URL_OR_EMAIL = re.compile(r"^(?:https?://\S+|www\.\S+|\S+@\S+\.\S+)$", re.I)
_GREETING = re.compile(r"^(?:hi|hii+|hello|hey|thanks?|thank you|ok(?:ay)?|lol|yes|no|bye)\W*$", re.I)
_OPEN_QUESTION = re.compile(
    r"^(?:what|why|how|when|where|who|which|can you|could you|would you|please)\b", re.I)


def not_a_claim_reason(text: str) -> Optional[str]:
    """None when the text may be a claim; otherwise a short reason to show the user."""
    t = (text or "").strip()
    if not any(c.isalnum() for c in t):
        return "There's nothing here to check."
    if _URL_OR_EMAIL.match(t):
        return "That's a link or address, not a statement. Select the sentence you want checked."
    if _GREETING.match(t):
        return "That's a greeting, not a claim."
    words = t.split()
    if len(words) < 3 and not any(c.isdigit() for c in t):
        return "That's too short to be a claim. Select a full sentence."
    if t.endswith("?") and len(words) <= 15 and _OPEN_QUESTION.match(t):
        return "That's a question, not a claim. Select a statement to check it."
    return None
