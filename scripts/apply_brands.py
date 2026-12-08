#!/usr/bin/env python3
"""One-time: merge work/brands/*.json into the backfilled edition files.

Separate from extraction on purpose: the extraction step is the one with a
model in it, so the merge is a plain, checkable script. It touches ONLY the
`brands` lists, and refuses the whole run if anything else would change.

    apply_brands.py --dry-run   report what would change, write nothing
    apply_brands.py             apply
    apply_brands.py --report    print the canonical brand list and collisions
"""

import collections
import copy
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build  # noqa: E402

ROOT = build.ROOT
SRC = os.path.join(ROOT, "work", "brands")


def load_brand_files():
    out = {}
    if not os.path.isdir(SRC):
        return out
    for name in sorted(os.listdir(SRC)):
        if not re.match(r"^\d{4}-\d{2}-\d{2}\.json$", name):
            continue
        with open(os.path.join(SRC, name), encoding="utf-8") as fh:
            out[name[:-5]] = json.load(fh)
    return out


def canonical_map(all_brands):
    """Group spellings that differ only by case/punctuation/spacing."""
    groups = collections.defaultdict(list)
    for b in all_brands:
        # Fold case, spacing, apostrophes, periods, hyphens and commas, so
        # "McDonalds" meets "McDonald's" and "Coca Cola" meets "Coca-Cola".
        # '+' and '&' are kept: Disney+ / Walmart+ / Paramount+ are their own
        # brands, not spellings of Disney / Walmart / Paramount.
        key = re.sub(r"[^a-z0-9+&]", "", b.lower())
        groups[key].append(b)
    # Pick the most common spelling per group; ties break on first alphabetically.
    mapping, collisions = {}, {}
    for key, spellings in groups.items():
        counts = collections.Counter(spellings)
        if len(counts) > 1:
            winner = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            collisions[winner] = dict(counts)
            for s in counts:
                mapping[s] = winner
    return mapping, collisions


def main(argv):
    dry_run = "--dry-run" in argv
    report_only = "--report" in argv

    brand_files = load_brand_files()
    if not brand_files:
        print("no brand files in work/brands/ - run extract_brands.py first")
        return 1

    editions = {ed["date"]: ed for ed in build.load_all_editions()}

    # Collect every spelling, then settle on one per brand.
    seen = []
    for d in brand_files.values():
        seen.extend(d.get("big_one") or [])
        for key in ("fresh", "register"):
            for lst in d.get(key) or []:
                seen.extend(lst or [])
    for ed in editions.values():
        if ed.get("source") != build.BACKFILL_SOURCE:
            for s in [ed["big_one"]] + ed["fresh"] + ed["register"]:
                seen.extend(s.get("brands") or [])

    mapping, collisions = canonical_map(seen)
    if collisions:
        print("merged %d near-duplicate spelling group(s):" % len(collisions))
        for winner, counts in sorted(collisions.items()):
            others = ", ".join("%s×%d" % (k, v) for k, v in sorted(counts.items()))
            print("   -> %-28s from %s" % (winner, others))
    else:
        print("no near-duplicate spellings found")

    if report_only:
        allb = sorted({mapping.get(b, b) for b in seen}, key=str.lower)
        print("\n%d canonical brands:\n  %s" % (len(allb), ", ".join(allb)))
        return 0

    def canon(lst):
        out = []
        for b in lst or []:
            b = mapping.get(b.strip(), b.strip())
            if b and b not in out:
                out.append(b)
        return out

    changed, problems, total_tags = 0, [], 0
    for date, data in sorted(brand_files.items()):
        ed = editions.get(date)
        if ed is None:
            problems.append("%s: no such edition" % date)
            continue
        if ed.get("source") != build.BACKFILL_SOURCE:
            problems.append("%s: not a backfilled edition, refusing to touch it" % date)
            continue

        before = copy.deepcopy(ed)
        ed["big_one"]["brands"] = canon(data.get("big_one"))
        ok = True
        for key in ("fresh", "register"):
            lists = data.get(key) or []
            if len(lists) != len(ed[key]):
                problems.append("%s: %s has %d lists for %d stories"
                                % (date, key, len(lists), len(ed[key])))
                ok = False
                break
            for story, lst in zip(ed[key], lists):
                story["brands"] = canon(lst)
        if not ok:
            editions[date] = before
            continue

        # Nothing but `brands` may differ.
        a, b = copy.deepcopy(before), copy.deepcopy(ed)
        for doc in (a, b):
            for s in [doc["big_one"]] + doc["fresh"] + doc["register"]:
                s["brands"] = []
        if a != b:
            problems.append("%s: merge would change more than brands - refused" % date)
            editions[date] = before
            continue

        total_tags += sum(len(s["brands"]) for s in
                          [ed["big_one"]] + ed["fresh"] + ed["register"])
        changed += 1
        if not dry_run:
            build.write(os.path.join(build.DATA_EDITIONS, date + ".json"),
                        json.dumps(ed, ensure_ascii=False, indent=1) + "\n")

    print("\neditions updated: %d" % changed)
    print("brand tags applied: %d" % total_tags)
    allb = sorted({mapping.get(b, b) for b in seen}, key=str.lower)
    print("distinct brands:  %d" % len(allb))
    for p in problems:
        print("PROBLEM %s" % p)
    if dry_run:
        print("dry run - nothing written")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
