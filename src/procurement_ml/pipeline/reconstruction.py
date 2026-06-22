"""Stage 4 — point-in-time reconstruction + CPV population filter.

Reads append-only Parquet snapshots via DuckDB and emits one row per
tender with field values present strictly before tenderPeriod.endDate
(the signing cutoff). Applies CPV population filter at tender-level
main classification. Raw payload_json parsing happens here, not in the
crawlers.

Unknowns gated on Stage 0 findings:
  - Exact field carrying the Plan-of-Ukraine / UF linkage in production payloads
  - Whether CPV is retroactively populated for pre-UF-introduction tenders
  - How to handle redacted/partial payloads (field from findings.md)
"""
from procurement_ml.config import ReconstructionConfig


def run(config: ReconstructionConfig) -> None:
    raise NotImplementedError
