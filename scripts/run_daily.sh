#!/bin/bash
# Shelf Life daily pipeline. Four steps, stops at the first failure.
# Absolute paths everywhere: launchd does not load the shell's PATH.
#
#   fetch -> editorial (the only AI step) -> build -> publish
#
# Safe to run twice in a day: a successful run is recorded, and the 7:00 AM
# retry becomes a no-op. A re-run after a failure replaces today's edition.

set -uo pipefail

# pwd -P, not pwd: ~/Documents/shelf-life is a symlink to this checkout, and
# ~/Documents is TCC-protected. Always work from the physical path.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PYTHON=/usr/bin/python3
GIT=/usr/bin/git
CURL=/usr/bin/curl
PERL=/usr/bin/perl
SHASUM=/usr/bin/shasum
CLAUDE=/opt/homebrew/bin/claude

export TZ=America/New_York
TODAY="$(/bin/date +%F)"
NOW_ET="$(/bin/date '+%H:%M:%S')"

LOG_DIR="$HOME/Library/Logs/shelf-life"
LOG="$LOG_DIR/$TODAY.log"
LAST_RUN="$ROOT/work/last_run.json"
NTFY_CONF="$HOME/.shelflife/ntfy_topic"
LOCK="$ROOT/work/.lock"

EDITORIAL_MODEL=opus
EDITORIAL_TIMEOUT=900     # seconds
EDITORIAL_ATTEMPTS=2      # the first pass plus one corrective retry
FETCH_TIMEOUT=300

/bin/mkdir -p "$LOG_DIR" "$ROOT/work"
exec > >(/usr/bin/tee -a "$LOG") 2>&1

say() { echo "[$(/bin/date '+%H:%M:%S')] $*"; }

# --------------------------------------------------------------------------- #
# failure reporting
# --------------------------------------------------------------------------- #

notify() {   # title, message, priority, tags
  [ -f "$NTFY_CONF" ] || { say "note: no ntfy topic at $NTFY_CONF, skipping push"; return 0; }
  local topic
  topic="$(/usr/bin/head -n1 "$NTFY_CONF" | /usr/bin/tr -d '[:space:]')"
  [ -n "$topic" ] || return 0
  if "$CURL" -fsS -m 15 \
      -H "Title: $1" -H "Priority: $3" -H "Tags: $4" \
      -d "$2" "https://ntfy.sh/$topic" >/dev/null; then
    say "notified via ntfy topic $topic"
  else
    say "WARNING: ntfy push failed (the log below is the record of record)"
  fi
}

CORRECTIONS_LOG="$LOG_DIR/corrections.log"

# Every correction is recorded across days, not just in today's log. A field
# that needs correcting several days running is drift heading for a failed
# morning, and this is where that shows up before it costs an edition.
record_correction() {   # attempt, field, detail
  local attempt="$1" field="$2" detail="$3" since count
  say "    CORRECTION needed: $detail"
  printf '%s\tattempt=%s\t%s\t%s\n' \
    "$(/bin/date '+%Y-%m-%dT%H:%M:%S')" "$attempt" "$field" "$detail" \
    >> "$CORRECTIONS_LOG"

  since="$(/bin/date -v-14d '+%Y-%m-%d' 2>/dev/null || echo '0000-00-00')"
  count="$(/usr/bin/awk -F'\t' -v f="$field" -v s="$since" \
    '$1 >= s && $3 == f { n++ } END { print n+0 }' "$CORRECTIONS_LOG" 2>/dev/null)"
  if [ "${count:-0}" -ge 3 ]; then
    say "    DRIFT WARNING: $field has needed correcting $count times in 14 days."
    say "    That is the pattern that cost edition 128. Tighten the guidance in"
    say "    scripts/editorial_prompt.md, or raise the cap in scripts/build.py."
  fi
}

write_last_run() {   # status, step, edition, note
  "$PYTHON" - "$LAST_RUN" "$TODAY" "$1" "$2" "$3" "$4" <<'PY'
import json, sys, datetime
path, day, status, step, edition, note = sys.argv[1:7]
json.dump({"date": day, "status": status, "step": step,
           "edition": int(edition) if edition.isdigit() else None,
           "note": note, "finished_at": datetime.datetime.now().isoformat(timespec="seconds")},
          open(path, "w"))
open(path, "a").write("\n")
PY
}

fail() {   # step, message
  say "FAILED at step $1: $2"
  write_last_run "failed" "$1" "" "$2"
  notify "Shelf Life failed — $TODAY" \
         "Step $1: $2
No edition published; yesterday's stays up.
Log: $LOG" \
         "high" "warning,newspaper"
  exit 1
}

# rm -rf, not rmdir: the lock directory holds a pid file, so rmdir always
# fails and the lock would never be released.
cleanup() { [ -d "$LOCK" ] && /bin/rm -rf "$LOCK"; return 0; }

# --------------------------------------------------------------------------- #
# one run at a time
# --------------------------------------------------------------------------- #

if ! /bin/mkdir "$LOCK" 2>/dev/null; then
  stale_pid="$(/bin/cat "$LOCK/pid" 2>/dev/null)"
  if [ -n "$stale_pid" ] && /bin/kill -0 "$stale_pid" 2>/dev/null; then
    say "another run (pid $stale_pid) is already going; exiting"
    exit 0
  fi
  say "clearing a stale lock from pid ${stale_pid:-unknown}"
  /bin/rm -rf "$LOCK"
  /bin/mkdir "$LOCK" || fail 0 "cannot take the run lock at $LOCK"
fi
echo "$$" > "$LOCK/pid"
trap cleanup EXIT

say "================================================================"
say "Shelf Life run for $TODAY (started $NOW_ET ET) in $ROOT"

# A good run today means the 7:00 AM retry has nothing to do.
if [ -f "$LAST_RUN" ] && [ "${SHELF_LIFE_FORCE:-0}" != "1" ]; then
  if "$PYTHON" -c "
import json,sys
d=json.load(open('$LAST_RUN'))
sys.exit(0 if d.get('date')=='$TODAY' and d.get('status')=='ok' else 1)
" 2>/dev/null; then
    say "today's edition already published successfully; nothing to do"
    exit 0
  fi
fi

for binary in "$PYTHON" "$GIT" "$CLAUDE" "$CURL" "$PERL" "$SHASUM"; do
  [ -x "$binary" ] || fail 0 "required binary missing or not executable: $binary"
done

cd "$ROOT" || fail 0 "cannot cd to $ROOT"

# --------------------------------------------------------------------------- #
# tripwire: the editorial step may touch exactly one file
# --------------------------------------------------------------------------- #

manifest() {
  {
    /usr/bin/find scripts templates launchd -type f 2>/dev/null
    /usr/bin/find editions -type f -name '*.html' 2>/dev/null
    /usr/bin/find data/editions -type f -name '*.json' 2>/dev/null \
      | /usr/bin/grep -v "data/editions/$TODAY.json"
    for f in index.html archive.html robots.txt .gitignore data/index.json README.md; do
      [ -f "$f" ] && echo "$f"
    done
  } | /usr/bin/sort | while read -r f; do "$SHASUM" -a 256 "$f"; done
}

# --------------------------------------------------------------------------- #
# step 1 — fetch
# --------------------------------------------------------------------------- #

say "--- step 1: fetch feeds and page scans"
"$PERL" -e 'alarm shift; exec @ARGV' "$FETCH_TIMEOUT" \
  "$PYTHON" "$ROOT/scripts/fetch_feeds.py" \
  || fail 1 "fetch_feeds.py failed (both primary RSS feeds down, or it timed out)"

say "--- step 1b: continuity context for the editorial step"
"$PYTHON" "$ROOT/scripts/build.py" --continuity "$TODAY" \
  || fail 1 "could not write work/continuity.json"

EDITION_NO="$("$PYTHON" -c "
import datetime
d=datetime.date.fromisoformat('$TODAY')
print(124 + (d - datetime.date(2026,12,6)).days)
")" || fail 1 "could not compute the edition number"
say "today is edition Nº$EDITION_NO"

# --------------------------------------------------------------------------- #
# step 2 — editorial (the only AI step; no shell, no git, no network)
# --------------------------------------------------------------------------- #

say "--- step 2+3: editorial pass with Claude ($EDITORIAL_MODEL), then validate"

# Security rule 2: this step must run on Angel's subscription login, not on an
# API key. An interactive shell may export ANTHROPIC_API_KEY, which would take
# precedence; launchd never does. Drop it so both paths behave identically.
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  say "unsetting ANTHROPIC_API_KEY so the subscription login is used"
  unset ANTHROPIC_API_KEY
fi
unset ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL

TODAY_JSON="$ROOT/data/editions/$TODAY.json"
VALIDATION_ERRORS="$ROOT/work/validation_errors.txt"
/bin/mkdir -p "$ROOT/work/rejected"

# If the validator rejects the edition, the editorial step is told exactly what
# was wrong and gets one more go, immediately. The validator is unchanged and
# still has the final say: a corrected edition faces the same checks. A
# TRIPWIRE failure is never retried - that can mean hostile content in a feed,
# which is a reason to stop, not to try again.
attempt=1
published_ok=0

while [ "$attempt" -le "$EDITORIAL_ATTEMPTS" ]; do
  if [ "$attempt" -eq 1 ]; then
    say "editorial attempt $attempt of $EDITORIAL_ATTEMPTS"
  else
    say "editorial attempt $attempt of $EDITORIAL_ATTEMPTS (correcting the previous one)"
  fi

  /usr/bin/sed -e "s/{{TODAY}}/$TODAY/g" -e "s/{{EDITION}}/$EDITION_NO/g" \
    "$ROOT/scripts/editorial_prompt.md" > "$ROOT/work/prompt.md" \
    || fail 2 "could not render work/prompt.md"

  # On a retry, append the validator's own words plus the rejected draft, so
  # the step repairs its work instead of writing a fresh edition from scratch.
  if [ "$attempt" -gt 1 ]; then
    {
      echo
      echo "---"
      echo
      echo "# CORRECTION - attempt $attempt of $EDITORIAL_ATTEMPTS"
      echo
      echo "Your previous attempt was **rejected by the validator and did not"
      echo "publish**. It is saved at \`work/rejected/$TODAY.json\`."
      echo
      echo "Read that file, fix exactly these problems, and write the corrected"
      echo "edition to \`data/editions/$TODAY.json\`:"
      echo
      /usr/bin/sed -n 's/^  - /  - /p' "$VALIDATION_ERRORS"
      echo
      echo "Rules for this correction:"
      echo
      echo "- Change only what is needed to clear the problems listed above."
      echo "  Keep every other field exactly as it was: the same stories, the"
      echo "  same URLs, in the same order."
      echo "- Do not truncate mid-sentence and do not pad. Rewrite the field so"
      echo "  it is the right length and still reads well."
      echo "- The same validator checks your corrected file. Nothing has been"
      echo "  relaxed, so a near miss fails again and the edition does not run."
    } >> "$ROOT/work/prompt.md"
  fi

  BEFORE="$(manifest)"
  /bin/rm -f "$TODAY_JSON"

  # Lockdown, flag by flag:
  #   --restricted           drops Bash/REPL/WebFetch, ignores user+project+local
  #                          settings, and confines file tools to this directory
  #   --tools                the only built-in tools that exist this run
  #   --allowed-tools        ...and they run without prompting
  #   --permission-prompts   nobody is there to answer, so anything else is denied
  #   --strict-mcp-config    no MCP servers (none are passed in)
  #   --disable-slash-commands  no skills
  # Deliberately NOT used: --bare (needs an API key, bypasses the subscription
  # login) and --dangerously-skip-permissions (never).
  "$PERL" -e 'alarm shift; exec @ARGV' "$EDITORIAL_TIMEOUT" \
    "$CLAUDE" -p \
      --model "$EDITORIAL_MODEL" \
      --restricted \
      --tools "Read,Write,Edit,Glob,Grep" \
      --allowed-tools "Read,Write,Edit,Glob,Grep" \
      --permission-mode acceptEdits \
      --permission-prompts none \
      --strict-mcp-config \
      --disable-slash-commands \
      --no-session-persistence \
      --output-format text \
      < "$ROOT/work/prompt.md"
  claude_status=$?
  [ $claude_status -eq 0 ] \
    || fail 2 "claude -p exited $claude_status (142 means it hit the ${EDITORIAL_TIMEOUT}s timeout)"

  [ -f "$TODAY_JSON" ] || fail 2 "the editorial step wrote no data/editions/$TODAY.json"

  # Never retried: a tripwire hit may be hostile content in a feed.
  AFTER="$(manifest)"
  if [ "$BEFORE" != "$AFTER" ]; then
    say "TRIPWIRE: the editorial step changed files outside its one output:"
    /usr/bin/diff <(echo "$BEFORE") <(echo "$AFTER") | /usr/bin/sed 's/^/    /'
    # Restore only the files that actually changed. A blanket
    # "git checkout -- ." would also throw away unrelated uncommitted work
    # in the checkout, which is not this tripwire's business.
    /usr/bin/diff <(echo "$BEFORE") <(echo "$AFTER") \
      | /usr/bin/awk '/^[<>]/ { $1=""; sub(/^ +[0-9a-f]+ +/, ""); print }' \
      | /usr/bin/sort -u \
      | while IFS= read -r hit; do
          [ -n "$hit" ] || continue
          say "    restoring $hit"
          "$GIT" -C "$ROOT" checkout -- "$hit" 2>/dev/null
        done
    fail 2 "editorial step touched files it must not touch; not retried, published nothing"
  fi
  say "tripwire ok: only data/editions/$TODAY.json was written"

  say "--- validate and render (attempt $attempt)"
  if "$PYTHON" "$ROOT/scripts/build.py" "$TODAY"; then
    published_ok=1
    [ "$attempt" -gt 1 ] && say "the corrected edition passed validation"
    break
  fi

  # Rejected. Record every problem, then decide whether to try again.
  if [ -s "$VALIDATION_ERRORS" ]; then
    while IFS= read -r line; do
      case "$line" in
        "  - "*)
          detail="${line#  - }"
          field="${detail%% *}"
          record_correction "$attempt" "$field" "$detail"
          ;;
      esac
    done < "$VALIDATION_ERRORS"
  else
    record_correction "$attempt" "unknown" "build.py failed without naming a field"
  fi

  if [ "$attempt" -ge "$EDITORIAL_ATTEMPTS" ]; then
    fail 3 "validation still failed after $EDITORIAL_ATTEMPTS attempts (see the problems above)"
  fi

  /bin/mv -f "$TODAY_JSON" "$ROOT/work/rejected/$TODAY.json" 2>/dev/null
  attempt=$((attempt + 1))
done

[ "$published_ok" -eq 1 ] || fail 3 "the edition never passed validation"

# --------------------------------------------------------------------------- #
# step 4 — publish
# --------------------------------------------------------------------------- #

say "--- step 4: publish"
if [ "${SHELF_LIFE_NO_PUSH:-0}" = "1" ]; then
  say "SHELF_LIFE_NO_PUSH=1, skipping git entirely"
else
  "$GIT" -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1 \
    || fail 4 "$ROOT is not a git repository"
  "$GIT" -C "$ROOT" add -A || fail 4 "git add failed"
  if "$GIT" -C "$ROOT" diff --cached --quiet; then
    say "no changes to commit (the site already matches today's edition)"
  else
    "$GIT" -C "$ROOT" commit -q -m "Edition $EDITION_NO: $TODAY" \
      || fail 4 "git commit failed"
    say "committed: Edition $EDITION_NO: $TODAY"
  fi
  "$GIT" -C "$ROOT" push -q origin HEAD:main || fail 4 "git push failed"
  say "pushed to origin/main"
fi

write_last_run "ok" "done" "$EDITION_NO" "published"
say "DONE: edition Nº$EDITION_NO for $TODAY is live"
exit 0
