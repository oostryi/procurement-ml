# 02 — Stage 0: API Exploration (Gating Reconnaissance)

**Status:** ✅ Complete (2026-06-21) — see `docs/findings.md` and `docs/stage0_raw_output.txt`. All acceptance criteria met; crawler code (`03`–`05`) is unblocked. Several assumptions in the probe checklist below were *overturned* by the run (tender offset is a compound string not a float; UF funding is on the tender's `funders[]` not a plan block; CPV is item-level only); the checklist is preserved as the recon plan that was executed, while `findings.md` records the authoritative answers and the dependent docs (`01`, `03`–`08`, `11`) have been updated. **Gating (satisfied):** no structural crawler code merged until this findings file existed and its acceptance checklist passed.

---

## 1. Phase Objective & Scope

Run a small, throwaway exploration against **both live APIs** to convert assumptions into confirmed facts and capture real response fixtures. The entire downstream design has unknowns that only live observation can close; this stage exists to close them cheaply before any expensive structure is built on a guess.

**In scope:** confirming pagination/cursor mechanics, observed throttling, monitoring object shape and volume, the Ukraine-Facility data block and its plan→tender linkage, CPV cardinality, and label-maturity lag. Producing a `findings.md` and a small set of saved JSON fixtures.
**Out of scope:** any production crawler logic, any storage beyond throwaway local JSON, any analytical processing. This code is expected to be deleted; only its findings and fixtures survive.

---

## 2. Upstream Dependencies & Data Contracts

**Upstream:** none — this is the first executable stage. **Inputs:** the two public API base URLs (sandbox first, then production read-only). No auth is required for public read of the feeds.

---

## 3. Architectural & Technical Design

A single flat script (`explore.py`), synchronous, generous sleeps, verbose printing. Hit sandbox hosts first (`*-sandbox.prozorro.gov.ua`) to learn shape without load concerns, then a *brief, polite* production read to confirm real volume and any redaction behaviour.

**Probe checklist — each item produces a recorded answer in `findings.md`:**

**A. Tenders / OCDS feed (`GET /api/2.5/tenders`)**
- Confirm the cursor contract: response carries `data: [{id, dateModified}]` and `next_page.offset` (float epoch). Walk 3–4 pages and confirm the offset advances monotonically and replays stably under `feed=changes`.
- Confirm `limit` behaviour (default 100; what is the max accepted?).
- Confirm `descending=1` reverses order (useful for "newest first" sanity, but the crawl itself walks ascending from a fixed start offset).
- Fetch 5–10 full tender details (`/tenders/{id}`). Record: the top-level keys, where `dateModified` sits, where `contracts[].dateSigned` sits, where lifecycle `status` sits, and the shape of the OCDS-extended fields.
- **Redaction probe:** look for security-redacted records (war-related). Determine whether they appear in the feed with stripped bodies or are absent. This changes how `06` interprets gaps.

**B. Monitoring / Audit feed (`GET /api/2.5/monitorings`)**
- Confirm the same cursor idiom and `feed=changes` replay.
- Fetch 10–20 full monitoring details. Record the exact path of: `status` (expect the lifecycle enum below), `conclusion` (and `conclusion.violationType`), the tender linkage field (observed as `tender_id` / `tenderId`), `reasons`, `procuringStages`, `monitoringPeriod`, `eliminationPeriod`, and the timestamp that best represents "conclusion published" (candidate: `conclusion.datePublished`).
- **Volume probe (decisive):** estimate how many monitorings exist from 2023-01 onward, and roughly how many fall on the UF-funded CPV set once that set is known. This number drives the option-1-vs-option-2 labeling decision in `07`.

**C. Ukraine-Facility ("Plan of Ukraine") block**
- Locate the block on the **plan** object (per spec it lives on the plan, not the tender). Record the budget-programme code/name fields and the plan→tender linkage path.
- **Retroactive-population probe:** sample procurements that predate the programme's formal introduction and check whether the UF block is back-filled or only forward-populated. Records the answer to one of your explicit open questions.

**D. CPV cardinality**
- For 20–30 tenders, record CPV at three levels: tender main `classification.id`, per-`items[].classification.id`, and per-lot if present. Quantify how often they diverge. This decides the population-filter level in `06`.

**E. Label maturity / monitoring lag**
- For a sample of monitorings, compute `conclusion.datePublished − tender.dateCreated` (or analogous). Record the distribution. This quantifies the right-censoring problem that `07`/`09` must handle and informs whether the test window should slide.

**Observed-rate handling:** there is no documented numeric rate limit; treat it as unknown. Record observed 429/503 responses and any `Retry-After` headers. The number you *observe* here becomes the conservative default backoff/throttle in `03`.

---

## 4. Downstream Readiness (Data Contract Output)

Produces two durable artefacts consumed by later stages:

1. **`findings.md`** — answers to every checklist item above, with the confirmed: cursor/limit mechanics, observed rate behaviour, monitoring status→meaning mapping, tender-linkage field name, UF block path + retroactivity answer, CPV level decision input, and label-lag distribution.
2. **`fixtures/`** — saved raw JSON for a handful of tenders and monitorings (including at least one violation-found and one no-violation monitoring, and one UF-funded tender). These become unit-test fixtures for `03`–`08`, so those stages can be developed and tested **offline** against real payloads.

**Confirmed monitoring status lifecycle (to be validated, not assumed):** `draft`, `active`, `addressed` (violations found), `declined` (violations not found), `completed` (violations found), `closed` (no violations found), `stopped`, `cancelled`.

**Acceptance checklist (gate to proceed):** cursor + limit confirmed · observed rate behaviour recorded · monitoring shape + tender-linkage field confirmed · monitoring volume estimated · UF block path + retroactivity answered · CPV level decided · label-lag distribution recorded · fixtures saved.

---

## 5. Edge Cases, Failures & Mitigation Strategy

- **Sandbox shape ≠ production shape.** Sandbox is for mechanics; always confirm volume/redaction against production. Mitigation: every probe is run against both, divergences noted.
- **Hitting throttling during exploration.** Mitigation: low fixed request rate with sleeps; this is recon, not a crawl — slowness is free.
- **Monitoring volume comes back very small.** Not a failure of this stage — it is the *finding*. Mitigation: it directly triggers the option-2 labeling path in `07` before modelling cost is incurred.
- **UF block absent on plans where expected.** Mitigation: record exact IDs; this becomes a known caveat in `08` and may reduce the usable UF-flag coverage.
- **Redacted records present with partial bodies.** Mitigation: capture one as a fixture so `06` can be designed to treat partial/redacted records as a distinct state rather than as corrupt data.

---

## 6. Verification & Definition of Done

Stage 0 has no automated tests — it is throwaway recon — but it has the strictest **gate** in the pipeline, because every downstream fixture and assumption rests on it. See `12_testing_and_verification.md` for the testing spine; this stage's DoD is the acceptance checklist plus the durable artefacts it must leave behind.

**Definition of Done (gate to proceed to `03`):**
- `docs/findings.md` exists and answers every probe-checklist item (§4): cursor + limit mechanics, observed rate behaviour, monitoring shape + `tender_id` linkage, monitoring volume, UF block path + retroactivity, CPV level, label-lag distribution.
- The status checklist in `findings.md` is fully checked.
- `tests/fixtures/` contains the **required fixture set** (doc `12` §3): ≥1 violation-found and ≥1 no-violation monitoring, ≥1 (UF/externally-)funded tender, and a generic tender — each saved as a verbatim real payload.
- Any fixture that could not be captured from production is explicitly flagged as synthetic (current open item: `tender_signed_with_funders.json`).

**Verifies (downstream-facing):** the saved fixtures become the offline substrate for layers 2–3 of every later stage; `tests/test_fixture_contracts.py` asserts they still match the shapes recorded here.

**Done when:** milestone **M0** in doc `12` §5 is satisfied — checklist passed, fixtures saved. (Status: ✅ met 2026-06-21, with the synthetic-funder caveat outstanding.)
