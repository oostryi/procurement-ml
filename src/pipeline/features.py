"""Stage 6 — feature engineering.

Key invariants (must not be broken):
  - buyer_code is excluded from all output; memorization guard.
  - buyer_violation_rate_asof uses as-of join on conclusion.datePublished,
    not tender time — counts only monitorings concluded strictly before the
    current tender's cutoff_date_signed (ref_time).
  - uf_flag is a three-value integer (0/1/2) — doc 08 §3.1:
      0 = signed before UF era (< 2024-06-01), absence of XM-DAC/55000 uninformative
      1 = signed in UF era (≥ 2024-06-01), not UF-funded
      2 = signed in UF era (≥ 2024-06-01), UF-funded (XM-DAC/55000 confirmed, findings.md §4)
  - CPV encoded only at division/group level; raw 9-digit code excluded.
  - No fit-time state; all encoder fitting is deferred to Stage 7 (splits).
"""

import json
import logging
import math
from bisect import bisect_left
from collections import defaultdict
from datetime import date
from statistics import median

import pyarrow as pa
import pyarrow.parquet as pq

from procurement_ml import manifest
from procurement_ml.config import FeatureConfig

logger = logging.getLogger(__name__)

# Columns that must not appear in the feature matrix output.
# buyer_code is the primary memorization-guard assertion; the others are
# identity-adjacent or raw text that Stage 9 would not use as tabular features.
_EXCLUDED_FROM_OUTPUT = frozenset({
    "buyer_code",
    "buyer_name",
    "title",
    "description",
    "funders_json",   # replaced by extracted uf_flag (three-value integer)
})

# UF programme start date: June 2024 (findings.md §4).
# Tenders signed before this date get uf_flag=0 — absence of XM-DAC/55000 is
# uninformative because the mandatory-reporting requirement did not yet exist.
_UF_ERA_START = date(2024, 6, 1)

# Laplace pseudo-count for reputation smoothing (Beta(1,1) uniform prior).
_SMOOTHING_ALPHA = 1.0


def run(config: FeatureConfig) -> None:
    if not config.labeled_table_path.exists():
        raise FileNotFoundError(f"Labeled table not found: {config.labeled_table_path}")

    rows = pq.read_table(str(config.labeled_table_path)).to_pylist()
    logger.info("Loaded labeled table: %d rows", len(rows))

    rows = _add_uf_features(rows)
    rows = _add_cpv_features(rows)
    rows = _add_calendar_features(rows)
    rows = _add_duration_features(rows)
    rows = _add_value_features(rows)
    rows = _add_reputation_features(rows, config.reputation_window_days)

    out_rows = [
        {k: v for k, v in row.items() if k not in _EXCLUDED_FROM_OUTPUT}
        for row in rows
    ]

    # Hard assertion: buyer identity must be absent from the feature matrix.
    if out_rows:
        assert "buyer_code" not in out_rows[0], (
            "buyer_code leaked into feature matrix — memorization guard violated"
        )

    config.output_path.parent.mkdir(parents=True, exist_ok=True)
    out_table = pa.Table.from_pylist(out_rows) if out_rows else pa.table({})
    pq.write_table(out_table, str(config.output_path))

    feature_cols = sorted(out_rows[0].keys()) if out_rows else []
    m = manifest.Manifest(
        stage="features",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(config.labeled_table_path)],
        output_path=str(config.output_path),
        row_count=len(out_rows),
        built_at=manifest.now_utc(),
        extra={
            "feature_columns": feature_cols,
            "excluded_columns": sorted(_EXCLUDED_FROM_OUTPUT),
            "reputation_window_days": config.reputation_window_days,
        },
    )
    manifest.write(m, config.output_path)
    logger.info("Stage 6 done: %d rows -> %s", len(out_rows), config.output_path)


# ---------------------------------------------------------------------------
# UF flag (doc 08 §3.1)
# ---------------------------------------------------------------------------

def _parse_funders(funders_json: str | None) -> list[dict]:
    """Parse funders_json string into a list of funder dicts."""
    if not funders_json:
        return []
    try:
        result = json.loads(funders_json)
        return result if isinstance(result, list) else []
    except (json.JSONDecodeError, TypeError):
        return []


def _extract_uf_flag(funders_json: str | None, cutoff_date: str | None) -> dict:
    """Compute the three-value uf_flag from funders[] and the tender signing date.

    0: signed before UF era (< 2024-06-01) — XM-DAC/55000 absence was not informative
    1: signed in UF era, not UF-funded (XM-DAC/55000 absent)
    2: signed in UF era, UF-funded (XM-DAC/55000 confirmed — findings.md §4)
    """
    if cutoff_date is None:
        return {"uf_flag": 0}
    try:
        cutoff = date.fromisoformat(str(cutoff_date)[:10])
    except (ValueError, TypeError):
        return {"uf_flag": 0}

    if cutoff < _UF_ERA_START:
        return {"uf_flag": 0}

    funders = _parse_funders(funders_json)
    is_uf = any(
        f.get("identifier", {}).get("scheme") == "XM-DAC"
        and f.get("identifier", {}).get("id") == "55000"
        for f in funders
    )
    return {"uf_flag": 2 if is_uf else 1}


def _add_uf_features(rows: list[dict]) -> list[dict]:
    for row in rows:
        row.update(_extract_uf_flag(row.get("funders_json"), row.get("cutoff_date_signed")))
    return rows


# ---------------------------------------------------------------------------
# CPV features (doc 08 §3.3)
# ---------------------------------------------------------------------------

def _compute_cpv_features(tender_main_cpv: str | None) -> dict:
    """Derive CPV division and group from the raw CPV code.

    CPV codes follow the format "DDDDDDDD-C" (8 digits + check digit).
    Division = first 2 digits; group = first 3 digits.
    Example: "45233120-6" → division="45", group="452"
    """
    if not tender_main_cpv:
        return {"cpv_division": None, "cpv_group": None}
    digits = str(tender_main_cpv).split("-")[0]
    return {
        "cpv_division": digits[:2] if len(digits) >= 2 else None,
        "cpv_group":    digits[:3] if len(digits) >= 3 else None,
    }


def _add_cpv_features(rows: list[dict]) -> list[dict]:
    for row in rows:
        row.update(_compute_cpv_features(row.get("tender_main_cpv")))
    return rows


# ---------------------------------------------------------------------------
# Calendar features (doc 08 §3.3)
# ---------------------------------------------------------------------------

def _compute_calendar_features(date_created: str | None) -> dict:
    """Extract publication month and quarter from date_created."""
    if not date_created:
        return {"pub_month": None, "pub_quarter": None}
    try:
        d = date.fromisoformat(str(date_created)[:10])
        return {
            "pub_month":   d.month,
            "pub_quarter": (d.month - 1) // 3 + 1,
        }
    except (ValueError, TypeError):
        return {"pub_month": None, "pub_quarter": None}


def _add_calendar_features(rows: list[dict]) -> list[dict]:
    for row in rows:
        row.update(_compute_calendar_features(row.get("date_created")))
    return rows


# ---------------------------------------------------------------------------
# Duration features (doc 08 §3.3)
# ---------------------------------------------------------------------------

def _compute_duration_features(
    tender_period_start: str | None,
    tender_period_end: str | None,
) -> dict:
    """Compute tender_duration_days from tenderPeriod start/end dates."""
    if not tender_period_start or not tender_period_end:
        return {"tender_duration_days": None}
    try:
        start = date.fromisoformat(str(tender_period_start)[:10])
        end   = date.fromisoformat(str(tender_period_end)[:10])
        return {"tender_duration_days": (end - start).days}
    except (ValueError, TypeError):
        return {"tender_duration_days": None}


def _add_duration_features(rows: list[dict]) -> list[dict]:
    for row in rows:
        row.update(_compute_duration_features(
            row.get("tender_period_start"),
            row.get("tender_period_end"),
        ))
    return rows


# ---------------------------------------------------------------------------
# Value features (doc 08 §3.3)
# ---------------------------------------------------------------------------

def _add_value_features(rows: list[dict]) -> list[dict]:
    """Add log_expected_value and value_vs_cpv_median to each row.

    Requires cpv_division to be present (run _add_cpv_features first).
    value_amount may be None for proxy-regime rows where grey fields are
    excluded — coverage is reported via the field coverage log in Stage 4.
    """
    for row in rows:
        amount = row.get("value_amount")
        try:
            row["log_expected_value"] = math.log1p(float(amount)) if amount is not None else None
        except (TypeError, ValueError):
            row["log_expected_value"] = None

    by_division: dict[str, list[float]] = {}
    for row in rows:
        div = row.get("cpv_division")
        amount = row.get("value_amount")
        if div and amount is not None:
            try:
                by_division.setdefault(div, []).append(float(amount))
            except (TypeError, ValueError):
                pass

    division_median: dict[str, float] = {
        div: median(vals) for div, vals in by_division.items() if vals
    }

    for row in rows:
        div    = row.get("cpv_division")
        amount = row.get("value_amount")
        med    = division_median.get(div) if div else None
        if amount is not None and med is not None and med > 0:
            try:
                row["value_vs_cpv_median"] = float(amount) / med
            except (TypeError, ValueError):
                row["value_vs_cpv_median"] = None
        else:
            row["value_vs_cpv_median"] = None

    return rows


# ---------------------------------------------------------------------------
# Buyer reputation as-of (doc 08 §3.2 — the memorization fix)
# ---------------------------------------------------------------------------

def _laplace_smooth(
    n_violations: int,
    n_resolved: int,
    global_prior: float,
    alpha: float,
) -> float:
    """Smooth a violation rate toward the global prior.

    formula: (n_violations + alpha * global_prior) / (n_resolved + alpha)
    Cold-start (n_resolved=0) returns global_prior.
    """
    return (n_violations + alpha * global_prior) / (n_resolved + alpha)


def _add_reputation_features(
    rows: list[dict],
    window_days: int | None = None,
) -> list[dict]:
    """Add buyer_violation_rate_asof and buyer_prior_resolved_count to each row.

    For each row, counts the buyer's resolved monitoring history with
    conclusion_date_published strictly before the tender's cutoff_date_signed
    (ref_time). An optional window_days cap limits how far back to look.

    Global violation prior (computed across all resolved rows) is used for
    Laplace smoothing so cold-start buyers get the population average rather
    than a raw-identity fallback.

    Requires conclusion_date_published on rows (output of Stage 5).
    """
    # Global prior over all rows that have a resolved conclusion
    total_resolved = 0
    total_violations = 0
    for row in rows:
        if row.get("conclusion_date_published") is not None and row.get("violation") is not None:
            total_resolved += 1
            if row["violation"] == 1:
                total_violations += 1

    global_prior = (total_violations / total_resolved) if total_resolved > 0 else 0.5
    logger.info(
        "Reputation global prior: %.4f (violations=%d / resolved=%d)",
        global_prior, total_violations, total_resolved,
    )

    # Build per-buyer timeline: buyer_code → sorted list of (conclusion_date, violation)
    buyer_timelines: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for row in rows:
        buyer = row.get("buyer_code")
        cdp   = row.get("conclusion_date_published")
        viol  = row.get("violation")
        if buyer and cdp and viol is not None:
            buyer_timelines[buyer].append((str(cdp)[:10], int(viol)))

    # Sort once; precompute cumulative violation counts for O(log n) lookups
    buyer_dates: dict[str, list[str]] = {}
    buyer_cumviol: dict[str, list[int]] = {}
    for buyer, timeline in buyer_timelines.items():
        timeline.sort(key=lambda x: x[0])
        buyer_dates[buyer] = [t[0] for t in timeline]
        cumsum, s = [], 0
        for _, v in timeline:
            s += v
            cumsum.append(s)
        buyer_cumviol[buyer] = cumsum

    for row in rows:
        buyer    = row.get("buyer_code")
        ref_time = row.get("cutoff_date_signed")

        if not buyer or not ref_time:
            row["buyer_violation_rate_asof"]  = _laplace_smooth(0, 0, global_prior, _SMOOTHING_ALPHA)
            row["buyer_prior_resolved_count"] = 0
            continue

        ref_str = str(ref_time)[:10]

        dates = buyer_dates.get(buyer, [])
        # bisect_left gives index of first entry >= ref_str;
        # all entries before that index are strictly < ref_str (as required by doc 08 §3.2)
        idx = bisect_left(dates, ref_str)

        if window_days is not None:
            try:
                earliest = date.fromisoformat(ref_str)
                from datetime import timedelta
                window_start = (earliest - timedelta(days=window_days)).isoformat()
                lo = bisect_left(dates, window_start)
            except (ValueError, TypeError):
                lo = 0
        else:
            lo = 0

        n_resolved   = idx - lo
        n_violations = (buyer_cumviol[buyer][idx - 1] if idx > 0 else 0) - \
                       (buyer_cumviol[buyer][lo - 1]  if lo  > 0 else 0)

        row["buyer_violation_rate_asof"]  = _laplace_smooth(
            n_violations, n_resolved, global_prior, _SMOOTHING_ALPHA
        )
        row["buyer_prior_resolved_count"] = n_resolved

    return rows
