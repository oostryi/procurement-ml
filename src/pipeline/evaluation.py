"""Stage 9 — evaluation and memorization audit (held-out test set only).

Metrics reported:
  - PR-AUC (primary metric; matches deployment as ranked list for audit capacity)
  - Precision@k for k in config.precision_at_k
  - Calibration plot
  - Grouped-buyer PR-AUC (buyer-memorization audit via grouped split)

Every headline metric is annotated with:
  - Population scope: UF-funded CPV procurements only (not all Ukrainian procurement)
  - label_asof: the label snapshot date (maturity caveat for recent test windows)

Output: reports/{run_id}/evaluation.md + evaluation.json
"""
from procurement_ml.config import EvaluationConfig


def run(config: EvaluationConfig) -> None:
    raise NotImplementedError
