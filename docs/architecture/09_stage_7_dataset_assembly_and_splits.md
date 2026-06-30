# 09 — Stage 7: Dataset Assembly & Temporal Splits

---

## 1. Phase Objective & Scope

Assemble the final modelling matrices by applying temporal train/validation/test splits, fitting train-only encoders, and producing the grouped-by-buyer split as a first-class evaluation mode. This stage is isolated from feature *construction* (`08`) because the split boundary is where the subtlest leakage hides, and concentrating the leakage guarantees in one auditable place is worth a dedicated stage.

**In scope:** temporal window definition (incl. the deliberate gap), label-maturity-aware test design, train-only encoder fitting, the grouped-buyer split, and the versioned split manifest.
**Out of scope:** model training/selection (`10`), metrics (`11`), feature derivation (`08`).

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `08` feature matrix (one row per tender; deterministic features + declared-but-unfitted encoders; `violation`, `monitoring_status`, `label_asof`, `immature_label`, `ref_time`, `buyer_code` carried for grouping only). **Inputs:** `02`'s label-lag distribution (informs maturity-aware test design and the open question about sliding windows).

---

## 3. Architectural & Technical Design

### 3.1 Temporal split windows

Start from v1's design and revisit per your open question:
- **Train:** 2023-01 → 2024-05 **and** 2025-01 → 2025-09
- **Deliberate training gap (excluded from training):** 2024-06 → 2024-12 — the UF-introduction period when SASU was reactively mapping affected procurements; judged non-representative of steady state. Excluding it from *training* is sound; it may still be reported on separately in `11` as a stress slice.
- **Grey zone (excluded from all splits):** 2025-10-01 → 2025-10-30 — 30-day buffer (`gap_days=30`) between training and validation. Rows in this window are discarded to prevent temporal leakage from features (e.g. reputation) that aggregate over recent history.
- **Validation:** 2025-10-31 → 2025-12-31
- **Test:** 2026-01 → 2026-03

Splitting is by tender `ref_time` (decision time), not fetch time. Strictly temporal: no shuffling across the boundary.

### 3.2 Label-maturity-aware test design (the addition)

The test window (2026 Q1) is structurally the **least label-mature** slice — monitorings lag tenders (`02`'s distribution), so its observed positive rate is suppressed by right-censoring. Two guards:

1. **Report, don't hide:** the split manifest records positive-rate and `immature_label` share per split. `11` is required to caveat test metrics with the test-window label-maturity.
2. **Sliding option (your open question, now decidable):** if `02`'s lag distribution shows Q1-2026 maturity is too low to be meaningful, slide all windows back so the test window has had enough time to accumulate monitorings, trading recency for label reliability. The manifest records which window scheme was used so results are comparable across choices.

This directly answers your checklist item "keep v1's calendar windows or extend them": the decision is *data-driven from `02`*, not arbitrary.

### 3.3 Train-only encoder fitting (leakage control)

Any encoder with fitted state (scalers, category vocabularies, smoothed encodings) is **fit on the training rows only**, then applied to validation/test. The as-of reputation feature from `08` is additionally re-verified here: no monitoring with `conclusion.datePublished` inside the validation/test period may contribute to any training row's reputation value, and vice versa. This is the second half of the reputation-leakage guarantee (the first half being label-time aggregation in `08`).

### 3.4 Grouped-by-buyer split (first-class, not afterthought)

Per the memorization concern, build a parallel **grouped split** where entire buyers are held out of training, so the test set contains only unseen buyers. This is the actual generalization test: SHAP can miss memorization that lives in feature interactions, so a grouped-split performance drop is the diagnostic that a single-feature SHAP scan would not reveal. It is produced here as a switchable split mode and consumed by `11`'s memorization audit. (Per spec it is a sanity check, not the primary split — so it is *available on demand*, run once results look promising, cheaply.)

### 3.5 Class imbalance handling (2026-06-29 decision)

**Do not resample the training distribution.** The violation label is imbalanced (most tenders are not violations), but resampling to equalise classes distorts the distribution the model will face in production and produces miscalibrated probabilities. Instead:

- **XGBoost `scale_pos_weight`** = `n_negatives / n_positives` — applied at training time (`10`), not here. This reweights the loss internally without touching the data.
- **This stage records the positive rate per split** in the manifest so `10` can compute `scale_pos_weight` from it directly.

The UF/non-UF imbalance within the feature space is a separate concern and is not addressed by resampling. If the 200k-row MVP crawl yields too few UF rows for the model to learn UF-specific patterns, that is documented as a known MVP limitation and evaluated explicitly in `11` (UF-only slice metrics).

### 3.6 Versioned split manifest

Each split set is written with a manifest recording: window scheme, `label_asof`, per-split row counts and positive rates, maturity shares, the fitted-encoder fingerprints, the git SHA and config hash. Re-running with identical inputs reproduces identical splits (sorted, seeded).

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/derived/splits/{train,val,test}.parquet` (temporal scheme) and an optional `splits_grouped/` set, each with:

| artefact | content |
|---|---|
| `train/val/test.parquet` | encoded feature matrices, split by `ref_time` |
| `encoders/` | train-fitted encoder state (applied to val/test) |
| `split_manifest.json` | window scheme, asof, counts, positive rates (used by `10` for `scale_pos_weight`), maturity shares, fingerprints |

Guarantees: strictly temporal split (no cross-boundary leakage); encoders fit on train only; reputation feature verified split-safe; grouped-buyer split available; everything reproducible from the manifest. `10` trains on these; `11` evaluates and runs the grouped audit.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Test window too immature to trust.** Detected via maturity shares; mitigated by the slide-back option (§3.2), decision recorded in manifest.
- **Encoder fit leaks val/test statistics into train.** Prevented by train-only fitting; verified by asserting encoders never see val/test rows.
- **Reputation feature leaks across the temporal boundary.** Double-guarded: label-time aggregation (`08`) + split-boundary verification (§3.3).
- **Buyer appears in both grouped-split sides.** Prevented by partitioning on `buyer_code` at the group level; assertion that train/test buyer sets are disjoint.
- **Severe class imbalance within a split (few positives in test).** Surfaced in manifest positive rates; `11` chooses imbalance-robust metrics (PR-AUC, precision@k) accordingly; may motivate the slide-back.
- **Gap period leaks via a feature that spans it (e.g. reputation computed through the gap).** Reputation uses label-publication time continuously, which is correct; but `11` reports gap-period behaviour separately so any contamination is visible.

---

## 6. Verification & Definition of Done

This stage owns the **encoder-train-only** and **buyer-disjointness** invariants — the primary generalization test against memorization. Not yet implemented: assertions are written now as `@pytest.mark.skip` contract tests (doc `12` §6).

**Assertions (Definition of Done):**
- **Encoders fit on train rows only:** any encoder with fitted state (scalers, vocabularies, smoothed encodings) is fit on train and applied to val/test; asserted by confirming the fitter never sees val/test rows.
- **Buyer-disjoint grouped split:** the train and held-out-buyer test sets share **no** `buyer_code`; asserted as set-disjointness. This split is the primary memorization probe for `11`.
- **Temporal ordering with gap:** `train_end < val_start` and `(val_start − train_end).days ≥ gap_days` are both enforced (asserted in `_verify_boundaries`). Config defaults: `train_end="2025-09-30"`, `val_start="2025-10-31"`, `gap_days=30` — the 30 days Oct 1–30 form the grey zone, excluded from all splits. To change the buffer width, update both `gap_days` and `val_start` together.
- **No reputation leak across the boundary:** no monitoring with `conclusion.datePublished` inside the val/test period contributes to any *training* row's reputation value (double-guard with `08`).
- **Maturity reporting:** positive-rate and `immature_label` share are recorded per split in the manifest; if the test window is too immature, the slide-back decision is applied and recorded.
- **Reproducibility:** identical splits under a fixed `random_seed`.

**Test layers:** invariant (encoder-train-only, buyer-disjoint, boundary) + unit.

**Done when:** milestone **M3** in doc `12` §5.
