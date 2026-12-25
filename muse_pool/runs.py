"""The runs of a task: which task a worker's agent works on next, and when a run is over.

Muse stops an agent's run 10 minutes after it starts, and says nothing. So a task that has not ended gets a new run when
its last one is over, and the agent goes on from its own notes and from the files it has sent. All of that is decided
here, on the owner's computer. The worker's hook only asks (`muse-gate watch`), and wakes the agent when it is told to.

A task in claimed/ has a file `runs`: a line `<time> woken` for each wake, and a line `<time> started` when an agent
answers one with `muse-gate claim`.

The gate and `muse-task` can both be at work on a queue. So whoever reads how a task stands and then changes it, does both
while it holds the queue's lock (`locked`).

Python 3.9 standard library only. Tests: tests/test_runs.py.
"""
import contextlib
import fcntl
import math
import os
import shutil
import stat
from pathlib import Path

from . import config, paths
from .paths import Refused, atomic_write, files_under, task_folders

RUN_LIMIT = 600                    # Muse stops a run this many seconds after it starts
RUN_OVER = 660                     # so a run is over this long after its claim, even when a script it left behind still calls
START_LIMIT = 180                  # a wake that is not answered in this time gets another one. Each next one waits twice as long
MAX_RUNS = 6                       # a task that has not ended after its sixth run is given up
CLOCK_SLACK = 300                  # a time this far ahead of now was written while the clock was wrong
RECORD_MAX = 1 << 16


@contextlib.contextmanager
def locked(root):
    """Hold the queue's lock. Nobody waits for a worker while they hold it, and it is never taken twice."""
    handle = os.open(Path(root) / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def since(moment, now):
    """The seconds from a time in `runs` until now. One that is well ahead of now counts as long past: it holds nothing up."""
    passed = now - moment
    return passed if passed > -CLOCK_SLACK else math.inf


class Runs:
    """What is known of a task's runs: `wakes` and `count` (the runs that started), `unanswered` (the wakes since the
    last start) and `last` (the time of the last wake or start)."""

    def __init__(self, task):
        self.wakes = self.count = self.unanswered = 0
        self.last = 0.0
        for line in (paths.read_text(Path(task) / "runs", RECORD_MAX) or "").splitlines():
            stamp, _, word = line.partition(" ")
            moment = config.parse_iso(stamp)
            if moment is None or word not in ("woken", "started"):
                continue
            self.last = moment.timestamp()
            if word == "woken":
                self.wakes, self.unanswered = self.wakes + 1, self.unanswered + 1
            else:
                self.count, self.unanswered = self.count + 1, 0

    def working(self, now):
        """An agent has started on the task, and its run may still be going."""
        return self.count > 0 and not self.unanswered and since(self.last, now) < RUN_OVER

    def starting(self, now):
        """An agent was woken for the task a moment ago."""
        return self.unanswered > 0 and since(self.last, now) < START_LIMIT

    def resting(self, now):
        """The last wakes were not answered, and it is too early for the next one."""
        return self.unanswered > 0 and since(self.last, now) < START_LIMIT * 2 ** (self.unanswered - 1)


def note(task, word):
    """Add a line to the task's file `runs`."""
    handle = os.open(Path(task) / "runs", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    with os.fdopen(handle, "wb") as stream:
        stream.write(f"{config.iso()} {word}\n".encode())


def past_deadline(task, now):
    due = config.parse_iso(paths.read_front_matter(Path(task) / "task.md").get("deadline"))
    return due is not None and due.timestamp() <= now


def why_over(task, now):
    """(status, reason) when a claimed task that no agent works on gets no other run, or None when it does."""
    runs = Runs(task)
    if runs.working(now) or runs.starting(now):
        return None
    if os.path.lexists(Path(task) / "cancel"):
        return "cancelled", "it was cancelled"
    if runs.count >= MAX_RUNS:
        return "failed", f"its {MAX_RUNS} runs were over before it was finished"
    if past_deadline(task, now):
        return "failed", "its deadline passed before it was finished"
    return None


def place_of(status):
    """The folder that a task goes to when it ends with this status."""
    return "done" if status in config.ENDED_IN_DONE else "failed"


def close(root, task, status, result):
    """Write how a task ended, drop what only the queue needed, and move the task to done/ or failed/."""
    atomic_write(task / "result.md", result)
    atomic_write(task / "status", (status + "\n").encode())
    for leftover in (task / "cancel", task / ".tmp"):
        if os.path.lexists(leftover):
            if stat.S_ISDIR(os.lstat(leftover).st_mode):
                shutil.rmtree(leftover, ignore_errors=True)
            else:
                os.unlink(leftover)
    os.rename(task, Path(root) / place_of(status) / task.name)


def end(root, place, task_id, status, reason):
    """End a task that its agent did not end: say why in result.md, and move it. What the agent sent stays in out/."""
    task = Path(root) / place / task_id
    runs = Runs(task)
    try:
        sent = [relative for relative, _, _ in files_under(task / "out")]
    except Refused:
        sent = []
    lines = [f"muse-pool ended this task: {reason}.", "",
             f"Wakes: {runs.wakes}. Runs that started: {runs.count}. Files that came: {len(sent)}."]
    lines += [f"- out/{relative}" for relative in sent]
    close(root, task, status, ("\n".join(lines) + "\n").encode("utf-8", "replace"))


def settle(root, now):
    """End every task whose time is over, so that nobody waits for an agent that will not come."""
    root = Path(root)
    for place in ("claimed", "inbox"):
        for task_id in task_folders(root / place):
            task = root / place / task_id
            try:
                if place == "claimed":
                    over = why_over(task, now)
                else:
                    over = ("expired", "its deadline passed before the worker could start it") if past_deadline(task, now) else None
                if over:
                    end(root, place, task_id, *over)
            except (Refused, OSError):
                continue                       # it cannot be ended now: the next look tries again


def waiting(root):
    """The tasks in inbox/, oldest first: by the time their task.md was written, then by id."""
    folder = Path(root) / "inbox"
    found = []
    for task_id in task_folders(folder):
        try:
            found.append((os.lstat(folder / task_id / "task.md").st_mtime, task_id))
        except OSError:
            continue                           # a folder with no task.md is no task
    return [task_id for _, task_id in sorted(found)]


def next_run(root, now):
    """The task to wake the agent for, with the wake's number, or (None, why there is none). One task at a time."""
    root = Path(root)
    settle(root, now)
    for task_id in task_folders(root / "claimed"):
        runs = Runs(root / "claimed" / task_id)
        if runs.working(now) or runs.starting(now):
            return None, "a task is being worked on"
        if runs.resting(now):
            return None, f"no agent has answered the last {runs.unanswered} wakes: the next one waits"
        break
    else:
        ids = waiting(root)
        if not ids:
            return None, "no task is waiting"
        task_id = ids[0]
        os.rename(root / "inbox" / task_id, root / "claimed" / task_id)
    note(root / "claimed" / task_id, "woken")
    return task_id, Runs(root / "claimed" / task_id).wakes


def start(task, number):
    """An agent answers its wake. Returns (the run's number, the time at which Muse may stop the run): the agent may have
    been running for a minute before it asked.

    `number` is the wake's own. An agent whose wake is not the last one is refused: a newer one has the task. The same
    agent may ask again, for an answer that was lost.
    """
    runs = Runs(task)
    if not runs.wakes or number != str(runs.wakes):
        raise Refused("another agent was woken for this task after you: end your run")
    if runs.unanswered:
        note(task, "started")
        runs = Runs(task)
    return runs.count, runs.last + RUN_LIMIT - 60
