import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_DDL = """
CREATE TABLE IF NOT EXISTS crawl_state (
    stream      TEXT PRIMARY KEY,
    last_offset TEXT,   -- TEXT not REAL: tenders use compound string offsets (epoch.seq.version.hash)
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS entity (
    stream        TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    date_modified TEXT NOT NULL,
    fetch_status  TEXT NOT NULL,
    fetched_at    TEXT,
    attempts      INTEGER DEFAULT 0,
    PRIMARY KEY (stream, entity_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_status ON entity(stream, fetch_status);
"""


class BookkeepingStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path)
        self._conn.executescript(_DDL)

    def get_offset(self, stream: str) -> str | None:
        row = self._conn.execute(
            "SELECT last_offset FROM crawl_state WHERE stream=?", (stream,)
        ).fetchone()
        return row[0] if row else None

    def commit_offset(self, stream: str, offset: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO crawl_state(stream, last_offset, updated_at) VALUES(?,?,?)",
            (stream, offset, _now()),
        )
        self._conn.commit()

    def upsert_entity(self, stream: str, entity_id: str, date_modified: str) -> None:
        self._conn.execute(
            """INSERT INTO entity(stream, entity_id, date_modified, fetch_status)
               VALUES(?,?,?,'discovered')
               ON CONFLICT(stream, entity_id) DO UPDATE SET
                 date_modified=excluded.date_modified,
                 fetch_status='discovered'
               WHERE excluded.date_modified > entity.date_modified""",
            (stream, entity_id, date_modified),
        )

    def pending(self, stream: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT entity_id FROM entity WHERE stream=? AND fetch_status IN ('discovered', 'failed')",
            (stream,),
        ).fetchall()
        return [r[0] for r in rows]

    def mark_fetched(self, stream: str, entity_id: str) -> None:
        self._conn.execute(
            "UPDATE entity SET fetch_status='fetched', fetched_at=?, attempts=attempts+1 "
            "WHERE stream=? AND entity_id=?",
            (_now(), stream, entity_id),
        )

    def mark_failed(self, stream: str, entity_id: str) -> None:
        self._conn.execute(
            "UPDATE entity SET fetch_status='failed', attempts=attempts+1 "
            "WHERE stream=? AND entity_id=?",
            (stream, entity_id),
        )

    def close(self) -> None:
        self._conn.commit()
        self._conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
