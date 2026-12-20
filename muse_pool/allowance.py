"""The allowance block at the end of a worker's result, and the readings muse-task keeps from it.

Every task, of every kind, ends with the request in `REQUEST`, so a worker ends its result with what
`subscription-status status` prints, between two marker lines. A made-up sample in the form `subscription-status status`
prints (with made-up numbers):

    --- allowance ---
    The user does not have a subscription.
    Usage: 25% of free weekly limit.
    Weekly limit resets Jan 18 at 10:00 AM +00
    Additional tokens: 0% used (10B tokens left)
    --- end ---

When `muse-task` reads a result (`status`, `wait`, `fetch`), it parses the block and keeps the reading, one per worker,
the newest, in `~/.local/state/muse-task/allowance.json`, never in a queue folder. A reading has the fields of a gate
worker's `status.json`: `weekly_used_percent`, `weekly_resets_at`, `extra_used_percent` and `checked_at` (when the
result was written or received). `pool.inspect` uses it when the worker has no fresh `status.json`.

The parser reads the usage, reset and additional-tokens lines and skips any line it does not recognise, such as the
subscription line or a line in another language. Both the usage line and the reset line must be there, none of the
three recognised lines may appear twice, the reset must be a time in the week after the reading, and the block may hold
at most 12 non-empty lines. A block that does not parse records nothing. The reset line has no year: it is the year
that puts the reset soonest after `checked_at`, so a December reading of "Jan 2" means next year.

Python 3.9 standard library only. Tests: tests/test_allowance.py.
"""
import contextlib
import fcntl
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone

from . import config
from .paths import Refused, atomic_write, make_private_folders, open_regular

REQUEST = ("When you finish, end your result with what `subscription-status status` prints, between a line "
           "`--- allowance ---` and a line `--- end ---`.")
START, END = "--- allowance ---", "--- end ---"
PERCENT_MAX = 1000
MAX_LINES = 12                       # a longer stretch between markers is not the command's output
PAST_SLACK = timedelta(days=1)       # a reset this far before the reading is still this week's (a reading taken late)
AHEAD_MAX = timedelta(days=8)        # a weekly reset further ahead than this is not one
STATE_BYTES = 1 << 16
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december")
NUMBER = r"([0-9]{1,4}(?:\.[0-9]{1,2})?)"
USAGE_RE = re.compile(r"Usage:[ \t]*" + NUMBER + r"[ \t]*%[ \t]+of[ \t]+(?:the[ \t]+)?(?:free[ \t]+)?weekly[ \t]+limit\.?",
                      re.IGNORECASE)
RESET_RE = re.compile(r"Weekly[ \t]+limit[ \t]+resets[ \t]+(?P<month>[A-Za-z]{3,9})\.?[ \t]+(?P<day>[0-9]{1,2}),?"
                      r"[ \t]+at[ \t]+(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2})(?:[ \t]*(?P<half>[AaPp][Mm]))?"
                      r"[ \t]+(?P<zone>[+-][0-9]{2}(?::?[0-9]{2})?|UTC|GMT)\.?", re.IGNORECASE)
EXTRA_RE = re.compile(r"Additional[ \t]+tokens:[ \t]*" + NUMBER + r"[ \t]*%[ \t]+used(?:[ \t]*\([^()\n]{0,80}\))?\.?",
                      re.IGNORECASE)
FENCE_RE = re.compile(r"`{3,}[A-Za-z]{0,10}")          # a Markdown fence around the lines: not part of the output


def block_lines(text):
    """The non-empty lines between the last `--- allowance ---` line and the `--- end ---` line after it, or None."""
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    starts = [number for number, line in enumerate(lines) if line == START]
    if not starts:
        return None
    for end in range(starts[-1] + 1, len(lines)):
        if lines[end] == END:
            return [line for line in lines[starts[-1] + 1:end] if line and not FENCE_RE.fullmatch(line)]
    return None


def percent(text):
    value = float(text)
    if not math.isfinite(value) or not 0 <= value <= PERCENT_MAX:
        return None
    return int(value) if value == int(value) else value


def month_number(word):
    word = word.lower()
    for number, name in enumerate(MONTHS, 1):
        if len(word) >= 3 and name.startswith(word):
            return number
    return None


def zone_offset(text):
    """+00, -05, +0530 or +05:30 (or UTC) as a timezone, or None."""
    if text.upper() in ("UTC", "GMT"):
        return timezone.utc
    hours, minutes = int(text[1:3]), int(text[3:].lstrip(":") or 0)
    if hours > 14 or minutes > 59:
        return None
    sign = -1 if text[0] == "-" else 1
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def reset_time(match, checked):
    """The reset as an aware UTC time: the year that puts it soonest after `checked`. None when it makes no sense."""
    month, zone = month_number(match.group("month")), zone_offset(match.group("zone"))
    day, hour, minute = int(match.group("day")), int(match.group("hour")), int(match.group("minute"))
    half = (match.group("half") or "").upper()
    if month is None or zone is None or minute > 59:
        return None
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "PM" else 0)
    elif hour > 23:
        return None
    local_year = checked.astimezone(zone).year
    candidates = []
    for year in (local_year - 1, local_year, local_year + 1):
        try:
            candidates.append(datetime(year, month, day, hour, minute, tzinfo=zone))
        except ValueError:                   # the 30th of February, or the 29th in a year that has none
            continue
    later = [moment for moment in candidates if moment >= checked - PAST_SLACK]
    if not later or min(later) - checked > AHEAD_MAX:
        return None
    return min(later).astimezone(timezone.utc)


def parse(text, checked):
    """The reading in the result's allowance block, or None when the block is missing or does not parse.

    `checked` is an aware UTC time: when the result was written or received.
    """
    lines = block_lines(text)
    if not lines or len(lines) > MAX_LINES:
        return None
    weekly = extra = resets = None
    seen = set()
    for line in lines:
        for kind, pattern in (("usage", USAGE_RE), ("reset", RESET_RE), ("extra", EXTRA_RE)):
            match = pattern.fullmatch(line)
            if match:
                break
        else:
            continue                         # skip lines this parser does not recognise (subscription, other languages)
        if kind in seen:
            return None
        seen.add(kind)
        if kind == "usage":
            weekly = percent(match.group(1))
        elif kind == "reset":
            resets = reset_time(match, checked)
        elif kind == "extra":
            extra = percent(match.group(1))
    if weekly is None or resets is None or ("extra" in seen and extra is None):
        return None
    return {"weekly_used_percent": weekly, "weekly_resets_at": config.iso(resets), "extra_used_percent": extra,
            "checked_at": config.iso(checked)}


# --- the readings, in muse-task's own state

def state_file():
    return config.task_state_dir() / "allowance.json"


@contextlib.contextmanager
def locked():
    folder = config.task_state_dir()
    make_private_folders(folder)
    handle = os.open(folder / "allowance.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)                     # closing the file releases the lock


def valid(reading):
    """A reading as this module writes it, checked again: the file is ours, but it is read as data."""
    if not isinstance(reading, dict):
        return False
    for key in ("weekly_used_percent", "extra_used_percent"):
        value = reading.get(key)
        if value is None and key == "extra_used_percent":
            continue
        if not config.is_number(value) or not math.isfinite(value) or not 0 <= value <= PERCENT_MAX:
            return False
    return (config.parse_iso(reading.get("checked_at")) is not None
            and config.parse_iso(reading.get("weekly_resets_at")) is not None
            and (reading.get("task") is None or config.is_id(reading.get("task"))))


def load():
    """{worker: reading} from the state file: {} when there is none, and only the readings that check out."""
    try:
        with open_regular(state_file(), "the allowance readings") as stream:
            data = stream.read(STATE_BYTES + 1)
    except (Refused, OSError):
        return {}
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=config.reject_constant) if len(data) <= STATE_BYTES else None
    except (UnicodeDecodeError, ValueError):
        return {}
    readings = value.get("readings") if isinstance(value, dict) else None
    if not isinstance(readings, dict):
        return {}
    return {name: reading for name, reading in readings.items() if config.is_id(name) and valid(reading)}


def reading_for(name):
    return load().get(name)


def record(name, reading, task_id=None):
    """Keep the reading for this worker, unless the one kept is as new or newer. True when it was kept."""
    reading = dict(reading, task=task_id)
    with locked():
        readings = load()
        kept = readings.get(name)
        if kept and config.parse_iso(kept["checked_at"]) >= config.parse_iso(reading["checked_at"]):
            return False
        readings[name] = reading
        atomic_write(state_file(), (json.dumps({"readings": readings}, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    return True


def note_result(name, task_id, text, checked):
    """Parse a result's block and keep the reading. The reading, or None when the block records nothing."""
    reading = parse(text, checked)
    if reading is not None:
        record(name, reading, task_id)
    return reading
