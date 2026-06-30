"""Stage 4 — leakage-safe base table (two-regime: PIT or field-admission proxy).

Reads append-only Parquet snapshots via DuckDB and emits one row per in-scope
tender. Leakage is prevented by one of two regimes, selected per tender:

  pit_reconstructed   — tender has ≥1 snapshot strictly before contract.dateSigned;
                        each field gets its last-known pre-signing value (§3.3).
  current_state_proxy — only the terminal/current snapshot exists (the common case
                        for already-signed tenders); fields are admitted or denied by
                        the lists in _FIELD_ADMISSION (§3.6). Grey-zone fields
                        (post-signing mutation possible but unobservable) excluded
                        by default unless config.admit_grey_with_flag is True.

A per-row `leakage_basis` column records which regime produced each row.

Three population filters applied in order:
  1. procurementMethodType allowlist
  2. mainProcurementCategory allowlist
  3. CPV restriction: any item CPV in the UF-funded CPV set

Run _log_field_distribution on the first real-data run to verify
procurementMethodType values match config.procurement_method_types (findings.md §9
side-finding: API returns English strings like "belowThreshold", not UI labels).
"""

import json
import logging
from collections import defaultdict
from datetime import datetime, timezone

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from procurement_ml.config import ReconstructionConfig

from procurement_ml import manifest

logger = logging.getLogger(__name__)

# Field admission table — canonical definition for the proxy path (doc 06 §3.6).
# Each entry: (output_column, nested_key_path, proxy_admission)
#   proxy_admission = "allow" | "deny" | "grey"
# PIT path extracts ALL fields regardless of proxy_admission (they are pre-signing
# by construction). Proxy path extracts only "allow" fields; "deny" and "grey"
# (unless admit_grey_with_flag) are excluded and their output columns are None.
_FIELD_ADMISSION: list[tuple[str, list[str], str]] = [
    # ── Allowlist: set pre-signing, low mutation risk ────────────────────────
    ("procurement_method_type",  ["procurementMethodType"],                   "allow"),
    ("main_procurement_category",["mainProcurementCategory"],                 "allow"),
    ("buyer_code",               ["procuringEntity", "identifier", "id"],     "allow"),  # carried, not a feature
    ("buyer_name",               ["procuringEntity", "name"],                 "allow"),
    ("tender_period_start",      ["tenderPeriod", "startDate"],               "allow"),
    ("tender_period_end",        ["tenderPeriod", "endDate"],                 "allow"),
    ("enquiry_period_start",     ["enquiryPeriod", "startDate"],              "allow"),
    ("enquiry_period_end",       ["enquiryPeriod", "endDate"],                "allow"),
    ("title",                    ["title"],                                    "allow"),
    ("description",              ["description"],                              "allow"),
    ("date_created",             ["dateCreated"],                              "allow"),
    ("procurement_method",       ["procurementMethod"],                        "allow"),
    ("award_criteria",           ["awardCriteria"],                            "allow"),
    ("minimal_step_amount",      ["minimalStep", "amount"],                   "allow"),
    ("minimal_step_currency",    ["minimalStep", "currency"],                 "allow"),
    # ── Grey zone: pre-signing value present, but post-signing mutation legally
    #    possible and unobservable from a single snapshot (contract_change_rationale_type
    #    codelist — findings.md §9 standards review). Default exclude under proxy.
    ("value_amount",             ["value", "amount"],                          "grey"),
    ("value_currency",           ["value", "currency"],                        "grey"),
    # ── Denylist: post-signing / outcome fields. Under proxy these are terminal
    #    values that reflect post-outcome state. Under PIT, the pre-signing
    #    snapshot carries the lifecycle status (e.g. "active"), not a terminal
    #    code — so the PIT path still extracts it.
    ("tender_status",            ["status"],                                    "deny"),
]

# Convenience sets derived from the table above
_PROXY_ALLOW_COLS: frozenset[str] = frozenset(
    col for col, _, adm in _FIELD_ADMISSION if adm == "allow"
)
_PROXY_DENY_COLS: frozenset[str] = frozenset(
    col for col, _, adm in _FIELD_ADMISSION if adm == "deny"
)
_PROXY_GREY_COLS: frozenset[str] = frozenset(
    col for col, _, adm in _FIELD_ADMISSION if adm == "grey"
)


def run(config: ReconstructionConfig) -> None:
    con = duckdb.connect()
    tenders_glob = (config.tenders_dir / "**" / "*.parquet").as_posix()

    _log_field_distribution(con, tenders_glob)

    try:
        df = con.execute(
            f"""
            SELECT entity_id, date_modified, payload_json
            FROM read_parquet('{tenders_glob}', hive_partitioning=true)
            ORDER BY entity_id, date_modified
            """
        ).df()
    except Exception as exc:
        raise FileNotFoundError(
            f"No tender Parquet files found at {config.tenders_dir}"
        ) from exc

    n_snapshots = len(df)
    n_tenders = df["entity_id"].nunique() if n_snapshots else 0
    logger.info("Loaded %d snapshots across %d unique tenders", n_snapshots, n_tenders)

    rows = _reconstruct_population(df, config)

    rows_by_basis = {
        "pit_reconstructed":   sum(1 for r in rows if r.get("leakage_basis") == "pit_reconstructed"),
        "current_state_proxy": sum(1 for r in rows if r.get("leakage_basis") == "current_state_proxy"),
    }

    config.output_path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows) if rows else pa.table({})
    pq.write_table(table, str(config.output_path))

    m = manifest.Manifest(
        stage="reconstruction",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(config.tenders_dir)],
        output_path=str(config.output_path),
        row_count=len(rows),
        built_at=manifest.now_utc(),
        extra={
            "field_admission": {
                "allow": sorted(_PROXY_ALLOW_COLS),
                "deny":  sorted(_PROXY_DENY_COLS),
                "grey":  sorted(_PROXY_GREY_COLS),
            },
            "rows_by_leakage_basis": rows_by_basis,
            "admit_grey_with_flag": config.admit_grey_with_flag,
        },
    )
    manifest.write(m, config.output_path)
    logger.info("Stage 4 done: %d rows -> %s", len(rows), config.output_path)


# ---------------------------------------------------------------------------
# Internal pipeline functions (exposed for unit testing)
# ---------------------------------------------------------------------------

def _reconstruct_population(df, config: ReconstructionConfig) -> list[dict]:
    """Group snapshots by tender, apply population filters, and apply the correct regime."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for _, row in df.iterrows():
        try:
            payload = json.loads(row["payload_json"])
        except (json.JSONDecodeError, TypeError):
            logger.warning("Malformed payload_json for %s — skipped", row["entity_id"])
            continue
        groups[row["entity_id"]].append(
            {"date_modified": str(row["date_modified"]), "payload": payload}
        )

    for eid in groups:
        groups[eid].sort(key=lambda s: s["date_modified"])

    logger.info("Unique tenders before population filter: %d", len(groups))

    uf_cpv_set = _build_uf_cpv_set(groups)
    if uf_cpv_set:
        logger.info("UF CPV set: %d codes", len(uf_cpv_set))
    else:
        logger.warning(
            "UF CPV set is empty — no tenders with funders[] found. "
            "CPV population filter will be skipped until UF-funded tenders are crawled."
        )

    out: list[dict] = []
    stats = {"method": 0, "category": 0, "cpv": 0}

    for entity_id, snapshots in groups.items():
        latest_payload = snapshots[-1]["payload"]

        # Filter 1: procurementMethodType
        if latest_payload.get("procurementMethodType") not in config.procurement_method_types:
            stats["method"] += 1
            continue

        # Filter 2: mainProcurementCategory
        if latest_payload.get("mainProcurementCategory") not in config.main_procurement_categories:
            stats["category"] += 1
            continue

        cutoff_dt = _earliest_contract_signed(snapshots)

        # Regime selection (doc 06 §3.4):
        # PIT only when cutoff exists AND ≥1 snapshot is strictly pre-cutoff.
        # No-contract tenders (cutoff=None) always use the proxy — we cannot
        # prove immutability without a signing anchor (§3.2).
        if cutoff_dt is not None:
            pre = [
                s for s in snapshots
                if _parse_iso(s["date_modified"]) is not None
                and _parse_iso(s["date_modified"]) < cutoff_dt
            ]
        else:
            pre = []

        if pre:
            row = _pit_reconstruct(entity_id, snapshots, cutoff_dt)
        else:
            row = _proxy_reconstruct(entity_id, snapshots[-1], cutoff_dt, config)

        item_cpvs: set[str] = row.pop("_item_cpvs")

        # Filter 3: CPV population (skip if UF set is empty)
        if uf_cpv_set and not item_cpvs.intersection(uf_cpv_set):
            stats["cpv"] += 1
            continue

        out.append(row)

    logger.info(
        "Population filter: %d rows retained "
        "(excluded method=%d  category=%d  cpv=%d)",
        len(out), stats["method"], stats["category"], stats["cpv"],
    )

    _log_field_coverage(out)

    return out


def _build_uf_cpv_set(groups: dict[str, list[dict]]) -> set[str]:
    """Collect all item CPV codes from tenders that have a non-empty funders[] in any snapshot."""
    cpv_set: set[str] = set()
    for snapshots in groups.values():
        for snap in snapshots:
            if not snap["payload"].get("funders"):
                continue
            for item in snap["payload"].get("items", []):
                cpv = _nested_get(item, ["classification", "id"])
                if cpv:
                    cpv_set.add(str(cpv))
    return cpv_set


def _earliest_contract_signed(snapshots: list[dict]) -> datetime | None:
    """Return the earliest contract.dateSigned across all snapshots as a timezone-aware datetime."""
    dates: list[datetime] = []
    for snap in snapshots:
        for contract in snap["payload"].get("contracts", []):
            dt = _parse_iso(contract.get("dateSigned"))
            if dt is not None:
                dates.append(dt)
    return min(dates) if dates else None


def _pit_reconstruct(
    entity_id: str,
    snapshots: list[dict],
    cutoff: datetime | None,
) -> dict:
    """PIT path — reconstruct field values from the latest snapshot strictly before cutoff.

    Used when ≥1 snapshot predates the signing cutoff. All fields in _FIELD_ADMISSION
    are extracted (admission status is irrelevant here — the values are pre-signing by
    construction). When cutoff is None (called directly in unit tests), all snapshots
    are used as the pre-signing set.

    Returns a dict with a private key ``_item_cpvs`` (set[str]) that must be popped
    by the caller before writing to Parquet.
    """
    if cutoff is not None:
        pre = [
            s for s in snapshots
            if _parse_iso(s["date_modified"]) is not None
            and _parse_iso(s["date_modified"]) < cutoff
        ]
    else:
        pre = list(snapshots)

    # Later snapshots override earlier (last-seen-pre-cutoff wins per field)
    merged: dict = {}
    for snap in pre:
        payload = snap["payload"]
        for col, keys, _ in _FIELD_ADMISSION:
            val = _nested_get(payload, keys)
            if val is not None:
                merged[col] = val

    item_cpvs: set[str] = set()
    tender_main_cpv: str | None = None
    for snap in pre:
        for item in snap["payload"].get("items", []):
            cpv = _nested_get(item, ["classification", "id"])
            if cpv:
                item_cpvs.add(str(cpv))
    if pre:
        items = pre[-1]["payload"].get("items", [])
        if items:
            tender_main_cpv = _nested_get(items[0], ["classification", "id"])
            if tender_main_cpv is not None:
                tender_main_cpv = str(tender_main_cpv)

    funders_json = json.dumps(pre[-1]["payload"].get("funders") or []) if pre else "[]"

    return {
        "tender_id": entity_id,
        "cutoff_date_signed": cutoff.isoformat() if cutoff is not None else None,
        "reached_signing": cutoff is not None,
        "leakage_basis": "pit_reconstructed",
        "buyer_code": merged.get("buyer_code"),
        "tender_main_cpv": tender_main_cpv,
        "funders_json": funders_json,
        "_item_cpvs": item_cpvs,
        **{col: merged.get(col) for col, _, _ in _FIELD_ADMISSION if col != "buyer_code"},
    }


def _proxy_reconstruct(
    entity_id: str,
    latest_snapshot: dict,
    cutoff: datetime | None,
    config: ReconstructionConfig,
) -> dict:
    """Proxy path — extract allowlisted fields from the terminal (current-state) snapshot.

    Used when no pre-cutoff snapshot exists. Values are taken from the latest snapshot
    but only for fields whose proxy_admission is "allow". Denylisted fields are never
    admitted. Grey-zone fields are excluded unless config.admit_grey_with_flag is True
    (experimental; for sensitivity analysis only — do not use for primary training).

    Returns a dict with a private key ``_item_cpvs`` that must be popped by the caller.
    """
    payload = latest_snapshot["payload"]
    admit_grey = config.admit_grey_with_flag

    merged: dict = {}
    for col, keys, admission in _FIELD_ADMISSION:
        if admission == "deny":
            continue
        if admission == "grey" and not admit_grey:
            continue
        val = _nested_get(payload, keys)
        if val is not None:
            merged[col] = val

    item_cpvs: set[str] = set()
    tender_main_cpv: str | None = None
    for item in payload.get("items", []):
        cpv = _nested_get(item, ["classification", "id"])
        if cpv:
            item_cpvs.add(str(cpv))
    items = payload.get("items", [])
    if items:
        tender_main_cpv = _nested_get(items[0], ["classification", "id"])
        if tender_main_cpv is not None:
            tender_main_cpv = str(tender_main_cpv)

    funders_json = json.dumps(payload.get("funders") or [])

    return {
        "tender_id": entity_id,
        "cutoff_date_signed": cutoff.isoformat() if cutoff is not None else None,
        "reached_signing": cutoff is not None,
        "leakage_basis": "current_state_proxy",
        "buyer_code": merged.get("buyer_code"),
        "tender_main_cpv": tender_main_cpv,
        "funders_json": funders_json,
        "_item_cpvs": item_cpvs,
        **{col: merged.get(col) for col, _, _ in _FIELD_ADMISSION if col != "buyer_code"},
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_iso(s) -> datetime | None:
    """Parse an ISO 8601 string to a timezone-aware datetime, returning None on failure."""
    if s is None:
        return None
    try:
        text = str(s).replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, AttributeError):
        return None


def _nested_get(obj, keys: list[str]):
    """Traverse a nested dict by key path, returning None if any level is missing."""
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _log_field_distribution(con: duckdb.DuckDBPyConnection, tenders_glob: str) -> None:
    """Log distinct procurementMethodType and mainProcurementCategory values for verification."""
    try:
        methods = con.execute(
            f"""
            SELECT DISTINCT json_extract_string(payload_json, '$.procurementMethodType') AS v
            FROM read_parquet('{tenders_glob}', hive_partitioning=true)
            WHERE v IS NOT NULL
            ORDER BY v
            """
        ).fetchall()
        cats = con.execute(
            f"""
            SELECT DISTINCT json_extract_string(payload_json, '$.mainProcurementCategory') AS v
            FROM read_parquet('{tenders_glob}', hive_partitioning=true)
            WHERE v IS NOT NULL
            ORDER BY v
            """
        ).fetchall()
        logger.info(
            "Field discovery — procurementMethodType values in raw data: %s",
            [r[0] for r in methods],
        )
        logger.info(
            "Field discovery — mainProcurementCategory values in raw data: %s",
            [r[0] for r in cats],
        )
    except Exception as exc:
        logger.debug("Field distribution log skipped (no data yet?): %s", exc)


def _log_field_coverage(rows: list[dict]) -> None:
    """Residual-risk report: leakage basis counts, field admission summary, null coverage."""
    if not rows:
        return

    n = len(rows)
    n_pit   = sum(1 for r in rows if r.get("leakage_basis") == "pit_reconstructed")
    n_proxy = sum(1 for r in rows if r.get("leakage_basis") == "current_state_proxy")
    logger.info(
        "Leakage basis: pit_reconstructed=%d  current_state_proxy=%d  total=%d",
        n_pit, n_proxy, n,
    )

    logger.info(
        "Field admission — allow: %s", sorted(_PROXY_ALLOW_COLS)
    )
    logger.info(
        "Field admission — deny (never in proxy rows): %s", sorted(_PROXY_DENY_COLS)
    )
    logger.info(
        "Field admission — grey (excluded from proxy by default): %s", sorted(_PROXY_GREY_COLS)
    )

    for col, _, adm in _FIELD_ADMISSION:
        null_count = sum(1 for r in rows if r.get(col) is None)
        if null_count:
            logger.info(
                "Coverage: '%s' (%s) null in %d/%d rows", col, adm, null_count, n
            )
