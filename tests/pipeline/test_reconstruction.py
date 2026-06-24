"""Stage 4 reconstruction tests.

All tests are offline and deterministic — no Parquet files, no DuckDB I/O,
no network. The internal functions (_reconstruct_population, _pit_reconstruct,
_proxy_reconstruct, _earliest_contract_signed, _build_uf_cpv_set) are tested
directly.
"""

import json

import pandas as pd
from procurement_ml.config import ReconstructionConfig
from procurement_ml.pipeline.reconstruction import (
    _PROXY_DENY_COLS,
    _PROXY_GREY_COLS,
    _earliest_contract_signed,
    _pit_reconstruct,
    _proxy_reconstruct,
    _reconstruct_population,
)

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------

_IN_METHOD = "aboveThresholdUA"   # English API string (findings.md §9 side-finding)
_OUT_METHOD = "belowThreshold"
_IN_CATEGORY = "works"
_OUT_CATEGORY = "esco"
_UF_CPV = "45233120-6"
_NON_UF_CPV = "99999999-9"

_DATE_BEFORE = "2024-03-01T00:00:00+00:00"
_DATE_SIGNING = "2024-04-15T14:30:00+00:00"
_DATE_AFTER = "2024-06-01T00:00:00+00:00"


def _snap(entity_id, date_modified, payload):
    """Build one raw snapshot row."""
    return {"date_modified": date_modified, "payload": {**payload, "id": entity_id}}


def _make_df(*snapshots_by_tender):
    """Build a snapshots DataFrame from (entity_id, date_modified, payload) tuples."""
    rows = []
    for entity_id, date_modified, payload in snapshots_by_tender:
        rows.append(
            {
                "entity_id": entity_id,
                "date_modified": date_modified,
                "payload_json": json.dumps(payload),
            }
        )
    return pd.DataFrame(rows)


def _base_payload(method=_IN_METHOD, category=_IN_CATEGORY, cpv=_UF_CPV, funders=None):
    return {
        "procurementMethodType": method,
        "mainProcurementCategory": category,
        "procuringEntity": {"identifier": {"id": "UA-EDR-123"}, "name": "Test Buyer"},
        "value": {"amount": 100000.0, "currency": "UAH"},
        "tenderPeriod": {"startDate": "2024-01-10T00:00:00+00:00", "endDate": "2024-02-10T00:00:00+00:00"},
        "status": "active",
        "title": "Test Tender",
        "funders": funders or [],
        "items": [{"classification": {"id": cpv, "scheme": "ДК021"}, "description": "Item"}],
        "contracts": [{"id": "c1", "dateSigned": _DATE_SIGNING}],
    }


def _config(**kwargs):
    return ReconstructionConfig(
        tenders_dir="data/raw/tenders",
        output_path="data/derived/base_table.parquet",
        **kwargs,
    )


# ---------------------------------------------------------------------------
# procurementMethodType filter
# ---------------------------------------------------------------------------

def test_in_scope_method_passes_filter():
    df = _make_df(("t1", _DATE_BEFORE, _base_payload(method=_IN_METHOD)))
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1
    assert rows[0]["tender_id"] == "t1"


def test_out_of_scope_method_is_excluded():
    df = _make_df(("t2", _DATE_BEFORE, _base_payload(method=_OUT_METHOD)))
    rows = _reconstruct_population(df, _config())
    assert rows == []


def test_mixed_methods_keeps_only_in_scope():
    df = _make_df(
        ("t_in", _DATE_BEFORE, _base_payload(method=_IN_METHOD)),
        ("t_out", _DATE_BEFORE, _base_payload(method=_OUT_METHOD)),
    )
    rows = _reconstruct_population(df, _config())
    assert [r["tender_id"] for r in rows] == ["t_in"]


# ---------------------------------------------------------------------------
# mainProcurementCategory filter
# ---------------------------------------------------------------------------

def test_in_scope_category_passes_filter():
    df = _make_df(("t1", _DATE_BEFORE, _base_payload(category=_IN_CATEGORY)))
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1


def test_out_of_scope_category_is_excluded():
    df = _make_df(("t1", _DATE_BEFORE, _base_payload(category=_OUT_CATEGORY)))
    rows = _reconstruct_population(df, _config())
    assert rows == []


def test_null_category_is_excluded():
    payload = _base_payload()
    del payload["mainProcurementCategory"]
    df = _make_df(("t1", _DATE_BEFORE, payload))
    rows = _reconstruct_population(df, _config())
    assert rows == []


# ---------------------------------------------------------------------------
# Point-in-time reconstruction: strict-before-cutoff selection
# ---------------------------------------------------------------------------

def test_pre_cutoff_value_is_selected():
    """The value from the snapshot before signing beats any later value."""
    payload_v1 = _base_payload()
    payload_v1["value"]["amount"] = 100.0
    payload_v1["contracts"] = [{"id": "c1", "dateSigned": _DATE_SIGNING}]

    payload_v2 = {**payload_v1, "value": {"amount": 999.0, "currency": "UAH"}}
    df = _make_df(
        ("t1", _DATE_BEFORE, payload_v1),
        ("t1", _DATE_AFTER, payload_v2),
    )
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1
    # PIT path: value_amount extracted from pre-signing snapshot
    assert rows[0]["value_amount"] == 100.0
    assert rows[0]["leakage_basis"] == "pit_reconstructed"


def test_post_cutoff_snapshot_is_excluded():
    """A field that first appears after signing must not appear in the base table."""
    payload_v1 = _base_payload()
    payload_v1.pop("title", None)
    payload_v1["contracts"] = [{"id": "c1", "dateSigned": _DATE_SIGNING}]

    payload_v2 = {**payload_v1, "title": "Title Added Post-Signing"}
    df = _make_df(
        ("t1", _DATE_BEFORE, payload_v1),
        ("t1", _DATE_AFTER, payload_v2),
    )
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1
    assert rows[0].get("title") is None


# ---------------------------------------------------------------------------
# Tie handling: snapshot exactly at cutoff is excluded (strict <)
# ---------------------------------------------------------------------------

def test_snapshot_exactly_at_cutoff_is_excluded():
    """Equality at the cutoff boundary is post-signing — exclude it."""
    payload = _base_payload()
    payload["value"]["amount"] = 42.0
    payload["contracts"] = [{"id": "c1", "dateSigned": _DATE_SIGNING}]

    snapshots = [_snap("t1", _DATE_SIGNING, payload)]
    cutoff = _earliest_contract_signed(snapshots)
    row = _pit_reconstruct("t1", snapshots, cutoff)
    assert row["value_amount"] is None
    assert row["reached_signing"] is True


def test_snapshot_one_second_before_cutoff_is_included():
    """A snapshot strictly before the cutoff must be selected."""
    just_before = "2024-04-15T14:29:59+00:00"
    payload = _base_payload()
    payload["value"]["amount"] = 77.0
    payload["contracts"] = [{"id": "c1", "dateSigned": _DATE_SIGNING}]

    snapshots = [_snap("t1", just_before, payload)]
    cutoff = _earliest_contract_signed(snapshots)
    row = _pit_reconstruct("t1", snapshots, cutoff)
    assert row["value_amount"] == 77.0


# ---------------------------------------------------------------------------
# No-signed-contract tenders retained with proxy path
# ---------------------------------------------------------------------------

def test_tender_without_contract_is_retained_with_null_cutoff():
    payload = _base_payload()
    payload.pop("contracts", None)
    df = _make_df(("t_nosign", _DATE_BEFORE, payload))
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1
    assert rows[0]["reached_signing"] is False
    assert rows[0]["cutoff_date_signed"] is None


def test_tender_without_contract_takes_proxy_path():
    """No-contract tenders use current_state_proxy — immutability cannot be proved (§3.2)."""
    payload = _base_payload()
    payload.pop("contracts", None)
    df = _make_df(("t_nosign", _DATE_BEFORE, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["leakage_basis"] == "current_state_proxy"


def test_tender_without_contract_allowed_fields_available():
    """Allowlisted fields are present for a no-contract tender via the proxy path."""
    payload = _base_payload()
    payload.pop("contracts", None)
    payload["title"] = "Pre-signing tender"
    df = _make_df(("t_nosign", _DATE_BEFORE, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["title"] == "Pre-signing tender"
    assert rows[0]["tender_period_start"] == "2024-01-10T00:00:00+00:00"


# ---------------------------------------------------------------------------
# CPV population filter
# ---------------------------------------------------------------------------

def test_tender_with_uf_cpv_passes_cpv_filter():
    uf_payload = _base_payload(funders=[{"identifier": {"scheme": "XM-DAC", "id": "44000"}}], cpv=_UF_CPV)
    in_payload = _base_payload(cpv=_UF_CPV)
    df = _make_df(
        ("uf_tender", _DATE_BEFORE, uf_payload),
        ("in_tender", _DATE_BEFORE, in_payload),
    )
    rows = _reconstruct_population(df, _config())
    ids = {r["tender_id"] for r in rows}
    assert "in_tender" in ids


def test_tender_without_uf_cpv_is_excluded():
    uf_payload = _base_payload(funders=[{"identifier": {"scheme": "XM-DAC", "id": "44000"}}], cpv=_UF_CPV)
    out_payload = _base_payload(cpv=_NON_UF_CPV)
    df = _make_df(
        ("uf_tender", _DATE_BEFORE, uf_payload),
        ("out_tender", _DATE_BEFORE, out_payload),
    )
    rows = _reconstruct_population(df, _config())
    ids = {r["tender_id"] for r in rows}
    assert "out_tender" not in ids


def test_cpv_filter_skipped_when_uf_set_is_empty():
    """If no UF-funded tenders have been crawled, skip the CPV filter rather than excluding all."""
    payload = _base_payload(funders=[], cpv=_NON_UF_CPV)
    df = _make_df(("t1", _DATE_BEFORE, payload))
    rows = _reconstruct_population(df, _config())
    assert len(rows) == 1


def test_item_level_cpv_check_uses_all_items():
    """A tender is in-population if ANY item CPV is in the UF set, not just the first."""
    uf_payload = _base_payload(
        funders=[{"identifier": {"scheme": "XM-DAC", "id": "44000"}}], cpv=_UF_CPV
    )
    in_payload = _base_payload()
    in_payload["items"] = [
        {"classification": {"id": _NON_UF_CPV, "scheme": "ДК021"}, "description": "Item 1"},
        {"classification": {"id": _UF_CPV, "scheme": "ДК021"}, "description": "Item 2"},
    ]
    df = _make_df(
        ("uf_tender", _DATE_BEFORE, uf_payload),
        ("in_tender", _DATE_BEFORE, in_payload),
    )
    rows = _reconstruct_population(df, _config())
    ids = {r["tender_id"] for r in rows}
    assert "in_tender" in ids


# ---------------------------------------------------------------------------
# Derived columns
# ---------------------------------------------------------------------------

def test_tender_main_cpv_is_first_item_cpv_from_latest_pre_cutoff_snapshot():
    payload = _base_payload()
    payload["items"] = [
        {"classification": {"id": "11111111-1"}, "description": "First"},
        {"classification": {"id": "22222222-2"}, "description": "Second"},
    ]
    snapshots = [_snap("t1", _DATE_BEFORE, payload)]
    row = _pit_reconstruct("t1", snapshots, None)
    assert row["tender_main_cpv"] == "11111111-1"


def test_buyer_code_is_carried_through():
    df = _make_df(("t1", _DATE_BEFORE, _base_payload()))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["buyer_code"] == "UA-EDR-123"


# ---------------------------------------------------------------------------
# Reproducibility
# ---------------------------------------------------------------------------

def test_same_input_produces_identical_output():
    df = _make_df(
        ("t1", _DATE_BEFORE, _base_payload()),
        ("t2", _DATE_BEFORE, _base_payload(cpv=_UF_CPV, funders=[{"identifier": {"scheme": "XM-DAC", "id": "1"}}])),
    )
    rows1 = _reconstruct_population(df, _config())
    rows2 = _reconstruct_population(df, _config())
    assert [r["tender_id"] for r in rows1] == [r["tender_id"] for r in rows2]
    assert [r["value_amount"] for r in rows1] == [r["value_amount"] for r in rows2]


# ---------------------------------------------------------------------------
# Regime selection (doc 06 §3.4)
# ---------------------------------------------------------------------------

def test_regime_pit_when_pre_cutoff_snapshot_exists():
    """Tender with ≥1 pre-cutoff snapshot → pit_reconstructed."""
    df = _make_df(
        ("t1", _DATE_BEFORE, _base_payload()),
        ("t1", _DATE_AFTER, _base_payload()),
    )
    rows = _reconstruct_population(df, _config())
    assert rows[0]["leakage_basis"] == "pit_reconstructed"


def test_regime_proxy_when_only_post_cutoff_snapshot():
    """Tender with only a post-signing snapshot → current_state_proxy."""
    df = _make_df(("t1", _DATE_AFTER, _base_payload()))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["leakage_basis"] == "current_state_proxy"


def test_regime_proxy_when_snapshot_exactly_at_cutoff():
    """Snapshot exactly at dateSigned (not strictly before) → current_state_proxy."""
    payload = _base_payload()
    payload["contracts"] = [{"id": "c1", "dateSigned": _DATE_SIGNING}]
    df = _make_df(("t1", _DATE_SIGNING, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["leakage_basis"] == "current_state_proxy"


# ---------------------------------------------------------------------------
# Proxy path — field admission (doc 06 §3.6)
# ---------------------------------------------------------------------------

def test_proxy_allowlisted_fields_are_present():
    """Allowlisted fields appear in proxy rows."""
    payload = _base_payload()
    df = _make_df(("t1", _DATE_AFTER, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0]["procurement_method_type"] == _IN_METHOD
    assert rows[0]["buyer_code"] == "UA-EDR-123"
    assert rows[0]["title"] == "Test Tender"
    assert rows[0]["tender_period_start"] == "2024-01-10T00:00:00+00:00"


def test_proxy_denylisted_field_is_absent():
    """tender_status (denylisted) is None in proxy rows, even when the payload carries it."""
    payload = _base_payload()
    payload["status"] = "complete"
    df = _make_df(("t1", _DATE_AFTER, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0].get("tender_status") is None


def test_proxy_grey_zone_excluded_by_default():
    """value_amount (grey zone) is None by default under the proxy path."""
    payload = _base_payload()
    df = _make_df(("t1", _DATE_AFTER, payload))
    rows = _reconstruct_population(df, _config())
    assert rows[0].get("value_amount") is None


def test_proxy_grey_zone_admitted_when_flag_set():
    """value_amount appears when admit_grey_with_flag=True."""
    payload = _base_payload()
    df = _make_df(("t1", _DATE_AFTER, payload))
    rows = _reconstruct_population(df, _config(admit_grey_with_flag=True))
    assert rows[0]["value_amount"] == 100000.0


def test_proxy_reconstruct_directly_denylisted_fields_absent():
    """Direct call to _proxy_reconstruct: no denylisted column appears in output."""
    payload = _base_payload()
    payload["status"] = "complete"
    snap = {"date_modified": _DATE_AFTER, "payload": payload}
    from datetime import datetime, timezone
    cutoff = datetime(2024, 4, 15, 14, 30, tzinfo=timezone.utc)
    row = _proxy_reconstruct("t1", snap, cutoff, _config())
    for col in _PROXY_DENY_COLS:
        assert row.get(col) is None, f"Denylisted column '{col}' must be absent from proxy row"


def test_proxy_reconstruct_directly_grey_zone_absent_by_default():
    """Direct call to _proxy_reconstruct: grey-zone columns are None by default."""
    payload = _base_payload()
    snap = {"date_modified": _DATE_AFTER, "payload": payload}
    row = _proxy_reconstruct("t1", snap, None, _config())
    for col in _PROXY_GREY_COLS:
        assert row.get(col) is None, f"Grey-zone column '{col}' must be absent by default"


# ---------------------------------------------------------------------------
# Invariant sweep (doc 06 §6 — proxy leakage invariant)
# ---------------------------------------------------------------------------

def test_invariant_no_denylisted_column_in_any_proxy_row():
    """Sweep all proxy rows: no denylisted column is ever populated."""
    proxy_payload = _base_payload()
    proxy_payload["status"] = "complete"
    proxy_payload["awards"] = [{"id": "a1", "status": "active"}]

    pit_payload = _base_payload()
    pit_payload["title"] = "PIT tender"

    df = _make_df(
        # proxy row: only post-signing snapshot
        ("t_proxy", _DATE_AFTER, proxy_payload),
        # pit row: pre-signing + post-signing snapshots
        ("t_pit", _DATE_BEFORE, pit_payload),
        ("t_pit", _DATE_AFTER,  {**pit_payload, "title": "updated"}),
    )
    rows = _reconstruct_population(df, _config())
    proxy_rows = [r for r in rows if r.get("leakage_basis") == "current_state_proxy"]
    assert proxy_rows, "Expected at least one proxy row"
    for row in proxy_rows:
        for col in _PROXY_DENY_COLS:
            assert row.get(col) is None, (
                f"Denylisted column '{col}' found in proxy row for tender {row['tender_id']}"
            )
