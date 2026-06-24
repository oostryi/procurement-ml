# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**Prozorro Procurement Violation Probability Model (v2)** — a machine-learning pipeline that predicts the probability of procurement violations in Ukrainian government procurement data (Prozorro / SASU). The target is explicitly *P(SASU investigates and confirms a violation)*, not an unobservable truth.

**Current state:** Stages 0–4 implemented and tested. Stage 5 (label assembly) is next. Stages 5–9 (the remaining `pipeline/` modules) are stubs raising `NotImplementedError`. `docs/architecture/` contains 12 design documents (master architecture `01`, stage docs `02`–`11`, and the cross-cutting testing & verification spine `12`).

- Stage 0 — recon complete; see `docs/findings.md` (§10: Option D OCDS probe ran 2026-06-24, FAIL — domain defunct)
- Stage 1 — crawler core built and unit-tested
- Stage 2 — tender crawler built and unit-tested
- Stage 3 — monitoring crawler built and unit-tested
- Stage 4 — **two-regime base table implemented (2026-06-24), 30 tests passing.** Finding §9 established that `feed=changes` is current-state only. `reconstruction.py` implements the two-regime design from doc `06`: `pit_reconstructed` (used when ≥1 pre-signing snapshot exists) and `current_state_proxy` (field-admission allow/deny/grey lists, used for existing current-state-only data), with a per-row `leakage_basis` column. Population filters: `procurementMethodType` allowlist uses English API strings (e.g. `aboveThresholdUA`) — **confirmed correct against 1500 real production rows (findings.md §11); `reporting` dominates early-2023 data (73%) and is correctly excluded**; `mainProcurementCategory` ∈ `["services", "goods", "works"]`.

## Repository Layout

```
procurement-ml/
├── pyproject.toml                  # dependencies, CLI entry point, tool config
├── Makefile                        # stage targets with file-existence deps
├── config/                         # per-stage config overrides (JSON, tracked)
│   ├── tenders.json                # TenderCrawlerConfig overrides (max_pages, min_interval_s, …)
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
│       ├── labels.py               # Stage 5 — stub; monitoring status → violation target
│       ├── features.py             # Stage 6 — stub; feature engineering
│       ├── splits.py               # Stage 7 — stub; temporal + grouped-buyer splits
│       ├── training.py             # Stage 8 — stub; gradient boosting + SHAP loop
│       └── evaluation.py           # Stage 9 — stub; PR-AUC, precision@k, memorization audit
├── tests/
│   ├── core/                       # Unit tests for crawler core (real implementations)
│   │   ├── test_http_client.py
│   │   ├── test_bookkeeping.py
│   │   └── test_snapshot_writer.py
│   ├── crawlers/
│   └── pipeline/
├── data/                           # gitignored; created by crawlers at runtime
│   ├── raw/{tenders,monitorings}/fetched_date=YYYY-MM-DD/part-NNNN.parquet
│   └── derived/{base_table,labeled_base_table,feature_matrix}.parquet
│       └── splits/{train,val,test}.parquet
├── models/                         # gitignored; written by Stage 8
└── reports/                        # gitignored; written by Stage 9
```

## Planned Commands

Once implemented, the CLI exposes one command per pipeline stage. All chaining is done via `make`:

```bash
python -m procurement_ml crawl-tenders        # Stage 2
python -m procurement_ml crawl-monitorings    # Stage 3
python -m procurement_ml build-base-table     # Stage 4
python -m procurement_ml assign-labels        # Stage 5
python -m procurement_ml build-features       # Stage 6
python -m procurement_ml make-splits          # Stage 7
python -m procurement_ml train                # Stage 8
python -m procurement_ml evaluate             # Stage 9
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
| `date_modified` | str ISO8601 | object's `dateModified` at fetch time |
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

## Working Conventions

**Commits:** Only create commits when explicitly asked. One commit per logical concern (not one giant commit per session). Never add a `Co-Authored-By` trailer.

**Package layout:** `src/` maps directly to the `procurement_ml` package — there is no `src/procurement_ml/` subdirectory. The mapping is declared in `pyproject.toml` via `[tool.setuptools.package-dir]`. Imports are `from procurement_ml.core import ...`, but the source lives at `src/core/`.

**Synthetic fixture:** `tests/fixtures/tender_signed_with_funders.json` was hand-crafted because no UF-funded tender appeared in the 1500-row production sample. Replace it with a real payload before finalizing any `funders[]`-dependent logic.

**Stage 4 allowlist:** The field allow/deny/grey lists in `reconstruction.py` are a first-pass based on the initial production sample. Revisit and expand after the full 100k-row crawl — candidates include `submissionMethod`, buyer region, item units, lots, guarantee fields, and `value.amount` treatment.

## Testing & Verification

Verification is a first-class deliverable here — v1 shipped a model that scored well and was wrong (buyer memorization + label leakage), so the leakage and memorization guards must be **asserted**, not assumed. `docs/architecture/12_testing_and_verification.md` is the testing spine; **every stage doc (`02`–`11`) carries a `## 6. Verification & Definition of Done` section** stating that stage's testable invariants and the milestone gate it must pass before it is considered done.

- **Offline & deterministic.** The whole suite replays Stage 0 fixtures (`tests/fixtures/`) — no network, no live API. A test that needs the internet belongs in `scripts/`, not `tests/`.
- **Five test layers:** unit → contract/fixture → integration → invariant → evaluation-gate (doc `12` §2). A stage carrying a leakage or memorization invariant is not "tested" by a happy-path run alone.
- **Stubs ship with their tests:** acceptance contracts for the unbuilt stages (4–9) are written as `@pytest.mark.skip` tests that flip to live coverage when the stage is implemented.
- **Fixture caveat:** `tests/fixtures/tender_signed_with_funders.json` is synthetic — replace with a real UF-funded production payload before finalizing any `funders[]`-dependent logic.
- **Run:** `make test` (ruff + pytest, offline) or `pytest -q`.
