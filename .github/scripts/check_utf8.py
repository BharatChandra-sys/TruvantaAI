# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Fail if a tracked source file isn't valid UTF-8.

Chrome expects extension files to be UTF-8, and linters and security scanners
skip files they can't decode, so a stray Windows-1252 byte hides a file from
every check. Run from the repo root: python .github/scripts/check_utf8.py
"""
import subprocess
import sys

DIRS = ("extension/", "backend/", ".github/")
SUFFIXES = (".py", ".js", ".mjs", ".json", ".html", ".css", ".yml", ".yaml", ".md", ".txt", ".ini", ".toml")

files = subprocess.run(["git", "ls-files", "-z", *DIRS], capture_output=True, check=True).stdout.split(b"\0")
bad = []
for raw in files:
    name = raw.decode("utf-8", "replace")
    if not name.endswith(SUFFIXES):
        continue
    data = open(raw, "rb").read()
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as e:
        line = data[: e.start].count(b"\n") + 1
        bad.append(f"{name}:{line}: byte {data[e.start:e.start + 1]!r} is not UTF-8")

if bad:
    print("Files that are not valid UTF-8 (re-save them as UTF-8):")
    print("\n".join(f"  {b}" for b in bad))
    sys.exit(1)
print("All checked files are valid UTF-8.")
