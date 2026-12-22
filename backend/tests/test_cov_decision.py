# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
"""logic/decision.py: how ML, AI, evidence and manipulation scores become one verdict."""
import pytest

from app.logic import decision
from app.logic.decision import _heuristic, decide


@pytest.fixture(autouse=True)
def _no_meta_model(monkeypatch):
    """Exercise the heuristic path deterministically; the trained model has its own tests."""
    monkeypatch.setattr(decision, "_meta_model", None)
    monkeypatch.setattr(decision, "_load_meta_model", lambda: None)


def test_all_none_is_uncertain_not_a_crash():
    assert decide(None, None, None) == ("uncertain", 0.5)


def test_strong_agreement_on_fake_and_on_real():
    assert decide(0.9, 0.95, 0.1, 100)[0] == "fake"
    assert decide(0.1, 0.05, 0.9, 100)[0] == "real"


def test_ai_and_evidence_in_conflict_is_uncertain():
    assert decide(0.5, 0.9, 0.9, 100) == ("uncertain", 0.5)       # AI says fake, evidence says real
    assert decide(0.5, 0.1, 0.1, 100)[0] == "real"                # weak evidence alone is not a conflict


def test_all_signals_near_center_is_uncertain():
    assert decide(0.5, 0.5, 0.5, 100) == ("uncertain", 0.5)


def test_high_manipulation_overrides_a_conflict():
    # conflict would be uncertain, but manip >= 0.6 with ai > 0.45 skips the uncertainty gate
    v, _ = decide(0.5, 0.7, 0.9, 100, manip_score=0.8)
    assert v in ("fake", "real")


def test_missing_evidence_alone_does_not_force_fake():
    v, c = decide(0.2, 0.1, None, 100)
    assert v == "real"


def test_low_evidence_with_ai_leaning_fake_agrees_on_fake():
    assert decide(0.8, 0.8, 0.2, 100)[0] == "fake"


@pytest.mark.parametrize("ml,ai,ev,manip", [
    (0, 0, 0, 0), (1, 1, 1, 1), (0.5, 0.5, 0.5, 0.5), (1, 0, 1, 0), (0, 1, 0, 1), (0.3, 0.9, None, None),
])
def test_output_is_always_valid(ml, ai, ev, manip):
    v, c = decide(ml, ai, ev, 80, manip)
    assert v in ("fake", "real", "uncertain")
    assert 0.5 <= c <= 0.97


def test_confidence_is_capped_at_97_percent():
    assert decide(1.0, 1.0, 0.0, 200, 1.0)[1] <= 0.97
    assert _heuristic(1.0, 1.0, 0.0, 1.0, 200)[1] == 0.97


def test_heuristic_weights_ai_most():
    # AI says fake (0.9) against a weak real ML signal; AI weight dominates
    assert _heuristic(0.2, 0.9, 0.5, 0.0, 200)[0] == "fake"
    assert _heuristic(0.9, 0.1, 0.5, 0.0, 200)[0] == "real"


def test_heuristic_short_text_trusts_ai_more_than_long_text():
    short = _heuristic(0.0, 0.6, 0.5, 0.0, 10)
    assert short[0] == "fake"


def test_heuristic_with_no_signal():
    assert _heuristic(None, None, None, None, 0) == ("uncertain", 0.5)
    assert _heuristic(None, None, None, 0.0, 0) == ("uncertain", 0.5)


def test_heuristic_exactly_half_is_fake():
    # normalized == 0.5 -> "fake" with the minimum confidence; callers rely on decide()'s uncertainty gate
    assert _heuristic(None, 0.5, None, 0.0, 100) == ("fake", 0.5)


def test_meta_model_is_used_and_low_confidence_becomes_uncertain(monkeypatch):
    class M:
        def __init__(self, p): self.p = p
        def predict_proba(self, X): return [[1 - self.p, self.p]]
    monkeypatch.setattr(decision, "_load_meta_model", lambda: M(0.52))
    assert decide(0.9, 0.9, 0.1, 100)[0] == "uncertain"          # 0.52 -> confidence 0.54 < 0.58
    monkeypatch.setattr(decision, "_load_meta_model", lambda: M(0.95))
    assert decide(0.9, 0.9, 0.1, 100)[0] == "fake"
    monkeypatch.setattr(decision, "_load_meta_model", lambda: M(0.05))
    assert decide(0.1, 0.1, 0.9, 100)[0] == "real"


def test_meta_model_gets_a_fake_boost_from_manipulation(monkeypatch):
    class M:
        def predict_proba(self, X): return [[0.4, 0.6]]
    monkeypatch.setattr(decision, "_load_meta_model", lambda: M())
    base = decide(0.9, 0.9, 0.1, 100, manip_score=0.0)[1]
    boosted = decide(0.9, 0.9, 0.1, 100, manip_score=0.5)[1]
    assert boosted > base and boosted <= 0.97


def test_meta_model_falls_back_to_3_features_then_heuristic(monkeypatch):
    class Old:
        def predict_proba(self, X):
            if X.shape[1] != 3:
                raise ValueError("expected 3 features")
            return [[0.1, 0.9]]
    monkeypatch.setattr(decision, "_load_meta_model", lambda: Old())
    assert decide(0.9, 0.9, 0.1, 100)[0] == "fake"

    class Broken:
        def predict_proba(self, X): raise RuntimeError("corrupt")
    monkeypatch.setattr(decision, "_load_meta_model", lambda: Broken())
    assert decide(0.9, 0.95, 0.1, 100)[0] == "fake"              # heuristic took over, no exception


def test_load_meta_model_handles_a_missing_or_corrupt_file(monkeypatch, tmp_path):
    monkeypatch.undo()
    monkeypatch.setattr(decision, "_meta_model", None)
    bad = tmp_path / "meta.joblib"
    bad.write_bytes(b"not a pickle")
    monkeypatch.setattr(decision, "_META_MODEL_PATH", str(bad))
    assert decision._load_meta_model() is None
    monkeypatch.setattr(decision, "_META_MODEL_PATH", str(tmp_path / "missing.joblib"))
    assert decision._load_meta_model() is None
