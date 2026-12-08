#!/usr/bin/env python3
"""One-off: import the old cloud task's editions (Nº002-124) into the archive.

Reads shelf-life-backfill/json/*.json, adapts each to the repo's current
schema, validates it through build.validate(backfill=True), and writes
data/editions/<date>.json. Never overwrites an edition the mini published.

    import_backfill.py            convert, validate, write
    import_backfill.py --dry-run  convert and validate, write nothing

Rendering is left to build.py --rebuild.
"""

import datetime as dt
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build  # noqa: E402  - same directory

ROOT = build.ROOT
SRC = os.path.join(ROOT, "shelf-life-backfill")
SRC_JSON = os.path.join(SRC, "json")
SRC_HTML = os.path.join(SRC, "html")
KEEP_HTML = os.path.join(ROOT, "backfill", "original-html")

# Every tally date in the set is a 2026 date written as "AUG 07" / "DEC 1".
TALLY_YEAR = 2026
MONTHS = {m.upper(): i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}


def tally_date(text):
    """'AUG 07' -> '2026-08-07'. Raises if a row is not in that shape."""
    if not isinstance(text, str):
        raise build.BuildError("tally date must be text, got %r" % (text,))
    m = re.match(r"^\s*([A-Za-z]{3})[A-Za-z]*\.?\s+(\d{1,2})\s*$", text)
    if not m:
        raise build.BuildError("cannot read tally date %r" % (text,))
    month = MONTHS.get(m.group(1).upper())
    if not month:
        raise build.BuildError("unknown month in tally date %r" % (text,))
    try:
        return dt.date(TALLY_YEAR, month, int(m.group(2))).isoformat()
    except ValueError:
        raise build.BuildError("impossible tally date %r" % (text,))


def adapt(raw):
    """Old cloud-task JSON -> the shape build.validate(backfill=True) wants."""
    out = dict(raw)
    out["source"] = build.BACKFILL_SOURCE

    big = dict(raw["big_one"])
    # The old template had no source link on the Big One. Leave it empty;
    # never go looking one up.
    big["url"] = big.get("url") or ""
    out["big_one"] = big

    pattern = dict(raw.get("pattern") or {})
    pattern["tally"] = [
        {"date": tally_date(row.get("date")),
         "brand": row.get("brand", ""),
         "what": row.get("what", "")}
        for row in (pattern.get("tally") or [])
    ]
    out["pattern"] = pattern

    footer = dict(raw.get("footer") or {})
    made_cut = footer.get("made_cut")
    if isinstance(made_cut, str) and made_cut.strip().isdigit():
        footer["made_cut"] = int(made_cut.strip())
    out["footer"] = footer
    return out


def main(argv):
    dry_run = "--dry-run" in argv
    if not os.path.isdir(SRC_JSON):
        raise build.BuildError("no %s - is the backfill folder in place?" % SRC_JSON)

    names = sorted(n for n in os.listdir(SRC_JSON)
                   if re.match(r"^\d{4}-\d{2}-\d{2}\.json$", n))
    print("found      %d backfill editions in %s"
          % (len(names), os.path.relpath(SRC_JSON, ROOT)))

    written, skipped, failed = [], [], []
    for name in names:
        day = build.parse_day(name[:-5])
        target = os.path.join(build.DATA_EDITIONS, name)

        # Rule 1: never overwrite what the mini published.
        if os.path.exists(target):
            skipped.append((name, "already published by the mini"))
            continue

        try:
            with open(os.path.join(SRC_JSON, name), encoding="utf-8") as fh:
                raw = json.load(fh)
            edition = build.validate(adapt(raw), day, None, None, backfill=True)
        except (build.BuildError, ValueError, KeyError) as exc:
            failed.append((name, str(exc)))
            continue

        if not dry_run:
            build.write(target, json.dumps(edition, ensure_ascii=False, indent=1) + "\n")
        written.append(name)

    # Keep the originals as a faithful record, not linked from the site.
    if not dry_run and os.path.isdir(SRC_HTML):
        if os.path.isdir(KEEP_HTML):
            shutil.rmtree(KEEP_HTML)
        shutil.copytree(SRC_HTML, KEEP_HTML)
        print("kept       %d original pages in %s"
              % (len(os.listdir(KEEP_HTML)), os.path.relpath(KEEP_HTML, ROOT)))

    print("converted  %d" % len(written))
    for name, why in skipped:
        print("skipped    %s  (%s)" % (name, why))
    for name, why in failed:
        print("FAILED     %s  %s" % (name, why))
    if dry_run:
        print("dry run - nothing written")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except build.BuildError as exc:
        print("IMPORT FAILED: %s" % exc, file=sys.stderr)
        sys.exit(1)
