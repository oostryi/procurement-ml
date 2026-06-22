"""Stage 5 — label assembly (PU-aware, maturity-aware).

Monitoring status → violation target mapping:
  addressed / completed  →  violation=1  (SASU confirmed)
  declined / closed      →  violation=0  (SASU cleared)
  draft / active / stopped / cancelled  →  violation=None, is_label_mature=False
  not monitored          →  violation=0 (option1) | excluded (option2)

Adds columns: violation, label_asof (ISO date of conclusion.datePublished),
is_label_mature (bool), monitoring_status.

Unknowns gated on Stage 0 findings:
  - Real monitoring volume under UF CPV restriction
  - Median lag from tenderPeriod.endDate to conclusion.datePublished
    (determines whether test-window labels are too immature to use)
"""
from procurement_ml.config import LabelConfig


def run(config: LabelConfig) -> None:
    raise NotImplementedError
