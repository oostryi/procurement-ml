# 12 — Testing & Verification Strategy (Cross-Cutting)

**Status:** Specification. Defines *how* every stage is proven correct and *what "done" means* for each. This document is the testing spine: doc `01` fixes the data contracts that bind the stages; this file fixes the **verification contracts** that prove each stage honours them. Each stage doc (`02`–`11`) carries a `## 6. Verification & Definition of Done` section restating the slice of this strategy it must satisfy.

> Why this exists: v1 shipped a model that *scored well and was wrong* (buyer memorization, label leakage). Good metrics are not evidence of correctness here — the leakage and memorization guards must be **asserted**, not assumed. Verification is therefore a first-class deliverable, gated at stage boundaries, not an afterthought.

---

## 1. Principles

1. **Offline and deterministic.** The whole suite runs with no network and no live API. Real API behaviour was captured once in Stage 0 (`docs/findings.md` + fixtures); tests replay those fixtures. A test that needs the internet is a recon script (`scripts/`), not a test.
2. **Reproducible inputs, byte-identical outputs.** Every derived stage is a pure function of its declared input partitions + config. Re-running with unchanged inputs must reproduce identical output (fixed seeds, sorted writes). Reproducibility is itself a test (§3, layer 4).
3. **Contracts fail loud at the boundary.** Each artefact carries a schema (column names + dtypes); a contract break is asserted on read, not discovered three stages downstream.
4. **The dangerous invariants get dedicated tests.** Leakage prevention, label maturity, and buyer-memorization are not covered by "does it run" tests — each has an explicit assertion described in the relevant stage's DoD.
5. **Every stage has a written Definition of Done before it is built.** The DoD for the not-yet-implemented stages (4–9) is fixed *now* so each is built against a pre-agreed acceptance bar.

---

## 2. Test taxonomy

Five layers, increasing in scope:

| Layer | Question it answers | Scope | Lives in |
|-------|--------------------|-------|----------|
| **1. Unit** | Does each mechanism behave (retry, backoff, state machine, partitioning, sort)? | one class/function, synthetic inputs OK | `tests/core/`, `tests/pipeline/` |
| **2. Contract / fixture** | Does the code parse the **real** Prozorro payload shapes, and do the saved fixtures still match `findings.md`? | one stage against recorded JSON | `tests/crawlers/`, `tests/test_fixture_contracts.py` |
| **3. Integration** | Does the full discovery→detail→Parquet→offset loop work across multiple pages, resume after a kill, and stay idempotent? | a whole subsystem, offline `FakeApi` | `tests/integration/` |
| **4. Invariant** | Are the cross-cutting guarantees actually upheld — idempotency, byte-identical re-run, no-leakage, encoder-train-only, buyer-disjointness? | targeted assertions inside the relevant stage's tests | per-stage test modules |
| **5. Evaluation gate** | Is the model good *and good for the right reasons*? | the trained model against held-out + grouped-buyer splits | `tests/pipeline/` + the Stage 9 report |

A stage is "tested" only when the layers its DoD names are all green. "It imports and runs" (layer 1 happy path) is never sufficient on its own for a stage that carries a leakage or memorization invariant.

---

## 3. Fixtures protocol

**Source of truth.** Fixtures are real payloads captured during Stage 0 via `scripts/stage0_explore.py --save-fixtures`, saved under `tests/fixtures/`. They are the offline substrate that lets stages 03–08 be developed and tested without touching the live API.

**Required set** (each downstream stage depends on at least one):

| fixture | role | must contain |
|---------|------|--------------|
| `tender_active.json` | generic in-feed tender | `items[].classification.id`, **no** top-level `classification` |
| `tender_signed_with_funders.json` | UF / externally-funded, signed | `funders[]`, `contracts[].dateSigned`, item CPV |
| `monitoring_addressed.json` | positive label | `status=addressed`, `conclusion.violationOccurred=true`, `violationType[]`, `datePublished`, `tender_id` |
| `monitoring_declined.json` | negative label | `status=declined`, `conclusion.violationOccurred=false`, `tender_id` |
| `monitoring_sample.json` | shape reference | full monitoring detail |

**Loaders.** `tests/conftest.py` exposes `load_fixture(name)` and one pytest fixture per payload. Tests consume these rather than hand-building dicts — a hand-built dict proves control flow but not real-payload correctness.

**Synthetic-fixture caveat (open).** `tender_signed_with_funders.json` is currently **synthetic**: no UF-funded tender appeared in the Stage 0 production sample (all had `funders: []`). It matches the documented shape but is not a real payload. **It must be replaced with a real production payload before any Stage 4–9 logic that depends on `funders[]` is finalized.** To obtain one: re-run `scripts/stage0_explore.py --save-fixtures` with a wider sample, or query production for tenders with a non-empty `funders` array.

**Drift tripwire.** `tests/test_fixture_contracts.py` asserts each fixture still matches the shapes in `findings.md`. If an API change or a fixture refresh drifts from the contract, these fail loud — before any parser silently misreads the new shape.

**Refresh discipline.** Refreshing fixtures is a deliberate, reviewed act (it changes the meaning of every downstream test). Record the capture date and source (sandbox vs production) alongside the fixture set.

---

## 4. Cross-cutting invariants and where each is proven

| Invariant (from doc `01`) | Asserted by | Stage DoD |
|---------------------------|-------------|-----------|
| **Idempotency / resume.** Offset committed only after Parquet is durably written; crash re-processes ≤1 batch, never skips. | flush-before-commit ordering test + resume-after-kill integration test | `03`, `04`, `05` |
| **Byte-identical reproducibility.** Re-run with unchanged inputs ⇒ identical output. | run-twice-compare in integration + each derived stage | `03`–`11` |
| **No point-in-time leakage.** No field value reflects information at/after `contract.dateSigned` (strict `<`). | post-signing-mutation fixture excluded; per-field coverage report | `06` |
| **Label maturity / honesty.** Labels are a function of `label_asof` only; censored rows flagged. | status→label mapping test; `immature_label` propagation | `07`, `09`, `11` |
| **No buyer memorization.** Raw buyer code absent from features; reputation is label-time as-of; grouped-buyer split generalizes. | feature-schema assertion; as-of reputation test; **grouped-buyer disjointness + score-drop gate** | `08`, `09`, `10`, `11` |
| **Contract integrity.** Every artefact validated against its declared schema on read. | schema assertion at each stage boundary | all |

---

## 5. Milestone gates (Definition of Done per milestone)

A milestone is **done** only when its required test layers pass. The current implementation status (Stages 0–3 done; 4–9 stubs) determines which gates are live today.

| Milestone | Stages | Required layers | Gate |
|-----------|--------|-----------------|------|
| **M0 — Recon complete** | 0 | n/a (manual) | `findings.md` acceptance checklist passed; fixtures saved |
| **M1 — Crawler API logic complete** | 1–3 | unit + contract + integration + idempotency invariant | full offline crawl reproduces; resume-after-kill loses nothing; real payloads round-trip to the raw schema |
| **M2 — Base table & labels** | 4–5 | unit + invariant (leakage, maturity) + contract | no post-signing value present; `label_asof`/`immature_label` correct; positive rate surfaced in manifest |
| **M3 — Features & splits** | 6–7 | unit + invariant (reputation as-of, encoder-train-only, buyer-disjoint) | reputation uses only pre-reference conclusions; train/test buyer sets disjoint; no raw identity column |
| **M4 — Model & evaluation** | 8–9 | unit + evaluation gate | test set untouched in selection; **grouped-buyer drop within tolerance**; metrics carry maturity + population caveats |

---

## 6. Running the suite

```bash
pip install -e .[dev]
make test          # ruff + pytest, fully offline
pytest -q          # tests only
pytest tests/integration -q   # the whole-crawler-loop suite
```

Contract tests for not-yet-implemented stages (4–9) are written as `@pytest.mark.skip(reason="Stage N not implemented")` and flip to live coverage the moment each stub is implemented — so every stage ships *with* its tests.

**CI (recommended).** A GitHub Actions workflow should run `make lint` + `make test` on every push. The suite is offline and needs no secrets; a green run is the merge gate for any stage claiming its milestone.

---

## 7. Reference implementations (already in the tree)

These existing test files are the concrete pattern each new stage's tests should follow:

- `tests/core/test_feed_walker.py` — the idempotency invariant (flush-before-commit) asserted via a spy; resume and refetch behaviour.
- `tests/core/test_http_client.py` — retry/backoff, 4xx-no-retry, `Retry-After` honoured, throttle interval.
- `tests/crawlers/test_tenders.py`, `test_monitorings.py` — real-fixture round-trip into the raw Parquet schema; compound/float cursor stored as TEXT.
- `tests/test_fixture_contracts.py` — fixture-drift tripwire against `findings.md`.
- `tests/conftest.py` — `load_fixture()` and the per-payload fixtures.
