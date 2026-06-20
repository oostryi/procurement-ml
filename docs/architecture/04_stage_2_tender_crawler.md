# 04 — Stage 2: Tender Crawler (Tenders / OCDS API)

**Current focus area.** A thin specialization of the crawler core (`03`) for the Tenders/OCDS API.

---

## 1. Phase Objective & Scope

Retrieve all procurement (tender) records from 2023 onward via the Tenders/OCDS API, using the two-stage discovery→detail pattern, and persist verbatim raw snapshots for downstream reconstruction.

**In scope:** instantiating the feed walker against `/api/2.5/tenders`, bounding the crawl to 2023-onward, capturing the fields `06` will need for point-in-time reconstruction (especially `dateModified` and `contracts[].dateSigned`), and recording raw OCDS payloads.
**Out of scope:** parsing/normalisation beyond the raw envelope, CPV filtering (that is a `06` concern over the full snapshot), labeling, features. The crawler stores everything 2023+; population restriction happens later so the raw layer stays reusable.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `03` core (`ApiClient`, `crawl`, `SnapshotWriter`, `BookkeepingStore`) and `02` findings (confirmed cursor mechanics, full tender object shape, redaction behaviour, `limit` max). **Inputs:** production host `public-api.prozorro.gov.ua`, path `/api/2.5/tenders`.

---

## 3. Architectural & Technical Design

**Stream name:** `tenders`. **Bounding to 2023+:** the feed is ordered by `dateModified`, so the crawl starts from the float `offset` corresponding to `2023-01-01` (derive it once via the feed's epoch cursor; record it in config). Note the subtlety: a *pre-2023* tender that was modified after 2023-01-01 will surface in this window. That is acceptable and in fact desirable — the population/time filtering is `06`'s job and should see them; the crawler's only temporal job is to not walk the entire pre-2023 history needlessly.

**Discovery → detail:** `parse_detail` is essentially the identity envelope from `03` — it wraps the raw object as `payload_json` and pulls out `entity_id`, `date_modified` for the envelope columns. No field selection or coercion happens here.

**Fields downstream will rely on (captured implicitly by storing the whole object):**
- `id`, `dateModified`, `tenderID` (human-readable), `status` (lifecycle).
- `contracts[].dateSigned` — the leakage cutoff anchor for `06`. Absence means not-yet-signed; presence is the point-in-time boundary.
- `procurementMethodType`, `mainProcurementCategory` — drive schema variation (`06` must handle per-type field differences).
- `items[].classification.id` and tender-level `classification.id` — CPV at item vs tender level (`06`/`08`).
- `procuringEntity.identifier.id` — buyer code (~30k unique; used *only* via reputation aggregate in `08`, never raw).
- `planID` / plan linkage — needed for the UF-block join in `08` (exact field confirmed in `02`).

**Volume handling:** tenders are high-volume. Keep synchronous; rely on resumability so a multi-hour crawl can be stopped/resumed freely. Profile before optimizing.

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
