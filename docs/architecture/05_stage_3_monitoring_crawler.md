# 05 — Stage 3: Monitoring Crawler (Audit / Monitoring API)

**Current focus area.** The second crawler. Lower volume than tenders, but it carries the **ground-truth labels**, so faithful capture of `status` and `conclusion` matters more than throughput.

---

## 1. Phase Objective & Scope

Retrieve all monitoring (audit) records from the Audit/Monitoring API, preserving the fields that determine violation labels: monitoring `status`, the `conclusion` block (`violationType`), the tender linkage, and the timestamps needed to model label maturity.

**In scope:** instantiating the feed walker against `/api/2.5/monitorings`, capturing full monitoring objects verbatim, and ensuring the tender↔monitoring linkage and conclusion-published timestamp are recoverable.
**Out of scope:** computing the label (that is `07`'s contract — this stage only captures the raw material), and any join to tenders.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `03` core and `02` findings (confirmed monitoring shape, tender-linkage field name, conclusion path, status semantics, real volume). **Inputs:** production host `audit-api.prozorro.gov.ua`, path `/api/2.5/monitorings`.

---

## 3. Architectural & Technical Design

**Stream name:** `monitorings`. Reuses the identical feed walker — same `feed=changes` + float-`offset` cursor. Volume is small (monitorings are rare relative to tenders), so this crawl is fast and the synchronous design is comfortably sufficient.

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

- `conclusion` — including `conclusion.violationType` (enum array: e.g. `corruptionAwarded`, `useProceduresNotByLaw`, `rejectionOfBidsNotByLaw`, `contractsWithoutProcurement`, `other`, …) and `conclusion.datePublished` (the best "violation determined at" timestamp — anchors label-maturity modelling in `07`/`09`).
- The **tender linkage field** (`tender_id` / `tenderId` — exact name fixed by `02`). This is the join key to the tender base table; without it the monitoring is unlabelable to a procurement.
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
