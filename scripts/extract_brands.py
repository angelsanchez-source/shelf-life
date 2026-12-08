#!/usr/bin/env python3
"""One-time: fill in `brands` for the backfilled editions, in batches.

Drives the same locked-down Claude setup the daily editorial step uses (no
shell, no git, no network, file access confined to the repo). Claude writes
only to work/brands/<date>.json; this script never lets it touch an edition.
scripts/apply_brands.py does the merge afterwards.

    extract_brands.py              do every edition still missing brands
    extract_brands.py --batch 10   editions per Claude run (default 10)
    extract_brands.py --limit 2    only run N batches (for a trial)
"""

import hashlib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build  # noqa: E402

ROOT = build.ROOT
OUT = os.path.join(ROOT, "work", "brands")
PROMPT_SRC = os.path.join(ROOT, "scripts", "brands_prompt.md")
PROMPT_RENDERED = os.path.join(ROOT, "work", "brands_prompt.md")
CLAUDE = "/opt/homebrew/bin/claude"
MODEL = "opus"
TIMEOUT = 1500


def editions_missing_brands():
    out = []
    for ed in sorted(build.load_all_editions(), key=lambda e: e["date"]):
        if ed.get("source") != build.BACKFILL_SOURCE:
            continue
        stories = [ed["big_one"]] + ed["fresh"] + ed["register"]
        if any(s.get("brands") for s in stories):
            continue
        done = os.path.join(OUT, ed["date"] + ".json")
        if os.path.exists(done):
            continue
        out.append(ed)
    return out


def known_brands():
    brands = set()
    for ed in build.load_all_editions():
        for s in [ed["big_one"]] + ed["fresh"] + ed["register"]:
            brands.update(s.get("brands") or [])
    for name in sorted(os.listdir(OUT)) if os.path.isdir(OUT) else []:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(OUT, name), encoding="utf-8") as fh:
                d = json.load(fh)
        except ValueError:
            continue
        brands.update(d.get("big_one") or [])
        for key in ("fresh", "register"):
            for lst in d.get(key) or []:
                brands.update(lst or [])
    return sorted(brands, key=str.lower)


def editions_digest():
    """Checksum of every edition file: nothing here may change during a run."""
    h = hashlib.sha256()
    for name in sorted(os.listdir(build.DATA_EDITIONS)):
        if not name.endswith(".json"):
            continue
        with open(os.path.join(build.DATA_EDITIONS, name), "rb") as fh:
            h.update(name.encode())
            h.update(fh.read())
    return h.hexdigest()


def run_batch(batch, brands):
    with open(PROMPT_SRC, encoding="utf-8") as fh:
        prompt = fh.read()
    lines = []
    for ed in batch:
        lines.append("- `%s` — Nº%03d, %d fresh, %d register"
                     % (ed["date"], ed["edition"], len(ed["fresh"]), len(ed["register"])))
    prompt = prompt.replace("{{DATES}}", "\n".join(lines))
    prompt = prompt.replace(
        "{{KNOWN_BRANDS}}",
        ", ".join("`%s`" % b for b in brands) if brands else "(none yet)")
    build.write(PROMPT_RENDERED, prompt)

    env = dict(os.environ)
    for var in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        env.pop(var, None)

    with open(PROMPT_RENDERED, encoding="utf-8") as fh:
        proc = subprocess.run(
            [CLAUDE, "-p",
             "--model", MODEL,
             "--restricted",
             "--tools", "Read,Write,Edit,Glob,Grep",
             "--allowed-tools", "Read,Write,Edit,Glob,Grep",
             "--permission-mode", "acceptEdits",
             "--permission-prompts", "none",
             "--strict-mcp-config",
             "--disable-slash-commands",
             "--no-session-persistence",
             "--output-format", "text"],
            stdin=fh, cwd=ROOT, env=env, timeout=TIMEOUT,
            capture_output=True, text=True)
    return proc


def check_batch(batch):
    """Every date must have a well-formed file with the right story counts."""
    problems = []
    for ed in batch:
        path = os.path.join(OUT, ed["date"] + ".json")
        if not os.path.exists(path):
            problems.append("%s: no output file" % ed["date"])
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except ValueError as exc:
            problems.append("%s: invalid JSON (%s)" % (ed["date"], exc))
            continue
        if not isinstance(d.get("big_one"), list):
            problems.append("%s: big_one must be a list" % ed["date"])
        for key in ("fresh", "register"):
            got = d.get(key)
            if not isinstance(got, list) or len(got) != len(ed[key]):
                problems.append("%s: %s has %s lists, edition has %d stories"
                                % (ed["date"], key,
                                   len(got) if isinstance(got, list) else "?",
                                   len(ed[key])))
                continue
            for i, lst in enumerate(got):
                if not isinstance(lst, list) or not all(isinstance(x, str) for x in lst):
                    problems.append("%s: %s[%d] must be a list of strings"
                                    % (ed["date"], key, i))
    return problems


def main(argv):
    batch_size = 10
    limit = None
    if "--batch" in argv:
        batch_size = int(argv[argv.index("--batch") + 1])
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])

    os.makedirs(OUT, exist_ok=True)
    todo = editions_missing_brands()
    if not todo:
        print("nothing to do: every backfilled edition already has brands")
        return 0

    batches = [todo[i:i + batch_size] for i in range(0, len(todo), batch_size)]
    if limit:
        batches = batches[:limit]
    print("to do      %d editions in %d batch(es) of %d"
          % (sum(len(b) for b in batches), len(batches), batch_size))

    before = editions_digest()
    failed = []
    for n, batch in enumerate(batches, start=1):
        brands = known_brands()
        print("--- batch %d/%d: %s .. %s  (%d canonical brands so far)"
              % (n, len(batches), batch[0]["date"], batch[-1]["date"], len(brands)))
        proc = run_batch(batch, brands)
        if proc.returncode != 0:
            print("    claude exited %d: %s" % (proc.returncode, (proc.stderr or "")[:300]))
        problems = check_batch(batch)
        if editions_digest() != before:
            print("    TRIPWIRE: an edition file changed during extraction - stopping")
            return 2
        if problems:
            for p in problems:
                print("    PROBLEM %s" % p)
            failed.extend(problems)
        else:
            print("    ok: %d edition(s) written" % len(batch))

    print()
    print("done       %d/%d editions have brand files"
          % (len([f for f in os.listdir(OUT) if f.endswith(".json")]), len(todo)))
    if failed:
        print("%d problem(s) - re-run to retry the missing dates" % len(failed))
        return 1
    print("next: review work/brands/, then scripts/apply_brands.py")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
