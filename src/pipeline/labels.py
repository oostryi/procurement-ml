"""Stage 5 — label assembly (PU-aware, maturity-aware).

Joins monitoring conclusions onto the leakage-safe base table and produces
the supervised target column with explicit PU-structure and label-maturity
handling (doc 07).

Status → monitoring_status resolution (doc 07 §3.1):
  addressed / completed  →  monitored_violation  (violation=1)
  declined / closed      →  monitored_clean       (violation=0)
  active / draft         →  censored              (violation=None)
  stopped / cancelled    →  ambiguous             (violation=None, excluded)
  not monitored          →  never_monitored       (violation=0 option1 | None option2)

Conflict precedence: any resolved-positive wins; else resolved-negative;
else censored. Ambiguous monitorings count only if they are the only kind.

Output columns added to base table:
  violation             — target (int 0/1) or None if excluded
  monitoring_status     — {monitored_violation, monitored_clean,
                           never_monitored, censored, ambiguous}
  violation_types       — JSON array string from conclusion.violationType[]
  label_asof            — ISO date the label was computed from
  label_maturity_days   — (label_asof − cutoff_date_signed).days; None if unknown
  immature_label        — bool; True when label_maturity_days < threshold
"""

import json
import logging
from collections import defaultdict
from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from procurement_ml import manifest
from procurement_ml.config import LabelConfig

logger = logging.getLogger(__name__)

# Status → resolved category mapping (doc 07 §3.1)
_POSITIVE_STATUSES = frozenset({"addressed", "completed"})
_NEGATIVE_STATUSES = frozenset({"declined", "closed"})
_CENSORED_STATUSES = frozenset({"active", "draft"})
_AMBIGUOUS_STATUSES = frozenset({"stopped", "cancelled"})


def run(config: LabelConfig) -> None:
    label_asof = _resolve_label_asof(config)

    if not config.base_table_path.exists():
        raise FileNotFoundError(f"Base table not found: {config.base_table_path}")

    base_table = pq.read_table(str(config.base_table_path))
    base_rows = base_table.to_pylist()
    logger.info("Loaded base table: %d rows", len(base_rows))

    monitoring_records = _load_monitorings(config.monitorings_dir, label_asof)
    logger.info("Loaded %d monitoring records (asof=%s)", len(monitoring_records), label_asof)

    agg_stats: dict = {}
    monitoring_by_tender = _aggregate_per_tender(monitoring_records, stats=agg_stats)
    logger.info("Unique tenders with monitoring: %d", len(monitoring_by_tender))

    labeled_rows = _assign_labels(base_rows, monitoring_by_tender, config, label_asof)

    config.output_path.parent.mkdir(parents=True, exist_ok=True)
    out_table = pa.Table.from_pylist(labeled_rows) if labeled_rows else pa.table({})
    pq.write_table(out_table, str(config.output_path))

    n_violation = sum(1 for r in labeled_rows if r.get("violation") == 1)
    positive_rate = n_violation / len(labeled_rows) if labeled_rows else 0.0
    status_counts: dict[str, int] = {}
    for r in labeled_rows:
        s = r["monitoring_status"]
        status_counts[s] = status_counts.get(s, 0) + 1

    m = manifest.Manifest(
        stage="labels",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(config.base_table_path), str(config.monitorings_dir)],
        output_path=str(config.output_path),
        row_count=len(labeled_rows),
        built_at=manifest.now_utc(),
        extra={
            "label_asof": label_asof,
            "mode": config.mode,
            "immature_threshold_days": config.immature_threshold_days,
            "monitoring_status_counts": status_counts,
            "positive_rate": positive_rate,
            "n_disagreements": agg_stats.get("n_disagreements", 0),
            "n_unmatched_monitorings": agg_stats.get("n_unmatched", 0),
        },
    )
    manifest.write(m, config.output_path)
    logger.info(
        "Stage 5 done: %d rows -> %s (positive_rate=%.4f)",
        len(labeled_rows), config.output_path, positive_rate,
    )


# ---------------------------------------------------------------------------
# Internal pipeline functions (exposed for unit testing)
# ---------------------------------------------------------------------------

def _resolve_label_asof(config: LabelConfig) -> str:
    """Return the label snapshot date as an ISO date string."""
    if config.label_asof:
        return config.label_asof[:10]  # normalise to date-only
    return date.today().isoformat()


def _load_monitorings(monitorings_dir: Path, label_asof: str) -> list[dict]:
    """Read Parquet monitoring snapshots and return parsed records.

    Filters to snapshots fetched on or before ``label_asof`` to prevent
    future-monitoring leakage (doc 07 §3.3). Takes the latest snapshot per
    monitoring entity when multiple snapshots exist.

    Returns an empty list if no Parquet files are present (valid when the
    monitoring crawler has not run yet — all tenders will be never_monitored).
    """
    glob = (Path(monitorings_dir) / "**" / "*.parquet").as_posix()
    con = duckdb.connect()
    try:
        df = con.execute(
            f"""
            WITH ranked AS (
                SELECT entity_id, payload_json,
                       ROW_NUMBER() OVER (
                           PARTITION BY entity_id
                           ORDER BY fetched_at DESC
                       ) AS rn
                FROM read_parquet('{glob}', hive_partitioning=true)
                WHERE substr(fetched_at, 1, 10) <= '{label_asof}'
            )
            SELECT entity_id, payload_json
            FROM ranked
            WHERE rn = 1
            """
        ).df()
    except Exception as exc:
        logger.warning("No monitoring Parquet files at %s (all tenders → never_monitored): %s", monitorings_dir, exc)
        return []

    records = []
    for _, row in df.iterrows():
        rec = _parse_monitoring(str(row["payload_json"]))
        if rec is not None:
            records.append(rec)
    return records


def _parse_monitoring(payload_json: str) -> dict | None:
    """Parse a raw monitoring payload_json string into a label-relevant record.

    Returns None if the payload is malformed or lacks a tender_id linkage.
    """
    try:
        m = json.loads(payload_json)
    except (json.JSONDecodeError, TypeError):
        logger.debug("Malformed monitoring payload — skipped")
        return None

    tender_id = m.get("tender_id")
    if not tender_id:
        return None

    conclusion = m.get("conclusion") or {}
    violation_types = conclusion.get("violationType") or []
    if isinstance(violation_types, str):
        violation_types = [violation_types]

    return {
        "tender_id": str(tender_id),
        "status": m.get("status"),
        "violation_occurred": conclusion.get("violationOccurred"),
        "violation_types": list(violation_types),
        "conclusion_date_published": conclusion.get("datePublished"),
    }


def _resolve_monitoring_status(status: str | None) -> str:
    """Map a raw API monitoring status to the four-way category."""
    if status in _POSITIVE_STATUSES:
        return "monitored_violation"
    if status in _NEGATIVE_STATUSES:
        return "monitored_clean"
    if status in _CENSORED_STATUSES:
        return "censored"
    return "ambiguous"


def _aggregate_per_tender(
    monitoring_records: list[dict],
    stats: dict | None = None,
) -> dict[str, dict]:
    """Aggregate per-monitoring records into a per-tender resolved label.

    Conflict precedence (doc 07 §3.1):
      any resolved-positive  →  monitored_violation
      any resolved-negative  →  monitored_clean
      any censored           →  censored
      all ambiguous          →  ambiguous

    Status is authoritative. Status/conclusion disagreements are logged and
    counted so a high rate can be surfaced to Stage 9.

    Unmatched monitoring records (no tender_id linkage) are counted and logged
    rather than silently dropped — a spike flags a linkage or scope bug.

    stats: optional mutable dict; populated with ``n_unmatched`` and
    ``n_disagreements`` so callers (e.g. ``run()``) can include them in the
    manifest without changing the return type.
    """
    by_tender: dict[str, list[dict]] = defaultdict(list)
    n_unmatched = 0
    for rec in monitoring_records:
        tid = rec.get("tender_id")
        if not tid:
            n_unmatched += 1
            continue
        by_tender[tid].append(rec)

    if n_unmatched:
        logger.warning("Monitoring records with missing tender_id (linkage bug?): %d", n_unmatched)

    result: dict[str, dict] = {}
    n_disagreements = 0

    for tender_id, records in by_tender.items():
        by_cat: dict[str, list[dict]] = defaultdict(list)
        for r in records:
            by_cat[_resolve_monitoring_status(r.get("status"))].append(r)

        positive = by_cat["monitored_violation"]
        negative = by_cat["monitored_clean"]
        censored = by_cat["censored"]

        if positive:
            all_vtypes: list[str] = []
            for r in positive:
                all_vtypes.extend(r.get("violation_types") or [])

            for r in positive:
                if r.get("violation_occurred") is False:
                    n_disagreements += 1
                    logger.debug(
                        "tender %s: status=%s but violationOccurred=False (status authoritative)",
                        tender_id, r.get("status"),
                    )

            # Earliest positive conclusion date = when violation first became knowable
            pos_dates = [r["conclusion_date_published"] for r in positive if r.get("conclusion_date_published")]
            result[tender_id] = {
                "monitoring_status": "monitored_violation",
                "violation_types": json.dumps(sorted(set(all_vtypes))),
                "conclusion_date_published": min(pos_dates) if pos_dates else None,
            }
        elif negative:
            for r in negative:
                vtypes = r.get("violation_types") or []
                if vtypes:
                    n_disagreements += 1
                    logger.debug(
                        "tender %s: status=%s but violationType non-empty (status authoritative)",
                        tender_id, r.get("status"),
                    )

            # Latest negative conclusion date = when all negatives were known (tender confirmed clean)
            neg_dates = [r["conclusion_date_published"] for r in negative if r.get("conclusion_date_published")]
            result[tender_id] = {
                "monitoring_status": "monitored_clean",
                "violation_types": json.dumps([]),
                "conclusion_date_published": max(neg_dates) if neg_dates else None,
            }
        elif censored:
            result[tender_id] = {
                "monitoring_status": "censored",
                "violation_types": json.dumps([]),
                "conclusion_date_published": None,
            }
        else:
            result[tender_id] = {
                "monitoring_status": "ambiguous",
                "violation_types": json.dumps([]),
                "conclusion_date_published": None,
            }

    if n_disagreements:
        logger.warning(
            "Status/conclusion disagreements: %d (status authoritative; surface in Stage 9)",
            n_disagreements,
        )

    if stats is not None:
        stats["n_unmatched"] = n_unmatched
        stats["n_disagreements"] = n_disagreements

    return result


def _assign_labels(
    base_rows: list[dict],
    monitoring_by_tender: dict[str, dict],
    config: LabelConfig,
    label_asof: str,
) -> list[dict]:
    """Join monitoring data onto base rows and compute all label columns."""
    try:
        asof_date = date.fromisoformat(label_asof[:10])
    except ValueError:
        logger.warning("Could not parse label_asof='%s'; using today", label_asof)
        asof_date = date.today()

    labeled: list[dict] = []

    for row in base_rows:
        tender_id = row.get("tender_id")
        info = monitoring_by_tender.get(tender_id)

        if info is None:
            monitoring_status = "never_monitored"
            violation_types = json.dumps([])
            conclusion_date_published: str | None = None
        else:
            monitoring_status = info["monitoring_status"]
            violation_types = info.get("violation_types", json.dumps([]))
            conclusion_date_published = info.get("conclusion_date_published")

        # Target assignment
        if monitoring_status == "monitored_violation":
            violation: int | None = 1
        elif monitoring_status == "monitored_clean":
            violation = 0
        elif monitoring_status == "never_monitored":
            violation = 0 if config.mode == "option1" else None
        else:
            # censored and ambiguous are excluded from the supervised set
            violation = None

        # Maturity
        cutoff_str = row.get("cutoff_date_signed")
        if cutoff_str:
            try:
                cutoff_date = date.fromisoformat(str(cutoff_str)[:10])
                maturity_days: int | None = (asof_date - cutoff_date).days
            except (ValueError, TypeError):
                maturity_days = None
        else:
            maturity_days = None

        immature_label = True if maturity_days is None else maturity_days < config.immature_threshold_days

        labeled.append({
            **row,
            "violation": violation,
            "monitoring_status": monitoring_status,
            "violation_types": violation_types,
            "label_asof": label_asof[:10],
            "label_maturity_days": maturity_days,
            "immature_label": immature_label,
            "conclusion_date_published": conclusion_date_published,
        })

    status_counts: dict[str, int] = {}
    for r in labeled:
        s = r["monitoring_status"]
        status_counts[s] = status_counts.get(s, 0) + 1
    logger.info("monitoring_status distribution: %s", status_counts)

    n_immature = sum(1 for r in labeled if r["immature_label"])
    logger.info(
        "Label maturity: immature=%d/%d (threshold=%d days)",
        n_immature, len(labeled), config.immature_threshold_days,
    )

    return labeled
