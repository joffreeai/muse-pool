"""muse-gate's tests: every verb, every refusal, and what a failed call leaves behind (nothing).

    python3 -m unittest discover -s tests -v

The gate runs in this process (`gate.run`), on a pool in a temporary HOME. The last class runs `bin/muse-gate` itself.
"""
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
from datetime import timedelta
from unittest import mock

from support import SKILL, PoolTestCase, config, gate, paths

CANARY = b"canary-c0ffee-never-logged"          # put in every payload: it must never reach the log


class GateCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.root = self.worker("muse-2").root

    def claimed(self, task_id="task-one", inputs=None, **more):
        """A task the worker has claimed already."""
        return self.put_task("muse-2", task_id, inputs=inputs, where="claimed", **more)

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


class PollTests(GateCase):
    def test_writes_the_heartbeat_and_says_ok(self):
        run = self.gate("poll")
        self.assertEqual((run.code, run.lines), (0, ["state=ok"]))
        stamp, state = (self.root / ".alive").read_text().split()
        self.assertEqual(state, "ok")
        age = (config.now_utc() - config.parse_iso(stamp)).total_seconds()
        self.assertTrue(0 <= age < 5, age)
        self.assertEqual(self.leftovers(), [])

    def test_a_stop_file_stops_it_and_it_does_not_wait_or_name_tasks(self):
        (self.root / "STOP").write_text("")
        self.put_task("muse-2")
        started = time.monotonic()
        run = self.gate("poll 30")
        self.assertEqual((run.code, run.lines), (0, ["state=stopped"]))
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue((self.root / ".alive").read_text().endswith(" stopped\n"))

    def test_names_waiting_tasks_oldest_first(self):
        for name, age in (("task-b", 20), ("task-c", 30), ("task-a", 10)):
            folder = self.put_task("muse-2", name)
            moment = time.time() - age
            os.utime(folder / "task.md", (moment, moment))
        self.assertEqual(self.gate("poll").lines, ["state=ok", "task=task-c", "task=task-b", "task=task-a"])

    def test_names_claimed_tasks_with_the_seconds_since_their_last_touch(self):
        folder = self.claimed("task-one")
        moment = time.time() - 100
        os.utime(folder / "task.md", (moment, moment))
        lines = self.gate("poll").lines
        self.assertEqual(lines[0], "state=ok")
        name, age = lines[1].split(" age=")
        self.assertEqual(name, "claimed=task-one")
        self.assertTrue(99 <= int(age) <= 105, age)

    def test_ignores_what_is_not_a_task_folder(self):
        inbox = self.root / "inbox"
        (inbox / "README").write_text("x")
        (inbox / ".DS_Store").write_text("x")
        (inbox / "task-file").write_text("a file named like an id")
        (inbox / "Bad_Id").mkdir()
        self.assertEqual(self.gate("poll").lines, ["state=ok"])

    def test_waits_the_seconds_it_is_given_when_nothing_comes(self):
        started = time.monotonic()
        run = self.gate("poll 1")
        elapsed = time.monotonic() - started
        self.assertEqual((run.code, run.lines), (0, ["state=ok"]))
        self.assertTrue(0.9 <= elapsed < 4, elapsed)

    def test_answers_the_moment_a_task_arrives(self):
        folder = self.put_task("muse-2", "task-late", where="tmp")

        def deliver():
            time.sleep(0.4)
            os.rename(folder, self.root / "inbox" / "task-late")

        threading.Thread(target=deliver).start()
        started = time.monotonic()
        run = self.gate("poll 20")
        self.assertEqual(run.lines, ["state=ok", "task=task-late"])
        self.assertLess(time.monotonic() - started, 5)

    def test_the_default_is_no_wait_and_the_limit_is_55(self):
        started = time.monotonic()
        self.assertEqual(self.gate("poll").code, 0)
        self.assertEqual(self.gate("poll 0").code, 0)
        self.assertLess(time.monotonic() - started, 2)
        for words in (["56"], ["99"], ["-1"], ["x"], ["1.5"], ["055"], [""], ["1", "2"], ["5s"], ["1\n"]):
            with self.subTest(arguments=words):
                self.assertRefused(self.gate(self.cmd("poll", *words)))

    def test_refuses_when_the_queue_is_not_set_up_without_naming_a_folder(self):
        shutil.rmtree(self.root / "claimed")
        self.assertRefused(self.gate("poll"), "not set up")

    def test_a_symlink_in_place_of_a_queue_folder_is_refused(self):
        shutil.rmtree(self.root / "inbox")
        os.symlink(self.home, self.root / "inbox")
        self.assertRefused(self.gate("poll"), "not set up")


class ClaimTests(GateCase):
    def test_moves_the_task_and_prints_it_then_the_manifest(self):
        data = {"b.txt": b"bb", "sub/a.bin": b"\x00\x01\x02" * 100}
        self.put_task("muse-2", "task-one", text="line one\nline two\n", inputs=data)
        run = self.gate("claim task-one")
        self.assertEqual(run.code, 0, run.err)
        lines = run.lines
        self.assertEqual(lines[:4], ["claimed=task-one", "task_lines=2", "line one", "line two"])
        self.assertEqual(lines[4], "files=2")
        expected = sorted(f"{name}\t{len(body)}\t{hashlib.sha256(body).hexdigest()}" for name, body in data.items())
        self.assertEqual(lines[5:], expected)
        self.assertFalse((self.root / "inbox" / "task-one").exists())
        self.assertTrue((self.root / "claimed" / "task-one" / "task.md").is_file())

    def test_a_task_with_no_inputs_has_an_empty_manifest(self):
        self.put_task("muse-2", "task-one", text="only text\n")
        self.assertEqual(self.gate("claim task-one").lines, ["claimed=task-one", "task_lines=1", "only text", "files=0"])

    def test_the_task_text_is_exact_even_without_a_final_newline(self):
        self.put_task("muse-2", "task-one", text="no newline at the end")
        self.assertEqual(self.gate("claim task-one").lines[:3], ["claimed=task-one", "task_lines=1", "no newline at the end"])

    def test_the_claim_is_the_first_touch(self):
        folder = self.put_task("muse-2", "task-one")
        old = time.time() - 3600
        os.utime(folder / "task.md", (old, old))
        self.gate("claim task-one")
        self.assertLess(time.time() - os.stat(self.root / "claimed" / "task-one" / "task.md").st_mtime, 5)

    def test_claiming_a_claimed_task_shows_it_again(self):
        self.put_task("muse-2", "task-one", text="hello\n")
        first = self.gate("claim task-one")
        again = self.gate("claim task-one")
        self.assertEqual(again.code, 0)
        self.assertEqual(again.lines[0], "claimed=task-one again=yes")
        self.assertEqual(again.lines[1:], first.lines[1:])

    def test_two_claims_at_once_never_both_have_it(self):
        self.put_task("muse-2", "task-one", inputs={"a": b"1"})
        results, barrier = [], threading.Barrier(8)

        def claim():
            barrier.wait()
            results.append(self.gate("claim task-one"))

        threads = [threading.Thread(target=claim) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([run.code for run in results], [0] * 8, [run.err for run in results])
        firsts = [run for run in results if run.lines[0] == "claimed=task-one"]
        self.assertEqual(len(firsts), 1, "exactly one call moved the task")
        self.assertEqual(sorted(path.name for path in (self.root / "claimed").iterdir()), ["task-one"])
        self.assertEqual(list((self.root / "inbox").iterdir()), [])

    def test_a_missing_task_and_a_bad_id_are_refused(self):
        self.assertRefused(self.gate("claim task-none"), "no such task")
        for bad in ("Task-One", "../task-one", "ab", "a" * 65, "-abc", "task one", "task-one\n", "task_one", "tâsk-one"):
            with self.subTest(task_id=bad):
                self.assertRefused(self.gate(self.cmd("claim", bad)), "not a task id")
        self.assertRefused(self.gate("claim"), "one task id")
        self.assertRefused(self.gate("claim task-one task-two"), "one task id")

    def test_the_longest_and_shortest_ids_are_accepted(self):
        for task_id in ("abc", "0" * 64, "a-b"):
            self.put_task("muse-2", task_id)
            self.assertEqual(self.gate(f"claim {task_id}").code, 0, task_id)

    def test_an_input_symlink_is_refused_after_the_claim_and_says_to_finish_it_as_invalid(self):
        folder = self.put_task("muse-2", "task-one")
        os.symlink(self.home, folder / "in" / "link")
        run = self.gate("claim task-one")
        self.assertEqual(run.code, 2)
        self.assertEqual(run.lines, ["claimed=task-one"])
        self.assertIn("finish it as invalid", run.err)
        self.assertTrue((self.root / "claimed" / "task-one").is_dir(), "the task is claimed, so the worker can finish it")

    def test_a_task_without_task_md_is_claimed_and_must_be_finished_as_invalid(self):
        folder = self.put_task("muse-2", "task-one")
        (folder / "task.md").unlink()
        run = self.gate("claim task-one")
        self.assertEqual((run.code, run.lines), (2, ["claimed=task-one"]))
        self.assertIn("finish it as invalid", run.err)
        self.assertEqual(self.gate("finish task-one invalid", b"no task.md").code, 0)
        self.assertTrue((self.root / "failed" / "task-one" / "result.md").is_file())

    def test_a_task_md_over_1_mib_is_refused_after_the_claim(self):
        self.put_task("muse-2", "task-one", text="x" * (config.MAX_TEXT + 1))
        run = self.gate("claim task-one")
        self.assertEqual(run.code, 2)
        self.assertIn("over 1 MiB", run.err)

    def test_a_task_in_the_inbox_that_is_a_symlink_is_refused(self):
        os.symlink(self.home, self.root / "inbox" / "task-one")
        self.assertRefused(self.gate("claim task-one"))
        self.assertFalse((self.root / "claimed" / "task-one").exists())


class GetTests(GateCase):
    def setUp(self):
        super().setUp()
        self.big = os.urandom(1024) * 2600           # 2.5 MiB, with bytes of every value, crossing two chunk edges
        self.claimed("task-one", inputs={"top.txt": b"top\n", "sub/deep/x.bin": self.big, "empty": b"",
                                         "a;b $(touch pwned) `id` *.txt": b"literal\n"})

    def test_streams_the_exact_bytes(self):
        run = self.gate("get task-one sub/deep/x.bin")
        self.assertEqual((run.code, run.out), (0, self.big))
        self.assertEqual(self.gate("get task-one empty").out, b"")
        self.assertIn("bytes=" + str(len(self.big)), self.gate_log()[-2])

    def test_does_not_run_or_expand_what_the_worker_sent(self):
        run = self.gate(self.cmd("get", "task-one", "a;b $(touch pwned) `id` *.txt"))
        self.assertEqual((run.code, run.out), (0, b"literal\n"))
        self.assertEqual(self.gate("get task-one *.txt").code, 2, "a glob is a name, not a pattern")
        self.assertEqual(self.gate("get task-one top.txt; touch pwned").code, 2, "a second command is extra arguments")
        self.assertEqual(self.gate("get task-one top.txt | cat").code, 2)
        self.assertEqual(self.gate("get task-one $HOME").code, 2)
        self.assertEqual(self.gate("$(touch pwned)").code, 2)
        self.assertEqual(self.gate("poll;touch pwned").code, 2)
        self.assertEqual(self.gate("`touch pwned`").code, 2)
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_refuses_paths_that_climb_or_are_odd(self):
        cases = ["../task-one/task.md", "sub/../top.txt", "./top.txt", "sub//deep/x.bin", "/etc/passwd", "sub/", ".", "..",
                 "a/" * 8 + "b", "x" * 256, "tab\there", "new\nline", "nul\x00byte"]
        for relpath in cases:
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate(self.cmd("get", "task-one", relpath)))
        self.assertRefused(self.gate(b"get task-one \xff\xfe"), "not UTF-8")

    def test_eight_levels_and_255_bytes_are_allowed(self):
        deep = "/".join(["d"] * 7 + ["f.txt"])
        long_name = "n" * 255
        self.claimed("task-two", inputs={deep: b"deep", long_name: b"long"})
        self.assertEqual(self.gate(f"get task-two {deep}").out, b"deep")
        self.assertEqual(self.gate(f"get task-two {long_name}").out, b"long")

    def test_refuses_what_is_not_a_regular_file_inside_the_task(self):
        inputs = self.root / "claimed" / "task-one" / "in"
        os.symlink(inputs / "top.txt", inputs / "link.txt")
        os.symlink(inputs / "sub", inputs / "linkdir")
        os.mkfifo(inputs / "pipe")
        for relpath, word in (("link.txt", "symlink"), ("linkdir/deep/x.bin", "symlink"), ("sub", "not a regular file"),
                              ("pipe", "not a regular file"), ("missing", "no such")):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate("get task-one " + relpath), word)

    def test_refuses_when_in_itself_is_a_symlink(self):
        task = self.root / "claimed" / "task-one"
        shutil.move(task / "in", self.home / "elsewhere")
        os.symlink(self.home / "elsewhere", task / "in")
        self.assertRefused(self.gate("get task-one top.txt"), "symlink")

    def test_refuses_an_unclaimed_or_unknown_task_and_wrong_argument_counts(self):
        self.put_task("muse-2", "task-two", inputs={"a": b"1"})
        self.assertRefused(self.gate("get task-two a"), "no such claimed task")
        self.assertRefused(self.gate("get task-none a"), "no such claimed task")
        self.assertRefused(self.gate("get task-one"), "a task id and a path")
        self.assertRefused(self.gate("get task-one top.txt extra"), "a task id and a path")
        self.assertRefused(self.gate("get BAD top.txt"), "not a task id")


class Dropping:
    """A stdin that gives one chunk and then loses the connection."""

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

    def test_writes_the_file_whole_and_says_what_it_wrote(self):
        run = self.gate("put task-one result.mp4", CANARY * 3)
        digest = hashlib.sha256(CANARY * 3).hexdigest()
        self.assertEqual((run.code, run.lines), (0, [f"put=result.mp4 bytes={len(CANARY) * 3} sha256={digest}"]))
        self.assertEqual((self.out / "result.mp4").read_bytes(), CANARY * 3)
        self.assertEqual(stat.S_IMODE(os.stat(self.out / "result.mp4").st_mode), 0o600)
        self.assertEqual(self.leftovers(), [])

    def test_makes_the_folders_it_needs_and_takes_an_empty_file(self):
        run = self.gate("put task-one a/b/c/empty.txt", b"")
        self.assertEqual(run.lines, [f"put=a/b/c/empty.txt bytes=0 sha256={hashlib.sha256(b'').hexdigest()}"])
        self.assertTrue((self.out / "a" / "b" / "c" / "empty.txt").is_file())
        self.assertEqual(stat.S_IMODE(os.stat(self.out / "a").st_mode), 0o700)

    def test_replaces_a_file_it_wrote_before(self):
        self.gate("put task-one f.txt", b"first")
        self.gate("put task-one f.txt", b"second")
        self.assertEqual((self.out / "f.txt").read_bytes(), b"second")

    def test_a_large_file_comes_through_whole(self):
        body = os.urandom(5000) * 700                    # 3.3 MiB
        run = self.gate("put task-one big.bin", body)
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual((self.out / "big.bin").read_bytes(), body)
        self.assertIn(hashlib.sha256(body).hexdigest(), run.text)

    def test_a_file_over_the_limit_is_refused_and_leaves_nothing(self):
        with mock.patch.object(gate, "MAX_FILE", 10):
            self.assertEqual(self.gate("put task-one ok.txt", b"0123456789").code, 0)
            run = self.gate("put task-one big.txt", b"01234567890")
            self.assertRefused(run, "over 10 bytes")
            self.assertEqual(self.gate("put task-one ok.txt", b"0123456789ABC").code, 2)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["ok.txt"])
        self.assertEqual((self.out / "ok.txt").read_bytes(), b"0123456789", "a refused replacement keeps the old file")
        self.assertEqual(self.leftovers(), [])

    def test_the_task_limit_counts_every_file_and_forgets_the_one_it_replaces(self):
        with mock.patch.object(gate, "MAX_TASK", 20):
            self.assertEqual(self.gate("put task-one a", b"x" * 12).code, 0)
            self.assertRefused(self.gate("put task-one b", b"y" * 9), "2 GiB a task")
            self.assertEqual(self.gate("put task-one b", b"y" * 8).code, 0)
            self.assertEqual(self.gate("put task-one a", b"z" * 12).code, 0, "replacing a file frees its size")
            self.assertRefused(self.gate("put task-one a", b"z" * 13))
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["a", "b"])
        self.assertEqual((self.out / "a").read_bytes(), b"z" * 12)

    def test_the_number_of_files_is_limited_but_a_replacement_is_not_a_new_file(self):
        with mock.patch.object(gate, "MAX_FILES", 3):
            for name in ("a", "b/c", "d"):
                self.assertEqual(self.gate(f"put task-one {name}", b"x").code, 0)
            self.assertRefused(self.gate("put task-one e", b"x"), "3 output files")
            self.assertRefused(self.gate("put task-one b/f", b"x"), "3 output files")
            self.assertEqual(self.gate("put task-one b/c", b"y").code, 0, "replacing a file adds none")
            self.assertEqual(self.gate("put task-one a", b"").code, 0, "an empty replacement is a replacement too")
        self.assertEqual(sorted(path.name for path in self.out.rglob("*") if path.is_file()), ["a", "c", "d"])
        self.assertEqual(self.leftovers(), [])

    def test_a_task_already_over_the_limit_takes_nothing_more(self):
        with mock.patch.object(gate, "MAX_TASK", 5):
            self.assertEqual(self.gate("put task-one a", b"12345").code, 0)
            self.assertRefused(self.gate("put task-one b", b""), "already over")

    def test_a_dropped_connection_leaves_no_file_and_no_temporary_file(self):
        run = self.gate("put task-one f.txt", Dropping())
        self.assertEqual(run.code, 1)
        self.assertNotIn("Traceback", run.err)
        self.assertEqual(list(self.out.rglob("*")) if self.out.exists() else [], [])
        self.assertEqual(list((self.root / "claimed" / "task-one" / ".tmp").iterdir()), [])
        self.gate("put task-one f.txt", b"good")
        run = self.gate("put task-one f.txt", Dropping())
        self.assertEqual((self.out / "f.txt").read_bytes(), b"good", "a dropped replacement keeps the old file")

    def test_refuses_paths_that_climb_or_collide(self):
        for relpath in ("../x", "a/../../x", "/abs", "", "a//b", "x" * 256, "a/" * 8 + "b", "tab\there"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate(self.cmd("put", "task-one", relpath), b"data"))
        self.gate("put task-one dir/file", b"x")
        self.assertRefused(self.gate("put task-one dir", b"x"), "folder")
        self.assertRefused(self.gate("put task-one dir/file/deeper", b"x"), "file is where a folder")
        self.assertEqual(sorted(str(path.relative_to(self.out)) for path in self.out.rglob("*")), ["dir", "dir/file"])

    def test_never_follows_a_symlink_in_out(self):
        target = self.home / "outside"
        target.mkdir()
        self.out.mkdir()
        os.symlink(target, self.out / "linkdir")
        os.symlink(target / "victim", self.out / "linkfile")
        for relpath in ("linkdir/x", "linkdir", "linkfile"):
            with self.subTest(relpath=relpath):
                self.assertRefused(self.gate("put task-one " + relpath, b"data"), "symlink")
        self.assertEqual(list(target.iterdir()), [], "nothing was written through a link")

    def test_a_symlink_as_out_itself_is_refused(self):
        os.symlink(self.home, self.out)
        self.assertRefused(self.gate("put task-one x", b"data"), "symlink")
        self.assertEqual([path.name for path in self.home.iterdir() if path.name == "x"], [])

    def test_a_symlink_as_the_scratch_folder_is_refused(self):
        os.symlink(self.home, self.root / "claimed" / "task-one" / ".tmp")
        self.assertRefused(self.gate("put task-one x", b"data"), "symlink")

    def test_shell_characters_in_a_name_stay_in_the_name(self):
        name = "a b;c$(touch pwned)`d`&e|f>g.txt"
        run = self.gate(self.cmd("put", "task-one", name), b"data")
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual((self.out / name).read_bytes(), b"data")
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_refuses_an_unclaimed_task_and_wrong_argument_counts(self):
        self.put_task("muse-2", "task-two")
        self.assertRefused(self.gate("put task-two x", b"1"), "no such claimed task")
        self.assertRefused(self.gate("put task-one"), "a task id and a path")
        self.assertRefused(self.gate("put task-one a b", b"1"), "a task id and a path")
        self.assertRefused(self.gate("put Task-One x", b"1"), "not a task id")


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
        age = int(self.gate("poll").lines[1].split("age=")[1])
        self.assertGreaterEqual(age, 599)

    def test_refuses_what_is_not_claimed_and_extra_arguments(self):
        self.put_task("muse-2", "task-two")
        self.assertRefused(self.gate("touch task-two"), "no such claimed task")
        self.assertRefused(self.gate("touch"), "one task id")
        self.assertRefused(self.gate("touch task-one extra"), "one task id")


class FinishTests(GateCase):
    def test_each_status_goes_to_its_folder(self):
        for status, place in (("done", "done"), ("blocked", "done"), ("cancelled", "done"), ("failed", "failed"),
                              ("expired", "failed"), ("invalid", "failed")):
            with self.subTest(status=status):
                task_id = f"task-{status}"
                folder = self.claimed(task_id, inputs={"in.txt": b"i"})
                (folder / "out").mkdir()
                (folder / "out" / "o.txt").write_bytes(b"o")
                (folder / "cancel").write_text("")
                (folder / ".tmp").mkdir()
                (folder / ".tmp" / "leftover.tmp").write_text("x")
                run = self.gate(f"finish {task_id} {status}", b"The result.\n")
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

    def test_the_result_is_kept_byte_for_byte(self):
        self.claimed("task-one")
        body = "Résumé: ✓\r\nline\x00two".encode("utf-8")
        self.gate("finish task-one done", body)
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_bytes(), body)

    def test_a_result_over_1_mib_is_refused_and_the_task_stays_claimed(self):
        folder = self.claimed("task-one")
        with mock.patch.object(gate, "MAX_RESULT", 10):
            self.assertRefused(self.gate("finish task-one done", b"x" * 11), "over 10 bytes")
            self.assertEqual(self.gate("finish task-one done", b"x" * 10).code, 0)
        self.assertFalse(folder.exists())

    def test_a_refused_finish_changes_nothing(self):
        folder = self.claimed("task-one")
        before = self.tree(folder)
        self.assertRefused(self.gate("finish task-one great", b"x"), "status is one of")
        self.assertRefused(self.gate("finish task-one DONE", b"x"), "status is one of")
        self.assertRefused(self.gate("finish task-one", b"x"), "a task id and a status")
        self.assertRefused(self.gate("finish task-one done extra", b"x"), "a task id and a status")
        self.assertRefused(self.gate("finish task-none done", b"x"), "no such claimed task")
        self.assertEqual(self.tree(folder), before)

    def test_an_unclaimed_task_can_only_be_finished_as_expired_or_invalid(self):
        self.put_task("muse-2", "task-late")
        self.assertRefused(self.gate("finish task-late done", b"x"), "only be finished as expired or invalid")
        self.assertRefused(self.gate("finish task-late failed", b"x"), "only be finished as expired or invalid")
        self.assertTrue((self.root / "inbox" / "task-late").is_dir())
        run = self.gate("finish task-late expired", b"past its deadline")
        self.assertEqual(run.lines, ["finished=task-late status=expired"])
        self.assertFalse((self.root / "inbox" / "task-late").exists())
        self.assertEqual((self.root / "failed" / "task-late" / "result.md").read_bytes(), b"past its deadline")
        self.put_task("muse-2", "task-bad")
        self.assertEqual(self.gate("finish task-bad invalid", b"x").code, 0)

    def test_an_id_already_in_done_or_failed_is_refused_not_overwritten(self):
        self.claimed("task-one")
        (self.root / "done" / "task-one").mkdir()
        (self.root / "done" / "task-one" / "result.md").write_text("old")
        self.assertRefused(self.gate("finish task-one done", b"new"), "already in done/")
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_text(), "old")
        self.assertTrue((self.root / "claimed" / "task-one").is_dir())

    def test_a_retry_after_a_lost_answer_is_told_it_is_done(self):
        self.claimed("task-one")
        self.assertEqual(self.gate("finish task-one done", b"result").lines, ["finished=task-one status=done"])
        again = self.gate("finish task-one done", b"")
        self.assertEqual((again.code, again.lines), (0, ["finished=task-one status=done already=yes"]))
        self.assertEqual((self.root / "done" / "task-one" / "result.md").read_bytes(), b"result", "the first result stays")
        self.assertRefused(self.gate("finish task-one failed", b""), "no such claimed task")

    def test_a_cancelled_task_can_still_finish_as_done(self):
        folder = self.claimed("task-one")
        (folder / "cancel").write_text("")
        self.assertEqual(self.gate("finish task-one done", b"too late to cancel").code, 0)


class StatusTests(GateCase):
    def body(self, **changes):
        data = {"worker": "muse-2", "checked_at": "2026-01-15T05:11:02Z", "weekly_used_percent": 17.5,
                "weekly_resets_at": "2026-01-18T00:00:00Z", "extra_used_percent": None, "ok": True, "error": None}
        data.update(changes)
        return json.dumps(data).encode("utf-8")

    def test_saves_a_good_report(self):
        run = self.gate("status", self.body())
        self.assertEqual((run.code, run.lines), (0, ["status=saved"]))
        saved = json.loads((self.root / "status.json").read_text())
        self.assertEqual(saved["weekly_used_percent"], 17.5)
        self.assertEqual(saved["worker"], "muse-2")
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "status.json").st_mode), 0o600)
        self.assertEqual(self.leftovers(), [])

    def test_saves_a_failed_check_with_its_error(self):
        data = self.body(ok=False, error="subscription-status failed", weekly_used_percent=None, weekly_resets_at=None)
        self.assertEqual(self.gate("status", data).code, 0)
        self.assertEqual(json.loads((self.root / "status.json").read_text())["ok"], False)

    def test_a_newer_report_replaces_the_older(self):
        self.gate("status", self.body(weekly_used_percent=10))
        self.gate("status", self.body(weekly_used_percent=20))
        self.assertEqual(json.loads((self.root / "status.json").read_text())["weekly_used_percent"], 20)

    def test_refuses_a_report_that_is_not_exactly_the_seven_keys(self):
        good = json.loads(self.body())
        missing = {key: value for key, value in good.items() if key != "error"}
        extra = dict(good, extra="x")
        for label, data in (("missing key", missing), ("extra key", extra)):
            with self.subTest(label):
                self.assertRefused(self.gate("status", json.dumps(data).encode()), "exactly these keys")

    def test_refuses_values_that_are_wrong(self):
        cases = {
            "another worker": {"worker": "muse-3"},
            "time with a space": {"checked_at": "2026-01-15 05:11:02"},
            "time with a zone": {"checked_at": "2026-01-15T05:11:02+00:00"},
            "time with a fraction": {"checked_at": "2026-01-15T05:11:02.5Z"},
            "time that is not one": {"checked_at": "yesterday"},
            "reset that is not a time": {"weekly_resets_at": "18 Dec"},
            "percent as text": {"weekly_used_percent": "17"},
            "percent as a bool": {"weekly_used_percent": True},
            "negative percent": {"weekly_used_percent": -1},
            "huge percent": {"weekly_used_percent": 1001},
            "extra percent as text": {"extra_used_percent": "5"},
            "ok as text": {"ok": "true"},
            "ok true without a percent": {"weekly_used_percent": None},
            "ok false without a reason": {"ok": False, "error": None},
            "ok false with an empty reason": {"ok": False, "error": ""},
            "error that is long": {"ok": False, "error": "x" * 501},
            "error with a newline": {"ok": False, "error": "line one\nline two"},
            "error that is a number": {"ok": False, "error": 5},
        }
        for label, changes in cases.items():
            with self.subTest(label):
                self.assertRefused(self.gate("status", self.body(**changes)))
        self.assertFalse((self.root / "status.json").exists(), "nothing was saved")

    def test_refuses_what_is_not_a_json_object(self):
        for label, data in (("array", b"[]"), ("string", b'"x"'), ("number", b"5"), ("null", b"null"), ("empty", b""),
                            ("text", b"not json"), ("NaN", self.body().replace(b"17.5", b"NaN")),
                            ("Infinity", self.body().replace(b"17.5", b"Infinity")), ("bytes", b"\xff\xfe\x00")):
            with self.subTest(label):
                self.assertRefused(self.gate("status", data))
        self.assertFalse((self.root / "status.json").exists())

    def test_refuses_a_report_over_4_kib_and_arguments(self):
        self.assertRefused(self.gate("status", self.body(error="x" * 400) + b" " * 4096), "over 4096 bytes")
        self.assertRefused(self.gate("status now", self.body()), "no argument")


class CommandTests(GateCase):
    def test_refuses_a_missing_or_empty_command(self):
        self.assertRefused(self.gate(None), "no command")
        for text in ("", "   ", "\n", "\t"):
            with self.subTest(command=text):
                self.assertRefused(self.gate(text), "no command")

    def test_refuses_unknown_verbs_and_a_shell_in_disguise(self):
        for text in ("rm -rf /", "ls", "cat /etc/passwd", "bash", "sh -c id", "POLL", "Poll", "scp -t x", "sftp", "env",
                     "poll;id", "./poll", "/usr/bin/poll", "claim;touch pwned", "exit"):
            with self.subTest(command=text):
                self.assertRefused(self.gate(text), "unknown verb")
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_refuses_a_command_that_does_not_split_or_is_not_text(self):
        self.assertRefused(self.gate("get 'unclosed"), "does not split")
        self.assertRefused(self.gate(b"poll \xff"), "not UTF-8")
        self.assertRefused(self.gate("poll " + "1" * 5000), "over 4096 bytes")

    def test_a_refusal_goes_to_stderr_with_nothing_on_stdout(self):
        run = self.gate("nonsense")
        self.assertEqual((run.code, run.out), (2, b""))
        self.assertEqual(run.err, "refused: unknown verb: nonsense\n")

    def test_the_verb_must_have_its_exact_arguments(self):
        for text in ("poll 1 2", "claim", "claim a b", "get", "get a", "put", "touch", "finish", "finish a", "status x"):
            with self.subTest(command=text):
                self.assertEqual(self.gate(text).code, 2)

    def test_only_a_gate_worker_listed_in_the_settings_is_served(self):
        self.settings("muse-2", {"name": "legacy", "kind": "shell", "root": "~/legacy", "files": "~/legacy-files"})
        self.assertRefused(self.gate("poll", worker="legacy"), "not a gate worker")
        self.assertRefused(self.gate("poll", worker="muse-9"), "not a gate worker")
        self.assertRefused(self.gate("poll", worker="../muse-2"), "one worker's name")
        self.assertRefused(self.gate("poll", worker="Muse-2"), "one worker's name")
        self.assertRefused(self.gate("poll", worker="muse-2\n"), "one worker's name")

    def test_a_disabled_worker_is_still_served(self):
        self.settings({"name": "muse-2", "enabled": False})
        self.assertEqual(self.gate("poll").code, 0)

    def test_a_missing_or_broken_settings_file_is_refused_without_details(self):
        config.settings_path().write_text("{not json")
        run = self.gate("poll")
        self.assertRefused(run, "settings cannot be used")
        self.assertIn("settings:", "\n".join(self.gate_log()), "the owner finds the reason in the log")
        config.settings_path().unlink()
        self.assertRefused(self.gate("poll"), "settings cannot be used")

    def test_an_error_of_this_computer_exits_1_and_a_bug_leaves_no_traceback(self):
        def broken(self_, args):
            raise OSError(5, "Input/output error")

        with mock.patch.dict(gate.VERBS, {"poll": broken}):
            run = self.gate("poll")
        self.assertEqual((run.code, run.err), (1, "error: Input/output error\n"))

        def buggy(self_, args):
            raise KeyError("secret path /somewhere")

        with mock.patch.dict(gate.VERBS, {"poll": buggy}):
            run = self.gate("poll")
        self.assertEqual((run.code, run.err), (1, "error: internal error\n"))
        self.assertNotIn("somewhere", "".join(self.gate_log()[-1:]) + run.err)

    def test_a_client_that_went_away_is_not_an_error_with_a_traceback(self):
        class Gone(io.BytesIO):
            def write(self, data):
                raise BrokenPipeError(32, "Broken pipe")

        self.put_task("muse-2", "task-one", inputs={"a": b"x"})
        run = self.gate("claim task-one", stdout=Gone())
        self.assertEqual(run.code, 1)
        self.assertNotIn("Traceback", run.err)

    def test_main_needs_exactly_the_worker_name(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(gate.main([]), 2)
            self.assertEqual(gate.main(["muse-2", "extra"]), 2)
        self.assertEqual(err.getvalue().count("refused:"), 2)


class LogTests(GateCase):
    def test_one_line_per_call_with_the_verb_the_id_the_path_the_bytes_and_the_exit_code(self):
        self.put_task("muse-2", "task-one", inputs={"in.txt": b"12345"})
        self.gate("poll")
        self.gate("claim task-one")
        self.gate("get task-one in.txt")
        self.gate("put task-one out/r.txt", b"abc")
        self.gate("touch task-one")
        self.gate("get task-one ../x")
        self.gate("finish task-one done", b"done!")
        self.gate("status", b"{}")
        self.gate("frobnicate")
        lines = self.gate_log()
        self.assertEqual(len(lines), 9)
        words = [line.split(" ", 1)[1] for line in lines]
        self.assertEqual(words[0], "verb=poll id=- relpath=- bytes=- exit=0")
        self.assertEqual(words[1], "verb=claim id=task-one relpath=- bytes=- exit=0")
        self.assertEqual(words[2], "verb=get id=task-one relpath=in.txt bytes=5 exit=0")
        self.assertEqual(words[3], "verb=put id=task-one relpath=out/r.txt bytes=3 exit=0")
        self.assertEqual(words[4], "verb=touch id=task-one relpath=- bytes=- exit=0")
        self.assertTrue(words[5].startswith('verb=get id=task-one relpath=../x bytes=- exit=2 note="'), words[5])
        self.assertEqual(words[6], "verb=finish id=task-one relpath=- bytes=5 exit=0")
        self.assertTrue(words[7].startswith("verb=status id=- relpath=- bytes=- exit=2 note="))
        self.assertTrue(words[8].startswith("verb=frobnicate id=- relpath=- bytes=- exit=2"))
        for line in lines:
            self.assertTrue(config.parse_iso(line.split(" ", 1)[0]), line)

    def test_never_a_file_s_contents(self):
        self.put_task("muse-2", "task-one", text="---\nid: task-one\n---\n" + CANARY.decode(), inputs={"c": CANARY})
        self.gate("claim task-one")
        self.gate("get task-one c")
        self.gate("put task-one o", CANARY)
        self.gate("status", CANARY)
        self.gate("finish task-one done", CANARY)
        self.gate("poll 0")
        self.assertEqual(len(self.gate_log()), 6)
        self.assertNotIn(CANARY.decode(), "\n".join(self.gate_log()), "contents are never logged")

    def test_a_name_with_a_newline_cannot_make_a_second_line(self):
        self.claimed("task-one")
        self.gate(self.cmd("get", "task-one", "a\nforged: line"))
        self.gate("get task-one 'x y'")
        lines = self.gate_log()
        self.assertEqual(len(lines), 2)
        self.assertIn("?", lines[0])

    def test_the_log_is_private(self):
        self.gate("poll")
        folder = config.gate_log_dir()
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(folder / "muse-2.log").st_mode), 0o600)

    def test_a_log_over_1_mib_is_rotated_once(self):
        folder = config.gate_log_dir()
        folder.mkdir(parents=True)
        (folder / "muse-2.log").write_bytes(b"old line\n" * (gate.LOG_MAX // 9 + 10))
        self.gate("poll")
        self.assertEqual(len(self.gate_log()), 1)
        self.assertTrue((folder / "muse-2.log.1").is_file())

    def test_a_log_that_cannot_be_written_changes_nothing_for_the_call(self):
        (self.home / ".local").mkdir()
        (self.home / ".local" / "state").write_text("a file where the log folder would be")
        run = self.gate("poll")
        self.assertEqual((run.code, run.lines), (0, ["state=ok"]))

    def test_a_symlinked_log_is_not_followed(self):
        folder = config.gate_log_dir()
        folder.mkdir(parents=True)
        victim = self.home / "victim.txt"
        victim.write_text("keep")
        os.symlink(victim, folder / "muse-2.log")
        self.assertEqual(self.gate("poll").code, 0)
        self.assertEqual(victim.read_text(), "keep")


@unittest.skipUnless(os.path.exists("/usr/bin/python3"), "the gate's shebang is /usr/bin/python3")
class ProcessTests(GateCase):
    """The program itself, as sshd starts it: one argument, a clean environment, the command in the environment."""

    def run_gate(self, command, stdin=b"", name="muse-2", drop_command=False):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin"}
        if not drop_command:
            env["SSH_ORIGINAL_COMMAND"] = command
        return subprocess.run([str(SKILL / "bin" / "muse-gate"), name], input=stdin, capture_output=True, env=env, timeout=60)

    def test_a_poll_answers_with_the_system_python(self):
        done = self.run_gate("poll")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"state=ok\n", b""))

    def test_a_whole_task_through_the_program(self):
        self.put_task("muse-2", "task-one", inputs={"in.txt": b"hello"})
        self.assertEqual(self.run_gate("claim task-one").returncode, 0)
        self.assertEqual(self.run_gate("get task-one in.txt").stdout, b"hello")
        self.assertEqual(self.run_gate("put task-one o.txt", b"out").returncode, 0)
        self.assertEqual(self.run_gate("finish task-one done", b"ok").stdout, b"finished=task-one status=done\n")
        self.assertEqual((self.root / "done" / "task-one" / "out" / "o.txt").read_bytes(), b"out")

    def test_no_command_in_the_environment_is_a_refusal_not_a_shell(self):
        done = self.run_gate("", drop_command=True)
        self.assertEqual((done.returncode, done.stdout, done.stderr), (2, b"", b"refused: no command was sent\n"))

    def test_the_wrong_number_of_arguments_is_a_refusal(self):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "poll"}
        for argv in ([], ["muse-2", "extra"]):
            done = subprocess.run([str(SKILL / "bin" / "muse-gate")] + argv, capture_output=True, env=env, timeout=60)
            self.assertEqual((done.returncode, done.stdout), (2, b""))
            self.assertTrue(done.stderr.startswith(b"refused:"))

    def test_it_runs_on_the_python_that_runs_the_tests_too(self):
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "poll"}
        done = subprocess.run([sys.executable, str(SKILL / "bin" / "muse-gate"), "muse-2"], capture_output=True, env=env, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, b"state=ok\n"))


if __name__ == "__main__":
    unittest.main()
