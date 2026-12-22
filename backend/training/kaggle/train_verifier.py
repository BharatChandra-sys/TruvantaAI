# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""
Truvanta claim verifier: fine-tune a small NLI model to say whether a piece of
evidence SUPPORTS, REFUTES or says NOT ENOUGH INFO about a claim.

Why this model and not a real/fake article classifier: the live pipeline
already fetches evidence for each highlighted sentence. What it needs is a
cheap judge of "does this snippet back the claim up?", which is what this is.

Transfer learning, not training from scratch:
  1. Start from DeBERTa-v3-xsmall already trained for natural-language
     inference on SNLI and MNLI (keeps its head, so nothing is learned twice).
  2. Continue on VitaminC (claims that flip when Wikipedia is edited, which
     teaches it to read the evidence instead of guessing from the claim) and
     FEVER-NLI, plus our own labelled examples when --extra is given.
  3. Measure the starting model and the fine-tuned model on the same held-out
     data, so "better" is a number, not a feeling.
  4. Export an int8 ONNX copy that runs on a CPU.

Runs on a free Kaggle GPU (python train_verifier.py) or, with --smoke, on a
laptop CPU in a couple of minutes to check that the code works.
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time

for _pkg, _mod in (("sentencepiece", "sentencepiece"), ("onnx", "onnx"), ("onnxruntime", "onnxruntime")):
    try:
        __import__(_mod)
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", _pkg], check=False)

import numpy as np
import torch
from sklearn.metrics import accuracy_score, confusion_matrix, f1_score
from torch.utils.data import DataLoader
from transformers import AutoModelForSequenceClassification, AutoTokenizer, get_linear_schedule_with_warmup

LABELS = ["SUPPORTS", "REFUTES", "NOT ENOUGH INFO"]
FEVER_NLI = {0: "REFUTES", 1: "NOT ENOUGH INFO", 2: "SUPPORTS"}   # ctu-aic/enfever_nli, checked against FEVER gold labels


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ── data ─────────────────────────────────────────────────────

def _load(name, split):
    from datasets import load_dataset
    try:
        return load_dataset(name, split=split)
    except Exception as e:                                   # dataset scripts are no longer run; use the parquet copy
        log(f"load_dataset({name}) failed ({str(e)[:90]}); trying the parquet branch")
        return load_dataset(name, split=split, revision="refs/convert/parquet")


def _take(ds, n, seed):
    ds = ds.shuffle(seed=seed)
    return ds.select(range(min(n, len(ds))))


def vitaminc(split, n, seed):
    out = []
    for r in _take(_load("tals/vitaminc", split), n, seed):
        if r["label"] in LABELS and r["claim"] and r["evidence"]:
            out.append((r["evidence"], r["claim"], LABELS.index(r["label"])))
    return out


def fever(split, n, seed):
    out = []
    for r in _take(_load("ctu-aic/enfever_nli", split), n, seed):
        lab = FEVER_NLI.get(int(r["label"]))
        if lab and r["claim"] and r["evidence"]:
            out.append((r["evidence"], r["claim"], LABELS.index(lab)))
    return out


def extra(path, repeat):
    """Our own examples: one JSON object per line with evidence, claim, label."""
    out = []
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            r = json.loads(line)
            if r.get("label") in LABELS:
                out.append((r["evidence"], r["claim"], LABELS.index(r["label"])))
    return out * repeat


# ── model ────────────────────────────────────────────────────

def head_order(model):
    """Which output index the model uses for each of our labels (its own order is entailment/neutral/contradiction)."""
    idx = {}
    for i, name in model.config.id2label.items():
        n = str(name).lower()
        if str(name).upper() in LABELS:                      # a model we fine-tuned and saved with our own names
            key = str(name).upper()
        else:
            key = "SUPPORTS" if "entail" in n else "REFUTES" if "contra" in n else "NOT ENOUGH INFO" if "neutral" in n else None
        if key:
            idx[key] = int(i)
    assert sorted(idx) == sorted(LABELS), f"can't map head labels {model.config.id2label}"
    return [idx[l] for l in LABELS]          # position in LABELS -> output index


class Batcher:
    def __init__(self, tok, max_len):
        self.tok, self.max_len = tok, max_len

    def __call__(self, rows):
        enc = self.tok([r[0] for r in rows], [r[1] for r in rows], truncation="only_first",
                       max_length=self.max_len, padding=True, return_tensors="pt")
        enc["labels"] = torch.tensor([r[2] for r in rows])
        return enc


@torch.no_grad()
def predict(model, loader, order, device):
    model.eval()
    inv = {o: i for i, o in enumerate(order)}
    preds, golds = [], []
    for batch in loader:
        gold = batch.pop("labels")
        batch = {k: v.to(device) for k, v in batch.items()}
        with torch.autocast(device_type="cuda", dtype=torch.float16, enabled=device == "cuda"):
            out = model(**batch).logits
        preds += [inv[int(i)] for i in out.argmax(-1).cpu()]
        golds += gold.tolist()
    return golds, preds


def score(golds, preds):
    f1s = f1_score(golds, preds, average=None, labels=[0, 1, 2], zero_division=0)
    return {
        "n": len(golds),
        "accuracy": round(accuracy_score(golds, preds), 4),
        "macro_f1": round(float(np.mean(f1s)), 4),
        "f1": {l: round(float(f), 4) for l, f in zip(LABELS, f1s)},
        "confusion[gold][pred]": confusion_matrix(golds, preds, labels=[0, 1, 2]).tolist(),
    }


def evaluate(model, sets, tok, order, device, bs, max_len):
    res = {}
    for name, rows in sets.items():
        loader = DataLoader(rows, batch_size=bs, collate_fn=Batcher(tok, max_len))
        res[name] = score(*predict(model, loader, order, device))
        log(f"  {name}: acc {res[name]['accuracy']}  macro-F1 {res[name]['macro_f1']}  (n={res[name]['n']})")
    return res


# ── ONNX ─────────────────────────────────────────────────────

def export_onnx(model, tok, order, rows, out_dir, max_len, device):
    """int8 ONNX copy for CPU. Failure here is reported, not fatal: the PyTorch weights are the product."""
    info = {}
    try:
        import onnxruntime as ort
        from onnxruntime.quantization import QuantType, quantize_dynamic
        from onnxruntime.quantization.shape_inference import quant_pre_process
        os.makedirs(out_dir, exist_ok=True)
        fp32, int8 = os.path.join(out_dir, "model.onnx"), os.path.join(out_dir, "model.int8.onnx")
        model.eval().to("cpu")
        sample = tok("a claim", "some evidence", return_tensors="pt")
        kwargs = dict(input_names=["input_ids", "attention_mask"], output_names=["logits"], opset_version=14,
                      dynamic_axes={"input_ids": {0: "b", 1: "s"}, "attention_mask": {0: "b", 1: "s"}, "logits": {0: "b"}})
        try:
            torch.onnx.export(model, (sample["input_ids"], sample["attention_mask"]), fp32, dynamo=False, **kwargs)
        except TypeError:
            torch.onnx.export(model, (sample["input_ids"], sample["attention_mask"]), fp32, **kwargs)
        # Pre-processing plus per-channel weights keeps int8 within noise of
        # fp32 (checked 2026-12-22: 88.0% vs 87.9% VitaminC, 79.2% vs 79.2%
        # FEVER, 98.8% agreement); plain per-tensor int8 lost about 1 point.
        pre = os.path.join(out_dir, "model.pre.onnx")
        quant_pre_process(fp32, pre, skip_symbolic_shape=True)
        quantize_dynamic(pre, int8, weight_type=QuantType.QInt8, per_channel=True)
        os.remove(pre)
        info["fp32_mb"] = round(os.path.getsize(fp32) / 1e6, 1)
        info["int8_mb"] = round(os.path.getsize(int8) / 1e6, 1)

        # Score fp32 and int8 on the same rows, so the two numbers compare.
        inv = {o: i for i, o in enumerate(order)}
        golds = [lab for _, _, lab in rows]
        scored = {}
        for tag, path in (("fp32", fp32), ("int8", int8)):
            sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
            preds = []
            for ev, cl, _ in rows:
                enc = tok(ev, cl, truncation="only_first", max_length=max_len, return_tensors="np")
                logits = sess.run(None, {"input_ids": enc["input_ids"].astype(np.int64),
                                         "attention_mask": enc["attention_mask"].astype(np.int64)})[0]
                preds.append(inv[int(logits.argmax(-1)[0])])
            scored[tag] = preds
            info[f"{tag}_accuracy"] = round(accuracy_score(golds, preds), 4)
        info["int8_agrees_with_fp32"] = round(float(np.mean(np.array(scored["int8"]) == np.array(scored["fp32"]))), 4)
        info["int8_n"] = len(golds)

        sess = ort.InferenceSession(int8, providers=["CPUExecutionProvider"])
        enc = tok("The Great Wall of China is visible from the Moon.", " ".join(["Evidence sentence about the claim."] * 12),
                  truncation="only_first", max_length=max_len, return_tensors="np")
        feed = {"input_ids": enc["input_ids"].astype(np.int64), "attention_mask": enc["attention_mask"].astype(np.int64)}
        for _ in range(3):
            sess.run(None, feed)
        t = []
        for _ in range(30):
            s = time.perf_counter(); sess.run(None, feed); t.append((time.perf_counter() - s) * 1000)
        info["cpu_latency_ms_p50"] = round(float(np.percentile(t, 50)), 1)
        info["cpu_latency_ms_p95"] = round(float(np.percentile(t, 95)), 1)
        info["tokens_timed"] = int(enc["input_ids"].shape[1])
        model.to(device)
    except Exception as e:                                           # noqa: BLE001
        info["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    return info


# ── main ─────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="cross-encoder/nli-deberta-v3-xsmall")
    ap.add_argument("--out", default="/kaggle/working" if os.path.isdir("/kaggle/working") else "out")
    ap.add_argument("--train-vitaminc", type=int, default=120000)
    ap.add_argument("--train-fever", type=int, default=60000)
    ap.add_argument("--eval-size", type=int, default=5000)
    ap.add_argument("--epochs", type=float, default=1.0)
    ap.add_argument("--batch", type=int, default=32)
    ap.add_argument("--lr", type=float, default=2e-5)
    ap.add_argument("--max-len", type=int, default=256)
    ap.add_argument("--extra", help="jsonl of our own examples (evidence, claim, label)")
    ap.add_argument("--extra-repeat", type=int, default=3)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--smoke", action="store_true", help="tiny run to check the code")
    a = ap.parse_args()
    if a.smoke:
        a.train_vitaminc, a.train_fever, a.eval_size, a.max_len, a.batch = 96, 96, 48, 96, 16

    random.seed(a.seed); np.random.seed(a.seed); torch.manual_seed(a.seed)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    os.makedirs(a.out, exist_ok=True)
    log("device:", device, "| torch", torch.__version__)

    log("loading data")
    train = vitaminc("train", a.train_vitaminc, a.seed) + fever("train", a.train_fever, a.seed)
    n_extra = 0
    if a.extra:
        ex = extra(a.extra, a.extra_repeat); n_extra = len(ex); train += ex
    random.shuffle(train)
    sets = {
        "vitaminc_test": vitaminc("test", a.eval_size, a.seed),
        "fever_test": fever("test", a.eval_size, a.seed),
    }
    val = vitaminc("validation", a.eval_size, a.seed)
    log(f"train {len(train)} (own examples {n_extra}) | eval {({k: len(v) for k, v in sets.items()})}")

    tok = AutoTokenizer.from_pretrained(a.base)
    model = AutoModelForSequenceClassification.from_pretrained(a.base).to(device)
    order = head_order(model)
    log("params:", round(sum(p.numel() for p in model.parameters()) / 1e6, 1), "M | head order:", order)

    metrics = {"base": a.base, "train_examples": len(train), "own_examples": n_extra, "device": device,
               "settings": {k: v for k, v in vars(a).items() if k not in ("extra",)}}
    log("evaluating the starting model")
    metrics["before"] = evaluate(model, sets, tok, order, device, a.batch * 2, a.max_len)

    loader = DataLoader(train, batch_size=a.batch, shuffle=True, collate_fn=Batcher(tok, a.max_len), num_workers=0)
    steps = max(1, int(len(loader) * a.epochs))
    opt = torch.optim.AdamW(model.parameters(), lr=a.lr, weight_decay=0.01)
    sched = get_linear_schedule_with_warmup(opt, int(0.06 * steps), steps)
    scaler = torch.amp.GradScaler("cuda", enabled=device == "cuda")
    lab_to_out = torch.tensor(order, device=device)       # our label index -> the head's output index
    model.train()
    step, t0, run = 0, time.time(), 0.0
    while step < steps:
        for batch in loader:
            batch = {k: v.to(device) for k, v in batch.items()}
            gold = lab_to_out[batch.pop("labels")]
            with torch.autocast(device_type="cuda", dtype=torch.float16, enabled=device == "cuda"):
                loss = torch.nn.functional.cross_entropy(model(**batch).logits.float(), gold)
            opt.zero_grad(set_to_none=True)
            scaler.scale(loss).backward()
            scaler.unscale_(opt)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(opt); scaler.update(); sched.step()
            run = 0.98 * run + 0.02 * loss.item() if step else loss.item()
            step += 1
            if step % 200 == 0 or step == steps:
                log(f"step {step}/{steps}  loss {run:.4f}  {step / (time.time() - t0):.1f} it/s")
            if step >= steps:
                break

    log("evaluating the fine-tuned model")
    metrics["after"] = evaluate(model, sets, tok, order, device, a.batch * 2, a.max_len)
    metrics["validation_after"] = evaluate(model, {"vitaminc_validation": val}, tok, order, device, a.batch * 2, a.max_len)
    b, f = metrics["before"], metrics["after"]
    metrics["improved"] = all(f[k]["macro_f1"] >= b[k]["macro_f1"] - 0.005 for k in b) and any(
        f[k]["macro_f1"] > b[k]["macro_f1"] + 0.01 for k in b)

    # the saved model uses our label names, in the head's own order
    model.config.id2label = {order[i]: l for i, l in enumerate(LABELS)}
    model.config.label2id = {l: order[i] for i, l in enumerate(LABELS)}
    model.save_pretrained(os.path.join(a.out, "model")); tok.save_pretrained(os.path.join(a.out, "model"))
    onnx_rows = sets["vitaminc_test"][:1000] + sets["fever_test"][:500]   # 300 rows was too few to compare
    metrics["onnx"] = export_onnx(model, tok, order, onnx_rows, os.path.join(a.out, "onnx"), a.max_len, device)
    log("onnx:", metrics["onnx"])
    metrics["minutes"] = round((time.time() - t0) / 60, 1)
    with open(os.path.join(a.out, "metrics.json"), "w") as fp:
        json.dump(metrics, fp, indent=2)
    log("done. improved over the starting model:", metrics["improved"])


if __name__ == "__main__":
    main()
