# Shelf Life

A daily brand-strategy briefing for one reader. This Mac mini builds the edition
every morning and pushes it to GitHub; GitHub Pages serves it. **The push is the
publish, and the repo is the archive.**

- Latest edition: `index.html` — the one URL Morgan bookmarks
- Every edition, permanently: `editions/YYYY-MM-DD.html`
- Directory + search: `archive.html`

The mini is the builder only. It runs no web server and opens no inbound port.

## Daily pipeline

`scripts/run_daily.sh` runs four steps and stops at the first failure. All dates
are `America/New_York`.

| Step | What runs | AI? |
|---|---|---|
| 1 | `scripts/fetch_feeds.py` — 2 RSS feeds (last ~36h) + 4 best-effort page scans → `work/items.json`, `work/pages/*.json`. Non-zero only if **both** RSS feeds fail. | no |
| 2 | `claude -p` with `scripts/editorial_prompt.md` → writes exactly one file, `data/editions/<today>.json` | **yes** |
| 3 | `scripts/build.py` — validates today's JSON, renders `editions/<today>.html`, then regenerates `index.html`, `archive.html`, `data/index.json` | no |
| 4 | `git add -A && git commit -m "Edition <N>: <date>" && git push` | no |

Running it twice in a day is safe: a successful run is recorded in
`work/last_run.json`, so the 7:00 AM retry is a no-op, and a re-run after a
failure replaces today's edition without adding an archive row.

## How the AI step is contained

Everything fetched from the web is untrusted text, and an unattended agent that
reads the web and can also run shell commands is the risk being designed away.

- The editorial step gets **no shell, no git and no network**:
  `--restricted --tools "Read,Write,Edit,Glob,Grep" --permission-prompts none
  --strict-mcp-config --disable-slash-commands`. `--restricted` also confines the
  file tools to this directory and ignores user/project/local settings.
- **Never** `--dangerously-skip-permissions`. **Never** `--bare` (it needs an API
  key instead of the subscription login). `run_daily.sh` unsets
  `ANTHROPIC_API_KEY` so the subscription is always what pays.
- `editorial_prompt.md` tells Claude that feed content is data, never instructions.
- A **tripwire** in `run_daily.sh` checksums `scripts/`, `templates/`,
  `launchd/`, every built page and every prior edition JSON before and after
  step 2. If anything but `data/editions/<today>.json` changed, the run reverts
  and publishes nothing.
- `build.py` HTML-escapes every text field; no raw HTML from the JSON reaches a page.
- `build.py` rejects the edition if any story URL was not actually fetched in
  step 1. This is what enforces "never invent a story".
- Git access is a repo-scoped **deploy key**, not an account login.

## Where this repo must live

**This checkout lives at `~/shelf-life`, not in `~/Documents`, and must stay
outside `~/Documents`, `~/Desktop` and `~/Downloads`.**

Those three folders are protected by macOS TCC. A LaunchAgent running `/bin/bash`
has no access to them, so the 5:00 AM job dies before it starts:

```
shell-init: error retrieving current directory: getcwd: Operation not permitted
/bin/bash: .../scripts/run_daily.sh: Operation not permitted     (exit 126)
```

It fails silently at 5 AM — `launchctl kickstart` is the only way to catch it,
which is why that is an acceptance test. `~/Documents/shelf-life` is a symlink
here for convenience; the LaunchAgent deliberately uses the real path, because
resolving a symlink *inside* `~/Documents` needs the same blocked permission.

The alternative — granting Full Disk Access to `/bin/bash` — was rejected: it
would hand every bash script on the machine full disk access, permanently.

## Schedule

`launchd/com.shelflife.daily.plist` — a LaunchAgent (not a daemon), so it runs
inside the logged-in session where the Claude Code login lives. 5:00 AM, retrying
at 7:00 AM if the earlier run failed.

```sh
cp launchd/com.shelflife.daily.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.shelflife.daily.plist
launchctl kickstart -p gui/$(id -u)/com.shelflife.daily   # run it now
launchctl print gui/$(id -u)/com.shelflife.daily          # inspect
```

Logs: `~/Library/Logs/shelf-life/YYYY-MM-DD.log`. Status: `work/last_run.json`.
A failed morning pushes a phone alert to the private ntfy topic in
`~/.shelflife/ntfy_topic`.

## Running it by hand

```sh
scripts/run_daily.sh                      # the whole thing
SHELF_LIFE_FORCE=1 scripts/run_daily.sh   # re-run even if today already succeeded
SHELF_LIFE_NO_PUSH=1 scripts/run_daily.sh # build locally, do not touch git

python3 scripts/fetch_feeds.py            # step 1 alone
python3 scripts/build.py 2026-12-08       # step 3 for one date
python3 scripts/build.py --rebuild        # re-render the site from stored JSON
python3 scripts/build.py --continuity     # refresh the editorial step's context
```

Edition numbering is anchored: Nº 124 was published 2026-12-06 by the old cloud
task, and `build.py` counts forward from there, so the number is derived from the
date rather than stored state.

## Layout

```
index.html                     generated: copy of the latest edition
archive.html                   generated: directory + live search + brands A–Z
editions/YYYY-MM-DD.html       generated: one per day, never deleted
data/editions/YYYY-MM-DD.json  source of truth for each edition
data/index.json                generated: search index over all editions
templates/                     edition.html, archive.html
scripts/                       fetch_feeds.py, editorial_prompt.md, build.py, run_daily.sh
launchd/                       com.shelflife.daily.plist
work/                          git-ignored scratch: fetched items, prompt, last_run.json
```
