"""Stage 6 — feature engineering.

Key invariants (must not be broken):
  - Raw buyer_code excluded from output; memorization guard.
  - Reputation feature uses as-of join on conclusion.datePublished, not
    tender time — counts only monitorings concluded strictly before the
    current tender's reference timestamp.
  - UF flag derived from CPV/plan linkage (exact field from Stage 0 findings).
  - CPV encoding at tender-level main classification only.
  - No fit-time state here; all encoder fitting happens in Stage 7 (splits).

Unknowns gated on Stage 0 findings:
  - CPV cardinality (determines encoding strategy: target-encode vs one-hot)
  - UF flag field name in production payloads
"""
from procurement_ml.config import FeatureConfig


def run(config: FeatureConfig) -> None:
    raise NotImplementedError
