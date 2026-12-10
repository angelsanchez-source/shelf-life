#!/usr/bin/env python3
"""Shelf Life step 3: validate today's edition JSON and render the whole site.

No AI. Standard library only. Everything that reaches a page is HTML-escaped,
and every story URL must trace back to something step 1 actually fetched.

Usage:
    build.py              validate+render today (America/New_York)
    build.py 2026-12-08   same, for an explicit date
    build.py --rebuild    re-render index/archive/search index only
    build.py --continuity write work/continuity.json for the editorial step
"""

import datetime as dt
import html
import json
import os
import re
import sys
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK = os.path.join(ROOT, "work")
PAGES = os.path.join(WORK, "pages")
DATA_EDITIONS = os.path.join(ROOT, "data", "editions")
EDITIONS = os.path.join(ROOT, "editions")
TEMPLATES = os.path.join(ROOT, "templates")

# Edition numbering anchor: Nº 124 was published on 2026-12-06 by the old
# cloud task. Everything after it counts forward from there.
ANCHOR_DATE = dt.date(2026, 12, 6)
ANCHOR_EDITION = 124

MAX_CHIPS_BIG = 4
MIN_CHIPS_BIG = 2

# Editions imported from the old cloud task. They predate the fetch step, so
# their URLs cannot be checked against work/items.json, their Big One has no
# source link, and a few ran short. Nothing else is relaxed for them, and the
# daily pipeline never takes this path.
BACKFILL_SOURCE = "backfill-cloud-task"

# Field length caps are sanity bounds against runaway output, not editorial
# rules - length is steered by the word guidance in editorial_prompt.md. They
# were once tighter on the daily path than the backfill path, which cost the
# 2026-12-10 edition: substack_prompt had crept 826 -> 1013 -> 1199 -> 1234
# against a 1200 cap, so a 34-character overrun threw away the whole day.
# Observed maxima across all 127 editions: reading 785, substack 1251.
SANITY_LIMITS = {"pattern.reading": 1500, "substack_prompt": 2000}


class BuildError(Exception):
    pass


# Length violations are collected rather than raised one at a time, so a single
# corrective retry sees every problem at once instead of one per attempt.
# Structural faults (missing field, wrong type) still raise immediately: those
# are not something the editorial step can usefully be told to "shorten".
_problems = []


def problem(message):
    _problems.append(message)


# --------------------------------------------------------------------------- #
# dates
# --------------------------------------------------------------------------- #

def eastern():
    try:
        import zoneinfo
        return zoneinfo.ZoneInfo("America/New_York")
    except Exception:
        return dt.datetime.now().astimezone().tzinfo


ET = eastern()


def today_et():
    return dt.datetime.now(tz=ET).date()


def parse_day(text):
    return dt.datetime.strptime(text, "%Y-%m-%d").date()


def edition_number(day):
    return ANCHOR_EDITION + (day - ANCHOR_DATE).days


def dateline(day):
    return "%s · %s %d · %d" % (
        day.strftime("%A").upper(), day.strftime("%b").upper(), day.day, day.year
    )


def short_date(day):
    return "%s %02d" % (day.strftime("%b").upper(), day.day)


def date_label(day):
    return "%s %d, %d" % (day.strftime("%b"), day.day, day.year)


# --------------------------------------------------------------------------- #
# the allowed-URL set (security rule 5: never invent a story)
# --------------------------------------------------------------------------- #

def normalize_url(url):
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    host = (parts.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parts.path or "/").rstrip("/") or "/"
    query = ("?" + parts.query) if parts.query else ""
    return host + path + query


def allowed_urls():
    """Every URL step 1 saw: RSS item links plus links on the scanned pages."""
    allowed = set()

    items_path = os.path.join(WORK, "items.json")
    if not os.path.exists(items_path):
        raise BuildError("work/items.json is missing - run fetch_feeds.py first")
    with open(items_path, encoding="utf-8") as fh:
        feed = json.load(fh)
    for item in feed.get("items", []):
        norm = normalize_url(item.get("url", ""))
        if norm:
            allowed.add(norm)

    if os.path.isdir(PAGES):
        for name in sorted(os.listdir(PAGES)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(PAGES, name), encoding="utf-8") as fh:
                page = json.load(fh)
            norm = normalize_url(page.get("url", ""))
            if norm:
                allowed.add(norm)
            for link in page.get("links", []):
                norm = normalize_url(link.get("href", ""))
                if norm:
                    allowed.add(norm)

    return feed, allowed


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #

def want_str(obj, key, where, required=True, limit=4000):
    value = obj.get(key)
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise BuildError("%s.%s must be a string, got %s" % (where, key, type(value).__name__))
    value = value.strip()
    if required and not value:
        raise BuildError("%s.%s is empty" % (where, key))
    if len(value) > limit:
        problem("%s.%s is %d characters; the limit is %d"
                % (where, key, len(value), limit))
    return value


def want_chip(obj, where):
    if not isinstance(obj, dict):
        raise BuildError("%s must be an object with label/hot" % where)
    label = want_str(obj, "label", where, limit=60)
    hot = obj.get("hot", False)
    if not isinstance(hot, bool):
        raise BuildError("%s.hot must be true or false" % where)
    return {"label": label, "hot": hot}


def want_brands(obj, where):
    brands = obj.get("brands", [])
    if not isinstance(brands, list):
        raise BuildError("%s.brands must be a list" % where)
    out = []
    for i, brand in enumerate(brands):
        if not isinstance(brand, str):
            raise BuildError("%s.brands[%d] must be a string" % (where, i))
        brand = brand.strip()
        if brand and brand not in out:
            out.append(brand)
    return out


def want_url(obj, where, allowed, errors, required=True):
    url = want_str(obj, "url", where, limit=800, required=required)
    if not url and not required:
        return ""
    if not url.startswith(("http://", "https://")):
        raise BuildError("%s.url is not an http(s) URL: %r" % (where, url))
    if allowed is not None and normalize_url(url) not in allowed:
        errors.append("%s.url was never fetched by step 1: %s" % (where, url))
    return url


def want_story(obj, where, allowed, errors):
    if not isinstance(obj, dict):
        raise BuildError("%s must be an object" % where)
    return {
        "headline": want_str(obj, "headline", where, limit=300),
        "summary": want_str(obj, "summary", where, limit=1200),
        "chip": want_chip(obj.get("chip", {}), where + ".chip"),
        "url": want_url(obj, where, allowed, errors),
        "brands": want_brands(obj, where),
    }


def validate(raw, day, feed, allowed, backfill=False):
    """Return a clean, normalized edition dict or raise BuildError.

    backfill=True is only ever set by scripts/import_backfill.py. It passes
    allowed=None, which skips the fetched-URL check, and widens the section
    size bounds. Escaping and every other check are unchanged.
    """
    del _problems[:]
    if not isinstance(raw, dict):
        raise BuildError("edition JSON must be an object")
    if backfill and raw.get("source") != BACKFILL_SOURCE:
        raise BuildError("backfill mode needs source=%r" % BACKFILL_SOURCE)
    if not backfill and raw.get("source") == BACKFILL_SOURCE:
        raise BuildError("an edition marked %r cannot go through the daily path"
                         % BACKFILL_SOURCE)

    declared = want_str(raw, "date", "edition", limit=10)
    if declared != day.isoformat():
        raise BuildError("edition.date is %r but we are building %s"
                         % (declared, day.isoformat()))

    errors = []

    big_raw = raw.get("big_one")
    if not isinstance(big_raw, dict):
        raise BuildError("edition.big_one is missing")
    chips_raw = big_raw.get("chips", [])
    if not isinstance(chips_raw, list):
        raise BuildError("big_one.chips must be a list")
    if not (MIN_CHIPS_BIG <= len(chips_raw) <= MAX_CHIPS_BIG):
        raise BuildError("big_one.chips must hold %d-%d chips, got %d"
                         % (MIN_CHIPS_BIG, MAX_CHIPS_BIG, len(chips_raw)))
    big = {
        "chips": [want_chip(c, "big_one.chips[%d]" % i) for i, c in enumerate(chips_raw)],
        "headline": want_str(big_raw, "headline", "big_one", limit=300),
        "summary": want_str(big_raw, "summary", "big_one", limit=2000),
        "why_it_matters": want_str(big_raw, "why_it_matters", "big_one", limit=1200),
        "take_starter": want_str(big_raw, "take_starter", "big_one", limit=600),
        "url": want_url(big_raw, "big_one", allowed, errors, required=not backfill),
        "brands": want_brands(big_raw, "big_one"),
    }

    def section(key, lo, hi):
        rows = raw.get(key)
        if not isinstance(rows, list):
            raise BuildError("edition.%s must be a list" % key)
        if not (lo <= len(rows) <= hi):
            raise BuildError("edition.%s must hold %d-%d items, got %d"
                             % (key, lo, hi, len(rows)))
        return [want_story(r, "%s[%d]" % (key, i), allowed, errors)
                for i, r in enumerate(rows)]

    # The old cloud task sometimes ran short on a quiet day.
    fresh = section("fresh", 1 if backfill else 3, 5)
    register = section("register", 1 if backfill else 2, 3)

    pat_raw = raw.get("pattern")
    if not isinstance(pat_raw, dict):
        raise BuildError("edition.pattern is missing")
    tally_raw = pat_raw.get("tally", [])
    if not isinstance(tally_raw, list) or not tally_raw:
        raise BuildError("pattern.tally must be a non-empty list")
    tally = []
    for i, row in enumerate(tally_raw):
        where = "pattern.tally[%d]" % i
        if not isinstance(row, dict):
            raise BuildError("%s must be an object" % where)
        tally_date = want_str(row, "date", where, limit=10)
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", tally_date):
            raise BuildError("%s.date must be YYYY-MM-DD, got %r" % (where, tally_date))
        tally.append({
            "date": tally_date,
            "brand": want_str(row, "brand", where, limit=120),
            "what": want_str(row, "what", where, limit=400),
        })
    pattern = {
        "name": want_str(pat_raw, "name", "pattern", limit=120),
        "tracks": want_str(pat_raw, "tracks", "pattern", limit=600),
        "tally": tally,
        "reading": want_str(pat_raw, "reading", "pattern",
                            limit=SANITY_LIMITS["pattern.reading"]),
    }

    substack = want_str(raw, "substack_prompt", "edition",
                        limit=SANITY_LIMITS["substack_prompt"])

    read_time = raw.get("read_time_min", 0)
    if not isinstance(read_time, int) or isinstance(read_time, bool) or not (1 <= read_time <= 30):
        raise BuildError("edition.read_time_min must be an integer 1-30, got %r" % (read_time,))

    all_problems = list(_problems) + list(errors)
    if all_problems:
        raise BuildError("the edition did not pass validation:\n  - "
                         + "\n  - ".join(all_problems))

    if backfill:
        # The old footers were worded freely, so they are carried across as
        # rows rather than forced into counts that cannot be reconstructed.
        raw_footer = raw.get("footer") or {}
        rows_raw = raw_footer.get("rows", [])
        if not isinstance(rows_raw, list):
            raise BuildError("footer.rows must be a list")
        rows = []
        for i, row in enumerate(rows_raw):
            where = "footer.rows[%d]" % i
            if not isinstance(row, dict):
                raise BuildError("%s must be an object" % where)
            rows.append({
                "label": want_str(row, "label", where, required=False, limit=300),
                "value": want_str(row, "value", where, required=False, limit=600),
            })
        footer = {
            "time_et": want_str(raw_footer, "time_et", "footer",
                                required=False, limit=10),
            "rows": rows,
            "made_cut": 1 + len(fresh) + len(register),
        }
    else:
        # The script owns these, not the editorial step (brief section 6).
        counts = feed.get("counts", {}) or {}
        footer = {
            "time_et": feed.get("time_et") or "",
            "counts": {
                "marketingdive": int(counts.get("marketingdive", 0)),
                "adweek": int(counts.get("adweek", 0)),
                "page_scans": int(counts.get("page_scans", 0)),
            },
            "made_cut": 1 + len(fresh) + len(register),
        }

    # Numbering: the daily pipeline derives it from the date. Backfilled
    # editions must keep the number the cloud task actually issued, because
    # 2026-10-11 and 2026-10-12 produced no edition and consumed no number,
    # which leaves every earlier edition offset from the date formula.
    if backfill:
        issued = raw.get("edition")
        if not isinstance(issued, int) or isinstance(issued, bool) or issued < 1:
            raise BuildError("backfill edition number must be a positive int, got %r"
                             % (issued,))
        number = issued
    else:
        number = edition_number(day)

    out = {
        "date": day.isoformat(),
        "edition": number,
        "read_time_min": read_time,
        "big_one": big,
        "fresh": fresh,
        "register": register,
        "pattern": pattern,
        "substack_prompt": substack,
        "footer": footer,
    }
    if backfill:
        out["source"] = BACKFILL_SOURCE
        original = raw.get("original_html")
        if isinstance(original, str) and original.strip():
            out["original_html"] = original.strip()
    return out


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #

def e(text):
    return html.escape(str(text), quote=True)


SRC_INLINE = ("font-family:'SF Mono',Menlo,monospace;font-size:11px;"
              "color:var(--leaf);text-decoration:none")


def source_label(url):
    host = (urlsplit(url).netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host or "source"


def chip_html(chip, indent="      "):
    cls = "chip hot" if chip["hot"] else "chip"
    return '%s<span class="%s">%s</span>' % (indent, cls, e(chip["label"]))


def hit_html(story):
    return (
        '  <div class="hit">\n'
        '    <h3>%s</h3>\n'
        '    <p>%s</p>\n'
        '    <span class="%s">%s</span> &nbsp;<a class="src" href="%s" rel="noopener nofollow">%s ↗</a>\n'
        '  </div>' % (
            e(story["headline"]),
            e(story["summary"]),
            "chip hot" if story["chip"]["hot"] else "chip",
            e(story["chip"]["label"]),
            e(story["url"]),
            e(source_label(story["url"])),
        )
    )


def footer_rows_html(ed):
    """Daily editions render fixed count rows; backfilled ones their own text."""
    footer = ed["footer"]
    if ed.get("source") == BACKFILL_SOURCE:
        rows = [(r["label"], r["value"]) for r in footer.get("rows", [])]
        total_at = len(rows) - 2        # the old 'made the cut' line
    else:
        counts = footer["counts"]
        rows = [
            ("SOURCES SCANNED THIS MORNING", "%s ET" % (footer["time_et"] or "--:--")),
            ("MARKETING DIVE (RSS)", "%d items" % counts["marketingdive"]),
            ("ADWEEK (RSS)", "%d items" % counts["adweek"]),
            ("BRAND NEW · MARKETING BREW · AD AGE · THE DRUM (page scan)",
             str(counts["page_scans"]) if counts["page_scans"] else "—"),
            ("STORIES THAT MADE THE CUT", str(footer["made_cut"])),
            ("*** THANK YOU · SEE YOU TOMORROW ***", ""),
        ]
        total_at = 4
    out = []
    for i, (label, value) in enumerate(rows):
        cls = "row total" if i == total_at else "row"
        out.append('    <div class="%s"><span>%s</span><span>%s</span></div>'
                   % (cls, e(label), e(value)))
    return "\n".join(out)


def nav_html(day, prev_day, next_day, base):
    """base is "" for pages at the repo root, "../" for pages in editions/."""
    def ed_href(d):
        return ("editions/%s.html" % d.isoformat()) if base == "" else ("%s.html" % d.isoformat())

    parts = []
    if prev_day:
        parts.append('<a href="%s">← %s</a>' % (e(ed_href(prev_day)), e(short_date(prev_day))))
    else:
        parts.append('<span>← Previous</span>')
    parts.append('<a href="%sarchive.html">Archive</a>' % base)
    if next_day:
        parts.append('<a href="%s">%s →</a>' % (e(ed_href(next_day)), e(short_date(next_day))))
    else:
        parts.append('<span>Next →</span>')
    return "\n      ".join(parts)


def render_edition(ed, template, prev_day, next_day, base):
    day = parse_day(ed["date"])
    big = ed["big_one"]
    tally = "\n".join(
        '      <li>%s — %s · <span class="d">%s</span></li>' % (
            e(short_date(parse_day(row["date"]))), e(row["brand"]), e(row["what"])
        ) for row in ed["pattern"]["tally"]
    )
    # Backfilled editions have no Big One URL: the old template carried no
    # source link there. Render nothing rather than a dead anchor.
    if big["url"]:
        big_src = '<a class="src" style="%s" href="%s" rel="noopener nofollow">%s ↗</a>' % (
            SRC_INLINE, e(big["url"]), e(source_label(big["url"]))
        )
    else:
        big_src = ""
    archive_label = ('\n      <span style="color:var(--tag-red)">FROM THE ARCHIVE</span>'
                     if ed.get("source") == BACKFILL_SOURCE else "")
    tokens = {
        "{{DATELINE}}": e(dateline(day)),
        "{{EDITION}}": e(ed["edition"]),
        "{{READ_TIME}}": e(ed["read_time_min"]),
        "{{NAV}}": nav_html(day, prev_day, next_day, base),
        "{{BIG_CHIPS}}": "\n".join(chip_html(c) for c in big["chips"]),
        "{{BIG_HEADLINE}}": e(big["headline"]),
        "{{BIG_SUMMARY}}": e(big["summary"]),
        "{{BIG_WHY}}": e(big["why_it_matters"]),
        "{{BIG_TAKE}}": e(big["take_starter"]),
        "{{BIG_SRC_BLOCK}}": ('    <p style="margin:18px 0 0">%s</p>\n' % big_src) if big_src else "",
        "{{FRESH}}": "\n".join(hit_html(s) for s in ed["fresh"]),
        "{{REGISTER}}": "\n".join(hit_html(s) for s in ed["register"]),
        "{{PATTERN_NAME}}": e(ed["pattern"]["name"]),
        "{{PATTERN_TRACKS}}": e(ed["pattern"]["tracks"]),
        "{{PATTERN_TALLY}}": tally,
        "{{PATTERN_READING}}": e(ed["pattern"]["reading"]),
        "{{SUBSTACK_PROMPT}}": e(ed["substack_prompt"]),
        "{{FOOTER_ROWS}}": footer_rows_html(ed),
        "{{ARCHIVE_LABEL}}": archive_label,
    }
    out = template
    for key, value in tokens.items():
        out = out.replace(key, str(value))
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", out)
    if leftover:
        raise BuildError("template tokens left unfilled: %s" % ", ".join(sorted(set(leftover))))
    return out


def render_archive(editions, template):
    rows = []
    for ed in editions:
        day = parse_day(ed["date"])
        chips = " ".join(
            '<span class="%s">%s</span>' % ("chip hot" if c["hot"] else "chip", e(c["label"]))
            for c in ed["big_one"]["chips"]
        )
        archive_tag = ('<span style="color:var(--tag-red)">FROM THE ARCHIVE</span>'
                       if ed.get("source") == BACKFILL_SOURCE else "")
        rows.append(
            '    <article class="row-ed">\n'
            '      <div class="meta"><span>%s</span><span>Nº %s</span><span>READ ≈ %s MIN</span><span>%s STORIES</span>%s</div>\n'
            '      <h3><a href="editions/%s.html">%s</a></h3>\n'
            '      <div class="chips">%s</div>\n'
            '    </article>' % (
                e(date_label(day)), e(ed["edition"]), e(ed["read_time_min"]),
                e(ed["footer"]["made_cut"]), archive_tag, e(ed["date"]),
                e(ed["big_one"]["headline"]), chips,
            )
        )

    brand_map = {}
    for ed in editions:
        for story in [ed["big_one"]] + ed["fresh"] + ed["register"]:
            for brand in story["brands"]:
                brand_map.setdefault(brand, set()).add(ed["date"])

    brand_html = []
    if brand_map:
        letters = {}
        for brand in brand_map:
            first = brand[0].upper()
            letters.setdefault(first if first.isalpha() else "#", []).append(brand)
        for letter in sorted(letters):
            brand_html.append('    <p class="brand-letter">%s</p>' % e(letter))
            buttons = []
            for brand in sorted(letters[letter], key=lambda b: b.lower()):
                count = len(brand_map[brand])
                buttons.append(
                    '      <li><button type="button" data-brand="%s">%s <span class="d">%d</span></button></li>'
                    % (e(brand), e(brand), count)
                )
            brand_html.append('    <ul class="brands">\n%s\n    </ul>' % "\n".join(buttons))
    else:
        brand_html.append('    <p class="empty">No brands on file yet.</p>')

    if editions:
        newest = parse_day(editions[0]["date"])
        oldest = parse_day(editions[-1]["date"])
        rng = ("%s – %s" % (short_date(oldest), short_date(newest))) if len(editions) > 1 \
            else short_date(newest)
        latest = "Nº %s · %s" % (editions[0]["edition"], date_label(newest))
    else:
        rng, latest = "—", "—"

    tokens = {
        "{{COUNT}}": e(len(editions)),
        "{{COUNT_LABEL}}": e("%d %s" % (len(editions),
                                        "EDITION" if len(editions) == 1 else "EDITIONS")),
        "{{RANGE}}": e(rng),
        "{{ROWS}}": "\n".join(rows) if rows else '    <p class="empty">No editions yet.</p>',
        "{{BRANDS}}": "\n".join(brand_html),
        "{{BRAND_COUNT}}": e(len(brand_map)),
        "{{LATEST}}": e(latest),
    }
    out = template
    for key, value in tokens.items():
        out = out.replace(key, str(value))
    leftover = re.findall(r"\{\{[A-Z_]+\}\}", out)
    if leftover:
        raise BuildError("archive tokens left unfilled: %s" % ", ".join(sorted(set(leftover))))
    return out


def build_index(editions):
    stories = []
    for ed in editions:
        day = parse_day(ed["date"])
        sections = [("The Big One", [ed["big_one"]]),
                    ("Fresh on the Shelf", ed["fresh"]),
                    ("At the Register", ed["register"])]
        for name, rows in sections:
            for story in rows:
                chips = story.get("chips") or ([story["chip"]] if story.get("chip") else [])
                # No haystack here: archive.html builds it once at load from
                # the fields below. Shipping it too was 36% of this file, and
                # it all travels over the reader's cellular connection.
                stories.append({
                    "date": ed["date"],
                    "date_label": date_label(day),
                    "edition": ed["edition"],
                    "section": name,
                    "headline": story["headline"],
                    "summary": story["summary"],
                    "brands": story["brands"],
                    "chips": chips,
                    "url": story["url"],
                })
    # Derived purely from the stored editions, with no wall-clock timestamp, so
    # rebuilding an unchanged set of editions produces a byte-identical file and
    # never makes a no-op commit.
    return {
        "latest": editions[0]["date"] if editions else None,
        "count": len(editions),
        "editions": [
            {"date": ed["date"], "edition": ed["edition"],
             "headline": ed["big_one"]["headline"],
             "chips": ed["big_one"]["chips"]}
            for ed in editions
        ],
        "stories": stories,
    }


# --------------------------------------------------------------------------- #
# site assembly
# --------------------------------------------------------------------------- #

def load_all_editions():
    """Every stored edition, newest first. A malformed file stops the build."""
    out = []
    if not os.path.isdir(DATA_EDITIONS):
        return out
    for name in sorted(os.listdir(DATA_EDITIONS)):
        if not re.match(r"^\d{4}-\d{2}-\d{2}\.json$", name):
            continue
        path = os.path.join(DATA_EDITIONS, name)
        try:
            with open(path, encoding="utf-8") as fh:
                out.append(json.load(fh))
        except (OSError, ValueError) as exc:
            raise BuildError("cannot read %s: %s" % (path, exc))
    out.sort(key=lambda ed: ed["date"], reverse=True)
    return out


def write(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def render_site(editions):
    """Re-render every edition page, index.html, archive.html and data/index.json."""
    with open(os.path.join(TEMPLATES, "edition.html"), encoding="utf-8") as fh:
        ed_template = fh.read()
    with open(os.path.join(TEMPLATES, "archive.html"), encoding="utf-8") as fh:
        arch_template = fh.read()

    # editions[] is newest first; neighbours come from that order.
    for i, ed in enumerate(editions):
        day = parse_day(ed["date"])
        next_day = parse_day(editions[i - 1]["date"]) if i > 0 else None
        prev_day = parse_day(editions[i + 1]["date"]) if i + 1 < len(editions) else None
        page = render_edition(ed, ed_template, prev_day, next_day, base="../")
        write(os.path.join(EDITIONS, ed["date"] + ".html"), page)

    if editions:
        latest = editions[0]
        prev_day = parse_day(editions[1]["date"]) if len(editions) > 1 else None
        write(os.path.join(ROOT, "index.html"),
              render_edition(latest, ed_template, prev_day, None, base=""))

    write(os.path.join(ROOT, "archive.html"), render_archive(editions, arch_template))

    index = build_index(editions)
    write(os.path.join(ROOT, "data", "index.json"),
          json.dumps(index, ensure_ascii=False, indent=1) + "\n")
    return index


def write_continuity(day):
    """Context for the editorial step: previous edition in full, recent headlines."""
    editions = [ed for ed in load_all_editions() if ed["date"] < day.isoformat()]
    brands = []
    for ed in editions:
        for story in [ed["big_one"]] + ed["fresh"] + ed["register"]:
            for brand in story["brands"]:
                if brand not in brands:
                    brands.append(brand)
    payload = {
        "today": day.isoformat(),
        "edition": edition_number(day),
        "previous": editions[0] if editions else None,
        "recent_headlines": [
            {"date": ed["date"], "edition": ed["edition"],
             "headline": ed["big_one"]["headline"]}
            for ed in editions[:7]
        ],
        "known_brands": sorted(brands, key=lambda b: b.lower()),
    }
    write(os.path.join(WORK, "continuity.json"),
          json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    print("continuity work/continuity.json  previous=%s  %d known brands"
          % (payload["previous"]["date"] if payload["previous"] else "none",
             len(brands)))
    return payload


def main(argv):
    rebuild_only = "--rebuild" in argv
    args = [a for a in argv if not a.startswith("--")]
    day = parse_day(args[0]) if args else today_et()

    if "--continuity" in argv:
        write_continuity(day)
        return 0

    if not rebuild_only:
        ed_path = os.path.join(DATA_EDITIONS, day.isoformat() + ".json")
        if not os.path.exists(ed_path):
            raise BuildError("the editorial step wrote no %s" % os.path.relpath(ed_path, ROOT))
        try:
            with open(ed_path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except ValueError as exc:
            raise BuildError("%s is not valid JSON: %s" % (os.path.relpath(ed_path, ROOT), exc))

        feed, allowed = allowed_urls()
        errors_path = os.path.join(WORK, "validation_errors.txt")
        if os.path.exists(errors_path):
            os.remove(errors_path)
        try:
            edition = validate(raw, day, feed, allowed)
        except BuildError as exc:
            # The orchestrator feeds these back to the editorial step verbatim.
            write(errors_path, str(exc) + "\n")
            raise

        # Rewrite the source of truth in normalized form: this is what makes a
        # second run on the same day a replacement rather than a duplicate.
        write(ed_path, json.dumps(edition, ensure_ascii=False, indent=1) + "\n")
        print("validated  %s  edition Nº%d  %d stories  (%d URLs in the allowed set)"
              % (day.isoformat(), edition["edition"], edition["footer"]["made_cut"],
                 len(allowed)))

    editions = load_all_editions()
    if not editions:
        raise BuildError("no editions in data/editions/ - nothing to build")

    index = render_site(editions)
    print("rendered   %d edition page(s), index.html, archive.html, data/index.json"
          % len(editions))
    print("indexed    %d stories, %d brands"
          % (len(index["stories"]),
             len({b for s in index["stories"] for b in s["brands"]})))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except BuildError as exc:
        print("BUILD FAILED: %s" % exc, file=sys.stderr)
        sys.exit(1)
