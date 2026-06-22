# 06 — Stage 4: Point-in-Time Reconstruction & Leakage-Safe Base Table

**Replaces the retired "whitelist/blacklist filtering" stage.** This is the leakage-prevention heart of the pipeline.

---

## 1. Phase Objective & Scope

Transform the append-only raw tender snapshots into a single **as-of base table** — one row per tender, with each field set to its *last known value strictly before `contract.dateSigned`* — and apply the CPV-population restriction. This is point-in-time reconstruction, not static field filtering: it guards against both (a) post-signing fields appearing and (b) pre-signing fields being *mutated* after signing.

**In scope:** schema reconciliation across procedure types, temporal value selection per field using the change-feed history, the strict-before-signing cutoff, normalisation/typing, and the CPV restriction.
**Out of scope:** labels (`07`), engineered features (`08`), splits (`09`). The output is a clean, leakage-safe set of *observed* pre-signing fields — derived features come later.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `04` raw tender snapshots (append-only Parquet; each modification is a distinct row with its own `dateModified`; `payload_json` verbatim) and `02` findings (**CPV is item-level only — no tender-level `classification` field**; UF signal is the tender's `funders[]` array; redaction handling; `contracts[].dateSigned` path). **Engine:** DuckDB queried directly against the Parquet files — no database server (per storage strategy).

---

## 3. Architectural & Technical Design

### 3.1 Why static whitelisting fails (and is retired)

Your spec's own critique holds: sampling one record per stage and comparing field *presence* (a) misses optional/conditional fields that only some procedure types carry, and (b) cannot detect a field whose *value* changed after signing (amended `value.amount`, complaints added during execution). Presence ≠ immutability. The fix is to reconstruct each field's value *as it stood at a point in time*, using the full modification history the append-only snapshots preserve.

### 3.2 The cutoff anchor

For each tender, the leakage boundary is `contract.dateSigned` (from `contracts[].dateSigned`; if multiple contracts, use the earliest signing unless `02`/`08` justifies otherwise). Tenders with **no** signed contract are a distinct case (never reached signing) — they are retained with a null cutoff and a `reached_signing=false` flag; whether they enter the modelling population is a labeling/scope decision deferred to `07`/`09`, not silently dropped here.

### 3.3 Point-in-time value selection

The raw layer gives, per tender, a sequence of snapshot rows ordered by `dateModified`. For each field of interest, reconstruct: **the value carried by the latest snapshot whose `dateModified` is strictly less than the cutoff.** Conceptually:

```sql
-- exploded: (entity_id, dateModified, field_name, field_value) from payload_json,
-- joined to each tender's cutoff = contract.dateSigned
SELECT entity_id, field_name, field_value
FROM (
  SELECT entity_id, field_name, field_value, dateModified,
         ROW_NUMBER() OVER (
           PARTITION BY entity_id, field_name
           ORDER BY dateModified DESC
         ) AS rn
  FROM exploded_snapshots s
  JOIN cutoffs c USING (entity_id)
  WHERE s.dateModified < c.cutoff            -- STRICTLY before signing
) WHERE rn = 1;                              -- last-known pre-signing value per field
```

Then pivot back to one row per tender. Fields whose only observations are *at or after* the cutoff are correctly absent (they are post-signing artefacts and must not enter the model). This single mechanism enforces leakage prevention uniformly across all fields and all procedure types — no hand-maintained allow/deny list.

**DuckDB note:** exploding nested OCDS JSON (items, lots, contracts) is done with DuckDB's JSON functions over the Parquet `payload_json` column. Reconstruction is expressed as SQL over files; no data is loaded into a server.

### 3.4 Schema reconciliation & normalisation

Different `procurementMethodType`s expose different fields. The base table is the **union** of relevant fields, nulls where a procedure type doesn't carry one (a true "not applicable", distinguished from "present-but-empty" where the API allows it). Typing/normalisation (dates → timestamps, amounts → decimal + currency, CPV strings normalised) happens here, deterministically. Buyer code is normalised but **carried through only as an identifier for the reputation aggregate in `08`**, never exposed as a model feature.

### 3.5 CPV population restriction (definition fixed by `02`)

`02` resolved the ambiguity decisively: **there is no tender-level `classification` field** — CPV exists only at `items[].classification.id` (ДК021 scheme). The "CPV codes funded by UF at least once" restriction is therefore applied at **item level**: a tender is **in-population if *any* of its items' `classification.id` is in the UF-funded-CPV set**, evaluated over the leakage-safe pre-signing item set. A derived **"main CPV" = the first item's `classification.id`** is retained (`tender_main_cpv`) for convenience and as a feature anchor; all item CPVs are retained as columns for `08`. The UF-funded-CPV set itself is derived once from tenders carrying a non-empty **`funders[]`** array (the confirmed UF signal — exact funder `scheme`/`id` pending a production search, interim proxy `len(funders)>0`) by collecting their item CPVs, and stored as a small reference list with its own manifest. Consequence documented for `11`: all model claims apply to this item-CPV-restricted population.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/derived/base_table.parquet` + manifest: **one row per in-scope tender**, columns = leakage-safe pre-signing observed fields (typed/normalised), plus envelope columns:

| column | meaning |
|---|---|
| `tender_id` | join key |
| `cutoff_date_signed` | the leakage boundary (null if `reached_signing=false`) |
| `reached_signing` | bool |
| `buyer_code` | carried for reputation only; **not** a model feature |
| `tender_main_cpv` | derived "main" CPV = first item's `classification.id` (population test uses *any* item CPV) |
| `<observed pre-signing fields…>` | last-known-before-cutoff values |

Guarantees handed downstream: **no field value reflects information at/after `contract.dateSigned`**; population is CPV-restricted by a single consistent rule; schema is uniform across procedure types; one row per tender. `07` joins labels onto this; `08` derives features from it.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Post-signing value mutation (amended value, late complaints).** Caught by the strict-before-cutoff selection — the post-signing snapshot is excluded; the last *pre*-signing value wins. This is the core thing static whitelisting missed.
- **No signed contract.** Retained with null cutoff + `reached_signing=false`; scope decision deferred, not silently dropped.
- **Multiple contracts / re-signings.** Default: earliest `dateSigned`; documented and revisited if `02`/`08` shows multi-contract tenders are common and material.
- **Field only ever observed at/after cutoff.** Correctly excluded (it is post-signing). Logged in a per-field coverage report so `08` knows true availability.
- **Redacted/partial tenders (from `02`).** Treated as a distinct state: included with available pre-signing fields, missing-due-to-redaction flagged separately from genuinely-absent so `08` doesn't misread redaction as signal.
- **CPV only at item level (no tender-level field, per `02`); items within a tender carry divergent CPVs.** The item-level membership rule (any item CPV in the UF set) and the derived "main CPV" are centralized here and recorded in the manifest; if the rule proves wrong, only this stage changes, not downstream contracts.
- **Clock-skew / equal timestamps at the boundary.** Strict `<` is used; ties exactly at `dateSigned` are treated as post-signing (conservative — excludes rather than risks leakage).
