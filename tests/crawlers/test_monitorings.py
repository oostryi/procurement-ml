import json
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from procurement_ml.config import MonitoringCrawlerConfig
from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.crawlers import monitorings

# A monitorings next_page.offset is a plain float (docs/findings.md §1); stored as TEXT anyway.
FLOAT_OFFSET = "1601644014.878377"


@pytest.fixture
def config(tmp_path):
    return MonitoringCrawlerConfig(
        base_url="https://example.com",
        db_path=tmp_path / "monitorings.db",
        raw_dir=tmp_path / "raw" / "monitorings",
    )


def _feed_responses(detail: dict, next_offset: str = FLOAT_OFFSET):
    return [
        {"data": [{"id": detail["id"], "dateModified": detail["dateModified"]}],
         "next_page": {"offset": next_offset}},
        {"data": detail},
        {"data": []},
    ]


def test_run_targets_monitorings_feed_path(config):
    """The crawler walks the audit /monitorings feed with the changes cursor idiom."""
    seen = []

    def fake_get(path, params=None):
        seen.append((path, params))
        return {"data": []}

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = fake_get
        monitorings.run(config)

    path, params = seen[0]
    assert path == "/api/2.5/monitorings"
    assert params["feed"] == "changes"


def test_run_persists_real_monitoring_payload(config, monitoring_addressed):
    """A real 'addressed' monitoring payload round-trips into Parquet with the conclusion intact."""
    responses = _feed_responses(monitoring_addressed)

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        monitorings.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    assert len(files) == 1
    # Read via ParquetFile to avoid pyarrow inferring the fetched_date partition column.
    table = pq.ParquetFile(files[0]).read()
    assert table.schema.names == [
        "entity_id", "date_modified", "fetched_at", "payload_json", "source_offset",
    ]
    assert table.column("entity_id").to_pylist() == [monitoring_addressed["id"]]

    payload = json.loads(table.column("payload_json").to_pylist()[0])
    # All label-bearing fields survive verbatim (Stage 7 requires every one of these).
    assert payload["status"] == "addressed"
    assert payload["conclusion"]["violationOccurred"] is True
    assert payload["conclusion"]["violationType"] == ["corruptionDescription"]
    assert payload["conclusion"]["datePublished"]
    assert payload["tender_id"] == monitoring_addressed["tender_id"]


def test_run_stores_float_offset_as_text(config, monitoring_declined):
    """The float cursor is stored as TEXT (the bookkeeping column is TEXT for both streams)."""
    responses = _feed_responses(monitoring_declined, next_offset=FLOAT_OFFSET)

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        monitorings.run(config)

    store = BookkeepingStore(config.db_path)
    try:
        assert store.get_offset("monitorings") == FLOAT_OFFSET
    finally:
        store.close()


def test_run_persists_declined_monitoring_payload(config, monitoring_declined):
    """A real 'declined' (negative-label) monitoring round-trips with all label fields intact."""
    responses = _feed_responses(monitoring_declined)

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        monitorings.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    assert len(files) == 1
    table = pq.ParquetFile(files[0]).read()
    assert table.column("entity_id").to_pylist() == [monitoring_declined["id"]]

    payload = json.loads(table.column("payload_json").to_pylist()[0])
    assert payload["status"] == "declined"
    assert payload["conclusion"]["violationOccurred"] is False
    assert "violationType" not in payload["conclusion"]
    assert payload["conclusion"]["datePublished"]
    assert payload["tender_id"] == monitoring_declined["tender_id"]


def test_run_no_prefiltering_on_status(config):
    """status is detail-only; active/draft monitorings are stored, not pre-filtered at discovery."""
    active_monitoring = {
        "id": "active-mon-1",
        "dateModified": "2024-03-01T00:00:00",
        "status": "active",
        "tender_id": "some-tender-id",
        "conclusion": {},
    }
    responses = _feed_responses(active_monitoring)

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        monitorings.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    assert len(files) == 1
    table = pq.ParquetFile(files[0]).read()
    assert table.num_rows == 1
    payload = json.loads(table.column("payload_json").to_pylist()[0])
    assert payload["status"] == "active"


def test_run_status_trajectory_appends_new_snapshot_row(config, monitoring_addressed):
    """Re-crawling a monitoring with a newer dateModified appends a row — status history preserved."""
    v1 = {**monitoring_addressed, "dateModified": "2024-01-01T00:00:00", "status": "active"}
    v2 = {**monitoring_addressed, "dateModified": "2024-06-01T00:00:00", "status": "addressed"}

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = _feed_responses(v1)
        monitorings.run(config)

    with patch("procurement_ml.crawlers.monitorings.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = _feed_responses(v2)
        monitorings.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    total_rows = sum(pq.ParquetFile(f).read().num_rows for f in files)
    assert total_rows == 2
