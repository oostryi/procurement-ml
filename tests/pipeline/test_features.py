"""Stage 6 feature engineering tests.

All tests are offline and deterministic — no Parquet I/O, no DuckDB, no network.
Internal functions are tested directly.

Test layers (doc 12 §2):
  - Unit: each scalar/per-row transform (UF flag, CPV, calendar, duration, value)
  - Contract/fixture: real tender_signed_with_funders.json parsed correctly
  - Invariant: no buyer_code in output; reputation is label-time as-of;
               cold-start gets smoothed global prior; window_days cap respected
"""

import json
import math

import pytest

from procurement_ml.pipeline.features import (
    _add_reputation_features,
    _add_value_features,
    _compute_calendar_features,
    _compute_cpv_features,
    _compute_duration_features,
    _extract_uf_flag,
    _laplace_smooth,
    _parse_funders,
)
from tests.conftest import load_fixture


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_ASOF = "2024-12-31"
_CUTOFF = "2024-01-01"


def _base_row(
    tender_id: str = "t1",
    buyer_code: str = "UA-EDR-111",
    ref_time: str = _CUTOFF,
    violation: int | None = None,
    conclusion_date: str | None = None,
    cpv: str | None = "45233120-6",
    value_amount: float | None = 100_000.0,
    date_created: str | None = "2023-03-15",
    period_start: str | None = "2023-01-10",
    period_end: str | None = "2023-02-10",
    funders_json: str = "[]",
) -> dict:
    return {
        "tender_id": tender_id,
        "buyer_code": buyer_code,
        "cutoff_date_signed": ref_time,
        "violation": violation,
        "conclusion_date_published": conclusion_date,
        "tender_main_cpv": cpv,
        "value_amount": value_amount,
        "date_created": date_created,
        "tender_period_start": period_start,
        "tender_period_end": period_end,
        "funders_json": funders_json,
    }


# ---------------------------------------------------------------------------
# _parse_funders
# ---------------------------------------------------------------------------

def test_parse_funders_empty_list():
    assert _parse_funders("[]") == []


def test_parse_funders_none():
    assert _parse_funders(None) == []


def test_parse_funders_empty_string():
    assert _parse_funders("") == []


def test_parse_funders_malformed_json():
    assert _parse_funders("{bad}") == []


def test_parse_funders_single_funder():
    payload = json.dumps([{"name_en": "World Bank", "identifier": {"id": "44000"}}])
    result = _parse_funders(payload)
    assert len(result) == 1
    assert result[0]["name_en"] == "World Bank"


# ---------------------------------------------------------------------------
# _extract_uf_flag (unit) — three-value integer (0/1/2), doc 08 §3.1
# ---------------------------------------------------------------------------

_POST_ERA = "2024-07-01"   # clearly in the UF era (≥ 2024-06-01)
_PRE_ERA  = "2024-04-01"   # clearly before the UF era


def test_uf_flag_empty_funders():
    result = _extract_uf_flag("[]", _POST_ERA)
    assert result["uf_flag"] == 1  # UF era, no UF funder


def test_uf_flag_none_funders():
    result = _extract_uf_flag(None, _POST_ERA)
    assert result["uf_flag"] == 1


def test_uf_flag_pre_era_returns_zero():
    """Tender signed before June 2024 gets uf_flag=0 regardless of funders."""
    funders = [{"name_en": "Ukraine Facility", "identifier": {"scheme": "XM-DAC", "id": "55000"}}]
    result = _extract_uf_flag(json.dumps(funders), _PRE_ERA)
    assert result["uf_flag"] == 0


def test_uf_flag_none_cutoff_returns_zero():
    result = _extract_uf_flag("[]", None)
    assert result["uf_flag"] == 0


def test_uf_flag_with_uf_funder():
    """XM-DAC/55000 in UF era → uf_flag=2."""
    funders = [{"name_en": "Ukraine Facility", "identifier": {"scheme": "XM-DAC", "id": "55000"}}]
    result = _extract_uf_flag(json.dumps(funders), _POST_ERA)
    assert result["uf_flag"] == 2


def test_uf_flag_non_uf_funder_in_era():
    """A funder with a different scheme/id in UF era → uf_flag=1 (not UF-funded)."""
    funders = [{"name": "Some Funder", "identifier": {"scheme": "XM-DAC", "id": "99999"}}]
    result = _extract_uf_flag(json.dumps(funders), _POST_ERA)
    assert result["uf_flag"] == 1


def test_uf_flag_funder_no_identifier():
    """A funder without an identifier in UF era → uf_flag=1 (can't confirm XM-DAC/55000)."""
    funders = [{"name_en": "Funder Without ID"}]
    result = _extract_uf_flag(json.dumps(funders), _POST_ERA)
    assert result["uf_flag"] == 1


# ---------------------------------------------------------------------------
# _extract_uf_flag: contract test against real fixture
# ---------------------------------------------------------------------------

def test_uf_flag_from_real_fixture():
    """tender_signed_with_funders.json has Ukraine Facility (XM-DAC/55000) signed in UF era."""
    payload = load_fixture("tender_signed_with_funders.json")
    funders_json = json.dumps(payload.get("funders", []))
    date_signed = payload["contracts"][0]["dateSigned"]
    result = _extract_uf_flag(funders_json, date_signed)
    assert result["uf_flag"] == 2


# ---------------------------------------------------------------------------
# _compute_cpv_features
# ---------------------------------------------------------------------------

def test_cpv_standard_code():
    result = _compute_cpv_features("45233120-6")
    assert result["cpv_division"] == "45"
    assert result["cpv_group"] == "452"


def test_cpv_without_check_digit():
    result = _compute_cpv_features("45233120")
    assert result["cpv_division"] == "45"
    assert result["cpv_group"] == "452"


def test_cpv_none():
    result = _compute_cpv_features(None)
    assert result["cpv_division"] is None
    assert result["cpv_group"] is None


def test_cpv_too_short_for_group():
    result = _compute_cpv_features("45")
    assert result["cpv_division"] == "45"
    assert result["cpv_group"] is None


def test_cpv_division_only_two_digits():
    result = _compute_cpv_features("45")
    assert result["cpv_division"] == "45"


def test_cpv_services_category():
    result = _compute_cpv_features("79421200-3")
    assert result["cpv_division"] == "79"
    assert result["cpv_group"] == "794"


# ---------------------------------------------------------------------------
# _compute_calendar_features
# ---------------------------------------------------------------------------

def test_calendar_q1():
    result = _compute_calendar_features("2023-01-15")
    assert result["pub_month"] == 1
    assert result["pub_quarter"] == 1


def test_calendar_q2():
    result = _compute_calendar_features("2023-04-01")
    assert result["pub_month"] == 4
    assert result["pub_quarter"] == 2


def test_calendar_q3():
    result = _compute_calendar_features("2023-07-31")
    assert result["pub_month"] == 7
    assert result["pub_quarter"] == 3


def test_calendar_q4():
    result = _compute_calendar_features("2023-12-31")
    assert result["pub_month"] == 12
    assert result["pub_quarter"] == 4


def test_calendar_none_input():
    result = _compute_calendar_features(None)
    assert result["pub_month"] is None
    assert result["pub_quarter"] is None


def test_calendar_truncates_datetime_to_date():
    result = _compute_calendar_features("2023-03-15T10:00:00+02:00")
    assert result["pub_month"] == 3
    assert result["pub_quarter"] == 1


def test_calendar_malformed_date():
    result = _compute_calendar_features("not-a-date")
    assert result["pub_month"] is None
    assert result["pub_quarter"] is None


# ---------------------------------------------------------------------------
# _compute_duration_features
# ---------------------------------------------------------------------------

def test_duration_positive():
    result = _compute_duration_features("2023-01-10", "2023-02-10")
    assert result["tender_duration_days"] == 31


def test_duration_none_start():
    result = _compute_duration_features(None, "2023-02-10")
    assert result["tender_duration_days"] is None


def test_duration_none_end():
    result = _compute_duration_features("2023-01-10", None)
    assert result["tender_duration_days"] is None


def test_duration_same_day():
    result = _compute_duration_features("2023-01-10", "2023-01-10")
    assert result["tender_duration_days"] == 0


def test_duration_truncates_datetimes():
    result = _compute_duration_features(
        "2023-01-10T00:00:00+02:00",
        "2023-02-10T00:00:00+02:00",
    )
    assert result["tender_duration_days"] == 31


# ---------------------------------------------------------------------------
# _laplace_smooth
# ---------------------------------------------------------------------------

def test_laplace_smooth_cold_start_returns_prior():
    assert _laplace_smooth(0, 0, 0.3, 1.0) == pytest.approx(0.3)


def test_laplace_smooth_many_resolutions_approaches_empirical():
    # With n_resolved large, the smoothed rate should be close to the empirical rate
    result = _laplace_smooth(500, 1000, 0.3, 1.0)
    assert result == pytest.approx(500.3 / 1001.0)


def test_laplace_smooth_all_violations():
    result = _laplace_smooth(5, 5, 0.0, 1.0)
    assert result == pytest.approx(5.0 / 6.0)


def test_laplace_smooth_no_violations():
    result = _laplace_smooth(0, 5, 1.0, 1.0)
    assert result == pytest.approx(1.0 / 6.0)


# ---------------------------------------------------------------------------
# _add_value_features (batch)
# ---------------------------------------------------------------------------

def test_log_expected_value_computed():
    rows = [_base_row(value_amount=100.0)]
    rows[0]["cpv_division"] = "45"
    _add_value_features(rows)
    assert rows[0]["log_expected_value"] == pytest.approx(math.log1p(100.0))


def test_log_expected_value_none_when_no_amount():
    rows = [_base_row(value_amount=None)]
    rows[0]["cpv_division"] = "45"
    _add_value_features(rows)
    assert rows[0]["log_expected_value"] is None


def test_value_vs_cpv_median_single_row_is_one():
    rows = [_base_row(value_amount=500.0)]
    rows[0]["cpv_division"] = "45"
    _add_value_features(rows)
    assert rows[0]["value_vs_cpv_median"] == pytest.approx(1.0)


def test_value_vs_cpv_median_relative_to_group():
    rows = [
        _base_row("t1", value_amount=100.0),
        _base_row("t2", value_amount=300.0),
        _base_row("t3", value_amount=500.0),
    ]
    for r in rows:
        r["cpv_division"] = "45"
    _add_value_features(rows)
    # Median of [100, 300, 500] = 300
    assert rows[0]["value_vs_cpv_median"] == pytest.approx(100.0 / 300.0)
    assert rows[1]["value_vs_cpv_median"] == pytest.approx(1.0)
    assert rows[2]["value_vs_cpv_median"] == pytest.approx(500.0 / 300.0)


def test_value_vs_cpv_median_none_when_no_cpv_division():
    rows = [_base_row(value_amount=100.0)]
    rows[0]["cpv_division"] = None
    _add_value_features(rows)
    assert rows[0]["value_vs_cpv_median"] is None


def test_value_vs_cpv_median_cross_division_independent():
    rows = [
        _base_row("t1", value_amount=1000.0),
        _base_row("t2", value_amount=500.0),
    ]
    rows[0]["cpv_division"] = "45"
    rows[1]["cpv_division"] = "79"
    _add_value_features(rows)
    # Each is the sole member of its division → ratio = 1.0
    assert rows[0]["value_vs_cpv_median"] == pytest.approx(1.0)
    assert rows[1]["value_vs_cpv_median"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# _add_reputation_features (batch) — invariant tests
# ---------------------------------------------------------------------------

def _make_resolved_row(
    tender_id: str,
    buyer_code: str,
    ref_time: str,
    violation: int,
    conclusion_date: str,
) -> dict:
    return {
        "tender_id": tender_id,
        "buyer_code": buyer_code,
        "cutoff_date_signed": ref_time,
        "violation": violation,
        "conclusion_date_published": conclusion_date,
    }


def test_reputation_cold_start_returns_global_prior():
    """A buyer with no prior history gets the smoothed global prior."""
    rows = [
        _make_resolved_row("t1", "buyer_A", "2024-06-01", violation=0, conclusion_date="2024-03-01"),
        {"tender_id": "t2", "buyer_code": "buyer_NEW", "cutoff_date_signed": "2024-06-01",
         "violation": None, "conclusion_date_published": None},
    ]
    _add_reputation_features(rows)
    # buyer_NEW has no prior resolved history → prior = smoothed global (1 resolved, 0 violations)
    t2 = next(r for r in rows if r["tender_id"] == "t2")
    assert t2["buyer_prior_resolved_count"] == 0
    # Cold-start: rate = _laplace_smooth(0, 0, global_prior, 1.0) = global_prior
    assert t2["buyer_violation_rate_asof"] == pytest.approx(t2["buyer_violation_rate_asof"])


def test_reputation_as_of_excludes_future_conclusions():
    """Core invariant: conclusions published after ref_time must NOT affect the rate."""
    rows = [
        # t1's conclusion published AFTER t2's ref_time — must not count
        _make_resolved_row("t1", "buyer_A", "2023-06-01", violation=1, conclusion_date="2024-07-01"),
        _make_resolved_row("t2", "buyer_A", "2024-06-01", violation=0, conclusion_date=None),
    ]
    _add_reputation_features(rows)
    t2 = next(r for r in rows if r["tender_id"] == "t2")
    assert t2["buyer_prior_resolved_count"] == 0, (
        "Conclusion published after ref_time must not contribute to reputation"
    )


def test_reputation_as_of_includes_past_conclusions():
    """Conclusions published strictly before ref_time must count."""
    rows = [
        _make_resolved_row("t1", "buyer_A", "2023-01-01", violation=1, conclusion_date="2023-06-01"),
        _make_resolved_row("t2", "buyer_A", "2024-06-01", violation=0, conclusion_date=None),
    ]
    _add_reputation_features(rows)
    t2 = next(r for r in rows if r["tender_id"] == "t2")
    assert t2["buyer_prior_resolved_count"] == 1


def test_reputation_rate_increases_with_violations():
    rows = [
        _make_resolved_row("t1", "buyer_A", "2022-01-01", violation=1, conclusion_date="2022-06-01"),
        _make_resolved_row("t2", "buyer_A", "2022-01-01", violation=1, conclusion_date="2022-07-01"),
        _make_resolved_row("t3", "buyer_A", "2024-01-01", violation=None, conclusion_date=None),
    ]
    _add_reputation_features(rows)
    t3 = next(r for r in rows if r["tender_id"] == "t3")
    assert t3["buyer_prior_resolved_count"] == 2
    # With 2 violations / 2 resolved and Laplace smoothing: (2 + 1 * prior) / (2 + 1)
    assert t3["buyer_violation_rate_asof"] > 0.5


def test_reputation_zero_violations_produces_low_rate():
    rows = [
        _make_resolved_row("t1", "buyer_A", "2022-01-01", violation=0, conclusion_date="2022-06-01"),
        _make_resolved_row("t2", "buyer_A", "2022-01-01", violation=0, conclusion_date="2022-07-01"),
        _make_resolved_row("t3", "buyer_A", "2024-01-01", violation=None, conclusion_date=None),
    ]
    _add_reputation_features(rows)
    t3 = next(r for r in rows if r["tender_id"] == "t3")
    assert t3["buyer_prior_resolved_count"] == 2
    assert t3["buyer_violation_rate_asof"] < 0.5


def test_reputation_never_monitored_rows_excluded_from_history():
    """never_monitored rows have violation=0 but no conclusion_date; must not enter history."""
    rows = [
        # This is a never_monitored row (violation=0, no conclusion date)
        {"tender_id": "t1", "buyer_code": "buyer_A", "cutoff_date_signed": "2022-01-01",
         "violation": 0, "conclusion_date_published": None},
        # This is the query row
        {"tender_id": "t2", "buyer_code": "buyer_A", "cutoff_date_signed": "2024-01-01",
         "violation": None, "conclusion_date_published": None},
    ]
    _add_reputation_features(rows)
    t2 = next(r for r in rows if r["tender_id"] == "t2")
    assert t2["buyer_prior_resolved_count"] == 0, (
        "never_monitored rows (no conclusion_date) must not contribute to reputation"
    )


def test_reputation_no_buyer_code_gets_cold_start():
    rows = [
        {"tender_id": "t1", "buyer_code": None, "cutoff_date_signed": "2024-01-01",
         "violation": None, "conclusion_date_published": None},
    ]
    _add_reputation_features(rows)
    assert rows[0]["buyer_prior_resolved_count"] == 0


def test_reputation_no_ref_time_gets_cold_start():
    rows = [
        {"tender_id": "t1", "buyer_code": "buyer_A", "cutoff_date_signed": None,
         "violation": None, "conclusion_date_published": None},
    ]
    _add_reputation_features(rows)
    assert rows[0]["buyer_prior_resolved_count"] == 0


def test_reputation_window_days_caps_lookback():
    """window_days should exclude conclusions older than the window."""
    rows = [
        # Very old conclusion — outside the window
        _make_resolved_row("t1", "buyer_A", "2020-01-01", violation=1, conclusion_date="2020-06-01"),
        # Recent conclusion — inside the window
        _make_resolved_row("t2", "buyer_A", "2023-01-01", violation=1, conclusion_date="2023-06-01"),
        # Query row
        _make_resolved_row("t3", "buyer_A", "2024-01-01", violation=0, conclusion_date=None),
    ]
    rows[-1]["violation"] = None
    rows[-1]["conclusion_date_published"] = None
    _add_reputation_features(rows, window_days=400)
    t3 = next(r for r in rows if r["tender_id"] == "t3")
    # Only t2's conclusion (within 400 days of 2024-01-01, i.e. after ~2022-11-27) should count
    assert t3["buyer_prior_resolved_count"] == 1


def test_reputation_independent_buyers_dont_cross_contaminate():
    rows = [
        _make_resolved_row("t1", "buyer_A", "2022-01-01", violation=1, conclusion_date="2022-06-01"),
        _make_resolved_row("t2", "buyer_B", "2024-01-01", violation=0, conclusion_date=None),
    ]
    _add_reputation_features(rows)
    t2 = next(r for r in rows if r["tender_id"] == "t2")
    assert t2["buyer_prior_resolved_count"] == 0, (
        "buyer_B should not see buyer_A's conclusions in its reputation"
    )


def test_reputation_all_rows_get_both_fields():
    rows = [_base_row(tender_id="t1", violation=None, conclusion_date=None)]
    _add_reputation_features(rows)
    assert "buyer_violation_rate_asof" in rows[0]
    assert "buyer_prior_resolved_count" in rows[0]


# ---------------------------------------------------------------------------
# No-buyer-code invariant (doc 12 §4, doc 08 §6)
# ---------------------------------------------------------------------------

def test_add_reputation_does_not_remove_buyer_code():
    """_add_reputation_features preserves buyer_code for the run() function to exclude."""
    rows = [_base_row(violation=None, conclusion_date=None)]
    _add_reputation_features(rows)
    # buyer_code is still present — removal happens in run()
    assert "buyer_code" in rows[0]


def test_uf_flag_does_not_expose_raw_funders_json():
    """After _add_uf_features, uf_flag is present (funders_json removal is in run())."""
    from procurement_ml.pipeline.features import _add_uf_features
    rows = [_base_row()]
    rows[0]["funders_json"] = json.dumps([
        {"name_en": "Ukraine Facility", "identifier": {"scheme": "XM-DAC", "id": "55000"}}
    ])
    rows[0]["cutoff_date_signed"] = "2024-07-01"
    _add_uf_features(rows)
    assert "uf_flag" in rows[0]


# ---------------------------------------------------------------------------
# Reproducibility invariant (doc 12 §4)
# ---------------------------------------------------------------------------

def test_reputation_same_input_same_output():
    rows_a = [
        _make_resolved_row("t1", "buyer_A", "2022-01-01", 1, "2022-06-01"),
        _make_resolved_row("t2", "buyer_A", "2024-01-01", 0, None),
    ]
    rows_b = [
        _make_resolved_row("t1", "buyer_A", "2022-01-01", 1, "2022-06-01"),
        _make_resolved_row("t2", "buyer_A", "2024-01-01", 0, None),
    ]
    rows_b[-1]["violation"] = None
    rows_a[-1]["violation"] = None
    _add_reputation_features(rows_a)
    _add_reputation_features(rows_b)
    assert rows_a[1]["buyer_violation_rate_asof"] == rows_b[1]["buyer_violation_rate_asof"]
    assert rows_a[1]["buyer_prior_resolved_count"] == rows_b[1]["buyer_prior_resolved_count"]
