"""Stage 9 evaluation tests.

All tests are offline and deterministic — no file I/O, no network.
Internal functions are tested directly; the markdown report is tested via
its required structural contracts.

Test layers (doc 12 §2):
  - Unit: pure helper functions (_precision_at_k, _calibration_data, etc.)
  - Invariant: memorization gate, SHAP dominance, population/target framing in report
  - Integration smoke: full _compute_metrics on a tiny synthetic dataset
"""

import json

import numpy as np
import pandas as pd
import pytest

from procurement_ml.config import EvaluationConfig
from procurement_ml.pipeline.evaluation import (
    _POPULATION_CAVEAT,
    _TARGET_FRAMING,
    _calibration_data,
    _compute_metrics,
    _decile_lift,
    _fmt,
    _fmt_pct,
    _json_default,
    _maturity_stats,
    _memorization_verdict,
    _operating_points,
    _precision_at_k,
    _render_markdown,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config(**kwargs) -> EvaluationConfig:
    defaults = dict(
        splits_dir="data/derived/splits",
        model_dir="models",
        output_dir="reports",
        precision_at_k=[10, 20],
        memorization_drop_tolerance=0.10,
    )
    defaults.update(kwargs)
    return EvaluationConfig(**defaults)


def _make_df(n: int = 60, n_features: int = 3, pos_rate: float = 0.3, seed: int = 0) -> pd.DataFrame:
    """Synthetic split DataFrame with violations and metadata."""
    rng = np.random.default_rng(seed)
    data: dict = {f"feature_{i}": rng.standard_normal(n) for i in range(n_features)}
    n_pos = max(1, int(n * pos_rate))
    violation = np.zeros(n, dtype=int)
    violation[:n_pos] = 1
    rng.shuffle(violation)
    data["violation"] = violation
    data["tender_id"] = [f"t{i}" for i in range(n)]
    data["ref_time"] = ["2026-01-15"] * n
    data["immature_label"] = [i % 4 == 0 for i in range(n)]  # 25% immature
    return pd.DataFrame(data)


def _make_scores(n: int = 60, seed: int = 1) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.random(n).astype(float)


# ---------------------------------------------------------------------------
# _precision_at_k
# ---------------------------------------------------------------------------

def test_precision_at_k_returns_none_when_no_positives():
    y = np.zeros(10, dtype=int)
    s = np.linspace(0, 1, 10)
    assert _precision_at_k(y, s, k=5) is None


def test_precision_at_k_returns_none_for_empty():
    assert _precision_at_k(np.array([]), np.array([]), k=5) is None


def test_precision_at_k_perfect_ranking():
    # Top 5 scores correspond exactly to the 5 positives.
    y = np.array([1, 1, 1, 1, 1, 0, 0, 0, 0, 0])
    s = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0])
    assert _precision_at_k(y, s, k=5) == 1.0


def test_precision_at_k_worst_ranking():
    # All positives are at the bottom; precision@5 on top-5 all-negatives = 0.
    y = np.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1])
    s = np.array([0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1, 0.0])
    assert _precision_at_k(y, s, k=5) == 0.0


def test_precision_at_k_clamps_to_n():
    # k larger than n should not crash; uses all rows.
    y = np.array([1, 0, 1])
    s = np.array([0.9, 0.5, 0.1])
    result = _precision_at_k(y, s, k=100)
    assert result is not None
    assert 0.0 <= result <= 1.0


def test_precision_at_k_mixed():
    # Top 3 are [1, 1, 0] → precision = 2/3
    y = np.array([1, 1, 0, 0, 0])
    s = np.array([0.9, 0.8, 0.7, 0.5, 0.3])
    result = _precision_at_k(y, s, k=3)
    assert abs(result - 2 / 3) < 1e-9


# ---------------------------------------------------------------------------
# _decile_lift
# ---------------------------------------------------------------------------

def test_decile_lift_returns_empty_when_no_positives():
    y = np.zeros(50, dtype=int)
    s = np.linspace(0, 1, 50)
    assert _decile_lift(y, s) == []


def test_decile_lift_returns_ten_deciles():
    y = (np.arange(100) < 30).astype(int)  # 30% positives
    s = np.linspace(1, 0, 100)  # decreasing scores
    result = _decile_lift(y, s)
    assert len(result) == 10
    for i, d in enumerate(result, start=1):
        assert d["decile"] == i
        assert "positive_rate" in d
        assert "lift" in d
        assert d["n"] > 0


def test_decile_lift_top_decile_has_highest_rate_for_perfect_ranker():
    n = 100
    y = np.zeros(n, dtype=int)
    y[:30] = 1  # top 30 rows are positive
    s = np.linspace(1, 0, n)  # perfect descending ranker
    result = _decile_lift(y, s)
    # Top decile (decile 1) should contain all 30% positives → lift ~3.33
    assert result[0]["positive_rate"] > result[-1]["positive_rate"]
    assert result[0]["lift"] is not None and result[0]["lift"] > 1.0


# ---------------------------------------------------------------------------
# _calibration_data
# ---------------------------------------------------------------------------

def test_calibration_data_empty_returns_empty():
    assert _calibration_data(np.array([]), np.array([])) == []


def test_calibration_data_rows_sum_to_total():
    rng = np.random.default_rng(42)
    y = rng.integers(0, 2, size=100)
    s = rng.random(100)
    bins = _calibration_data(y, s, n_bins=10)
    total = sum(b["n"] for b in bins)
    assert total == 100


def test_calibration_data_bins_in_range():
    rng = np.random.default_rng(5)
    y = rng.integers(0, 2, size=80)
    s = rng.random(80)
    bins = _calibration_data(y, s)
    for b in bins:
        assert 0.0 <= b["mean_predicted"] <= 1.0
        assert 0.0 <= b["fraction_positive"] <= 1.0
        assert b["n"] > 0


def test_calibration_data_n_bins_respected():
    rng = np.random.default_rng(7)
    y = rng.integers(0, 2, size=200)
    s = rng.random(200)
    bins = _calibration_data(y, s, n_bins=5)
    # At most 5 bins (some may be empty)
    assert len(bins) <= 5


# ---------------------------------------------------------------------------
# _maturity_stats
# ---------------------------------------------------------------------------

def test_maturity_stats_empty_df():
    df = pd.DataFrame()
    result = _maturity_stats(df)
    assert result["n_rows"] == 0
    assert result["immature_share"] is None


def test_maturity_stats_all_mature():
    df = pd.DataFrame({
        "immature_label": [False] * 10,
        "violation": [0, 1, 0, 1, 0, 0, 1, 0, 0, 1],
    })
    result = _maturity_stats(df)
    assert result["immature_share"] == 0.0
    assert result["positive_rate_mature"] == pytest.approx(4 / 10)
    assert result.get("positive_rate_immature") is None  # no immature rows


def test_maturity_stats_mixed():
    df = pd.DataFrame({
        "immature_label": [True, True, False, False, False],
        "violation":      [0,    0,    1,     0,     1],
    })
    result = _maturity_stats(df)
    assert result["immature_share"] == pytest.approx(2 / 5)
    assert result["positive_rate_immature"] == pytest.approx(0.0)
    assert result["positive_rate_mature"] == pytest.approx(2 / 3)


def test_maturity_stats_no_violation_column():
    df = pd.DataFrame({"immature_label": [True, False, False]})
    result = _maturity_stats(df)
    assert result["n_rows"] == 3
    # Should not crash; positive_rate keys should be absent
    assert "positive_rate_mature" not in result


# ---------------------------------------------------------------------------
# _memorization_verdict
# ---------------------------------------------------------------------------

def test_memorization_verdict_gate_passes():
    temporal = {"pr_auc": 0.60}
    grouped = {"pr_auc": 0.55}  # drop = 0.05, tolerance = 0.10
    verdict = _memorization_verdict(temporal, grouped, {}, tolerance=0.10)
    assert verdict["gate_applicable"] is True
    assert verdict["passed"] is True
    assert pytest.approx(verdict["drop"], abs=1e-9) == 0.05


def test_memorization_verdict_gate_fails():
    temporal = {"pr_auc": 0.70}
    grouped = {"pr_auc": 0.50}  # drop = 0.20, tolerance = 0.10
    verdict = _memorization_verdict(temporal, grouped, {}, tolerance=0.10)
    assert verdict["gate_applicable"] is True
    assert verdict["passed"] is False
    assert verdict["drop"] == pytest.approx(0.20, abs=1e-9)
    assert "FAIL" in verdict["verdict"]


def test_memorization_verdict_gate_not_applicable_no_grouped():
    temporal = {"pr_auc": 0.65}
    verdict = _memorization_verdict(temporal, {}, {}, tolerance=0.10)
    assert verdict["gate_applicable"] is False
    assert verdict["passed"] is None
    assert verdict["drop"] is None
    assert "NOT APPLICABLE" in verdict["verdict"]


def test_memorization_verdict_gate_not_applicable_temporal_none():
    temporal = {"pr_auc": None}
    grouped = {"pr_auc": 0.50}
    verdict = _memorization_verdict(temporal, grouped, {}, tolerance=0.10)
    assert verdict["gate_applicable"] is False


def test_memorization_verdict_shap_dominant_feature_detected():
    shap_importance = {"buyer_proxy": 0.80, "feature_b": 0.10, "feature_c": 0.10}
    verdict = _memorization_verdict({"pr_auc": 0.60}, {"pr_auc": 0.55}, shap_importance, 0.10)
    assert verdict["shap_dominant_feature"] == "buyer_proxy"
    assert "shap_warning" in verdict


def test_memorization_verdict_no_dominant_feature():
    shap_importance = {"a": 0.4, "b": 0.35, "c": 0.25}
    verdict = _memorization_verdict({"pr_auc": 0.60}, {"pr_auc": 0.55}, shap_importance, 0.10)
    assert verdict["shap_dominant_feature"] is None
    assert "shap_warning" not in verdict


def test_memorization_verdict_empty_shap():
    verdict = _memorization_verdict({"pr_auc": 0.60}, {"pr_auc": 0.55}, {}, 0.10)
    assert verdict["shap_dominant_feature"] is None


# ---------------------------------------------------------------------------
# _operating_points
# ---------------------------------------------------------------------------

def test_operating_points_returns_empty_when_no_positives():
    y = np.zeros(20, dtype=int)
    s = np.random.default_rng(0).random(20)
    assert _operating_points(y, s) == []


def test_operating_points_returns_list_of_dicts():
    rng = np.random.default_rng(42)
    y = (rng.random(50) > 0.7).astype(int)
    s = rng.random(50)
    ops = _operating_points(y, s)
    assert isinstance(ops, list)
    assert len(ops) >= 1
    for op in ops:
        assert "threshold" in op
        assert "precision" in op
        assert "recall" in op
        assert "f1" in op
        assert "n_flagged" in op


def test_operating_points_no_duplicate_thresholds():
    rng = np.random.default_rng(9)
    y = (rng.random(60) > 0.6).astype(int)
    s = rng.random(60)
    ops = _operating_points(y, s)
    thresholds = [op["threshold"] for op in ops]
    assert len(thresholds) == len(set(thresholds))


# ---------------------------------------------------------------------------
# _fmt / _fmt_pct
# ---------------------------------------------------------------------------

def test_fmt_none_returns_dash():
    assert _fmt(None) == "—"


def test_fmt_float_rounds():
    assert _fmt(0.12345678, digits=4) == "0.1235"


def test_fmt_string_passthrough():
    assert _fmt("hello") == "hello"


def test_fmt_pct_none_returns_dash():
    assert _fmt_pct(None) == "—"


def test_fmt_pct_scales_to_percent():
    assert _fmt_pct(0.1234, digits=1) == "12.3%"


# ---------------------------------------------------------------------------
# _json_default
# ---------------------------------------------------------------------------

def test_json_default_handles_np_float64():
    val = _json_default(np.float64(3.14))
    assert isinstance(val, float)
    assert abs(val - 3.14) < 1e-9


def test_json_default_handles_np_int64():
    val = _json_default(np.int64(42))
    assert isinstance(val, int)
    assert val == 42


def test_json_default_handles_np_array():
    val = _json_default(np.array([1.0, 2.0]))
    assert val == [1.0, 2.0]


def test_json_default_raises_for_unknown():
    with pytest.raises(TypeError):
        _json_default(object())


# ---------------------------------------------------------------------------
# _render_markdown — report contract assertions
# ---------------------------------------------------------------------------

def _minimal_report() -> dict:
    """Minimal report dict for markdown contract tests."""
    return {
        "run_id": "test_run_abc",
        "label_asof": "2026-06-01",
        "population_caveat": _POPULATION_CAVEAT,
        "target_framing": _TARGET_FRAMING,
        "pu_framing": "PU framing note.",
        "model_family": "xgboost",
        "n_features": 5,
        "temporal_test": {
            "n_rows": 100,
            "n_positives": 15,
            "positive_rate": 0.15,
            "pr_auc": 0.612,
            "brier_score": 0.121,
            "precision_at_10": 0.7,
            "precision_at_20": 0.6,
            "calibration": [],
            "decile_lift": [],
            "operating_points": [],
        },
        "grouped_buyer_test": {
            "pr_auc": 0.58,
        },
        "memorization": {
            "gate_applicable": True,
            "passed": True,
            "temporal_pr_auc": 0.612,
            "grouped_pr_auc": 0.58,
            "drop": 0.032,
            "tolerance": 0.10,
            "shap_dominant_feature": None,
            "verdict": "PASS — drop 0.0320 within tolerance 0.10.",
        },
        "maturity": {
            "n_rows": 100,
            "immature_share": 0.12,
            "positive_rate_mature": 0.18,
            "positive_rate_immature": 0.05,
        },
    }


def test_render_markdown_contains_population_caveat():
    md = _render_markdown(_minimal_report())
    assert "UF-funded-CPV population" in md


def test_render_markdown_contains_target_framing():
    md = _render_markdown(_minimal_report())
    assert "P(SASU would investigate and confirm a violation)" in md


def test_render_markdown_contains_label_asof():
    md = _render_markdown(_minimal_report())
    assert "2026-06-01" in md


def test_render_markdown_contains_pr_auc():
    md = _render_markdown(_minimal_report())
    assert "PR-AUC" in md
    assert "0.6120" in md  # formatted to 4 decimal places


def test_render_markdown_contains_memorization_section():
    md = _render_markdown(_minimal_report())
    assert "Memorization Audit" in md
    assert "PASS" in md


def test_render_markdown_contains_caveats_section():
    md = _render_markdown(_minimal_report())
    assert "Caveats" in md
    assert "PU framing" in md


def test_render_markdown_contains_not_corrupt_framing():
    md = _render_markdown(_minimal_report())
    assert "not 'is corrupt'" in md


def test_render_markdown_gate_fail_shows_fail_badge():
    report = _minimal_report()
    report["memorization"]["passed"] = False
    report["memorization"]["verdict"] = "FAIL — drop 0.25 exceeds tolerance."
    md = _render_markdown(report)
    assert "✗ FAIL" in md


def test_render_markdown_shap_warning_included_when_present():
    report = _minimal_report()
    report["memorization"]["shap_dominant_feature"] = "buyer_proxy"
    report["memorization"]["shap_warning"] = "Feature 'buyer_proxy' carries >50% SHAP mass."
    md = _render_markdown(report)
    assert "buyer_proxy" in md
    assert "SHAP mass" in md


def test_render_markdown_is_valid_utf8_string():
    md = _render_markdown(_minimal_report())
    assert isinstance(md, str)
    md.encode("utf-8")  # must not raise


def test_render_markdown_run_id_in_title():
    md = _render_markdown(_minimal_report())
    assert "test_run_abc" in md


# ---------------------------------------------------------------------------
# Integration smoke: _compute_metrics on tiny real model
# ---------------------------------------------------------------------------

def test_compute_metrics_smoke():
    """Train a tiny RF model and verify _compute_metrics returns expected keys."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.isotonic import IsotonicRegression

    rng = np.random.default_rng(0)
    n_train, n_test = 80, 40
    features = ["f0", "f1", "f2"]

    X_train = rng.standard_normal((n_train, len(features)))
    y_train = (rng.random(n_train) > 0.7).astype(int)
    X_test = rng.standard_normal((n_test, len(features)))
    y_test = (rng.random(n_test) > 0.7).astype(int)

    model = RandomForestClassifier(n_estimators=10, random_state=0)
    model.fit(X_train, y_train)

    val_probs = model.predict_proba(X_train)[:, 1]
    cal = IsotonicRegression(out_of_bounds="clip")
    cal.fit(val_probs, y_train)

    test_df = pd.DataFrame(X_test, columns=features)
    test_df["violation"] = y_test
    test_df["immature_label"] = [i % 5 == 0 for i in range(n_test)]
    test_df["tender_id"] = [f"t{i}" for i in range(n_test)]

    metrics = _compute_metrics(test_df, features, model, "random_forest", cal, [5, 10])

    # Required keys present
    assert "pr_auc" in metrics
    assert "brier_score" in metrics
    assert "precision_at_5" in metrics
    assert "precision_at_10" in metrics
    assert "calibration" in metrics
    assert "decile_lift" in metrics
    assert "operating_points" in metrics
    assert metrics["n_rows"] == n_test
    assert metrics["n_positives"] == int(y_test.sum())

    # PR-AUC is None only if zero positives
    if y_test.sum() > 0:
        assert metrics["pr_auc"] is not None
        assert 0.0 <= metrics["pr_auc"] <= 1.0


def test_compute_metrics_no_features_returns_error():
    """If no selected features appear in the split, return error dict without crashing."""
    from sklearn.isotonic import IsotonicRegression

    class DummyModel:
        def predict_proba(self, X):
            return np.column_stack([np.zeros(len(X)), np.ones(len(X))])

    cal = IsotonicRegression(out_of_bounds="clip")
    cal.fit(np.array([0.5]), np.array([0]))

    df = pd.DataFrame({"violation": [0, 1], "immature_label": [False, False]})
    result = _compute_metrics(df, ["missing_feature"], DummyModel(), "random_forest", cal, [5])
    assert "error" in result


def test_compute_metrics_zero_positives_returns_none_pr_auc():
    """Zero positives in the split → PR-AUC is None (undefined)."""
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.isotonic import IsotonicRegression

    rng = np.random.default_rng(10)
    n = 30
    features = ["f0", "f1"]

    X = rng.standard_normal((n, 2))
    y_train = np.array([1] * 15 + [0] * 15)
    model = RandomForestClassifier(n_estimators=5, random_state=0)
    model.fit(X, y_train)

    val_probs = model.predict_proba(X)[:, 1]
    cal = IsotonicRegression(out_of_bounds="clip")
    cal.fit(val_probs, y_train)

    test_df = pd.DataFrame(X, columns=features)
    test_df["violation"] = 0  # all negative
    test_df["immature_label"] = False

    metrics = _compute_metrics(test_df, features, model, "random_forest", cal, [5])
    assert metrics["pr_auc"] is None
    assert metrics["brier_score"] is None


# ---------------------------------------------------------------------------
# EvaluationConfig smoke
# ---------------------------------------------------------------------------

def test_evaluation_config_defaults():
    cfg = EvaluationConfig()
    assert cfg.precision_at_k == [50, 100, 200]
    assert cfg.memorization_drop_tolerance == pytest.approx(0.10)
    assert cfg.run_id is None


def test_evaluation_config_custom_run_id():
    cfg = EvaluationConfig(run_id="abc123")
    assert cfg.run_id == "abc123"


def test_evaluation_config_serializes_to_json():
    cfg = EvaluationConfig()
    data = json.loads(cfg.model_dump_json())
    assert "memorization_drop_tolerance" in data
    assert "run_id" in data
