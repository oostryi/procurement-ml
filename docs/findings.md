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

**UPDATE (2026-06-29) — UF identifier confirmed.** Production tender `UA-2026-06-26-011769-a` (internal ID `8b27aafbc35647959b0bb2cae5c20b9e`) confirmed Ukraine Facility funder structure:

```json
"funders": [{
  "name": "Програма ЄС (Ukraine Facility)",
  "name_en": "Ukraine Facility",
  "identifier": {
    "scheme": "XM-DAC",
    "id": "55000",
    "legalName": "Програма допомоги ЄС (Ukraine Facility)"
  }
}]
```

**UF identifier: `XM-DAC` / `55000`.** The interim `len(funders)>0` proxy is superseded. Stage 6 must check `funders[].identifier.scheme == "XM-DAC" and funders[].identifier.id == "55000"`. The synthetic fixture `tests/fixtures/tender_signed_with_funders.json` has been updated to reflect this real structure.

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
| ~~Exact UF funder `scheme`/`id` values~~ | **CLOSED (2026-06-29):** `XM-DAC`/`55000` confirmed from production tender `UA-2026-06-26-011769-a` — see §4 update |
| CPV cardinality in production (needed for encoding strategy) | Stage 6 — after crawl completes |
| Label maturity lag (median days from `tenderPeriod.endDate` to `conclusion.datePublished`) | Stage 5/7 — computed from crawled data |
| Monitoring volume under UF CPV restriction | Stage 5 — computed from crawled data; determines option1 vs option2 |
| Redacted/partial payload handling | Stage 4 — observe during crawl; store verbatim regardless |

---

## 9. Change-log nature of `feed=changes` (2026-06-23)

**Finding: the tenders feed is current-state only — it is NOT a change log.**

Probe: walked 20 consecutive ascending pages (2000 feed entries) starting from offset=0 and counted duplicate IDs. Result: **0 duplicates across 2000 unique IDs**. Every tender appears exactly once, at the position corresponding to its most recent `dateModified`. When a tender is modified, it moves to a new position in the feed — its old position is gone. The feed is a sorted listing of current states, not a replay of every modification event.

**Impact on Stage 4:** The point-in-time reconstruction design assumes repeated crawler runs accumulate multiple snapshot rows per tender (one per modification). That assumption is false. A tender crawled after signing will only ever yield one row — its current post-signing state. The "strictly before `contract.dateSigned`" cutoff has no pre-signing row to select from for any tender that was already signed when first crawled.

**Options — decision pending before Stage 4 is revised:**

| Option | Description | Trade-off |
|--------|-------------|-----------|
| A — Forward-only crawl | Only include tenders caught pre-signing in at least one crawl run; exclude already-signed tenders from training | Clean leakage guard; training set limited to tenders encountered mid-lifecycle going forward |
| B — Current-state proxy | Drop reconstruction; use crawled state as proxy for pre-signing state; document which fields are at leakage risk | Simpler; leakage guard weakened — post-signing mutations on fields like `value.amount` or `contracts[]` would leak |
| C — Check for revisions endpoint | ~~Probe `/api/2.5/tenders/{id}/revisions` or similar before committing to A or B~~ **RULED OUT (2026-06-23):** `/revisions`, `/changes`, `/audit` all return 404; `?opt_fields=revisions` returns 200 but just echoes the normal tender detail — the API ignores unknown opt_fields values. No per-tender change history is available. Also confirmed: the saved tender detail fixture carries no inline `revisions[]` array. | — |
| D — External OCDS history source | Probe whether a public Prozorro OCDS release/bulk export publishes a pre-signing release per procurement covering 2023+ | Only path that could restore *true* PIT on existing data. **Candidate source located (not yet probed):** the OpenProcurement OCDS export (`ocds.prozorro.openprocurement.io` / `api-docs.openprocurement.org`) publishes `merged_with_extensions_{date}` release-packages (4096 releases/file) with a `from_date` parameter defaulting to `2016-01-01` — i.e. coverage plausibly reaches back well before 2023. Whether it carries **multiple versioned releases per procurement** (true history → PIT) vs. compiled current-state records is the decisive open question; deferred to the recon spike (`scripts/probe_ocds_releases.py`). |

**Decision (2026-06-23):** Adopt **Option B** as the committed path to unblock the pipeline on
existing data now, but implement it as a **two-regime** Stage 4 rather than a flat proxy:

- **`pit_reconstructed`** — the original PIT mechanism, applied per-tender *only when* ≥1 snapshot
  exists strictly before the signing cutoff (future forward-crawl data, or an OCDS source if found).
  Kept, not deleted, so rows self-upgrade as multi-snapshot data arrives — no rewrite.
- **`current_state_proxy`** — used when only the terminal snapshot exists (all existing data). Leakage
  is controlled by **field admission**: an allowlist of fields set pre-signing and mutation-safe, an
  explicit denylist of post-signing/outcome fields, and a conservative-exclude grey zone (e.g.
  `value.amount`, which can be amended post-signing unobservably). Principle: when mutation cannot be
  *observed*, exclude or flag — never assume immutability.

Each row carries a `leakage_basis` column recording its regime, so `11` can slice honesty metrics by
guard strength and the residual risk of the proxy is reported, not hidden. **Option A** (forward
crawl) is a parallel track on a free Oracle Always-Free VM that accrues genuine history over time;
**Option D** is a separate, cheap recon spike whose pass/fail will be recorded here. See
`docs/architecture/06_stage_4_point_in_time_reconstruction.md` for the full reframed design.

**Side finding — `procurementMethodType` uses English strings:** The first production tender in the feed has `procurementMethodType: "belowThreshold"`. The config defaults store Ukrainian UI labels (`"Відкриті торги"` etc.), which will match nothing. Stage 4's `_log_field_distribution` will surface the full set of actual values on the first real-data run; config must be updated before Stage 4 is run.

**Standards-docs review (2026-06-24) — hardens Option B's field admission.** Reviewed the Prozorro
standards (`prozorroukr.github.io/standards`). The `contract_change_rationale_type` codelist
*authoritatively* establishes that a **signed** contract can legally mutate price (`itemPriceVariation`,
`priceReduction`, `taxRate`, `thirdParty`, `fiscalYearExtension`, …), quantity (`volumeCuts`), and
duration (`durationExtension`). This is direct evidence — not a hunch — that current-state
`value.amount`/`items[].quantity` may differ from their at-signing values and the proxy cannot observe
the amendment, justifying their grey-zone default-exclude. CPV (`items[].classification`) appears in
**no** change-rationale codelist, corroborating its allowlisting; the `tender_status` codelist confirms
the terminal codes (`complete`, `unsuccessful`, `cancelled`, `draft.unsuccessful`) used for status
denylisting. Folded into doc `06` §3.6.

---

## 10. Option D — External OCDS export probe (2026-06-24)

**Probe script:** `scripts/probe_ocds_releases.py`  
**Candidate source:** `ocds.prozorro.openprocurement.io` (doc `06` §7.2, `findings.md` §9 Option D)

**Result: FAIL — candidate domain is defunct.**

| Check | Result |
|---|---|
| HTTPS `ocds.prozorro.openprocurement.io` | TLS handshake timeout on all paths — port 443 not responding |
| HTTP `ocds.prozorro.openprocurement.io` `/` | HTTP 200 but returns an HTML gambling/spam page ("DWVGAMING : Situs Slot Online Gacor 2024") — domain parked/hijacked |
| `api-docs.openprocurement.org` | HTTP 200 but returns Sphinx HTML documentation, not a data API |
| Per-tender ocid lookup (all prefix variants) | All HTTPS timeout; no fallback possible once domain confirmed hijacked |
| Release-package granularity check | Not reachable — no data to inspect |

**Interpretation:** The domain `ocds.prozorro.openprocurement.io` has been abandoned by its original operator and taken over by a third party serving unrelated content. The OCDS export that was once at this host is no longer publicly accessible at this address. `api-docs.openprocurement.org` is a documentation site only.

**Decision (per doc `06` §7.2 D.4 — FAIL path):**
→ Keep **Option B** (current-state proxy + field admission) as the sole committed regime for Stage 4.  
→ Option D is **closed**. No further probe attempts at this source are warranted unless a new OCDS export URL is found (e.g. via the Prozorro or DREAM portal, or the data.gov.ua open-data catalogue).  
→ The `pit_reconstructed` path in Stage 4 remains in code for future forward-crawl data (Option A); it is not activated by existing data.

---

## 11. First production test run (2026-06-24)

**Tenders — 1500 rows, 15 Parquet files.**
Three consecutive runs (two killed mid-run, one clean 10-page run) produced 15 part files.
The resume-from-offset mechanism held: 0 duplicate `entity_id` values across all files.

**`procurementMethodType` distribution (1500 rows, early Jan 2023):**

| value | count | in Stage 4 allowlist |
|-------|-------|---------------------|
| `reporting` | 1091 (73%) | No — direct award, correctly excluded |
| `aboveThreshold` | 368 (25%) | Yes |
| `priceQuotation` | 13 | No |
| `belowThreshold` | 12 | No |
| `aboveThresholdUA` | 6 | Yes |
| `negotiation` | 5 | No |
| `aboveThresholdEU` | 3 | Yes |
| `negotiation.quick` | 2 | No |

**Finding:** The Stage 4 allowlist is correctly configured. `reporting` (direct award) dominating early 2023 is expected — it will be filtered to a small in-scope population. The exact string values (`aboveThreshold`, `aboveThresholdUA`, etc.) match config defaults.

**No `funders[]` on any of the 1500 tenders.** Consistent with §4. UF-funded tenders are absent from early 2023 data and require targeted search.

---

**Monitorings — 1000 rows, 10 Parquet files (clean single run).**
Float offsets stored as TEXT without corruption. Zero duplicate `entity_id` values.

**Date range covered:** Dec 2018 – Feb 2019 (52 days per 1000 rows). Monitorings are ~52× less frequent than tenders.

**Status and label distribution:**

| `status` | count | label |
|----------|-------|-------|
| `addressed` | 896 | 1 (violation confirmed) |
| `declined` | 96 | 0 (no violation) |
| `active` | 6 | not yet mature |
| `closed` | 1 | **undocumented in arch doc — treat as 0** |
| `completed` | 1 | **undocumented in arch doc — treat as 1** |

**High positive-class rate: 89.6% (`violationOccurred=True`).**
This is 2018-2019 data — early SASU was in an aggressive phase and selected high-risk cases. Later years may show a lower rate. This skew will affect calibration in Stage 8/9.

**One status/violationOccurred mismatch:** 897 `True` but only 896 `addressed`; 97 `False` but only 96 `declined`. One edge case has a non-matching pair. Investigate in Stage 5 label assembly.

**6 monitorings with no `conclusion` block** (the `active` ones). Stage 5 right-censoring logic confirmed needed.

---

**Throttle test — 0.1 s confirmed safe.**
Monitorings run at 0.1 s throttle: 10.3 s/page average, zero 429s, zero errors.
Tenders previous run at 0.2 s: 20 s/page. Halving the throttle is safe; both APIs showed no rate limiting at these rates.

**Full crawl time estimates (at 0.1 s throttle):**

| Stream | Pages per day of data | Total pages (2023–2026) | Estimated time |
|--------|-----------------------|------------------------|----------------|
| Tenders | ~15 pages/day | ~19,000 | ~53 hours |
| Monitorings | ~0.19 pages/day | ~530 (from 2018) | ~90 minutes |

Monitorings can be crawled completely in one session. For the first model iteration, 100k tender rows (~1000 pages) takes approximately 3 hours.

---

## Acceptance criteria — all met

- [x] Pagination cursor mechanics confirmed (compound string for tenders, float for monitorings)
- [x] Rate limits / throttling behaviour confirmed (no throttling observed; 0.2s interval safe)
- [x] Feed-end behaviour confirmed (`data=[]`, `next_page` still present)
- [x] Monitoring status in detail endpoint only (not feed listing)
- [x] `conclusion` block structure confirmed (`violationOccurred`, `violationType`, `datePublished`)
- [x] UF linkage field confirmed (`funders[]`, `XM-DAC`/`55000` for Ukraine Facility — confirmed 2026-06-29)
- [x] CPV location confirmed (item-level only, no tender-level `classification` field)
- [x] Critical code bug identified and fixed (`last_offset REAL` → `TEXT`)
