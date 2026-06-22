from pathlib import Path

import pytest

from procurement_ml.core.bookkeeping import BookkeepingStore


@pytest.fixture
def store(tmp_path):
    s = BookkeepingStore(tmp_path / "test.db")
    yield s
    s.close()


def test_offset_none_on_fresh_store(store):
    assert store.get_offset("tenders") is None


def test_commit_and_get_offset(store):
    store.commit_offset("tenders", "1234.5")
    assert store.get_offset("tenders") == "1234.5"


def test_upsert_entity_and_pending(store):
    store.upsert_entity("tenders", "abc", "2024-01-01T00:00:00")
    assert "abc" in store.pending("tenders")


def test_mark_fetched_removes_from_pending(store):
    store.upsert_entity("tenders", "abc", "2024-01-01T00:00:00")
    store.mark_fetched("tenders", "abc")
    assert "abc" not in store.pending("tenders")


def test_upsert_newer_date_requeues(store):
    store.upsert_entity("tenders", "abc", "2024-01-01T00:00:00")
    store.mark_fetched("tenders", "abc")
    store.upsert_entity("tenders", "abc", "2024-06-01T00:00:00")
    assert "abc" in store.pending("tenders")


def test_older_date_does_not_requeue(store):
    store.upsert_entity("tenders", "abc", "2024-06-01T00:00:00")
    store.mark_fetched("tenders", "abc")
    store.upsert_entity("tenders", "abc", "2024-01-01T00:00:00")
    assert "abc" not in store.pending("tenders")


def test_mark_failed_included_in_pending(store):
    store.upsert_entity("tenders", "abc", "2024-01-01T00:00:00")
    store.mark_failed("tenders", "abc")
    assert "abc" in store.pending("tenders")


def test_state_persists_across_reopen(tmp_path):
    """Offset and entity state survive a close/reopen — resume after a process restart."""
    path = tmp_path / "bk.db"
    s = BookkeepingStore(path)
    s.commit_offset("tenders", "epoch.7.0.abc")
    s.upsert_entity("tenders", "e1", "2024-01-01T00:00:00")
    s.close()

    s2 = BookkeepingStore(path)
    try:
        assert s2.get_offset("tenders") == "epoch.7.0.abc"
        assert "e1" in s2.pending("tenders")
    finally:
        s2.close()


def test_streams_are_isolated(store):
    """Offsets and entities are partitioned by stream — tenders and monitorings never collide."""
    store.commit_offset("tenders", "t.1")
    store.commit_offset("monitorings", "9.9")
    store.upsert_entity("tenders", "e1", "2024-01-01T00:00:00")

    assert store.get_offset("tenders") == "t.1"
    assert store.get_offset("monitorings") == "9.9"
    assert store.pending("monitorings") == []


def test_attempts_counter_increments_on_each_try(store):
    """Each fetch attempt (failed or fetched) bumps the attempts counter."""
    store.upsert_entity("tenders", "e1", "2024-01-01T00:00:00")
    store.mark_failed("tenders", "e1")
    store.mark_fetched("tenders", "e1")

    attempts = store._conn.execute(
        "SELECT attempts FROM entity WHERE stream='tenders' AND entity_id='e1'"
    ).fetchone()[0]
    assert attempts == 2


def test_compound_offset_round_trips_as_text(store):
    """Tender compound string (epoch.seq.ver.hash) survives SQLite storage unchanged."""
    tender_offset = "1704067200.1.1.abc123def456"
    store.commit_offset("tenders", tender_offset)
    assert store.get_offset("tenders") == tender_offset


def test_float_offset_stored_as_text_not_coerced(store):
    """Monitoring float offset survives as exact text — SQLite must not coerce to REAL."""
    monitoring_offset = "1704067200.123456789"
    store.commit_offset("monitorings", monitoring_offset)
    assert store.get_offset("monitorings") == monitoring_offset
