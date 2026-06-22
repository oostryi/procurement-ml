import json
from datetime import datetime, timezone
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from procurement_ml.config import TenderCrawlerConfig
from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.crawlers import tenders

# A real tender next_page.offset is a compound opaque string (epoch.seq.version.hash),
# NOT a float — see docs/findings.md §1. It must survive storage as TEXT, uncorrupted.
COMPOUND_OFFSET = "1731424800.068.1.247400fde6aaa19c38dc8bcac1085a34"


@pytest.fixture
def config(tmp_path):
    return TenderCrawlerConfig(
        base_url="https://example.com",
        db_path=tmp_path / "tenders.db",
        raw_dir=tmp_path / "raw" / "tenders",
        start_offset="1672531200.0",
    )


def _feed_responses(detail: dict, next_offset: str = COMPOUND_OFFSET):
    """Single feed page advertising one entity, its detail, then end-of-feed."""
    return [
        {"data": [{"id": detail["id"], "dateModified": detail["dateModified"]}],
         "next_page": {"offset": next_offset}},
        {"data": detail},
        {"data": []},
    ]


def test_run_uses_start_offset_on_first_run(config):
    """On first run, the configured start_offset is sent as the feed offset."""
    seen_params = []

    def fake_get(path, params=None):
        seen_params.append((path, params))
        return {"data": []}

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = fake_get
        tenders.run(config)

    assert seen_params[0][1]["offset"] == "1672531200.0"


def test_run_resumes_from_committed_offset(config):
    """On a resumed run, the committed offset takes precedence over start_offset."""
    store = BookkeepingStore(config.db_path)
    store.commit_offset("tenders", "epoch.99.0.xyz")
    store.close()

    seen_params = []

    def fake_get(path, params=None):
        seen_params.append((path, params))
        return {"data": []}

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = fake_get
        tenders.run(config)

    assert seen_params[0][1]["offset"] == "epoch.99.0.xyz"


def test_run_persists_real_tender_payload_verbatim(config, tender_active):
    """A real production tender payload round-trips into Parquet with the raw schema intact."""
    responses = _feed_responses(tender_active)

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        tenders.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    assert len(files) == 1
    # Read via ParquetFile to avoid pyarrow inferring the fetched_date partition column.
    table = pq.ParquetFile(files[0]).read()

    # Raw snapshot schema (5 columns) is exactly as specified.
    assert table.schema.names == [
        "entity_id", "date_modified", "fetched_at", "payload_json", "source_offset",
    ]
    assert table.num_rows == 1
    assert table.column("entity_id").to_pylist() == [tender_active["id"]]

    # payload_json is the verbatim payload — re-parses to the real Prozorro shape.
    payload = json.loads(table.column("payload_json").to_pylist()[0])
    assert payload["id"] == tender_active["id"]
    # CPV lives only at item level; there is no tender-level classification (findings.md §5).
    assert "classification" not in payload
    assert payload["items"][0]["classification"]["id"]


def test_run_stores_compound_offset_as_text(config, tender_active):
    """The compound-string cursor is committed to SQLite uncorrupted (TEXT, not float)."""
    responses = _feed_responses(tender_active, next_offset=COMPOUND_OFFSET)

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        tenders.run(config)

    store = BookkeepingStore(config.db_path)
    try:
        assert store.get_offset("tenders") == COMPOUND_OFFSET
    finally:
        store.close()


def test_start_offset_is_epoch_for_2023_01_01():
    """The default start_offset bounds the crawl to 2023-onward tenders."""
    cfg = TenderCrawlerConfig()
    dt = datetime.fromtimestamp(float(cfg.start_offset), tz=timezone.utc)
    assert dt.year == 2023 and dt.month == 1 and dt.day == 1


def test_run_post_signing_modification_appends_new_snapshot_row(config, tender_active):
    """A later dateModified on a re-feed produces a new snapshot row, not an overwrite.

    Stage 6 needs the full history of each tender to detect post-signing mutations.
    """
    v1 = {**tender_active, "dateModified": "2024-01-01T00:00:00"}
    v2 = {**tender_active, "dateModified": "2024-06-01T00:00:00"}

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = _feed_responses(v1)
        tenders.run(config)

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = _feed_responses(v2)
        tenders.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    total_rows = sum(pq.ParquetFile(f).read().num_rows for f in files)
    assert total_rows == 2
