"""Stage 8 — model training with iterative SHAP-driven feature selection.

Loop (shap_selection_rounds iterations):
  1. Fit gradient boosting on train split
  2. Compute SHAP values on val split
  3. Drop features with mean |SHAP| < shap_drop_threshold
  4. Refit with remaining features

Test set is never touched during this loop.
Writes to models/{run_id}/: model binary, selected_features.json,
shap/importance.parquet, calibration.pkl, calibration.json, train_manifest.json.
"""

import dataclasses
import json
import logging
import pickle
import uuid
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import shap
from sklearn.isotonic import IsotonicRegression
from sklearn.metrics import average_precision_score

from procurement_ml import manifest
from procurement_ml.config import TrainingConfig

logger = logging.getLogger(__name__)

# Columns that are labels, identifiers, or metadata — not model inputs.
_NON_FEATURE_COLS: frozenset[str] = frozenset({
    "violation",
    "tender_id",
    "monitoring_id",
    "ref_time",
    "cutoff_date_signed",
    "label_asof",
    "date_created",
    "immature_label",
    "is_label_mature",
    "leakage_basis",
    "monitoring_status",
    "conclusion_date_published",
    "tender_main_cpv",
    "funder_id",
    "funder_name",
})

# Fraction of total SHAP mass a single feature may carry before the
# dominating-feature alarm fires (memorization suspect — v1's failure mode).
_SHAP_DOMINANCE_THRESHOLD: float = 0.5


def run(config: TrainingConfig) -> None:
    train_path = config.splits_dir / "train.parquet"
    val_path   = config.splits_dir / "val.parquet"

    if not train_path.exists():
        raise FileNotFoundError(f"Train split not found: {train_path}")
    if not val_path.exists():
        raise FileNotFoundError(f"Val split not found: {val_path}")

    train_df = pq.read_table(str(train_path)).to_pandas()
    val_df   = pq.read_table(str(val_path)).to_pandas()

    logger.info("Loaded splits: train=%d  val=%d", len(train_df), len(val_df))

    feature_cols = _feature_cols(list(train_df.columns))
    logger.info("Initial feature set: %d columns", len(feature_cols))

    # SHAP-driven selection loop. The test split is NOT loaded here — quarantined until Stage 9.
    selected, shap_importance, iteration_log = _run_selection_loop(
        train_df, val_df, feature_cols, config
    )
    logger.info("Selected %d features after %d rounds", len(selected), len(iteration_log))

    # Final model fit on full training data with selected features.
    model = _fit_model(config, train_df, selected)

    val_labels = val_df["violation"].fillna(0).astype(int).to_numpy()
    val_probs  = model.predict_proba(_to_array(val_df, selected))[:, 1]
    calibrator = _fit_calibrator(val_probs, val_labels)

    val_pr_auc: float | None = (
        float(average_precision_score(val_labels, val_probs))
        if val_labels.sum() > 0 else None
    )
    logger.info("Validation PR-AUC (final model): %s", val_pr_auc)

    _assert_not_degenerate(model, val_df, selected)

    run_id  = uuid.uuid4().hex[:12]
    out_dir = config.output_dir / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    _save_model(model, config.model_family, out_dir)

    (out_dir / "feature_set.json").write_text(json.dumps({
        "features": selected,
        "n_features": len(selected),
        "iteration_log": iteration_log,
    }, indent=2))

    _save_shap_summary(shap_importance, out_dir)
    _save_calibrator(calibrator, out_dir)

    m = manifest.Manifest(
        stage="training",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(config.splits_dir)],
        output_path=str(out_dir),
        row_count=len(train_df),
        built_at=manifest.now_utc(),
        extra={
            "run_id": run_id,
            "model_family": config.model_family,
            "n_selected_features": len(selected),
            "val_pr_auc": val_pr_auc,
            "shap_selection_rounds": config.shap_selection_rounds,
            "shap_drop_threshold": config.shap_drop_threshold,
            "random_seed": config.random_seed,
            "label_mode": "option1",
            "test_set_quarantined": True,
        },
    )
    manifest_path = out_dir / "train_manifest.json"
    manifest_path.write_text(json.dumps(dataclasses.asdict(m), indent=2))
    logger.info("Stage 8 done: model written to %s", out_dir)


# ---------------------------------------------------------------------------
# Feature column selection
# ---------------------------------------------------------------------------

def _feature_cols(columns: list[str]) -> list[str]:
    """Return columns that are model inputs (exclude labels, metadata, identifiers)."""
    return [c for c in columns if c not in _NON_FEATURE_COLS]


# ---------------------------------------------------------------------------
# Model construction
# ---------------------------------------------------------------------------

def _fit_model(config: TrainingConfig, train_df: pd.DataFrame, features: list[str]):
    """Fit the chosen model family on the training split with class weighting."""
    X = _to_array(train_df, features)
    y = train_df["violation"].fillna(0).astype(int).to_numpy()

    pos = int(y.sum())
    neg = len(y) - pos
    scale_pos_weight = neg / pos if pos > 0 else 1.0

    if config.model_family == "xgboost":
        import xgboost as xgb
        model = xgb.XGBClassifier(
            n_estimators=300,
            max_depth=6,
            learning_rate=0.05,
            scale_pos_weight=scale_pos_weight,
            eval_metric="aucpr",
            random_state=config.random_seed,
            verbosity=0,
        )
    elif config.model_family == "lightgbm":
        import lightgbm as lgb
        model = lgb.LGBMClassifier(
            n_estimators=300,
            max_depth=6,
            learning_rate=0.05,
            scale_pos_weight=scale_pos_weight,
            random_state=config.random_seed,
            verbose=-1,
        )
    elif config.model_family == "random_forest":
        from sklearn.ensemble import RandomForestClassifier
        model = RandomForestClassifier(
            n_estimators=300,
            max_depth=8,
            class_weight="balanced",
            random_state=config.random_seed,
            n_jobs=-1,
        )
    else:
        raise ValueError(f"Unknown model_family: {config.model_family!r}")

    model.fit(X, y)
    return model


def _to_array(df: pd.DataFrame, features: list[str]) -> np.ndarray:
    """Extract and NaN-fill the feature matrix for a split."""
    return df[features].fillna(0).to_numpy()


# ---------------------------------------------------------------------------
# SHAP importance and selection
# ---------------------------------------------------------------------------

def _compute_shap_importance(
    model,
    X_val: np.ndarray,
    feature_names: list[str],
) -> dict[str, float]:
    """Return mean absolute SHAP value per feature computed on the validation array."""
    explainer = shap.TreeExplainer(model)
    shap_values = explainer.shap_values(X_val)
    # Binary classifiers in some frameworks return [neg_class, pos_class]
    if isinstance(shap_values, list):
        shap_values = shap_values[1]
    mean_abs = np.abs(shap_values).mean(axis=0)
    return dict(zip(feature_names, mean_abs.tolist()))


def _check_dominance(
    importance: dict[str, float],
    threshold: float = _SHAP_DOMINANCE_THRESHOLD,
) -> str | None:
    """Return the name of a dominating feature, or None if no single feature dominates.

    A feature dominates if its share of total mean |SHAP| mass exceeds threshold.
    This is the memorization-suspect alarm that v1 lacked.
    """
    total = sum(importance.values())
    if total == 0:
        return None
    for feat, val in sorted(importance.items(), key=lambda x: -x[1]):
        if val / total > threshold:
            return feat
    return None


def _select_features(importance: dict[str, float], drop_threshold: float) -> list[str]:
    """Return features with mean |SHAP| >= drop_threshold, ordered by importance desc."""
    return sorted(
        [f for f, v in importance.items() if v >= drop_threshold],
        key=lambda f: -importance[f],
    )


# ---------------------------------------------------------------------------
# SHAP-driven selection loop (test set structurally excluded)
# ---------------------------------------------------------------------------

def _run_selection_loop(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    initial_features: list[str],
    config: TrainingConfig,
) -> tuple[list[str], dict[str, float], list[dict]]:
    """Iterative SHAP-driven feature selection using only train and val splits.

    The test split is never passed to this function — quarantine is structural,
    not just a convention. Returns (selected_features, final_shap_importance, log).

    Note: SHAP is necessary but not sufficient for memorization detection.
    Interaction-based memorization can evade feature-level SHAP analysis.
    The grouped-buyer evaluation in Stage 9 is the mandatory complement.
    """
    current_features = list(initial_features)
    iteration_log: list[dict] = []
    shap_importance: dict[str, float] = {f: 1.0 for f in current_features}

    for round_i in range(config.shap_selection_rounds):
        if not current_features:
            logger.warning("No features remain after round %d; stopping selection", round_i)
            break

        model = _fit_model(config, train_df, current_features)

        val_labels = val_df["violation"].fillna(0).astype(int).to_numpy()
        val_probs  = model.predict_proba(_to_array(val_df, current_features))[:, 1]
        val_pr_auc: float | None = (
            float(average_precision_score(val_labels, val_probs))
            if val_labels.sum() > 0 else None
        )

        shap_importance = _compute_shap_importance(
            model,
            _to_array(val_df, current_features),
            current_features,
        )

        dominant = _check_dominance(shap_importance)
        if dominant:
            logger.warning(
                "Dominating-feature alarm: '%s' carries >%.0f%% of SHAP mass — "
                "memorization suspect; investigate before Stage 9 grouped-buyer audit",
                dominant, _SHAP_DOMINANCE_THRESHOLD * 100,
            )

        next_features = _select_features(shap_importance, config.shap_drop_threshold)

        iteration_log.append({
            "round": round_i,
            "n_features_in": len(current_features),
            "n_features_out": len(next_features),
            "val_pr_auc": val_pr_auc,
            "dominant_feature": dominant,
            "dropped": [f for f in current_features if f not in set(next_features)],
        })

        logger.info(
            "Round %d: val_pr_auc=%s  features %d→%d  dominant=%s",
            round_i, val_pr_auc, len(current_features), len(next_features), dominant,
        )

        if set(next_features) == set(current_features):
            logger.info("Feature set stable after round %d; stopping early", round_i)
            current_features = next_features
            break

        current_features = next_features

    return current_features, shap_importance, iteration_log


# ---------------------------------------------------------------------------
# Degenerate-model guard
# ---------------------------------------------------------------------------

def _assert_not_degenerate(model, val_df: pd.DataFrame, features: list[str]) -> None:
    """Raise if the final model predicts all-negative on the validation split.

    An all-negative model indicates class-weighting failure or a degenerate
    training set; it must be diagnosed before proceeding to Stage 9.
    """
    preds = model.predict(_to_array(val_df, features))
    if preds.sum() == 0:
        raise RuntimeError(
            "Degenerate model: all predictions are negative on validation set. "
            "Check class weighting and positive rate in the training split."
        )


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------

def _fit_calibrator(val_probs: np.ndarray, val_labels: np.ndarray) -> IsotonicRegression:
    """Fit an isotonic regression calibrator on validation scores and labels."""
    cal = IsotonicRegression(out_of_bounds="clip")
    cal.fit(val_probs, val_labels)
    return cal


# ---------------------------------------------------------------------------
# Artifact writers
# ---------------------------------------------------------------------------

def _save_model(model, model_family: str, out_dir: Path) -> None:
    if model_family == "xgboost":
        model.save_model(str(out_dir / "model.json"))
    elif model_family == "lightgbm":
        model.booster_.save_model(str(out_dir / "model.txt"))
    elif model_family == "random_forest":
        (out_dir / "model.pkl").write_bytes(pickle.dumps(model))


def _save_shap_summary(importance: dict[str, float], out_dir: Path) -> None:
    shap_dir = out_dir / "shap"
    shap_dir.mkdir(exist_ok=True)
    rows = [
        {"feature": f, "mean_abs_shap": v}
        for f, v in sorted(importance.items(), key=lambda x: -x[1])
    ]
    pq.write_table(pa.Table.from_pylist(rows), str(shap_dir / "importance.parquet"))


def _save_calibrator(calibrator: IsotonicRegression, out_dir: Path) -> None:
    (out_dir / "calibration.pkl").write_bytes(pickle.dumps(calibrator))
    (out_dir / "calibration.json").write_text(json.dumps({
        "method": "isotonic",
        "X_thresholds": calibrator.X_thresholds_.tolist(),
        "y_thresholds": calibrator.y_thresholds_.tolist(),
    }, indent=2))
