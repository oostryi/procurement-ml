"""Stage 0 — API exploration (gating stage).

One-off recon script. Run before writing any crawler code.
Commit findings to docs/findings.md.

Acceptance criteria — all must be confirmed before Stage 1 code merges:
  □ Pagination cursor mechanics (float epoch, next_page.offset behaviour at feed end)
  □ Observed rate limits / throttling (sets min_interval_s default in config)
  □ Monitoring volume under UF CPV restriction (drives option1 vs option2 decision)
  □ Ukraine-Facility field name and retroactivity in production payloads
  □ CPV cardinality at tender vs item vs lot level (drives encoding strategy)
  □ Redacted/partial record handling (silently dropped or present in feed?)
  □ Median lag: tenderPeriod.endDate -> conclusion.datePublished (label maturity)

Usage:
    python scripts/stage0_explore.py
    python scripts/stage0_explore.py --sandbox           # use sandbox hosts
    python scripts/stage0_explore.py --save-fixtures     # also write JSON fixtures
"""
import argparse
import json
import time
from pathlib import Path

import requests

PROD = {
    "tenders": "https://public-api.prozorro.gov.ua",
    "monitorings": "https://audit-api.prozorro.gov.ua",
}
SANDBOX = {
    "tenders": "https://public-api-sandbox.prozorro.gov.ua",
    "monitorings": "https://audit-api-sandbox.prozorro.gov.ua",
}

FIXTURES_DIR = Path(__file__).parent.parent / "tests" / "fixtures"


def get(base: str, path: str, params: dict | None = None) -> dict:
    resp = requests.get(base + path, params=params or {}, timeout=(5, 30))
    resp.raise_for_status()
    return resp.json()


def save_fixture(name: str, data: dict) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURES_DIR / name
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    print(f"  [fixture saved] {path}")


def probe_feed(base: str, path: str, label: str) -> None:
    print(f"\n{'='*60}")
    print(f"{label} — feed sample")
    print(f"{'='*60}")
    page = get(base, path, {"feed": "changes", "limit": 3})
    print(json.dumps(page, indent=2, ensure_ascii=False)[:4000])

    nxt = page.get("next_page", {}).get("offset")
    print(f"\nnext_page.offset type: {type(nxt).__name__}, value: {nxt}")
    print(f"items returned: {len(page.get('data', []))}")


def probe_detail(base: str, feed_path: str, entity_id: str, label: str) -> dict:
    print(f"\n{'='*60}")
    print(f"{label} — detail ({entity_id})")
    print(f"{'='*60}")
    detail = get(base, f"{feed_path}/{entity_id}")
    print(json.dumps(detail, indent=2, ensure_ascii=False)[:6000])
    return detail


def probe_rate(base: str, path: str, n: int = 10) -> None:
    print(f"\n{'='*60}")
    print(f"Rate probe — {n} sequential requests to {base + path}")
    print(f"{'='*60}")
    times = []
    for i in range(n):
        t0 = time.monotonic()
        get(base, path, {"feed": "changes", "limit": 1})
        elapsed = time.monotonic() - t0
        times.append(elapsed)
        print(f"  req {i+1:02d}: {elapsed:.3f}s")
    print(f"  mean: {sum(times)/len(times):.3f}s  max: {max(times):.3f}s")


def probe_feed_with_changes(base: str, path: str, label: str) -> list[str]:
    """Return entity IDs from first page using feed=changes."""
    print(f"\n{'='*60}")
    print(f"{label} — feed=changes probe")
    print(f"{'='*60}")
    page = get(base, path, {"feed": "changes", "limit": 3})
    offset = page.get("next_page", {}).get("offset")
    print(f"offset type : {type(offset).__name__}")
    print(f"offset value: {offset!r}")
    print(f"items       : {len(page.get('data', []))}")
    ids = [item["id"] for item in page.get("data", [])]
    print(f"ids         : {ids}")
    return ids


def probe_revisions_endpoint(base: str, tender_id: str) -> None:
    """Try candidate URL patterns for per-tender change history.

    The tenders feed is current-state only (§9 of findings.md), so point-in-time
    reconstruction requires either continuous crawling or a per-tender revision log.
    This probe checks whether the API exposes one.
    """
    print(f"\n{'='*60}")
    print("REVISIONS ENDPOINT — change-history probe")
    print(f"{'='*60}")
    print(f"  Tender ID: {tender_id}")

    candidates = [
        f"/api/2.5/tenders/{tender_id}/revisions",
        f"/api/2.5/tenders/{tender_id}/changes",
        f"/api/2.5/tenders/{tender_id}/audit",
        f"/api/2.5/tenders/{tender_id}?opt_fields=revisions",
    ]

    for path in candidates:
        resp = requests.get(base + path, timeout=(5, 30))
        if resp.status_code == 200:
            body = resp.json()
            data = body.get("data", body)
            if isinstance(data, list):
                print(f"  {resp.status_code} {path}  -> list of {len(data)} item(s)")
                if data:
                    print(f"    First item keys: {list(data[0].keys()) if isinstance(data[0], dict) else data[0]}")
            else:
                keys = list(data.keys()) if isinstance(data, dict) else str(data)[:120]
                print(f"  {resp.status_code} {path}  -> {keys}")
        else:
            print(f"  {resp.status_code} {path}")
        time.sleep(0.2)


def probe_change_log_nature(base: str, path: str, n_pages: int = 20) -> None:
    """Walk n_pages consecutive ascending pages from offset=0 and look for any
    tender ID that appears more than once. A single duplicate confirms the feed
    is a true change log (modified tenders re-surface at their new dateModified
    position). Zero duplicates means the feed likely serves current-state only
    — one entry per tender — and Stage 4 reconstruction cannot work."""
    print(f"\n{'='*60}")
    print("CHANGE-LOG NATURE — duplicate-ID probe")
    print(f"{'='*60}")

    seen: dict[str, list[str]] = {}  # id -> [dateModified, ...]
    params: dict = {"feed": "changes", "limit": 100}
    pages_walked = 0

    for _ in range(n_pages):
        page = get(base, path, params)
        data = page.get("data", [])
        if not data:
            print(f"  Feed exhausted at page {pages_walked + 1}")
            break
        for item in data:
            seen.setdefault(item["id"], []).append(item["dateModified"])
        pages_walked += 1
        offset = page.get("next_page", {}).get("offset")
        if not offset:
            break
        params["offset"] = offset
        time.sleep(0.2)

    total_entries = sum(len(v) for v in seen.values())
    dupes = {k: v for k, v in seen.items() if len(v) > 1}

    print(f"  Pages walked  : {pages_walked}")
    print(f"  Feed entries  : {total_entries}")
    print(f"  Unique IDs    : {len(seen)}")

    if dupes:
        ex_id, ex_dates = next(iter(dupes.items()))
        print(f"  CONFIRMED: {len(dupes)} ID(s) appear multiple times within this window")
        print(f"  -> feed=changes IS a change log; point-in-time reconstruction is feasible")
        print(f"  Example: {ex_id} at dateModified={ex_dates}")
    else:
        print(f"  NO DUPLICATES in {total_entries} consecutive entries")
        print(f"  -> feed likely serves current-state only (one entry per tender)")
        print(f"  -> Stage 4 reconstruction cannot accumulate snapshots; architecture needs revisiting")
        print(f"     Consider walking more pages or consulting API documentation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", action="store_true")
    parser.add_argument("--prod-rate", action="store_true", help="Also probe production rate (3 reqs)")
    parser.add_argument("--save-fixtures", action="store_true", help="Write representative JSON fixtures to tests/fixtures/")
    args = parser.parse_args()

    hosts = SANDBOX if args.sandbox else PROD
    print(f"Using {'SANDBOX' if args.sandbox else 'PRODUCTION'} hosts")

    # ── Feed structure ───────────────────────────────────────────
    probe_feed(hosts["tenders"], "/api/2.5/tenders", "TENDERS")
    probe_feed(hosts["monitorings"], "/api/2.5/monitorings", "MONITORINGS")

    # ── feed=changes cursor type ─────────────────────────────────
    tender_ids = probe_feed_with_changes(hosts["tenders"], "/api/2.5/tenders", "TENDERS feed=changes")
    mon_ids = probe_feed_with_changes(hosts["monitorings"], "/api/2.5/monitorings", "MONITORINGS feed=changes")

    # ── Detail payloads ──────────────────────────────────────────
    tender_detail = None
    if tender_ids:
        resp = probe_detail(hosts["tenders"], "/api/2.5/tenders", tender_ids[0], "TENDER detail")
        tender_detail = resp.get("data", resp)
        if args.save_fixtures and tender_detail:
            save_fixture("tender_active.json", tender_detail)

    if mon_ids:
        resp = probe_detail(hosts["monitorings"], "/api/2.5/monitorings", mon_ids[0], "MONITORING detail")
        if args.save_fixtures:
            save_fixture("monitoring_sample.json", resp.get("data", resp))

    # ── Rate probe (sandbox) ─────────────────────────────────────
    probe_rate(hosts["tenders"], "/api/2.5/tenders")

    # ── Production rate (optional, conservative 3 reqs) ─────────
    if args.prod_rate:
        print("\n>>> Production rate probe (3 requests) <<<")
        probe_rate(PROD["tenders"], "/api/2.5/tenders", n=3)

    # ── Hunt for a concluded monitoring via detail fetch (PROD) ──
    # Status is NOT in the feed listing — only in the detail payload.
    # Use production so we get real concluded monitorings from 2020-2024.
    print(f"\n{'='*60}")
    print("MONITORING (PROD) -- hunt for terminal status via detail fetch")
    print(f"{'='*60}")
    found_violation = None
    found_clean = None
    page = get(PROD["monitorings"], "/api/2.5/monitorings", {"feed": "changes", "limit": 20})
    for item in page.get("data", []):
        detail = get(PROD["monitorings"], f"/api/2.5/monitorings/{item['id']}")["data"]
        status = detail.get("status", "?")
        print(f"  {item['id']} status={status}")
        if status in ("completed", "addressed") and found_violation is None:
            found_violation = detail
        if status in ("declined", "closed") and found_clean is None:
            found_clean = detail
        time.sleep(0.2)

    if found_violation:
        print(f"\n  --- Violation monitoring: {found_violation.get('id')} status={found_violation.get('status')} ---")
        print(json.dumps(found_violation, indent=2, ensure_ascii=False)[:4000])
        if args.save_fixtures:
            save_fixture("monitoring_addressed.json", found_violation)

    if found_clean:
        print(f"\n  --- Clean monitoring: {found_clean.get('id')} status={found_clean.get('status')} ---")
        print(json.dumps(found_clean, indent=2, ensure_ascii=False)[:4000])
        if args.save_fixtures:
            save_fixture("monitoring_declined.json", found_clean)

    # ── Feed-end behaviour ────────────────────────────────────────
    print(f"\n{'='*60}")
    print("FEED-END -- what does the API return when there are no more items?")
    print(f"{'='*60}")
    last_page = get(hosts["tenders"], "/api/2.5/tenders", {"descending": 1, "limit": 1})
    last_item = last_page.get("data", [{}])[0]
    print(f"  most recent item dateModified: {last_item.get('dateModified')}")
    future_offset = "9999999999.0"
    end_page = get(hosts["tenders"], "/api/2.5/tenders", {"feed": "changes", "offset": future_offset, "limit": 3})
    print(f"  feed=changes at future offset -> data: {end_page.get('data')}")
    print(f"  next_page: {end_page.get('next_page')}")

    # ── Tender classification level check (production sample) ─────
    print(f"\n{'='*60}")
    print("TENDER (PROD) -- check classification field presence")
    print(f"{'='*60}")
    tender_with_funders = None
    prod_page = get(PROD["tenders"], "/api/2.5/tenders", {"feed": "changes", "limit": 5})
    for item in prod_page.get("data", []):
        d = get(PROD["tenders"], f"/api/2.5/tenders/{item['id']}")["data"]
        item_cpv = d.get("items", [{}])[0].get("classification", {}).get("id", "none") if d.get("items") else "no items"
        top_cpv = d.get("classification", {}).get("id", "absent")
        funders = d.get("funders", [])
        print(f"  {item['id']}: top-level={top_cpv}  items[0]={item_cpv}  funders={[f.get('name_en','?') for f in funders]}")
        if funders and tender_with_funders is None:
            tender_with_funders = d
        time.sleep(0.2)

    if args.save_fixtures and tender_with_funders:
        save_fixture("tender_signed_with_funders.json", tender_with_funders)
        print(f"  Saved UF-proxy tender fixture: {tender_with_funders.get('id')}")
    elif args.save_fixtures:
        print("  No tender with funders found in production sample; synthetic fixture retained.")

    # ── Change-log nature (snapshot accumulation feasibility) ────────────────
    probe_change_log_nature(hosts["tenders"], "/api/2.5/tenders")

    # ── Revisions / change-history endpoint probe ────────────────────────────
    first_id = prod_page.get("data", [{}])[0].get("id") or "09076ffc415e4d57ad7046aacc91b6e1"
    probe_revisions_endpoint(PROD["tenders"], first_id)
