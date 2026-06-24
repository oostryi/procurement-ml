"""Option D probe — external OCDS export (docs/findings.md §9, doc 06 §7.2).

Goal: determine cheaply and definitively whether the public Prozorro OCDS export
carries *multiple versioned releases per procurement* (true history → PIT) or only
compiled current-state records.

  PASS  →  ≥1 pre-signing release per known tender, carrying needed fields (CPV,
            funders, value, procuringEntity, procurementMethodType), covering 2023+.
  FAIL  →  Only current-state records, no pre-signing release, coverage gaps, or
            infeasible volume / auth.

Record the outcome + decision in docs/findings.md §10.

Usage:
    python scripts/probe_ocds_releases.py
    python scripts/probe_ocds_releases.py --from-date 2024-01-01
    python scripts/probe_ocds_releases.py --save-sample   # write sample JSON to tests/fixtures/
"""
import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

# ── Candidate hosts (doc 06 §7.2 / findings.md §9) ──────────────────────────
OCDS_HOST = "https://ocds.prozorro.openprocurement.io"
OCDS_DOCS = "https://api-docs.openprocurement.org"

# OCDS ocid prefix for Prozorro — the canonical prefix registered with the OCDS
# extensions registry; probe will verify by matching against fixture tenderID.
OCID_PREFIX_CANDIDATES = [
    "ocds-b3f0zv-",   # registered Prozorro prefix (most likely)
    "ocds-prozorro-",
    "",               # raw tenderID with no prefix
]

# Known real tender from production fixture (tests/fixtures/tender_active.json).
# Synthetic funders fixture is excluded — we need a real prod tenderID.
KNOWN_TENDER_ID = "UA-2015-02-16-000001"   # real; tenderID from fixture
KNOWN_TENDER_UUID = "09076ffc415e4d57ad7046aacc91b6e1"

# Fields that must survive in at least one pre-signing release for a PASS verdict.
REQUIRED_FIELDS = {
    "items",              # carries items[].classification (CPV)
    "procuringEntity",
    "procurementMethod",  # or procurementMethodDetails / procurementMethodType
    "value",
}

FIXTURES_DIR = Path(__file__).parent.parent / "tests" / "fixtures"
SESSION = requests.Session()
SESSION.headers.update({"Accept": "application/json"})


# ── Helpers ──────────────────────────────────────────────────────────────────

def get(url: str, params: dict | None = None, *, silent: bool = False, timeout: tuple = (10, 30)) -> tuple[int, dict | None]:
    """Return (status_code, body_or_None). Never raises."""
    try:
        resp = SESSION.get(url, params=params or {}, timeout=timeout)
        try:
            body = resp.json()
        except Exception:
            body = {"_raw": resp.text[:500]}
        if not silent:
            print(f"  GET {resp.url}  ->  HTTP {resp.status_code}")
        return resp.status_code, body
    except requests.RequestException as exc:
        if not silent:
            print(f"  GET {url}  ->  ERROR {type(exc).__name__}: {str(exc)[:120]}")
        return 0, None


def sep(title: str) -> None:
    print(f"\n{'='*60}")
    print(title)
    print("=" * 60)


def save_sample(name: str, data: object) -> None:
    FIXTURES_DIR.mkdir(parents=True, exist_ok=True)
    path = FIXTURES_DIR / name
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  [saved] {path}")


# ── D.1 — Confirm source & endpoint discovery ────────────────────────────────

def d1_confirm_source() -> dict:
    """Probe root paths and enumerate candidate endpoints.

    Returns a dict of {path: (status_code, first_100_chars)} for later reference.
    """
    sep("D.1 — CONFIRM SOURCE & ENDPOINT DISCOVERY")
    print(f"  Host under test: {OCDS_HOST}")

    candidate_paths = [
        "/",
        "/api/",
        "/api/2.5/",
        "/packages",
        "/releases",
        "/release-packages",
        "/release_packages",
        "/tenders",
        "/merged_with_extensions",
    ]

    results: dict[str, tuple[int, dict | None]] = {}
    # Try both HTTPS and HTTP (some Ukrainian gov services use plain HTTP)
    for scheme in ("https://", "http://"):
        host_base = scheme + OCDS_HOST.split("://", 1)[-1]
        print(f"\n  Trying {host_base}")
        for path in candidate_paths:
            code, body = get(host_base + path, timeout=(8, 20))
            key = scheme.rstrip("://") + path
            results[key] = (code, body)
            if body and code == 200:
                sample = json.dumps(body, ensure_ascii=False)[:200]
                print(f"    body preview: {sample}")
            time.sleep(0.3)
        if any(c == 200 for (c, _) in results.values()):
            print(f"  Found live responses on {host_base} — skipping HTTP fallback")
            break

    # Also probe the docs host
    print(f"\n  Docs host: {OCDS_DOCS}")
    code, body = get(OCDS_DOCS + "/", timeout=(8, 20))
    if body and code == 200:
        print(f"    body preview: {json.dumps(body, ensure_ascii=False)[:200]}")

    reachable = [p for p, (c, _) in results.items() if c == 200]
    print(f"\n  Reachable 200-OK paths: {reachable if reachable else 'NONE'}")
    return results


# ── D.1b — ocid derivation ────────────────────────────────────────────────────

def d1_ocid_derivation(endpoint_results: dict) -> str | None:
    """Try candidate ocid prefixes against the known tender.

    Returns the working ocid string if any prefix yields a 200, else None.
    """
    sep("D.1b — OCID DERIVATION (known tenderID: " + KNOWN_TENDER_ID + ")")

    # Standard OCDS endpoint patterns for per-tender lookup
    per_tender_patterns = [
        "{host}/tenders/{ocid}",
        "{host}/releases/{ocid}",
        "{host}/api/2.5/tenders/{ocid}",
        "{host}/{ocid}",
    ]

    working_ocid = None
    for prefix in OCID_PREFIX_CANDIDATES:
        ocid = prefix + KNOWN_TENDER_ID
        print(f"\n  Trying prefix='{prefix}'  ocid='{ocid}'")
        for pattern in per_tender_patterns:
            url = pattern.format(host=OCDS_HOST, ocid=ocid)
            code, body = get(url)
            if code == 200:
                print(f"    HIT: {url}")
                if body:
                    print(f"    body keys: {list(body.keys())[:10]}")
                working_ocid = ocid
            time.sleep(0.2)

    if working_ocid:
        print(f"\n  Working ocid: {working_ocid}")
    else:
        print("\n  No per-tender endpoint returned 200. Will rely on bulk/package probe.")
    return working_ocid


# ── D.2 — Granularity probe (the decisive check) ─────────────────────────────

def d2_fetch_package_sample(from_date: str, save_sample_flag: bool) -> dict:
    """Fetch one release-package page and analyse its releases.

    The doc says the export publishes `merged_with_extensions_{date}` release-packages
    with a `from_date` parameter, 4096 releases per page. We try several candidate
    endpoint forms and record whatever responds.

    Returns a findings dict: {
        'endpoint': str,
        'release_count': int,
        'ocids_seen': int,
        'ocids_with_multiple_releases': int,
        'earliest_release_date': str | None,
        'latest_release_date': str | None,
        'sample_release_tags': list[str],
        'fields_present': list[str],
    }
    """
    sep(f"D.2 — PACKAGE SAMPLE PROBE (from_date={from_date})")

    # Candidate endpoint forms for the bulk/package feed
    candidate_endpoints = [
        (OCDS_HOST + "/packages",               {"from_date": from_date}),
        (OCDS_HOST + "/release-packages",        {"from_date": from_date}),
        (OCDS_HOST + "/releases",               {"from_date": from_date, "limit": 10}),
        (OCDS_HOST + "/tenders",                {"feed": "changes", "limit": 10}),
        # The filename-style pattern mentioned in findings.md
        (OCDS_HOST + f"/merged_with_extensions_{from_date}", {}),
        (OCDS_HOST + "/api/2.5/tenders",        {"feed": "changes", "limit": 10}),
    ]

    found_body = None
    found_endpoint = None

    for url, params in candidate_endpoints:
        code, body = get(url, params)
        if code == 200 and body and "_raw" not in body:
            print(f"  Found working endpoint: {url}")
            found_body = body
            found_endpoint = url
            break
        time.sleep(0.3)

    findings: dict = {
        "endpoint": found_endpoint,
        "release_count": 0,
        "ocids_seen": 0,
        "ocids_with_multiple_releases": 0,
        "earliest_release_date": None,
        "latest_release_date": None,
        "sample_release_tags": [],
        "fields_present": [],
    }

    if not found_body:
        print("  No working package endpoint found — cannot inspect granularity.")
        return findings

    print(f"\n  Response top-level keys: {list(found_body.keys())[:15]}")

    # Normalise: OCDS release packages use a `releases` array; some APIs use `data`
    releases: list[dict] = (
        found_body.get("releases")
        or found_body.get("data")
        or []
    )

    if not releases:
        print(f"  No 'releases' or 'data' array found; raw body:\n  {json.dumps(found_body, ensure_ascii=False)[:600]}")
        return findings

    print(f"  Releases in this page: {len(releases)}")

    # Group by ocid
    by_ocid: dict[str, list[dict]] = {}
    for rel in releases:
        ocid = rel.get("ocid") or rel.get("id") or "?"
        by_ocid.setdefault(ocid, []).append(rel)

    findings["release_count"] = len(releases)
    findings["ocids_seen"] = len(by_ocid)
    multi = {k: v for k, v in by_ocid.items() if len(v) > 1}
    findings["ocids_with_multiple_releases"] = len(multi)

    # Date range
    dates = []
    for rel in releases:
        d = rel.get("date") or rel.get("dateModified") or rel.get("datePublished")
        if d:
            dates.append(d)
    if dates:
        dates.sort()
        findings["earliest_release_date"] = dates[0]
        findings["latest_release_date"] = dates[-1]
        print(f"  Date range: {dates[0]}  →  {dates[-1]}")

    # Release tags
    all_tags: set[str] = set()
    for rel in releases:
        tags = rel.get("tag", [])
        if isinstance(tags, list):
            all_tags.update(tags)
        elif isinstance(tags, str):
            all_tags.add(tags)
    findings["sample_release_tags"] = sorted(all_tags)
    print(f"  Release tags seen: {sorted(all_tags)}")

    # Field coverage on first release
    if releases:
        sample_rel = releases[0]
        top_keys = list(sample_rel.keys())
        findings["fields_present"] = top_keys
        print(f"  First release top-level keys: {top_keys}")

        # Check nested: tender block (OCDS sometimes nests under 'tender')
        tender_block = sample_rel.get("tender") or sample_rel
        present = [f for f in REQUIRED_FIELDS if f in tender_block]
        missing = [f for f in REQUIRED_FIELDS if f not in tender_block]
        print(f"  Required fields present: {present}")
        print(f"  Required fields missing: {missing}")

    if multi:
        ex_ocid, ex_rels = next(iter(multi.items()))
        print(f"\n  MULTIPLE RELEASES per ocid confirmed: {len(multi)} ocid(s) have >1 release")
        print(f"  Example: ocid={ex_ocid!r} has {len(ex_rels)} release(s)")
        for r in ex_rels[:3]:
            print(f"    date={r.get('date','?')}  tag={r.get('tag','?')}")
    else:
        print(f"\n  No ocid has >1 release in this page ({findings['ocids_seen']} unique ocids)")
        print("  This is consistent with current-state-only records (each procurement once).")

    if save_sample_flag and releases:
        save_sample("ocds_sample_releases.json", found_body)

    return findings


# ── D.2b — per-tender release inspection ─────────────────────────────────────

def d2_per_tender_release(working_ocid: str | None, known_date_signed: str = "2015-06-01T00:00:00+03:00") -> None:
    """Fetch the release history for the known tender and check for a pre-signing release.

    `known_date_signed` is an approximate date for the UA-2015-02-16-000001 tender;
    the fixture doesn't carry contracts[], so we use an approximate bound.
    """
    sep("D.2b — PER-TENDER PRE-SIGNING RELEASE CHECK")

    if not working_ocid:
        print("  Skipped — no working ocid endpoint found in D.1b.")
        return

    # Try fetching all releases for this ocid
    candidate_urls = [
        f"{OCDS_HOST}/tenders/{working_ocid}",
        f"{OCDS_HOST}/releases/{working_ocid}",
        f"{OCDS_HOST}/releases?ocid={working_ocid}",
    ]

    for url in candidate_urls:
        code, body = get(url)
        if code != 200 or not body:
            time.sleep(0.2)
            continue

        releases = body.get("releases") or body.get("data") or []
        if isinstance(body.get("data"), dict):
            # single-record response — wrap it
            releases = [body["data"]]

        print(f"  Releases found for ocid {working_ocid}: {len(releases)}")

        cutoff = datetime.fromisoformat(known_date_signed)
        pre_signing = []
        for rel in releases:
            rel_date_str = rel.get("date") or rel.get("dateModified") or ""
            if rel_date_str:
                try:
                    rel_date = datetime.fromisoformat(rel_date_str)
                    if rel_date.tzinfo is None:
                        rel_date = rel_date.replace(tzinfo=timezone.utc)
                    if cutoff.tzinfo is None:
                        cutoff = cutoff.replace(tzinfo=timezone.utc)
                    if rel_date < cutoff:
                        pre_signing.append(rel)
                except ValueError:
                    pass

        if pre_signing:
            print(f"  PRE-SIGNING RELEASES FOUND: {len(pre_signing)}")
            for r in pre_signing[:3]:
                print(f"    date={r.get('date','?')}  tag={r.get('tag','?')}  keys={list(r.keys())[:8]}")
        else:
            print("  No pre-signing releases found for this tender.")

        time.sleep(0.2)
        break


# ── D.3 — Coverage probe ─────────────────────────────────────────────────────

def d3_coverage(from_date: str) -> None:
    """Probe date range, volume, auth requirements, and fetch feasibility."""
    sep(f"D.3 — COVERAGE PROBE")

    # Try fetching the very first available package (from 2016)
    print("  Probing earliest available date (from_date=2016-01-01):")
    candidate_endpoints = [
        (OCDS_HOST + "/packages",        {"from_date": "2016-01-01"}),
        (OCDS_HOST + "/release-packages", {"from_date": "2016-01-01"}),
        (OCDS_HOST + "/releases",        {"from_date": "2016-01-01", "limit": 1}),
    ]
    for url, params in candidate_endpoints:
        code, body = get(url, params)
        if code == 200 and body:
            releases = body.get("releases") or body.get("data") or []
            print(f"  {url}: HTTP {code}, {len(releases)} release(s) in first page")
            next_page = body.get("next_page") or body.get("links", {}).get("next")
            print(f"  Pagination/next: {next_page}")
        time.sleep(0.3)

    # Check if a recent date (2023+) is covered
    print(f"\n  Probing 2023+ coverage (from_date=2023-01-01):")
    for url, params in [
        (OCDS_HOST + "/packages",        {"from_date": "2023-01-01"}),
        (OCDS_HOST + "/release-packages", {"from_date": "2023-01-01"}),
        (OCDS_HOST + "/releases",        {"from_date": "2023-01-01", "limit": 1}),
    ]:
        code, body = get(url, params)
        if code == 200 and body:
            releases = body.get("releases") or body.get("data") or []
            print(f"  {url}: HTTP {code}, {len(releases)} release(s)")
        time.sleep(0.3)

    # Auth check — does any endpoint return 401/403?
    print("\n  Auth requirement: any 401/403 responses above indicate auth needed.")


# ── D.4 — Verdict ─────────────────────────────────────────────────────────────

def d4_verdict(package_findings: dict) -> None:
    """Print the PASS/FAIL verdict and the next steps per doc 06 §7.2 D.4."""
    sep("D.4 — VERDICT")

    multi_rels = package_findings["ocids_with_multiple_releases"]
    total_ocids = package_findings["ocids_seen"]
    earliest = package_findings["earliest_release_date"]
    tags = package_findings["sample_release_tags"]
    endpoint = package_findings["endpoint"]

    covers_2023 = False
    if earliest:
        try:
            yr = int(earliest[:4])
            covers_2023 = yr <= 2023
        except ValueError:
            pass

    has_tender_tag = "tender" in tags
    has_contract_tag = "contract" in tags or "award" in tags
    has_multiple_releases = multi_rels > 0

    print(f"  Endpoint found         : {endpoint or 'NONE'}")
    print(f"  Releases in sample page: {package_findings['release_count']}")
    print(f"  Unique OCIDs           : {total_ocids}")
    print(f"  OCIDs with >1 release  : {multi_rels}")
    print(f"  Earliest release date  : {earliest or 'unknown'}")
    print(f"  Tags seen              : {tags}")
    print(f"  Covers 2023+           : {covers_2023}")

    print()
    if not endpoint:
        print("VERDICT: INCONCLUSIVE — no OCDS endpoint responded with usable data.")
        print("  The host may be down, require auth, or the URL patterns need revision.")
        print("  Record in findings.md §10 and retry with corrected endpoint.")
        return

    if has_multiple_releases:
        print("VERDICT: PASS (provisional) — multiple releases per OCID found.")
        print("  Next steps (doc 06 §7.2 D.4):")
        print("  1. Confirm ≥1 release is strictly pre-signing for a known signed tender.")
        print("  2. Confirm needed fields (CPV, funders, value) survive in pre-signing releases.")
        print("  3. Confirm 2023+ coverage and auth/volume feasibility.")
        print("  4. Decide feed-API vs bulk-file ingestion strategy.")
        print("  5. Record PASS + ingestion plan in docs/findings.md §10.")
    else:
        print("VERDICT: FAIL (provisional) — only one release per OCID in this sample.")
        if not endpoint:
            reason = "no working endpoint"
        elif not covers_2023:
            reason = "coverage does not reach 2023+"
        elif not has_tender_tag:
            reason = "no 'tender' tag (only outcome/contract releases)"
        else:
            reason = "single compiled current-state record per OCID — no pre-signing history"
        print(f"  Primary reason: {reason}")
        print("  → Keep Option B (current-state proxy + field admission) as the sole regime.")
        print("  Record FAIL + reason in docs/findings.md §10.")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Option D probe — OCDS release history check")
    parser.add_argument(
        "--from-date",
        default="2023-01-01",
        metavar="YYYY-MM-DD",
        help="Start date for package/release fetch (default: 2023-01-01)",
    )
    parser.add_argument(
        "--save-sample",
        action="store_true",
        help="Save one fetched release-package to tests/fixtures/ocds_sample_releases.json",
    )
    args = parser.parse_args()

    print(f"Option D probe — {datetime.now().isoformat(timespec='seconds')}")
    print(f"Candidate OCDS host : {OCDS_HOST}")
    print(f"from_date           : {args.from_date}")
    print(f"Known tender        : {KNOWN_TENDER_ID} (UUID {KNOWN_TENDER_UUID})")

    # D.1 — discover working endpoints
    endpoint_results = d1_confirm_source()
    time.sleep(0.5)

    # D.1b — ocid derivation
    working_ocid = d1_ocid_derivation(endpoint_results)
    time.sleep(0.5)

    # D.2 — package granularity (decisive check)
    package_findings = d2_fetch_package_sample(args.from_date, args.save_sample)
    time.sleep(0.5)

    # D.2b — per-tender pre-signing release check
    d2_per_tender_release(working_ocid)
    time.sleep(0.5)

    # D.3 — coverage / auth / volume
    d3_coverage(args.from_date)

    # D.4 — print verdict
    d4_verdict(package_findings)

    print(f"\n{'='*60}")
    print("Record the outcome in docs/findings.md §10.")
    print("=" * 60)
