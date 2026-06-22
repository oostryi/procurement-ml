from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from procurement_ml.config import TenderCrawlerConfig
from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.crawlers import tenders


@pytest.fixture
def config(tmp_path):
    return TenderCrawlerConfig(
        base_url="https://example.com",
        db_path=tmp_path / "tenders.db",
        raw_dir=tmp_path / "raw" / "tenders",
        start_offset="1672531200.0",
    )


def _responses(items, next_offset="epoch.1.0.abc"):
    return [
        {"data": [{"id": i["id"], "dateModified": i["dateModified"]} for i in items],
         "next_page": {"offset": next_offset}},
        *[{"data": i} for i in items],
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

    first_params = seen_params[0][1]
    assert first_params["offset"] == "1672531200.0"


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

    first_params = seen_params[0][1]
    assert first_params["offset"] == "epoch.99.0.xyz"


def test_run_writes_parquet(tmp_path, config):
    """Fetched tenders are persisted as Parquet snapshots."""
    tender = {"id": "t1", "dateModified": "2024-01-15T10:00:00", "status": "active"}
    responses = _responses([tender])

    with patch("procurement_ml.crawlers.tenders.ApiClient") as MockClient:
        MockClient.return_value.get_json.side_effect = responses
        tenders.run(config)

    files = list(config.raw_dir.rglob("*.parquet"))
    assert len(files) == 1
    table = pq.read_table(files[0])
    assert table.num_rows == 1
    assert table.column("entity_id").to_pylist() == ["t1"]
