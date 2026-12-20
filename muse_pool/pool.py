"""What `muse-task` does: look at the workers, hand a task to one, follow it, fetch its result, cancel it.

The three kinds of worker keep a task differently (`config.py`). This module hides that from the caller:

- a gate worker's task is a folder: `inbox/<id>/` holds `task.md` and `in/`. The worker's files come back in `out/`, next
  to a `result.md` and a one-word `status`, in the folder under `done/` or `failed/`;
- a shell worker's task is one file, `inbox/<id>.md`, with its input and output files in a folder of their own, and a
  `<id>.result.md` beside the task file when it ends;
- a mail worker's task is an email (`mail.py`). Its record, `<root>/<id>/`, is muse-task's own: what was sent, and the
  reply's `result.md` and `out/` once the reply has been read.

Everything a worker wrote is treated as untrusted: sizes are capped, strings are cleaned, and a symlink is never followed.

Each task's text ends with the request for the allowance block (`allowance.py`). When muse-task reads a result, it keeps
the reading the block gives, and `inspect` uses it for a worker that has no fresh `status.json`.

Python 3.9 standard library only. POSIX only. Tests: tests/test_pool.py, tests/test_task.py, tests/test_mail.py.
"""
import fcntl
import json
import math
import os
import re
import shutil
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import allowance, config, keys, mail
from .paths import (CHUNK, Refused, atomic_write, check_id, clean, files_under, last_touch, make_private_folders,
                    open_regular, split_relpath, task_folders)

MAX_INPUTS = 1 << 30               # all the input files of one task: 1 GiB
MAX_FILES = config.MAX_FILES       # the input files of one task: 1000
ALIVE_MAX = 180                    # a heartbeat older than 3 minutes: the worker is not running
STATUS_MAX = 600                   # an allowance report older than 10 minutes says nothing about now
STATUS_BYTES = 4096
WEEKLY_LIMIT = 95                  # a worker that has used 95% of its weekly allowance is passed over
FUTURE_SLACK = 300                 # a time this far ahead of ours is a clock that is wrong, not a fresh one
POLL_EVERY = 2                     # `wait` looks every 2 seconds
MAIL_POLL_EVERY = 30               # and every 30 seconds for a mail task: each look is a login to the mailbox
GRACE = 60                         # `wait` waits a minute past the deadline, for the worker to mark the task expired
DEFAULT_WAIT = 2 * 3600            # `wait` for a task with no readable deadline
WHERE = ("inbox", "claimed", "done", "failed")      # the order a task travels in
DURATION_RE = re.compile(r"(?:([0-9]{1,6})d)?(?:([0-9]{1,6})h)?(?:([0-9]{1,6})m)?(?:([0-9]{1,6})s)?")
CREATED_BY_RE = re.compile(r"[A-Za-z0-9._:/@ -]{1,80}")
PLAIN_YAML_RE = re.compile(r"[A-Za-z0-9_./~@%+=,-]+")
TITLE_MAX = 120


class NotFound(Refused):
    """No task has this id."""


class NoWorker(Refused):
    """No worker can take a task now."""


# --- small things

def display_path(path):
    """A path as the settings file and a shell worker's tasks write it: `~/...` under the home folder, else absolute."""
    path = Path(os.path.normpath(str(path)))
    try:
        relative = path.relative_to(Path.home())
    except ValueError:
        return str(path)
    return "~" if str(relative) == "." else f"~/{relative}"


def fmt_age(seconds):
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)}m"
    if seconds < 48 * 3600:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


def fmt_percent(value):
    return f"{value:g}%"


def yaml_scalar(text):
    """A string for the front matter: plain when it is made of safe characters, else a quoted (JSON) string."""
    return text if PLAIN_YAML_RE.fullmatch(text) else json.dumps(text, ensure_ascii=False)


def is_real_dir(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def is_real_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False


def read_text(path, limit):
    """At most `limit` bytes of a regular file as text, or None when it is not there, not a regular file, or too long."""
    try:
        with open_regular(path, "file") as stream:
            data = stream.read(limit + 1)
    except (Refused, OSError):
        return None
    return None if len(data) > limit else data.decode("utf-8", "replace")


def read_front_matter(path, limit=8192):
    """{key: value} from the `key: value` lines between the first two `---` lines of a file. {} when there are none."""
    text = read_text(path, limit)
    lines = text.splitlines() if text else []
    if not lines or lines[0].strip() != "---":
        return {}
    found = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return found
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*)", line)
        if match:
            found[match.group(1)] = match.group(2).strip().strip("\"'")
    return {}


def write_settings(data):
    path = config.settings_path()
    make_private_folders(path.parent)
    atomic_write(path, (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), mode=0o600)


# --- a worker, as the producer sees it

def queue_ready(worker):
    """Every folder of the queue is there, as a real folder. A mail worker has no queue: its root holds the records."""
    if worker.kind == "mail":
        return is_real_dir(worker.root)
    return all(is_real_dir(worker.root / name) for name in config.QUEUE_FOLDERS)


def count_tasks(worker, where):
    folder = worker.root / where
    if worker.kind == "gate":
        return len(task_folders(folder))
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return 0
    return sum(1 for name in names if name.endswith(".md") and config.is_id(name[:-3]))


def read_heartbeat(root, now):
    """(seconds since the worker's last poll, "ok" or "stopped") from `.alive`, or (None, None)."""
    text = read_text(Path(root) / ".alive", 200)
    parts = text.split() if text else []
    if len(parts) != 2 or parts[1] not in ("ok", "stopped"):
        return None, None
    moment = config.parse_iso(parts[0])
    if moment is None:
        return None, None
    age = int((now - moment).total_seconds())
    if age < -FUTURE_SLACK:
        return None, None
    return max(0, age), parts[1]


def read_report(root, now):
    """The worker's allowance report, checked as untrusted data: a dict whose `problem` says what is wrong with it."""
    report = {"present": False, "problem": None, "age": None, "ok": None, "weekly_used_percent": None,
              "weekly_resets_at": None, "extra_used_percent": None, "error": None}
    path = Path(root) / "status.json"
    if not os.path.lexists(path):
        return report
    report["present"] = True
    text = read_text(path, STATUS_BYTES)
    if text is None:
        report["problem"] = "the allowance report cannot be read, or is too long"
        return report
    try:
        data = json.loads(text, parse_constant=config.reject_constant)
    except ValueError:
        report["problem"] = "the allowance report is not JSON"
        return report
    if not isinstance(data, dict):
        report["problem"] = "the allowance report is not a JSON object"
        return report
    checked = config.parse_iso(data.get("checked_at"))
    if checked is None:
        report["problem"] = "the allowance report has no valid checked_at"
        return report
    age = int((now - checked).total_seconds())
    if age < -FUTURE_SLACK:
        report["problem"] = "the allowance report is dated in the future"
        return report
    report["age"] = max(0, age)
    if not isinstance(data.get("ok"), bool):
        report["problem"] = "the allowance report's ok is not true or false"
        return report
    report["ok"] = data["ok"]
    for key in ("weekly_used_percent", "extra_used_percent"):
        value = data.get(key)
        if value is not None and not (config.is_number(value) and math.isfinite(value) and 0 <= value <= 1000):
            report["problem"] = f"the allowance report's {key} is not a percentage"
            return report
        report[key] = value
    resets = data.get("weekly_resets_at")
    if resets is not None and config.parse_iso(resets) is None:
        report["problem"] = "the allowance report's weekly_resets_at is not a UTC time"
        return report
    report["weekly_resets_at"] = resets
    error = data.get("error")
    report["error"] = clean(error, 120) if isinstance(error, str) and error else None
    return report


def judge_allowance(report):
    """("good" | "none" | "bad", a note): can the report's account take another task?"""
    if not report["present"]:
        return "none", "no allowance report"
    if report["problem"]:
        return "bad", report["problem"]
    if report["age"] > STATUS_MAX:
        return "bad", f"the allowance report is {fmt_age(report['age'])} old"
    if not report["ok"]:
        return "bad", "the allowance check failed" + (f": {report['error']}" if report["error"] else "")
    weekly = report["weekly_used_percent"]
    if weekly is None:
        return "bad", "the allowance report has no weekly percentage"
    if weekly >= WEEKLY_LIMIT:
        return "bad", f"{fmt_percent(weekly)} of the weekly allowance is used"
    return "good", f"{fmt_percent(weekly)} of the weekly allowance used"


def judge_reading(reading, now):
    """("good" | "bad", a note) from the reading that a result's allowance block gave, or None when it says nothing
    about now. A reading at or over the limit holds until its weekly reset; one under the limit, only while it is fresh."""
    age = int((now - config.parse_iso(reading["checked_at"])).total_seconds())
    if age < -FUTURE_SLACK:
        return None
    weekly, resets = reading["weekly_used_percent"], reading["weekly_resets_at"]
    if weekly >= WEEKLY_LIMIT:
        if config.parse_iso(resets) <= now:
            return None
        return "bad", f"{fmt_percent(weekly)} of the weekly allowance is used (a result said so), until {resets}"
    if age > STATUS_MAX:
        return None
    return "good", f"{fmt_percent(weekly)} of the weekly allowance used (a result said so)"


def judge_view(view, report, reading, now):
    """Set the view's allowance from a fresh status.json, else from the last result's reading, else from what there is."""
    fresh = report is not None and report["present"] and not report["problem"] and report["age"] <= STATUS_MAX
    judged = None if fresh or reading is None else judge_reading(reading, now)
    if judged:
        (view["allowance"], view["allowance_note"]), view["resets_at"] = judged, reading["weekly_resets_at"]
        view["allowance_from"], view["reading"] = "result", reading
    elif report is not None:
        view["allowance"], view["allowance_note"] = judge_allowance(report)
        view["resets_at"] = report["weekly_resets_at"]
        view["allowance_from"] = "status.json" if report["present"] else None


def inspect(worker, now=None, readings=None):
    """One worker's state: its heartbeat, queue, allowance, and whether it can take a task (`usable`).

    `readings` are the allowance readings kept from results ({worker: reading}); they are read when not given.
    A mail worker has no heartbeat: it counts as running when it is enabled and its folder is there.
    """
    now = now or config.now_utc()
    view = {"name": worker.name, "kind": worker.kind, "enabled": worker.enabled, "note": worker.note,
            "usable": False, "why_not": None, "heartbeat_age": None, "state": None, "waiting": None,
            "claimed": None, "report": None, "reading": None, "allowance": "none", "allowance_note": "no allowance report",
            "allowance_from": None, "resets_at": None, "eligible": False, "reason": ""}
    readings = allowance.load() if readings is None else readings
    ready = queue_ready(worker)
    stopped = False
    if ready and worker.kind == "mail":
        view["waiting"], view["claimed"] = mail.count_open(worker)
        judge_view(view, None, readings.get(worker.name), now)
    elif ready:
        view["waiting"], view["claimed"] = count_tasks(worker, "inbox"), count_tasks(worker, "claimed")
        view["heartbeat_age"], view["state"] = read_heartbeat(worker.root, now)
        stopped = view["state"] == "stopped" or os.path.lexists(worker.root / "STOP")
        view["report"] = read_report(worker.root, now)
        judge_view(view, view["report"], readings.get(worker.name), now)
    if not worker.enabled:
        view["why_not"] = "turned off in the settings"
    elif not ready and worker.kind == "mail":
        view["why_not"] = f"its folder for task records is missing (run: muse-task init {worker.name})"
    elif not ready:
        view["why_not"] = f"its queue folders are missing (run: muse-task init {worker.name})"
    elif worker.kind == "mail":
        pass                                           # no heartbeat: enabled and set up is running
    elif stopped:
        view["why_not"] = "stopped (its STOP file is there)"
    elif view["heartbeat_age"] is None:
        view["why_not"] = "no heartbeat"
    elif view["heartbeat_age"] > ALIVE_MAX:
        view["why_not"] = f"no heartbeat for {fmt_age(view['heartbeat_age'])}"
    view["usable"] = view["why_not"] is None
    return view


def decide(views):
    """Mark each view `eligible` for a task that is not addressed to a worker, with the `reason`.

    A worker whose allowance is good (`judge_view`: a fresh status.json that is true and under 95%, else a result's
    reading) is eligible. A worker with no report and no reading is eligible only when no worker with a good allowance
    can take the task.
    """
    reporting = any(view["usable"] and view["allowance"] == "good" for view in views)
    for view in views:
        if not view["usable"]:
            view["eligible"], view["reason"] = False, view["why_not"]
        elif view["allowance"] == "good":
            view["eligible"], view["reason"] = True, view["allowance_note"]
        elif view["allowance"] == "bad":
            view["eligible"], view["reason"] = False, view["allowance_note"]
        elif reporting:
            view["eligible"], view["reason"] = False, "no allowance report, and a worker that reports one can take the task"
        else:
            view["eligible"], view["reason"] = True, "no allowance report (used because no worker with a report can take the task)"
    return views


def pick(views, last):
    """The next eligible worker after the one picked last, in the order of the settings file."""
    if not any(view["eligible"] for view in views):
        raise NoWorker("no worker can take a task now: " + "; ".join(f"{view['name']}: {view['reason']}" for view in views))
    names = [view["name"] for view in views]
    start = names.index(last) + 1 if last in names else 0
    for step in range(len(views)):
        view = views[(start + step) % len(views)]
        if view["eligible"]:
            return view


class Turn:
    """The worker picked last, kept in `~/.local/state/muse-task/state.json` between runs, under a lock so that two
    `muse-task submit` at once do not pick the same worker."""

    def __enter__(self):
        folder = config.task_state_dir()
        make_private_folders(folder)
        self.file = folder / "state.json"
        self.lock = os.open(folder / "state.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        return self

    def __exit__(self, *unused):
        os.close(self.lock)              # closing the file releases the lock

    def last(self):
        text = read_text(self.file, 4096)
        try:
            value = json.loads(text)["last"] if text else None
        except (ValueError, KeyError, TypeError):
            return None
        return value if isinstance(value, str) else None

    def remember(self, name):
        atomic_write(self.file, (json.dumps({"last": name}) + "\n").encode("utf-8"))


# --- tasks: find one, say how it stands

class Found:
    """Where a task is: its worker, its place in the queue, and the folder (gate) or file (shell) that is the task.
    A mail task's place is "mail", and its path is its record folder."""

    def __init__(self, worker, task_id, place, path):
        self.worker, self.id, self.place, self.path = worker, task_id, place, path

    def result_file(self):
        if self.worker.kind in ("gate", "mail"):
            return self.path / "result.md"
        return self.worker.root / self.place / f"{self.id}.result.md"

    def outputs_folder(self):
        if self.worker.kind in ("gate", "mail"):
            return self.path / "out"
        return self.worker.files / "out" / self.id

    def cancel_marker(self):
        if self.worker.kind == "gate":
            return self.path / "cancel"
        if self.worker.kind == "mail":
            return self.path / "cancelled"
        return self.worker.root / "claimed" / f"{self.id}.cancel"


def id_in_use(workers, task_id):
    """A task with this id is anywhere in any worker's queue, or has a record of any mail worker, whatever its state."""
    for worker in workers:
        if worker.kind == "mail":
            if os.path.lexists(worker.root / task_id):
                return True
            continue
        names = [task_id] if worker.kind == "gate" else [f"{task_id}.md", f"{task_id}.result.md", f"{task_id}.cancel"]
        for place in config.QUEUE_FOLDERS:
            if any(os.path.lexists(worker.root / place / name) for name in names):
                return True
        if worker.kind == "shell" and any(os.path.lexists(worker.files / sub / task_id) for sub in ("in", "out")):
            return True
    return False


def locate(workers, task_id):
    """The task, or None. The places are looked at in the order a task travels, so that a task that moves on while
    they are looked at is found in a later one."""
    for worker in workers:
        if worker.kind == "mail":
            if mail.is_record(worker.root / task_id):
                return Found(worker, task_id, "mail", worker.root / task_id)
            continue
        for place in WHERE:
            if worker.kind == "gate":
                path = worker.root / place / task_id
                if is_real_dir(path):
                    return Found(worker, task_id, place, path)
            else:
                path = worker.root / place / f"{task_id}.md"
                if is_real_file(path):
                    return Found(worker, task_id, place, path)
    return None


def ended_status(found):
    """The status a finished task ended with, kept to what its place allows."""
    if found.worker.kind == "mail":
        reply = mail.read_reply(found.path)
        return reply["status"] if reply else "cancelled" if mail.has_marker(found.path, "cancelled") else None
    if found.worker.kind == "gate":
        text = read_text(found.path / "status", 64)
        word = text.strip() if text else None
    else:
        word = read_front_matter(found.result_file()).get("status")
    if found.place == "done":
        return word if word in config.ENDED_IN_DONE else "done"
    return word if word in config.STATUSES and word not in config.ENDED_IN_DONE else "failed"


def task_file(found):
    return found.path / "task.md" if found.worker.kind == "gate" else found.path


def keep_reading(info, found, checked):
    """Keep the reading of the allowance block at the end of an ended task's result, for `inspect`. A block that does
    not parse is noted, and records nothing."""
    text = read_text(found.result_file(), config.MAX_TEXT)
    if not text or allowance.START not in text:
        return
    try:
        reading = allowance.note_result(found.worker.name, found.id, text, checked)
    except (Refused, OSError) as error:
        info.setdefault("notes", []).append(f"the result's allowance block could not be kept: "
                                            f"{clean(getattr(error, 'strerror', None) or error, 80)}")
        return
    if reading is None:
        info.setdefault("notes", []).append("the result's allowance block could not be read, so it was not kept")
    else:
        info["allowance"] = reading


def written_at(path, now):
    """When a worker wrote a file, by its mtime, never later than now."""
    try:
        moment = datetime.fromtimestamp(os.lstat(path).st_mtime, timezone.utc).replace(microsecond=0)
    except OSError:
        return now
    return min(moment, now)


def mail_info(found, network, now):
    """A mail task's info. Reading its state may read the mailbox once (`mail.settle`)."""
    settled = mail.settle(found.worker, found.path, found.id, network or mail.NETWORK, now)
    info = {"id": found.id, "worker": found.worker.name, "kind": "mail", "state": settled["state"],
            "deadline": settled["deadline"], "timed_out": False}
    if settled["notes"]:
        info["notes"] = list(settled["notes"])
    if settled["reply"]:
        keep_reading(info, found, config.parse_iso(settled["reply"].get("received_at")) or (now or config.now_utc()))
    return info


def task_info(workers, task_id, network=None, now=None):
    """How a task stands: id, worker, state (waiting, claimed, or the status it ended with), deadline, and more.

    A mail task's mailbox is read once, through `network` (by default the real one), when its reply has not been read.
    """
    check_id(task_id)
    found = locate(workers, task_id)
    if found is None:
        raise NotFound(f"no task {task_id} (it may have been cancelled before a worker took it)")
    if found.worker.kind == "mail":
        return mail_info(found, network, now)
    if found.place == "inbox":
        state = "waiting"
    elif found.place == "claimed":
        state = "claimed"
    else:
        state = ended_status(found)
    info = {"id": task_id, "worker": found.worker.name, "kind": found.worker.kind, "state": state,
            "deadline": read_front_matter(task_file(found)).get("deadline"), "timed_out": False}
    if state == "claimed":
        info["cancel_requested"] = os.path.lexists(found.cancel_marker())
        if found.worker.kind == "gate":
            try:
                info["age"] = max(0, int(time.time() - last_touch(found.path)))
            except OSError:
                pass
    if state in config.STATUSES:
        keep_reading(info, found, written_at(found.result_file(), (now or config.now_utc()).replace(microsecond=0)))
    return info


def wait(workers, task_id, timeout=None, sleep=time.sleep, clock=time.monotonic, network=None, on_note=None):
    """Look every 2 seconds (every 30 for a mail task) until the task ends. Without a timeout, wait until a minute past
    its deadline. `on_note` is told each new note, such as a mailbox that could not be read.

    Returns the task's info; `timed_out` is true when the wait ended and the task had not.
    """
    started, limit, told = clock(), timeout, set()
    while True:
        info = task_info(workers, task_id, network)
        for note in info.get("notes", ()):
            if on_note and note not in told:
                told.add(note)
                on_note(note)
        if info["state"] in config.STATUSES:
            return info
        if limit is None:
            due = config.parse_iso(info["deadline"])
            limit = DEFAULT_WAIT if due is None else max(0, (due - config.now_utc()).total_seconds()) + GRACE
        left = limit - (clock() - started)
        if left <= 0:
            info["timed_out"] = True
            return info
        sleep(min(MAIL_POLL_EVERY if info["kind"] == "mail" else POLL_EVERY, left))


# --- submit

def parse_deadline(text, now):
    """A UTC time, or a length of time from now (`90m`, `2h`, `1d2h`): the moment the task expires."""
    text = (text or "").strip()
    moment = config.parse_iso(text)
    if moment is None:
        match = DURATION_RE.fullmatch(text)
        if not text or not match or not any(match.groups()):
            raise Refused("the deadline is a length of time such as 90m, 2h or 1d, or a UTC time such as 2026-01-15T09:00:00Z")
        days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
        try:
            moment = now + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
        except OverflowError:
            raise Refused("that deadline is too far away") from None
    if moment <= now:
        raise Refused("the deadline is not in the future")
    return moment.replace(microsecond=0)


def check_title(title):
    if title is None:
        return None
    if not title.strip() or len(title) > TITLE_MAX or any(ord(char) < 32 or ord(char) == 127 for char in title):
        raise Refused(f"a title is one line of text, at most {TITLE_MAX} characters")
    return title.strip()


def check_created_by(text):
    if not CREATED_BY_RE.fullmatch(text or ""):
        raise Refused("created-by is at most 80 characters: letters, digits and . _ : / @ - and spaces")
    return text


def check_instructions(text):
    if not isinstance(text, str) or not text.strip():
        raise Refused("the instructions are empty")
    if "\x00" in text:
        raise Refused("the instructions contain a NUL character: they are text")
    return text


def stage_inputs(inputs):
    """[(path inside the task's input folder, source path, size)] for every file. Nothing is copied yet.

    A file goes in under its own name, a folder under its own name with its files below. A symlink, anywhere, is
    refused, and so is anything that is neither a file nor a folder, or an input over 1 GiB in all.
    """
    staged, names = [], set()
    for given in inputs:
        absolute = os.path.abspath(os.path.expanduser(given))
        name = os.path.basename(absolute)
        if not name:
            raise Refused("an input is the root folder: name a file or a folder")
        split_relpath(name)
        try:
            info = os.lstat(absolute)
        except FileNotFoundError:
            raise Refused(f"no such input: {clean(given)}") from None
        if stat.S_ISLNK(info.st_mode):
            raise Refused(f"an input is a symlink: {clean(given)} (give the file or folder itself)")
        if name in names:
            raise Refused(f"two inputs are both called {clean(name)}")
        names.add(name)
        if stat.S_ISREG(info.st_mode):
            staged.append((name, absolute, info.st_size))
        elif stat.S_ISDIR(info.st_mode):
            for relative, path, size in files_under(absolute, f"the input folder {clean(name)}"):
                staged.append((f"{name}/{relative}", path, size))
        else:
            raise Refused(f"an input is neither a file nor a folder: {clean(given)}")
    for relative, _, _ in staged:
        split_relpath(relative)
    if len(staged) > MAX_FILES:
        raise Refused(f"the input files are more than {MAX_FILES}")
    if sum(size for _, _, size in staged) > MAX_INPUTS:
        raise Refused("the input files are over 1 GiB")
    return staged


def copy_file(source, destination):
    """Copy a regular file, never following a symlink, to a destination that does not exist yet."""
    make_private_folders(os.path.dirname(destination))
    with open_regular(source, "an input file") as reader:
        handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(handle, "wb") as writer:
            shutil.copyfileobj(reader, writer, CHUNK)


def front_matter(task_id, created_by, created, due, extra=()):
    lines = ["---", f"id: {task_id}", f"created_by: {yaml_scalar(created_by)}", f"created_at: {config.iso(created)}",
             f"deadline: {config.iso(due)}"]
    lines.extend(extra)
    lines.append("---")
    return "\n".join(lines)


def checked_size(text):
    data = text.encode("utf-8")
    if len(data) > config.MAX_TEXT:
        raise Refused("the instructions are too long: the task file is at most 1 MiB")
    return data


def gate_task_text(task_id, created_by, created, due, title, instructions):
    """A gate task's task.md, and the task part of a mail task's email: the front matter, the instructions, and the
    request for the allowance block."""
    extra = [f"title: {json.dumps(title, ensure_ascii=False)}"] if title else []
    return (front_matter(task_id, created_by, created, due, extra) + "\n\n" + instructions.rstrip("\n") + "\n\n"
            + allowance.REQUEST + "\n")


def shell_task_text(task_id, created_by, created, due, title, instructions, read_path, write_path):
    extra = ["allowed_actions: [read_mac, write_mac]", "read_paths:", f"  - {yaml_scalar(read_path)}",
             "write_paths:", f"  - {yaml_scalar(write_path)}"]
    body = ([f"# {title}"] if title else [])
    body.append(f"The task's input files are in {read_path} and its output files go in {write_path}.")
    body.append(instructions.rstrip("\n"))
    body.append(allowance.REQUEST)
    return front_matter(task_id, created_by, created, due, extra) + "\n\n" + "\n\n".join(body) + "\n"


def require_queue(worker):
    if not queue_ready(worker):
        raise Refused(f"the queue of {worker.name} is not set up: run `muse-task init {worker.name}`")


def build_gate_task(worker, task_id, text, staged):
    """Build the task folder in tmp/, then one rename puts it in inbox/: the worker never sees half a task."""
    require_queue(worker)
    building = worker.root / "tmp" / task_id
    os.mkdir(building, 0o700)
    try:
        atomic_write(building / "task.md", text)
        os.mkdir(building / "in", 0o700)
        for relative, source, _ in staged:
            copy_file(source, building / "in" / relative)
        os.rename(building, worker.root / "inbox" / task_id)
    except BaseException:
        shutil.rmtree(building, ignore_errors=True)
        raise


def build_shell_task(worker, task_id, text, staged):
    """The inputs and the empty output folder first, then the task file into tmp/ and one rename into inbox/."""
    require_queue(worker)
    inputs, outputs = worker.files / "in" / task_id, worker.files / "out" / task_id
    made, scrap = [], worker.root / "tmp" / f"{task_id}.md"
    try:
        for folder in (inputs, outputs):
            make_private_folders(folder.parent)
            os.mkdir(folder, 0o700)
            made.append(folder)
        for relative, source, _ in staged:
            copy_file(source, inputs / relative)
        handle = os.open(scrap, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(handle, "wb") as stream:
            stream.write(text)
        os.rename(scrap, worker.root / "inbox" / f"{task_id}.md")
    except BaseException:
        for folder in made:
            shutil.rmtree(folder, ignore_errors=True)
        try:
            os.unlink(scrap)
        except OSError:
            pass
        raise


class Parcel:
    """A mail task's email, built when a mail worker is looked at: in.zip once, then one message for each worker."""

    def __init__(self, task_id, title, text, staged, now):
        self.task_id, self.title, self.text, self.staged, self.now = task_id, title, text, staged, now
        self.body = self.archive = None
        self.built = self.too_big = False
        self.messages = {}

    def message(self, worker):
        """(the message as bytes, its Message-ID, its subject). mail.TooBig when it is over mail.MAX_SEND."""
        if not self.built:
            self.body = mail.task_body(self.text)
            try:
                self.archive = mail.build_archive(self.staged, self.now) if self.staged else None
            except mail.TooBig:
                self.too_big = True
            self.built = True
        if self.too_big:
            raise mail.TooBig(None)
        if worker.name not in self.messages:
            built = mail.task_message(worker, self.task_id, self.title, self.body, self.archive, self.now)
            if len(built[0]) > mail.MAX_SEND:
                raise mail.TooBig(len(built[0]))
            self.messages[worker.name] = built
        return self.messages[worker.name]

    def size_problem(self, worker):
        """Why this worker cannot take the task by email, or None."""
        try:
            self.message(worker)
        except mail.TooBig as error:
            return mail.size_note(error.args[0] if error.args else None)
        return None


def send_mail_task(worker, parcel, due, network):
    """Make the task's record, then send its email. A send that fails removes the record: nothing counts as sent, and
    the id is free again. Raises mail.MailError when the email could not be sent."""
    data, message_id, subject = parcel.message(worker)
    sent = {"id": parcel.task_id, "message_id": message_id, "subject": subject, "sent_at": config.iso(parcel.now),
            "deadline": config.iso(due), "from": worker.sender, "to": worker.mailbox, "bytes": len(data)}
    record = mail.make_record(worker, parcel.task_id, parcel.body, parcel.staged, sent, copy_file)
    try:
        network.send(worker, worker.sender, worker.mailbox, data)
    except BaseException:
        mail.remove(record)
        raise


def named_worker(views, name, notes):
    """The worker the caller chose. It must be able to take a task at all; its allowance is the caller's to judge."""
    for view in views:
        if view["name"] == name:
            if not view["usable"]:
                raise Refused(f"{name} cannot take a task now: {view['why_not']}")
            if view["allowance"] != "good":
                notes.append(f"{name}: {view['allowance_note']} (the task was sent because you named it)")
            return view
    raise Refused(f"no worker is called {clean(name, 40)}; the pool has {', '.join(view['name'] for view in views)}")


def submit(workers, instructions, inputs=(), deadline="2h", worker_name="auto", title=None, task_id=None,
           created_by="muse-task", now=None, network=None, tell=None):
    """Hand a task to a worker: `worker_name` is a name, or `auto` for the next eligible one in turn.

    Returns {"id", "worker", "notes"}. The inputs are copied, never moved. Nothing is changed when a check fails.
    A mail worker whose email would be too big is passed over in `auto` mode, and refused when named. When an email
    cannot be sent, `auto` tells `tell` and tries the next eligible worker; a named worker is refused.
    """
    now = (now or config.now_utc()).replace(microsecond=0)
    network = network or mail.NETWORK
    instructions = check_instructions(instructions)
    title, created_by = check_title(title), check_created_by(created_by)
    due = parse_deadline(deadline, now)
    task_id = check_id(task_id) if task_id else f"task-{now:%Y%m%d-%H%M%S}-{config.random_suffix(6)}"
    if id_in_use(workers, task_id):
        raise Refused(f"a task with the id {task_id} exists already")
    staged = stage_inputs(inputs)
    gate_text = checked_size(gate_task_text(task_id, created_by, now, due, title, instructions))
    parcel = Parcel(task_id, title, gate_text.decode("utf-8"), staged, now)
    readings = allowance.load()
    notes, views = [], [inspect(worker, now, readings) for worker in workers]
    for view in views:
        if view["kind"] == "mail" and view["usable"] and worker_name in ("auto", view["name"]):
            problem = parcel.size_problem(next(worker for worker in workers if worker.name == view["name"]))
            if problem:
                view["usable"], view["why_not"] = False, problem
    decide(views)
    named = worker_name != "auto"
    while True:
        if named:
            view = named_worker(views, worker_name, notes)
        else:
            with Turn() as turn:
                view = pick(views, turn.last())
                turn.remember(view["name"])
        worker = next(worker for worker in workers if worker.name == view["name"])
        if worker.kind != "mail":
            break
        try:
            send_mail_task(worker, parcel, due, network)
            return {"id": task_id, "worker": worker.name, "notes": notes}
        except mail.MailError as error:
            failure = str(error)
        if named:
            raise Refused(f"{worker.name}: the task's email could not be sent: {failure}")
        if tell:
            tell(f"{worker.name}: the task's email could not be sent ({failure}): trying the next eligible worker")
        view["usable"], view["why_not"] = False, f"its email could not be sent ({failure})"
        decide(views)
    if worker.kind == "gate":
        build_gate_task(worker, task_id, gate_text, staged)
    else:
        text = shell_task_text(task_id, created_by, now, due, title, instructions,
                               display_path(worker.files / "in" / task_id), display_path(worker.files / "out" / task_id))
        build_shell_task(worker, task_id, checked_size(text), staged)
    return {"id": task_id, "worker": worker.name, "notes": notes}


# --- fetch and cancel

def fetch(workers, task_id, destination, network=None):
    """Copy a finished task's result and output files into a new (or empty) folder: `result.md` and `out/...`.
    A mail task's reply is read first, when it has not been read yet. A task that has not ended is refused, with its
    notes, such as a mailbox that could not be read."""
    info = task_info(workers, task_id, network)
    if info["state"] not in config.STATUSES:
        raise Refused(f"the task has not ended: it is {info['state']}" + "".join(f"; {note}" for note in info.get("notes", ())))
    found = locate(workers, task_id)
    target = Path(os.path.abspath(os.path.expanduser(destination)))
    if os.path.lexists(target) and (not is_real_dir(target) or os.listdir(target)):
        raise Refused("the destination exists and is not an empty folder")
    outputs = files_under(found.outputs_folder(), "the task's output files")      # every file checked before any is copied
    if not os.path.lexists(target):
        os.makedirs(target, mode=0o700)
    total, count = 0, 0
    if is_real_file(found.result_file()):
        copy_file(found.result_file(), target / "result.md")
    for relative, path, size in outputs:
        copy_file(path, target / "out" / relative)
        total, count = total + size, count + 1
    return {"id": task_id, "worker": info["worker"], "state": info["state"], "to": str(target), "files": count,
            "bytes": total, "result": is_real_file(target / "result.md"), "notes": info.get("notes", [])}


def remove_folder(path):
    if is_real_dir(path):
        shutil.rmtree(path, ignore_errors=True)


def cancel_mail(found, network, now=None):
    """Read the mailbox once, for a reply that ended the task already; then mark the task cancelled and send the cancel
    email in the task's thread (`mail.cancel`). The task counts as cancelled at once. Replies that come later are
    ignored."""
    network = network or mail.NETWORK
    settled = mail.settle(found.worker, found.path, found.id, network, now)
    if settled["state"] in config.STATUSES:
        raise Refused(f"the task has ended already: {settled['state']}")
    was = mail.cancel(found.worker, found.path, found.id, network, now)
    return {"id": found.id, "worker": found.worker.name, "was": was, "result": "cancelled", "notes": settled["notes"]}


def cancel(workers, task_id, network=None):
    """Take a waiting task back, or ask the worker that has claimed it to stop at its next safe point. A mail task is
    cancelled by email, and counts as cancelled at once."""
    check_id(task_id)
    for attempt in range(2):
        found = locate(workers, task_id)
        if found is None:
            raise NotFound(f"no task {task_id}")
        if found.worker.kind == "mail":
            return cancel_mail(found, network)
        if found.place not in ("inbox", "claimed"):
            raise Refused(f"the task has ended already: {ended_status(found)}")
        worker = found.worker
        if found.place == "inbox":
            scrap = worker.root / "tmp" / f"{task_id}.cancelled-{config.random_suffix(6)}"
            try:
                os.rename(found.path, scrap)      # a worker that claims it at the same moment loses, or wins, cleanly
            except OSError:
                continue                          # it was claimed an instant ago: look again
            if worker.kind == "gate":
                shutil.rmtree(scrap, ignore_errors=True)
            else:
                os.unlink(scrap)
                remove_folder(worker.files / "in" / task_id)
                remove_folder(worker.files / "out" / task_id)
            return {"id": task_id, "worker": worker.name, "was": "waiting", "result": "removed"}
        try:
            atomic_write(found.cancel_marker(), f"cancel requested {config.iso()}\n".encode("utf-8"))
        except OSError:
            continue                              # it ended an instant ago: look again
        return {"id": task_id, "worker": worker.name, "was": "claimed", "result": "cancel requested"}
    raise Refused("the task kept moving while it was being cancelled: try again")


# --- init

def make_queue(worker):
    """A gate or shell worker's queue folders, or a mail worker's folder for its task records."""
    if worker.kind == "mail":
        make_private_folders(worker.root)
        return
    for name in config.QUEUE_FOLDERS:
        make_private_folders(worker.root / name)
    if worker.kind == "shell":
        make_private_folders(worker.files / "in")
        make_private_folders(worker.files / "out")


MAIL_OPTIONS = {"mailbox": "--mailbox", "sender": "--sender", "login": "--login", "smtp": "--smtp", "imap": "--imap",
                "password_command": "--password-command", "auth_server": "--auth-server", "folder": "--folder"}
GMAIL_SMTP = "smtp.gmail.com:465"
GMAIL_IMAP = "imap.gmail.com:993"
GMAIL_AUTH_SERVER = "mx.google.com"
GMAIL_DOMAINS = ("gmail.com", "googlemail.com")    # the server defaults are Gmail's, so only a Gmail login gets them
KEYCHAIN_SERVICE = "muse-pool"
KEYCHAIN_PROGRAM = "/usr/bin/security"


def macos_password_command(login):
    return [KEYCHAIN_PROGRAM, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", login, "-w"]


def is_gmail(address):
    """The address is a Gmail one, whose servers the defaults name."""
    return isinstance(address, str) and address.rpartition("@")[2].lower() in GMAIL_DOMAINS


def same_mail_setting(worker, key, value):
    """An init option agrees with the setting of a mail worker that is listed already."""
    if key in ("smtp", "imap"):
        try:
            return config.server(value, key) == getattr(worker, key)
        except config.SettingsError:
            return False
    if key == "password_command":
        return isinstance(value, (list, tuple)) and tuple(value) == worker.password_command
    return value == getattr(worker, key)


def init_worker(name, kind=None, root=None, files=None, key_text=None, today=None, mail_settings=None, platform=None):
    """Put a worker in the settings file (if it is not there), make its queue folders, and, for a gate worker whose public
    key is given, make the line the owner adds to `~/.ssh/authorized_keys`. Nothing in `~/.ssh` is touched.

    `kind`, `root` and `files` are None when they were not given: a worker that is listed already keeps its entry, and
    anything given must agree with it. When `kind` is None and `mailbox` or `sender` is given, `kind` defaults to `mail`
    (with Gmail's servers when the login is a Gmail address, and on macOS the keychain password command). A login at
    another domain must name its servers: the defaults would send its password to Google. A key that cannot be used is refused before
    anything is changed. `mail_settings` holds a mail worker's settings ({"mailbox": ..., "password_command": [...], ...});
    nothing logs in to a mail server.
    """
    if not config.is_id(name):
        raise Refused(f"a worker's name matches {config.ID_RE.pattern}, such as muse-2")
    platform = sys.platform if platform is None else platform
    shell_key = f"{name} is a shell worker: its key opens a shell, and this pool does not restrict it"
    mail_key = f"{name} is a mail worker: it has no key, and muse-task reaches it by email"
    mail_settings = {key: value for key, value in (mail_settings or {}).items() if value is not None}
    for key in mail_settings:
        if key not in MAIL_OPTIONS:
            raise Refused(f"{clean(key, 40)} is not a setting of a mail worker")
    first_option = MAIL_OPTIONS[next(iter(mail_settings))] if mail_settings else None
    effective_kind = kind
    if effective_kind is None and ("mailbox" in mail_settings or "sender" in mail_settings):
        effective_kind = "mail"
    parsed = None
    if key_text is not None:
        if effective_kind == "shell":
            raise Refused(shell_key)
        if effective_kind == "mail":
            raise Refused(mail_key)
        parsed = keys.parse_public_key(key_text, name, today)
    if mail_settings and effective_kind not in (None, "mail"):
        raise Refused(f"{first_option} is for a mail worker, not a {effective_kind} worker")
    used_keychain_default = False
    try:
        data = config.read_raw()
        listed = next((item for item in data["workers"] if isinstance(item, dict) and item.get("name") == name), None)
        added = listed is None
        if added:
            if mail_settings and effective_kind != "mail":
                raise Refused(f"{first_option} is for a mail worker: add --kind mail")
            entry = {"name": name}
            if effective_kind and effective_kind != "gate":
                entry["kind"] = effective_kind
            if root:
                entry["root"] = display_path(config.location(root, "--root"))
            if files:
                entry["files"] = display_path(config.location(files, "--files"))
            if effective_kind == "mail":
                merged = dict(mail_settings)
                login = merged.get("login") or merged.get("sender")
                if is_gmail(login):
                    merged.setdefault("smtp", GMAIL_SMTP)
                    merged.setdefault("imap", GMAIL_IMAP)
                    merged.setdefault("auth_server", GMAIL_AUTH_SERVER)
                elif login is not None and "mailbox" in merged:
                    missing = [MAIL_OPTIONS[key] for key in ("smtp", "imap", "auth_server") if key not in merged]
                    if missing:
                        raise Refused(f"give {', '.join(missing)}: the defaults are Gmail's, and the login is not a Gmail "
                                      f"address (see docs/mail-workers.md)")
                if "password_command" not in merged:
                    if platform != "darwin":
                        raise Refused("give --password-command on this system: the macOS keychain default works only on macOS")
                    if login is not None:
                        merged["password_command"] = macos_password_command(login)
                        used_keychain_default = True
                for key in config.MAIL_KEYS:
                    if key in merged:
                        entry[key] = list(merged[key]) if key == "password_command" else merged[key]
            entry["enabled"] = True
            data["workers"].append(entry)
            config.workers_from(data)                  # the whole pool still makes sense
            write_settings(data)
        worker = next(item for item in config.load_settings() if item.name == name)
        if not added:
            if effective_kind and effective_kind != worker.kind:
                raise Refused(f"{name} is listed as a {worker.kind} worker: change the settings file to change that")
            if root and config.location(root, "--root") != worker.root:
                raise Refused(f"{name} is listed with another root: change the settings file to change that")
            if files and (worker.files is None or config.location(files, "--files") != worker.files):
                raise Refused(f"{name} is listed with other files: change the settings file to change that")
            if mail_settings and worker.kind != "mail":
                raise Refused(f"{name} is listed as a {worker.kind} worker, which has no {first_option}")
            for key, value in mail_settings.items():
                if not same_mail_setting(worker, key, value):
                    raise Refused(f"{name} is listed with another {key}: change the settings file to change that")
    except config.SettingsError as error:
        raise Refused(str(error)) from None
    if parsed and worker.kind == "mail":
        raise Refused(mail_key)
    if parsed and worker.kind != "gate":
        raise Refused(shell_key)
    make_queue(worker)
    result = {"worker": worker, "added": added, "settings": str(config.settings_path()), "line": None,
              "fingerprint": None, "platform": platform, "used_keychain_default": used_keychain_default}
    if parsed:
        key, comment, result["fingerprint"] = parsed
        named = os.environ.get("MUSE_POOL_CONFIG")
        result["line"] = keys.authorized_line(name, config.gate_script(), key, comment,
                                              config_path=config.settings_path() if named else None)
    return result
