"""Stage 5 label assembly tests.

All tests are offline and deterministic — no Parquet I/O, no DuckDB, no network.
Internal functions (_parse_monitoring, _resolve_monitoring_status,
_aggregate_per_tender, _assign_labels) are tested directly.

Test layers (doc 12 §2):
  - Unit: each mechanism (status mapping, maturity, conflict precedence)
  - Contract/fixture: real Prozorro monitoring payloads parsed correctly
  - Invariant: label_asof stamped on every row; maturity flags correct;
               option1/option2 schema identical; all-positive-wins precedence
"""

import json

from procurement_ml.config import LabelConfig
from procurement_ml.pipeline.labels import (
    _aggregate_per_tender,
    _assign_labels,
    _parse_monitoring,
    _resolve_monitoring_status,
)

from tests.conftest import load_fixture

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ASOF = "2024-12-31"
_CUTOFF = "2024-01-01"  # 365 days before _ASOF


def _config(**kwargs) -> LabelConfig:
    return LabelConfig(
        base_table_path="data/derived/base_table.parquet",
        monitorings_dir="data/raw/monitorings",
        output_path="data/derived/labeled_base_table.parquet",
        **kwargs,
    )


def _base_row(tender_id: str = "t1", cutoff_date_signed: str | None = _CUTOFF) -> dict:
    return {
        "tender_id": tender_id,
        "cutoff_date_signed": cutoff_date_signed,
        "buyer_code": "UA-EDR-123",
        "leakage_basis": "pit_reconstructed",
    }


def _monitoring_record(
    tender_id: str = "t1",
    status: str = "addressed",
    violation_occurred: bool | None = True,
    violation_types: list[str] | None = None,
    date_published: str = "2024-06-01",
) -> dict:
    return {
        "tender_id": tender_id,
        "status": status,
        "violation_occurred": violation_occurred,
        "violation_types": violation_types or [],
        "conclusion_date_published": date_published,
    }


# ---------------------------------------------------------------------------
# Status → category mapping (doc 07 §3.1)
# ---------------------------------------------------------------------------

def test_addressed_maps_to_monitored_violation():
    assert _resolve_monitoring_status("addressed") == "monitored_violation"


def test_completed_maps_to_monitored_violation():
    assert _resolve_monitoring_status("completed") == "monitored_violation"


def test_declined_maps_to_monitored_clean():
    assert _resolve_monitoring_status("declined") == "monitored_clean"


def test_closed_maps_to_monitored_clean():
    assert _resolve_monitoring_status("closed") == "monitored_clean"


def test_active_maps_to_censored():
    assert _resolve_monitoring_status("active") == "censored"


def test_draft_maps_to_censored():
    assert _resolve_monitoring_status("draft") == "censored"


def test_stopped_maps_to_ambiguous():
    assert _resolve_monitoring_status("stopped") == "ambiguous"


def test_cancelled_maps_to_ambiguous():
    assert _resolve_monitoring_status("cancelled") == "ambiguous"


def test_unknown_status_maps_to_ambiguous():
    assert _resolve_monitoring_status("totally_unknown") == "ambiguous"


def test_none_status_maps_to_ambiguous():
    assert _resolve_monitoring_status(None) == "ambiguous"


# ---------------------------------------------------------------------------
# _parse_monitoring: contract tests against real fixtures
# ---------------------------------------------------------------------------

def test_parse_monitoring_addressed_fixture():
    payload = load_fixture("monitoring_addressed.json")
    rec = _parse_monitoring(json.dumps(payload))
    assert rec is not None
    assert rec["tender_id"] == "8d7fb116781540bd967d7ae358ee30d0"
    assert rec["status"] == "addressed"
    assert rec["violation_occurred"] is True
    assert "corruptionDescription" in rec["violation_types"]
    assert rec["conclusion_date_published"] is not None


def test_parse_monitoring_declined_fixture():
    payload = load_fixture("monitoring_declined.json")
    rec = _parse_monitoring(json.dumps(payload))
    assert rec is not None
    assert rec["tender_id"] == "a2027f8d5a504c4993520dbfc8e30acf"
    assert rec["status"] == "declined"
    assert rec["violation_occurred"] is False
    assert rec["violation_types"] == []


def test_parse_monitoring_missing_tender_id_returns_none():
    rec = _parse_monitoring(json.dumps({"status": "addressed", "conclusion": {}}))
    assert rec is None


def test_parse_monitoring_malformed_json_returns_none():
    assert _parse_monitoring("{bad json [}") is None


def test_parse_monitoring_no_conclusion_block():
    rec = _parse_monitoring(json.dumps({"tender_id": "t1", "status": "active"}))
    assert rec is not None
    assert rec["violation_occurred"] is None
    assert rec["violation_types"] == []


# ---------------------------------------------------------------------------
# Conflict precedence (doc 07 §3.1)
# ---------------------------------------------------------------------------

def test_any_positive_wins_over_negative():
    records = [
        _monitoring_record("t1", "addressed"),
        _monitoring_record("t1", "declined", violation_occurred=False, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_violation"


def test_any_positive_wins_over_censored():
    records = [
        _monitoring_record("t1", "active", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "completed"),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_violation"


def test_any_positive_wins_over_ambiguous():
    records = [
        _monitoring_record("t1", "stopped", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "addressed"),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_violation"


def test_negative_wins_over_censored():
    records = [
        _monitoring_record("t1", "active", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "declined", violation_occurred=False, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_clean"


def test_negative_wins_over_ambiguous():
    records = [
        _monitoring_record("t1", "cancelled", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "closed", violation_occurred=False, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_clean"


def test_censored_over_ambiguous():
    records = [
        _monitoring_record("t1", "stopped", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "draft", violation_occurred=None, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "censored"


def test_all_ambiguous_yields_ambiguous():
    records = [
        _monitoring_record("t1", "stopped", violation_occurred=None, violation_types=[]),
        _monitoring_record("t1", "cancelled", violation_occurred=None, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "ambiguous"


def test_violation_types_union_from_all_positive_records():
    records = [
        _monitoring_record("t1", "addressed", violation_types=["typeA"]),
        _monitoring_record("t1", "completed", violation_types=["typeB"]),
    ]
    agg = _aggregate_per_tender(records)
    vtypes = json.loads(agg["t1"]["violation_types"])
    assert "typeA" in vtypes
    assert "typeB" in vtypes


def test_violation_types_deduplicated():
    records = [
        _monitoring_record("t1", "addressed", violation_types=["typeA"]),
        _monitoring_record("t1", "completed", violation_types=["typeA"]),
    ]
    agg = _aggregate_per_tender(records)
    vtypes = json.loads(agg["t1"]["violation_types"])
    assert vtypes.count("typeA") == 1


def test_tender_not_in_aggregated_when_no_records_for_it():
    records = [_monitoring_record("t1")]
    agg = _aggregate_per_tender(records)
    assert "t2" not in agg


def test_multiple_tenders_aggregated_independently():
    records = [
        _monitoring_record("t1", "addressed"),
        _monitoring_record("t2", "declined", violation_occurred=False, violation_types=[]),
    ]
    agg = _aggregate_per_tender(records)
    assert agg["t1"]["monitoring_status"] == "monitored_violation"
    assert agg["t2"]["monitoring_status"] == "monitored_clean"


def test_unmatched_records_counted_not_dropped():
    # Records with no tender_id should not raise; only valid ones reach the result
    records = [
        {"status": "addressed", "violation_occurred": True, "violation_types": []},  # no tender_id
        _monitoring_record("t1", "addressed"),
    ]
    agg = _aggregate_per_tender(records)
    assert "t1" in agg
    assert len(agg) == 1  # the record without tender_id was not added


# ---------------------------------------------------------------------------
# _assign_labels: target column
# ---------------------------------------------------------------------------

def test_monitored_violation_gets_violation_1():
    rows = [_base_row("t1", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "monitored_violation", "violation_types": "[]"}}
    result = _assign_labels(rows, monitoring, _config(), _ASOF)
    assert result[0]["violation"] == 1
    assert result[0]["monitoring_status"] == "monitored_violation"


def test_monitored_clean_gets_violation_0():
    rows = [_base_row("t1", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "monitored_clean", "violation_types": "[]"}}
    result = _assign_labels(rows, monitoring, _config(), _ASOF)
    assert result[0]["violation"] == 0
    assert result[0]["monitoring_status"] == "monitored_clean"


def test_never_monitored_option1_gets_violation_0():
    rows = [_base_row("t1", _CUTOFF)]
    result = _assign_labels(rows, {}, _config(mode="option1"), _ASOF)
    assert result[0]["violation"] == 0
    assert result[0]["monitoring_status"] == "never_monitored"


def test_never_monitored_option2_gets_violation_none():
    rows = [_base_row("t1", _CUTOFF)]
    result = _assign_labels(rows, {}, _config(mode="option2"), _ASOF)
    assert result[0]["violation"] is None
    assert result[0]["monitoring_status"] == "never_monitored"


def test_censored_gets_violation_none():
    rows = [_base_row("t1", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "censored", "violation_types": "[]"}}
    result = _assign_labels(rows, monitoring, _config(), _ASOF)
    assert result[0]["violation"] is None
    assert result[0]["monitoring_status"] == "censored"


def test_ambiguous_gets_violation_none():
    rows = [_base_row("t1", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "ambiguous", "violation_types": "[]"}}
    result = _assign_labels(rows, monitoring, _config(), _ASOF)
    assert result[0]["violation"] is None
    assert result[0]["monitoring_status"] == "ambiguous"


# ---------------------------------------------------------------------------
# Label-time honesty: label_asof stamped on every row (doc 07 §3.3)
# ---------------------------------------------------------------------------

def test_label_asof_stamped_on_every_row():
    rows = [_base_row("t1", _CUTOFF), _base_row("t2", _CUTOFF)]
    result = _assign_labels(rows, {}, _config(), _ASOF)
    for r in result:
        assert r["label_asof"] == _ASOF


def test_label_asof_normalised_to_date_only():
    rows = [_base_row("t1", _CUTOFF)]
    # pass a full ISO datetime as label_asof; should be normalised to date-only
    result = _assign_labels(rows, {}, _config(), "2024-12-31T12:00:00+00:00")
    assert result[0]["label_asof"] == "2024-12-31"


# ---------------------------------------------------------------------------
# Label maturity (doc 07 §3.3)
# ---------------------------------------------------------------------------

def test_label_maturity_days_computed_correctly():
    # 2024-01-01 → 2024-12-31 is 365 days (2024 is a leap year: 366, but Jan 1 → Dec 31 = 365)
    rows = [_base_row("t1", "2024-01-01")]
    result = _assign_labels(rows, {}, _config(), "2024-12-31")
    assert result[0]["label_maturity_days"] == 365


def test_immature_label_true_when_below_threshold():
    rows = [_base_row("t1", "2024-12-01")]  # 30 days before 2024-12-31
    result = _assign_labels(rows, {}, _config(immature_threshold_days=90), "2024-12-31")
    assert result[0]["immature_label"] is True
    assert result[0]["label_maturity_days"] == 30


def test_immature_label_false_when_at_or_above_threshold():
    rows = [_base_row("t1", "2024-01-01")]  # 365 days before 2024-12-31
    result = _assign_labels(rows, {}, _config(immature_threshold_days=90), "2024-12-31")
    assert result[0]["immature_label"] is False
    assert result[0]["label_maturity_days"] == 365


def test_immature_label_true_when_cutoff_is_none():
    row = _base_row("t1")
    row["cutoff_date_signed"] = None
    result = _assign_labels([row], {}, _config(), _ASOF)
    assert result[0]["immature_label"] is True
    assert result[0]["label_maturity_days"] is None


def test_immature_label_exactly_at_threshold_is_mature():
    # maturity_days == threshold → not immature (< is the check)
    rows = [_base_row("t1", "2024-10-02")]  # 90 days before 2024-12-31
    result = _assign_labels(rows, {}, _config(immature_threshold_days=90), "2024-12-31")
    assert result[0]["label_maturity_days"] == 90
    assert result[0]["immature_label"] is False


# ---------------------------------------------------------------------------
# Option 1 / Option 2 schema parity (doc 07 §3.4)
# ---------------------------------------------------------------------------

def test_option2_and_option1_same_schema_for_monitored_rows():
    rows = [_base_row("t1", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "monitored_violation", "violation_types": "[]"}}
    r1 = _assign_labels(rows, monitoring, _config(mode="option1"), _ASOF)[0]
    r2 = _assign_labels(rows, monitoring, _config(mode="option2"), _ASOF)[0]
    assert set(r1.keys()) == set(r2.keys())
    assert r1["violation"] == r2["violation"] == 1


def test_option2_excludes_only_never_monitored_rows():
    rows = [
        _base_row("t_monitored", _CUTOFF),
        _base_row("t_unmonitored", _CUTOFF),
    ]
    monitoring = {
        "t_monitored": {"monitoring_status": "monitored_clean", "violation_types": "[]"},
    }
    result = _assign_labels(rows, monitoring, _config(mode="option2"), _ASOF)
    by_tid = {r["tender_id"]: r for r in result}
    assert by_tid["t_monitored"]["violation"] == 0
    assert by_tid["t_unmonitored"]["violation"] is None


# ---------------------------------------------------------------------------
# Base table columns preserved through the join
# ---------------------------------------------------------------------------

def test_base_table_columns_preserved():
    row = {
        "tender_id": "t1",
        "cutoff_date_signed": _CUTOFF,
        "buyer_code": "UA-EDR-999",
        "procurement_method_type": "aboveThresholdUA",
        "leakage_basis": "pit_reconstructed",
    }
    result = _assign_labels([row], {}, _config(), _ASOF)
    assert result[0]["buyer_code"] == "UA-EDR-999"
    assert result[0]["procurement_method_type"] == "aboveThresholdUA"
    assert result[0]["leakage_basis"] == "pit_reconstructed"


# ---------------------------------------------------------------------------
# Reproducibility invariant (doc 12 §4)
# ---------------------------------------------------------------------------

def test_same_input_produces_identical_output():
    rows = [_base_row("t1", _CUTOFF), _base_row("t2", _CUTOFF)]
    monitoring = {"t1": {"monitoring_status": "monitored_violation", "violation_types": "[]"}}
    r1 = _assign_labels(rows, monitoring, _config(), _ASOF)
    r2 = _assign_labels(rows, monitoring, _config(), _ASOF)
    assert [r["violation"] for r in r1] == [r["violation"] for r in r2]
    assert [r["label_asof"] for r in r1] == [r["label_asof"] for r in r2]
    assert [r["immature_label"] for r in r1] == [r["immature_label"] for r in r2]


# ---------------------------------------------------------------------------
# End-to-end contract tests: real fixtures through the full processing chain
# ---------------------------------------------------------------------------

def test_addressed_fixture_produces_violation_1():
    """Real monitoring_addressed.json → violation=1 via full processing chain."""
    payload = load_fixture("monitoring_addressed.json")
    rec = _parse_monitoring(json.dumps(payload))
    assert rec is not None

    agg = _aggregate_per_tender([rec])
    base = [_base_row(rec["tender_id"], "2018-10-01")]
    result = _assign_labels(base, agg, _config(), "2018-12-31")

    assert result[0]["violation"] == 1
    assert result[0]["monitoring_status"] == "monitored_violation"
    vtypes = json.loads(result[0]["violation_types"])
    assert "corruptionDescription" in vtypes


def test_declined_fixture_produces_violation_0():
    """Real monitoring_declined.json → violation=0 via full processing chain."""
    payload = load_fixture("monitoring_declined.json")
    rec = _parse_monitoring(json.dumps(payload))
    assert rec is not None

    agg = _aggregate_per_tender([rec])
    base = [_base_row(rec["tender_id"], "2018-09-01")]
    result = _assign_labels(base, agg, _config(), "2018-10-31")

    assert result[0]["violation"] == 0
    assert result[0]["monitoring_status"] == "monitored_clean"
    assert json.loads(result[0]["violation_types"]) == []


def test_addressed_then_declined_same_tender_stays_positive():
    """Two real fixtures for the same tender: positive wins over negative."""
    addressed = load_fixture("monitoring_addressed.json")
    declined = load_fixture("monitoring_declined.json")

    # Redirect both to the same tender_id for the conflict-precedence test
    addressed_copy = {**addressed, "tender_id": "shared_tid"}
    declined_copy = {**declined, "tender_id": "shared_tid"}

    rec_a = _parse_monitoring(json.dumps(addressed_copy))
    rec_d = _parse_monitoring(json.dumps(declined_copy))

    agg = _aggregate_per_tender([rec_a, rec_d])
    base = [_base_row("shared_tid", "2018-09-01")]
    result = _assign_labels(base, agg, _config(), "2018-12-31")

    assert result[0]["violation"] == 1
    assert result[0]["monitoring_status"] == "monitored_violation"
