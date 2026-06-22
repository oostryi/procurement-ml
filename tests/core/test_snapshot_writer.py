import re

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


def test_all_five_schema_columns_present(tmp_path):
    """Output Parquet has exactly the 5 required envelope columns."""
    with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
        writer.append("id1", "2024-01-01T00:00:00", {"k": "v"}, "0.0")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    # Read via ParquetFile to avoid pyarrow inferring partition columns from the directory name.
    table = pq.ParquetFile(files[0]).read()
    assert set(table.schema.names) == {
        "entity_id", "date_modified", "fetched_at", "payload_json", "source_offset"
    }


def test_partition_path_format(tmp_path):
    """Parquet file is written to fetched_date=YYYY-MM-DD/part-0000.parquet."""
    with SnapshotWriter(tmp_path / "raw", "tenders") as writer:
        writer.append("id1", "2024-01-01T00:00:00", {}, "0.0")

    files = list((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 1
    assert re.search(r"fetched_date=\d{4}-\d{2}-\d{2}/part-\d{4}\.parquet$", files[0].as_posix())


def test_multiple_flushes_increment_part_number(tmp_path):
    """Each explicit flush creates a new part file with an incremented number."""
    writer = SnapshotWriter(tmp_path / "raw", "tenders")
    writer.append("id1", "2024-01-01T00:00:00", {}, "0.0")
    writer.flush()
    writer.append("id2", "2024-01-01T00:00:00", {}, "0.0")
    writer.flush()

    files = sorted((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 2
    assert files[0].name == "part-0000.parquet"
    assert files[1].name == "part-0001.parquet"


def test_batch_overflow_writes_multiple_parts(tmp_path):
    """When the buffer hits batch_size, flush is triggered automatically creating multiple parts."""
    with SnapshotWriter(tmp_path / "raw", "tenders", batch_size=2) as writer:
        writer.append("id1", "2024-01-01T00:00:00", {}, "0.0")
        writer.append("id2", "2024-01-01T00:00:00", {}, "0.0")  # triggers auto-flush
        writer.append("id3", "2024-01-01T00:00:00", {}, "0.0")  # goes to next part

    files = sorted((tmp_path / "raw").rglob("*.parquet"))
    assert len(files) == 2
    row_counts = [pq.read_table(f).num_rows for f in files]
    assert sorted(row_counts) == [1, 2]


def test_second_run_same_day_does_not_overwrite(tmp_path):
    """A new SnapshotWriter instance on the same day resumes from the next part number."""
    raw = tmp_path / "raw"
    with SnapshotWriter(raw, "tenders") as w1:
        w1.append("id1", "2024-01-01T00:00:00", {}, "0.0")
    with SnapshotWriter(raw, "tenders") as w2:
        w2.append("id2", "2024-01-01T00:00:00", {}, "0.0")

    files = sorted(raw.rglob("*.parquet"))
    assert len(files) == 2
    assert files[0].name == "part-0000.parquet"
    assert files[1].name == "part-0001.parquet"
    row_counts = [pq.read_table(f).num_rows for f in files]
    assert row_counts == [1, 1]
