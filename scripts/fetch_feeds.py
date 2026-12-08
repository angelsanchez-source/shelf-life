#!/usr/bin/env python3
"""Shelf Life step 1: fetch source material. No AI, standard library only.

Writes work/items.json (RSS items from the last ~36h, plus run metadata) and
work/pages/<slug>.json (text + links from the best-effort page scans).

Exits non-zero only if BOTH primary RSS feeds fail, in which case nothing
downstream should publish and yesterday's edition stays up.
"""

import datetime as dt
import email.utils
import json
import os
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.join(ROOT, "work")
PAGES = os.path.join(WORK, "pages")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

RSS_FEEDS = [
    ("marketingdive", "Marketing Dive", "https://www.marketingdive.com/feeds/news/"),
    ("adweek", "Adweek", "https://www.adweek.com/feed/"),
]

SCAN_PAGES = [
    ("brandnew", "Brand New", "https://www.underconsideration.com/brandnew/"),
    ("marketingbrew", "Marketing Brew", "https://www.marketingbrew.com/"),
    ("adage", "Ad Age", "https://adage.com/"),
    ("thedrum", "The Drum", "https://www.thedrum.com/us"),
]

WINDOW_HOURS = 36
TIMEOUT = 30
PAGE_TEXT_LIMIT = 40000
PAGE_LINK_LIMIT = 400
# A scan that yields less than this is a bot-challenge or interstitial page
# (Cloudflare / AWS WAF), not content. Treat it as a skipped scan.
MIN_PAGE_TEXT = 600


# --------------------------------------------------------------------------- #
# time helpers
# --------------------------------------------------------------------------- #

def eastern():
    """America/New_York as a tzinfo, without a third-party dependency."""
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo("America/New_York")
    except Exception:
        # Python 3.9 on macOS has zoneinfo but may lack tzdata; fall back to
        # the system zone, which is already America/New_York on this machine.
        return dt.datetime.now().astimezone().tzinfo


ET = eastern()


def now_et():
    return dt.datetime.now(tz=ET)


# --------------------------------------------------------------------------- #
# fetching
# --------------------------------------------------------------------------- #

def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        raw = resp.read()
    charset = "utf-8"
    ctype = ""
    try:
        ctype = resp.headers.get("Content-Type") or ""
    except Exception:
        pass
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        charset = m.group(1)
    return raw.decode(charset, errors="replace")


# --------------------------------------------------------------------------- #
# RSS parsing
# --------------------------------------------------------------------------- #

def strip_tags(text):
    import html as html_mod
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value):
    """Parse an RSS/Atom date into an aware datetime, or None."""
    if not value:
        return None
    value = value.strip()
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed
    except (TypeError, ValueError):
        pass
    iso = value.replace("Z", "+00:00")
    iso = re.sub(r"([+-]\d{2}):?(\d{2})$", r"\1:\2", iso)
    try:
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        return None


def localname(tag):
    return tag.rsplit("}", 1)[-1].lower()


def child_text(node, *names):
    wanted = {n.lower() for n in names}
    for kid in node:
        if localname(kid.tag) in wanted:
            if kid.text and kid.text.strip():
                return kid.text.strip()
            # Atom <content type="html"> can hold nested markup
            inner = "".join(kid.itertext()).strip()
            if inner:
                return inner
    return ""


def child_link(node):
    for kid in node:
        if localname(kid.tag) != "link":
            continue
        if kid.text and kid.text.strip():
            return kid.text.strip()
        href = kid.attrib.get("href")
        rel = (kid.attrib.get("rel") or "alternate").lower()
        if href and rel == "alternate":
            return href.strip()
    return ""


def parse_feed(xml_text, source_key, source_name, cutoff):
    import xml.etree.ElementTree as ET_
    # Some feeds ship a BOM or leading whitespace ahead of the declaration.
    xml_text = xml_text.lstrip("﻿ \t\r\n")
    root = ET_.fromstring(xml_text)

    entries = []
    for node in root.iter():
        if localname(node.tag) in ("item", "entry"):
            entries.append(node)

    items = []
    for node in entries:
        title = strip_tags(child_text(node, "title"))
        url = child_link(node)
        if not title or not url:
            continue
        published_raw = child_text(node, "pubdate", "published", "updated", "date")
        published = parse_date(published_raw)
        if published is not None and published < cutoff:
            continue
        description = strip_tags(
            child_text(node, "description", "summary", "content", "encoded")
        )
        if len(description) > 1200:
            description = description[:1200].rsplit(" ", 1)[0] + "…"
        items.append({
            "title": title,
            "url": url.strip(),
            "source": source_name,
            "source_key": source_key,
            "published": published.astimezone(ET).isoformat() if published else "",
            "description": description,
        })
    return items


# --------------------------------------------------------------------------- #
# page scanning
# --------------------------------------------------------------------------- #

class PageReader(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self, base_url):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.depth = 0
        self.chunks = []
        self.links = []
        self._href = None
        self._anchor = []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.depth += 1
            return
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self._href = href
                self._anchor = []
        if tag in ("p", "div", "li", "br", "h1", "h2", "h3", "h4", "section"):
            self.chunks.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.depth = max(0, self.depth - 1)
            return
        if tag == "a" and self._href is not None:
            text = re.sub(r"\s+", " ", "".join(self._anchor)).strip()
            absolute = urljoin(self.base_url, self._href)
            if absolute.startswith(("http://", "https://")):
                self.links.append({"href": absolute, "text": text[:200]})
            self._href = None
            self._anchor = []

    def handle_data(self, data):
        if self.depth:
            return
        self.chunks.append(data)
        if self._href is not None:
            self._anchor.append(data)

    def text(self):
        text = "".join(self.chunks)
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r"\n\s*\n\s*", "\n", text)
        return text.strip()


def scan_page(slug, name, url):
    html_text = fetch(url)
    reader = PageReader(url)
    reader.feed(html_text)
    text = reader.text()[:PAGE_TEXT_LIMIT]

    seen = set()
    links = []
    for link in reader.links:
        key = link["href"]
        if key in seen:
            continue
        seen.add(key)
        links.append(link)
        if len(links) >= PAGE_LINK_LIMIT:
            break

    return {
        "slug": slug,
        "source": name,
        "url": url,
        "fetched_at": now_et().isoformat(),
        "text": text,
        "links": links,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main():
    os.makedirs(PAGES, exist_ok=True)
    started = now_et()
    cutoff = started - dt.timedelta(hours=WINDOW_HOURS)

    items = []
    counts = {}
    feed_errors = {}
    feeds_ok = 0

    for key, name, url in RSS_FEEDS:
        try:
            feed_items = parse_feed(fetch(url), key, name, cutoff)
        except Exception as exc:                      # noqa: BLE001 - log and continue
            counts[key] = 0
            feed_errors[key] = "%s: %s" % (type(exc).__name__, exc)
            print("FEED FAIL  %-16s %s" % (key, feed_errors[key]), file=sys.stderr)
            continue
        feeds_ok += 1
        counts[key] = len(feed_items)
        items.extend(feed_items)
        print("feed ok    %-16s %d items in last %dh" % (key, len(feed_items), WINDOW_HOURS))

    # Drop duplicate URLs, keeping the first (feed order above is priority order).
    deduped = []
    seen_urls = set()
    for item in items:
        norm = item["url"].split("?")[0].rstrip("/")
        if norm in seen_urls:
            continue
        seen_urls.add(norm)
        deduped.append(item)
    items = sorted(deduped, key=lambda i: i.get("published") or "", reverse=True)

    # Best-effort page scans. A failure here is skipped silently (logged only).
    for stale in os.listdir(PAGES):
        if stale.endswith(".json"):
            os.remove(os.path.join(PAGES, stale))

    page_scans = 0
    for slug, name, url in SCAN_PAGES:
        try:
            page = scan_page(slug, name, url)
        except Exception as exc:                      # noqa: BLE001 - best effort
            print("scan skip  %-16s %s: %s" % (slug, type(exc).__name__, exc))
            continue
        if len(page["text"]) < MIN_PAGE_TEXT:
            print("scan skip  %-16s only %d chars (challenge/interstitial page)"
                  % (slug, len(page["text"])))
            continue
        with open(os.path.join(PAGES, slug + ".json"), "w", encoding="utf-8") as fh:
            json.dump(page, fh, ensure_ascii=False, indent=1)
        page_scans += 1
        print("scan ok    %-16s %d chars, %d links" % (slug, len(page["text"]), len(page["links"])))

    counts["page_scans"] = page_scans

    payload = {
        "generated_at": started.isoformat(),
        "time_et": started.strftime("%H:%M"),
        "date": started.strftime("%Y-%m-%d"),
        "window_hours": WINDOW_HOURS,
        "counts": counts,
        "feed_errors": feed_errors,
        "items": items,
    }
    with open(os.path.join(WORK, "items.json"), "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=1)

    print("wrote      work/items.json  %d items, %d page scans" % (len(items), page_scans))

    if feeds_ok == 0:
        print("BOTH PRIMARY RSS FEEDS FAILED - nothing will be published today.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
