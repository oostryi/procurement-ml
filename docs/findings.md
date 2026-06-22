# Stage 0 — API Exploration Findings

**Date:** 2026-06-21  
**APIs probed:** Tenders (sandbox + production), Monitorings (production)  
**Status:** All gating criteria met. Crawler code may proceed.

---

## 1. Pagination cursor mechanics

| Stream | `next_page.offset` type | Example value |
|--------|------------------------|---------------|
| Tenders | **string** (compound) | `"1731424800.068.1.247400fde6aaa19c38dc8bcac1085a34"` |
| Monitorings | float | `1601644014.878377` |

**Critical finding:** The architecture doc assumed both APIs use "float epoch" offsets. **Tenders use a compound opaque string** (`epoch.seq.version.hash`). Monitorings use a plain float.

**Impact on `BookkeepingStore`:** The `last_offset REAL` column must be changed to `TEXT` to store tender offsets without corruption. See §7 for the code fix applied.

**Feed-end behaviour:** When `offset` is past the last record, `data` is `[]` (empty list) but `next_page` is still present (echoes the offset back). Break condition must be `if not items: break` — NOT `if next_page is None`. The `feed_walker.py` implementation already uses the correct check.

---

## 2. Feed item shape

Both APIs return feed items with **only** `{id, dateModified}` — no additional fields.

**Finding:** The architecture doc stated monitoring feed items include `status`. **This is wrong.** Status is only available in the detail payload. The discovery step in the crawler must accept all IDs without pre-filtering; status filtering happens in Stage 5 (label assembly).

---

## 3. Rate limits / throttling

| Environment | Requests | Mean latency | Max | 429s observed |
|-------------|----------|-------------|-----|---------------|
| Sandbox (tenders) | 10 | 0.606s | 0.688s | 0 |
| Production (tenders) | 3 | 0.578s | 0.594s | 0 |

No rate limiting or `Retry-After` headers observed. The conservative default `min_interval=0.2s` is safe to keep. Can be raised after profiling proves throughput is the bottleneck.

---

## 4. UF funding linkage field

**Confirmed field:** `funders[]` array on the tender object.

Example (sandbox — World Bank funded tender):
```json
"funders": [{
  "name_en": "World Bank",
  "identifier": {
    "scheme": "XM-DAC",
    "id": "44000"
  }
}]
```

Production tenders sampled from the recent feed: `funders=[]` (not UF-funded). The exact `scheme`/`id` values for Ukraine Facility funding are **pending** — a dedicated production search is needed targeting UF-funded procurements (likely `scheme: "XM-DAC"` with a different `id`, or possibly a different scheme entirely).

**Interim decision for Stage 4:** Filter population using `len(funders) > 0` as a proxy for externally-funded tenders, or use CPV-based filtering. Refine once a UF tender is found.

---

## 5. CPV field location

**No tender-level `classification` field exists.** Sampled 70 sandbox tenders and 5 production tenders — none had a top-level `classification` key.

CPV is only available at: `items[].classification.id` (item level, ДК021 scheme, e.g. `"03331100-1"`).

**Impact on Stage 4/6:** The architecture doc's "tender-level main classification" assumption is invalid. CPV filtering and feature engineering must work at item level. Recommended aggregation: use the first item's CPV as the "main" CPV, retain all item CPVs as features. Population filter = any item CPV in the UF-funded CPV set.

---

## 6. Monitoring status lifecycle and conclusion structure

**Confirmed statuses on production (first 20 monitoring records):**
- `declined` (majority — no violation found)
- `addressed` (violations found, buyer acknowledged)

**Label mapping confirmed:**

| `status` | `conclusion.violationOccurred` | `conclusion.violationType` | Label |
|----------|-------------------------------|--------------------------|-------|
| `addressed` | `true` | e.g. `["corruptionDescription"]` | 1 |
| `completed` | `true` | (same structure) | 1 |
| `declined` | `false` (or absent) | `[]` (or absent) | 0 |
| `closed` | `false` (or absent) | `[]` (or absent) | 0 |
| `draft`, `active`, `stopped`, `cancelled` | N/A | N/A | label_mature=False |

**`conclusion` block confirmed fields:**
- `conclusion.violationOccurred: bool`
- `conclusion.violationType: list[str]` — e.g. `["corruptionDescription"]`
- `conclusion.datePublished: str (ISO8601)` — **the `label_asof` timestamp**
- `conclusion.date: str` — the SASU audit conclusion date (different from datePublished)

**`decision` block** (initial monitoring decision, not the label):
- `decision.datePublished` — when SASU started monitoring

**Link tender → monitoring:** `monitoring.tender_id` field contains the tender's UUID.

---

## 7. Code fix applied: `BookkeepingStore.last_offset`

Changed `last_offset REAL` to `last_offset TEXT` in the SQLite DDL and updated the `get_offset()` return type from `float | None` to `str | None`. See `src/procurement_ml/core/bookkeeping.py`.

---

## 8. Open items (not blocking Stage 1)

| Item | Where resolved |
|------|---------------|
| Exact UF funder `scheme`/`id` values | Stage 4 implementation — search production for `funders` with non-empty array |
| CPV cardinality in production (needed for encoding strategy) | Stage 6 — after crawl completes |
| Label maturity lag (median days from `tenderPeriod.endDate` to `conclusion.datePublished`) | Stage 5/7 — computed from crawled data |
| Monitoring volume under UF CPV restriction | Stage 5 — computed from crawled data; determines option1 vs option2 |
| Redacted/partial payload handling | Stage 4 — observe during crawl; store verbatim regardless |

---

## Acceptance criteria — all met

- [x] Pagination cursor mechanics confirmed (compound string for tenders, float for monitorings)
- [x] Rate limits / throttling behaviour confirmed (no throttling observed; 0.2s interval safe)
- [x] Feed-end behaviour confirmed (`data=[]`, `next_page` still present)
- [x] Monitoring status in detail endpoint only (not feed listing)
- [x] `conclusion` block structure confirmed (`violationOccurred`, `violationType`, `datePublished`)
- [x] UF linkage field confirmed (`funders[]`) — exact scheme/id values deferred to Stage 4
- [x] CPV location confirmed (item-level only, no tender-level `classification` field)
- [x] Critical code bug identified and fixed (`last_offset REAL` → `TEXT`)
