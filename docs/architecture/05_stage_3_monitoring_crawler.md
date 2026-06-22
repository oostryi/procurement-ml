# 05 — Stage 3: Monitoring Crawler (Audit / Monitoring API)

**Current focus area.** The second crawler. Lower volume than tenders, but it carries the **ground-truth labels**, so faithful capture of `status` and `conclusion` matters more than throughput.

---

## 1. Phase Objective & Scope

Retrieve all monitoring (audit) records from the Audit/Monitoring API, preserving the fields that determine violation labels: monitoring `status`, the `conclusion` block (`violationType`), the tender linkage, and the timestamps needed to model label maturity.

**In scope:** instantiating the feed walker against `/api/2.5/monitorings`, capturing full monitoring objects verbatim, and ensuring the tender↔monitoring linkage and conclusion-published timestamp are recoverable.
**Out of scope:** computing the label (that is `07`'s contract — this stage only captures the raw material), and any join to tenders.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `03` core and `02` findings (confirmed monitoring shape; tender-linkage field name = **`tender_id`**; conclusion path incl. `violationOccurred`; status semantics; **float** offset, unlike tenders). **Inputs:** production host `audit-api.prozorro.gov.ua`, path `/api/2.5/monitorings`.

---

## 3. Architectural & Technical Design

**Stream name:** `monitorings`. Reuses the feed walker — same `feed=changes` idiom; `02` confirmed the offset here is a plain **float** (the tenders stream differs — opaque compound string — but the core treats both as opaque tokens). The feed item shape is `{id, dateModified}` only — **`status` is not in the feed**, so discovery accepts every id and status filtering is deferred to the detail payload / `07`. Volume is small (monitorings are rare relative to tenders), so this crawl is fast and the synchronous design is comfortably sufficient.

**Fields that must survive verbatim (captured by storing the whole object):**
- `id`, `dateModified`, human-readable `monitoring_id`.
- `status` — the lifecycle enum that drives the label. Confirmed values and their meaning:

  | status | meaning | label implication (resolved in `07`) |
  |---|---|---|
  | `addressed` | violations found | positive |
  | `completed` | completed, violations found | positive |
  | `declined` | violations not found | monitored-clean (negative) |
  | `closed` | completed, no violations found | monitored-clean (negative) |
  | `active` / `draft` | in progress | not-yet-resolved (exclude or treat as censored) |
  | `stopped` / `cancelled` | halted / archived | ambiguous (handle explicitly in `07`) |

- `conclusion` — confirmed fields (`02`): `conclusion.violationOccurred` (bool — corroborates the binary label), `conclusion.violationType` (enum array: e.g. `corruptionDescription`, `corruptionAwarded`, `useProceduresNotByLaw`, …), `conclusion.datePublished` (the **`label_asof`** anchor — best "violation determined at" timestamp; drives label-maturity modelling in `07`/`09`), and `conclusion.date` (the SASU audit-conclusion date, *distinct* from `datePublished`). The separate `decision.datePublished` marks when SASU *started* monitoring.
- The **tender linkage field** — `02` confirmed the exact name is **`tender_id`** (snake_case, holding the tender UUID). This is the join key to the tender base table; without it the monitoring is unlabelable to a procurement.
- `reasons` (indicator/authorities/media/fiscal/public) and `procuringStages` (planning/awarding/contracting) — retained; useful as audit-context and for diagnosing selection bias, not as model features (they describe the monitoring, not the tender pre-signing).
- `monitoringPeriod`, `eliminationPeriod` — timing context.

**Capturing label evolution:** like tenders, monitorings change status over their lifecycle (`active → addressed → completed`). Because storage is append-only, each status change writes a new snapshot row. This preserves the *trajectory*, which `07` needs to compute "what was the monitoring's resolved status as of date X" for label-maturity-correct training.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/raw/monitorings/fetched_date=.../*.parquet` — append-only raw monitoring snapshots (`03` envelope schema), full status trajectory preserved. Sole monitoring input to `07`. Guarantees: every monitoring's `status`, `conclusion.violationType`, conclusion-published timestamp, and tender-linkage field are recoverable from `payload_json`; status history is not collapsed.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Monitoring volume very low (decisive finding from `02`).** Not a crawler failure — it is the input to the option-1-vs-option-2 labeling decision in `07`. The crawler simply captures whatever exists.
- **Monitoring links to a tender not in our 2023+/CPV scope.** Captured anyway; the join in `07` left-joins and flags unmatched monitorings rather than dropping silently (an unmatched-rate spike signals a scope or linkage-field bug).
- **In-progress monitorings (`active`/`draft`) at crawl time.** Stored; `07` treats them as censored, not as negatives. Re-crawling later captures their resolution as new snapshot rows.
- **Conclusion present but `violationType` empty, or status/conclusion disagree.** Mitigation: `07` defines a precedence rule (status is authoritative for the binary label; `violationType` is retained for optional multi-label analysis); this stage just preserves both faithfully.
- **`stopped`/`cancelled` monitorings.** Ambiguous by nature; stored verbatim and resolved explicitly in `07` (default: exclude from the supervised negative set rather than mislabel).

---

## 6. Verification & Definition of Done

Twin of `04` over the audit API; its DoD ensures the label-bearing fields survive verbatim so `07` can assemble labels offline. See `12_testing_and_verification.md` §3.

**Assertions (Definition of Done):**
- **Real-payload round-trip, both polarities:** `monitoring_addressed.json` (positive) and `monitoring_declined.json` (negative) are fetched and persisted; `payload_json` re-parses with `status`, `conclusion.violationOccurred`, `conclusion.violationType`, `conclusion.datePublished`, and the `tender_id` linkage all intact.
- **Float cursor as TEXT:** the monitorings `next_page.offset` (a plain float) is stored and read back as TEXT, like the tender cursor.
- **Correct feed target:** the crawler walks `/api/2.5/monitorings` with `feed=changes`.
- **No pre-filtering on status:** every discovered id is fetched (status is detail-only); `active`/`draft` in-progress monitorings are stored, not dropped — `07` treats them as censored.
- **Status trajectory preserved:** re-crawling captures resolution as new snapshot rows; history is not collapsed.

**Test layers:** contract/fixture + unit (`tests/crawlers/test_monitorings.py`); shares the integration loop with `03`.

**Done when:** milestone **M1** in doc `12` §5.
