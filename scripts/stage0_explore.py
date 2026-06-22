"""Stage 0 — API exploration (gating stage).

One-off recon script. Run before writing any crawler code.
Commit findings to docs/architecture/findings.md.

Acceptance criteria — all must be confirmed before Stage 1 code merges:
  □ Pagination cursor mechanics (float epoch, next_page.offset behaviour at feed end)
  □ Observed rate limits / throttling (sets min_interval_s default in config)
  □ Monitoring volume under UF CPV restriction (drives option1 vs option2 decision)
  □ Ukraine-Facility field name and retroactivity in production payloads
  □ CPV cardinality at tender vs item vs lot level (drives encoding strategy)
  □ Redacted/partial record handling (silently dropped or present in feed?)
  □ Median lag: tenderPeriod.endDate → conclusion.datePublished (label maturity)

Usage:
    python scripts/stage0_explore.py
    python scripts/stage0_explore.py --sandbox   # use sandbox hosts
"""
import argparse
import json
import time

import requests

PROD = {
    "tenders": "https://public-api.prozorro.gov.ua",
    "monitorings": "https://audit-api.prozorro.gov.ua",
}
SANDBOX = {
    "tenders": "https://public-api-sandbox.prozorro.gov.ua",
    "monitorings": "https://audit-api-sandbox.prozorro.gov.ua",
}


def get(base: str, path: str, params: dict | None = None) -> dict:
    resp = requests.get(base + path, params=params or {}, timeout=(5, 30))
    resp.raise_for_status()
    return resp.json()


def probe_feed(base: str, path: str, label: str) -> None:
    print(f"\n{'='*60}")
    print(f"{label} — feed sample")
    print(f"{'='*60}")
    page = get(base, path, {"feed": "changes", "limit": 3})
    print(json.dumps(page, indent=2, ensure_ascii=False)[:4000])

    nxt = page.get("next_page", {}).get("offset")
    print(f"\nnext_page.offset type: {type(nxt).__name__}, value: {nxt}")
    print(f"items returned: {len(page.get('data', []))}")


def probe_detail(base: str, feed_path: str, entity_id: str, label: str) -> None:
    print(f"\n{'='*60}")
    print(f"{label} — detail sample ({entity_id})")
    print(f"{'='*60}")
    detail = get(base, f"{feed_path}/{entity_id}")
    print(json.dumps(detail, indent=2, ensure_ascii=False)[:4000])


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


def probe_detail(base: str, feed_path: str, entity_id: str, label: str) -> dict:
    print(f"\n{'='*60}")
    print(f"{label} — detail ({entity_id})")
    print(f"{'='*60}")
    detail = get(base, f"{feed_path}/{entity_id}")
    print(json.dumps(detail, indent=2, ensure_ascii=False)[:6000])
    return detail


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


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sandbox", action="store_true")
    parser.add_argument("--prod-rate", action="store_true", help="Also probe production rate (3 reqs)")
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
    if tender_ids:
        probe_detail(hosts["tenders"], "/api/2.5/tenders", tender_ids[0], "TENDER detail")

    if mon_ids:
        probe_detail(hosts["monitorings"], "/api/2.5/monitorings", mon_ids[0], "MONITORING detail")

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
    found_mon = None
    page = get(PROD["monitorings"], "/api/2.5/monitorings", {"feed": "changes", "limit": 20})
    for item in page.get("data", []):
        detail = get(PROD["monitorings"], f"/api/2.5/monitorings/{item['id']}")["data"]
        status = detail.get("status", "?")
        print(f"  {item['id']} status={status}")
        if status in ("completed", "declined", "closed", "addressed") and found_mon is None:
            found_mon = detail
        time.sleep(0.2)

    if found_mon:
        print(f"\n  --- Terminal monitoring found: {found_mon.get('id')} status={found_mon.get('status')} ---")
        print(json.dumps(found_mon, indent=2, ensure_ascii=False)[:4000])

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
    prod_page = get(PROD["tenders"], "/api/2.5/tenders", {"feed": "changes", "limit": 5})
    for item in prod_page.get("data", []):
        d = get(PROD["tenders"], f"/api/2.5/tenders/{item['id']}")["data"]
        has_top = "classification" in d
        item_cpv = d.get("items", [{}])[0].get("classification", {}).get("id", "none") if d.get("items") else "no items"
        top_cpv = d.get("classification", {}).get("id", "absent")
        print(f"  {item['id']}: top-level={top_cpv}  items[0]={item_cpv}  funders={[f.get('name_en','?') for f in d.get('funders',[])]}")
        time.sleep(0.2)
