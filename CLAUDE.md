# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**Prozorro Procurement Violation Probability Model (v2)** — a machine-learning pipeline that predicts the probability of procurement violations in Ukrainian government procurement data (Prozorro / SASU). The target is explicitly *P(SASU investigates and confirms a violation)*, not an unobservable truth.

**Current state:** Stages 0–8 implemented and tested. Stage 9 (`evaluation.py`) is the only remaining stub. `docs/architecture/` contains 12 design documents (master architecture `01`, stage docs `02`–`11`, and the cross-cutting testing & verification spine `12`). **268 tests passing** as of 2026-06-29.

**Immediate next task (2026-06-30):** Run the first end-to-end pipeline pass (Stages 4–8) on the data currently collected. The goal is to verify every stage works correctly and catch bugs before the crawl fills in the missing data windows. The splits will be sparse (see Crawl Status below) — that is expected and acceptable for this first validation run.

- Stage 0 — recon complete; see `docs/findings.md` (§10: Option D OCDS probe ran 2026-06-24, FAIL — domain defunct)
- Stage 1 — crawler core built and unit-tested
- Stage 2 — tender crawler built and unit-tested
- Stage 3 — monitoring crawler built and unit-tested
- Stage 4 — **two-regime base table implemented (2026-06-24).** Finding §9 established that `feed=changes` is current-state only. `reconstruction.py` implements the two-regime design from doc `06`: `pit_reconstructed` (used when ≥1 pre-signing snapshot exists) and `current_state_proxy` (field-admission allow/deny/grey lists, used for existing current-state-only data), with a per-row `leakage_basis` column. Population filters: `procurementMethodType` allowlist uses English API strings (e.g. `aboveThresholdUA`) — **confirmed correct against 1500 real production rows (findings.md §11); `reporting` dominates early-2023 data (73%) and is correctly excluded**; `mainProcurementCategory` ∈ `["services", "goods", "works"]`.
- Stage 5 — **label assembly implemented (2026-06-29).** PU-aware, maturity-aware join of monitoring conclusions onto the base table. `monitoring_status` is a first-class column. `label_asof` stamps every label. `immature_label` flag from `(label_asof − cutoff_date_signed) < immature_threshold_days`. **2026-06-29 decision (doc `07` §3.4):** both option-1 (all unmonitored = negative) and option-2 (monitored-only) must be run and compared in Stage 9 — neither is presented as ground truth alone.
- Stage 6 — **feature engineering implemented (2026-06-29).** UF flag (`uf_flag` three-value int: 0=pre-era, 1=UF-era not funded, 2=UF-funded), CPV division/group, calendar, duration, value (log + CPV-median ratio), and leakage-safe buyer reputation (`buyer_violation_rate_asof` with Laplace smoothing on as-of join over `conclusion.datePublished`). `buyer_code` hard-excluded from output with assertion guard.
- Stage 7 — **dataset assembly and splits implemented (2026-06-29).** Temporal windows: train 2023-01→2024-05 AND 2025-01→2025-09 (excluded: 2024-06→2024-12 chaotic-SASU gap), val 2025-10-31→2025-12-31, test 2026-01→2026-03 (30-day grey zone between train and val). Train-only categorical encoder. Grouped-buyer split (70/15/15) as memorization probe. **2026-06-29 decision (doc `09` §3.5): do not resample; use `scale_pos_weight = n_neg/n_pos` in XGBoost.**
- Stage 8 — **model training implemented (2026-06-29).** SHAP-driven iterative selection loop (train→SHAP on val→drop low-importance features→refit). Supports `xgboost`, `lightgbm`, `random_forest`. Dominating-feature alarm (>50% SHAP mass → memorization suspect). Isotonic calibration on val split. Degenerate-model guard (all-negative prediction raises). Test set structurally excluded from the loop.
- Stage 9 — stub; `evaluation.py` raises `NotImplementedError`. Next stage to implement.

## Repository Layout

```
procurement-ml/
├── pyproject.toml                  # dependencies, CLI entry point, tool config
├── Makefile                        # stage targets with file-existence deps
├── config/                         # per-stage config overrides (JSON, tracked)
│   ├── tenders.json                # TenderCrawlerConfig default overrides
│   ├── tenders_asc.json            # ASC crawl: Jan 2023 → forward (db: tenders_asc.db)
│   ├── tenders_desc.json           # DESC crawl: Mar 4 2025 → backward (db: tenders_desc.db)
│   ├── tenders_recent.json         # DESC crawl: today → backward, max_pages=4000 (db: tenders_recent.db)
│   └── monitorings.json            # MonitoringCrawlerConfig overrides
├── scripts/
│   ├── stage0_explore.py           # Stage 0 gating recon (run before crawler code)
│   └── probe_ocds_releases.py      # Option D probe — OCDS history source (ran 2026-06-24, FAIL)
├── src/                            # package root (mapped to procurement_ml via pyproject.toml)
│   ├── cli.py                      # typer app; one command per stage
│   ├── config.py                   # pydantic config models for all stages
│   ├── manifest.py                 # lineage manifest writer
│   ├── core/                       # Stage 1 — shared crawler infrastructure
│   │   ├── http_client.py          # ApiClient with retry/backoff (only network code)
│   │   ├── bookkeeping.py          # BookkeepingStore (SQLite; state only, no analytics)
│   │   ├── snapshot_writer.py      # SnapshotWriter (append-only Parquet)
│   │   └── feed_walker.py          # crawl() — generic discovery → detail loop
│   ├── crawlers/                   # Stages 2-3 — thin API specializations
│   │   ├── tenders.py              # Stage 2
│   │   └── monitorings.py          # Stage 3
│   └── pipeline/                   # Stages 4-9
│       ├── reconstruction.py       # Stage 4 — IMPLEMENTED (two-regime: PIT + field-admission proxy)
│       ├── labels.py               # Stage 5 — IMPLEMENTED (PU-aware, maturity-aware label assembly)
│       ├── features.py             # Stage 6 — IMPLEMENTED (UF flag, CPV, reputation as-of)
│       ├── splits.py               # Stage 7 — IMPLEMENTED (temporal + grouped-buyer + encoder)
│       ├── training.py             # Stage 8 — IMPLEMENTED (SHAP loop, calibration, multi-family)
│       └── evaluation.py           # Stage 9 — stub; PR-AUC, precision@k, memorization audit
├── tests/
│   ├── core/                       # Unit tests for crawler core (real implementations)
│   │   ├── test_http_client.py
│   │   ├── test_bookkeeping.py
│   │   └── test_snapshot_writer.py
│   ├── crawlers/
│   └── pipeline/
│       ├── test_reconstruction.py  # Stage 4 tests
│       ├── test_labels.py          # Stage 5 tests
│       ├── test_features.py        # Stage 6 tests
│       ├── test_splits.py          # Stage 7 tests
│       └── test_training.py        # Stage 8 tests
├── data/                           # gitignored; created by crawlers at runtime
│   ├── raw/{tenders,monitorings}/fetched_date=YYYY-MM-DD/part-NNNN.parquet
│   ├── derived/{base_table,labeled_base_table,feature_matrix}.parquet
│   │   └── splits/{train,val,test}.parquet
│   ├── UF(2025-2026).csv           # UF-funded tender IDs from external tracking system (9,021 rows)
│   └── uf_cpv_codes.csv            # Donor → CPV code mapping (20 donors, 356 CPV codes, 692 rows)
├── models/                         # gitignored; written by Stage 8
└── reports/                        # gitignored; written by Stage 9
```

## CLI Commands

All pipeline stages have wired CLI commands. Only `evaluate` (Stage 9) is still a stub. All chaining is done via `make`:

```bash
python -m procurement_ml crawl-tenders        # Stage 2
python -m procurement_ml crawl-monitorings    # Stage 3
python -m procurement_ml build-base-table     # Stage 4
python -m procurement_ml assign-labels        # Stage 5
python -m procurement_ml build-features       # Stage 6
python -m procurement_ml make-splits          # Stage 7
python -m procurement_ml train                # Stage 8
python -m procurement_ml evaluate             # Stage 9 — stub, raises NotImplementedError
```

## Pipeline Architecture

Ten sequential stages (documented in `docs/architecture/`):

| Doc | Stage | Purpose |
|-----|-------|---------|
| `02` | 0 — API exploration (gate) | Live recon; produces `findings.md`; blocks all crawler code |
| `03` | 1 — Crawler core | Shared HTTP client, SQLite bookkeeping, Parquet writer, feed walker |
| `04` | 2 — Tender crawler | Fetches procurements from Tenders/OCDS API |
| `05` | 3 — Monitoring crawler | Fetches audit records from Monitoring API |
| `06` | 4 — Leakage-safe base table | PIT where snapshot history exists, field-admission proxy otherwise (`leakage_basis`); CPV population filter |
| `07` | 5 — Label assembly | `monitoring_status → violation`; label-maturity / right-censoring model |
| `08` | 6 — Feature engineering | UF flag, time-aware reputation, deterministic transforms |
| `09` | 7 — Dataset assembly & splits | Temporal train/val/test + gap + grouped-buyer split |
| `10` | 8 — Model training | Gradient boosting + iterative SHAP-driven feature selection |
| `11` | 9 — Evaluation & audit | PR-AUC, precision@k, calibration, buyer-memorization audit |

## APIs

| Stream | Host | Feed endpoint |
|--------|------|---------------|
| Tenders | `public-api.prozorro.gov.ua` | `GET /api/2.5/tenders?feed=changes&offset=<compound_string>` |
| Monitorings | `audit-api.prozorro.gov.ua` | `GET /api/2.5/monitorings?feed=changes&offset=<float>` |

Both share the `feed=changes`/`next_page.offset` cursor idiom with `limit=100`, but the offset *types differ* (confirmed in Stage 0): **tenders return an opaque compound string** (`epoch.seq.ver.hash`), **monitorings a float**. Treat the cursor as an opaque token (stored as TEXT). Feed items are `{id, dateModified}` only — no `status` in either feed (status is detail-only). Sandbox hosts: `public-api-sandbox.prozorro.gov.ua` / `audit-api-sandbox.prozorro.gov.ua`.

## Storage Model

- **SQLite** — crawler bookkeeping only (`crawl_state` + `entity` tables). Never holds analytical data.
- **Parquet (append-only)** — all analytical data. Each crawl run appends new partitions; existing files are never overwritten.
  - Raw: `data/raw/{stream}/fetched_date=YYYY-MM-DD/part-{batch}.parquet`
  - Derived: `data/derived/base_table.parquet`, `labeled_base_table.parquet`, `feature_matrix.parquet`
  - Splits: `data/derived/splits/{train,val,test}.parquet`
  - Models: `models/{run_id}/`
  - Reports: `reports/{run_id}/evaluation.md`
- **DuckDB** — queries Parquet in-place; no server.
- **Lineage manifest** — every derived artifact is accompanied by a JSON file recording input partitions, git SHA, config hash, row counts, and build timestamp.

## Parquet Snapshot Schema (raw)

Each row in the raw Parquet files stores:

| column | type | meaning |
|--------|------|---------|
| `entity_id` | str | API object id |
| `date_modified` | str ISO8601 | object's `dateModified` **at detail-fetch time** (current state when crawled, not feed discovery timestamp — a 2023-discovered tender modified again in 2025 shows 2025 here) |
| `fetched_at` | str ISO8601 | when this snapshot was written |
| `payload_json` | str | verbatim raw JSON — never parsed at write time |
| `source_offset` | str | feed cursor offset for this discovery (opaque token; string even for monitorings' float) |

Structural parsing of `payload_json` is deferred to Stage 4 (point-in-time reconstruction), where it can be done with full population context.

## Cross-Cutting Design Invariants

**Idempotency:** Feed `offset` is committed to SQLite *only after* the batch's details are durably written to Parquet. Re-running any stage with unchanged inputs produces byte-identical output (fixed seeds, sorted writes).

**Leakage prevention:** Point-in-time reconstruction (Stage 4) selects only field values that were present *before* the tender signing timestamp. Reputation features in Stage 6 use an as-of join on `conclusion.datePublished`, not tender time — a prior tender's violation label only counts once its monitoring concluded.

**Buyer memorization guard:** Raw buyer codes are excluded from the feature matrix. Buyer reputation enters only as the leakage-safe rolling aggregate. The grouped-by-buyer split (Stage 7) is the primary generalization test — SHAP alone does not detect memorization hidden in feature interactions.

**Label maturity:** `label_asof` timestamp and `is_label_mature` flag propagate through the pipeline. The test window (most recent quarter) is the least label-mature slice; metrics in Stage 9 carry an explicit label-snapshot-date caveat.

**PU honesty:** Option 1 (all unmonitored = negative) is the default. Option 2 (monitored-only) is a one-flag switch in Stage 5, not a rewrite.

**CPV level:** Stage 0 confirmed there is *no* tender-level `classification` field — CPV exists only at `items[].classification.id`. Population filter is applied at item level (a tender is in-population if *any* item CPV is in the UF-funded set); a derived "main CPV" (first item's classification) is retained as a feature.

## Tech Stack

- Python (synchronous; no async on day one)
- `requests.Session` for HTTP (retry + exponential backoff with jitter)
- `sqlite3` (stdlib) for crawler bookkeeping
- `pyarrow` / `pandas` for Parquet I/O
- `duckdb` for in-process SQL over Parquet
- `pydantic` for typed stage config (serialized into lineage manifests)
- `typer` or `argparse` for CLI
- `xgboost` / `lightgbm` for gradient boosting; `scikit-learn` for Random Forest (branch option)
- `shap` for feature importance and iterative selection loop

## Architecture Documents

Read these in order when implementing a stage:

1. `docs/architecture/01_project_critique_and_architecture.md` — master DAG, storage model, cross-cutting conventions
2. `docs/architecture/02_stage_0_api_exploration.md` — recon gating criteria (read before any crawler work)
3. `docs/architecture/03_stage_1_crawler_core.md` — SQLite schema, HTTP client, Parquet writer, feed walker pseudocode
4. `docs/architecture/04_stage_2_tender_crawler.md` — tender-specific specialization
5. `docs/architecture/05_stage_3_monitoring_crawler.md` — monitoring-specific specialization
6. `docs/architecture/06_stage_4_point_in_time_reconstruction.md` — leakage-safe base table
7. `docs/architecture/07_stage_5_label_assembly.md` — monitoring status → violation label
8. `docs/architecture/08_stage_6_feature_engineering.md` — feature contracts
9. `docs/architecture/09_stage_7_dataset_assembly_and_splits.md` — split design
10. `docs/architecture/10_stage_8_model_training.md` — training loop
11. `docs/architecture/11_stage_9_evaluation_and_audit.md` — evaluation suite
12. `docs/architecture/12_testing_and_verification.md` — cross-cutting testing strategy; read alongside any stage you implement

## Setup (new machine)

```bash
git clone <repo>
cd procurement-ml
make install        # pip install -e ".[dev]"
make test           # verify everything passes before touching code
```

No `/init` needed — this CLAUDE.md is the authoritative context file. Claude reads it automatically.

## Crawl Status (as of 2026-06-30)

Three concurrent tender crawls, each with its own SQLite db. All write to `data/raw/tenders/` (shared Parquet dir; SnapshotWriter initialises its part counter from existing file count, so concurrent writes are safe as long as they don't start at the exact same instant).

| Config | Direction | Start point | Current position | Entities in db |
|--------|-----------|-------------|-----------------|---------------|
| `tenders_asc.json` | ASC (forward) | 2023-01-01 | **2023-03-06** | ~647k |
| `tenders_desc.json` | DESC (backward) | 2025-03-04 | **2025-01-31** | ~338k |
| `tenders_recent.json` | DESC (backward) | today (no start_offset) | not yet started | — |

**Monitoring crawl:** complete. 80,706 rows, 80,249 unique tender IDs across 2018–2026 (`data/raw/monitorings/`).

**Raw tender coverage by `date_modified`** (what's actually on disk):

| date_modified range | ~rows | source |
|---------------------|-------|--------|
| 2023-01 → 2023-03 | 30k | ASC |
| 2023-04 → 2024-12 | **0** | gap — neither crawl reaches this yet |
| 2025-01 → 2025-04 | 576k | DESC (asc.db tenders also appear here — their *current* dateModified is 2025) |
| 2025-05 → 2026-05 | **0** | gap — where the ~8,900 missing UF tenders live |
| 2026-06 | 38k | from a previous crawl session |

**Important:** `date_modified` in the raw Parquet is the tender's `dateModified` **at detail-fetch time** (current state), not the feed cursor position. A tender discovered in the 2023 ASC feed but last modified in 2025 will have `date_modified = 2025-xx`. Do not use `date_modified` to infer which crawl fetched a row.

**Pending overnight crawl — `tenders_recent.json`:** DESC from today going backward, `max_pages=4000`, estimated ~10 hours. Covers the gap from June 2026 back to approximately March 2025, picking up the ~8,900 UF-funded tenders (created Apr–Dec 2025) whose `dateModified` falls in the uncovered window. Run from project root:
```bash
python -m procurement_ml crawl-tenders --config-path config/tenders_recent.json
```

**UF tender data (`data/UF(2025-2026).csv`):** 9,021 tender IDs in human-readable `UA-YYYY-MM-DD-NNNNNN-a` format, sourced from the external Ukraine Facility tracking system. Date range: 2025-01-27 → 2026-05-14 (bulk Apr–Dec 2025). Only 110 of these are currently in the raw Parquet (early-2025 ones). These IDs are **not** the internal UUIDs the Prozorro API uses — direct lookup by UA-* format is not supported; UUIDs come only through the feed. The `uf_flag` feature in Stage 6 is derived from the `funders[]` field in individual tender payloads, not from this CSV. The CSV's UF definition may be broader (institution-level UF recipients) — verify once we have payloads for the missing tenders.

**ASC/DESC gap (2023-04 → 2024-12):** will close naturally as ASC crawls forward and DESC crawls backward. Not the priority — the UF gap (2025-05 → 2026-05) matters more for val/test coverage.

## Working Conventions

**Commits:** Only create commits when explicitly asked. One commit per logical concern (not one giant commit per session). Never add a `Co-Authored-By` trailer.

**Package layout:** `src/` maps directly to the `procurement_ml` package — there is no `src/procurement_ml/` subdirectory. The mapping is declared in `pyproject.toml` via `[tool.setuptools.package-dir]`. Imports are `from procurement_ml.core import ...`, but the source lives at `src/core/`.

**Synthetic fixture:** `tests/fixtures/tender_signed_with_funders.json` was hand-crafted because no UF-funded tender appeared in the 1500-row production sample. Replace it with a real payload before finalizing any `funders[]`-dependent logic.

**Stage 4 allowlist:** The field allow/deny/grey lists in `reconstruction.py` are a first-pass based on the initial production sample. Revisit and expand after the full 100k-row crawl — candidates include `submissionMethod`, buyer region, item units, lots, guarantee fields, and `value.amount` treatment.

## Testing & Verification

Verification is a first-class deliverable here — v1 shipped a model that scored well and was wrong (buyer memorization + label leakage), so the leakage and memorization guards must be **asserted**, not assumed. `docs/architecture/12_testing_and_verification.md` is the testing spine; **every stage doc (`02`–`11`) carries a `## 6. Verification & Definition of Done` section** stating that stage's testable invariants and the milestone gate it must pass before it is considered done.

- **Offline & deterministic.** The whole suite replays Stage 0 fixtures (`tests/fixtures/`) — no network, no live API. A test that needs the internet belongs in `scripts/`, not `tests/`.
- **Five test layers:** unit → contract/fixture → integration → invariant → evaluation-gate (doc `12` §2). A stage carrying a leakage or memorization invariant is not "tested" by a happy-path run alone.
- **Stubs ship with their tests:** the acceptance contract for the unbuilt Stage 9 is written as `@pytest.mark.skip` tests that flip to live coverage when the stage is implemented.
- **Fixture caveat:** `tests/fixtures/tender_signed_with_funders.json` is synthetic — replace with a real UF-funded production payload before finalizing any `funders[]`-dependent logic.
- **Run:** `make test` (ruff + pytest, offline) or `pytest -q`.
