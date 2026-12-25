"""muse-task's tests: what each command prints, its exit codes, and the program run as a user would run it.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

from support import SKILL, FakeStdin, PoolTestCase, config, fake_key, gate, runs, task


class TaskCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1", "muse-2")
        self.ready("muse-1")
        self.ready("muse-2")

    def submit(self, *more, text="Make the thing.\n"):
        run = self.cli("submit", "--instructions", self.instructions(text), *more)
        self.assertEqual(run.code, 0, run.err)
        task_id, worker = run.text.split()
        return task_id, worker


class WorkersTests(TaskCase):
    def test_the_table_says_who_can_take_a_task_and_why_not(self):
        (self.worker("muse-2").root / "STOP").write_text("")
        self.put_task("muse-1", "task-a")
        run = self.cli("workers")
        self.assertEqual(run.code, 0)
        header, one, two = run.lines
        self.assertEqual(header.split(), ["NAME", "KIND", "HEARTBEAT", "ALLOWANCE", "WAITING", "CLAIMED", "CAN", "TAKE", "A", "TASK"])
        self.assertRegex(one, r"^muse-1\s+gate\s+\d+s ago\s+30% of the weekly allowance used, resets 2026-01-18T00:00:00Z\s+1\s+0\s+yes$")
        self.assertRegex(two, r"^muse-2\s+gate\s+\d+s ago\s+.*\s+0\s+0\s+no: stopped \(its STOP file is there\)$")
        self.alive("muse-2", state="stopped")
        self.assertRegex(self.cli("workers").lines[2], r"^muse-2\s+gate\s+\d+s ago, stopped\s+")

    def test_a_worker_with_no_report_or_old_report_and_one_that_never_ran(self):
        self.alive("muse-2", age=1000)
        (self.worker("muse-1").root / "status.json").unlink()
        self.alive("muse-1")
        lines = self.cli("workers").lines
        self.assertRegex(lines[1], r"no report\s+0\s+0\s+yes \(no allowance report\)$")
        self.assertRegex(lines[2], r"^muse-2\s+gate\s+17m ago\s+.*no: no heartbeat for 17m$")
        # An old or malformed report also counts as no report and does not block the only worker.
        self.report("muse-1", age=1200)
        self.assertRegex(self.cli("workers").lines[1], r"no report\s+0\s+0\s+yes \(no allowance report\)$")
        shutil.rmtree(self.worker("muse-2").root / "tmp")
        self.assertRegex(self.cli("workers").lines[2], r"^muse-2\s+gate\s+none\s+no report\s+-\s+-\s+no: its queue folders are missing")

    def test_ignored_wakes_shows_in_workers_table(self):
        folder = self.put_task("muse-1", "task-stuck", where="claimed")
        stamp = config.iso()
        (folder / "runs").write_text(f"{stamp} woken\n{stamp} woken\n")
        self.assertIn("no: its agent did not start after 2 wakes", self.cli("workers").lines[1])

    def test_json_has_the_same_facts(self):
        data = json.loads(self.cli("workers", "--json").text)
        self.assertEqual([view["name"] for view in data], ["muse-1", "muse-2"])
        self.assertEqual([view["eligible"] for view in data], [True, True])
        self.assertEqual(data[0]["report"]["weekly_used_percent"], 30)

    def test_no_settings_file_says_how_to_make_one(self):
        config.settings_path().unlink()
        run = self.cli("workers")
        self.assertEqual((run.code, run.out), (1, b""))
        self.assertIn("muse-task init", run.err)
        self.assertTrue(run.err.startswith("muse-task: "))


class SubmitTests(TaskCase):
    def test_prints_the_id_and_the_worker_and_nothing_else(self):
        run = self.cli("submit", "--instructions", self.instructions())
        self.assertEqual(run.code, 0, run.err)
        self.assertRegex(run.text, r"^task-\d{8}-\d{6}-[0-9a-f]{6} muse-1\n$")
        self.assertEqual(run.err, "")

    def test_the_workers_take_turns(self):
        self.assertEqual([self.submit()[1] for _ in range(4)], ["muse-1", "muse-2", "muse-1", "muse-2"])

    def test_every_option_reaches_the_task(self):
        first, second = str(self.file("a.txt", b"a")), str(self.file("d/b.txt", b"b"))
        run = self.cli("submit", "--instructions", self.instructions(), "--in", first, second, "--in", str(self.home / "d"),
                       "--deadline", "30m", "--worker", "muse-2", "--title", "Hello", "--id", "my-task", "--created-by", "tests")
        self.assertEqual((run.code, run.lines), (0, ["my-task muse-2"]), run.err)
        folder = self.worker("muse-2").root / "inbox" / "my-task"
        text = (folder / "task.md").read_text()
        for line in ('id: my-task', 'created_by: tests', 'title: "Hello"'):
            self.assertIn(line, text)
        self.assertEqual(self.tree(folder / "in"), ["a.txt", "b.txt", "d", "d/b.txt"])

    def test_instructions_can_come_from_stdin(self):
        run = self.cli("submit", "--instructions", "-", stdin="From a pipe.\n")
        self.assertEqual(run.code, 0, run.err)
        folder = self.worker("muse-1").root / "inbox" / run.text.split()[0]
        self.assertTrue((folder / "task.md").read_text().endswith("\n\nFrom a pipe.\n"))

    def test_instructions_that_cannot_be_used_are_refused_with_exit_1(self):
        (self.home / "folder").mkdir()
        binary = self.home / "binary.md"
        binary.write_bytes(b"\xff\xfe\x00")
        big = self.home / "big.md"
        big.write_bytes(b"x" * (config.MAX_TEXT + 1))
        for label, path in (("missing", self.home / "nothing.md"), ("a folder", self.home / "folder"), ("not UTF-8", binary), ("over 1 MiB", big)):
            with self.subTest(label):
                run = self.cli("submit", "--instructions", str(path))
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertTrue(run.err.startswith("muse-task: "), run.err)
        self.assertEqual(os.listdir(self.worker("muse-1").root / "inbox"), [])

    def test_a_refusal_is_exit_1_with_the_reason_on_stderr(self):
        for more, word in ((["--deadline", "soon"], "deadline"), (["--worker", "muse-9"], "no worker is called"),
                           (["--in", str(self.home / "missing")], "no such input"), (["--id", "Bad Id"], "not a task id")):
            with self.subTest(more=more):
                run = self.cli("submit", "--instructions", self.instructions(), *more)
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertIn(word, run.err)

    def test_no_worker_able_is_exit_75_so_that_a_script_can_try_later(self):
        for name in ("muse-1", "muse-2"):
            self.alive(name, state="stopped")
        run = self.cli("submit", "--instructions", self.instructions())
        self.assertEqual((run.code, run.out), (75, b""))
        self.assertIn("no worker can take a task now", run.err)

    def test_a_worker_named_with_a_poor_allowance_is_used_and_the_note_is_on_stderr(self):
        self.report("muse-1", weekly_used_percent=99)
        run = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-1")
        self.assertEqual((run.code, run.text.split()[1]), (0, "muse-1"))
        self.assertIn("99% of the weekly allowance is used", run.err)

    def test_usage_mistakes_are_exit_2(self):
        for argv in ([], ["bogus"], ["submit"], ["submit", "--bogus"], ["status"], ["fetch", "task-one"], ["wait"],
                     ["wait", "x", "--timeout", "abc"], ["init", "muse-3", "--kind", "shell"],
                     ["init", "muse-3", "--files", "~/f"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv).code, 2)


class FollowTests(TaskCase):
    def wake_and_claim(self, task_id, worker="muse-1"):
        with mock.patch.object(gate, "WATCH_SECONDS", 0):
            watch = self.gate("watch", worker=worker)
        self.assertEqual(watch.lines[0][:6], "wake: ", watch.lines)
        self.assertEqual(self.gate(f"claim {task_id} 1", worker=worker).code, 0)

    def finish(self, task_id, status, worker="muse-1"):
        self.wake_and_claim(task_id, worker=worker)
        self.assertEqual(self.gate_put(f"{task_id} out/r.txt", b"R", worker=worker).code, 0)
        if status in gate.AGENT_STATUSES:
            self.assertEqual(self.gate_finish(f"{task_id} {status}", b"result text", worker=worker).code, 0)
        else:
            runs.end(self.worker(worker).root, "claimed", task_id, status, "ended by gate")

    def test_status_lines_runs_and_json(self):
        task_id, worker = self.submit()
        run = self.cli("status", task_id)
        self.assertEqual(run.lines[:3], [f"id={task_id}", f"worker={worker}", "state=waiting"])
        self.assertTrue(run.lines[3].startswith("deadline="))
        self.assertNotIn("runs=", run.text, "runs= is omitted before run 1")
        self.assertEqual(json.loads(self.cli("status", task_id, "--json").text)["state"], "waiting")
        self.wake_and_claim(task_id, worker=worker)
        lines = self.cli("status", task_id).lines
        self.assertIn("state=claimed", lines)
        self.assertIn("runs=1", lines)
        self.assertEqual(self.cli("status", "task-none").code, 1)
        self.assertEqual(self.cli("status", "Bad Id").code, 1)

    def test_wait_exits_by_how_the_task_ended(self):
        expected = {"done": 0, "blocked": 3, "failed": 4, "expired": 4, "invalid": 4, "cancelled": 5}
        for status, code in expected.items():
            with self.subTest(status=status):
                task_id, _ = self.submit("--worker", "muse-1")
                self.finish(task_id, status)
                run = self.cli("wait", task_id, "--timeout", "5")
                self.assertEqual(run.code, code)
                self.assertIn(f"state={status}", run.lines)
                self.assertNotIn("timed_out=yes", run.lines)

    def test_wait_gives_up_with_124_when_the_timeout_is_up(self):
        task_id, _ = self.submit()
        run = self.cli("wait", task_id, "--timeout", "0")
        self.assertEqual(run.code, 124)
        self.assertIn("state=waiting", run.lines)
        self.assertIn("timed_out=yes", run.lines)

    def test_wait_on_something_that_is_not_a_task_or_with_a_bad_timeout_is_exit_1(self):
        self.assertEqual(self.cli("wait", "task-none", "--timeout", "1").code, 1)
        task_id, _ = self.submit()
        for value in ("-1", "nan", "inf"):
            with self.subTest(timeout=value):
                self.assertEqual(self.cli("wait", task_id, "--timeout", value).code, 1)

    def test_fetch_copies_the_result_and_the_files(self):
        task_id, _ = self.submit("--worker", "muse-1")
        self.finish(task_id, "done")
        run = self.cli("fetch", task_id, "--to", str(self.home / "got"))
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.lines[:3], [f"id={task_id}", "worker=muse-1", "state=done"])
        self.assertIn("result=result.md", run.lines)
        self.assertIn("files=1 bytes=1", run.lines)
        self.assertEqual((self.home / "got" / "out" / "r.txt").read_bytes(), b"R")
        self.assertEqual((self.home / "got" / "result.md").read_bytes(), b"result text")
        self.assertEqual(self.cli("fetch", task_id, "--to", str(self.home / "got")).code, 1, "not into a folder that has files")

    def test_fetch_before_the_end_is_refused(self):
        task_id, _ = self.submit()
        run = self.cli("fetch", task_id, "--to", str(self.home / "got"))
        self.assertEqual(run.code, 1)
        self.assertIn("not ended", run.err)

    def test_cancel(self):
        # Waiting -> removed.
        task_id, worker = self.submit()
        run = self.cli("cancel", task_id)
        self.assertEqual((run.code, run.lines), (0, [f"id={task_id}", f"worker={worker}", "was=waiting", "result=removed"]))
        self.assertEqual(self.cli("status", task_id).code, 1)

        # Claimed, woken but not started -> cancelled at once.
        task_id, _ = self.submit("--worker", "muse-1")
        with mock.patch.object(gate, "WATCH_SECONDS", 0):
            self.gate("watch", worker="muse-1")
        self.assertEqual(self.cli("cancel", task_id).lines[-2:], ["was=claimed", "result=cancelled"])
        self.assertIn("state=cancelled", self.cli("status", task_id).lines)

        # Claimed and working -> cancel requested.
        task_id, _ = self.submit("--worker", "muse-1")
        self.wake_and_claim(task_id, worker="muse-1")
        self.assertEqual(self.cli("cancel", task_id).lines[-2:], ["was=claimed", "result=cancel requested"])
        self.assertIn("cancel_requested=yes", self.cli("status", task_id).lines)
        self.gate_finish(f"{task_id} cancelled", b"stopped", worker="muse-1")

        # Already ended -> refused.
        run = self.cli("cancel", task_id)
        self.assertEqual(run.code, 1)
        self.assertIn("ended already: cancelled", run.err)

    def test_the_whole_way_through_two_workers(self):
        first, w1 = self.submit()
        second, w2 = self.submit()
        self.assertEqual((w1, w2), ("muse-1", "muse-2"))
        self.finish(first, "done", worker="muse-1")
        self.finish(second, "failed", worker="muse-2")
        self.assertEqual(self.cli("wait", first, "--timeout", "1").code, 0)
        self.assertEqual(self.cli("wait", second, "--timeout", "1").code, 4)


class InitTests(PoolTestCase):
    def test_no_key_makes_the_queue_and_says_how_to_get_the_line(self):
        run = self.cli("init", "muse-2")
        self.assertEqual((run.code, run.out), (0, b""))
        self.assertIn("added to", run.err)
        self.assertIn("init muse-2", run.err)
        self.assertTrue((self.home / "muse-pool" / "muse-2" / "inbox").is_dir())

    def test_a_key_on_stdin_prints_exactly_the_line_on_stdout(self):
        key = fake_key(comment="muse-2")
        run = self.cli("init", "muse-2", stdin=key)
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(len(run.lines), 1)
        self.assertEqual(run.lines[0], f'restrict,command="{config.gate_script()} muse-2" ssh-ed25519 {key.split()[1]} muse-2')
        self.assertIn("SHA256:", run.err)
        self.assertIn("never changes that file", run.err)
        self.assertNotIn(key.split()[1], run.err, "the key itself is not echoed to stderr")

    def test_a_bad_key_is_exit_1_and_changes_nothing(self):
        run = self.cli("init", "muse-2", stdin="ssh-rsa AAAA x\n")
        self.assertEqual((run.code, run.out), (1, b""))
        self.assertFalse(config.settings_path().exists())
        run = self.cli("init", "muse-2", stdin="x" * 9000)
        self.assertEqual(run.code, 1)
        self.assertIn("too much text", run.err)

    def test_what_the_settings_say_is_checked_on_every_command(self):
        config.settings_path().parent.mkdir(parents=True)
        config.settings_path().write_text(json.dumps({"workers": [{"name": "muse-1", "color": "red"}]}))
        for argv in (["workers"], ["submit", "--instructions", self.instructions()], ["status", "task-one"]):
            with self.subTest(argv=argv[0]):
                run = self.cli(*argv)
                self.assertEqual(run.code, 1)
                self.assertIn("not one of", run.err)


class ReadPipedTests(PoolTestCase):
    def test_a_stand_in_is_read(self):
        self.assertEqual(task.read_piped(FakeStdin("key\n")), "key\n")
        self.assertIsNone(task.read_piped(FakeStdin("")))
        self.assertIsNone(task.read_piped(FakeStdin("  \n")))

    def test_a_file_is_read(self):
        path = self.file("key.pub", fake_key())
        with open(path, encoding="utf-8") as handle:
            self.assertEqual(task.read_piped(handle), fake_key())

    def test_a_terminal_or_dev_null_gives_nothing_and_does_not_wait(self):
        with open(os.devnull, encoding="utf-8") as handle:
            self.assertIsNone(task.read_piped(handle))

    def test_a_pipe_with_data_is_read_and_an_idle_pipe_is_not_waited_for(self):
        read_end, write_end = os.pipe()
        os.write(write_end, fake_key().encode())
        os.close(write_end)
        with os.fdopen(read_end, encoding="utf-8") as handle:
            self.assertEqual(task.read_piped(handle), fake_key())
        read_end, write_end = os.pipe()
        try:
            with os.fdopen(read_end, encoding="utf-8") as handle:
                self.assertIsNone(task.read_piped(handle))
        finally:
            os.close(write_end)


@unittest.skipUnless(os.path.exists("/usr/bin/python3"), "needs the system Python, which is what an agent on a Mac runs")
class ProgramTests(PoolTestCase):
    """The two programs, started the way a user and sshd start them, with only a HOME and a PATH."""

    def env(self, **more):
        return {"HOME": str(self.home), "PATH": "/usr/bin:/bin", **more}

    def muse_task(self, *argv, stdin=""):
        return subprocess.run([str(SKILL / "bin" / "muse-task"), *argv], input=stdin, capture_output=True, text=True, env=self.env(), timeout=120)

    def muse_gate(self, command, stdin=b"", name="muse-2"):
        return subprocess.run([str(SKILL / "bin" / "muse-gate"), name], input=stdin, capture_output=True, env=self.env(SSH_ORIGINAL_COMMAND=command), timeout=120)

    def test_help_for_every_command(self):
        for command in (None, "workers", "submit", "status", "wait", "fetch", "cancel", "init"):
            with self.subTest(command=command):
                done = self.muse_task(*([command] if command else []), "--help")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("usage: muse-task", done.stdout)

    def test_setting_up_a_worker_and_running_a_task_through_both_programs(self):
        key = fake_key(comment="muse-2")
        done = self.muse_task("init", "muse-2", stdin=key)
        self.assertEqual(done.returncode, 0, done.stderr)
        line = done.stdout.strip()
        self.assertTrue(line.startswith(f'restrict,command="{SKILL}/bin/muse-gate muse-2" ssh-ed25519 '), line)
        # Write a fresh heartbeat via STOP-watch so submit sees muse-2 alive without sleeping 50 s.
        stop = self.home / "muse-pool" / "muse-2" / "STOP"
        stop.write_text("")
        self.assertEqual(self.muse_gate("watch").stdout, b"silent: the owner stopped this worker\n")
        stop.unlink()
        self.alive("muse-2")
        instructions = self.instructions("Write hello.\n")
        done = self.muse_task("submit", "--instructions", instructions, "--in", str(self.file("in.txt", b"hello")))
        task_id, worker = done.stdout.split()
        self.assertEqual(worker, "muse-2")
        watch = self.muse_gate("watch")
        self.assertTrue(watch.stdout.startswith(b"wake: "), watch.stdout)
        self.assertEqual(self.muse_gate(f"claim {task_id} 1").returncode, 0)
        self.assertEqual(self.muse_gate(f"get {task_id} in/in.txt").stdout, b"hello")
        self.assertEqual(self.muse_gate(f"put {task_id} out/out.txt 5", b"HELLO").returncode, 0)
        self.assertEqual(self.muse_gate(f"finish {task_id} done 5", b"Done.").returncode, 0)
        self.assertEqual(self.muse_task("wait", task_id, "--timeout", "10").returncode, 0)
        done = self.muse_task("fetch", task_id, "--to", str(self.home / "result"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((self.home / "result" / "out" / "out.txt").read_bytes(), b"HELLO")

    def test_a_task_that_does_not_exist_is_exit_1_not_a_traceback(self):
        self.settings("muse-2")
        done = self.muse_task("status", "task-none")
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("Traceback", done.stderr)

    def test_it_also_runs_on_the_python_that_runs_the_tests(self):
        self.settings("muse-2")
        done = subprocess.run([sys.executable, str(SKILL / "bin" / "muse-task"), "workers"], capture_output=True, text=True, env=self.env(), timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("muse-2", done.stdout)


if __name__ == "__main__":
    unittest.main()
