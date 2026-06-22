import pyarrow.parquet as pq
import pytest

from procurement_ml.core.snapshot_writer import SnapshotWriter


def test_flush_writes_parquet(tmp_path):
    writer = SnapshotWriter(tmp_path / "raw", "tenders")
    writer.append("id1", "2024-01-01T00:00:00", {"field": "value"}, "1704067200.0")
    writer.flush()

    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1
    table = pq.read_table(files[0])
    assert table.num_rows == 1
    assert table.schema.get_field_index("payload_json") >= 0


def test_context_manager_flushes(tmp_path):
    with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
        writer.append("id1", "2024-01-01T00:00:00", {}, "0.0")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1


def test_rows_sorted_by_entity_id(tmp_path):
    with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
        writer.append("zzz", "2024-01-01T00:00:00", {}, "0.0")
        writer.append("aaa", "2024-01-01T00:00:00", {}, "0.0")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    table = pq.read_table(files[0])
    ids = table.column("entity_id").to_pylist()
    assert ids == sorted(ids)
