# 06 — Stage 4: Leakage-Safe Base Table (Point-in-Time where available, field-admission proxy otherwise)

**Replaces the retired "whitelist/blacklist filtering" stage.** This is the leakage-prevention heart of the pipeline.

> **Revision (2026-06-23) — the snapshot-history assumption is dead.** This doc originally specified
> *point-in-time (PIT) reconstruction*: pick each field's last value strictly before
> `contract.dateSigned` from a **sequence of snapshots per tender**. Finding §9 (`docs/findings.md`)
> established that the `feed=changes` API is **current-state only** — a tender crawled once yields
> exactly one (terminal, post-signing) snapshot, never a pre-signing one. So for the data we can
> obtain today, the multi-snapshot history PIT needs does not exist. The stage is therefore reframed
> below into **two leakage regimes**, selected per tender by what data is actually present:
>
> 1. **`pit_reconstructed`** — used when a tender *does* have ≥1 snapshot strictly before its signing
>    cutoff (future forward-crawl data, or an OCDS history source if one is found). The original PIT
>    mechanism (§3.3) applies unchanged.
> 2. **`current_state_proxy`** — used when only the terminal/current snapshot exists (all existing
>    data). PIT cannot run, so leakage is controlled by **field admission**: a curated allow/deny
>    list over fields, defined by whether a field is set pre-signing and is mutation-safe (§3.6).
>
> A per-row `leakage_basis` column records which regime produced each row, so the leakage guard can
> *strengthen over time* (rows upgrade from proxy to PIT as multi-snapshot data arrives) without any
> schema change, and so `11` can slice metrics by guard strength.

---

## 1. Phase Objective & Scope

Transform the append-only raw tender snapshots into a single **leakage-safe base table** — one row
per tender, with each field set to a value that did **not** reflect information available only
*at or after* `contract.dateSigned` — and apply the CPV-population restriction. Where multiple
snapshots straddle the signing cutoff, this is true point-in-time reconstruction; where only the
current state exists (the common case for existing data), it is a field-admission proxy that admits
only fields known to be set pre-signing and mutation-safe.

**In scope:** schema reconciliation across procedure types, the per-tender choice of leakage regime,
temporal value selection (PIT path) or field admission (proxy path), the strict-before-signing
cutoff, normalisation/typing, the CPV restriction, and the `leakage_basis` annotation.
**Out of scope:** labels (`07`), engineered features (`08`), splits (`09`). The output is a clean,
leakage-safe set of *observed* pre-signing fields — derived features come later.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `04` raw tender snapshots (append-only Parquet; `payload_json` verbatim) and `02`
findings (**CPV is item-level only — no tender-level `classification` field**; UF signal is the
tender's `funders[]` array; redaction handling; `contracts[].dateSigned` path). **Engine:** DuckDB
queried directly against the Parquet files — no database server (per storage strategy).

**Critical input from `02` §9:** the `feed=changes` tenders API is **current-state only** (0
duplicate IDs across 2000 consecutive feed entries). Repeated crawls do **not** accumulate one
snapshot per modification; a tender appears once, at its most recent `dateModified`. Therefore, for
any tender already signed when first crawled, **no pre-signing snapshot exists** and the PIT path
(§3.3) has nothing to select. Such tenders take the `current_state_proxy` path (§3.6). Genuine
multi-snapshot history only arises from (a) a forward crawl that catches a tender mid-lifecycle
before signing, or (b) an external OCDS history source (unverified — see `findings.md`).

---

## 3. Architectural & Technical Design

### 3.1 Why static whitelisting was retired — and why a disciplined form of it is now forced

The original critique holds: comparing field *presence* across one sampled record per stage (a)
misses optional fields only some procedure types carry, and (b) cannot detect a field whose *value*
changed after signing. **Presence ≠ immutability.** PIT reconstruction solves this by reading each
field's value as it stood at a point in time — *but only when snapshot history exists*.

Without that history (the current reality), we cannot observe mutation, so we cannot reconstruct.
The only remaining lever is field admission: decide, per field, from OCDS semantics and domain
knowledge, whether it is set pre-signing and safe from post-signing mutation. This is the static
whitelist the spec retired — now **forced by the data**, not chosen. We adopt it honestly: it is a
*proxy* for PIT, explicitly weaker, conservative by default, annotated per row (`leakage_basis`), and
its residual risk is reported to `11` rather than hidden.

### 3.2 The cutoff anchor (both regimes)

For each tender, the leakage boundary is `contract.dateSigned` (from `contracts[].dateSigned`; if
multiple contracts, the earliest signing unless `02`/`08` justifies otherwise). This is read from the
current snapshot and is available in both regimes. Tenders with **no** signed contract never reached
signing — retained with a null cutoff and `reached_signing=false`; for them the current state *is* a
pre-signing state, so admitted fields are taken from it directly (still annotated as a proxy, since
immutability is not provable). Whether no-signing tenders enter the modelling population is a
labeling/scope decision deferred to `07`/`09`, not silently dropped here.

### 3.3 PIT path — point-in-time value selection (`leakage_basis = "pit_reconstructed"`)

Used when a tender has ≥1 snapshot whose `dateModified` is strictly less than the cutoff. For each
field, reconstruct **the value carried by the latest snapshot whose `dateModified` is strictly less
than the cutoff.** Conceptually:

```sql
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

Fields whose only observations are *at or after* the cutoff are correctly absent. This is the
strongest guard and applies automatically to any tender that supplies straddling snapshots — so the
table self-upgrades as forward-crawl/OCDS data arrives, with no code change.

### 3.4 Regime selection (per tender)

```
cutoff = earliest contracts[].dateSigned        (null if no signed contract)
pre    = snapshots with dateModified < cutoff    (all snapshots if cutoff is null)

if pre is non-empty:   leakage_basis = "pit_reconstructed"     -> §3.3
else:                  leakage_basis = "current_state_proxy"   -> §3.6
```

For existing (current-state-only) data, `pre` is empty for every already-signed tender, so they all
take the proxy path. The PIT path lies dormant until multi-snapshot data exists — it is kept, not
deleted, precisely so the upgrade is free.

### 3.5 Schema reconciliation & normalisation (both regimes)

Different `procurementMethodType`s expose different fields. The base table is the **union** of
relevant fields, nulls where a procedure type doesn't carry one (a true "not applicable",
distinguished from "present-but-empty"). Typing/normalisation (dates → timestamps, amounts → decimal
+ currency, CPV strings normalised) happens here, deterministically. Buyer code is normalised but
**carried through only as an identifier for the reputation aggregate in `08`**, never exposed as a
model feature.

### 3.6 Proxy path — field admission (`leakage_basis = "current_state_proxy"`)

Used when only the terminal/current snapshot is available. Values are taken from that snapshot, but
**only for fields on the allowlist**; denylisted fields are dropped; grey-zone fields are excluded by
default (or admitted only with an explicit `leakage_risk` annotation). The lists are stored on
`ReconstructionConfig` (serialised into the manifest for lineage), with the canonical definition
alongside the field map in `reconstruction.py`.

- **Allowlist** — set at tender creation, pre-signing, low mutation risk:
  `procurementMethodType`, `mainProcurementCategory`, `procuringEntity` (→ `buyer_code`/`buyer_name`;
  buyer carried, never a feature), `tenderPeriod.startDate/endDate`, `enquiryPeriod`,
  `items[].classification` (CPV), `title`, `description`, `dateCreated`, `procurementMethod`,
  `awardCriteria`, `minimalStep`.
- **Denylist** — post-signing / outcome / mutation-prone, never admitted under the proxy:
  `contracts[]` (except `dateSigned`, used *only* as the cutoff anchor), `awards[]`, `complaints`,
  `cancellations`, `milestones`, post-signing `documents`, terminal `status`.
- **Grey zone** — documented, conservative default **exclude**: `value.amount`/`value.currency`
  (the *announced* value is pre-signing, but it can be amended post-signing and the proxy cannot
  observe the amendment), `items[].quantity`, bid/tenderer counts, lifecycle `status`.

**Evidence that post-signing mutation is real, not hypothetical (Prozorro standards).** The grey-zone
exclusions above are not precautionary guesses — Prozorro codifies the legally-sanctioned ways a
*signed* contract changes in the `contract_change_rationale_type` codelist, and they hit exactly the
fields we exclude:

| Rationale code | What it mutates post-signing |
|---|---|
| `itemPriceVariation`, `itemPriceChange`, `priceClarification`, `priceReduction`, `priceReductionWithoutQuantity`, `taxRate`, `taxationSystem`, `thirdParty`, `externalIndicators`, `fiscalYearExtension` | contract **price / `value.amount`** |
| `volumeCuts` | procurement **`items[].quantity`** |
| `durationExtension` | contract **duration / dates** |

So a tender's *current-state* `value.amount` may legally differ from its at-signing value, and the
proxy cannot see the amendment — hence default-exclude. By contrast `items[].classification` (CPV) is
**not** in any change-rationale codelist (the subject matter is fixed at award), which corroborates
keeping CPV on the allowlist. The terminal `status` denylisting is likewise grounded in the
authoritative `tender_status` codelist, whose terminal codes (`complete`, `unsuccessful`,
`cancelled`, `draft.unsuccessful`) are by definition post-outcome. (Source: Prozorro standards,
`prozorroukr.github.io/standards` — `codelists/contract_change_rationale_type` and
`codelists/tender/tender_status`.)

**Guiding principle:** when we cannot *observe* whether a field mutated after signing, we exclude it
or flag it — we never assume immutability. This is the honest core of the proxy: it trades coverage
for safety, and names the trade-off rather than hiding it.

### 3.7 CPV population restriction (definition fixed by `02`)

`02` resolved this decisively: **there is no tender-level `classification` field** — CPV exists only
at `items[].classification.id` (ДК021 scheme). The "CPV codes funded by UF at least once"
restriction is applied at **item level**: a tender is **in-population if *any* of its items'
`classification.id` is in the UF-funded-CPV set**, evaluated over the admitted item set. A derived
**"main CPV" = the first item's `classification.id`** is retained (`tender_main_cpv`) as a feature
anchor; all item CPVs are retained for `08`. The UF-funded-CPV set is derived once from tenders
carrying a non-empty **`funders[]`** array (the confirmed UF signal — exact funder `scheme`/`id`
pending a production search, interim proxy `len(funders)>0`) by collecting their item CPVs, and
stored as a small reference list with its own manifest. Consequence documented for `11`: all model
claims apply to this item-CPV-restricted population.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/derived/base_table.parquet` + manifest: **one row per in-scope tender**, columns =
leakage-safe pre-signing observed fields (typed/normalised), plus envelope columns:

| column | meaning |
|---|---|
| `tender_id` | join key |
| `cutoff_date_signed` | the leakage boundary (null if `reached_signing=false`) |
| `reached_signing` | bool |
| `leakage_basis` | `pit_reconstructed` \| `current_state_proxy` — which regime produced this row |
| `buyer_code` | carried for reputation only; **not** a model feature |
| `tender_main_cpv` | derived "main" CPV = first item's `classification.id` (population test uses *any* item CPV) |
| `<admitted pre-signing fields…>` | last-known-before-cutoff values (PIT) or allowlisted current values (proxy) |

The manifest additionally records the **allow/deny lists used** and the **row count per
`leakage_basis`**, and a **per-field coverage / residual-risk report** (which fields were admitted vs
denied, and grey-zone decisions) so `08`/`11` know true availability and the leakage caveat.

Guarantees handed downstream: **no admitted field value reflects information at/after
`contract.dateSigned`** (strictly, under PIT; conservatively, under the proxy via field admission);
population is CPV-restricted by a single consistent rule; schema is uniform across procedure types
and across regimes; one row per tender; `leakage_basis` makes the guard strength explicit and
sliceable. `07` joins labels onto this (`cutoff_date_signed` still drives `label_maturity_days`);
`08` derives features from it.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Current-state-only data (the §9 reality).** Already-signed tenders have no pre-signing snapshot;
  they take the proxy path and admit only allowlisted fields. `leakage_basis="current_state_proxy"`
  marks them; residual risk reported to `11`.
- **Post-signing value mutation (amended value, late complaints).** Under PIT, caught by
  strict-before-cutoff selection. Under the proxy, *cannot be observed* — mitigated by denylisting
  outcome fields and excluding grey-zone mutation-prone fields (e.g. `value.amount`) by default.
- **No signed contract.** Retained with null cutoff + `reached_signing=false`; current state is
  pre-signing, admitted fields taken from it; scope decision deferred, not silently dropped.
- **Multiple contracts / re-signings.** Default: earliest `dateSigned`; documented and revisited if
  `02`/`08` shows multi-contract tenders are common and material.
- **Field only ever observed at/after cutoff (PIT path).** Correctly excluded; logged in the coverage
  report.
- **Redacted/partial tenders (from `02`).** Treated as a distinct state: included with available
  pre-signing fields, missing-due-to-redaction flagged separately from genuinely-absent.
- **CPV only at item level; divergent item CPVs.** Item-level membership rule (any item CPV in the UF
  set) and derived "main CPV" centralized here and recorded in the manifest.
- **Clock-skew / equal timestamps at the boundary (PIT path).** Strict `<`; ties exactly at
  `dateSigned` treated as post-signing (conservative — exclude rather than risk leakage).

---

## 6. Verification & Definition of Done

This stage owns the **leakage invariant** — the single most important thing to test, because a leak
here is invisible in metrics and silently inflates them. The invariant now spans two regimes; both
must be asserted.

**Assertions (Definition of Done):**
- **PIT path — strict-before-cutoff selection:** given a tender whose snapshots straddle
  `contract.dateSigned`, the reconstructed value is the **last snapshot with `dateModified` strictly
  `<` cutoff**; a constructed post-signing value mutation must yield the *pre*-signing value. Tie
  exactly at `dateSigned` is treated as post-signing (excluded). Row tagged `pit_reconstructed`.
- **Proxy path — field admission:** given a tender with only a terminal (post-signing) snapshot,
  allowlisted fields are present, **no denylisted field (e.g. an `awards[]`/`contracts[]` outcome)
  ever appears**, grey-zone fields are excluded by default, and the row is tagged
  `current_state_proxy`. An invariant test sweeps the output and confirms no admitted column
  originates from a denylisted path.
- **Regime selection:** a tender with ≥1 pre-cutoff snapshot → `pit_reconstructed`; a tender with
  only post-cutoff snapshots → `current_state_proxy`; a no-signed-contract tender → retained with
  null `cutoff_date_signed`, `reached_signing=false`, admitted from current state, tagged
  `current_state_proxy`.
- **Item-level CPV population rule:** a tender is in-population iff **any** `items[].classification.id`
  is in the UF-funded set; `tender_main_cpv` = first item's CPV. (No tender-level `classification` —
  Stage 0.)
- **Manifest & reporting:** the allow/deny lists and the row count per `leakage_basis` are recorded
  in the manifest; the per-field coverage / residual-risk report is emitted.
- **Contract:** one row per in-scope tender; uniform schema across procedure types and regimes;
  `buyer_code` carried but marked not-a-feature.
- **Reproducibility:** byte-identical re-run on unchanged inputs + config.

**Test layers:** invariant (leakage, both regimes) + unit + contract.

**Done when:** milestone **M2** in doc `12` §5.

---

## 7. Implementation Plans (rework tracks)

Finding §9 forced the Stage 4 leakage strategy into three live tracks plus one ruled-out option. The
canonical *options summary and decision* live in `docs/findings.md` §9; this section holds the
*implementation detail* for the tracks that have one. Status at a glance:

| Track | Role | Status |
|---|---|---|
| **B** — current-state proxy + field admission | The committed build of this stage | **DONE (2026-06-24)** — 30 tests passing; `leakage_basis` column, allow/deny/grey lists in manifest |
| **D** — external OCDS export probe | Parallel recon; a PASS restores *true* PIT on existing data | **FAIL (2026-06-24)** — domain defunct; see `findings.md` §10. Option D closed. |
| **A** — forward crawler on Oracle Always-Free VM | Accrues genuine multi-snapshot history over time | **Exists in principle, deferred — not to be implemented yet** (§7.3) |
| **C** — per-tender revisions endpoint | — | **Ruled out** (§7.4) |

### 7.1 Option B — current-state proxy + field admission (COMMITTED)

This is how Stage 4 is built on existing data. The field admission lists themselves are canonical in
§3.6; this is the code-wiring plan that realises them. Executed **only after explicit approval**.

**B.1 — Prerequisite: fix the population-filter strings (§9 side finding).**
`config.ReconstructionConfig.procurement_method_types` currently holds Ukrainian UI labels; the API
returns English strings (e.g. `belowThreshold`, likely `aboveThresholdUA`). With the current defaults
the method filter matches nothing and Stage 4 returns 0 rows. First run the existing
`_log_field_distribution` against real raw data, read the logged distinct values, then set the
allowlist to the observed API strings. Nothing downstream is meaningful until this is done.

**B.2 — Wire the field admission lists into config.**
Add to `ReconstructionConfig` (serialised into the manifest for lineage) the allow / deny / grey-zone
lists defined in §3.6, with the canonical definition placed alongside `_SCALAR_FIELDS` in
`reconstruction.py`. Grey-zone default is **exclude**; an optional `admit_grey_with_flag` switch may
later admit them carrying a `leakage_risk` annotation (off by default).

**B.3 — Two-regime refactor of `_reconstruct_population` / `_pit_reconstruct`
(`src/pipeline/reconstruction.py`).**
- Compute `cutoff` from the current snapshot's `contracts[].dateSigned` (unchanged;
  `_earliest_contract_signed` already works on current state).
- `pre = [snapshots with dateModified strictly < cutoff]`.
- If `pre` non-empty → existing PIT path → tag `leakage_basis = "pit_reconstructed"` (unchanged code;
  rows upgrade automatically when forward-crawl/OCDS data arrives — see §3.3).
- If `pre` empty (already-signed-at-first-crawl — the common case) → **proxy path**: take values from
  the latest snapshot but **only for allowlisted fields**; drop denylisted; drop/flag grey-zone. Tag
  `leakage_basis = "current_state_proxy"`.
- `reached_signing=false` tenders (no contract): current state is genuinely pre-signing — admit
  allowlisted fields from it, still tagged `current_state_proxy` (immutability not provable).

**B.4 — Output & reporting.**
- Emit the `leakage_basis` column (§4).
- Manifest records the allow/deny lists used and the row count per `leakage_basis`.
- Extend `_log_field_coverage` into a residual-risk report (fields admitted vs denied, grey-zone
  decisions) so `11` can carry the leakage caveat.

**B.5 — Tests (`tests/pipeline/test_reconstruction.py`).**
- **Keep** the existing PIT tests — they exercise `pit_reconstructed` with synthetic multi-snapshot
  data and remain valid.
- **Add:** single-snapshot already-signed tender → `leakage_basis="current_state_proxy"`, allowlisted
  fields present, **a denylisted field (e.g. an `awards[]`/`contracts[]` outcome) never appears**;
  grey-zone field excluded by default; correct `leakage_basis` for the no-contract case; manifest
  carries the lists. **Invariant sweep:** no admitted column originates from a denylisted path.

**Files:** `src/pipeline/reconstruction.py`, `src/config.py`,
`tests/pipeline/test_reconstruction.py`. (Docs — this doc, `findings.md`, `CLAUDE.md` — already done.)
No Stage 5 change needed: `cutoff_date_signed` is still produced.

### 7.2 Option D — external OCDS export probe (PARALLEL RECON)

Goal: determine cheaply and definitively whether a public Prozorro OCDS export gives a **pre-signing
release per procurement covering 2023+** — which would restore true PIT on existing data and make
B's field-admission weakness moot. A throwaway script `scripts/probe_ocds_releases.py`, modeled on
`scripts/stage0_explore.py` (network lives in `scripts/`, never in `tests/`). Candidate source already
located: the OpenProcurement OCDS export (`ocds.prozorro.openprocurement.io` /
`api-docs.openprocurement.org`), `merged_with_extensions_{date}` release-packages, `from_date`
default `2016-01-01` (see `findings.md` §9, Option D row).

**D.1 — Confirm the source & ocid derivation.** Verify the host/endpoints respond; derive each
procurement's `ocid` from `tenderID` (fixtures carry both `id` and `tenderID`; OCDS ocid is typically
a fixed prefix + `tenderID`). Record HTTP status + body shape for each candidate path (enumerate as
guesses-to-verify, as §9 did for `/revisions`).

**D.2 — Inspect granularity (the decisive check).** For a known tender (from existing `data/raw/` or a
fixture), fetch its OCDS record/release package and record: does it contain **multiple versioned
releases**, or a single compiled current-state record? Which release `tag`s appear
(`tender`, `award`, `contract`, …)? Is there **≥1 release dated strictly before
`contract.dateSigned`**? Do the needed fields survive — `items[].classification` (CPV), `funders[]`
(UF signal), `value`, `procuringEntity`, `procurementMethodType`?

**D.3 — Coverage probe.** Date range (does it reach back to 2023, or earlier?), rough volume, auth
requirement, and fetch/download feasibility (rate, file sizes if bulk).

**D.4 — Decision criteria & next build.**
- **PASS → restore PIT on existing data.** Per-procurement history has ≥1 pre-signing release
  carrying the needed fields, covers 2023+, fetchable in bounded effort. Then build a new crawler —
  *feed-shaped OCDS API* ≈ 1–2 days reusing `feed_walker.crawl()` / `ApiClient` / `SnapshotWriter`
  (the §3.3 PIT path then activates on the multi-snapshot data); *bulk file dumps* ≈ 3–5 days
  (downloader + release-package parser + explode-to-snapshot-rows). The detailed build plan is
  written **after** the probe, once feed-vs-bulk is known.
- **FAIL → keep Option B.** Only compiled current-state records, no pre-signing release, coverage
  gaps, or infeasible volume/auth.
- Record the outcome + decision in `docs/findings.md` (new §10).

**Files:** `scripts/probe_ocds_releases.py` (throwaway), `docs/findings.md`.

### 7.3 Option A — forward crawler on Oracle Always-Free VM (EXISTS, DEFERRED — NOT TO BE IMPLEMENTED YET)

**Decided in principle, not on the near-term critical path, and not to be implemented in the current
round.** A free Oracle Cloud Always-Free VM ($0, persistent disk, cron) would run the *existing*
local-disk Parquet + SQLite crawler nearly as-is (no storage-layer rewrite) and accrue genuine
multi-snapshot history, so the `pit_reconstructed` regime (§3.3) grows over time with no code change.
There is **no runbook yet** — VM provisioning, deploy/secrets, cron schedule, disk sizing, and
restart/monitoring are an ops effort tracked separately. Do not start this until Option B is shipped
or it is explicitly approved.

### 7.4 Option C — per-tender revisions endpoint (RULED OUT)

`/revisions`, `/changes`, `/audit` return 404; `?opt_fields=revisions` is ignored; the saved tender
detail fixture carries no inline `revisions[]`. No per-tender change history is available. See
`findings.md` §9. No plan.
