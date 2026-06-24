import json
from datetime import date, datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

SCHEMA = pa.schema([
    pa.field("entity_id", pa.string()),
    pa.field("date_modified", pa.string()),
    pa.field("fetched_at", pa.string()),
    pa.field("payload_json", pa.string()),
    pa.field("source_offset", pa.string()),  # string: tenders use compound offsets (epoch.seq.version.hash)
])


class SnapshotWriter:
    """Writes raw API payloads as append-only Parquet partitions.

    Partition path: {raw_dir}/fetched_date=YYYY-MM-DD/part-NNNN.parquet
    Never overwrites; history is required for point-in-time reconstruction.
    """

    def __init__(self, raw_dir: Path, stream: str, batch_size: int = 1000):
        self.raw_dir = raw_dir
        self.stream = stream
        self.batch_size = batch_size
        self._buffer: list[dict] = []
        self._today = date.today().isoformat()
        today_dir = raw_dir / f"fetched_date={self._today}"
        self._part = len(list(today_dir.glob("part-*.parquet"))) if today_dir.exists() else 0

    def append(
        self,
        entity_id: str,
        date_modified: str,
        payload: dict,
        source_offset: str,
    ) -> None:
        self._buffer.append({
            "entity_id": entity_id,
            "date_modified": date_modified,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "payload_json": json.dumps(payload, ensure_ascii=False, sort_keys=True),
            "source_offset": source_offset,
        })
        if len(self._buffer) >= self.batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        self._buffer.sort(key=lambda r: r["entity_id"])
        out_dir = self.raw_dir / f"fetched_date={self._today}"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"part-{self._part:04d}.parquet"
        pq.write_table(pa.Table.from_pylist(self._buffer, schema=SCHEMA), path)
        self._buffer = []
        self._part += 1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.flush()
