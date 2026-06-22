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
