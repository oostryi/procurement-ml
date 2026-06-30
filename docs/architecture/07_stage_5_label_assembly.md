# 07 — Stage 5: Label Assembly (PU-Aware)

**The single highest-risk stage.** Gets its own document because mislabeling silently determines what the model actually learns.

---

## 1. Phase Objective & Scope

Join monitoring conclusions onto the leakage-safe base table and construct the supervised target, with explicit handling of the Positive-Unlabeled (PU) structure and label-maturity (right-censoring). Make the framing honest and load-bearing: the target is *P(SASU investigates and confirms a violation)*, not an unobservable "true violation."

**In scope:** the monitoring-status→label mapping, the join, the never-monitored vs monitored-clean distinction, a label-maturity (`label_asof`) model, and a switchable label mode (option-1 ↔ option-2).
**Out of scope:** features (`08`), splits (`09`), metric choice (`11`). This stage only produces the target column(s) and the columns needed to reason about label quality.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** `06` base table (one row per in-scope tender, with `tender_id`, `cutoff_date_signed`, `buyer_code`) and `05` raw monitoring snapshots (status trajectory, `conclusion.violationOccurred`, `conclusion.violationType`, `conclusion.datePublished`, the `tender_id` linkage field). **Inputs:** the monitoring status semantics and the linkage field name (`tender_id`), both confirmed in `02`.

---

## 3. Architectural & Technical Design

### 3.1 Status → label resolution

Each monitoring's *resolved* status determines its contribution. Using the confirmed lifecycle:

```
positive  (violation found)  : status in {addressed, completed}
negative  (monitored-clean)  : status in {declined, closed}
censored  (not yet resolved) : status in {active, draft}
ambiguous                    : status in {stopped, cancelled}   -> excluded from supervised set
```

A tender may have multiple monitorings; resolution precedence: **any resolved-positive ⇒ positive**; else any resolved-negative ⇒ monitored-clean; else censored. `02` confirmed the `conclusion` block carries `violationOccurred` (bool) and `violationType` (array), which align with the terminal status (`addressed`/`completed` ⇒ `violationOccurred=true`); both are retained as corroboration, but **status remains authoritative** for the binary target to avoid status/conclusion disagreement ambiguity.

### 3.2 The three populations and the target

```
violation = 1  : tender has a resolved-positive monitoring
violation = 0  : tender is monitored-clean  OR  never monitored      (option 1, default)
monitoring_status ∈ {monitored_violation, monitored_clean, never_monitored, censored, ambiguous}
```

`monitoring_status` is a **first-class column**, not just an intermediate — it is what makes option 2 a config flag rather than a rewrite, and what `11` uses to slice metrics.

**Why option 1 by default (per spec, made explicit):** it is the cheapest coherent framing and keeps the full dataset. The cost — the "negative" class mixes true negatives with undetected violations (PU contamination) — is made honest by *naming the target accurately* and by the metric/deployment choices downstream. The model is allowed to learn "what SASU confirms," and `11` reports against that, not against an unobservable truth.

### 3.3 Label maturity / right-censoring (the addition your spec leaves open)

"Never monitored ⇒ 0" is **not stationary in time.** A monitoring is published well after the tender (`02` confirmed `conclusion.datePublished` is the publication anchor; its lag distribution is computed from crawled data). So a recent tender labelled `never_monitored` may simply be *not yet monitored*, not cleared. Two mechanisms:

1. **`label_asof` timestamp.** Every label is stamped with the monitoring-snapshot date it was computed from. Labels are a function of *what was known by* `label_asof`, never of future monitorings. This makes the label reproducible and prevents future-monitoring leakage into past tenders.
2. **Maturity flag.** Each tender gets `label_maturity_days = label_asof − cutoff_date_signed`. Tenders whose maturity is below the bulk of `02`'s observed lag distribution are flagged `immature_label=true`. `09` uses this to reason about the most-recent test window (which is structurally the least mature) and `11` reports positive-rate-by-maturity so a metric shift can be attributed to censoring rather than model skill.

### 3.4 Switchable label mode

```python
class LabelConfig:
    mode: Literal["option1_all_unmonitored_negative",
                  "option2_monitored_only"] = "option1_..."
    asof: date                      # label snapshot date
    immature_threshold_days: int    # from 02's lag distribution
```

`option2_monitored_only` restricts the supervised set to `monitoring_status ∈ {monitored_violation, monitored_clean}` — clean labels, smaller dataset. Per the decision in the spec, ship option 1; flip to option 2 as the follow-up experiment once `02` reveals real monitored volume. One flag, identical downstream contract.

**Both options must be run and compared in Stage 9 (2026-06-29 decision).** Option 1's PU contamination (undetected violations labelled negative) and option 2's selection bias (SASU targets suspicious tenders, so "monitored-clean" is not a random negative) pull in opposite directions. Neither is correct in isolation. `11` is required to train and evaluate under both modes and report the metric sensitivity — not pick one and present it as ground truth. The option-1 model is the primary deliverable; the option-2 comparison is an honesty check.

---

## 4. Downstream Readiness (Data Contract Output)

Produces `data/derived/labeled_base_table.parquet` + manifest: the `06` base table plus:

| column | meaning |
|---|---|
| `violation` | target (per active label mode) |
| `monitoring_status` | {monitored_violation, monitored_clean, never_monitored, censored, ambiguous} |
| `violation_types` | retained JSON array string (optional multi-label analysis) |
| `label_asof` | snapshot date the label was computed from |
| `label_maturity_days` | `label_asof − cutoff_date_signed` |
| `immature_label` | bool |
| `conclusion_date_published` | ISO8601 string; earliest positive conclusion date for violations, latest negative for clean, None otherwise — consumed by Stage 6 for the reputation as-of join |

Guarantees: target is reproducible from `label_asof` (no future leakage); the PU structure is explicit and sliceable; option 2 is reachable without schema change. `08` adds features onto this; `09` uses `monitoring_status`/maturity for split design; `11` uses them for honest reporting.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **PU contamination teaches "SASU targeting" not "violation."** Mitigation: honest target naming + grouped/maturity-sliced evaluation in `11` + the option-2 fallback. The model is never claimed to detect unobservable truth.
- **Recent tenders mislabelled negative by censoring.** Mitigation: `label_asof` + `immature_label`; `09` may slide the test window back (your open question) if Q1-2026 maturity is too low.
- **Tender with conflicting monitorings.** Precedence rule (§3.1): any resolved-positive wins.
- **Status says clean but `violationType` non-empty (or vice versa).** Status authoritative for the binary label; discrepancy logged and counted (a high discrepancy rate is a data-quality signal worth surfacing to `11`).
- **Monitoring links to a tender outside scope.** Left-join; unmatched monitorings counted, not dropped silently — a spike flags a linkage-field or scope bug from `05`/`06`.
- **Extreme class imbalance once restricted to UF-CPV.** Surfaced here as the positive rate in the manifest; handled modelling-side in `10`, evaluation-side in `11`.
- **Label changes if re-run later (a monitoring resolved since).** Expected and correct — that is what `label_asof` versions. Two runs with different `asof` are *different, both-valid* label sets; the manifest records which.

---

## 6. Verification & Definition of Done

The highest-risk stage: mislabeling silently determines what the model learns. Its DoD pins the **status→label mapping** and the **label-maturity** invariant. Not yet implemented: assertions are written now as `@pytest.mark.skip` contract tests (doc `12` §6).

**Assertions (Definition of Done):**
- **Status → label mapping** is exactly: `{addressed, completed}` → `violation=1`; `{declined, closed}` → `violation=0`; `{active, draft}` → censored (`immature_label=true`); `{stopped, cancelled}` → excluded from the supervised set. Driven by the real `monitoring_addressed`/`monitoring_declined` fixtures.
- **Label-time honesty:** every label is stamped with `label_asof` and is a function only of monitorings known by that date; no future monitoring contributes. Recomputing at the same `asof` reproduces the label set.
- **Maturity flag:** `label_maturity_days = label_asof − cutoff_date_signed`; `immature_label` is set below the Stage 0 lag threshold.
- **Conflict precedence:** a tender with conflicting monitorings resolves to **any-resolved-positive-wins**.
- **Status/`violationType` disagreement** is logged and counted (status authoritative); a high discrepancy rate is surfaced to `11`.
- **Unmatched monitorings** (link to out-of-scope tender) are counted, not dropped silently.
- **PU switch:** option-2 (monitored-only) is reachable via the `mode` flag with no schema change; positive rate is recorded in the manifest under both modes.

**Test layers:** invariant (maturity, label honesty) + unit + contract.

**Done when:** milestone **M2** in doc `12` §5.
