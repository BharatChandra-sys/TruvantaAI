# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
Run train_verifier.py on a free Kaggle GPU from this machine.

    python kaggle_run.py push [-- --train-vitaminc 200000 ...]   upload and start
    python kaggle_run.py status                                  queued / running / complete / error
    python kaggle_run.py pull [outdir]                           download model, ONNX and metrics.json

Credentials come from KAGGLE_USERNAME and KAGGLE_KEY in backend/.env (or the
environment). They are handed to the Kaggle CLI and never printed. The kernel
is private and has internet on, because it downloads the base model and the
public datasets from Hugging Face.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(HERE, "..", "..", ".env")
SLUG = "truvanta-verifier-train"


def _env() -> dict:
    env = dict(os.environ)
    if os.path.exists(ENV_FILE):
        for line in open(ENV_FILE, encoding="utf-8", errors="ignore"):
            k, _, v = line.strip().partition("=")
            if k in ("KAGGLE_USERNAME", "KAGGLE_KEY") and k not in env:
                env[k] = v.strip().strip('"').strip("'")
    if not env.get("KAGGLE_USERNAME") or not env.get("KAGGLE_KEY"):
        sys.exit("Set KAGGLE_USERNAME and KAGGLE_KEY in backend/.env")
    return env


def _kaggle(*args, cwd=None) -> int:
    env = _env()
    proc = subprocess.run([sys.executable, "-m", "kaggle", *args], env=env, cwd=cwd,
                          capture_output=True, text=True)
    out = (proc.stdout + proc.stderr).replace(env["KAGGLE_KEY"], "***")
    print(out.strip())
    return proc.returncode


def push(extra_args):
    env = _env()
    ref = f"{env['KAGGLE_USERNAME']}/{SLUG}"
    with tempfile.TemporaryDirectory() as stage:
        code = open(os.path.join(HERE, "train_verifier.py"), encoding="utf-8").read()
        # A Kaggle script run takes no command line, so the settings go in as a header.
        header = f"import sys; sys.argv += {json.dumps(extra_args)}\n"
        open(os.path.join(stage, "train_verifier.py"), "w", encoding="utf-8").write(header + code)
        json.dump({
            "id": ref, "title": SLUG, "code_file": "train_verifier.py", "language": "python",
            "kernel_type": "script", "is_private": True, "enable_gpu": True, "enable_internet": True,
            "dataset_sources": [], "competition_sources": [], "kernel_sources": [],
        }, open(os.path.join(stage, "kernel-metadata.json"), "w"), indent=2)
        sys.exit(_kaggle("kernels", "push", "-p", stage))


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    ref = f"{_env()['KAGGLE_USERNAME']}/{SLUG}"
    if cmd == "push":
        push(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    elif cmd == "status":
        sys.exit(_kaggle("kernels", "status", ref))
    elif cmd == "pull":
        out = sys.argv[2] if len(sys.argv) > 2 else os.path.join(HERE, "results")
        os.makedirs(out, exist_ok=True)
        sys.exit(_kaggle("kernels", "output", ref, "-p", out))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
