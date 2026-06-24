# 10 — Stage 8: Model Training & SHAP-Driven Iterative Feature Search

---

## 1. Phase Objective & Scope

Train the violation-probability model on the temporal splits and run the iterative, SHAP-guided add/drop feature search, while handling class imbalance and the PU structure honestly. This stage *owns feature selection* (the iterative loop), which the generic draft mis-placed before feature engineering.

**In scope:** model family choice and rationale, imbalance/PU-aware training, the SHAP-driven selection loop, experiment tracking, and the trained-artefact contract.
**Out of scope:** feature construction (`08`), split definition (`09`), final metric reporting and memorization audit (`11`). Selection here uses validation metrics; the test set is *not touched* in this stage.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `09` splits (`train/val/test.parquet`, train-fitted encoders, manifest with positive rates) and the optional grouped split. **Inputs:** the active label mode from `07` (option 1 default), the deployment-framing question from `11` (ranked list vs binary flag) which informs the optimization objective.

---

## 3. Architectural & Technical Design

### 3.1 Model family

Gradient-boosted trees (XGBoost / LightGBM) are the primary model: tabular heterogeneous features, native handling of non-linearities and interactions, strong SHAP tooling via `TreeExplainer`, and native categorical/missing support in LightGBM. A Random Forest (`sklearn`) is available as a branch option via `model_family="random_forest"` — note it requires fully encoded numeric input and explicit imputation, unlike GBMs. A regularized linear baseline is trained alongside for sanity and interpretability contrast.

### 3.2 Imbalance + PU-aware training

Violations are rare *and* the negative class is contaminated (PU). Both are addressed:
- **Imbalance:** class weights / `scale_pos_weight` (preferred over naive oversampling, which can amplify the contaminated negatives); evaluate on PR-AUC and precision@k (`11`), not accuracy.
- **PU honesty:** the target is *P(SASU confirms a violation)* (per `07`), so the model is trained as a calibrated probability estimator for that observable event, not for unobservable "true violation." If the option-2 (monitored-only) label mode is selected, the negative class is clean and standard binary training applies — this is the cleaner experiment the spec earmarks.
- **Calibration:** because the intended use is ranking limited audit capacity, train with, and later check (`11`), probability calibration (isotonic/Platt on validation) so scores are usable as priorities.

### 3.3 SHAP-driven iterative feature search (the selection loop)

The loop the spec describes, made concrete and leakage-safe:

```
1. Train on TRAIN with current feature set.
2. Score VALIDATION; record PR-AUC / precision@k (NOT test).
3. Compute SHAP on a validation sample.
4. Inspect:
   - drop features with negligible SHAP + no domain rationale;
   - flag any single feature dominating (memorization smell -> investigate, esp. anything
     proxying buyer identity);
   - add candidate features from 08's backlog if a gap is evident.
5. Repeat until validation metric plateaus.
```

**Guardrails inside the loop:**
- The **test set is never used for selection** — only train (fit) and validation (decide). This preserves the test set as a genuine held-out estimate for `11`.
- A dominating-feature alarm: if one feature carries most SHAP mass, treat it as a memorization suspect (v1's failure mode) and check whether it is an identity proxy before keeping it.
- SHAP alone is insufficient for memorization detection (it can miss interaction-based memorization), so the grouped-buyer evaluation (`11`) is the required complement, not optional.

### 3.4 Experiment tracking

Each loop iteration logs: feature set, hyperparameters, validation metrics, SHAP summary, git SHA, split manifest reference. Lightweight (a local runs table / MLflow-optional) — enough to reconstruct why a feature set was chosen, without standing up infrastructure (anti-scope-creep).

---

## 4. Downstream Readiness (Data Contract Output)

Produces `models/{run_id}/`:

| artefact | content |
|---|---|
| `model.{bin}` | trained estimator |
| `feature_set.json` | final selected features + encoding refs |
| `shap/` | SHAP values/summary on validation |
| `calibration.json` | calibrator fit on validation |
| `train_manifest.json` | hyperparams, validation metrics, split ref, git SHA, label mode |

Guarantees: the test set was untouched during training/selection; the final feature set is recorded with its provenance; calibration is available; label mode (option 1/2) is stamped. `11` consumes these for held-out evaluation and the memorization audit.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Model memorizes via a sneaky identity proxy.** Dominating-feature SHAP alarm + mandatory grouped-buyer audit in `11`; suspect features removed and re-evaluated.
- **Selection overfits to validation.** Test set quarantined from the loop; if validation/test diverge in `11`, the loop was over-tuned and is rolled back to a simpler feature set.
- **Imbalance makes training degenerate to all-negative.** Class weighting + PR-AUC/precision@k objective; accuracy explicitly not used.
- **Contaminated negatives bias the boundary.** Option-2 mode available for a clean-label comparison; framing kept honest so results aren't over-claimed.
- **Poor calibration despite good ranking.** Isotonic/Platt on validation; if calibration is intrinsically unstable (small positives), `11` reports ranking metrics and defers a fixed threshold (which is the deployment-framing decision anyway).
- **Non-reproducible runs.** Fixed seeds, logged configs, split-manifest references; a run is reconstructable from its `train_manifest.json`.

---

## 6. Verification & Definition of Done

The DoD here protects **selection integrity** (the test set stays held-out) and arms the first half of the memorization audit (the SHAP dominance alarm). Not yet implemented: assertions are written now as `@pytest.mark.skip` contract tests (doc `12` §6).

**Assertions (Definition of Done):**
- **Test set quarantined:** the SHAP-driven selection loop uses only train (fit) and validation (decide); an assertion confirms the test split is never read during training/selection.
- **Dominating-feature alarm:** when one feature carries most of the SHAP mass, the run flags it as a memorization suspect (v1's failure mode) for the `11` audit — verified on a synthetic case where one feature dominates.
- **Imbalance handling:** class weighting / PR-AUC-style objective is used; accuracy is explicitly not the objective and an all-negative degenerate model is rejected.
- **Reproducibility:** fixed seeds; the run is reconstructable from `train_manifest.json` (config hash, split references, selected features).
- **SHAP is necessary-not-sufficient:** the doc/test record that interaction-based memorization can evade SHAP, so the grouped-buyer gate in `11` is mandatory, not optional.

**Test layers:** unit + selection-integrity invariant; feeds the evaluation gate in `11`.

**Done when:** milestone **M4** in doc `12` §5.
