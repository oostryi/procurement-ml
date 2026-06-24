"""Stage 7 — dataset assembly and temporal splits.

Temporal design:
  train   [2023-01-01 → train_end]
  ← gap (gap_days rows excluded) →
  val     [val_start → val_end]
  test    [test_start → test_end]  ← quarantined; never used before Stage 9

Also produces a grouped-buyer split (first-class generalization test):
  buyers sorted by first-tender date; earliest 70% → train, next 15% → val,
  latest 15% → test. This is the buyer-memorization audit split.

Encoders (categorical) are fit on train only, applied to val/test.
Encoder artifacts and feature schema written alongside splits in output_dir.
"""
from procurement_ml.config import SplitConfig


def run(config: SplitConfig) -> None:
    raise NotImplementedError
