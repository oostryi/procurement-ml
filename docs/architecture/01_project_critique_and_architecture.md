# 01 — Project Critique & Master Architecture

**Project:** Prozorro procurement-violation probability model (v2)
**Role of this document:** Holistic architectural review, gap identification, and the finalized master orchestration strategy that the per-stage plans (`02`–`11`) implement. This is the only document that takes a system-wide view; every other file is deliberately narrow.

---

## 1. Phase Objective & Scope

Reconcile the two source framings (the generic seven-stage pipeline in `optimised_prompt.md` and the richer, already-critiqued plan in `project_specs.md`), deliver a sharp engineering critique, and lock the canonical pipeline DAG, repository layout, data-lineage model, and cross-cutting conventions.

**In scope:** pipeline topology, stage boundaries and contracts, orchestration approach, storage/lineage model, the risk register and how each risk is owned by a downstream stage.
**Out of scope:** implementation detail of any single stage (delegated to `02`–`11`). No modelling code lives here.

---

## 2. Critique — what I changed and why

Your `project_specs.md` is materially stronger than the generic draft pipeline, so the critique is mostly *subtractive and sharpening*, not additive.

### 2.1 Stages I retired

- **"Whitelist / Blacklist filtering" — deleted as a stage.** Your own spec already diagnosed why the single-sample field-presence approach is fragile (optional/conditional fields per procedure type; value mutation after signing that presence checks can't see). The correct replacement is point-in-time reconstruction over the change feed, which is a *different kind of operation* (temporal, value-level) and now lives in `06`. Keeping a "whitelist" stage name around would invite someone to re-implement the fragile version. Retired explicitly.
- **"Data Cleaning" as a monolithic stage — dissolved.** "Cleaning" is not one thing here. Parsing/normalisation of raw API payloads is an *ingestion* concern (it happens once, at write time, in the crawlers — `03`/`04`/`05`). Leakage-safe value selection is a *reconstruction* concern (`06`). Deterministic transforms (encoding, scaling, derived columns) are a *feature* concern (`08`). A standalone cleaning box would straddle three contracts and become the place bugs hide. Dissolved into those three.
- **"Feature Selection → Feature Engineering" ordering — inverted/merged.** You can't select features that don't exist yet. Engineering produces the candidate set (`08`); selection is the *iterative SHAP-driven loop* that belongs with training (`10`). Listing selection as a pre-engineering stage is a sequencing error.

### 2.2 Stages I added

- **Stage 0 — API exploration (`02`), formalised and gated.** Your spec correctly names a live-API recon script as the immediate next step, but leaves it as an informal "before we write code" note. I'm promoting it to a gating stage with explicit acceptance criteria, because *six downstream stages have unknowns that only recon can close* (production rate limits, real monitoring volume under the CPV restriction, retroactive UF population, CPV cardinality at tender vs item vs lot level, label maturity lag). No structural crawler code merges until `02` produces its findings file. This prevents the most expensive failure mode: building on assumed API behaviour.
- **Label assembly (`07`) — its own stage.** Your spec treats labeling as a design decision discussed in prose, but the pipeline plan folds it implicitly into feature engineering. Given labeling is the single highest project risk, it gets a dedicated stage with a concrete monitoring-status→label contract.
- **Dataset assembly & temporal splits (`09`) — separated from feature engineering.** The split boundary is where the subtlest leakage lives (see 2.3). It deserves isolation from the deterministic-transform logic so the leakage guarantees are auditable in one place.

### 2.3 Hard problems your spec flagged but left open — and where I now close (or scope) them

These are the genuine value-adds; each is owned by a named stage.

1. **Monitoring lag / label right-censoring (owned by `07` and `09`).** Monitorings happen *well after* the tender. A 2023 tender has had years to be monitored; a 2026 Q1 tender has had weeks. So "never monitored ⇒ `violation=0`" is not a stationary assumption — recent procurements are disproportionately *not-yet-monitored*, not *cleared*. Critically, your test window (01–03.2026) is the **least label-mature** slice of the data: its positive rate is artificially suppressed by censoring. This will make recent-period precision/recall look better or worse than reality in ways that are an artefact of label maturity, not model skill. `07` introduces a label-maturity/asof model; `09` makes the split design account for it.
2. **Reputation feature leakage is stricter than "prior procurements" (owned by `08`).** Your spec says compute the rolling buyer violation rate from "procurements prior to the current one." That is necessary but **not sufficient**. A prior tender's *violation label only exists once its monitoring concluded*, which is typically months after that prior tender. So the buyer's historical violation rate as known *at the current tender's decision time* must use only monitorings **concluded strictly before** the current tender's reference timestamp — not merely tenders that started earlier. Using label-time rather than tender-time is the difference between a legitimate feature and a time-traveling leak. `08` specifies the as-of join precisely.
3. **CPV-restriction definition is ambiguous (owned by `06`).** "CPV codes funded by UF at least once" is under-specified: a tender carries CPV per item *and* (often) per lot, and these can differ. The population filter must apply one consistent rule. **`02` resolved a key unknown here: there is no tender-level `classification` field — CPV exists only at `items[].classification.id`.** `06` therefore applies the restriction at **item level** (a tender is in-population if *any* of its item CPVs is in the UF-funded set) and retains a derived "main CPV" (the first item's `classification.id`) for convenience; the consequence is documented for `11`.
4. **PU contamination (owned by `07`, `10`, `11`).** Adopt your option 1 framing — target is explicitly *P(SASU investigates and confirms a violation)* — but make that honesty load-bearing: the metric suite (`11`) and the model's intended deployment use (ranked list for limited audit capacity) are chosen so the framing is coherent rather than aspirational. Option 2 (monitored-only) is wired in as a switchable label mode in `07` so the follow-up experiment is one config flag, not a rewrite.
5. **Buyer memorization (owned by `08`, `11`).** Raw buyer code is excluded from the model entirely; reputation enters only as the leakage-safe rolling aggregate. The grouped-by-buyer split is built as a first-class evaluation mode in `11`, not an afterthought — SHAP alone misses memorization that hides in feature interactions, so the grouped split is the actual generalization test.

### 2.4 Things I am deliberately *not* adding (anti-scope-creep)

Your spec's discipline about an unfunded MVP is correct and I'm preserving it. I am **not** introducing: a database server, a feature store product, async/concurrent crawling on day one, container orchestration, or a managed workflow engine (Airflow/Dagster). Orchestration is a thin CLI + `make` targets (§5). These can be added later behind the same stage contracts if scale demands; the contracts are designed so that swap is local.

---

## 3. Canonical pipeline (finalized DAG)

```
        ┌─────────────────────────────┐
        │ 02  API exploration (gate)  │   findings.md + fixtures; blocks all crawler code
        └──────────────┬──────────────┘
                       │ confirmed API behaviour
        ┌──────────────▼──────────────┐
        │ 03  Crawler core (shared)   │   http client · sqlite bookkeeping · parquet writer · feed walker
        └───────┬─────────────┬───────┘
                │             │
   ┌────────────▼───┐   ┌─────▼────────────┐
   │ 04 Tender      │   │ 05 Monitoring    │   two independent crawlers, shared substrate
   │    crawler     │   │    crawler       │
   └────────┬───────┘   └────────┬─────────┘
            │ raw tender          │ raw monitoring
            │ snapshots (parquet) │ snapshots (parquet)
            └──────────┬──────────┘
        ┌──────────────▼───────────────────────┐
        │ 06  Point-in-time reconstruction       │   leakage-safe base table (DuckDB over parquet)
        │     + CPV-population restriction        │   replaces whitelist/blacklist
        └──────────────┬───────────────────────┘
                       │ as-of base table (one row per tender, pre-signing values)
        ┌──────────────▼──────────────┐
        │ 07  Label assembly (PU-aware)│   monitoring status → target; label-maturity asof
        └──────────────┬──────────────┘
                       │ base table + label + monitoring_status + label_asof
        ┌──────────────▼──────────────┐
        │ 08  Feature engineering      │   UF flag · time-aware reputation · deterministic transforms
        └──────────────┬──────────────┘
                       │ feature matrix (contracted schema)
        ┌──────────────▼──────────────┐
        │ 09  Dataset assembly & splits│   temporal windows · gap · maturity-aware test · grouped split
        └──────────────┬──────────────┘
                       │ train / val / test matrices + manifest
        ┌──────────────▼──────────────┐
        │ 10  Model training + SHAP loop│  gradient boosting · imbalance handling · iterative selection
        └──────────────┬──────────────┘
                       │ trained model + SHAP artefacts
        ┌──────────────▼──────────────┐
        │ 11  Evaluation & memorization│  PR-AUC · precision@k · calibration · grouped-buyer audit
        └─────────────────────────────┘
```

**Current focus (per brief):** stages `02`–`05` — the data fetcher. These are specified to implementation depth. Stages `06`–`11` are specified as production-grade blueprints whose concrete parameters depend on `02`'s findings; each marks its recon-dependent unknowns explicitly rather than inventing values.

---

## 4. Confirmed API surface (grounding for the fetcher stages)

Verified against the OpenProcurement / Prozorro public documentation. Both APIs share one idiom, which simplifies the crawler core.

| | Tenders / OCDS API | Audit / Monitoring API |
|---|---|---|
| Production host | `public-api.prozorro.gov.ua` | `audit-api.prozorro.gov.ua` |
| Sandbox host | `public-api-sandbox.prozorro.gov.ua` | `audit-api-sandbox.prozorro.gov.ua` |
| Feed endpoint | `GET /api/2.5/tenders` | `GET /api/2.5/monitorings` |
| Detail endpoint | `GET /api/2.5/tenders/{id}` | `GET /api/2.5/monitorings/{id}` |
| Pagination | `next_page.offset` cursor (**opaque compound string** `epoch.seq.ver.hash`, confirmed `02`); `limit` (default 100) | `next_page.offset` cursor (**float epoch**, confirmed `02`); `limit` (default 100) |
| Resumable mode | `feed=changes` (stable replay by change order) | `feed=changes` |
| Order | by `dateModified` ascending; `descending=1` available | same |
| Feed item shape | `{id, dateModified}` (+ any `opt_fields`) | `{id, dateModified}` — **no `status` in feed; status is detail-only (confirmed `02`)** |

**Monitoring status lifecycle (the label source — confirmed by `02`):** `draft`, `active`, `addressed` (violations found), `declined` (violations not found), `completed` (completed, violations found), `closed` (completed, no violations found), `stopped`, `cancelled`. The `conclusion` block carries `violationOccurred` (bool), a `violationType` enum array, and `datePublished` (the `label_asof` anchor); the tender link is `tender_id`. This mapping is the backbone of `07`.

**Unknowns `02` was charged with closing — now resolved in `docs/findings.md`:** no production throttling observed (`0.2 s` min-interval confirmed safe; no `Retry-After`); feed-end returns `data:[]` with `next_page` *still present* (terminate on empty data, not a null cursor); **tenders use an opaque compound-string offset while monitorings use a float** (drove the `last_offset TEXT` fix in `03`); **UF funding is carried by a `funders[]` array on the *tender* object — not a "Plan of Ukraine" block on the plan**, so no plan→tender join is needed; **CPV exists only at `items[].classification.id` — there is no tender-level `classification` field** (population filter moves to item level in `06`). Items still deferred to their owning stage (not blocking): the exact Ukraine-Facility funder `scheme`/`id` (interim proxy `len(funders)>0`), production CPV cardinality, and real monitoring volume under the UF-CPV restriction.

---

## 5. Orchestration, storage & cross-cutting conventions

**Orchestration (intentionally thin).** A single `typer`/`argparse` CLI exposes one command per stage (`crawl-tenders`, `crawl-monitorings`, `build-base-table`, `assign-labels`, `build-features`, `make-splits`, `train`, `evaluate`). `make` targets chain them with file-existence dependencies. No scheduler. Re-running any stage is idempotent (see below). This is the smallest thing that gives reproducibility without a server.

**Storage model (per your spec, formalised).**
- **SQLite** — *crawler bookkeeping only*: which IDs exist, last-seen `dateModified`, fetch status, last feed `offset` per crawler. Never holds analytical data. One file, stdlib.
- **Append-only Parquet snapshots** — all analytical data. Each fetch *appends* a new snapshot partition (`source=.../fetched_date=YYYY-MM-DD/…`) rather than overwriting, preserving history for point-in-time reconstruction. Queried in place by DuckDB; no server.
- **Lineage manifest** — every derived artefact (base table, label table, feature matrix, splits, model) is written next to a small JSON manifest recording: input snapshot partitions consumed, code git SHA, config hash, row counts, and build timestamp. This is the cheap substitute for a data-versioning product and makes any result traceable to exact inputs.

**Idempotency & resumability.** Crawlers resume from the last committed feed `offset` in SQLite; re-running re-walks only new changes. Derived stages are pure functions of their declared input partitions + config, so re-running with unchanged inputs reproduces byte-identical outputs (fixed seeds, sorted writes).

**Config.** One typed config object (pydantic) per stage, serialized into the run manifest. No magic constants in code.

**Logging & observability (lightweight).** Structured logs (one JSON line per fetched page / processed batch) + a per-run counters summary (fetched, skipped, retried, failed). Enough to diagnose a stalled crawl without standing up infrastructure.

---

## 6. Downstream Readiness (what this document hands off)

This document fixes the contracts that bind the stages; each downstream file restates the slice of contract it depends on. The authoritative artefacts produced by the pipeline, in order, are: raw tender/monitoring Parquet snapshots → as-of base table → labeled base table → feature matrix → train/val/test splits + manifest → trained model + SHAP artefacts → evaluation report. No stage may read an artefact that is not its declared upstream input.

---

## 7. Edge Cases, Failures & Mitigation (system-level)

- **Recon invalidates an assumption (e.g. monitorings far rarer than hoped).** Mitigation: `02` is a gate; if monitoring volume under the CPV restriction is too small for option-1 supervised training, the decision in `07` flips to option-2 (monitored-only) *before* any modelling effort is sunk.
- **Label maturity makes the most recent test window unrepresentative.** Mitigation: `09` reports label-maturity per split and `11` reports metrics with an explicit "as-of label snapshot date" caveat; the test window may be slid back (per your open question) if Q1-2026 labels are too immature.
- **A stage silently changes a contract.** Mitigation: each derived artefact carries a schema (column names + dtypes) validated on read; a contract break fails loud at the boundary, not three stages later.
- **Crawl partially completes then dies.** Mitigation: bookkeeping offset is committed only after a page is durably written, so resume never skips or double-counts beyond one page (handled in `03`).
- **Population-scope overreach in reporting.** Mitigation: `11` is required to state the CPV-restricted-population caveat in every headline metric — claims apply to UF-funded-CPV procurement, not all Ukrainian procurement.
