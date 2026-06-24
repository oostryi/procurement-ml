"""Stage 8 — model training with iterative SHAP-driven feature selection.

Loop (shap_selection_rounds iterations):
  1. Fit gradient boosting on train split
  2. Compute SHAP values on val split
  3. Drop features with mean |SHAP| < shap_drop_threshold
  4. Refit with remaining features

Test set is never touched during this loop.
Writes to models/{run_id}/: model binary, selected_features.json,
shap_values.parquet, calibration artifacts, run manifest.
"""
from procurement_ml.config import TrainingConfig


def run(config: TrainingConfig) -> None:
    raise NotImplementedError
