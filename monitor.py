#!/usr/bin/env python3
"""Pigeon Point Lighthouse restoration & reopening monitor.

Pure Python 3 standard library script designed for scheduled GitHub Actions runs.
Monitors three official/partner pages:
  1. https://www.parks.ca.gov/pigeonpoint
     - Closure notice: "The lighthouse is closed until the structure is fully restored."
     - "Visiting Pigeon Point Light Station" section text
  2. https://www.parks.ca.gov/?page_id=28003
     - Dated entries under "Progress Update"
  3. https://www.coastsidestateparks.org/pplh-restoration/
     - "/articles/" restoration update links

Stores baseline state in state.json, opens a GitHub Issue assigned to the
repository owner on changes (labeled `reopening-alert` and/or `progress-update`),
and performs a 1st-of-month keepalive heartbeat so GitHub Actions scheduled
workflows are not auto-disabled after 60 days of inactivity.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
from email.message import EmailMessage
import hashlib
import html
from html.parser import HTMLParser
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

# Monitored URLs
URL_PARKS_MAIN = "https://www.parks.ca.gov/pigeonpoint"
URL_PARKS_RESTORATION = "https://www.parks.ca.gov/?page_id=28003"
URL_CSPA_RESTORATION = "https://www.coastsidestateparks.org/pplh-restoration/"

CLOSURE_NOTICE = "The lighthouse is closed until the structure is fully restored."

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 "
    "(PigeonPointLighthouseMonitor/1.0)"
)

# Keywords indicating potential reopening when found in NEWLY ADDED / CHANGED text.
REOPENING_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("reopen", re.compile(r"\bre-?open(?:s|ed|ing)?\b", re.IGNORECASE)),
    ("now open", re.compile(r"\bnow\s+open\b", re.IGNORECASE)),
    ("open to the public", re.compile(r"\bopen\s+to\s+(?:the\s+)?public\b", re.IGNORECASE)),
    ("open for tours", re.compile(r"\bopen\s+for\s+(?:public\s+)?tours?\b", re.IGNORECASE)),
    ("tours resume", re.compile(r"\btours?\s+(?:will\s+)?resum(?:e|ing|ed)\b", re.IGNORECASE)),
    ("tower tours", re.compile(r"\btower\s+tours?\b", re.IGNORECASE)),
    ("grand opening", re.compile(r"\bgrand\s+re-?opening\b", re.IGNORECASE)),
    ("ribbon cutting", re.compile(r"\bribbon[\s-]+cutting\b", re.IGNORECASE)),
    ("restoration complete", re.compile(r"\brestoration\s+(?:is\s+|has\s+been\s+)?complet(?:e|ed)\b", re.IGNORECASE)),
    ("fully restored", re.compile(r"\b(?:is|now|has\s+been)\s+fully\s+restored\b", re.IGNORECASE)),
    ("welcome visitors back", re.compile(r"\bwelcom(?:e|ing)\s+visitors\s+back\b", re.IGNORECASE)),
    ("climb the tower", re.compile(r"\bclimb(?:ing)?\s+the\s+(?:lighthouse\s+)?tower\b", re.IGNORECASE)),
]

# Matches standalone date headings under "Progress Update", e.g.:
# "April 2026", "June 25, 2024", "Spring 2027", "Dec. 12, 2026"
DATE_HEADING_RE = re.compile(
    r"^(?:"
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sep\.?|Sept\.?|Oct\.?|Nov\.?|Dec\.?"
    r"|Spring|Summer|Fall|Autumn|Winter)"
    r"\s+(?:\d{1,2},?\s+)?20\d{2}"
    r")[:.\-–—]?$",
    re.IGNORECASE,
)

LABEL_DEFINITIONS: dict[str, dict[str, str]] = {
    "reopening-alert": {
        "color": "d93f0b",
        "description": "Urgent alert: Pigeon Point Lighthouse closure notice removed or reopening keywords detected",
    },
    "progress-update": {
        "color": "0e8a16",
        "description": "Restoration progress update detected on a monitored Pigeon Point Lighthouse page",
    },
}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def clean_inline_text(raw: str) -> str:
    """Decode HTML entities, strip invisible characters, and collapse whitespace."""
    text = html.unescape(raw)
    text = text.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    # Normalize curly quotes/dashes lightly for stable comparisons
    text = re.sub(r"[ \t\r\n]+", " ", text)
    return text.strip()


def strip_html_to_lines(fragment: str) -> list[str]:
    """Convert an HTML fragment into clean non-empty text lines preserving block breaks."""
    class _BlockTextParser(HTMLParser):
        BLOCK_TAGS = {
            "p", "div", "br", "hr", "li", "tr",
            "h1", "h2", "h3", "h4", "h5", "h6",
            "section", "article", "blockquote",
        }
        SKIP_TAGS = {"script", "style", "noscript"}

        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.parts: list[str] = []
            self.skip_depth = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in self.SKIP_TAGS:
                self.skip_depth += 1
            elif self.skip_depth == 0 and t in self.BLOCK_TAGS:
                self.parts.append("\n")

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t in self.SKIP_TAGS and self.skip_depth > 0:
                self.skip_depth -= 1
            elif self.skip_depth == 0 and t in self.BLOCK_TAGS:
                self.parts.append("\n")

        def handle_data(self, data: str) -> None:
            if self.skip_depth == 0:
                self.parts.append(data)

    parser = _BlockTextParser()
    parser.feed(fragment)
    parser.close()

    joined = "".join(parser.parts)
    lines: list[str] = []
    for raw_line in joined.splitlines():
        cleaned = clean_inline_text(raw_line)
        if cleaned:
            lines.append(cleaned)
    return lines


def fetch_url(url: str, retries: int = 3, timeout: int = 25) -> str:
    """Fetch a URL using urllib with retries and exponential backoff."""
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                raw_bytes = resp.read()
                return raw_bytes.decode(charset, errors="replace")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * attempt)
    raise RuntimeError(f"Failed to fetch {url} after {retries} attempts: {last_err}")


def parse_parks_main(page_html: str) -> dict[str, Any]:
    """Parse https://www.parks.ca.gov/pigeonpoint.

    Tracks:
      - Presence of the closure notice sentence
      - Normalized text & SHA-256 of the "Visiting Pigeon Point Light Station" section
    """
    full_text = " ".join(strip_html_to_lines(page_html))
    closure_present = CLOSURE_NOTICE.lower() in full_text.lower()

    section_match = re.search(
        r"<h2\b[^>]*>.*?Visiting(?:\s|&nbsp;|&#160;)+Pigeon(?:\s|&nbsp;|&#160;)+Point(?:\s|&nbsp;|&#160;)+Light(?:\s|&nbsp;|&#160;)+Station.*?</h2>(.*?)(?=<h2\b|$)",
        page_html,
        re.IGNORECASE | re.DOTALL,
    )

    if section_match:
        lines = strip_html_to_lines(section_match.group(1))
        section_text = "\n".join(lines)
        section_found = True
    else:
        section_text = ""
        section_found = False

    return {
        "url": URL_PARKS_MAIN,
        "closure_notice_present": closure_present,
        "visiting_section_found": section_found,
        "visiting_section_sha256": sha256_text(section_text) if section_found else "",
        "visiting_section_text": section_text,
    }


def parse_parks_restoration(page_html: str) -> dict[str, Any]:
    """Parse https://www.parks.ca.gov/?page_id=28003.

    Tracks dated entries under the "Progress Update" heading.
    """
    section_match = re.search(
        r"<h2\b[^>]*>.*?Progress(?:\s|&nbsp;|&#160;)+Update.*?</h2>(.*?)(?=Useful(?:\s|&nbsp;|&#160;)+Links|<h2\b|$)",
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not section_match:
        return {
            "url": URL_PARKS_RESTORATION,
            "section_found": False,
            "entries": [],
        }

    section_html = section_match.group(1)

    # Extract block-level <p>, <h3>, <h4> elements in document order.
    # Photo gallery rows use <div class="col-md-4"> rather than <p>, so
    # extracting <p>/<h3>/<h4> cleanly captures date headings and prose.
    block_pattern = re.compile(r"<(p|h3|h4)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
    entries: list[dict[str, str]] = []
    current_date: str | None = None
    current_paragraphs: list[str] = []

    def _flush() -> None:
        if current_date is None:
            return
        body = "\n".join(current_paragraphs).strip()
        excerpt = body[:350] + ("..." if len(body) > 350 else "")
        entries.append(
            {
                "date": current_date,
                "sha256": sha256_text(body),
                "excerpt": excerpt,
                "_full_text": body,
            }
        )

    for match in block_pattern.finditer(section_html):
        text = " ".join(strip_html_to_lines(match.group(2)))
        if not text:
            continue
        if DATE_HEADING_RE.match(text):
            _flush()
            current_date = text.rstrip(":.-–— ").strip()
            current_paragraphs = []
        elif current_date is not None:
            current_paragraphs.append(text)

    _flush()

    return {
        "url": URL_PARKS_RESTORATION,
        "section_found": True,
        "entries": entries,
    }


def normalize_cspa_article_url(href: str) -> str | None:
    """Resolve and normalize a Coastside State Parks /articles/<slug> link."""
    absolute = urllib.parse.urljoin(URL_CSPA_RESTORATION, href.strip())
    parsed = urllib.parse.urlsplit(absolute)
    if parsed.scheme not in ("http", "https"):
        return None
    host = parsed.netloc.lower()
    if host not in ("www.coastsidestateparks.org", "coastsidestateparks.org"):
        return None
    path = parsed.path.rstrip("/")
    # Must be an actual article under /articles/<slug>, not the bare /articles index
    if not path.lower().startswith("/articles/") or len(path) <= len("/articles/"):
        return None
    return f"https://www.coastsidestateparks.org{path}"


def parse_cspa_restoration(page_html: str) -> dict[str, Any]:
    """Parse https://www.coastsidestateparks.org/pplh-restoration/.

    Tracks all /articles/<slug> restoration update links.
    """
    class _LinkParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.links: list[tuple[str, str]] = []
            self._href: str | None = None
            self._buf: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "a":
                attr_map = {k.lower(): v for k, v in attrs}
                self._href = attr_map.get("href")
                self._buf = []

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "a" and self._href is not None:
                title = clean_inline_text(" ".join(self._buf))
                self.links.append((self._href, title))
                self._href = None
                self._buf = []

        def handle_data(self, data: str) -> None:
            if self._href is not None:
                self._buf.append(data)

    parser = _LinkParser()
    parser.feed(page_html)
    parser.close()

    seen: set[str] = set()
    articles: list[dict[str, str]] = []
    for href, title in parser.links:
        norm_url = normalize_cspa_article_url(href)
        if not norm_url or norm_url in seen:
            continue
        seen.add(norm_url)
        articles.append(
            {
                "url": norm_url,
                "title": title or norm_url.rsplit("/", 1)[-1],
            }
        )

    return {
        "url": URL_CSPA_RESTORATION,
        "articles": articles,
    }


def find_reopening_keywords(text: str) -> list[str]:
    """Return sorted unique reopening keyword labels matched in text."""
    if not text:
        return []
    matched: list[str] = []
    for label, pattern in REOPENING_PATTERNS:
        if pattern.search(text):
            matched.append(label)
    return matched


def extract_added_text(old_text: str, new_text: str) -> str:
    """Return newly added/changed sentences or lines between old_text and new_text."""
    old_sentences = re.split(r"(?<=[.!?])\s+|\n+", old_text.strip()) if old_text.strip() else []
    new_sentences = re.split(r"(?<=[.!?])\s+|\n+", new_text.strip()) if new_text.strip() else []
    old_set = {s.strip() for s in old_sentences if s.strip()}
    added = [s.strip() for s in new_sentences if s.strip() and s.strip() not in old_set]
    return "\n".join(added)


def build_state_snapshot(
    parsed_main: dict[str, Any],
    parsed_restoration: dict[str, Any],
    parsed_cspa: dict[str, Any],
    prev_state: dict[str, Any] | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Build a persisted state.json object (stripping internal temporary fields)."""
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    prev_sources = (prev_state or {}).get("sources", {})

    # Preserve cumulative seen_dates in newest-first order for Parks restoration page
    prev_seen_dates: list[str] = list(prev_sources.get("parks_restoration", {}).get("seen_dates", []))
    seen_dates_set = set(prev_seen_dates)
    new_dates: list[str] = []
    clean_entries: list[dict[str, str]] = []
    for entry in parsed_restoration.get("entries", []):
        if entry["date"] not in seen_dates_set:
            new_dates.append(entry["date"])
            seen_dates_set.add(entry["date"])
        clean_entries.append(
            {
                "date": entry["date"],
                "sha256": entry["sha256"],
                "excerpt": entry["excerpt"],
            }
        )
    all_seen_dates = new_dates + prev_seen_dates

    # Preserve cumulative seen_urls in newest-first order for CSPA restoration articles
    prev_seen_urls: list[str] = list(prev_sources.get("cspa_restoration", {}).get("seen_urls", []))
    seen_urls_set = set(prev_seen_urls)
    new_urls: list[str] = []
    for art in parsed_cspa.get("articles", []):
        if art["url"] not in seen_urls_set:
            new_urls.append(art["url"])
            seen_urls_set.add(art["url"])
    all_seen_urls = new_urls + prev_seen_urls

    last_hb_month = (prev_state or {}).get("last_heartbeat_month") or now.strftime("%Y-%m")
    last_hb_utc = (prev_state or {}).get("last_heartbeat_utc") or now.strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "schema_version": 1,
        "last_heartbeat_month": last_hb_month,
        "last_heartbeat_utc": last_hb_utc,
        "sources": {
            "parks_pigeonpoint": {
                "url": URL_PARKS_MAIN,
                "closure_notice_present": parsed_main["closure_notice_present"],
                "visiting_section_found": parsed_main["visiting_section_found"],
                "visiting_section_sha256": parsed_main["visiting_section_sha256"],
                "visiting_section_text": parsed_main["visiting_section_text"],
            },
            "parks_restoration": {
                "url": URL_PARKS_RESTORATION,
                "section_found": parsed_restoration.get("section_found", True),
                "entries": clean_entries,
                "seen_dates": all_seen_dates,
            },
            "cspa_restoration": {
                "url": URL_CSPA_RESTORATION,
                "articles": parsed_cspa.get("articles", []),
                "seen_urls": all_seen_urls,
            },
        },
    }


def detect_changes(
    prev_state: dict[str, Any],
    parsed_main: dict[str, Any] | None,
    parsed_restoration: dict[str, Any] | None,
    parsed_cspa: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare live parsed data against baseline state.json and classify alerts."""
    prev_sources = prev_state.get("sources", {})
    reopening_reasons: list[str] = []
    progress_items: list[str] = []
    details_sections: list[str] = []

    # 1. Check parks.ca.gov/pigeonpoint
    if parsed_main is not None:
        prev_main = prev_sources.get("parks_pigeonpoint", {})
        was_closed = prev_main.get("closure_notice_present", True)
        is_closed = parsed_main["closure_notice_present"]

        if was_closed and not is_closed:
            reopening_reasons.append(
                f'Closure notice disappeared from {URL_PARKS_MAIN} '
                f'("{CLOSURE_NOTICE}")'
            )

        old_visiting = prev_main.get("visiting_section_text", "")
        new_visiting = parsed_main.get("visiting_section_text", "")
        if parsed_main.get("visiting_section_found") and old_visiting != new_visiting:
            added_text = extract_added_text(old_visiting, new_visiting)
            kw = find_reopening_keywords(added_text)
            if kw:
                reopening_reasons.append(
                    f"Reopening keyword(s) ({', '.join(kw)}) appeared in "
                    f'"Visiting Pigeon Point Light Station" on {URL_PARKS_MAIN}'
                )
            progress_items.append(
                f'"Visiting Pigeon Point Light Station" section changed on {URL_PARKS_MAIN}'
            )
            diff_lines = list(
                difflib.unified_diff(
                    old_visiting.splitlines(),
                    new_visiting.splitlines(),
                    fromfile="baseline",
                    tofile="current",
                    lineterm="",
                )
            )
            diff_preview = "\n".join(diff_lines[:60])
            details_sections.append(
                "### 1. California State Parks — Main Page (`parks.ca.gov/pigeonpoint`)\n"
                f"- **Closure notice present:** `{was_closed}` → `{is_closed}`\n"
                "- **Diff in `Visiting Pigeon Point Light Station`:**\n"
                f"```diff\n{diff_preview}\n```"
            )
        elif was_closed and not is_closed:
            details_sections.append(
                "### 1. California State Parks — Main Page (`parks.ca.gov/pigeonpoint`)\n"
                f'- **Closure notice disappeared:** `"{CLOSURE_NOTICE}"` is no longer present on the page.'
            )

    # 2. Check parks.ca.gov/?page_id=28003
    if parsed_restoration is not None and parsed_restoration.get("section_found"):
        prev_rest = prev_sources.get("parks_restoration", {})
        seen_dates = set(prev_rest.get("seen_dates", []))
        prev_entries_by_date = {
            e["date"]: e for e in prev_rest.get("entries", [])
        }
        new_entries: list[dict[str, str]] = []
        updated_entries: list[dict[str, str]] = []

        for entry in parsed_restoration.get("entries", []):
            full_text = entry.get("_full_text", entry.get("excerpt", ""))
            if entry["date"] not in seen_dates:
                new_entries.append(entry)
                kw = find_reopening_keywords(f"{entry['date']}\n{full_text}")
                if kw:
                    reopening_reasons.append(
                        f"Reopening keyword(s) ({', '.join(kw)}) appeared in new "
                        f"Progress Update entry **{entry['date']}** on {URL_PARKS_RESTORATION}"
                    )
            else:
                prev_e = prev_entries_by_date.get(entry["date"])
                if prev_e and prev_e.get("sha256") != entry["sha256"]:
                    updated_entries.append(entry)
                    added_text = extract_added_text(prev_e.get("excerpt", ""), full_text)
                    kw = find_reopening_keywords(added_text)
                    if kw:
                        reopening_reasons.append(
                            f"Reopening keyword(s) ({', '.join(kw)}) appeared in updated "
                            f"Progress Update entry **{entry['date']}** on {URL_PARKS_RESTORATION}"
                        )

        if new_entries or updated_entries:
            lines = [f"### 2. California State Parks — Restoration Progress ({URL_PARKS_RESTORATION})"]
            for e in new_entries:
                progress_items.append(f"New Progress Update entry: **{e['date']}**")
                lines.append(f"- **New entry — {e['date']}**\n  > {e['excerpt']}")
            for e in updated_entries:
                progress_items.append(f"Updated Progress Update entry: **{e['date']}**")
                lines.append(f"- **Updated entry — {e['date']}**\n  > {e['excerpt']}")
            details_sections.append("\n".join(lines))

    # 3. Check coastsidestateparks.org/pplh-restoration/
    if parsed_cspa is not None:
        prev_cspa = prev_sources.get("cspa_restoration", {})
        seen_urls = set(prev_cspa.get("seen_urls", []))
        new_articles = [
            a for a in parsed_cspa.get("articles", []) if a["url"] not in seen_urls
        ]
        if new_articles:
            lines = [f"### 3. Coastside State Parks Association ({URL_CSPA_RESTORATION})"]
            for art in new_articles:
                progress_items.append(f"New CSPA article: [{art['title']}]({art['url']})")
                lines.append(f"- **[{art['title']}]({art['url']})**")
                slug_text = art["url"].rsplit("/", 1)[-1].replace("-", " ")
                kw = find_reopening_keywords(f"{art['title']} {slug_text}")
                if kw:
                    reopening_reasons.append(
                        f"Reopening keyword(s) ({', '.join(kw)}) appeared in new "
                        f"CSPA article [{art['title']}]({art['url']})"
                    )
            details_sections.append("\n".join(lines))

    labels: list[str] = []
    if reopening_reasons:
        labels.append("reopening-alert")
    if progress_items:
        labels.append("progress-update")

    has_changes = bool(reopening_reasons or progress_items)
    return {
        "has_changes": has_changes,
        "is_reopening_alert": bool(reopening_reasons),
        "labels": labels,
        "reopening_reasons": reopening_reasons,
        "progress_items": progress_items,
        "details_sections": details_sections,
    }


def format_issue(changes: dict[str, Any], now_utc: dt.datetime) -> tuple[str, str]:
    """Build GitHub Issue title and markdown body for detected changes."""
    date_str = now_utc.strftime("%Y-%m-%d")
    if changes["is_reopening_alert"]:
        title = f"🚨 Reopening Alert: Pigeon Point Lighthouse ({date_str})"
    else:
        title = f"🗼 Progress Update: Pigeon Point Lighthouse ({date_str})"

    body_parts: list[str] = [
        f"Automated check on **{now_utc.strftime('%Y-%m-%d %H:%M UTC')}** detected changes to monitored Pigeon Point Lighthouse pages.",
    ]

    if changes["reopening_reasons"]:
        body_parts.append(
            "## 🚨 Reopening Signals Detected\n"
            + "\n".join(f"- {r}" for r in changes["reopening_reasons"])
        )

    if changes["progress_items"]:
        body_parts.append(
            "## 📋 Summary of Changes\n"
            + "\n".join(f"- {p}" for p in changes["progress_items"])
        )

    if changes["details_sections"]:
        body_parts.append("## 🔍 Details\n" + "\n\n".join(changes["details_sections"]))

    body_parts.append(
        "---\n"
        "Monitored sources:\n"
        f"- {URL_PARKS_MAIN}\n"
        f"- {URL_PARKS_RESTORATION}\n"
        f"- {URL_CSPA_RESTORATION}"
    )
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
        "User-Agent": "PigeonPointLighthouseMonitor/1.0",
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
        # 201 Created, or 422 Unprocessable Entity (already_exists) are both fine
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

    Never prints credentials or email addresses to stdout/stderr (safe for public Actions logs).
    """
    username = (os.environ.get("SMTP_USERNAME") or "").strip()
    # Strip spaces so pasted 16-char Google App Passwords ("xxxx xxxx xxxx xxxx") work cleanly
    password = (os.environ.get("SMTP_PASSWORD") or "").replace(" ", "").strip()
    recipients = parse_recipient_emails(os.environ.get("NOTIFY_EMAILS") or "")

    if not username or not password or not recipients:
        print("[info] Email notifications not configured (SMTP_USERNAME/SMTP_PASSWORD/NOTIFY_EMAILS); skipping.")
        return False

    host = (os.environ.get("SMTP_HOST") or "").strip() or "smtp.gmail.com"
    port_raw = (os.environ.get("SMTP_PORT") or "").strip()
    port = int(port_raw) if port_raw else 465

    text_body = body_markdown
    if issue_url:
        text_body = f"GitHub Issue: {issue_url}\n\n{body_markdown}"

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Pigeon Point Lighthouse Monitor <{username}>"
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
    parser = argparse.ArgumentParser(description="Monitor Pigeon Point Lighthouse restoration pages.")
    parser.add_argument("--state-file", default="state.json", help="Path to baseline state JSON file.")
    parser.add_argument("--init", action="store_true", help="Initialize baseline state.json without opening issues.")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and diff without writing state.json or creating issues.")
    parser.add_argument("--force-heartbeat", action="store_true", help="Force a keepalive heartbeat update to state.json.")
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Open a test GitHub Issue assigned to the owner to verify notifications (does not alter state.json).",
    )
    args = parser.parse_args(argv)

    state_path = pathlib.Path(args.state_file)
    now_utc = dt.datetime.now(dt.timezone.utc)
    current_month = now_utc.strftime("%Y-%m")

    prev_state: dict[str, Any] | None = None
    if state_path.exists():
        prev_state = json.loads(state_path.read_text(encoding="utf-8"))

    # Fetch all three pages independently so one transient outage does not block the others
    errors: list[str] = []
    parsed_main: dict[str, Any] | None = None
    parsed_restoration: dict[str, Any] | None = None
    parsed_cspa: dict[str, Any] | None = None

    for label, url, fn in (
        ("parks_pigeonpoint", URL_PARKS_MAIN, parse_parks_main),
        ("parks_restoration", URL_PARKS_RESTORATION, parse_parks_restoration),
        ("cspa_restoration", URL_CSPA_RESTORATION, parse_cspa_restoration),
    ):
        try:
            page_html = fetch_url(url)
            result = fn(page_html)
            if label == "parks_pigeonpoint":
                parsed_main = result
            elif label == "parks_restoration":
                parsed_restoration = result
            else:
                parsed_cspa = result
            print(f"[ok] Fetched and parsed {label} ({url})")
        except Exception as exc:
            errors.append(f"{label} ({url}): {exc}")
            print(f"[error] {label} ({url}): {exc}", file=sys.stderr)

    # First-time baseline initialization
    if args.init or prev_state is None:
        if errors:
            print("[error] Cannot initialize baseline while fetch errors occurred.", file=sys.stderr)
            return 1
        assert parsed_main is not None and parsed_restoration is not None and parsed_cspa is not None
        snapshot = build_state_snapshot(parsed_main, parsed_restoration, parsed_cspa, prev_state=None, now_utc=now_utc)
        if not args.dry_run:
            state_path.write_text(json.dumps(snapshot, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            print(f"[ok] Wrote initial baseline to {state_path}")
        else:
            print("[dry-run] Would write initial baseline to", state_path)
        write_github_output(
            {
                "state_changed": "false" if args.dry_run else "true",
                "commit_message": "chore: initialize Pigeon Point Lighthouse baseline state",
                "had_errors": "false",
            }
        )
        return 0

    # Compare against baseline
    changes = detect_changes(prev_state, parsed_main, parsed_restoration, parsed_cspa)

    # Merge any successfully fetched sources with previous baseline for any failed sources
    prev_sources = prev_state.get("sources", {})
    eff_main = parsed_main if parsed_main is not None else prev_sources.get("parks_pigeonpoint", {})
    eff_rest = parsed_restoration if parsed_restoration is not None else prev_sources.get("parks_restoration", {})
    eff_cspa = parsed_cspa if parsed_cspa is not None else prev_sources.get("cspa_restoration", {})

    new_state = build_state_snapshot(eff_main, eff_rest, eff_cspa, prev_state=prev_state, now_utc=now_utc)

    # Monthly keepalive heartbeat: triggers on the 1st of each month (or first run of a new month)
    # so GitHub Actions does not auto-disable scheduled workflows after 60 days of inactivity.
    needs_heartbeat = args.force_heartbeat or (
        now_utc.day >= 1 and prev_state.get("last_heartbeat_month") != current_month
    )

    state_changed = False
    commit_message = ""

    if changes["has_changes"]:
        title, body = format_issue(changes, now_utc)
        print(f"[change] {title}")
        print(f"[change] Labels: {', '.join(changes['labels'])}")

        if args.dry_run:
            print("[dry-run] Would create GitHub Issue:")
            print(body)
        else:
            issue_url = ""
            token = os.environ.get("GITHUB_TOKEN")
            repo = os.environ.get("GITHUB_REPOSITORY")
            assignee = os.environ.get("ISSUE_ASSIGNEE") or (repo.split("/")[0] if repo and "/" in repo else None)
            if token and repo:
                issue_url = create_github_issue(repo, token, title, body, changes["labels"], assignee)
                print(f"[ok] Opened GitHub Issue: {issue_url}")
            else:
                print("[warn] GITHUB_TOKEN or GITHUB_REPOSITORY not set; skipping issue creation.", file=sys.stderr)

            try:
                send_email_notification(title, body, issue_url=issue_url)
            except Exception as exc:
                errors.append(f"email_notification: {type(exc).__name__}")
                print(f"[error] Email notification failed: {type(exc).__name__}: {exc}", file=sys.stderr)

            if needs_heartbeat:
                new_state["last_heartbeat_month"] = current_month
                new_state["last_heartbeat_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            state_path.write_text(json.dumps(new_state, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            state_changed = True
            commit_message = (
                f"chore: update baseline ({', '.join(changes['labels'])}) [{now_utc.strftime('%Y-%m-%d')}]"
            )
    elif args.test_alert:
        date_str = now_utc.strftime("%Y-%m-%d")
        latest_rest_date = (
            parsed_restoration["entries"][0]["date"]
            if parsed_restoration and parsed_restoration.get("entries")
            else "N/A"
        )
        latest_cspa = (
            parsed_cspa["articles"][0]
            if parsed_cspa and parsed_cspa.get("articles")
            else None
        )
        latest_cspa_md = f"[{latest_cspa['title']}]({latest_cspa['url']})" if latest_cspa else "N/A"
        closure_status = (
            "Still closed (`closure_notice_present: true`)"
            if parsed_main and parsed_main.get("closure_notice_present")
            else "Closure notice NOT found"
        )
        title = f"🧪 Test Alert: Pigeon Point Lighthouse Monitor Verified ({date_str})"
        body = (
            f"This is a manual **test notification** triggered on **{now_utc.strftime('%Y-%m-%d %H:%M UTC')}** "
            "to confirm GitHub Issue alerts and email notifications are reaching you.\n\n"
            "## Current Live Status (No Real Changes Detected)\n"
            f"- **[parks.ca.gov/pigeonpoint]({URL_PARKS_MAIN})**: {closure_status}\n"
            f"- **[parks.ca.gov/?page_id=28003]({URL_PARKS_RESTORATION})**: Latest Progress Update entry is **{latest_rest_date}**\n"
            f"- **[coastsidestateparks.org/pplh-restoration/]({URL_CSPA_RESTORATION})**: Latest article is {latest_cspa_md}\n\n"
            "You can safely close this test issue. Future daily runs (`16:00 UTC`) will stay silent until a real change is detected.\n"
        )
        if args.dry_run:
            print("[dry-run] Would create test GitHub Issue:")
            print(body)
        else:
            issue_url = ""
            token = os.environ.get("GITHUB_TOKEN")
            repo = os.environ.get("GITHUB_REPOSITORY")
            assignee = os.environ.get("ISSUE_ASSIGNEE") or (repo.split("/")[0] if repo and "/" in repo else None)
            if token and repo:
                issue_url = create_github_issue(repo, token, title, body, ["progress-update"], assignee)
                print(f"[ok] Opened test GitHub Issue: {issue_url}")
            else:
                print("[warn] GITHUB_TOKEN or GITHUB_REPOSITORY not set; skipping test issue creation.", file=sys.stderr)

            try:
                send_email_notification(title, body, issue_url=issue_url)
            except Exception as exc:
                errors.append(f"email_notification: {type(exc).__name__}")
                print(f"[error] Email notification failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    elif needs_heartbeat:
        print(f"[heartbeat] Recording monthly keepalive heartbeat for {current_month}")
        if not args.dry_run:
            new_state["last_heartbeat_month"] = current_month
            new_state["last_heartbeat_utc"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            state_path.write_text(json.dumps(new_state, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
            state_changed = True
            commit_message = f"chore: monthly keepalive heartbeat ({current_month})"
    else:
        print("[ok] No changes detected.")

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
