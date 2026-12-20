#!/usr/bin/env bash
# The hook of a Muse worker in the pool. Muse runs it every 60 seconds, in the worker's own cloud computer.
#
# Each run does three things:
#   1. polls the owner's queue through the gate for up to 55 seconds, which is also the worker's heartbeat;
#   2. in the meantime, reads the worker's allowance (`subscription-status status`) and sends it to the gate as a report, so
#      that the owner's `muse-task` can pass over a worker whose allowance is used up;
#   3. ends with `wake` when Muse has something to do (a task is waiting, or a claimed task has gone quiet), and with
#      `silent` when it has not. Muse's agent is only started by a `wake`.
#
# A dry run (HATCH_HOOK_DRY_RUN=1) has no side effects: it sends nothing to the owner's computer, writes no file and takes
# no lock. It only checks that the hook could run, and says what is missing.
#
# Set WORKER below to this worker's name (the name `muse-task init` was given), or set MUSE_POOL_WORKER.
# The other settings can be changed with environment variables of the same shape; the defaults are right for the setup in
# docs/queue-workers.md.

set -u -o pipefail
source "$HATCH_HOOK_RUNTIME"

WORKER="${MUSE_POOL_WORKER:-REPLACE-WITH-THE-WORKER-NAME}"
MAC_SSH="${MUSE_POOL_MAC_SSH:-$HOME/workspace/ssh-mac/mac-ssh.sh}"              # runs a command on the owner's computer
ALLOWANCE_COMMAND="${MUSE_POOL_ALLOWANCE_COMMAND:-subscription-status}"        # with `status`, prints the allowance
POLL_SECONDS="${MUSE_POOL_POLL_SECONDS:-55}"                                   # the gate allows 55 at most
STALE_SECONDS="${MUSE_POOL_STALE_SECONDS:-1200}"                               # a claimed task untouched this long is stale
LOCK_FILE="${MUSE_POOL_LOCK:-$HOME/.cache/muse-pool/hook.lock}"
ID_RE='^[a-z0-9][a-z0-9-]{2,63}$'
NUMBER_RE='^[0-9]{1,6}$'

# --- the allowance report: text in on stdin, one line of JSON out. It never fails, and it never copies the text.
# Made-up sample in the form `subscription-status status` prints (with made-up numbers):
#   The user does not have a subscription.
#   Usage: 25% of free weekly limit.
#   Weekly limit resets Jan 18 at 10:00 AM +00
#   Additional tokens: 0% used (10B tokens left)
# The usage line gives the weekly figure, the reset line the reset (its year is the one that puts it soonest after now,
# and its offset turns it into UTC), and the tokens line the extra figure. Other lines are passed over.
ALLOWANCE_PARSER=$(cat <<'PY'
import json, os, re, sys
from datetime import datetime, timedelta, timezone

worker, code = sys.argv[1], int(sys.argv[2])
text = sys.stdin.read()
now = datetime.now(timezone.utc)
since = now
if os.environ.get("MUSE_POOL_NOW"):                         # for tests: the time the year of a reset counts from
    since = datetime.strptime(os.environ["MUSE_POOL_NOW"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
NUMBER = r"([0-9]{1,4}(?:\.[0-9]{1,2})?)"
USAGE = re.compile(r"Usage:\s*" + NUMBER + r"\s*%\s+of\s+(?:the\s+)?(?:free\s+)?weekly\s+limit\.?", re.I)
RESET = re.compile(r"Weekly\s+limit\s+resets\s+([A-Za-z]{3,9})\.?\s+([0-9]{1,2}),?\s+at\s+([0-9]{1,2}):([0-9]{2})"
                   r"(?:\s*([AaPp][Mm]))?\s+([+-][0-9]{2}(?::?[0-9]{2})?|UTC|GMT)\.?", re.I)
EXTRA = re.compile(r"Additional\s+tokens:\s*" + NUMBER + r"\s*%\s+used(?:\s*\([^()]{0,80}\))?\.?", re.I)


def number(text):
    value = float(text)
    if value > 1000:
        return None
    return int(value) if value == int(value) else value


def reset_time(match):
    """The reset as a UTC time such as 2026-01-18T10:00:00Z, or None when it is not a time in the coming week."""
    month_word, day, hour, minute, half, zone = match.groups()
    month = next((number for number, name in enumerate(MONTHS, 1) if month_word.lower().startswith(name)), None)
    day, hour, minute = int(day), int(hour), int(minute)
    if zone.upper() in ("UTC", "GMT"):
        offset = timedelta(0)
    else:
        hours, minutes = int(zone[1:3]), int(zone[3:].lstrip(":") or 0)
        offset = timedelta(hours=hours, minutes=minutes) * (-1 if zone[0] == "-" else 1)
        if hours > 14 or minutes > 59:
            return None
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half.lower() == "pm" else 0)
    if month is None or hour > 23 or minute > 59:
        return None
    local = (since + offset).year
    times = []
    for year in (local - 1, local, local + 1):
        try:
            times.append(datetime(year, month, day, hour, minute, tzinfo=timezone(offset)))
        except ValueError:
            continue
    later = [moment for moment in times if moment >= since - timedelta(days=1)]
    if not later or min(later) - since > timedelta(days=8):
        return None
    return min(later).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


weekly = extra = resets = None
for line in text.splitlines():
    line = line.strip()
    usage, reset, tokens = USAGE.fullmatch(line), RESET.fullmatch(line), EXTRA.fullmatch(line)
    if usage and weekly is None:
        weekly = number(usage.group(1))
    elif reset and resets is None:
        resets = reset_time(reset)
    elif tokens and extra is None:
        extra = number(tokens.group(1))
ok = code == 0 and weekly is not None
error = None if ok else ("subscription-status failed" if code != 0 else "subscription-status gave no weekly percentage")
print(json.dumps({"worker": worker, "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "weekly_used_percent": weekly if ok else None, "weekly_resets_at": resets if ok else None,
                  "extra_used_percent": extra if ok else None, "ok": ok, "error": error}))
PY
)

with_timeout() {            # with_timeout SECONDS COMMAND...: the command, cut short when it hangs (where `timeout` exists)
  local seconds="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$seconds" "$@"
  else
    "$@"
  fi
}

report_allowance() {        # in the background: read the allowance, send it. A failure is only the missing report.
  local text code report
  text="$(with_timeout 25 "$ALLOWANCE_COMMAND" status 2>/dev/null)"
  code=$?
  report="$(printf '%s\n' "$text" | python3 -c "$ALLOWANCE_PARSER" "$WORKER" "$code" 2>/dev/null)"
  [ -n "$report" ] || return 0
  printf '%s\n' "$report" | with_timeout 40 "$MAC_SSH" 'status' >/dev/null 2>&1
  return 0
}

# --- before anything: is this hook set up?
if ! [[ "$WORKER" =~ $ID_RE ]]; then
  silent "the hook's WORKER is not set: edit hook.sh or set MUSE_POOL_WORKER" '{}'
  exit 0
fi
if ! [[ "$POLL_SECONDS" =~ ^[0-9]{1,2}$ ]] || [ "$POLL_SECONDS" -gt 55 ] || ! [[ "$STALE_SECONDS" =~ $NUMBER_RE ]]; then
  silent "POLL_SECONDS is 0 to 55 and STALE_SECONDS is a number of seconds" '{}'
  exit 0
fi

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  problems=""
  [ -x "$MAC_SSH" ] || problems="$problems the wrapper $MAC_SSH is not there or not executable;"
  command -v python3 >/dev/null 2>&1 || problems="$problems python3 is missing;"
  command -v flock >/dev/null 2>&1 || problems="$problems flock is missing;"
  command -v "$ALLOWANCE_COMMAND" >/dev/null 2>&1 || problems="$problems $ALLOWANCE_COMMAND is missing (no allowance report);"
  if [ -n "$problems" ]; then
    silent "dry run: not ready:$problems" '{}'
  else
    silent "dry run: ready, and nothing was sent to the queue" '{}'
  fi
  exit 0
fi

# --- one run at a time: a run that is still polling when the next one starts makes the next one stand aside
mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  silent "the previous run is still going" '{}'
  exit 0
fi

report_allowance &
reporter=$!

out="$(with_timeout $((POLL_SECONDS + 30)) "$MAC_SSH" "poll $POLL_SECONDS" 2>/dev/null)"
code=$?
wait "$reporter" 2>/dev/null

if [ "$code" -ne 0 ] || [ -z "$out" ]; then
  silent "the owner's computer is unreachable, or the queue is not set up" '{}'
  exit 0
fi

state=""
waiting=""
busy=0
stale_json=""
while IFS= read -r line; do
  case "$line" in
    state=*)
      state="${line#state=}"
      ;;
    task=*)
      id="${line#task=}"
      if [[ "$id" =~ $ID_RE ]]; then waiting="$waiting $id"; fi
      ;;
    claimed=*)
      rest="${line#claimed=}"
      id="${rest%% *}"
      age="${rest##*age=}"
      if [[ "$id" =~ $ID_RE ]] && [[ "$age" =~ $NUMBER_RE ]]; then
        if [ "$age" -gt "$STALE_SECONDS" ]; then
          stale_json="$stale_json${stale_json:+, }{\"id\": \"$id\", \"age\": $age}"
        else
          busy=1
        fi
      fi
      ;;
  esac
done <<<"$out"

if [ "$state" = "stopped" ]; then
  silent "the owner stopped the pool (STOP file)" '{}'
  exit 0
fi
if [ "$state" != "ok" ]; then
  silent "the owner's computer gave an answer that is not the gate's" '{}'
  exit 0
fi

ids_json=""
for id in $waiting; do
  ids_json="$ids_json${ids_json:+, }\"$id\""
done

if [ -n "$stale_json" ]; then
  wake "a claimed task has gone quiet: resume it or finish it" "{\"stale\": [$stale_json], \"task_ids\": [$ids_json]}"
  exit 0
fi
if [ "$busy" -eq 1 ]; then
  silent "a task is being worked on" '{}'
  exit 0
fi
if [ -n "$ids_json" ]; then
  wake "tasks are waiting in the queue" "{\"task_ids\": [$ids_json]}"
  exit 0
fi
silent "the queue is empty" '{}'
