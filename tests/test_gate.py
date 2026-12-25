"""muse-gate's tests: every verb, every refusal, and what a failed call leaves behind (nothing).

    python3 -m unittest discover -s tests -v

The gate runs in this process (`gate.run`), on a pool in a temporary HOME. The last class runs `bin/muse-gate` itself.
"""
import fcntl
import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import SKILL, PoolTestCase, config, gate, mail_entry, paths, runs

CANARY = b"canary-c0ffee-never-logged"          # put in every payload: it must never reach the log


def sample_allowance(percent=25, zone="+00"):
    """Made-up `subscription-status status` text whose reset is 3 days from now."""
    reset = config.now_utc() + timedelta(days=3)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    half = "PM" if reset.hour >= 12 else "AM"
    when = f"{months[reset.month - 1]} {reset.day} at {reset.hour % 12 or 12}:{reset:%M} {half} {zone}"
    return (f"The user does not have a subscription.\n"
            f"Usage: {percent}% of free weekly limit.\n"
            f"Weekly limit resets {when}\n"
            f"Additional tokens: 0% used (10B tokens left)\n").encode("utf-8")


class GateCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.root = self.worker("muse-2").root

    def claimed(self, task_id="task-one", inputs=None, wakes=1, started=True, **more):
        """A task the worker has in claimed/, with a `runs` record."""
        folder = self.put_task("muse-2", task_id, inputs=inputs, where="claimed", **more)
        stamp = config.iso()
        lines = [f"{stamp} woken"] * wakes
        if started and wakes > 0:
            lines.append(f"{stamp} started")
        if lines:
            (folder / "runs").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return folder

    def watch(self, stdin=b"", worker="muse-2", wait=0, words=None):
        with mock.patch.object(gate, "WATCH_SECONDS", wait):
            return self.gate("watch" if words is None else None, stdin=stdin, worker=worker, words=words)

    @staticmethod
    def cmd(*words):
        """A command line that splits into exactly these words, whatever characters they hold."""
        return " ".join(shlex.quote(word) for word in words)

    def leftovers(self):
        """Any temporary file anywhere in the queue."""
        return [str(path.relative_to(self.root)) for path in self.root.rglob("*")
                if path.is_file() and (path.name.endswith(".tmp") or path.parent.name == ".tmp")]

    def assertRefused(self, run, *words):
        self.assertEqual(run.code, 2, run.err)
        self.assertTrue(run.err.startswith("refused: "), run.err)
        self.assertEqual(run.out, b"", "a refusal writes nothing to stdout")
        for word in words:
            self.assertIn(word, run.err)
        self.assertNotIn(str(self.home), run.err, "a refusal never names a folder of this computer")
        self.assertNotIn("Traceback", run.err)


class WatchTests(GateCase):
    def test_writes_the_heartbeat_and_answers_silent_when_empty(self):
        run = self.watch()
        self.assertEqual((run.code, run.lines), (0, ["silent: no task is waiting"]))
        stamp, state = (self.root / ".alive").read_text().split()
        self.assertEqual(state, "ok")
        age = (config.now_utc() - config.parse_iso(stamp)).total_seconds()
        self.assertTrue(0 <= age < 5, age)
        self.assertEqual(self.leftovers(), [])

    def test_saves_the_allowance_report_from_raw_text(self):
        run = self.watch(stdin=sample_allowance(percent=17))
        self.assertEqual(run.code, 0, run.err)
        saved = json.loads((self.root / "status.json").read_text())
        self.assertEqual((saved["worker"], saved["ok"], saved["error"]), ("muse-2", True, None))
        self.assertEqual((saved["weekly_used_percent"], saved["extra_used_percent"]), (17, 0))
        self.assertIsNotNone(config.parse_iso(saved["weekly_resets_at"]))
        self.assertIsNotNone(config.parse_iso(saved["checked_at"]))
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "status.json").st_mode), 0o600)

        # Named zone (such as CST) keeps usage with weekly_resets_at null.
        self.watch(stdin=sample_allowance(percent=12, zone="CST"))
        saved = json.loads((self.root / "status.json").read_text())
        self.assertEqual((saved["ok"], saved["weekly_used_percent"], saved["weekly_resets_at"]), (True, 12, None))

    def test_allowance_text_over_4_kib_or_unreadable_or_empty_still_watches(self):
        cases = [
            ("over 4 KiB", sample_allowance() + b" " * (gate.MAX_ALLOWANCE + 10), "the allowance text could not be read"),
            ("unreadable", b"not allowance output at all\n", "the allowance text could not be read"),
            ("non-utf8", b"\xff\xfe\x00", "the allowance text could not be read"),
            ("empty", b"", "no allowance text came"),
            ("whitespace", b"   \n\t\n", "no allowance text came"),
        ]
        for label, data, error in cases:
            with self.subTest(label):
                run = self.watch(stdin=data)
                self.assertEqual((run.code, run.lines), (0, ["silent: no task is waiting"]))
                saved = json.loads((self.root / "status.json").read_text())
                self.assertEqual((saved["worker"], saved["ok"], saved["weekly_used_percent"], saved["error"]),
                                 ("muse-2", False, None, error))

    def test_a_stop_file_stops_it_without_waiting_or_waking(self):
        (self.root / "STOP").write_text("")
        self.put_task("muse-2", "task-one")
        started = time.monotonic()
        run = self.watch(wait=30)
        self.assertEqual((run.code, run.lines), (0, ["silent: the owner stopped this worker"]))
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue((self.root / ".alive").read_text().endswith(" stopped\n"))
        self.assertTrue((self.root / "inbox" / "task-one").is_dir())

    def test_wakes_oldest_task_and_stays_silent_while_worked_on(self):
        for name, age in (("task-b", 20), ("task-c", 30), ("task-a", 10)):
            folder = self.put_task("muse-2", name)
            moment = time.time() - age
            os.utime(folder / "task.md", (moment, moment))
        run = self.watch()
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.lines, [f"wake: A task from your owner's queue is ready. Run: {gate.GATE} claim task-c 1"])
        self.assertTrue((self.root / "claimed" / "task-c").is_dir())
        self.assertFalse((self.root / "inbox" / "task-c").exists())
        self.assertIn("id=task-c", self.gate_log()[-1])

        # While task-c is starting, another watch is silent.
        self.assertEqual(self.watch().lines, ["silent: a task is being worked on"])

    def test_the_lock_turns_a_second_hook_away(self):
        lock = os.open(self.root / ".watch.lock", os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.put_task("muse-2", "task-one")
            run = self.watch(stdin=sample_allowance(), wait=30)
            self.assertEqual((run.code, run.lines), (0, ["silent: the last check is still going"]))
            self.assertFalse((self.root / ".alive").exists(), "a turned-away hook does not touch .alive")
            self.assertTrue((self.root / "inbox" / "task-one").is_dir())
        finally:
            os.close(lock)
        # Once the lock is free, watch wakes the task.
        self.assertEqual(self.watch().lines[0][:6], "wake: ")

    def test_a_hook_whose_connection_hangs_does_not_block_the_next_one(self):
        """Muse's computer may be put to sleep in the middle of a check: then its text never ends, for hours."""
        reading, end = threading.Event(), threading.Event()

        class Hanging:
            def read(self, size=-1):
                reading.set()
                end.wait(30)
                return b""

        hung = []
        thread = threading.Thread(target=lambda: hung.append(self.gate("watch", stdin=Hanging())))
        with mock.patch.object(gate, "WATCH_SECONDS", 0):
            thread.start()
            try:
                self.assertTrue(reading.wait(10))
                self.put_task("muse-2", "task-one")
                self.assertEqual(self.gate("watch").lines[0][:6], "wake: ")
            finally:
                end.set()
                thread.join()
        self.assertEqual(hung[0].lines, ["silent: a task is being worked on"])

    def test_a_question_that_comes_too_slowly_changes_nothing(self):
        """Its connection hung for hours, and nobody hears the answer: no wake is lost on it, and it is no heartbeat."""
        self.put_task("muse-2", "task-one")
        with mock.patch.object(gate, "TOO_LATE", -1):
            self.assertEqual(self.watch(stdin=sample_allowance()).lines, ["silent: the question came too slowly"])
        self.assertTrue((self.root / "inbox" / "task-one").is_dir())
        self.assertFalse((self.root / ".alive").exists())
        self.assertFalse((self.root / "status.json").exists())
        self.assertEqual(self.watch().lines[0][:6], "wake: ")

    def test_a_check_that_this_computer_slept_through_wakes_nobody(self):
        """The lid is closed in the middle of a check. Hours later a task comes, just as the old check goes on."""
        clock, case = [time.time()], self

        class Clock:
            """Stands for the module `time`. As on a Mac, the monotonic clock stops while the computer sleeps."""
            monotonic = staticmethod(time.monotonic)

            @staticmethod
            def time():
                return clock[0]

            @staticmethod
            def sleep(seconds):
                clock[0] += 7200
                case.put_task("muse-2", "task-one")

        with mock.patch.object(gate, "time", Clock):
            run = self.watch(wait=30)
        self.assertEqual(run.lines, ["silent: nobody waits for this answer any more"])
        self.assertTrue((self.root / "inbox" / "task-one").is_dir())

    def test_wakes_the_moment_a_task_arrives(self):
        folder = self.put_task("muse-2", "task-late", where="tmp")

        def deliver():
            time.sleep(0.3)
            os.rename(folder, self.root / "inbox" / "task-late")

        thread = threading.Thread(target=deliver)
        thread.start()
        started = time.monotonic()
        run = self.watch(wait=20)
        thread.join()
        self.assertEqual(run.lines, [f"wake: A task from your owner's queue is ready. Run: {gate.GATE} claim task-late 1"])
        self.assertLess(time.monotonic() - started, 5)

    def test_ignores_what_is_not_a_task_folder(self):
        inbox = self.root / "inbox"
        (inbox / "README").write_text("x")
        (inbox / ".DS_Store").write_text("x")
        (inbox / "task-file").write_text("a file named like an id")
        (inbox / "Bad_Id").mkdir()
        self.assertEqual(self.watch().lines, ["silent: no task is waiting"])

    def test_refuses_arguments_and_missing_or_symlinked_queue_folders(self):
        self.assertRefused(self.watch(words=["watch", "5"]), "no argument")
        self.assertRefused(self.gate("watch 5"), "no argument")
        shutil.rmtree(self.root / "claimed")
        self.assertRefused(self.watch(), "not set up")
        (self.root / "claimed").mkdir()
        shutil.rmtree(self.root / "inbox")
        os.symlink(self.home, self.root / "inbox")
        self.assertRefused(self.watch(), "not set up")


class ClaimTests(GateCase):
    def test_prints_header_guide_inputs_sent_and_task_in_order(self):
        data = {"b.txt": b"bb", "sub/a.bin": b"\x00\x01\x02" * 100}
        folder = self.claimed("task-one", text="line one\nline two\n", inputs=data, wakes=1, started=False)
        (folder / "out").mkdir()
        (folder / "out" / "part1.txt").write_bytes(b"done1")
        run = self.gate("claim task-one 1")
        self.assertEqual(run.code, 0, run.err)
        printed = run.text

        # Order: run header -> how-to-work guide -> Input files -> Already sent -> The task marker -> task body last.
        pos_header = printed.index("Task task-one. This is run 1 of at most 6.")
        pos_guide = printed.index("# How to work")
        pos_inputs = printed.index("# Input files, for `gate get`")
        pos_sent = printed.index("# Files your owner has already, from `gate put`")
        pos_task = printed.index("# The task: everything below this line")
        pos_body = printed.index("line one\nline two\n")
        self.assertTrue(pos_header < pos_guide < pos_inputs < pos_sent < pos_task < pos_body)
        self.assertTrue(printed.endswith("# The task: everything below this line\n\nline one\nline two\n"))

        # The id is filled in throughout the guide.
        self.assertNotIn("<id>", printed[:pos_task])
        self.assertIn("gate touch task-one", printed[pos_guide:pos_inputs])

        # Exact input and output manifests.
        for name, body in data.items():
            line = f"in/{name}\t{len(body)} bytes\tsha256 {hashlib.sha256(body).hexdigest()}"
            self.assertIn(line, printed[pos_inputs:pos_sent])
        sent_line = f"out/part1.txt\t5 bytes\tsha256 {hashlib.sha256(b'done1').hexdigest()}"
        self.assertIn(sent_line, printed[pos_sent:pos_task])

    def test_empty_inputs_and_outputs_print_none_and_missing_final_newline_is_added(self):
        self.claimed("task-one", text="no newline at the end", wakes=1, started=False)
        run = self.gate("claim task-one 1")
        self.assertEqual(run.code, 0, run.err)
        self.assertIn("# Input files, for `gate get`\n\nnone\n", run.text)
        self.assertIn("# Files your owner has already, from `gate put`\n\nnone\n", run.text)
        self.assertTrue(run.text.endswith("# The task: everything below this line\n\nno newline at the end\n"))

    def test_the_claim_is_the_touch_and_repeating_it_adds_no_run(self):
        folder = self.claimed("task-one", text="hello\n", wakes=1, started=False)
        old = time.time() - 3600
        os.utime(folder / "task.md", (old, old))
        first = self.gate("claim task-one 1")
        self.assertEqual(first.code, 0, first.err)
        self.assertLess(time.time() - os.stat(folder / "task.md").st_mtime, 5)
        self.assertEqual(runs.Runs(folder).count, 1)

        again = self.gate("claim task-one 1")
        self.assertEqual(again.code, 0, again.err)
        self.assertIn("This is run 1 of at most 6.", again.lines[0])
        self.assertEqual(runs.Runs(folder).count, 1)

    def test_the_wake_number_must_match_the_latest_wake(self):
        self.claimed("task-one", wakes=2, started=False)
        self.assertRefused(self.gate("claim task-one 1"), "another agent was woken")
        self.assertRefused(self.gate("claim task-one 3"), "another agent was woken")
        self.assertRefused(self.gate("claim task-one abc"), "another agent was woken")
        run = self.gate("claim task-one 2")
        self.assertEqual(run.code, 0, run.err)
        self.assertIn("This is run 1 of at most 6.", run.lines[0])

        folder = self.claimed("task-two", wakes=0)
        self.assertRefused(self.gate("claim task-two 0"), "another agent was woken")
        self.assertFalse((folder / "runs").exists(), "nobody was woken for it, so no run starts")

    def test_missing_unclaimed_bad_ids_and_wrong_args_are_refused(self):
        self.put_task("muse-2", "task-waiting")
        self.assertRefused(self.gate("claim task-waiting 1"), "you do not have this task")
        self.assertRefused(self.gate("claim task-none 1"), "you do not have this task")
        for bad in ("Task-One", "../task-one", "ab", "a" * 65, "-abc", "task one", "task-one\n", "task_one", "tâsk-one"):
            with self.subTest(task_id=bad):
                self.assertRefused(self.gate(self.cmd("claim", bad, "1")), "not a task id")
        for bad_cmd in ("claim", "claim task-one", "claim task-one 1 extra"):
            with self.subTest(cmd=bad_cmd):
                self.assertRefused(self.gate(bad_cmd), "a task id and a number")

    def test_the_longest_and_shortest_ids_are_accepted(self):
        for task_id in ("abc", "0" * 64, "a-b"):
            self.claimed(task_id, wakes=1, started=False)
            self.assertEqual(self.gate(f"claim {task_id} 1").code, 0, task_id)

    def test_an_unreadable_task_ends_as_invalid(self):
        cases = {
            "missing task.md": lambda f: (f / "task.md").unlink(),
            "task.md over 1 MiB": lambda f: (f / "task.md").write_text("x" * (config.MAX_TEXT + 1)),
            "symlink in in/": lambda f: os.symlink(self.home, f / "in" / "link"),
            "symlink in out/": lambda f: ((f / "out").mkdir(), os.symlink(self.home, f / "out" / "link")),
        }
        for number, (label, break_it) in enumerate(cases.items(), 1):
            with self.subTest(label):
                task_id = f"task-bad-{number}"
                folder = self.claimed(task_id, wakes=1, started=False)
                break_it(folder)
                run = self.gate(f"claim {task_id} 1")
                self.assertRefused(run, "cannot be read, and is ended")
                self.assertFalse(folder.exists())
                ended = self.root / "failed" / task_id
                self.assertEqual((ended / "status").read_text(), "invalid\n")
                self.assertIn("its files could not be read", (ended / "result.md").read_text())

    def test_a_symlink_in_claimed_is_refused(self):
        os.symlink(self.home, self.root / "claimed" / "task-one")
        self.assertRefused(self.gate("claim task-one 1"), "symlink")


class GetTests(GateCase):
    def setUp(self):
        super().setUp()
        self.big = os.urandom(1024) * 2600           # 2.5 MiB, with bytes of every value, crossing two chunk edges
        self.claimed("task-one", inputs={"top.txt": b"top\n", "sub/deep/x.bin": self.big, "empty": b"",
                                         "a;b $(touch pwned) `id` *.txt": b"literal\n"})

    def test_streams_the_exact_bytes(self):
        run = self.gate("get task-one in/sub/deep/x.bin")
        self.assertEqual((run.code, run.out), (0, self.big))
        self.assertEqual(self.gate("get task-one in/empty").out, b"")
        self.assertIn("bytes=" + str(len(self.big)), self.gate_log()[-2])

    def test_does_not_run_or_expand_what_the_worker_sent(self):
        run = self.gate(self.cmd("get", "task-one", "in/a;b $(touch pwned) `id` *.txt"))
        self.assertEqual((run.code, run.out), (0, b"literal\n"))
        self.assertEqual(self.gate("get task-one in/*.txt").code, 2, "a glob is a name, not a pattern")
        self.assertEqual(self.gate("get task-one in/top.txt; touch pwned").code, 2, "a second command is extra arguments")
        self.assertEqual(self.gate("get task-one in/top.txt | cat").code, 2)
        self.assertEqual(self.gate("get task-one $HOME").code, 2)
        self.assertEqual(self.gate("$(touch pwned)").code, 2)
        self.assertEqual(self.gate("watch;touch pwned").code, 2)
        self.assertEqual(self.gate("`touch pwned`").code, 2)
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_refuses_paths_that_climb_or_are_odd(self):
        cases = ["../task-one/task.md", "sub/../top.txt", "./top.txt", "sub//deep/x.bin", "/etc/passwd", "sub/", ".", "..",
                 "a/" * 8 + "b", "x" * 256, "tab\there", "new\nline", "nul\x00byte"]
        for relpath in cases:
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate(self.cmd("get", "task-one", "in/" + relpath)))
        self.assertRefused(self.gate(b"get task-one \xff\xfe"), "not UTF-8")

    def test_a_path_names_its_folder_as_the_task_does(self):
        self.claimed("task-two", inputs={"in/x": b"deeper", "x": b"top"})
        self.assertEqual(self.gate("get task-two in/x").out, b"top")
        self.assertEqual(self.gate("get task-two in/in/x").out, b"deeper")
        for relpath in ("x", "out/x", "In/x", "/in/x", "./in/x", ""):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate(self.cmd("get", "task-two", relpath)), "the path starts with in/, as in in/notes.txt")
        for relpath in ("in", "in/"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate(self.cmd("get", "task-two", relpath)), "an empty path")

    def test_eight_levels_and_255_bytes_are_allowed(self):
        deep = "/".join(["d"] * 7 + ["f.txt"])
        long_name = "n" * 255
        self.claimed("task-two", inputs={deep: b"deep", long_name: b"long"})
        self.assertEqual(self.gate(f"get task-two in/{deep}").out, b"deep")
        self.assertEqual(self.gate(f"get task-two in/{long_name}").out, b"long")

    def test_refuses_what_is_not_a_regular_file_inside_the_task(self):
        inputs = self.root / "claimed" / "task-one" / "in"
        os.symlink(inputs / "top.txt", inputs / "link.txt")
        os.symlink(inputs / "sub", inputs / "linkdir")
        os.mkfifo(inputs / "pipe")
        for relpath, word in (("link.txt", "symlink"), ("linkdir/deep/x.bin", "symlink"), ("sub", "not a regular file"),
                              ("pipe", "not a regular file"), ("missing", "no such")):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate("get task-one in/" + relpath), word)

    def test_refuses_when_in_itself_is_a_symlink(self):
        task = self.root / "claimed" / "task-one"
        shutil.move(task / "in", self.home / "elsewhere")
        os.symlink(self.home / "elsewhere", task / "in")
        self.assertRefused(self.gate("get task-one in/top.txt"), "symlink")

    def test_refuses_an_unclaimed_or_unknown_task_and_wrong_argument_counts(self):
        self.put_task("muse-2", "task-two", inputs={"a": b"1"})
        self.assertRefused(self.gate("get task-two in/a"), "you do not have this task")
        self.assertRefused(self.gate("get task-none in/a"), "you do not have this task")
        self.assertRefused(self.gate("get task-one"), "a task id and a path")
        self.assertRefused(self.gate("get task-one in/top.txt extra"), "a task id and a path")
        self.assertRefused(self.gate("get BAD top.txt"), "not a task id")


class Dropping:
    """A stdin that gives one chunk and then fails. (A broken SSH connection does not look like this: it looks like the
    end of the file, as in `test_a_file_that_comes_short_is_not_kept`.)"""

    def __init__(self, first=b"x" * 1000):
        self.first, self.calls = first, 0

    def read(self, size=-1):
        self.calls += 1
        if self.calls == 1:
            return self.first
        raise ConnectionResetError("connection reset")


class PutTests(GateCase):
    def setUp(self):
        super().setUp()
        self.claimed("task-one")
        self.out = self.root / "claimed" / "task-one" / "out"

    def test_writes_the_file_whole_and_says_what_it_wrote_and_cancel_state(self):
        run = self.gate_put("task-one out/result.mp4", CANARY * 3)
        digest = hashlib.sha256(CANARY * 3).hexdigest()
        self.assertEqual((run.code, run.lines), (0, [f"put=out/result.mp4 bytes={len(CANARY) * 3} sha256={digest} cancel=no"]))
        self.assertEqual((self.out / "result.mp4").read_bytes(), CANARY * 3)
        self.assertEqual(stat.S_IMODE(os.stat(self.out / "result.mp4").st_mode), 0o600)
        self.assertEqual(self.leftovers(), [])

        (self.root / "claimed" / "task-one" / "cancel").write_text("")
        run = self.gate_put("task-one out/second.txt", b"ok")
        self.assertEqual(run.lines, [f"put=out/second.txt bytes=2 sha256={hashlib.sha256(b'ok').hexdigest()} cancel=yes"])

    def test_a_path_names_its_folder_as_the_task_does(self):
        """`put notes.txt` and `put out/notes.txt` would otherwise be two files, the second one in out/out/."""
        for relpath in ("notes.txt", "in/notes.txt", "result/out/notes.txt", "./out/notes.txt"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate_put(self.cmd("task-one", relpath), b"x"), "the path starts with out/, as in out/notes.txt")
        for relpath in ("out", "out/"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate_put(self.cmd("task-one", relpath), b"x"), "an empty path")
        self.assertEqual(self.gate_put("task-one out/notes.txt", b"x").code, 0)
        self.assertEqual([str(path.relative_to(self.out)) for path in self.out.rglob("*")], ["notes.txt"])

    def test_makes_the_folders_it_needs_and_takes_an_empty_file(self):
        run = self.gate_put("task-one out/a/b/c/empty.txt", b"")
        self.assertEqual(run.lines, [f"put=out/a/b/c/empty.txt bytes=0 sha256={hashlib.sha256(b'').hexdigest()} cancel=no"])
        self.assertTrue((self.out / "a" / "b" / "c" / "empty.txt").is_file())
        self.assertEqual(stat.S_IMODE(os.stat(self.out / "a").st_mode), 0o700)

    def test_replaces_a_file_it_wrote_before(self):
        self.gate_put("task-one out/f.txt", b"first")
        self.gate_put("task-one out/f.txt", b"second")
        self.assertEqual((self.out / "f.txt").read_bytes(), b"second")

    def test_a_large_file_comes_through_whole(self):
        body = os.urandom(5000) * 700                    # 3.3 MiB
        run = self.gate_put("task-one out/big.bin", body)
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual((self.out / "big.bin").read_bytes(), body)
        self.assertIn(hashlib.sha256(body).hexdigest(), run.text)

    def test_a_file_over_the_limit_is_refused_and_leaves_nothing(self):
        with mock.patch.object(gate, "MAX_FILE", 10):
            self.assertEqual(self.gate_put("task-one out/ok.txt", b"0123456789").code, 0)
            run = self.gate_put("task-one out/big.txt", b"01234567890")
            self.assertRefused(run, "over 10 bytes")
            self.assertEqual(self.gate_put("task-one out/ok.txt", b"0123456789ABC").code, 2)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["ok.txt"])
        self.assertEqual((self.out / "ok.txt").read_bytes(), b"0123456789", "a refused replacement keeps the old file")
        self.assertEqual(self.leftovers(), [])

    def test_the_task_limit_counts_every_file_and_forgets_the_one_it_replaces(self):
        with mock.patch.object(gate, "MAX_TASK", 20):
            self.assertEqual(self.gate_put("task-one out/a", b"x" * 12).code, 0)
            self.assertRefused(self.gate_put("task-one out/b", b"y" * 9), "2 GiB a task")
            self.assertEqual(self.gate_put("task-one out/b", b"y" * 8).code, 0)
            self.assertEqual(self.gate_put("task-one out/a", b"z" * 12).code, 0, "replacing a file frees its size")
            self.assertRefused(self.gate_put("task-one out/a", b"z" * 13))
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["a", "b"])
        self.assertEqual((self.out / "a").read_bytes(), b"z" * 12)

    def test_the_number_of_files_is_limited_but_a_replacement_is_not_a_new_file(self):
        with mock.patch.object(gate, "MAX_FILES", 3):
            for name in ("a", "b/c", "d"):
                self.assertEqual(self.gate_put(f"task-one out/{name}", b"x").code, 0)
            self.assertRefused(self.gate_put("task-one out/e", b"x"), "3 output files")
            self.assertRefused(self.gate_put("task-one out/b/f", b"x"), "3 output files")
            self.assertEqual(self.gate_put("task-one out/b/c", b"y").code, 0, "replacing a file adds none")
            self.assertEqual(self.gate_put("task-one out/a", b"").code, 0, "an empty replacement is a replacement too")
        self.assertEqual(sorted(path.name for path in self.out.rglob("*") if path.is_file()), ["a", "c", "d"])
        self.assertEqual(self.leftovers(), [])

    def test_a_task_already_over_the_limit_takes_nothing_more(self):
        with mock.patch.object(gate, "MAX_TASK", 5):
            self.assertEqual(self.gate_put("task-one out/a", b"12345").code, 0)
            self.assertRefused(self.gate_put("task-one out/b", b""), "already over")

    def test_a_file_that_comes_short_is_not_kept(self):
        """What a killed ssh client looks like to the gate: the first part of the file, and then its end."""
        body = os.urandom(3000)
        for came in (b"", body[:1], body[:2999], body + b"x", body * 2):
            with self.subTest(came=len(came)):
                run = self.gate("put task-one out/f.bin 3000", came)
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertRegex(run.err, r"^error: (only [0-9]+ of 3000|more than 3000) bytes came, so nothing was kept: send it again")
                self.assertIn("exit=1 note=", self.gate_log()[-1])
                self.assertFalse((self.out / "f.bin").exists())
                self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.gate_put("task-one out/f.bin", body).code, 0)
        self.assertEqual(self.gate("put task-one out/f.bin 3000", body[:10]).code, 1)
        self.assertEqual((self.out / "f.bin").read_bytes(), body, "the file that came whole stays")

    def test_the_size_is_a_number_as_wc_prints_it(self):
        self.assertEqual(self.gate(self.cmd("put", "task-one", "out/a", "       5"), b"12345").code, 0, "macOS pads the number")
        for word in ("", "five", "-5", "+5", "5.0", "0x5", "5 5", "٥", "9" * 16, "5\n6"):
            with self.subTest(size=word):
                self.assertRefused(self.gate(self.cmd("put", "task-one", "out/b", word), b"12345"), "the size in bytes", "wc -c")
        self.assertEqual([path.name for path in self.out.iterdir()], ["a"])

    def test_a_file_over_a_limit_is_refused_before_a_byte_is_read(self):
        stdin = Dropping()
        with mock.patch.object(gate, "MAX_FILE", 10):
            self.assertRefused(self.gate("put task-one out/big 11", stdin), "over 10 bytes (1 GiB a file)")
        self.assertEqual(stdin.calls, 0)

    def test_a_read_that_fails_leaves_no_file_and_no_temporary_file(self):
        run = self.gate("put task-one out/f.txt 2000", Dropping())
        self.assertEqual(run.code, 1)
        self.assertNotIn("Traceback", run.err)
        self.assertEqual(list(self.out.rglob("*")) if self.out.exists() else [], [])
        self.assertEqual(list((self.root / "claimed" / "task-one" / ".tmp").iterdir()), [])
        self.gate_put("task-one out/f.txt", b"good")
        self.assertEqual(self.gate("put task-one out/f.txt 2000", Dropping()).code, 1)
        self.assertEqual((self.out / "f.txt").read_bytes(), b"good", "a failed replacement keeps the old file")

    def test_refuses_paths_that_climb_or_collide(self):
        for relpath in ("../x", "a/../../x", "/abs", "", "a//b", "x" * 256, "a/" * 8 + "b", "tab\there"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate_put(self.cmd("task-one", "out/" + relpath), b"data"))
        self.gate_put("task-one out/dir/file", b"x")
        self.assertRefused(self.gate_put("task-one out/dir", b"x"), "folder")
        self.assertRefused(self.gate_put("task-one out/dir/file/deeper", b"x"), "file is where a folder")
        self.assertEqual(sorted(str(path.relative_to(self.out)) for path in self.out.rglob("*")), ["dir", "dir/file"])

    def test_never_follows_a_symlink_in_out(self):
        target = self.home / "outside"
        target.mkdir()
        self.out.mkdir()
        os.symlink(target, self.out / "linkdir")
        os.symlink(target / "victim", self.out / "linkfile")
        for relpath in ("linkdir/x", "linkdir", "linkfile"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate_put("task-one out/" + relpath, b"data"), "symlink")
        self.assertEqual(list(target.iterdir()), [], "nothing was written through a link")

    def test_a_symlink_as_out_itself_is_refused(self):
        os.symlink(self.home, self.out)
        self.assertRefused(self.gate_put("task-one out/x", b"data"), "symlink")
        self.assertEqual([path.name for path in self.home.iterdir() if path.name == "x"], [])

    def test_a_symlink_as_the_scratch_folder_is_refused(self):
        os.symlink(self.home, self.root / "claimed" / "task-one" / ".tmp")
        self.assertRefused(self.gate_put("task-one out/x", b"data"), "symlink")

    def test_shell_characters_in_a_name_stay_in_the_name(self):
        name = "a b;c$(touch pwned)`d`&e|f>g.txt"
        run = self.gate_put(self.cmd("task-one", "out/" + name), b"data")
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual((self.out / name).read_bytes(), b"data")
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_refuses_an_unclaimed_task_and_wrong_argument_counts(self):
        self.put_task("muse-2", "task-two")
        self.assertRefused(self.gate_put("task-two out/x", b"1"), "you do not have this task")
        for words in ("put task-one", "put task-one a", "put task-one a 1 b"):
            with self.subTest(words=words):
                self.assertRefused(self.gate(words, b"1"), "a task id, a path, and the file's size in bytes")
        self.assertRefused(self.gate_put("Task-One out/x", b"1"), "not a task id")


class Slow:
    """A stdin whose bytes come only when the test says so."""

    def __init__(self, data):
        self.data, self.started, self.go = io.BytesIO(data), threading.Event(), threading.Event()

    def read(self, size=-1):
        self.started.set()
        self.go.wait(30)
        return self.data.read(size)


class Parts:
    """A stdin that gives its first part at once, and waits for the test before each later one."""

    def __init__(self, *parts):
        self.parts, self.reads = list(parts), 0
        self.waiting, self.go = threading.Event(), threading.Event()

    def read(self, size=-1):
        self.reads += 1
        if self.reads > 1:
            self.waiting.set()
            self.go.wait(30)
        return self.parts.pop(0) if self.parts else b""


class SideBySideTests(GateCase):
    """Several calls at once: an agent that sends files side by side, and the owner's own commands in between."""

    def in_background(self, call):
        """Start a call in a thread. Returns a function that waits for it and gives its result."""
        results = []
        thread = threading.Thread(target=lambda: results.append(call()))
        thread.start()

        def result():
            thread.join(30)
            return results[0]

        return result

    def while_locked(self, call, change):
        """The call's result, when `change` happens after the call has begun and before it gets the queue's lock."""
        with runs.locked(self.root):
            result = self.in_background(call)
            time.sleep(0.2)
            change()
        return result()

    def test_many_files_at_once_for_a_new_task(self):
        folder = self.claimed("task-one")
        sent = [self.in_background(lambda name=name: self.gate_put(f"task-one out/part/{name}", str(name).encode())) for name in range(16)]
        self.assertEqual([result().err for result in sent], [""] * 16)
        self.assertEqual(sorted(int(path.name) for path in (folder / "out" / "part").iterdir()), list(range(16)))
        self.assertEqual(self.leftovers(), [])

    def test_files_on_their_way_count_in_full(self):
        self.claimed("task-one")
        first = Slow(b"x" * 12)
        with mock.patch.object(gate, "MAX_TASK", 20), mock.patch.object(gate, "MAX_FILES", 2):
            result = self.in_background(lambda: self.gate("put task-one out/a 12", first))
            self.assertTrue(first.started.wait(10))
            self.assertRefused(self.gate_put("task-one out/b", b"y" * 9), "over 8 bytes (2 GiB a task)")
            self.assertEqual(self.gate_put("task-one out/b", b"y" * 8).code, 0)
            self.assertRefused(self.gate_put("task-one out/c", b""), "2 output files")
            first.go.set()
            self.assertEqual(result().code, 0)
        self.assertEqual(self.leftovers(), [])

    def test_a_file_that_is_sent_again_takes_the_place_of_the_one_that_hangs(self):
        """Muse's computer went away in the middle of a file, and this computer has not heard of it yet."""
        folder = self.claimed("task-one")
        hanging = Parts(b"x" * 4, b"x" * 4, b"x" * 4)
        with mock.patch.object(gate, "MAX_TASK", 20):
            result = self.in_background(lambda: self.gate("put task-one out/a 12", hanging))
            self.assertTrue(hanging.waiting.wait(10))
            (first,) = (folder / ".tmp").iterdir()
            with open(first, "rb") as still_open:
                self.assertEqual(self.gate_put("task-one out/a", b"y" * 12).code, 0)
                self.assertEqual(os.fstat(still_open.fileno()).st_size, 0, "its disk space is free, though the call goes on")
            hanging.go.set()
            self.assertRefused(result(), "a later call sends this file")
            self.assertEqual(hanging.reads, 2, "it stops at the next part, and does not read to the end")
        self.assertEqual((folder / "out" / "a").read_bytes(), b"y" * 12)
        self.assertEqual(self.leftovers(), [])

    def test_the_last_call_for_a_file_wins_even_at_the_last_moment(self):
        folder = self.claimed("task-one")
        slow = Slow(b"x" * 12)
        result = self.in_background(lambda: self.gate("put task-one out/a 12", slow))
        self.assertTrue(slow.started.wait(10))
        with runs.locked(self.root):
            slow.go.set()                               # the whole file is there, and waits for the lock to be moved
            time.sleep(0.2)
            (first,) = (folder / ".tmp").iterdir()
            first.unlink()                              # what a later call for the same file does
        self.assertRefused(result(), "a later call sends this file")
        self.assertFalse((folder / "out" / "a").exists())

    def test_a_second_call_that_is_refused_leaves_the_first_one_alone(self):
        folder = self.claimed("task-one")
        first = Slow(b"x" * 12)
        with mock.patch.object(gate, "MAX_FILE", 15):
            result = self.in_background(lambda: self.gate("put task-one out/a 12", first))
            self.assertTrue(first.started.wait(10))
            self.assertRefused(self.gate_put("task-one out/a", b"y" * 16), "over 15 bytes")
            first.go.set()
            self.assertEqual(result().code, 0)
        self.assertEqual((folder / "out" / "a").read_bytes(), b"x" * 12)

    def test_a_file_and_its_new_version_on_the_way_count_once(self):
        self.claimed("task-one")
        self.assertEqual(self.gate_put("task-one out/a", b"x" * 14).code, 0)
        newer = Slow(b"y" * 15)
        with mock.patch.object(gate, "MAX_TASK", 20), mock.patch.object(gate, "MAX_FILES", 2):
            result = self.in_background(lambda: self.gate("put task-one out/a 15", newer))
            self.assertTrue(newer.started.wait(10))
            self.assertRefused(self.gate_put("task-one out/b", b"z" * 6), "over 5 bytes (2 GiB a task)")
            self.assertEqual(self.gate_put("task-one out/b", b"z" * 5).code, 0)
            newer.go.set()
            self.assertEqual(result().code, 0)

    def test_a_late_agent_and_a_new_wake_at_the_same_moment(self):
        """The agent of wake 1 asks just as the hook is told to wake another one: only the new one gets the task."""
        folder = self.claimed("task-one", wakes=1, started=False)
        late = self.while_locked(lambda: self.gate("claim task-one 1"), lambda: runs.note(folder, "woken"))
        self.assertRefused(late, "another agent was woken")
        self.assertEqual(self.gate("claim task-one 2").code, 0)
        self.assertEqual(runs.Runs(folder).count, 1)

    def test_a_task_that_ends_while_its_result_or_a_file_comes(self):
        for words in ("finish task-one done 6", "put task-one out/late.txt 6"):
            with self.subTest(words=words):
                self.claimed("task-one")
                late = self.while_locked(lambda: self.gate(words, b"late!!"),
                                         lambda: runs.end(self.root, "claimed", "task-one", "failed", "its time was over"))
                self.assertRefused(late, "you do not have this task")
                ended = self.root / "failed" / "task-one"
                self.assertEqual((ended / "status").read_text(), "failed\n")
                self.assertIn("its time was over", (ended / "result.md").read_text())
                self.assertFalse((ended / "out" / "late.txt").exists())
                self.assertFalse((self.root / "done" / "task-one").exists())
                shutil.rmtree(ended)

    def test_a_task_that_ends_while_a_file_is_still_coming(self):
        self.claimed("task-one")
        slow = Slow(b"late!!")
        result = self.in_background(lambda: self.gate("put task-one out/late.txt 6", slow))
        self.assertTrue(slow.started.wait(10))
        runs.end(self.root, "claimed", "task-one", "failed", "its time was over")
        slow.go.set()
        self.assertRefused(result(), "you do not have this task")
        self.assertFalse((self.root / "failed" / "task-one" / "out").exists())


class TouchTests(GateCase):
    def test_marks_the_task_touched_and_says_whether_it_was_cancelled(self):
        folder = self.claimed("task-one")
        old = time.time() - 600
        os.utime(folder / "task.md", (old, old))
        run = self.gate("touch task-one")
        self.assertEqual((run.code, run.lines), (0, ["cancel=no"]))
        self.assertLess(time.time() - os.stat(folder / "task.md").st_mtime, 5)
        (folder / "cancel").write_text("")
        self.assertEqual(self.gate("touch task-one").lines, ["cancel=yes"])

    def test_the_cancel_marker_does_not_reset_the_age(self):
        folder = self.claimed("task-one")
        old = time.time() - 600
        os.utime(folder / "task.md", (old, old))
        (folder / "cancel").write_text("")
        self.assertGreaterEqual(time.time() - paths.last_touch(folder), 599)

    def test_refuses_what_is_not_claimed_and_extra_arguments(self):
        self.put_task("muse-2", "task-two")
        self.assertRefused(self.gate("touch task-two"), "you do not have this task")
        self.assertRefused(self.gate("touch"), "one task id")
        self.assertRefused(self.gate("touch task-one extra"), "one task id")


class FinishTests(GateCase):
    def test_each_agent_status_goes_to_its_folder(self):
        for status, place in (("done", "done"), ("blocked", "done"), ("cancelled", "done"), ("failed", "failed")):
            with self.subTest(status=status):
                task_id = f"task-{status}"
                folder = self.claimed(task_id, inputs={"in.txt": b"i"})
                (folder / "out").mkdir()
                (folder / "out" / "o.txt").write_bytes(b"o")
                (folder / "cancel").write_text("")
                (folder / ".tmp").mkdir()
                (folder / ".tmp" / "leftover.tmp").write_text("x")
                run = self.gate_finish(f"{task_id} {status}", b"The result.\n")
                self.assertEqual((run.code, run.lines), (0, [f"finished={task_id} status={status}"]), run.err)
                moved = self.root / place / task_id
                self.assertFalse(folder.exists())
                self.assertEqual((moved / "result.md").read_bytes(), b"The result.\n")
                self.assertEqual((moved / "status").read_text(), status + "\n")
                self.assertEqual((moved / "out" / "o.txt").read_bytes(), b"o")
                self.assertEqual((moved / "in" / "in.txt").read_bytes(), b"i")
                self.assertFalse((moved / "cancel").exists(), "the cancel marker goes")
                self.assertFalse((moved / ".tmp").exists(), "so does the scratch folder")
        self.assertEqual(self.leftovers(), [])

    def test_gate_only_statuses_are_refused(self):
        folder = self.claimed("task-one")
        for status in ("expired", "invalid"):
            with self.subTest(status=status):
                self.assertRefused(self.gate_finish(f"task-one {status}", b"x"), "status is one of")
        self.assertTrue(folder.is_dir())

    def test_the_result_is_kept_byte_for_byte(self):
        self.claimed("task-one")
        body = "Résumé: ✓\r\nline\x00two".encode("utf-8")
        self.gate_finish("task-one done", body)
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_bytes(), body)

    def test_a_result_over_1_mib_is_refused_and_the_task_stays_claimed(self):
        folder = self.claimed("task-one")
        with mock.patch.object(gate, "MAX_RESULT", 10):
            self.assertRefused(self.gate_finish("task-one done", b"x" * 11), "over 10 bytes")
            self.assertEqual(self.gate_finish("task-one done", b"x" * 10).code, 0)
        self.assertFalse(folder.exists())

    def test_a_refused_finish_changes_nothing(self):
        folder = self.claimed("task-one")
        before = self.tree(folder)
        self.assertRefused(self.gate_finish("task-one great", b"x"), "status is one of")
        self.assertRefused(self.gate_finish("task-one DONE", b"x"), "status is one of")
        for words in ("finish task-one", "finish task-one done", "finish task-one done 1 extra"):
            self.assertRefused(self.gate(words, b"x"), "a task id, a status, and the result's size in bytes")
        self.assertRefused(self.gate("finish task-one done one", b"x"), "the size in bytes")
        self.assertRefused(self.gate_finish("task-none done", b"x"), "you do not have this task")
        self.assertEqual(self.tree(folder), before)

    def test_a_result_that_comes_short_does_not_end_the_task(self):
        """Muse may cut the agent off in the middle of its last command: then the task gets another run, not half a result."""
        folder = self.claimed("task-one")
        before = self.tree(folder)
        for came in (b"", b"The res", b"The result. And more"):
            with self.subTest(came=came):
                run = self.gate("finish task-one done 12", came)
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertTrue(run.err.startswith("error: "), run.err)
                self.assertEqual(self.tree(folder), before)
        self.assertEqual(self.gate("finish task-one done 12", b"The result.\n").code, 0)

    def test_an_unclaimed_task_cannot_be_finished(self):
        self.put_task("muse-2", "task-late")
        for status in gate.AGENT_STATUSES:
            with self.subTest(status=status):
                self.assertRefused(self.gate_finish(f"task-late {status}", b"x"), "you do not have this task")
        self.assertTrue((self.root / "inbox" / "task-late").is_dir())

    def test_an_id_already_in_done_or_failed_is_refused_not_overwritten(self):
        self.claimed("task-one")
        (self.root / "done" / "task-one").mkdir()
        (self.root / "done" / "task-one" / "result.md").write_text("old")
        self.assertRefused(self.gate_finish("task-one done", b"new"), "already in done/")
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_text(), "old")
        self.assertTrue((self.root / "claimed" / "task-one").is_dir())

    def test_a_retry_after_a_lost_answer_is_told_it_is_done(self):
        self.claimed("task-one")
        self.assertEqual(self.gate_finish("task-one done", b"result").lines, ["finished=task-one status=done"])
        again = self.gate_finish("task-one done", b"")
        self.assertEqual((again.code, again.lines), (0, ["finished=task-one status=done already=yes"]))
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_bytes(), b"result", "the first result stays")
        self.assertRefused(self.gate_finish("task-one failed", b""), "you do not have this task")

    def test_a_cancelled_task_can_still_finish_as_done(self):
        folder = self.claimed("task-one")
        (folder / "cancel").write_text("")
        self.assertEqual(self.gate_finish("task-one done", b"too late to cancel").code, 0)


class CommandTests(GateCase):
    def test_refuses_a_missing_or_empty_command(self):
        self.assertRefused(self.gate(None), "no command")
        for text in ("", "   ", "\n", "\t"):
            with self.subTest(command=text):
                self.assertRefused(self.gate(text), "no command")

    def test_refuses_unknown_verbs_and_old_verbs_and_a_shell_in_disguise(self):
        for text in ("poll", "poll 5", "status", "rm -rf /", "ls", "cat /etc/passwd", "bash", "sh -c id", "WATCH",
                     "Watch", "scp -t x", "sftp", "env", "watch;id", "./watch", "/usr/bin/watch", "claim;touch pwned", "exit"):
            with self.subTest(command=text):
                self.assertRefused(self.gate(text), "unknown verb")
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_verb_from_the_programs_own_arguments(self):
        self.claimed("task-one", inputs={"a b.txt": b"hello"})
        run = self.gate(None, words=["get", "task-one", "in/a b.txt"])
        self.assertEqual((run.code, run.out), (0, b"hello"))
        run = self.gate(None, words=["touch", "task-one"])
        self.assertEqual((run.code, run.lines), (0, ["cancel=no"]))
        self.assertRefused(self.gate(None, words=["poll"]), "unknown verb")

    def test_refuses_a_command_that_does_not_split_or_is_not_text(self):
        self.assertRefused(self.gate("get 'unclosed"), "does not split")
        self.assertRefused(self.gate(b"watch \xff"), "not UTF-8")
        self.assertRefused(self.gate("watch " + "1" * 5000), "over 4096 bytes")

    def test_a_refusal_goes_to_stderr_with_nothing_on_stdout(self):
        run = self.gate("nonsense")
        self.assertEqual((run.code, run.out), (2, b""))
        self.assertEqual(run.err, "refused: unknown verb: nonsense\n")

    def test_the_verb_must_have_its_exact_arguments(self):
        for text in ("watch 1", "claim", "claim a", "claim a 1 2", "get", "get a", "put", "put a b", "touch", "finish", "finish a",
                     "finish a done"):
            with self.subTest(command=text):
                self.assertEqual(self.gate(text).code, 2)

    def test_only_a_gate_worker_listed_in_the_settings_is_served(self):
        self.settings("muse-2", mail_entry("muse-mail"))
        self.assertRefused(self.watch(worker="muse-mail"), "not a gate worker")
        self.assertRefused(self.watch(worker="muse-9"), "not a gate worker")
        self.assertRefused(self.watch(worker="../muse-2"), "one worker's name")
        self.assertRefused(self.watch(worker="Muse-2"), "one worker's name")
        self.assertRefused(self.watch(worker="muse-2\n"), "one worker's name")

    def test_a_disabled_worker_is_still_served(self):
        self.settings({"name": "muse-2", "enabled": False})
        self.assertEqual(self.watch().code, 0)

    def test_a_missing_or_broken_settings_file_is_refused_without_details(self):
        config.settings_path().write_text("{not json")
        run = self.watch()
        self.assertRefused(run, "settings cannot be used")
        self.assertIn("settings:", "\n".join(self.gate_log()), "the owner finds the reason in the log")
        config.settings_path().unlink()
        self.assertRefused(self.watch(), "settings cannot be used")

    def test_an_error_of_this_computer_exits_1_and_a_bug_leaves_no_traceback(self):
        def broken(self_, args):
            raise OSError(5, "Input/output error")

        with mock.patch.dict(gate.VERBS, {"watch": broken}):
            run = self.watch()
        self.assertEqual((run.code, run.err), (1, "error: Input/output error\n"))

        def buggy(self_, args):
            raise KeyError("secret path /somewhere")

        with mock.patch.dict(gate.VERBS, {"watch": buggy}):
            run = self.watch()
        self.assertEqual((run.code, run.err), (1, "error: internal error\n"))
        self.assertNotIn("somewhere", "".join(self.gate_log()[-1:]) + run.err)

    def test_a_client_that_went_away_is_not_an_error_with_a_traceback(self):
        class Gone(io.BytesIO):
            def write(self, data):
                raise BrokenPipeError(32, "Broken pipe")

        self.claimed("task-one", inputs={"a": b"x"}, wakes=1, started=False)
        run = self.gate("claim task-one 1", stdout=Gone())
        self.assertEqual(run.code, 1)
        self.assertNotIn("Traceback", run.err)

    def test_main_needs_at_least_a_worker_name(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(gate.main([]), 2)
        self.assertIn("refused:", err.getvalue())


class LogTests(GateCase):
    def test_one_line_per_call_with_the_verb_the_id_the_path_the_bytes_and_the_exit_code(self):
        self.put_task("muse-2", "task-one", inputs={"in.txt": b"12345"})
        self.watch()
        self.gate("claim task-one 1")
        self.gate("get task-one in/in.txt")
        self.gate_put("task-one out/r.txt", b"abc")
        self.gate("touch task-one")
        self.gate("get task-one ../x")
        self.gate_finish("task-one done", b"done!")
        self.gate("frobnicate")
        lines = self.gate_log()
        self.assertEqual(len(lines), 8)
        words = [line.split(" ", 1)[1] for line in lines]
        self.assertEqual(words[0], "verb=watch id=task-one relpath=- bytes=- exit=0")
        self.assertEqual(words[1], "verb=claim id=task-one relpath=- bytes=- exit=0")
        self.assertEqual(words[2], "verb=get id=task-one relpath=in/in.txt bytes=5 exit=0")
        self.assertEqual(words[3], "verb=put id=task-one relpath=out/r.txt bytes=3 exit=0")
        self.assertEqual(words[4], "verb=touch id=task-one relpath=- bytes=- exit=0")
        self.assertTrue(words[5].startswith('verb=get id=task-one relpath=../x bytes=- exit=2 note="'), words[5])
        self.assertEqual(words[6], "verb=finish id=task-one relpath=- bytes=5 exit=0")
        self.assertTrue(words[7].startswith("verb=frobnicate id=- relpath=- bytes=- exit=2"))
        for line in lines:
            self.assertTrue(config.parse_iso(line.split(" ", 1)[0]), line)

    def test_never_a_file_s_contents(self):
        self.put_task("muse-2", "task-one", text="---\nid: task-one\n---\n" + CANARY.decode(), inputs={"c": CANARY})
        self.watch(stdin=CANARY)
        self.gate("claim task-one 1")
        self.gate("get task-one in/c")
        self.gate_put("task-one out/o", CANARY)
        self.gate_finish("task-one done", CANARY)
        self.assertEqual(len(self.gate_log()), 5)
        self.assertNotIn(CANARY.decode(), "\n".join(self.gate_log()), "contents are never logged")

    def test_a_name_with_a_newline_cannot_make_a_second_line(self):
        self.claimed("task-one")
        self.gate(self.cmd("get", "task-one", "in/a\nforged: line"))
        self.gate("get task-one 'x y'")
        lines = self.gate_log()
        self.assertEqual(len(lines), 2)
        self.assertIn("?", lines[0])

    def test_the_log_is_private(self):
        self.watch()
        folder = config.gate_log_dir()
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(folder / "muse-2.log").st_mode), 0o600)

    def test_a_log_over_1_mib_is_rotated_once(self):
        folder = config.gate_log_dir()
        folder.mkdir(parents=True)
        (folder / "muse-2.log").write_bytes(b"old line\n" * (gate.LOG_MAX // 9 + 10))
        self.watch()
        self.assertEqual(len(self.gate_log()), 1)
        self.assertTrue((folder / "muse-2.log.1").is_file())

    def test_a_log_that_cannot_be_written_changes_nothing_for_the_call(self):
        (self.home / ".local").mkdir()
        (self.home / ".local" / "state").write_text("a file where the log folder would be")
        run = self.watch()
        self.assertEqual((run.code, run.lines), (0, ["silent: no task is waiting"]))

    def test_a_symlinked_log_is_not_followed(self):
        folder = config.gate_log_dir()
        folder.mkdir(parents=True)
        victim = self.home / "victim.txt"
        victim.write_text("keep")
        os.symlink(victim, folder / "muse-2.log")
        self.assertEqual(self.watch().code, 0)
        self.assertEqual(victim.read_text(), "keep")


@unittest.skipUnless(os.path.exists("/usr/bin/python3"), "the gate's shebang is /usr/bin/python3")
class ProcessTests(GateCase):
    """The program itself, as sshd starts it: with $SSH_ORIGINAL_COMMAND or with the verb in its own arguments."""

    def run_gate(self, command=None, stdin=b"", name="muse-2", argv_extra=()):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        if command is not None:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([str(SKILL / "bin" / "muse-gate"), name, *argv_extra],
                              input=stdin, capture_output=True, env=env, timeout=60)

    def test_a_watch_answers_with_the_system_python(self):
        (self.root / "STOP").write_text("")
        done = self.run_gate("watch")
        self.assertEqual((done.returncode, done.stdout, done.stderr),
                         (0, b"silent: the owner stopped this worker\n", b""))

    def test_a_whole_task_through_the_program_via_env_and_via_argv(self):
        self.put_task("muse-2", "task-one", inputs={"in.txt": b"hello"})
        done = self.run_gate("watch")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(done.stdout.startswith(b"wake: "))
        self.assertEqual(self.run_gate("claim task-one 1").returncode, 0)
        self.assertEqual(self.run_gate("get task-one in/in.txt").stdout, b"hello")
        # Verb from argv (a key that opens a shell).
        put_done = self.run_gate(stdin=b"out", argv_extra=("put", "task-one", "out/o.txt", "3"))
        self.assertEqual(put_done.returncode, 0, put_done.stderr)
        self.assertIn(b"cancel=no", put_done.stdout)
        fin_done = self.run_gate(stdin=b"ok", argv_extra=("finish", "task-one", "done", "2"))
        self.assertEqual(fin_done.stdout, b"finished=task-one status=done\n")
        self.assertEqual((self.root / "done" / "task-one" / "out" / "o.txt").read_bytes(), b"out")

    def test_no_command_in_the_environment_is_a_refusal_not_a_shell(self):
        done = self.run_gate(command=None)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", b"refused: no command was sent\n"))

    def test_no_worker_argument_or_unknown_verb_is_a_refusal(self):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "watch"}
        for argv in ([], ["muse-2", "extra"]):
            done = subprocess.run([str(SKILL / "bin" / "muse-gate")] + argv, capture_output=True, env=env, timeout=60)
            self.assertEqual((done.returncode, done.stdout), (2, b""))
            self.assertTrue(done.stderr.startswith(b"refused:"))

    def test_it_runs_on_the_python_that_runs_the_tests_too(self):
        (self.root / "STOP").write_text("")
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "watch"}
        done = subprocess.run([sys.executable, str(SKILL / "bin" / "muse-gate"), "muse-2"],
                              input=b"", capture_output=True, env=env, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, b"silent: the owner stopped this worker\n"))


if __name__ == "__main__":
    unittest.main()
