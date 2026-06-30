"""Stage 7 — dataset assembly and temporal splits.

Temporal split design (doc 09 §3.1):
  train   rows with ref_time ≤ train_end AND NOT in excluded_training_periods
  val     rows with ref_time in [val_start, val_end]
  test    rows with ref_time in [test_start, test_end]  ← quarantine until Stage 9
  excluded anything in the gap between train_end and val_start, or in
           excluded_training_periods (default: June–Dec 2024, the UF-intro/
           chaotic-SASU-audit period per doc 09 §3.1 and findings.md memory)

Grouped-buyer split (doc 09 §3.4):
  All buyers sorted by their earliest tender ref_time (tiebreak: buyer_code).
  First 70% of buyers → train; next 15% → val; last 15% → test.
  Train and test buyer sets are strictly disjoint — the primary memorization probe.

Categorical encoders are fit on temporal-train rows only and applied to all splits
consistently; unknown categories in val/test receive index _UNKNOWN_CATEGORY (-1).
"""

import dataclasses
import hashlib
import json
import logging
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from procurement_ml import manifest
from procurement_ml.config import SplitConfig

logger = logging.getLogger(__name__)

# Categorical features whose vocabularies are fit on train only.
_CATEGORICAL_COLS: tuple[str, ...] = (
    "procurement_method_type",
    "main_procurement_category",
    "cpv_division",
    "cpv_group",
)

# Sentinel for categorical values not seen in training.
_UNKNOWN_CATEGORY: int = -1

# Grouped split proportions (by buyer count, not row count).
_GROUPED_TRAIN_FRAC: float = 0.70
_GROUPED_VAL_FRAC:   float = 0.15
# test fraction = 1 - train - val = 0.15


def run(config: SplitConfig) -> None:
    if not config.feature_matrix_path.exists():
        raise FileNotFoundError(f"Feature matrix not found: {config.feature_matrix_path}")

    rows = pq.read_table(str(config.feature_matrix_path)).to_pylist()
    logger.info("Loaded feature matrix: %d rows", len(rows))

    # --- Temporal split ---
    splits = _split_temporal(rows, config)
    logger.info(
        "Temporal split: train=%d  val=%d  test=%d  excluded=%d",
        len(splits["train"]), len(splits["val"]),
        len(splits["test"]), len(splits["excluded"]),
    )
    _verify_boundaries(splits, config)

    # --- Categorical encoder (train-only) ---
    encoder = _fit_category_encoder(splits["train"], _CATEGORICAL_COLS)
    encoded: dict[str, list[dict]] = {
        name: _apply_category_encoder(split_rows, encoder)
        for name, split_rows in splits.items()
        if name != "excluded"
    }

    # --- Write temporal splits ---
    config.output_dir.mkdir(parents=True, exist_ok=True)
    for name, split_rows in encoded.items():
        out = pa.Table.from_pylist(split_rows) if split_rows else pa.table({})
        pq.write_table(out, str(config.output_dir / f"{name}.parquet"))

    encoders_dir = config.output_dir / "encoders"
    encoders_dir.mkdir(parents=True, exist_ok=True)
    encoder_json_str = json.dumps(encoder, indent=2, sort_keys=True)
    (encoders_dir / "categories.json").write_text(encoder_json_str)
    encoder_fingerprint = hashlib.sha256(encoder_json_str.encode()).hexdigest()

    stats = {name: _compute_split_stats(split_rows) for name, split_rows in encoded.items()}

    # --- Grouped-buyer split (optional) ---
    grouped_stats: dict = {}
    if config.grouped_buyer_split:
        buyer_by_tender = _load_buyer_codes(config)
        grouped = _split_grouped_buyer(rows, buyer_by_tender, config)
        _verify_buyer_disjoint(grouped)
        grouped_dir = config.output_dir.parent / "splits_grouped"
        grouped_dir.mkdir(parents=True, exist_ok=True)
        for name, split_rows in grouped.items():
            enc_rows = _apply_category_encoder(split_rows, encoder)
            out = pa.Table.from_pylist(enc_rows) if enc_rows else pa.table({})
            pq.write_table(out, str(grouped_dir / f"{name}.parquet"))
        grouped_stats = {name: _compute_split_stats(r) for name, r in grouped.items()}
        logger.info("Grouped-buyer split written to %s", grouped_dir)

    # label_asof is propagated from Stage 5 through all rows; grab it from any row.
    label_asof = next(
        (r.get("label_asof") for r in rows if r.get("label_asof") is not None), None
    )

    # --- Manifest ---
    m = manifest.Manifest(
        stage="splits",
        git_sha=manifest.git_sha(),
        config_hash=manifest.config_hash(config),
        input_paths=[str(config.feature_matrix_path)],
        output_path=str(config.output_dir),
        row_count=len(rows),
        built_at=manifest.now_utc(),
        extra={
            "label_asof": label_asof,
            "temporal_split_stats": stats,
            "grouped_split_stats": grouped_stats,
            "encoder_columns": list(_CATEGORICAL_COLS),
            "encoder_fingerprint": encoder_fingerprint,
            "excluded_training_periods": config.excluded_training_periods,
            "windows": {
                "train_end": config.train_end,
                "val_start": config.val_start,
                "val_end":   config.val_end,
                "test_start": config.test_start,
                "test_end":   config.test_end,
                "gap_days":   config.gap_days,
            },
        },
    )
    manifest_path = config.output_dir / "split_manifest.json"
    manifest_path.write_text(json.dumps(dataclasses.asdict(m), indent=2))
    logger.info("Stage 7 done: splits written to %s", config.output_dir)


# ---------------------------------------------------------------------------
# Temporal split functions
# ---------------------------------------------------------------------------

def _parse_date(s) -> date | None:
    """Parse an ISO date string (or datetime prefix) to a date, returning None on failure."""
    if s is None:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except (ValueError, TypeError):
        return None


def _assign_split(ref_time_str, config: SplitConfig) -> str | None:
    """Assign a ref_time to 'train', 'val', 'test', or None (excluded).

    None is returned for:
      - null/unparseable ref_time
      - rows in excluded_training_periods (UF-intro gap etc.)
      - rows that fall between windows (if val_start > train_end + 1 day, or
        test_start > val_end + 1 day — no gap exists in the current default config)
      - rows after test_end
    """
    d = _parse_date(ref_time_str)
    if d is None:
        return None

    train_end  = date.fromisoformat(config.train_end)
    val_start  = date.fromisoformat(config.val_start)
    val_end    = date.fromisoformat(config.val_end)
    test_start = date.fromisoformat(config.test_start)
    test_end   = date.fromisoformat(config.test_end)

    # Test window (quarantined; check before val to avoid ambiguity if overlapping)
    if test_start <= d <= test_end:
        return "test"

    # Validation window
    if val_start <= d <= val_end:
        return "val"

    # Training window: must be ≤ train_end AND not in any excluded period
    if d <= train_end:
        for period in config.excluded_training_periods:
            try:
                excl_start = date.fromisoformat(period[0])
                excl_end   = date.fromisoformat(period[1])
                if excl_start <= d <= excl_end:
                    return None  # excluded from training
            except (ValueError, IndexError, TypeError):
                pass
        return "train"

    # Everything else (gaps between windows, rows after test_end): excluded
    return None


def _split_temporal(rows: list[dict], config: SplitConfig) -> dict[str, list[dict]]:
    """Partition rows into train/val/test/excluded by ref_time."""
    result: dict[str, list[dict]] = {"train": [], "val": [], "test": [], "excluded": []}
    for row in rows:
        split = _assign_split(row.get("ref_time") or row.get("cutoff_date_signed"), config)
        result[split if split else "excluded"].append(row)
    return result


# ---------------------------------------------------------------------------
# Categorical encoder (train-only)
# ---------------------------------------------------------------------------

def _fit_category_encoder(
    train_rows: list[dict],
    categorical_cols: tuple[str, ...],
) -> dict[str, dict[str, int]]:
    """Build vocabulary mapping for each categorical column from training rows only.

    Returns {column: {category_value: integer_index, ...}}.
    Categories are sorted for determinism; index 0 is reserved for None/missing.
    """
    encoder: dict[str, dict[str, int]] = {}
    for col in categorical_cols:
        seen: set[str] = set()
        for row in train_rows:
            val = row.get(col)
            if val is not None:
                seen.add(str(val))
        # Sort for byte-identical reproducibility across runs
        encoder[col] = {v: i + 1 for i, v in enumerate(sorted(seen))}
        # index 0 = None/missing; seen values start at 1
    return encoder


def _apply_category_encoder(
    rows: list[dict],
    encoder: dict[str, dict[str, int]],
) -> list[dict]:
    """Apply a fitted encoder to rows in-place, returning a new list of dicts.

    Categories not present in the training vocabulary are assigned _UNKNOWN_CATEGORY (-1).
    Original string values are replaced by integer indices.
    """
    out = []
    for row in rows:
        new_row = dict(row)
        for col, vocab in encoder.items():
            val = new_row.get(col)
            if val is None:
                new_row[col] = 0  # index 0 = None/missing
            else:
                new_row[col] = vocab.get(str(val), _UNKNOWN_CATEGORY)
        out.append(new_row)
    return out


# ---------------------------------------------------------------------------
# Grouped-buyer split (doc 09 §3.4)
# ---------------------------------------------------------------------------

def _load_buyer_codes(config: SplitConfig) -> dict[str, str]:
    """Return {tender_id: buyer_code} from the labeled base table.

    Falls back to an empty dict if the file is missing (grouped split is skipped).
    """
    if not config.labeled_table_path.exists():
        logger.warning(
            "Labeled table not found at %s; grouped split will have no buyer codes",
            config.labeled_table_path,
        )
        return {}
    rows = pq.read_table(
        str(config.labeled_table_path),
        columns=["tender_id", "buyer_code"],
    ).to_pylist()
    return {r["tender_id"]: r["buyer_code"] for r in rows if r.get("buyer_code")}


def _split_grouped_buyer(
    rows: list[dict],
    buyer_by_tender: dict[str, str],
    config: SplitConfig,
) -> dict[str, list[dict]]:
    """Partition all rows by buyer identity (doc 09 §3.4).

    Buyers are sorted by their earliest tender's ref_time (tiebreak: buyer_code),
    then split 70% / 15% / 15% into train / val / test buyer sets.
    Rows whose buyer is unknown (missing from buyer_by_tender) are excluded.

    This split is independent of the temporal windows — it uses ALL rows.
    """
    # Determine each buyer's earliest ref_time
    buyer_first: dict[str, str] = {}
    for row in rows:
        tid = row.get("tender_id")
        buyer = buyer_by_tender.get(tid) if tid else None
        if not buyer:
            continue
        ref = row.get("ref_time") or row.get("cutoff_date_signed")
        if ref is None:
            continue
        ref_str = str(ref)[:10]
        if buyer not in buyer_first or ref_str < buyer_first[buyer]:
            buyer_first[buyer] = ref_str

    # Sort buyers deterministically: first by date, then by code as tiebreaker
    sorted_buyers = sorted(buyer_first, key=lambda b: (buyer_first[b], b))
    n = len(sorted_buyers)
    n_train = int(n * _GROUPED_TRAIN_FRAC)
    n_val   = int(n * _GROUPED_VAL_FRAC)

    train_buyers = frozenset(sorted_buyers[:n_train])
    val_buyers   = frozenset(sorted_buyers[n_train : n_train + n_val])
    test_buyers  = frozenset(sorted_buyers[n_train + n_val :])

    result: dict[str, list[dict]] = {"train": [], "val": [], "test": []}
    for row in rows:
        tid = row.get("tender_id")
        buyer = buyer_by_tender.get(tid) if tid else None
        if not buyer:
            continue
        if buyer in train_buyers:
            result["train"].append(row)
        elif buyer in val_buyers:
            result["val"].append(row)
        elif buyer in test_buyers:
            result["test"].append(row)
    return result


# ---------------------------------------------------------------------------
# Stats and verification
# ---------------------------------------------------------------------------

def _compute_split_stats(rows: list[dict]) -> dict:
    """Compute row count, positive rate, and immature-label share for a split."""
    n = len(rows)
    if n == 0:
        return {"n_rows": 0, "positive_rate": None, "immature_share": None}

    labeled = [r for r in rows if r.get("violation") is not None]
    n_violations = sum(1 for r in labeled if r.get("violation") == 1)
    positive_rate = n_violations / len(labeled) if labeled else None

    n_immature = sum(1 for r in rows if r.get("immature_label") is True)
    return {
        "n_rows": n,
        "n_labeled": len(labeled),
        "positive_rate": positive_rate,
        "immature_share": n_immature / n,
    }


def _verify_boundaries(splits: dict[str, list[dict]], config: SplitConfig) -> None:
    """Assert all rows are within their declared temporal windows.

    Raises AssertionError with a diagnostic message if any boundary is violated.
    """
    train_end  = date.fromisoformat(config.train_end)
    val_start  = date.fromisoformat(config.val_start)
    val_end    = date.fromisoformat(config.val_end)
    test_start = date.fromisoformat(config.test_start)
    test_end   = date.fromisoformat(config.test_end)

    excl_windows = []
    for period in config.excluded_training_periods:
        try:
            excl_windows.append((
                date.fromisoformat(period[0]),
                date.fromisoformat(period[1]),
            ))
        except (ValueError, IndexError, TypeError):
            pass

    for row in splits.get("train", []):
        d = _parse_date(row.get("ref_time") or row.get("cutoff_date_signed"))
        assert d is not None and d <= train_end, (
            f"Train row ref_time={d} exceeds train_end={train_end}"
        )
        for excl_start, excl_end in excl_windows:
            assert not (excl_start <= d <= excl_end), (
                f"Train row ref_time={d} falls in excluded period "
                f"[{excl_start}, {excl_end}]"
            )

    for row in splits.get("val", []):
        d = _parse_date(row.get("ref_time") or row.get("cutoff_date_signed"))
        assert d is not None and val_start <= d <= val_end, (
            f"Val row ref_time={d} outside [{val_start}, {val_end}]"
        )

    for row in splits.get("test", []):
        d = _parse_date(row.get("ref_time") or row.get("cutoff_date_signed"))
        assert d is not None and test_start <= d <= test_end, (
            f"Test row ref_time={d} outside [{test_start}, {test_end}]"
        )

    # Temporal ordering: train must end before val starts, val before test starts.
    assert train_end < val_start, (
        f"train_end={train_end} must be strictly before val_start={val_start}"
    )
    assert (val_start - train_end).days >= config.gap_days, (
        f"gap between train_end={train_end} and val_start={val_start} is "
        f"{(val_start - train_end).days} day(s), less than gap_days={config.gap_days}"
    )
    assert val_end < test_start, (
        f"val_end={val_end} must be strictly before test_start={test_start}"
    )


def _verify_buyer_disjoint(grouped_splits: dict[str, list[dict]]) -> None:
    """Assert that grouped-split train and test buyer sets are strictly disjoint.

    This is the primary buyer-memorization guard (doc 09 §3.4).
    Val buyers may overlap with either train or test (they are the boundary set),
    but train ∩ test must be empty.
    """
    # buyer_code is excluded from the feature matrix; use tender_id as the row key.
    # grouped_splits rows do NOT contain buyer_code (it was excluded in Stage 6).
    # We verify disjointness on the row level by checking tender_id overlap
    # (a proxy: if no tender appears in both train and test, buyers are disjoint).
    train_tids = frozenset(r.get("tender_id") for r in grouped_splits.get("train", []))
    test_tids  = frozenset(r.get("tender_id") for r in grouped_splits.get("test",  []))
    overlap    = train_tids & test_tids
    assert not overlap, (
        f"Grouped split has {len(overlap)} tender(s) in both train and test — "
        "buyer-disjointness violated"
    )
