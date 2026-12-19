#!/usr/bin/env python3
"""Monte Cresta Dr (Belmont, CA 94002) vacant land listing monitor.

Pure Python 3 standard library script designed for scheduled GitHub Actions runs
(or local cron/launchd). Watches Redfin's public Belmont vacant-land CSV feed
for brand-new vacant land / residential lot listings on Monte Cresta Dr,
Belmont, CA 94002.

Behavior:
  - Filters strictly for vacant land / lot listings in Belmont on Monte Cresta Dr
    (with a tight lat/lon bounding box fallback ONLY for undisclosed/unnamed addresses).
  - Deduplicates against persistent state.json by MLS#, normalized Redfin URL /
    Redfin property ID, and specific numbered street address (unnumbered "0 Monte
    Cresta Dr" lots are deduplicated by MLS#/URL so new unnumbered lots still alert).
  - Never alerts on price or status changes to already-known baseline listings.
  - On new listings: opens a GitHub Issue (when GITHUB_TOKEN & GITHUB_REPOSITORY
    are set) and sends an SMTP email alert (defaulting to hza8816415@gmail.com
    when SMTP credentials are configured).
  - Performs a monthly keepalive heartbeat commit to state.json so GitHub Actions
    does not auto-disable scheduled workflows after 60 days of inactivity.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
from email.message import EmailMessage
import io
import json
import os
import pathlib
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Redfin public CSV endpoint: Belmont, CA (region_id=1362, region_type=6),
# Active (status=9), Vacant Land (uipt=5).
REDFIN_CSV_URL = (
    "https://www.redfin.com/stingray/api/gis-csv"
    "?al=1&num_homes=350&region_id=1362&region_type=6&status=9&uipt=5"
)

TARGET_CITY = "Belmont"
TARGET_STATE = "CA"
TARGET_ZIP = "94002"
DEFAULT_NOTIFY_EMAIL = "hza8816415@gmail.com"
DEFAULT_STATE_FILE = pathlib.Path(__file__).resolve().parent / "state.json"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Tight bounding box along Monte Cresta Dr, Belmont, CA 94002.
# Applied ONLY when a Belmont vacant land listing has an empty / undisclosed /
# unnamed street address, preventing false positives on adjacent named streets
# (e.g., Alhambra Dr, Bartlett Way).
MONTE_CRESTA_BBOX = {
    "min_lat": 37.5165,
    "max_lat": 37.5225,
    "min_lon": -122.3125,
    "max_lon": -122.3075,
}

# Known baseline listings as of 2026-12-18 (must NOT trigger alerts, including
# Pending/Contingent lots that might later return to Active status).
KNOWN_BASELINE_LISTINGS: list[dict[str, Any]] = [
    {
        "mls": "ML82067239",
        "address": "2939 Monte Cresta",
        "city": "Belmont",
        "state": "CA",
        "zip": "94002",
        "property_type": "Vacant Land",
        "price": "450000",
        "lot_size": "4434",
        "status": "Active",
        "url": "https://www.redfin.com/CA/Belmont/2939-Monte-Cresta-Dr-94002/home/206964486",
        "latitude": 37.518459,
        "longitude": -122.3115205,
        "note": "Baseline 2026-12-18 (2-parcel bundle: APN 043-232-270 + APN 043-242-020)",
    },
    {
        "mls": "ML82017487",
        "address": "0 Monte Cresta Dr",
        "city": "Belmont",
        "state": "CA",
        "zip": "94002",
        "property_type": "Vacant Land",
        "price": "899000",
        "lot_size": "9729",
        "status": "Pending/Contingent",
        "url": "",
        "latitude": None,
        "longitude": None,
        "note": "Baseline 2026-12-18",
    },
    {
        "mls": "ML82059332",
        "address": "0 Monte Cresta Dr",
        "city": "Belmont",
        "state": "CA",
        "zip": "94002",
        "property_type": "Vacant Land",
        "price": "65000",
        "lot_size": "6120",
        "status": "Contingent",
        "url": "",
        "latitude": None,
        "longitude": None,
        "note": "Baseline 2026-12-18",
    },
]

LABEL_DEFINITIONS: dict[str, dict[str, str]] = {
    "monte-cresta-land": {
        "color": "1d76db",
        "description": "New vacant land / residential lot listing on Monte Cresta Dr, Belmont, CA 94002",
    },
}

MONTE_CRESTA_ADDR_RE = re.compile(r"\bmonte\s*cresta\b", re.IGNORECASE)
MONTE_CRESTA_URL_RE = re.compile(r"monte[-_\s]*cresta", re.IGNORECASE)
REDFIN_HOME_ID_RE = re.compile(r"/home/(\d+)(?:/|$)", re.IGNORECASE)
STREET_SUFFIX_RE = re.compile(
    r"\b(?:dr|drive|rd|road|ave|avenue|st|street|ln|lane|ct|court|way|pl|place|ter|terrace|cir|circle)\.?$",
    re.IGNORECASE,
)
UNDISCLOSED_TOKENS = {
    "undisclosed",
    "address",
    "unknown",
    "tbd",
    "lot",
    "parcel",
    "apn",
    "na",
    "n/a",
    "none",
    "vacant",
    "land",
    "unnumbered",
}
REQUIRED_CSV_COLUMNS = {"PROPERTY TYPE", "ADDRESS", "CITY", "MLS#"}


def normalize_mls(raw: str) -> str:
    """Normalize an MLS identifier for deduplication."""
    return re.sub(r"\s+", "", (raw or "").strip()).upper()


def normalize_url(raw: str) -> str:
    """Normalize a listing URL (lowercase host/path, strip query/fragment/trailing slash)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return cleaned.lower().rstrip("/")
    scheme = "https"
    host = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return f"{scheme}://{host}{path}"


def extract_redfin_home_id(url: str) -> str:
    """Extract the stable numeric Redfin property ID from /home/<id> URLs."""
    m = REDFIN_HOME_ID_RE.search(url or "")
    return m.group(1) if m else ""


def normalize_specific_address(address: str) -> str:
    """Normalize a specific numbered street address for deduplication.

    Returns an empty string for blank, undisclosed, or unnumbered placeholder
    addresses (such as "0 Monte Cresta Dr" or "00 Monte Cresta Dr"), because
    distinct vacant lots on the same street frequently share "0 <Street>" and
    must be deduplicated by MLS# / URL instead.
    """
    cleaned = re.sub(r"[^\w\s]", " ", (address or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    match = re.match(r"^([1-9]\d*[a-z]?)\s+(.+)$", cleaned)
    if not match:
        return ""
    street_num, street_rest = match.group(1), match.group(2).strip()
    # Strip trailing unit/suite noise or street type suffix so
    # "2939 Monte Cresta" and "2939 Monte Cresta Dr" match identically.
    street_rest = STREET_SUFFIX_RE.sub("", street_rest).strip()
    if not street_rest:
        return ""
    return f"{street_num} {street_rest}"


def is_undisclosed_or_unnamed_address(address: str) -> bool:
    """Return True if an address is empty, undisclosed, or has no real street name."""
    cleaned = (address or "").strip().lower()
    if not cleaned:
        return True
    tokens = re.findall(r"[a-z]+", cleaned)
    if not tokens:
        return True
    return all(tok in UNDISCLOSED_TOKENS for tok in tokens)


def parse_float(raw: Any) -> float | None:
    """Safely parse a float from CSV/JSON values."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def is_in_monte_cresta_bbox(lat: float | None, lon: float | None) -> bool:
    """Return True if (lat, lon) falls inside the tight Monte Cresta Dr bounding box."""
    if lat is None or lon is None:
        return False
    return (
        MONTE_CRESTA_BBOX["min_lat"] <= lat <= MONTE_CRESTA_BBOX["max_lat"]
        and MONTE_CRESTA_BBOX["min_lon"] <= lon <= MONTE_CRESTA_BBOX["max_lon"]
    )


def is_vacant_land_property_type(prop_type: str) -> bool:
    """Return True only for vacant land / residential lot property types."""
    pt = (prop_type or "").strip().lower()
    if not pt:
        return False
    excluded = ("single family", "condo", "townhouse", "multi-family", "multifamily", "mobile", "co-op")
    if any(ex in pt for ex in excluded):
        return False
    return ("land" in pt) or ("lot" in pt)


def is_for_sale_status(status: str) -> bool:
    """Return True for active/for-sale listings (excluding sold/closed)."""
    st = (status or "").strip().lower()
    if not st:
        return True
    return st not in {"sold", "closed", "expired", "withdrawn", "canceled", "cancelled"}


def find_url_column(fieldnames: list[str] | None) -> str | None:
    """Locate the Redfin CSV URL column (which includes a CMA disclaimer suffix)."""
    if not fieldnames:
        return None
    for name in fieldnames:
        stripped = (name or "").strip()
        upper = stripped.upper()
        if upper == "URL" or upper.startswith("URL (") or upper.startswith("URL "):
            return name
    return None


def fetch_redfin_csv(url: str = REDFIN_CSV_URL, retries: int = 3, timeout: int = 25) -> str:
    """Fetch Redfin CSV text using stdlib urllib with retries and validation."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/csv,application/csv,text/plain,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Referer": "https://www.redfin.com/city/1362/CA/Belmont",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"Unexpected HTTP status {status}")
                charset = resp.headers.get_content_charset() or "utf-8"
                raw_bytes = resp.read()
                text = raw_bytes.decode(charset, errors="replace")
                # Strip UTF-8 BOM if present
                text = text.lstrip("\ufeff")
                validate_redfin_csv_header(text)
                return text
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to fetch Redfin CSV after {retries} attempts: {last_err}")


def validate_redfin_csv_header(csv_text: str) -> None:
    """Verify the response is actually a Redfin MLS CSV and not an HTML block page."""
    stripped = csv_text.lstrip()
    if not stripped:
        raise RuntimeError("Redfin CSV response was empty.")
    if stripped[:256].lower().startswith(("<!doctype", "<html")):
        raise RuntimeError("Redfin returned an HTML page instead of CSV (possible bot block).")
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header:
        raise RuntimeError("Redfin CSV response contained no header row.")
    header_set = {col.strip().upper() for col in header if col is not None}
    missing = REQUIRED_CSV_COLUMNS - header_set
    if missing:
        raise RuntimeError(f"Redfin CSV missing expected columns: {sorted(missing)}")


def parse_redfin_csv(csv_text: str) -> tuple[list[dict[str, Any]], int]:
    """Parse Redfin CSV and return (matching_monte_cresta_land_listings, total_valid_rows).

    Skips MLS disclaimer rows (where both ADDRESS and MLS# are empty).
    """
    validate_redfin_csv_header(csv_text)
    reader = csv.DictReader(io.StringIO(csv_text))
    url_col = find_url_column(list(reader.fieldnames or []))

    total_valid_rows = 0
    matched: list[dict[str, Any]] = []

    for row in reader:
        if not row:
            continue
        address = (row.get("ADDRESS") or "").strip()
        mls = normalize_mls(row.get("MLS#") or "")

        # Line 2 of Redfin CSV is an MLS disclaimer row with empty ADDRESS and MLS#.
        if not address and not mls:
            continue

        total_valid_rows += 1

        city = (row.get("CITY") or "").strip()
        state = (row.get("STATE OR PROVINCE") or "").strip()
        zip_code = (row.get("ZIP OR POSTAL CODE") or "").strip()
        prop_type = (row.get("PROPERTY TYPE") or "").strip()
        status = (row.get("STATUS") or "").strip()
        url = (row.get(url_col) or "").strip() if url_col else ""
        lat = parse_float(row.get("LATITUDE"))
        lon = parse_float(row.get("LONGITUDE"))

        # Must be in Belmont (or 94002 if city blank)
        if city:
            if city.lower() != TARGET_CITY.lower():
                continue
        elif zip_code != TARGET_ZIP:
            continue

        # Must be vacant land / lot (exclude single-family homes, condos, etc.)
        if not is_vacant_land_property_type(prop_type):
            continue

        # Must be a for-sale listing
        if not is_for_sale_status(status):
            continue

        match_reason = ""
        if MONTE_CRESTA_ADDR_RE.search(address):
            match_reason = "address"
        elif url and MONTE_CRESTA_URL_RE.search(url):
            match_reason = "url"
        elif is_undisclosed_or_unnamed_address(address) and is_in_monte_cresta_bbox(lat, lon):
            match_reason = "bounding_box"
        else:
            continue

        matched.append(
            {
                "mls": mls,
                "address": address or "Undisclosed Address",
                "raw_address": address,
                "city": city or TARGET_CITY,
                "state": state or TARGET_STATE,
                "zip": zip_code or TARGET_ZIP,
                "property_type": prop_type,
                "price": (row.get("PRICE") or "").strip(),
                "lot_size": (row.get("LOT SIZE") or "").strip(),
                "square_feet": (row.get("SQUARE FEET") or "").strip(),
                "days_on_market": (row.get("DAYS ON MARKET") or "").strip(),
                "status": status,
                "location": (row.get("LOCATION") or "").strip(),
                "source": (row.get("SOURCE") or "").strip(),
                "url": url,
                "latitude": lat,
                "longitude": lon,
                "match_reason": match_reason,
            }
        )

    return matched, total_valid_rows


def listing_dedup_keys(listing: dict[str, Any]) -> dict[str, str]:
    """Compute deduplication identifiers for a listing."""
    mls = normalize_mls(listing.get("mls") or "")
    norm_url = normalize_url(listing.get("url") or "")
    redfin_id = extract_redfin_home_id(norm_url)
    raw_addr = listing.get("raw_address")
    addr_for_norm = raw_addr if raw_addr is not None else (listing.get("address") or "")
    norm_addr = normalize_specific_address(addr_for_norm)
    fallback_fp = ""
    if not mls and not norm_url and not norm_addr:
        # Rare edge case: no MLS#, no URL, and unnumbered/undisclosed address.
        fallback_fp = "|".join(
            [
                (listing.get("address") or "").strip().lower(),
                str(listing.get("lot_size") or "").strip(),
                str(listing.get("latitude") or ""),
                str(listing.get("longitude") or ""),
            ]
        )
    return {
        "mls": mls,
        "url": norm_url,
        "redfin_id": redfin_id,
        "address": norm_addr,
        "fallback_fp": fallback_fp,
    }


def is_listing_known(listing: dict[str, Any], state: dict[str, Any]) -> bool:
    """Return True if the listing matches any known baseline / previously seen key."""
    seen_mls = {normalize_mls(m) for m in state.get("seen_mls", []) if m}
    seen_urls = {normalize_url(u).lower() for u in state.get("seen_urls", []) if u}
    seen_redfin_ids = {str(i).strip() for i in state.get("seen_redfin_ids", []) if i}
    seen_addresses = {a.strip().lower() for a in state.get("seen_addresses", []) if a}
    seen_fallbacks = {f for f in state.get("seen_fallbacks", []) if f}

    keys = listing_dedup_keys(listing)
    if keys["mls"] and keys["mls"] in seen_mls:
        return True
    if keys["url"] and keys["url"].lower() in seen_urls:
        return True
    if keys["redfin_id"] and keys["redfin_id"] in seen_redfin_ids:
        return True
    if keys["address"] and keys["address"] in seen_addresses:
        return True
    if keys["fallback_fp"] and keys["fallback_fp"] in seen_fallbacks:
        return True
    return False


def detect_new_listings(
    prev_state: dict[str, Any],
    live_listings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return only brand-new listings not present in prev_state (deduped within run)."""
    new_listings: list[dict[str, Any]] = []
    # Work against a shallow copy of seen sets so duplicate rows within the same
    # CSV do not produce duplicate alerts.
    working_state: dict[str, Any] = {
        "seen_mls": list(prev_state.get("seen_mls", [])),
        "seen_urls": list(prev_state.get("seen_urls", [])),
        "seen_redfin_ids": list(prev_state.get("seen_redfin_ids", [])),
        "seen_addresses": list(prev_state.get("seen_addresses", [])),
        "seen_fallbacks": list(prev_state.get("seen_fallbacks", [])),
    }

    for listing in live_listings:
        if is_listing_known(listing, working_state):
            continue
        new_listings.append(listing)
        keys = listing_dedup_keys(listing)
        if keys["mls"]:
            working_state["seen_mls"].append(keys["mls"])
        if keys["url"]:
            working_state["seen_urls"].append(keys["url"])
        if keys["redfin_id"]:
            working_state["seen_redfin_ids"].append(keys["redfin_id"])
        if keys["address"]:
            working_state["seen_addresses"].append(keys["address"])
        if keys["fallback_fp"]:
            working_state["seen_fallbacks"].append(keys["fallback_fp"])

    return new_listings


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _compact_listing_record(listing: dict[str, Any], first_seen_utc: str) -> dict[str, Any]:
    record: dict[str, Any] = {
        "mls": normalize_mls(listing.get("mls") or ""),
        "address": listing.get("address") or "",
        "city": listing.get("city") or TARGET_CITY,
        "state": listing.get("state") or TARGET_STATE,
        "zip": listing.get("zip") or TARGET_ZIP,
        "property_type": listing.get("property_type") or "Vacant Land",
        "price": str(listing.get("price") or ""),
        "lot_size": str(listing.get("lot_size") or ""),
        "status": listing.get("status") or "",
        "url": normalize_url(listing.get("url") or ""),
        "first_seen_utc": first_seen_utc,
    }
    if listing.get("latitude") is not None:
        record["latitude"] = listing["latitude"]
    if listing.get("longitude") is not None:
        record["longitude"] = listing["longitude"]
    if listing.get("note"):
        record["note"] = listing["note"]
    return record


def build_state_snapshot(
    listings_to_record: list[dict[str, Any]],
    prev_state: dict[str, Any] | None = None,
    now_utc: dt.datetime | None = None,
    include_known_baseline: bool = False,
) -> dict[str, Any]:
    """Build updated state.json preserving all previously seen listing keys."""
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    seen_mls: list[str] = list((prev_state or {}).get("seen_mls", []))
    seen_urls: list[str] = list((prev_state or {}).get("seen_urls", []))
    seen_redfin_ids: list[str] = list((prev_state or {}).get("seen_redfin_ids", []))
    seen_addresses: list[str] = list((prev_state or {}).get("seen_addresses", []))
    seen_fallbacks: list[str] = list((prev_state or {}).get("seen_fallbacks", []))
    known_listings: list[dict[str, Any]] = list((prev_state or {}).get("known_listings", []))

    existing_mls_in_records = {
        normalize_mls(item.get("mls") or "") for item in known_listings if item.get("mls")
    }
    existing_urls_in_records = {
        normalize_url(item.get("url") or "") for item in known_listings if item.get("url")
    }

    combined: list[dict[str, Any]] = []
    if include_known_baseline:
        combined.extend(KNOWN_BASELINE_LISTINGS)
    combined.extend(listings_to_record)

    for listing in combined:
        keys = listing_dedup_keys(listing)
        _append_unique(seen_mls, keys["mls"])
        _append_unique(seen_urls, keys["url"])
        _append_unique(seen_redfin_ids, keys["redfin_id"])
        _append_unique(seen_addresses, keys["address"])
        _append_unique(seen_fallbacks, keys["fallback_fp"])

        already_in_records = (
            (keys["mls"] and keys["mls"] in existing_mls_in_records)
            or (keys["url"] and keys["url"] in existing_urls_in_records)
        )
        if not already_in_records:
            known_listings.append(_compact_listing_record(listing, now_iso))
            if keys["mls"]:
                existing_mls_in_records.add(keys["mls"])
            if keys["url"]:
                existing_urls_in_records.add(keys["url"])

    last_hb_month = (prev_state or {}).get("last_heartbeat_month") or now.strftime("%Y-%m")
    last_hb_utc = (prev_state or {}).get("last_heartbeat_utc") or now_iso

    return {
        "schema_version": 1,
        "monitor": "monte-cresta-vacant-land",
        "target": "Monte Cresta Dr, Belmont, CA 94002",
        "source_url": REDFIN_CSV_URL,
        "last_heartbeat_month": last_hb_month,
        "last_heartbeat_utc": last_hb_utc,
        "seen_mls": seen_mls,
        "seen_urls": seen_urls,
        "seen_redfin_ids": seen_redfin_ids,
        "seen_addresses": seen_addresses,
        "seen_fallbacks": seen_fallbacks,
        "known_listings": known_listings,
    }


def format_price(raw: str) -> str:
    cleaned = re.sub(r"[^\d.]", "", raw or "")
    if not cleaned:
        return "N/A"
    try:
        return f"${int(float(cleaned)):,}"
    except ValueError:
        return raw


def format_sqft(raw: str) -> str:
    cleaned = re.sub(r"[^\d.]", "", raw or "")
    if not cleaned:
        return "N/A"
    try:
        return f"{int(float(cleaned)):,} sq ft"
    except ValueError:
        return raw


def format_listing_markdown(listing: dict[str, Any]) -> str:
    """Render a single new land listing as a clean markdown bullet block."""
    addr = listing.get("address") or "Undisclosed Address"
    city = listing.get("city") or TARGET_CITY
    state = listing.get("state") or TARGET_STATE
    zip_code = listing.get("zip") or TARGET_ZIP
    price = format_price(listing.get("price") or "")
    lot_size = format_sqft(listing.get("lot_size") or "")
    mls = listing.get("mls") or "N/A"
    status = listing.get("status") or "Active"
    prop_type = listing.get("property_type") or "Vacant Land"
    dom = listing.get("days_on_market") or "N/A"
    url = listing.get("url") or ""
    match_reason = listing.get("match_reason") or "address"

    header = f"### {addr}, {city}, {state} {zip_code}"
    if url:
        header = f"### [{addr}, {city}, {state} {zip_code}]({url})"

    lines = [
        header,
        f"- **Price:** {price}",
        f"- **Lot Size:** {lot_size}",
        f"- **Property Type:** {prop_type}",
        f"- **Status:** {status} (Days on Market: {dom})",
        f"- **MLS#:** `{mls}`",
    ]
    if listing.get("latitude") is not None and listing.get("longitude") is not None:
        lines.append(f"- **Coordinates:** `{listing['latitude']}, {listing['longitude']}`")
    if match_reason == "bounding_box":
        lines.append("- **Match Note:** Matched via tight Monte Cresta Dr lat/lon bounding box (undisclosed/unnumbered address)")
    if url:
        lines.append(f"- **Redfin URL:** {url}")
    return "\n".join(lines)


def format_alert(new_listings: list[dict[str, Any]], now_utc: dt.datetime) -> tuple[str, str]:
    """Build GitHub Issue / email subject and markdown body for new land listings."""
    date_str = now_utc.strftime("%Y-%m-%d")
    count = len(new_listings)
    if count == 1:
        first = new_listings[0]
        price = format_price(first.get("price") or "")
        addr = first.get("address") or "Undisclosed Lot"
        title = f"🏡 New Vacant Land Listing on Monte Cresta Dr: {addr} ({price}) [{date_str}]"
    else:
        title = f"🏡 {count} New Vacant Land Listings on Monte Cresta Dr, Belmont ({date_str})"

    body_parts = [
        f"Automated daily check on **{now_utc.strftime('%Y-%m-%d %H:%M UTC')}** detected "
        f"**{count}** new vacant land / residential lot listing(s) on **Monte Cresta Dr, Belmont, CA 94002**.",
        "## New Listing Details\n\n" + "\n\n".join(format_listing_markdown(item) for item in new_listings),
        "---\n"
        f"Data source: Redfin Belmont Vacant Land CSV (`region_id=1362`, `uipt=5`, `status=9`)\n"
        f"{REDFIN_CSV_URL}",
    ]
    return title, "\n\n".join(body_parts) + "\n"


def github_api_request(
    method: str,
    path: str,
    token: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Call GitHub REST API using pure stdlib urllib."""
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MonteCrestaLandMonitor/1.0",
    }
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body


def ensure_labels(repo: str, token: str, labels: list[str]) -> None:
    """Idempotently create required issue labels on the repository."""
    for name in labels:
        meta = LABEL_DEFINITIONS.get(name, {"color": "ededed", "description": ""})
        status, body = github_api_request(
            "POST",
            f"/repos/{repo}/labels",
            token,
            {
                "name": name,
                "color": meta["color"],
                "description": meta["description"],
            },
        )
        if status not in (200, 201, 422):
            print(f"[warn] Could not ensure label '{name}': HTTP {status} {body}", file=sys.stderr)


def create_github_issue(
    repo: str,
    token: str,
    title: str,
    body: str,
    labels: list[str],
    assignee: str | None,
) -> str:
    """Create a GitHub Issue and return its HTML URL."""
    ensure_labels(repo, token, labels)
    payload: dict[str, Any] = {
        "title": title,
        "body": body,
        "labels": labels,
    }
    if assignee:
        payload["assignees"] = [assignee]

    status, resp = github_api_request("POST", f"/repos/{repo}/issues", token, payload)
    if status not in (200, 201):
        raise RuntimeError(f"Failed to create GitHub Issue: HTTP {status} {resp}")
    return str(resp.get("html_url", ""))


def parse_recipient_emails(raw: str) -> list[str]:
    """Parse a comma/semicolon/whitespace-separated list of recipient email addresses."""
    parts = re.split(r"[,;\s]+", raw.strip())
    return [p for p in parts if p and "@" in p]


def send_email_notification(subject: str, body_markdown: str, issue_url: str = "") -> bool:
    """Send an email notification using pure stdlib smtplib if SMTP secrets are configured.

    Defaults recipient to DEFAULT_NOTIFY_EMAIL if NOTIFY_EMAILS is unset.
    Never prints credentials or email addresses to stdout/stderr.
    """
    username = (os.environ.get("SMTP_USERNAME") or "").strip()
    password = (os.environ.get("SMTP_PASSWORD") or "").replace(" ", "").strip()
    raw_recipients = (os.environ.get("NOTIFY_EMAILS") or "").strip() or DEFAULT_NOTIFY_EMAIL
    recipients = parse_recipient_emails(raw_recipients)

    if not username or not password or not recipients:
        print("[info] Email notifications not configured (SMTP_USERNAME/SMTP_PASSWORD); skipping.")
        return False

    host = (os.environ.get("SMTP_HOST") or "").strip() or "smtp.gmail.com"
    port_raw = (os.environ.get("SMTP_PORT") or "").strip()
    port = int(port_raw) if port_raw else 465

    text_body = body_markdown
    if issue_url:
        text_body = f"GitHub Issue: {issue_url}\n\n{body_markdown}"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Monte Cresta Land Monitor <{username}>"
    msg["To"] = ", ".join(recipients)
    msg.set_content(text_body)

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=20) as server:
            server.login(username, password)
            server.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(username, password)
            server.send_message(msg)

    print(f"[ok] Sent email notification to {len(recipients)} recipient(s).")
    return True


def write_github_output(outputs: dict[str, str]) -> None:
    """Append key=value pairs to $GITHUB_OUTPUT when running in GitHub Actions."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as fh:
        for k, v in outputs.items():
            fh.write(f"{k}={v}\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Monitor Redfin for new vacant land listings on Monte Cresta Dr, Belmont, CA 94002."
    )
    parser.add_argument(
        "--state-file",
        default=str(DEFAULT_STATE_FILE),
        help="Path to persistent baseline state JSON file.",
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="Initialize baseline state.json from known baseline + current live listings without alerting.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and diff without writing state.json, opening issues, or sending emails.",
    )
    parser.add_argument(
        "--force-heartbeat",
        action="store_true",
        help="Force a monthly keepalive heartbeat update to state.json.",
    )
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Send a test GitHub Issue and email notification to verify delivery (does not alter state.json).",
    )
    args = parser.parse_args(argv)

    state_path = pathlib.Path(args.state_file)
    now_utc = dt.datetime.now(dt.timezone.utc)
    current_month = now_utc.strftime("%Y-%m")

    prev_state: dict[str, Any] | None = None
    if state_path.exists():
        prev_state = json.loads(state_path.read_text(encoding="utf-8"))

    errors: list[str] = []
    try:
        csv_text = fetch_redfin_csv(REDFIN_CSV_URL)
        live_listings, total_valid_rows = parse_redfin_csv(csv_text)
        print(
            f"[ok] Fetched Redfin Belmont vacant land CSV: "
            f"{total_valid_rows} valid row(s), {len(live_listings)} Monte Cresta Dr match(es)."
        )
    except Exception as exc:
        print(f"[error] Redfin fetch/parse failed: {exc}", file=sys.stderr)
        write_github_output(
            {
                "state_changed": "false",
                "commit_message": "",
                "had_errors": "true",
            }
        )
        return 1

    # First-time baseline initialization
    if args.init or prev_state is None:
        snapshot = build_state_snapshot(
            live_listings,
            prev_state=None,
            now_utc=now_utc,
            include_known_baseline=True,
        )
        if not args.dry_run:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            print(f"[ok] Wrote initial baseline ({len(snapshot['seen_mls'])} MLS# entries) to {state_path}")
        else:
            print(f"[dry-run] Would write initial baseline ({len(snapshot['seen_mls'])} MLS# entries) to {state_path}")
        write_github_output(
            {
                "state_changed": "false" if args.dry_run else "true",
                "commit_message": "chore: initialize Monte Cresta Dr land monitor baseline state",
                "had_errors": "false",
            }
        )
        return 0

    new_listings = detect_new_listings(prev_state, live_listings)

    # Monthly keepalive heartbeat: triggers on the first run of each new month
    # so GitHub Actions does not auto-disable scheduled workflows after 60 days.
    needs_heartbeat = args.force_heartbeat or (
        now_utc.day >= 1 and prev_state.get("last_heartbeat_month") != current_month
    )

    state_changed = False
    commit_message = ""

    if new_listings:
        title, body = format_alert(new_listings, now_utc)
        print(f"[change] {title}")

        if args.dry_run:
            print("[dry-run] Would send alert:")
            print(body)
        else:
            issue_url = ""
            token = os.environ.get("GITHUB_TOKEN")
            repo = os.environ.get("GITHUB_REPOSITORY")
            assignee = os.environ.get("ISSUE_ASSIGNEE") or (
                repo.split("/")[0] if repo and "/" in repo else None
            )
            if token and repo:
                try:
                    issue_url = create_github_issue(
                        repo, token, title, body, ["monte-cresta-land"], assignee
                    )
                    print(f"[ok] Opened GitHub Issue: {issue_url}")
                except Exception as exc:
                    errors.append(f"github_issue: {type(exc).__name__}")
                    print(f"[error] GitHub Issue creation failed: {exc}", file=sys.stderr)
            else:
                print(
                    "[info] GITHUB_TOKEN or GITHUB_REPOSITORY not set; skipping GitHub Issue creation."
                )

            email_sent = False
            try:
                email_sent = send_email_notification(title, body, issue_url=issue_url)
            except Exception as exc:
                errors.append(f"email_notification: {type(exc).__name__}")
                print(f"[error] Email notification failed: {type(exc).__name__}: {exc}", file=sys.stderr)

            if errors and not issue_url and not email_sent:
                print(
                    "[warn] All configured alert channels failed; leaving state.json unchanged so next run retries.",
                    file=sys.stderr,
                )
            else:
                new_state = build_state_snapshot(new_listings, prev_state=prev_state, now_utc=now_utc)
                if needs_heartbeat:
                    new_state["last_heartbeat_month"] = current_month
                    new_state["last_heartbeat_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                state_path.write_text(
                    json.dumps(new_state, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
                state_changed = True
                commit_message = (
                    f"chore: record {len(new_listings)} new Monte Cresta land listing(s) "
                    f"[{now_utc.strftime('%Y-%m-%d')}]"
                )
    elif args.test_alert:
        date_str = now_utc.strftime("%Y-%m-%d")
        title = f"🧪 Test Alert: Monte Cresta Dr Vacant Land Monitor Verified ({date_str})"
        current_lines = (
            "\n".join(
                f"- **{item['address']}** — {format_price(item['price'])}, "
                f"{format_sqft(item['lot_size'])}, `MLS# {item['mls'] or 'N/A'}` ({item['status']})"
                for item in live_listings
            )
            if live_listings
            else "- No active vacant land listings currently returned on Monte Cresta Dr."
        )
        body = (
            f"This is a manual **test notification** triggered on **{now_utc.strftime('%Y-%m-%d %H:%M UTC')}** "
            "to confirm GitHub Issue alerts and SMTP email notifications are working.\n\n"
            "## Current Live Redfin Status (No New Listings)\n"
            f"- **Belmont Vacant Land CSV rows parsed:** {total_valid_rows}\n"
            f"- **Active Monte Cresta Dr matches (all already in baseline):** {len(live_listings)}\n"
            f"{current_lines}\n\n"
            "You can safely close this test issue. Future daily runs (9:00 AM PT) will stay silent until a new land listing appears.\n"
        )
        if args.dry_run:
            print("[dry-run] Would send test alert:")
            print(body)
        else:
            issue_url = ""
            token = os.environ.get("GITHUB_TOKEN")
            repo = os.environ.get("GITHUB_REPOSITORY")
            assignee = os.environ.get("ISSUE_ASSIGNEE") or (
                repo.split("/")[0] if repo and "/" in repo else None
            )
            if token and repo:
                try:
                    issue_url = create_github_issue(
                        repo, token, title, body, ["monte-cresta-land"], assignee
                    )
                    print(f"[ok] Opened test GitHub Issue: {issue_url}")
                except Exception as exc:
                    errors.append(f"github_issue: {type(exc).__name__}")
                    print(f"[error] Test GitHub Issue creation failed: {exc}", file=sys.stderr)
            else:
                print("[info] GITHUB_TOKEN or GITHUB_REPOSITORY not set; skipping test issue creation.")

            try:
                send_email_notification(title, body, issue_url=issue_url)
            except Exception as exc:
                errors.append(f"email_notification: {type(exc).__name__}")
                print(f"[error] Email notification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    elif needs_heartbeat:
        print(f"[heartbeat] Recording monthly keepalive heartbeat for {current_month}")
        if not args.dry_run:
            new_state = build_state_snapshot([], prev_state=prev_state, now_utc=now_utc)
            new_state["last_heartbeat_month"] = current_month
            new_state["last_heartbeat_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            state_path.write_text(
                json.dumps(new_state, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            state_changed = True
            commit_message = f"chore: Monte Cresta monitor monthly keepalive heartbeat ({current_month})"
    else:
        print("[ok] No new Monte Cresta Dr vacant land listings detected.")

    write_github_output(
        {
            "state_changed": "true" if state_changed else "false",
            "commit_message": commit_message,
            "had_errors": "true" if errors else "false",
        }
    )

    if errors:
        print(f"[error] Completed with {len(errors)} error(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
