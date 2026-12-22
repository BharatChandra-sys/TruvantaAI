# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""Check the Alembic migration chain without a database.

Fails when two migrations share a parent (two heads after a merge), when a
migration points at a parent that doesn't exist, or when a revision id is
used twice. Run from the repo root: python .github/scripts/check_migrations.py
"""
import ast
import pathlib
import sys

VERSIONS = pathlib.Path("backend/alembic/versions")


def _ids(node):
    if node is None:
        return []
    value = ast.literal_eval(node)
    if value is None:
        return []
    return list(value) if isinstance(value, (tuple, list)) else [value]


def read(path):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    found = {}
    for stmt in tree.body:
        target, value = None, None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target, value = stmt.targets[0].id, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target, value = stmt.target.id, stmt.value
        if target in ("revision", "down_revision"):
            found[target] = value
    if "revision" not in found:
        raise SystemExit(f"{path}: no revision id")
    return ast.literal_eval(found["revision"]), _ids(found.get("down_revision"))


def main():
    revs, problems = {}, []
    for path in sorted(VERSIONS.glob("*.py")):
        if path.name.startswith("__"):
            continue
        rev, parents = read(path)
        if rev in revs:
            problems.append(f"revision {rev} is defined twice ({revs[rev][0]} and {path.name})")
        revs[rev] = (path.name, parents)

    children = {}
    for rev, (name, parents) in revs.items():
        for p in parents:
            if p not in revs:
                problems.append(f"{name}: down_revision {p} does not exist")
            children.setdefault(p, []).append(rev)

    roots = [r for r, (_, parents) in revs.items() if not parents]
    heads = [r for r in revs if r not in children]
    if len(roots) != 1:
        problems.append(f"expected one base migration, found {len(roots)}: {roots}")
    if len(heads) != 1:
        problems.append(f"expected one head, found {len(heads)}: {heads} (add a merge migration)")

    if problems:
        print("Migration chain problems:")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print(f"Migration chain OK: {len(revs)} migrations, head {heads[0]}")


if __name__ == "__main__":
    main()
