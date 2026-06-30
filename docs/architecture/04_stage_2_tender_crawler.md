# 04 — Stage 2: Tender Crawler (Tenders / OCDS API)

**Current focus area.** A thin specialization of the crawler core (`03`) for the Tenders/OCDS API.

---

## 1. Phase Objective & Scope

Retrieve all procurement (tender) records from 2023 onward via the Tenders/OCDS API, using the two-stage discovery→detail pattern, and persist verbatim raw snapshots for downstream reconstruction.

**In scope:** instantiating the feed walker against `/api/2.5/tenders`, bounding the crawl to 2023-onward, capturing the fields `06` will need for point-in-time reconstruction (especially `dateModified` and `contracts[].dateSigned`), and recording raw OCDS payloads.
**Out of scope:** parsing/normalisation beyond the raw envelope, CPV filtering (that is a `06` concern over the full snapshot), labeling, features. The crawler stores everything 2023+; population restriction happens later so the raw layer stays reusable.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `03` core (`ApiClient`, `crawl`, `SnapshotWriter`, `BookkeepingStore`) and `02` findings (cursor mechanics — tenders return an **opaque compound-string** offset; full tender object shape; redaction behaviour; `limit` max). **Inputs:** production host `public-api.prozorro.gov.ua`, path `/api/2.5/tenders`.

---

## 3. Architectural & Technical Design

**Stream name:** `tenders`. **Bounding to 2023+:** the feed is ordered by `dateModified`. The crawl issues its *first* request with a plain float epoch `offset` for `2023-01-01`; the API then returns an **opaque compound-string** `next_page.offset` (`epoch.seq.ver.hash`, per `02`) which is passed back verbatim thereafter and stored as text in bookkeeping (`03`). Record the resolved start epoch in config. Note the subtlety: a *pre-2023* tender that was modified after 2023-01-01 will surface in this window. That is acceptable and in fact desirable — the population/time filtering is `06`'s job and should see them; the crawler's only temporal job is to not walk the entire pre-2023 history needlessly.

**Discovery → detail:** `parse_detail` is essentially the identity envelope from `03` — it wraps the raw object as `payload_json` and pulls out `entity_id`, `date_modified` for the envelope columns. No field selection or coercion happens here.

**Fields downstream will rely on (captured implicitly by storing the whole object):**
- `id`, `dateModified`, `tenderID` (human-readable), `status` (lifecycle).
- `contracts[].dateSigned` — the leakage cutoff anchor for `06`. Absence means not-yet-signed; presence is the point-in-time boundary.
- `procurementMethodType`, `mainProcurementCategory` — drive schema variation (`06` must handle per-type field differences).
- `items[].classification.id` — CPV. **`02` confirmed there is *no* tender-level `classification` field**; CPV lives only at item level, so `06`/`08` must derive any "main" CPV from the items.
- `procuringEntity.identifier.id` — buyer code (~30k unique; used *only* via reputation aggregate in `08`, never raw).
- `funders[]` — the Ukraine-Facility / external-funding signal. **`02` confirmed UF funding is carried by a `funders[]` array on the *tender* object** (each entry has `name_en` and `identifier.{scheme,id}`), *not* a "Plan of Ukraine" block on the plan — so `08` reads it directly with no plan→tender join. (`planID` is still captured for lineage.)

**Volume handling:** tenders are high-volume. Keep synchronous; rely on resumability so a multi-hour crawl can be stopped/resumed freely. Profile before optimizing.

**MVP crawl strategy (2026-06-29 decision):** The full tender history is ~53 hours to crawl. For the MVP (~200k rows), two targeted crawls are used instead of one linear run:

1. **Descending crawl** (`descending=true` in config, separate `db_path`): newest→oldest, starting from the current date and stopping around **January 2025**. This captures the stable UF era (post-December 2024) where UF declaration is mandatory and SASU monitoring is systematic — maximising UF-funded row density.
2. **Ascending crawl** (standard direction): from `start_offset` (2023-01-01 epoch) forward to approximately **May 2024**. This captures historical non-UF tenders for the negative class base.

The **June–December 2024** window is intentionally skipped in both crawls: SASU was reactively mapping UF-funded procurements during this period (pre-mandatory-field, frantic monitoring) producing non-representative audit patterns. Stage 7 also excludes this window from training even if rows fall into it.

The two crawls use separate SQLite db files (`tenders.db` for ascending, `tenders_desc.db` for descending) since they cannot share an offset. Both write to the same raw Parquet directory; Stage 4 and downstream stages are unaware of crawl direction.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/raw/tenders/fetched_date=.../*.parquet` — append-only raw tender snapshots with the `03` envelope schema, full history of every modification preserved (each re-fetch on a newer `dateModified` adds a row, never overwrites). This is the sole tender input to `06`. Guarantees: every 2023-onward (by-modification) tender is represented; raw OCDS payload is verbatim; `contracts[].dateSigned` and all candidate feature fields are recoverable from `payload_json`.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Schema variation across procedure types.** Storing raw JSON (not typed columns) means the crawler never breaks on a missing optional field; `06` reconciles schemas with full context.
- **Security-redacted tenders.** Per `02`'s finding, store whatever the feed returns; flag partial bodies for `06` to treat as a distinct state, not corruption.
- **A tender modified post-signing (amended value, late complaint).** Captured naturally: the change produces a new snapshot row with a later `dateModified`. This is precisely the signal `06` uses to detect post-signing mutation — do *not* deduplicate it away here.
- **Start-offset miscomputed.** Mitigation: log the resolved start `offset` and the first/last `dateModified` seen; sanity-check the first page is near 2023-01-01.
- **Long crawl interrupted.** Resumable via committed offset (`03`); no special handling needed.
- **Detail fetch 404 (deleted/migrated id).** Mark `failed`; retried with capped attempts, then left as `failed` and reported in the run summary rather than blocking the crawl.

---

## 6. Verification & Definition of Done

A thin specialization over `03`, so its DoD focuses on the tender-specific contract: real OCDS payloads and the compound-string cursor. See `12_testing_and_verification.md` §3 for fixtures.

**Assertions (Definition of Done):**
- **Real-payload round-trip:** a saved production tender fixture (`tender_active.json`) is fetched and persisted into the raw schema; `payload_json` re-parses to the genuine OCDS shape, including `items[].classification.id` and **no** tender-level `classification` (the Stage 0 finding).
- **Compound-string cursor as TEXT:** the `next_page.offset` (`epoch.seq.ver.hash`) is committed to SQLite and read back uncorrupted.
- **Start vs resume offset:** the configured `start_offset` (float-epoch for 2023-01-01) is used on the first run; a committed offset takes precedence on resume.
- **Post-signing modification is kept, not deduplicated:** a later `dateModified` produces a *new* snapshot row — the history `06` needs to detect post-signing mutation.
- **2023+ bound + sanity:** the resolved start offset and first/last `dateModified` are logged; the first page is near 2023-01-01.

**Test layers:** contract/fixture + unit (`tests/crawlers/test_tenders.py`); shares the integration loop with `03`.

**Done when:** milestone **M1** in doc `12` §5.
