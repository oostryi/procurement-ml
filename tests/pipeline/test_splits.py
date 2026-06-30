"""Stage 7 dataset assembly and splits tests.

All tests are offline and deterministic — no Parquet I/O, no network.
Internal functions are tested directly.

Test layers (doc 12 §2):
  - Unit: each function in isolation with synthetic inputs
  - Invariant: temporal boundaries enforced; buyer-disjointness guaranteed;
               encoder fit on train only (unknown categories → -1)
"""

import pytest

from procurement_ml.config import SplitConfig
from procurement_ml.pipeline.splits import (
    _apply_category_encoder,
    _assign_split,
    _compute_split_stats,
    _fit_category_encoder,
    _parse_date,
    _split_grouped_buyer,
    _split_temporal,
    _verify_boundaries,
    _verify_buyer_disjoint,
    _UNKNOWN_CATEGORY,
)
from datetime import date


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _config(**kwargs) -> SplitConfig:
    # Mirrors SplitConfig defaults (doc 09 §3.1):
    #   train = 2023-01→2024-05 AND 2025-01→2025-09 (two blocks; gap carved by excluded period)
    #   excluded gap = 2024-06→2024-12
    #   val   = 2025-10→2025-12
    #   test  = 2026-01→2026-03
    defaults = dict(
        feature_matrix_path="data/derived/feature_matrix.parquet",
        labeled_table_path="data/derived/labeled_base_table.parquet",
        output_dir="data/derived/splits",
        train_end="2025-09-30",
        val_start="2025-10-31",  # Oct 1–30 = 30-day grey zone
        val_end="2025-12-31",
        gap_days=30,
        test_start="2026-01-01",
        test_end="2026-03-31",
        grouped_buyer_split=True,
        random_seed=42,
        excluded_training_periods=[["2024-06-01", "2024-12-31"]],
    )
    defaults.update(kwargs)
    return SplitConfig(**defaults)


def _row(tender_id="t1", ref_time="2023-06-01", violation=0, immature=False, buyer=None) -> dict:
    return {
        "tender_id": tender_id,
        "ref_time": ref_time,
        "violation": violation,
        "immature_label": immature,
        "procurement_method_type": "aboveThresholdUA",
        "main_procurement_category": "works",
        "cpv_division": "45",
        "cpv_group": "452",
    }


# ---------------------------------------------------------------------------
# _parse_date
# ---------------------------------------------------------------------------

def test_parse_date_valid():
    assert _parse_date("2023-06-15") == date(2023, 6, 15)


def test_parse_date_datetime_string():
    assert _parse_date("2023-06-15T10:00:00+02:00") == date(2023, 6, 15)


def test_parse_date_none():
    assert _parse_date(None) is None


def test_parse_date_invalid():
    assert _parse_date("not-a-date") is None


# ---------------------------------------------------------------------------
# _assign_split
# ---------------------------------------------------------------------------

def test_assign_split_train():
    cfg = _config()
    assert _assign_split("2023-06-01", cfg) == "train"


def test_assign_split_train_boundary():
    cfg = _config()
    # train_end is inclusive
    assert _assign_split("2024-05-31", cfg) == "train"


def test_assign_split_excluded_training_period():
    cfg = _config()
    # 2024-06-01 is in excluded_training_periods [2024-06-01, 2024-12-31]
    assert _assign_split("2024-06-15", cfg) is None


def test_assign_split_excluded_period_boundary_start():
    cfg = _config()
    assert _assign_split("2024-06-01", cfg) is None


def test_assign_split_excluded_period_boundary_end():
    cfg = _config(train_end="2024-12-31")
    assert _assign_split("2024-12-31", cfg) is None  # in excluded period


def test_assign_split_gap_between_train_and_val():
    cfg = _config()
    # 2024-10-01 falls inside the excluded training period [2024-06-01, 2024-12-31]
    assert _assign_split("2024-10-01", cfg) is None


def test_assign_split_second_training_block():
    cfg = _config()
    # 2025-04-01 is in the second training block (2025-01-01 to 2025-09-30, doc 09 §3.1)
    assert _assign_split("2025-04-01", cfg) == "train"


def test_assign_split_second_training_block_end():
    cfg = _config()
    # 2025-09-30 is the last day of the second training block (train_end is inclusive)
    assert _assign_split("2025-09-30", cfg) == "train"


def test_assign_split_grey_zone_excluded():
    cfg = _config()
    # Oct 1–30 = 30-day grey zone between train_end (Sep 30) and val_start (Oct 31)
    assert _assign_split("2025-10-01", cfg) is None
    assert _assign_split("2025-10-15", cfg) is None
    assert _assign_split("2025-10-30", cfg) is None


def test_assign_split_val():
    cfg = _config()
    assert _assign_split("2025-11-01", cfg) == "val"


def test_assign_split_val_boundary_start():
    cfg = _config()
    assert _assign_split("2025-10-31", cfg) == "val"


def test_assign_split_val_boundary_end():
    cfg = _config()
    assert _assign_split("2025-12-31", cfg) == "val"


def test_assign_split_val_test_are_adjacent():
    cfg = _config()
    # val ends 2025-12-31; test starts 2026-01-01 — no gap between them
    assert _assign_split("2025-12-31", cfg) == "val"
    assert _assign_split("2026-01-01", cfg) == "test"


def test_assign_split_test():
    cfg = _config()
    assert _assign_split("2026-02-01", cfg) == "test"


def test_assign_split_test_boundary_start():
    cfg = _config()
    assert _assign_split("2026-01-01", cfg) == "test"


def test_assign_split_test_boundary_end():
    cfg = _config()
    assert _assign_split("2026-03-31", cfg) == "test"


def test_assign_split_after_test_end():
    cfg = _config()
    assert _assign_split("2026-06-01", cfg) is None


def test_assign_split_none_ref_time():
    cfg = _config()
    assert _assign_split(None, cfg) is None


def test_assign_split_no_excluded_periods():
    cfg = _config(excluded_training_periods=[])
    # Without exclusions, June 2024 is ≤ train_end (2025-09-30) → train
    assert _assign_split("2024-06-15", cfg) == "train"


def test_assign_split_no_excluded_periods_within_train():
    cfg = _config(excluded_training_periods=[], train_end="2024-12-31")
    # Without exclusions, rows before 2024-12-31 are in train
    assert _assign_split("2024-06-15", cfg) == "train"


# ---------------------------------------------------------------------------
# _split_temporal
# ---------------------------------------------------------------------------

def _make_rows(*ref_times):
    return [_row(tender_id=f"t{i}", ref_time=rt) for i, rt in enumerate(ref_times)]


def test_split_temporal_basic_partition():
    cfg = _config()
    rows = _make_rows(
        "2023-06-01",  # train (first block)
        "2025-11-01",  # val (2025-10 to 2025-12)
        "2026-02-01",  # test
        "2024-08-01",  # excluded (in excluded training period)
    )
    splits = _split_temporal(rows, cfg)
    assert len(splits["train"]) == 1
    assert len(splits["val"]) == 1
    assert len(splits["test"]) == 1
    assert len(splits["excluded"]) == 1


def test_split_temporal_no_rows_lost():
    cfg = _config()
    rows = _make_rows("2023-01-01", "2025-06-01", "2026-01-15", "2024-10-01")
    splits = _split_temporal(rows, cfg)
    total = sum(len(v) for v in splits.values())
    assert total == len(rows)


def test_split_temporal_empty_input():
    cfg = _config()
    splits = _split_temporal([], cfg)
    assert all(len(v) == 0 for v in splits.values())


def test_split_temporal_uses_ref_time_field():
    cfg = _config()
    row = _row(ref_time="2023-06-01")
    splits = _split_temporal([row], cfg)
    assert len(splits["train"]) == 1


def test_split_temporal_falls_back_to_cutoff_date_signed():
    cfg = _config()
    row = {"tender_id": "t1", "cutoff_date_signed": "2023-06-01", "violation": 0, "immature_label": False}
    splits = _split_temporal([row], cfg)
    assert len(splits["train"]) == 1


# ---------------------------------------------------------------------------
# _fit_category_encoder
# ---------------------------------------------------------------------------

def test_fit_encoder_builds_vocabulary():
    rows = [
        {"procurement_method_type": "aboveThresholdUA"},
        {"procurement_method_type": "aboveThresholdEU"},
        {"procurement_method_type": "aboveThresholdUA"},  # duplicate
    ]
    encoder = _fit_category_encoder(rows, ("procurement_method_type",))
    vocab = encoder["procurement_method_type"]
    assert "aboveThresholdUA" in vocab
    assert "aboveThresholdEU" in vocab
    assert len(vocab) == 2


def test_fit_encoder_sorted_for_reproducibility():
    rows = [{"cpv_division": "79"}, {"cpv_division": "45"}, {"cpv_division": "33"}]
    encoder = _fit_category_encoder(rows, ("cpv_division",))
    vocab = encoder["cpv_division"]
    values = sorted(vocab, key=vocab.__getitem__)
    assert values == ["33", "45", "79"]


def test_fit_encoder_none_values_not_in_vocab():
    rows = [{"procurement_method_type": None}, {"procurement_method_type": "aboveThresholdUA"}]
    encoder = _fit_category_encoder(rows, ("procurement_method_type",))
    vocab = encoder["procurement_method_type"]
    assert None not in vocab
    assert "aboveThresholdUA" in vocab


def test_fit_encoder_empty_train_gives_empty_vocab():
    encoder = _fit_category_encoder([], ("procurement_method_type",))
    assert encoder["procurement_method_type"] == {}


def test_fit_encoder_multiple_columns():
    rows = [{"col_a": "x", "col_b": "p"}, {"col_a": "y", "col_b": "q"}]
    encoder = _fit_category_encoder(rows, ("col_a", "col_b"))
    assert "x" in encoder["col_a"]
    assert "p" in encoder["col_b"]


# ---------------------------------------------------------------------------
# _apply_category_encoder
# ---------------------------------------------------------------------------

def test_apply_encoder_known_category():
    encoder = {"procurement_method_type": {"aboveThresholdUA": 1, "aboveThresholdEU": 2}}
    rows = [{"procurement_method_type": "aboveThresholdUA"}]
    result = _apply_category_encoder(rows, encoder)
    assert result[0]["procurement_method_type"] == 1


def test_apply_encoder_unknown_category_gets_sentinel():
    encoder = {"procurement_method_type": {"aboveThresholdUA": 1}}
    rows = [{"procurement_method_type": "unknownMethod"}]
    result = _apply_category_encoder(rows, encoder)
    assert result[0]["procurement_method_type"] == _UNKNOWN_CATEGORY


def test_apply_encoder_none_value_gets_zero():
    encoder = {"procurement_method_type": {"aboveThresholdUA": 1}}
    rows = [{"procurement_method_type": None}]
    result = _apply_category_encoder(rows, encoder)
    assert result[0]["procurement_method_type"] == 0


def test_apply_encoder_does_not_mutate_original():
    encoder = {"cpv_division": {"45": 1}}
    original = {"cpv_division": "45", "other_field": "preserved"}
    result = _apply_category_encoder([original], encoder)
    assert original["cpv_division"] == "45"  # original unchanged
    assert result[0]["cpv_division"] == 1
    assert result[0]["other_field"] == "preserved"


def test_apply_encoder_non_categorical_fields_preserved():
    encoder = {"cpv_division": {"45": 1}}
    rows = [{"cpv_division": "45", "uf_flag": 2, "log_expected_value": 11.5}]
    result = _apply_category_encoder(rows, encoder)
    assert result[0]["uf_flag"] == 2
    assert result[0]["log_expected_value"] == 11.5


# ---------------------------------------------------------------------------
# Encoder train-only invariant
# ---------------------------------------------------------------------------

def test_encoder_fit_only_on_train_does_not_see_val_values():
    """A value that appears only in val must be unknown (-1) after encoding."""
    train_rows = [{"procurement_method_type": "aboveThresholdUA"}]
    val_rows   = [{"procurement_method_type": "competitiveOrdering"}]  # not in train
    encoder = _fit_category_encoder(train_rows, ("procurement_method_type",))
    encoded_val = _apply_category_encoder(val_rows, encoder)
    assert encoded_val[0]["procurement_method_type"] == _UNKNOWN_CATEGORY, (
        "Val-only categories must be encoded as unknown, not from val data"
    )


# ---------------------------------------------------------------------------
# _compute_split_stats
# ---------------------------------------------------------------------------

def test_stats_positive_rate():
    rows = [
        {"violation": 1, "immature_label": False},
        {"violation": 0, "immature_label": False},
        {"violation": 0, "immature_label": False},
    ]
    stats = _compute_split_stats(rows)
    assert stats["positive_rate"] == pytest.approx(1 / 3)
    assert stats["n_rows"] == 3


def test_stats_immature_share():
    rows = [
        {"violation": 0, "immature_label": True},
        {"violation": 0, "immature_label": True},
        {"violation": 0, "immature_label": False},
    ]
    stats = _compute_split_stats(rows)
    assert stats["immature_share"] == pytest.approx(2 / 3)


def test_stats_none_violations_excluded_from_rate():
    rows = [
        {"violation": 1, "immature_label": False},
        {"violation": None, "immature_label": False},  # censored
    ]
    stats = _compute_split_stats(rows)
    assert stats["n_labeled"] == 1
    assert stats["positive_rate"] == pytest.approx(1.0)


def test_stats_empty_split():
    stats = _compute_split_stats([])
    assert stats["n_rows"] == 0
    assert stats["positive_rate"] is None
    assert stats["immature_share"] is None


def test_stats_all_none_violations():
    rows = [{"violation": None, "immature_label": False}]
    stats = _compute_split_stats(rows)
    assert stats["positive_rate"] is None  # no labeled rows


# ---------------------------------------------------------------------------
# _verify_boundaries
# ---------------------------------------------------------------------------

def test_verify_boundaries_passes_for_valid_splits():
    cfg = _config()
    splits = {
        "train": [_row(ref_time="2023-06-01"), _row(ref_time="2025-04-01")],  # both train blocks
        "val":   [_row(ref_time="2025-10-31"), _row(ref_time="2025-11-15")],  # after grey zone
        "test":  [_row(ref_time="2026-01-15")],
    }
    _verify_boundaries(splits, cfg)  # must not raise


def test_verify_boundaries_raises_on_train_overflow():
    cfg = _config()
    splits = {
        "train": [_row(ref_time="2025-11-01")],  # in val window [2025-10-01, 2025-12-31]
        "val": [], "test": [],
    }
    with pytest.raises(AssertionError, match="train_end"):
        _verify_boundaries(splits, cfg)


def test_verify_boundaries_raises_on_val_out_of_range():
    cfg = _config()
    splits = {
        "train": [],
        "val": [_row(ref_time="2023-01-01")],  # in train window
        "test": [],
    }
    with pytest.raises(AssertionError):
        _verify_boundaries(splits, cfg)


def test_verify_boundaries_raises_on_test_before_test_start():
    cfg = _config()
    splits = {
        "train": [], "val": [],
        "test": [_row(ref_time="2025-11-01")],  # in gap after val
    }
    with pytest.raises(AssertionError):
        _verify_boundaries(splits, cfg)


def test_verify_boundaries_raises_when_gap_days_not_met():
    # Require 30-day gap but train_end/val_start are only 1 day apart — should fail.
    cfg = _config(gap_days=30, train_end="2025-09-30", val_start="2025-10-01")
    splits = {"train": [], "val": [], "test": []}
    with pytest.raises(AssertionError, match="gap_days"):
        _verify_boundaries(splits, cfg)


def test_verify_boundaries_passes_when_gap_days_met():
    # 30-day gap: train ends Sep 30, val starts Oct 30 (30 days later).
    cfg = _config(gap_days=30, train_end="2025-09-30", val_start="2025-10-30",
                  val_end="2025-12-31", test_start="2026-01-01", test_end="2026-03-31")
    splits = {"train": [], "val": [], "test": []}
    _verify_boundaries(splits, cfg)  # must not raise


# ---------------------------------------------------------------------------
# _split_grouped_buyer
# ---------------------------------------------------------------------------

def _make_rows_with_buyers(buyer_ref_pairs):
    """Create rows where each (buyer_code, ref_time) tuple is one row."""
    rows = []
    buyer_map = {}
    for i, (buyer, ref) in enumerate(buyer_ref_pairs):
        tid = f"t{i}"
        rows.append({
            "tender_id": tid,
            "ref_time": ref,
            "violation": 0,
            "immature_label": False,
        })
        buyer_map[tid] = buyer
    return rows, buyer_map


def test_grouped_buyer_split_produces_disjoint_tender_sets():
    # 10 buyers, each with one tender
    buyer_refs = [(f"buyer_{i:02d}", f"202{i % 5 + 1}-01-01") for i in range(10)]
    rows, buyer_map = _make_rows_with_buyers(buyer_refs)
    cfg = _config()
    grouped = _split_grouped_buyer(rows, buyer_map, cfg)
    train_ids = frozenset(r["tender_id"] for r in grouped["train"])
    test_ids  = frozenset(r["tender_id"] for r in grouped["test"])
    assert train_ids.isdisjoint(test_ids)


def test_grouped_buyer_split_70_15_15_proportions():
    # 20 buyers → 14 train, 3 val, 3 test
    buyer_refs = [(f"buyer_{i:02d}", f"2023-{i:02d}-01") for i in range(1, 21)]
    rows, buyer_map = _make_rows_with_buyers(buyer_refs)
    cfg = _config()
    grouped = _split_grouped_buyer(rows, buyer_map, cfg)
    n = len(buyer_refs)
    assert len(grouped["train"]) == int(n * 0.70)
    assert len(grouped["val"])   == int(n * 0.15)
    assert len(grouped["test"])  == n - int(n * 0.70) - int(n * 0.15)


def test_grouped_buyer_earliest_buyers_go_to_train():
    """Buyers with the earliest tenders must be in train."""
    buyer_refs = [
        ("early_buyer", "2020-01-01"),
        ("mid_buyer",   "2022-01-01"),
        ("late_buyer",  "2024-01-01"),
    ]
    rows, buyer_map = _make_rows_with_buyers(buyer_refs)
    cfg = _config()
    grouped = _split_grouped_buyer(rows, buyer_map, cfg)
    # With 3 buyers: 70% → 2 train, 15% → 0 val, rest → 1 test
    n_train = int(3 * 0.70)  # = 2
    train_ids = frozenset(r["tender_id"] for r in grouped["train"])
    # early_buyer (t0) and mid_buyer (t1) should be in train
    assert "t0" in train_ids  # early_buyer
    assert "t1" in train_ids  # mid_buyer


def test_grouped_buyer_rows_without_buyer_excluded():
    rows = [
        {"tender_id": "t1", "ref_time": "2023-01-01", "violation": 0, "immature_label": False},
        {"tender_id": "t2", "ref_time": "2023-02-01", "violation": 0, "immature_label": False},
    ]
    # buyer_map only knows about t1
    buyer_map = {"t1": "buyer_A"}
    cfg = _config()
    grouped = _split_grouped_buyer(rows, buyer_map, cfg)
    total = sum(len(v) for v in grouped.values())
    # t2 has no buyer → excluded from grouped split
    assert total == 1


def test_grouped_buyer_reproducible_with_same_config():
    buyer_refs = [(f"buyer_{i}", f"2023-0{i % 9 + 1}-01") for i in range(9)]
    rows, buyer_map = _make_rows_with_buyers(buyer_refs)
    cfg = _config(random_seed=42)
    g1 = _split_grouped_buyer(rows, buyer_map, cfg)
    g2 = _split_grouped_buyer(rows, buyer_map, cfg)
    assert [r["tender_id"] for r in g1["train"]] == [r["tender_id"] for r in g2["train"]]
    assert [r["tender_id"] for r in g1["test"]]  == [r["tender_id"] for r in g2["test"]]


# ---------------------------------------------------------------------------
# _verify_buyer_disjoint
# ---------------------------------------------------------------------------

def test_verify_buyer_disjoint_passes_for_clean_split():
    grouped = {
        "train": [{"tender_id": "t1"}, {"tender_id": "t2"}],
        "val":   [{"tender_id": "t3"}],
        "test":  [{"tender_id": "t4"}, {"tender_id": "t5"}],
    }
    _verify_buyer_disjoint(grouped)  # must not raise


def test_verify_buyer_disjoint_raises_on_overlap():
    grouped = {
        "train": [{"tender_id": "t1"}, {"tender_id": "t2"}],
        "val":   [{"tender_id": "t3"}],
        "test":  [{"tender_id": "t2"}],  # t2 also in train
    }
    with pytest.raises(AssertionError, match="train and test"):
        _verify_buyer_disjoint(grouped)


def test_verify_buyer_disjoint_empty_test_passes():
    grouped = {
        "train": [{"tender_id": "t1"}],
        "val":   [],
        "test":  [],
    }
    _verify_buyer_disjoint(grouped)  # must not raise


# ---------------------------------------------------------------------------
# Reproducibility invariant (doc 12 §4)
# ---------------------------------------------------------------------------

def test_temporal_split_reproducible():
    cfg = _config()
    rows = _make_rows("2023-01-01", "2025-06-01", "2026-02-01")
    s1 = _split_temporal(rows, cfg)
    s2 = _split_temporal(rows, cfg)
    assert [r["tender_id"] for r in s1["train"]] == [r["tender_id"] for r in s2["train"]]


def test_encoder_reproducible():
    rows = [{"procurement_method_type": "aboveThresholdUA"}, {"procurement_method_type": "aboveThresholdEU"}]
    e1 = _fit_category_encoder(rows, ("procurement_method_type",))
    e2 = _fit_category_encoder(rows, ("procurement_method_type",))
    assert e1 == e2
