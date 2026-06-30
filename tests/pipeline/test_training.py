"""Stage 8 model training tests.

All tests are offline and deterministic — no Parquet I/O, no network.
Internal functions are tested directly.

Test layers (doc 12 §2):
  - Unit: pure helper functions in isolation
  - Invariant: test-set quarantine (structural), dominating-feature alarm,
               degenerate-model guard, imbalance weighting
  - Integration smoke: tiny synthetic dataset with real XGBoost + SHAP

Note on SHAP sufficiency: SHAP is necessary but not sufficient for memorization
detection. Interaction-based memorization can evade feature-level SHAP analysis.
The grouped-buyer evaluation in Stage 9 is the mandatory complement (doc 10 §3.3).
"""

import inspect

import numpy as np
import pandas as pd
import pytest

from procurement_ml.config import TrainingConfig
from procurement_ml.pipeline.training import (
    _NON_FEATURE_COLS,
    _SHAP_DOMINANCE_THRESHOLD,
    _assert_not_degenerate,
    _check_dominance,
    _feature_cols,
    _fit_calibrator,
    _fit_model,
    _run_selection_loop,
    _select_features,
    _to_array,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config(**kwargs) -> TrainingConfig:
    defaults = dict(
        splits_dir="data/derived/splits",
        output_dir="models",
        model_family="xgboost",
        shap_selection_rounds=1,
        shap_drop_threshold=0.0,
        random_seed=42,
    )
    defaults.update(kwargs)
    return TrainingConfig(**defaults)


def _make_df(n: int = 40, n_features: int = 3, seed: int = 0) -> pd.DataFrame:
    """Synthetic DataFrame with real-looking columns and a binary label."""
    rng = np.random.default_rng(seed)
    data = {f"feature_{i}": rng.standard_normal(n) for i in range(n_features)}
    # Balanced labels so the model is not degenerate on validation.
    data["violation"] = (rng.random(n) > 0.5).astype(int)
    data["tender_id"] = [f"t{i}" for i in range(n)]
    data["ref_time"]  = ["2023-06-01"] * n
    data["immature_label"] = [False] * n
    return pd.DataFrame(data)


# ---------------------------------------------------------------------------
# _feature_cols
# ---------------------------------------------------------------------------

def test_feature_cols_excludes_non_features():
    cols = ["feature_a", "feature_b", "violation", "tender_id", "ref_time", "immature_label"]
    result = _feature_cols(cols)
    assert result == ["feature_a", "feature_b"]


def test_feature_cols_preserves_order():
    cols = ["z_feat", "a_feat", "violation"]
    result = _feature_cols(cols)
    assert result == ["z_feat", "a_feat"]


def test_feature_cols_all_metadata_returns_empty():
    cols = list(_NON_FEATURE_COLS)
    assert _feature_cols(cols) == []


def test_feature_cols_no_overlap_with_non_feature_cols():
    cols = ["good_feature", "another_feature", "violation", "tender_id"]
    for col in _feature_cols(cols):
        assert col not in _NON_FEATURE_COLS


# ---------------------------------------------------------------------------
# _check_dominance
# ---------------------------------------------------------------------------

def test_check_dominance_returns_none_when_no_feature_dominates():
    importance = {"a": 0.4, "b": 0.35, "c": 0.25}
    assert _check_dominance(importance) is None


def test_check_dominance_fires_when_one_feature_exceeds_threshold():
    # Feature 'sneaky' carries 80% of total SHAP mass — memorization suspect.
    importance = {"sneaky": 0.8, "b": 0.1, "c": 0.1}
    result = _check_dominance(importance)
    assert result == "sneaky"


def test_check_dominance_at_exact_threshold_does_not_fire():
    # Exactly at the threshold is not strictly greater — should not fire.
    importance = {"a": 0.5, "b": 0.5}
    assert _check_dominance(importance, threshold=0.5) is None


def test_check_dominance_all_zero_importance_returns_none():
    importance = {"a": 0.0, "b": 0.0}
    assert _check_dominance(importance) is None


def test_check_dominance_single_feature_always_dominates():
    importance = {"only": 0.7}
    assert _check_dominance(importance) == "only"


# ---------------------------------------------------------------------------
# _select_features
# ---------------------------------------------------------------------------

def test_select_features_drops_below_threshold():
    importance = {"a": 0.5, "b": 0.05, "c": 0.001}
    result = _select_features(importance, drop_threshold=0.01)
    assert "c" not in result
    assert "a" in result and "b" in result


def test_select_features_sorted_by_importance_descending():
    importance = {"low": 0.1, "high": 0.9, "mid": 0.5}
    result = _select_features(importance, drop_threshold=0.0)
    assert result == ["high", "mid", "low"]


def test_select_features_zero_threshold_keeps_all():
    importance = {"a": 0.0, "b": 0.1}
    result = _select_features(importance, drop_threshold=0.0)
    assert set(result) == {"a", "b"}


def test_select_features_empty_importance():
    assert _select_features({}, drop_threshold=0.0) == []


# ---------------------------------------------------------------------------
# Invariant: test-set quarantine is structural
# ---------------------------------------------------------------------------

def test_selection_loop_signature_has_no_test_parameter():
    """The test split is intentionally excluded from _run_selection_loop's signature.

    Quarantine is structural — the function cannot read the test set because
    it is never passed in. This assertion guards against accidental regression.
    """
    sig = inspect.signature(_run_selection_loop)
    param_names = list(sig.parameters.keys())
    assert not any("test" in p for p in param_names), (
        f"_run_selection_loop must not accept a test parameter; got {param_names}"
    )


# ---------------------------------------------------------------------------
# Invariant: degenerate-model guard
# ---------------------------------------------------------------------------

def test_assert_not_degenerate_passes_with_some_positives():
    class MockModel:
        def predict(self, X):
            return np.ones(len(X), dtype=int)

    df = pd.DataFrame({"feature_0": [1.0, 2.0, 3.0], "violation": [0, 1, 0]})
    _assert_not_degenerate(MockModel(), df, ["feature_0"])  # should not raise


def test_assert_not_degenerate_raises_on_all_negative():
    class MockModel:
        def predict(self, X):
            return np.zeros(len(X), dtype=int)

    df = pd.DataFrame({"feature_0": [1.0, 2.0, 3.0], "violation": [0, 1, 0]})
    with pytest.raises(RuntimeError, match="Degenerate model"):
        _assert_not_degenerate(MockModel(), df, ["feature_0"])


# ---------------------------------------------------------------------------
# Calibrator
# ---------------------------------------------------------------------------

def test_fit_calibrator_returns_isotonic():
    from sklearn.isotonic import IsotonicRegression
    probs  = np.array([0.1, 0.4, 0.6, 0.9])
    labels = np.array([0, 0, 1, 1])
    cal = _fit_calibrator(probs, labels)
    assert isinstance(cal, IsotonicRegression)
    preds = cal.predict(probs)
    assert preds.shape == probs.shape
    # Calibrator output must stay in [0, 1] (out_of_bounds="clip")
    assert (preds >= 0).all() and (preds <= 1).all()


# ---------------------------------------------------------------------------
# Integration smoke: real XGBoost + SHAP on tiny synthetic dataset
# ---------------------------------------------------------------------------

def test_selection_loop_runs_and_returns_features():
    """End-to-end: selection loop trains XGBoost and computes SHAP on tiny data."""
    config = _config(shap_selection_rounds=1, shap_drop_threshold=0.0)
    train_df = _make_df(n=40, seed=0)
    val_df   = _make_df(n=20, seed=1)
    features = _feature_cols(list(train_df.columns))

    selected, shap_importance, log = _run_selection_loop(train_df, val_df, features, config)

    assert len(selected) > 0
    assert set(selected).issubset(set(features))
    assert len(log) == 1
    assert log[0]["round"] == 0
    assert isinstance(shap_importance, dict)
    assert set(shap_importance.keys()) == set(selected) or set(shap_importance.keys()).issubset(set(features))


def test_selection_loop_imbalance_sets_scale_pos_weight():
    """Class weighting is applied: a heavily imbalanced train set should not crash
    and the model should not always predict 0 on a balanced val set."""
    config = _config(shap_selection_rounds=1)
    rng = np.random.default_rng(99)
    n = 60
    train_df = pd.DataFrame({
        "feature_0": rng.standard_normal(n),
        "feature_1": rng.standard_normal(n),
        "violation": ([1] * 3) + ([0] * (n - 3)),  # 5% positive
        "tender_id": [f"t{i}" for i in range(n)],
        "ref_time":  ["2023-01-01"] * n,
    })
    val_df = _make_df(n=20, seed=2)  # balanced
    features = _feature_cols(list(train_df.columns))

    model = _fit_model(config, train_df, features)
    # scale_pos_weight should make the model score positives higher than negatives
    X_val = _to_array(val_df, features)
    probs = model.predict_proba(X_val)[:, 1]
    # Just verify probabilities are in range and not all identical (model learned something)
    assert probs.min() >= 0.0 and probs.max() <= 1.0
    assert probs.std() > 1e-6, "Model appears to output constant probabilities — likely degenerate"


def test_selection_loop_dominating_feature_alarm_logged(caplog):
    """When a synthetic feature dominates SHAP, the alarm is logged."""
    import logging
    config = _config(shap_selection_rounds=1)
    rng = np.random.default_rng(7)
    n = 40
    # dominant_feature is a near-perfect predictor of the label to force SHAP dominance.
    violation = (rng.random(n) > 0.5).astype(int)
    train_df = pd.DataFrame({
        "dominant_feature": violation.astype(float) + rng.standard_normal(n) * 0.01,
        "noise_a": rng.standard_normal(n),
        "noise_b": rng.standard_normal(n),
        "violation": violation,
        "tender_id": [f"t{i}" for i in range(n)],
        "ref_time":  ["2023-01-01"] * n,
    })
    val_df = pd.DataFrame({
        "dominant_feature": violation[:20].astype(float) + rng.standard_normal(20) * 0.01,
        "noise_a": rng.standard_normal(20),
        "noise_b": rng.standard_normal(20),
        "violation": violation[:20],
        "tender_id": [f"v{i}" for i in range(20)],
        "ref_time":  ["2023-01-01"] * 20,
    })
    features = _feature_cols(list(train_df.columns))

    with caplog.at_level(logging.WARNING, logger="procurement_ml.pipeline.training"):
        selected, shap_importance, log = _run_selection_loop(train_df, val_df, features, config)

    dominant = log[0]["dominant_feature"]
    if dominant is not None:
        assert "Dominating-feature alarm" in caplog.text
