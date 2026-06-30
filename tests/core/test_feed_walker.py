import json
from unittest.mock import patch

import pyarrow.parquet as pq
import pytest

from procurement_ml.core.bookkeeping import BookkeepingStore
from procurement_ml.core.feed_walker import crawl
from procurement_ml.core.http_client import ApiClient, FetchError
from procurement_ml.core.snapshot_writer import SnapshotWriter


@pytest.fixture
def store(tmp_path):
    s = BookkeepingStore(tmp_path / "test.db")
    yield s
    s.close()


def _client():
    return ApiClient("https://example.com")


def test_crawl_happy_path(tmp_path, store):
    """Single page with one entity: Parquet written, offset committed."""
    responses = [
        {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
         "next_page": {"offset": "epoch.1.0.abc"}},
        {"data": {"id": "id1", "dateModified": "2024-01-01T00:00:00", "status": "active"}},
        {"data": []},
    ]
    client = _client()
    with patch.object(client, "get_json", side_effect=responses):
        with SnapshotWriter(tmp_path / "raw", "tenders", batch_size=500) as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1
    table = pq.read_table(files[0])
    assert table.num_rows == 1
    assert table.column("entity_id").to_pylist() == ["id1"]
    assert store.get_offset("tenders") == "epoch.1.0.abc"


def test_crawl_end_of_feed_no_commit(tmp_path, store):
    """Feed returns empty data immediately; no offset committed."""
    client = _client()
    with patch.object(client, "get_json", return_value={"data": []}):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert store.get_offset("tenders") is None


def test_crawl_resumes_from_committed_offset(tmp_path, store):
    """On second run, crawl starts from the last committed offset."""
    store.commit_offset("tenders", "epoch.5.0.xyz")
    seen_params = []

    def capture(path, params=None):
        seen_params.append(params)
        return {"data": []}

    client = _client()
    with patch.object(client, "get_json", side_effect=capture):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert seen_params[0]["offset"] == "epoch.5.0.xyz"


def test_crawl_failed_entity_retried_next_run(tmp_path, store):
    """An entity that failed on one run appears in pending() and gets a second attempt."""
    run1_responses = [
        {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
         "next_page": {"offset": "epoch.1.0.abc"}},
        FetchError("network error"),  # detail fetch fails
        {"data": []},
    ]
    client = _client()
    with patch.object(client, "get_json", side_effect=run1_responses):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert "id1" in store.pending("tenders")

    run2_responses = [
        {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
         "next_page": {"offset": "epoch.1.0.abc"}},
        {"data": {"id": "id1", "dateModified": "2024-01-01T00:00:00"}},
        {"data": []},
    ]
    with patch.object(client, "get_json", side_effect=run2_responses):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert "id1" not in store.pending("tenders")
    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) >= 1


def test_crawl_newer_date_modified_refetches(tmp_path, store):
    """An entity that was fetched re-enters pending when feed shows a newer dateModified."""
    store.upsert_entity("tenders", "id1", "2024-01-01T00:00:00")
    store.mark_fetched("tenders", "id1")

    responses = [
        {"data": [{"id": "id1", "dateModified": "2024-06-01T00:00:00"}],
         "next_page": {"offset": "epoch.2.0.def"}},
        {"data": {"id": "id1", "dateModified": "2024-06-01T00:00:00"}},
        {"data": []},
    ]
    client = _client()
    with patch.object(client, "get_json", side_effect=responses):
        with SnapshotWriter(tmp_path / "raw", "tenders", batch_size=500) as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1
    assert store.get_offset("tenders") == "epoch.2.0.def"


def test_crawl_parquet_flushed_before_offset_commit(tmp_path, store):
    """Parquet is flushed before the SQLite offset commit (idempotency invariant)."""
    flush_order = []
    responses = [
        {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
         "next_page": {"offset": "epoch.1.0.abc"}},
        {"data": {"id": "id1", "dateModified": "2024-01-01T00:00:00"}},
        {"data": []},
    ]
    client = _client()

    real_writer = SnapshotWriter(tmp_path / "raw", "tenders", batch_size=500)

    original_flush = real_writer.flush
    original_commit = store.commit_offset

    def spy_flush():
        flush_order.append("flush")
        original_flush()

    def spy_commit(stream, offset):
        flush_order.append("commit")
        original_commit(stream, offset)

    real_writer.flush = spy_flush
    store.commit_offset = spy_commit

    with patch.object(client, "get_json", side_effect=responses):
        with real_writer as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert flush_order.index("flush") < flush_order.index("commit")


def test_crawl_terminates_on_empty_data_even_with_next_page_offset(tmp_path, store):
    """Stage 0 finding: at feed end data=[] but next_page still echoes back.
    Termination must be triggered by empty data, not by a missing cursor."""
    response = {"data": [], "next_page": {"offset": "epoch.99.0.xyz"}}
    client = _client()
    with patch.object(client, "get_json", return_value=response):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert store.get_offset("tenders") is None


def test_crawl_malformed_payload_stored_verbatim_does_not_fail_crawl(tmp_path, store):
    """A partial/redacted payload is stored verbatim; the crawl is never failed on content."""
    responses = [
        {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
         "next_page": {"offset": "epoch.1.0.abc"}},
        {"data": {"id": "id1"}},  # no dateModified or other expected fields
        {"data": []},
    ]
    client = _client()
    with patch.object(client, "get_json", side_effect=responses):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert "id1" not in store.pending("tenders")
    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1
    table = pq.read_table(files[0])
    assert table.num_rows == 1
    payload = json.loads(table.column("payload_json").to_pylist()[0])
    assert payload == {"id": "id1"}


def test_descending_param_sent_on_every_request(tmp_path, store):
    """descending=True adds descending=1 to every feed request, including resumed pages."""
    seen_params = []

    def capture(path, params=None):
        seen_params.append(dict(params or {}))
        if len(seen_params) == 1:
            return {
                "data": [{"id": "id1", "dateModified": "2025-01-01T00:00:00"}],
                "next_page": {"offset": "epoch.1.0.abc"},
            }
        if len(seen_params) == 2:
            return {"data": {"id": "id1", "dateModified": "2025-01-01T00:00:00"}}
        return {"data": []}

    client = _client()
    with patch.object(client, "get_json", side_effect=capture):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders", descending=True)

    for p in seen_params:
        if "feed" in p:  # feed requests only (not detail requests)
            assert p.get("descending") == "1"


def test_ascending_default_omits_descending_param(tmp_path, store):
    """Default crawl (ascending) must not send descending in params."""
    seen_params = []

    def capture(path, params=None):
        seen_params.append(dict(params or {}))
        return {"data": []}

    client = _client()
    with patch.object(client, "get_json", side_effect=capture):
        with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
            crawl(client, store, writer, "tenders", "/api/2.5/tenders")

    assert all("descending" not in p for p in seen_params)


def test_crawl_reproducible_entity_ids_and_payloads(tmp_path):
    """Same FakeApi feed run twice produces identical entity_id and payload_json columns."""
    def make_responses():
        return [
            {"data": [{"id": "id1", "dateModified": "2024-01-01T00:00:00"}],
             "next_page": {"offset": "epoch.1.0.abc"}},
            {"data": {"id": "id1", "dateModified": "2024-01-01T00:00:00", "val": "x"}},
            {"data": []},
        ]

    all_ids = []
    all_payloads = []
    for run in range(2):
        run_dir = tmp_path / f"run{run}"
        s = BookkeepingStore(run_dir / "bk.db")
        client = _client()
        with patch.object(client, "get_json", side_effect=make_responses()):
            with SnapshotWriter(run_dir / "raw", "tenders") as writer:
                crawl(client, store=s, writer=writer, stream="tenders",
                      feed_path="/api/2.5/tenders")
        s.close()
        files = list((run_dir / "raw").rglob("*.parquet"))
        table = pq.read_table(files[0])
        all_ids.append(table.column("entity_id").to_pylist())
        all_payloads.append(table.column("payload_json").to_pylist())

    assert all_ids[0] == all_ids[1]
    assert all_payloads[0] == all_payloads[1]
