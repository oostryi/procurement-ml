# 03 — Stage 1: Crawler Core (Shared Infrastructure)

**Current focus area.** This is the substrate both crawlers (`04`, `05`) build on. It is specified to implementation depth.

---

## 1. Phase Objective & Scope

Provide the shared, API-agnostic crawler machinery: an HTTP client with retry/backoff and throttling, a SQLite bookkeeping store, an append-only Parquet snapshot writer, and a generic two-stage **feed walker** (discovery cursor → detail fetch) that both APIs instantiate. Both Prozorro APIs share the `feed=changes` cursor idiom, but `02` found the offset *types differ* — tenders return an **opaque compound string** (`epoch.seq.ver.hash`), monitorings a **float**. The core therefore treats the cursor as an **opaque token** (stored/compared as text, passed back verbatim), which keeps the two crawlers thin specializations and lets this core do ~90% of the work.

**In scope:** transport, resumable cursor bookkeeping, durable raw storage, retry/backoff, the discovery/detail loop abstraction, idempotency guarantees.
**Out of scope:** API-specific endpoints, object-shape parsing, label/feature semantics. No analytical transformation — raw payloads are stored faithfully.

**Design stance (per spec & critique):** synchronous, plain-loop, simple retry/backoff. Concurrency is explicitly a *later* optimization, gated on profiling that proves throughput is the bottleneck — not a day-one feature.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `02` findings — confirmed cursor/limit mechanics (opaque-string offset for tenders, float for monitorings), observed rate behaviour (no throttling seen; `0.2 s` min-interval confirmed safe), and confirmed feed item shape (`{id, dateModified}` only — no `status` in either feed). **Inputs:** API base host, endpoint path, and a per-record `parse_detail` callback supplied by the calling crawler.

---

## 3. Architectural & Technical Design

### 3.1 SQLite bookkeeping schema (state only — never analytical data)

```sql
-- one row per crawler stream (e.g. 'tenders', 'monitorings')
CREATE TABLE crawl_state (
    stream        TEXT PRIMARY KEY,
    last_offset   TEXT,            -- last committed feed cursor; opaque token (compound string for tenders, float-as-text for monitorings) — see 02 findings
    updated_at    TEXT
);

-- one row per discovered entity; the resumable work queue
CREATE TABLE entity (
    stream        TEXT NOT NULL,
    entity_id     TEXT NOT NULL,
    date_modified TEXT NOT NULL,   -- latest dateModified seen in the feed
    fetch_status  TEXT NOT NULL,   -- 'discovered' | 'fetched' | 'failed'
    fetched_at    TEXT,
    attempts      INTEGER DEFAULT 0,
    PRIMARY KEY (stream, entity_id)
);
CREATE INDEX idx_entity_status ON entity(stream, fetch_status);
```

The feed reliably surfaces a record again whenever it changes (its `dateModified` advances), so the discovery step performs an **upsert**: if an `entity_id` reappears with a newer `date_modified`, set `fetch_status='discovered'` again to force a re-fetch. This is how the crawler stays current without re-walking everything.

### 3.2 HTTP client

Thin wrapper over `requests.Session` (keep-alive, default headers). Responsibilities: timeouts (connect + read), retry with exponential backoff + jitter on `429`/`5xx`/connection errors, honour `Retry-After` if present, and a global minimum inter-request interval (token-bucket or simple sleep) seeded from `02`'s observed-rate finding (`02` saw no throttling and no `Retry-After`; `min_interval=0.2 s` confirmed safe — raise only after profiling). Conservative defaults:

```python
class ApiClient:
    def __init__(self, base, min_interval=0.2, max_retries=6, timeout=(5, 30)): ...
    def get_json(self, path, params=None) -> dict:
        # throttle -> request -> on 429/5xx: sleep backoff(attempt)+jitter, retry
        # on success: return parsed JSON; on exhausted retries: raise FetchError
```

Backoff: `min(cap, base * 2**attempt) + uniform(0, jitter)`. The client is the *only* place that talks to the network, so all resilience policy lives in one auditable spot.

### 3.3 Append-only Parquet snapshot writer

Raw detail payloads are written as append-only partitions — never overwritten — preserving fetch history for point-in-time reconstruction in `06`.

```
data/raw/{stream}/fetched_date=YYYY-MM-DD/part-{batch}.parquet
```

Each row stores the **whole raw object** plus minimal envelope columns, so nothing the API returned is lost to early parsing decisions:

| column | type | meaning |
|---|---|---|
| `entity_id` | str | API object id |
| `date_modified` | str (ISO8601) | object's `dateModified` at fetch time |
| `fetched_at` | str (ISO8601) | when this snapshot row was written |
| `payload_json` | str | the full raw JSON object, verbatim |
| `source_offset` | str | feed offset the discovery came from (opaque token; stored as string even for monitorings' float, per `02`) |

Writing the raw payload as a JSON string (rather than exploding into typed columns) is deliberate: schemas differ by procedure type and evolve, so we defer all structural parsing to `06`, where it can be done with full population context. Batches are written in sorted `entity_id` order for reproducibility.

### 3.4 The generic feed walker (two-stage discovery → detail)

```python
def crawl(client, store, stream, feed_path, parse_detail):
    offset = store.get_offset(stream)            # resume point
    while True:
        page = client.get_json(feed_path,
                               {"feed": "changes", "offset": offset, "limit": 100})
        for item in page["data"]:
            store.upsert_entity(stream, item["id"], item["dateModified"])  # discovery
        nxt = page.get("next_page", {}).get("offset")   # opaque token, passed back verbatim
        if not page["data"]:                              # 02: at feed end `data` is [] but `next_page` STILL echoes back — terminate on empty data, NOT on a null cursor
            break
        # detail-fetch the batch we just discovered, then commit offset
        for eid in store.pending(stream):
            try:
                obj = client.get_json(f"{feed_path}/{eid}")["data"]
                writer.append(stream, parse_detail(obj))   # parse_detail = identity-ish envelope
                store.mark_fetched(stream, eid)
            except FetchError:
                store.mark_failed(stream, eid)              # retried on next run
        store.commit_offset(stream, nxt)                    # commit ONLY after durable writes
        offset = nxt
```

**Critical ordering for idempotency:** the feed `offset` is committed to SQLite **only after** the discovered batch's details are durably written to Parquet. If the process dies mid-batch, the next run re-walks from the last committed offset and re-discovers the in-flight items (upsert is idempotent); at worst one batch is reprocessed, never skipped.

---

## 4. Downstream Readiness (Data Contract Output)

Hands the two crawlers (`04`, `05`) a ready substrate: `ApiClient`, `BookkeepingStore` (the SQLite layer), `SnapshotWriter`, and `crawl(...)`. Hands `06` the **raw snapshot contract**: append-only Parquet partitions with the envelope schema in §3.3, one verbatim `payload_json` per fetched object, full history preserved. SQLite is guaranteed to contain *no* analytical data — only crawl state.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Process killed mid-crawl.** Offset-after-durable-write ordering (§3.4) guarantees resume without gaps; at most one batch reprocessed.
- **Throttling (429/503) under load.** Backoff + `Retry-After` + global min-interval; default conservative, raised only after `02`/profiling shows headroom.
- **Object reappears with newer `dateModified`.** Upsert resets `fetch_status='discovered'`; the change is re-fetched and a *new* append-only snapshot row records the updated state — exactly the history `06` needs.
- **Malformed / partial (redacted) payload.** Store verbatim anyway with a `fetch_status='fetched'`; do not fail the crawl on content. `06` decides how to interpret partial records (per `02`'s redaction finding).
- **Disk growth from append-only snapshots.** Accepted trade-off for point-in-time capability; Parquet compression + dated partitions keep it manageable, and old partitions can be cold-archived without affecting bookkeeping.
- **SQLite write contention.** Single-writer synchronous design avoids it by construction; if concurrency is ever added, switch bookkeeping to WAL mode — but that is out of MVP scope.

---

## 6. Verification & Definition of Done

This is the foundation every crawler stands on, so its invariants are tested most heavily. See `12_testing_and_verification.md` for the taxonomy; the **idempotency invariant** below is the one v1 lacked and the one that must never regress.

**Assertions (Definition of Done):**
- **Idempotency ordering (the critical invariant):** the feed `offset` is committed to SQLite *only after* the batch's Parquet is durably flushed. Asserted directly — a spy records the order and proves `flush` precedes `commit_offset` (`tests/core/test_feed_walker.py`).
- **Resume after crash:** restarting from the last committed offset re-walks at most one batch and skips nothing; an entity that failed its detail fetch reappears in `pending()` and is retried next run.
- **Upsert versioning:** a newer `dateModified` resets `fetch_status='discovered'` (re-fetch); an older one does not requeue.
- **Raw snapshot contract:** output is exactly the 5-column envelope schema (`entity_id, date_modified, fetched_at, payload_json, source_offset`), rows sorted by `entity_id`, written to `fetched_date=YYYY-MM-DD/part-NNNN.parquet`; multiple flushes increment the part number; batch overflow writes multiple parts.
- **Offset is opaque TEXT:** both the tender compound string (`epoch.seq.ver.hash`) and the monitoring float round-trip through SQLite uncorrupted.
- **Malformed/partial payload** is stored verbatim with `fetch_status='fetched'`; the crawl is never failed on content.
- **Reproducibility:** re-running the same `FakeApi` feed produces identical (sorted, deduped) Parquet output.

**Test layers:** unit (`tests/core/`) + integration/resume (`tests/integration/`, planned) + the idempotency invariant.

**Done when:** milestone **M1** in doc `12` §5 — unit + contract + integration + idempotency all green.
