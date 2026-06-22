# 11 — Stage 9: Evaluation, Validation & Memorization Audit

**Definition of done lives here.** This stage decides whether the model is good *and* whether it is good for the right reasons.

---

## 1. Phase Objective & Scope

Produce the held-out evaluation on the quarantined test set, audit for buyer memorization (v1's failure), and report results with the honest framing the PU labeling and CPV-restricted population demand. Defer the fixed decision threshold to the deployment framing rather than baking one in prematurely.

**In scope:** the metric suite, label-maturity-aware reporting, the grouped-by-buyer memorization audit, calibration assessment, the UF-effect and population caveats, and the deployment-framing-dependent threshold.
**Out of scope:** training/selection (`10`) — the test set must not feed back into model choice. This stage *reports*; it does not tune.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `10` trained model + calibrator + final feature set; `09` test split (temporal) and grouped-buyer split, both with manifests carrying positive rates and maturity shares; `07` `monitoring_status`/`label_asof` for slicing. **Inputs:** the deployment-framing decision (binary flag vs ranked list), which sets which metric is headline and whether a threshold is fixed at all.

---

## 3. Architectural & Technical Design

### 3.1 Metric suite (beyond precision/recall/F1)

Start from your precision/recall/F1, but lead with threshold-independent and capacity-aware metrics, because the intended use is *extending limited audit capacity*:
- **PR-AUC** — primary headline; threshold-independent and appropriate under heavy imbalance (far more informative than ROC-AUC when positives are rare).
- **Precision@k / decile lift** — directly models "if SASU can audit k procurements, how many violations does the model surface vs random/current targeting?" This is the metric that maps to the project's actual value proposition.
- **Calibration** (reliability curve, Brier) — needed if scores are used as priorities.
- **Precision/recall/F1** at a *reported* operating point, clearly marked as illustrative until the threshold is fixed by deployment framing.

### 3.2 Label-maturity-aware reporting (honest test metrics)

The test window (2026 Q1) is the least label-mature slice (`07`/`09`). Therefore:
- Report **positive-rate-by-maturity** and the test window's `immature_label` share alongside every headline metric.
- Caveat all test metrics with the `label_asof` date: they estimate *P(SASU-confirmed violation as known by `asof`)*, which on recent data undercounts violations not yet monitored.
- If maturity is too low (decision from `09`'s slide-back option), report on the slid-back window instead and say so.

This converts a hidden bias into a stated, bounded caveat — and answers, with evidence, whether the recent test window was even the right choice.

### 3.3 Memorization audit (the v1 post-mortem made into a test)

Two complementary checks, because neither alone is sufficient:
1. **SHAP inspection** (from `10`) — is any single feature dominating? Is anything an identity proxy?
2. **Grouped-by-buyer evaluation** — score the model on the held-out-buyers split (`09`). A large drop from the temporal-split performance means the model leaned on buyer-specific signal and does **not** generalize to unseen buyers — exactly v1's failure, which SHAP can miss when memorization hides in interactions. Per your spec this is the cheap, decisive sanity check; here it is a required gate before claiming generalization.

Reputation feature specifically: confirm `buyer_violation_rate_asof` behaves as a *generalizable* signal (similar histories → similar scores across different buyers) rather than a de-facto buyer lookup, by checking performance holds on unseen buyers.

### 3.4 Threshold deferral → deployment framing

Do **not** fix a decision threshold before the deployment framing is settled:
- **Binary flag** deployment → choose a threshold from the precision/recall trade-off at SASU's tolerated false-positive cost.
- **Ranked list for limited capacity** (the more likely framing given the motivation) → no fixed threshold; deliver a ranking and report precision@k / lift at plausible capacity levels.

The threshold choice *follows from* the framing, per your spec; this stage presents the trade-off curves so the framing decision is informed, rather than presupposing one.

### 3.5 Population & UF caveats (required in every headline)

- All claims apply to the **item-CPV-restricted, UF-funded-CPV population** (`06` — membership is "any item CPV in the UF-funded set", since `02` confirmed CPV is item-level only), not all Ukrainian procurement — stated explicitly with every metric.
- `uf_funded` is an interim `len(funders)>0` proxy until `02`'s follow-up pins the exact Ukraine-Facility funder `scheme`/`id` (`08`); check UF-effect stability across the programme-introduction boundary and caveat any UF-funding signal that could be confounded with the pre/post-programme regime change or with the broader "externally funded" proxy.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `reports/{run_id}/evaluation.md` + machine-readable `metrics.json`:

| section | content |
|---|---|
| headline | PR-AUC, precision@k / lift, with population + `label_asof` caveats |
| maturity | positive-rate-by-maturity, test immature share, window-scheme used |
| memorization | temporal-vs-grouped performance delta, SHAP dominance check, verdict |
| calibration | reliability curve, Brier |
| operating points | precision/recall/F1 at candidate thresholds (illustrative) |
| framing | trade-off curves for binary-flag vs ranked-list deployment |
| caveats | CPV-population scope, UF retroactivity, PU framing |

This closes the loop and provides the evidence to settle the remaining open questions (window scheme, labeling option, deployment framing, threshold).

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Good temporal metrics, large grouped-buyer drop.** The model memorized; verdict fails the generalization gate. Action: revisit features in `10` (likely a reputation/identity proxy), don't ship.
- **Test metrics flattered or deflated by censoring.** Maturity reporting + `label_asof` caveat + slide-back option make the effect explicit and bounded.
- **High PR-AUC but poor calibration.** Fine for ranked-list deployment (ranking is what matters); calibrate before any binary-flag use.
- **Reported F1 over-interpreted as "the" performance.** Mitigation: F1 is explicitly illustrative-only until threshold is fixed by framing; PR-AUC/precision@k lead.
- **UF effect confounded by non-retroactive population.** Boundary-stability check + explicit caveat; UF signal not claimed where the regime change confounds it.
- **Population overreach in communication.** Every headline metric carries the CPV-restricted-population caveat by construction of the report template — the scope statement is not optional.
- **Sensitive-domain note.** Outputs flag procurements for possible audit; framing as *P(SASU would investigate and confirm)* (not "is corrupt") is required wording in the report to avoid over-claiming about named entities.

---

## 6. Verification & Definition of Done

This stage *is* the project's definition of done: it decides whether the model is good **and good for the right reasons**. Its central gate is the **grouped-buyer generalization test** — the v1 failure made into a pass/fail check. Not yet implemented: assertions are written now as `@pytest.mark.skip` contract tests (doc `12` §6).

**Assertions (Definition of Done):**
- **Generalization gate (blocking):** the grouped-by-buyer score is compared to the temporal-split score; a drop beyond the agreed tolerance **fails the gate — do not ship** (the model memorized buyer identity). This is the required complement to SHAP, which can miss interaction-based memorization.
- **Two-pronged memorization audit reported:** both the SHAP-dominance finding (from `10`) and the grouped-buyer drop appear in the report; neither alone is sufficient.
- **Metric suite:** PR-AUC is the headline, precision@k / decile lift the operating metric; F1 is labelled illustrative-only until a threshold is fixed.
- **Maturity-aware metrics:** positive-rate-by-maturity is reported alongside every headline number; all test metrics carry the explicit `label_asof` caveat, and the slid-back window is used if Q1-2026 maturity is too low.
- **Population caveat is structural:** every headline metric carries the CPV-restricted-population disclaimer by construction of the report template.
- **Required framing wording:** the report states the target as *P(SASU would investigate and confirm a violation)*, never "is corrupt".

**Test layers:** evaluation gate (against held-out temporal + grouped-buyer splits) + report-contract assertions on `evaluation.md` / `metrics.json`.

**Done when:** milestone **M4** in doc `12` §5 — the generalization gate passes and the report carries the maturity + population caveats.
