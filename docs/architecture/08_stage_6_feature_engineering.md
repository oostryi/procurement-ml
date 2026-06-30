# 08 — Stage 6: Feature Engineering

---

## 1. Phase Objective & Scope

Derive the model feature matrix from the labeled base table: the explicit Ukraine-Facility funding flag, a **time-aware, leakage-safe** buyer reputation feature (the fix for v1's memorization failure), and deterministic transforms of the observed pre-signing fields. Every feature must be computable from information available strictly before the tender's decision time.

**In scope:** deterministic feature construction, the UF flag (from the tender's `funders[]` array — no plan join, per `02`), the as-of reputation aggregate, categorical handling that avoids buyer-ID memorization, and the feature schema contract.
**Out of scope:** feature *selection* (that is the iterative SHAP loop in `10`), model code, splits (`09`). This stage produces the full candidate feature set; selection happens later.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `07` labeled base table (`tender_id`, `violation`, `monitoring_status`, `label_asof`, `cutoff_date_signed`, `buyer_code`, observed pre-signing fields, `tender_main_cpv`, item-level CPVs). For the UF flag: the tender's **`funders[]`** array (the confirmed UF signal per `02` — *no* plan→tender join). For reputation: the per-tender resolved labels with their `conclusion.datePublished` (label-time), from `07`/`05`.

---

## 3. Architectural & Technical Design

### 3.1 Ukraine-Facility / external-funding flag

`02` overturned the spec's assumption: the funding signal is **not** a "Plan of Ukraine" block on the plan object — it is a **`funders[]` array on the *tender* object** (each entry carries `name_en` and `identifier.{scheme,id}`). The feature is built by reading `funders[]` directly off the (leakage-safe) tender — **no plan→tender join**.

**UF identifier confirmed (2026-06-29, `findings.md` §4):** Ukraine Facility = `scheme: "XM-DAC"`, `id: "55000"`. Detection: `any(f["identifier"]["scheme"] == "XM-DAC" and f["identifier"]["id"] == "55000" for f in funders)`.

The feature is a **three-value integer** `uf_flag`, not a bool, because "pre-UF era" and "UF era, not funded" are meaningfully different states:

| value | meaning |
|-------|---------|
| `0` | Tender signed before June 2024 — UF programme did not exist; absence of `XM-DAC/55000` is uninformative |
| `1` | Tender signed June 2024 or later, not UF-funded — confirmed absence in the UF era |
| `2` | Tender signed June 2024 or later, UF-funded (`XM-DAC/55000` present) |

Using NaN for the pre-era state is avoided: XGBoost treats NaN as missing and learns an opaque default-split direction, which obscures the three-way distinction in SHAP output. An explicit integer gives a clean ordinal structure and fully interpretable SHAP effects.

The June 2024 boundary is the UF programme start; the mandatory-field requirement (~September 2024) and the SASU frantic-monitoring period (to December 2024) are handled separately by Stage 7's training-window exclusion — not by this encoding.

### 3.2 Time-aware buyer reputation (the memorization fix — stricter than "prior procurements")

v1 failed by using raw buyer identity (~30k codes) as a shortcut. Raw `buyer_code` is therefore **excluded from the model entirely.** Reputation re-enters only as a rolling aggregate — but with a constraint sharper than the spec's "procurements prior to the current one":

> The buyer's historical violation rate, as known **at the current tender's decision time**, may use only monitorings whose **conclusion was published strictly before** the current tender's reference timestamp (its `cutoff_date_signed`, or tender publication date if preferred).

This is the key subtlety. A prior tender's *violation label does not exist* until its monitoring concluded — typically months later. Aggregating by *tender start time* would let a label that wasn't knowable yet leak backward in time. The aggregate must be an **as-of join on label-publication time**, not tender time:

```
buyer_violation_rate_asof(tender T, buyer B) =
    ( # monitorings for B resolved-positive with conclusion.datePublished < T.ref_time )
  / ( # monitorings for B resolved (positive or clean) with conclusion.datePublished < T.ref_time )
```

with a **minimum-observations floor** (default N=5): if the buyer has fewer than N prior resolved monitorings, `buyer_violation_rate_asof` falls back to the global violation prior rather than the buyer-specific rate. This prevents a single past violation on a low-history buyer from dominating the feature. `buyer_prior_resolved_count` is always emitted so the model can further discount low-support rates, and N is a config parameter to revisit after the full crawl. Computed via DuckDB window/as-of logic over the labeled data. Because it is purely a function of past *resolved* labels, it carries reputation's predictive value **without being a stand-in for buyer identity** — two different buyers with the same history get the same feature value.

**Note on train/test interaction:** this as-of computation must also respect split boundaries — see `09`. The aggregate is computed on the timeline, but `09` verifies no test-period label contributes to any training-row feature.

### 3.3 Deterministic transforms of observed fields

All from the leakage-safe pre-signing fields in `06`:
- Numeric: expected `value.amount` (log-scaled), normalised by CPV-group medians; number of items/lots; tender duration windows.
- Procedure/category: `procurementMethodType`, `mainProcurementCategory` — one-hot or target-free encoding (no buyer leakage).
- CPV: the derived "main" CPV (first item's `classification.id`, per `06`) and item-level CPVs at division/group granularity (not the raw code, to control cardinality) as categorical features — `02` confirmed CPV is item-sourced only.
- Competition signals available pre-signing (e.g. number of bids/tenderers *if* observed strictly before signing — `06` guarantees the cutoff).
- Calendar features from tender publication (month/quarter) — but **not** used to encode the train/test gap.

All transforms are pure functions (fixed, no fitted state that could leak across split) except encoders that must be **fit on train only** — that fitting is deferred to `09`/`10` where the split exists; this stage emits the pre-encoding deterministic columns plus a declared encoding plan.

### 3.4 Categorical strategy (anti-memorization)

No raw buyer code. No supplier identity as a high-cardinality categorical. CPV reduced to division/group level. Any encoder that uses the target (e.g. target encoding) is **out-of-fold + as-of** or avoided, since naive target encoding reintroduces exactly the identity-memorization leak through the back door.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/derived/feature_matrix.parquet` + manifest: one row per tender, declared feature schema:

| group | columns (illustrative) |
|---|---|
| target/meta | `violation`, `monitoring_status`, `label_asof`, `immature_label`, `ref_time` |
| UF | `uf_flag` (0/1/2 integer — see §3.1) |
| reputation | `buyer_violation_rate_asof`, `buyer_prior_resolved_count` |
| value | `log_expected_value`, `value_vs_cpv_median`, `currency` |
| procedure | `procurement_method_type`, `main_category` |
| cpv | `cpv_division`, `cpv_group`, `item_cpv_*` |
| competition | pre-signing bid/tenderer counts (cutoff-guaranteed) |
| calendar | `pub_month`, `pub_quarter` |

Guarantees: **no feature uses post-cutoff information**; **no raw buyer/supplier identity**; reputation is as-of label-publication time; encoders requiring fit are declared but not yet fit (left to `09`/`10`). `09` consumes this to build splits.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Reputation leakage via tender-time instead of label-time.** Mitigated by the as-of-on-conclusion-date definition (§3.2). This is the central correctness property of the stage.
- **Cold-start buyers (no prior resolved monitorings).** `buyer_violation_rate_asof` is smoothed toward the global prior; `buyer_prior_resolved_count=0` lets the model down-weight it. No raw ID fallback.
- **`uf_flag` pre-era boundary (June 2024).** Tenders before June 2024 get `uf_flag=0`; those after get `1` or `2` based on `XM-DAC/55000` presence. The boundary is a hard date, not inferred from the data — if the programme start date is revised, this constant must be updated. `11` should check SHAP stability across the boundary.
- **Target encoding reintroduces memorization.** Avoided / strictly out-of-fold + as-of.
- **High-cardinality CPV.** Reduced to division/group; raw CPV retained only for population logic (`06`), not as a 9000-way categorical.
- **Encoder fit leaking across split.** Prevented by deferring all fitted encoders to train-only fitting in `09`/`10`; this stage emits only deterministic, fit-free columns plus an encoding plan.
- **Feature only sparsely observed pre-signing.** Per-feature coverage (from `06`) is checked; features below a coverage floor are flagged for the `10` selection loop rather than silently imputed into noise.

---

## 6. Verification & Definition of Done

This stage carries half of the **buyer-memorization guard** (the other half is the grouped split in `09`/`11`): no raw identity, and reputation as-of *label-publication* time. Not yet implemented: assertions are written now as `@pytest.mark.skip` contract tests (doc `12` §6).

**Assertions (Definition of Done):**
- **No raw identity in the feature schema:** `buyer_code`/supplier codes are absent from `feature_matrix.parquet`; an explicit assertion over the column list fails if one reappears.
- **Reputation is label-time as-of:** `buyer_violation_rate_asof` uses only monitorings whose `conclusion.datePublished` is **strictly before** the tender's `ref_time`. A constructed case with a monitoring concluded after `ref_time` must not affect the value — this is the stage's central correctness property.
- **Cold-start handling:** a buyer with no prior resolved monitorings gets the smoothed global prior and `buyer_prior_resolved_count=0`; never a raw-ID fallback.
- **No post-cutoff information:** every feature is derived from `06`'s pre-signing fields; per-feature coverage (from `06`) is respected and below-floor features are flagged, not imputed.
- **Fit-free output:** only deterministic columns are emitted; all fitted encoders are deferred to train-only fitting in `09`/`10` (the matrix carries an encoding plan, not fitted state).
- **`uf_flag` encoding:** three-value integer (0/1/2) with confirmed identifier `XM-DAC/55000`. Fixture `tests/fixtures/tender_signed_with_funders.json` updated to real production structure (2026-06-29).

**Test layers:** invariant (reputation as-of, no identity) + unit + contract.

**Done when:** milestone **M3** in doc `12` §5.
