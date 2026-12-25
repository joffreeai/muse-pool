"""The run rules' tests: when a run is going or over, wake back-off, run limit, deadlines, cancel, and settling.

    python3 -m unittest discover -s tests -v
"""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import PoolTestCase, config, paths, runs

BASE = datetime(2026, 1, 15, 6, 0, 0, tzinfo=timezone.utc)
T0 = BASE.timestamp()


def at(offset_seconds):
    return BASE + timedelta(seconds=offset_seconds)


def iso_at(offset_seconds):
    return config.iso(at(offset_seconds))


class RunsCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.root = self.worker("muse-2").root

    def make_task(self, task_id="task-one", where="claimed", deadline=None, mtime=T0):
        header = f"---\nid: {task_id}\n"
        if deadline is not None:
            header += f"deadline: {deadline}\n"
        header += "---\n\nDo the work.\n"
        folder = self.put_task("muse-2", task_id, text=header, where=where)
        os.utime(folder / "task.md", (mtime, mtime))
        return folder

    def write_runs(self, folder, entries):
        """Write `runs` lines from [(offset_seconds, word), ...]."""
        lines = [f"{iso_at(offset)} {word}" for offset, word in entries]
        (folder / "runs").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    def touch(self, folder, offset_seconds):
        stamp = T0 + offset_seconds
        os.utime(folder / "task.md", (stamp, stamp))


class StateRuleTests(RunsCase):
    def test_working_starting_and_over(self):
        folder = self.make_task(mtime=T0)
        # No runs file yet: neither working nor starting.
        state = runs.Runs(folder)
        self.assertEqual((state.wakes, state.count, state.unanswered), (0, 0, 0))
        self.assertFalse(state.working(T0))
        self.assertFalse(state.starting(T0))
        self.assertFalse(state.resting(T0))

        # Woken at T0: starting until T0 + START_LIMIT (180s), not working.
        self.write_runs(folder, [(0, "woken")])
        state = runs.Runs(folder)
        self.assertEqual((state.wakes, state.count, state.unanswered), (1, 0, 1))
        self.assertTrue(state.starting(T0))
        self.assertTrue(state.starting(T0 + runs.START_LIMIT - 1))
        self.assertFalse(state.starting(T0 + runs.START_LIMIT))
        self.assertFalse(state.working(T0 + 10))

        # Started at T0 + 10: working until RUN_OVER (660s) after the start.
        self.write_runs(folder, [(0, "woken"), (10, "started")])
        state = runs.Runs(folder)
        self.assertEqual((state.wakes, state.count, state.unanswered), (1, 1, 0))
        self.assertFalse(state.starting(T0 + 10))
        self.assertTrue(state.working(T0 + 10))
        self.assertTrue(state.working(T0 + 10 + runs.RUN_OVER - 1))
        self.assertFalse(state.working(T0 + 10 + runs.RUN_OVER))

    def test_a_script_that_a_run_left_behind_does_not_keep_the_run_going(self):
        """Muse cut the run off, and a loop that it started in the background still calls `gate touch` every minute."""
        folder = self.make_task(deadline=iso_at(3000))
        self.write_runs(folder, [(0, "woken"), (0, "started")])
        self.touch(folder, runs.RUN_OVER - 1)
        with mock.patch.object(config, "now_utc", return_value=at(runs.RUN_OVER)):
            self.assertEqual(runs.next_run(self.root, T0 + runs.RUN_OVER), ("task-one", 2))
        self.touch(folder, 3000)
        runs.settle(self.root, T0 + 3000)
        self.assertEqual((self.root / "failed" / "task-one" / "status").read_text(), "failed\n")

    def test_a_time_from_a_clock_that_was_wrong_holds_nothing_up(self):
        """The clock was a year ahead when these lines were written, and has been set right since."""
        year = 365 * 86400
        for entries in ([(year, "woken")], [(year, "woken"), (year, "started")], [(year, "woken")] * 5):
            with self.subTest(entries=len(entries)):
                folder = self.make_task(f"task-{len(entries)}")
                self.write_runs(folder, entries)
                state = runs.Runs(folder)
                self.assertEqual((state.working(T0), state.starting(T0), state.resting(T0)), (False, False, False))
                with mock.patch.object(config, "now_utc", return_value=BASE):
                    self.assertEqual(runs.next_run(self.root, T0), (f"task-{len(entries)}", state.wakes + 1))
                runs.end(self.root, "claimed", folder.name, "failed", "the test is over")

        # A clock that went back by a few seconds changes nothing: the agent that has just started keeps the task.
        folder = self.make_task("task-near")
        self.write_runs(folder, [(0, "woken"), (0, "started")])
        self.assertTrue(runs.Runs(folder).working(T0 - 5))
        self.assertTrue(runs.Runs(folder).working(T0 - runs.CLOCK_SLACK + 1))
        self.assertFalse(runs.Runs(folder).working(T0 - runs.CLOCK_SLACK))

    def test_malformed_and_oversized_runs_files_are_ignored_safely(self):
        folder = self.make_task()
        (folder / "runs").write_text(f"garbage\n{iso_at(0)} unknown\nbad-time woken\n{iso_at(5)} woken\n")
        state = runs.Runs(folder)
        self.assertEqual((state.wakes, state.count, state.unanswered, state.last), (1, 0, 1, T0 + 5))
        (folder / "runs").write_text("x" * (runs.RECORD_MAX + 1))
        state = runs.Runs(folder)
        self.assertEqual((state.wakes, state.count, state.unanswered), (0, 0, 0))

    def test_the_growing_wait_between_unanswered_wakes(self):
        folder = self.make_task()
        expected_waits = [(1, 180), (2, 360), (3, 720), (4, 1440)]
        entries = []
        for count, wait in expected_waits:
            entries.append((count * 10, "woken"))
            self.write_runs(folder, entries)
            state = runs.Runs(folder)
            self.assertEqual(state.unanswered, count)
            self.assertTrue(state.resting(T0 + count * 10 + wait - 1))
            self.assertFalse(state.resting(T0 + count * 10 + wait))

        # In next_run: it waits while the wakes rest, and then wakes again.
        self.write_runs(folder, [(0, "woken"), (180, "woken")])
        with mock.patch.object(config, "now_utc", return_value=at(539)):
            task_id, reason = runs.next_run(self.root, T0 + 539)
        self.assertIsNone(task_id)
        self.assertEqual(reason, "no agent has answered the last 2 wakes: the next one waits")
        with mock.patch.object(config, "now_utc", return_value=at(540)):
            task_id, number = runs.next_run(self.root, T0 + 540)
        self.assertEqual((task_id, number), ("task-one", 3))


class OverAndSettleTests(RunsCase):
    def test_the_run_limit(self):
        folder = self.make_task()
        # 5 runs over -> not over yet, gets a 6th wake.
        self.write_runs(folder, [(0, "woken"), (1, "started")] * 5)
        self.touch(folder, 1)
        self.assertIsNone(runs.why_over(folder, T0 + 1000))

        # 6 runs still working -> not over while working.
        self.write_runs(folder, [(0, "woken"), (1, "started")] * runs.MAX_RUNS)
        self.touch(folder, 1)
        self.assertIsNone(runs.why_over(folder, T0 + 100))

        # 6 runs and over -> failed.
        self.assertEqual(runs.why_over(folder, T0 + 1000),
                         ("failed", f"its {runs.MAX_RUNS} runs were over before it was finished"))
        runs.settle(self.root, T0 + 1000)
        self.assertFalse(folder.exists())
        self.assertEqual((self.root / "failed" / "task-one" / "status").read_text(), "failed\n")

    def test_deadline_in_inbox_and_in_claimed(self):
        # Inbox task: not expired before deadline, expired at/after deadline.
        inbox_task = self.make_task("task-inbox", where="inbox", deadline=iso_at(100))
        runs.settle(self.root, T0 + 99)
        self.assertTrue(inbox_task.exists())
        runs.settle(self.root, T0 + 100)
        self.assertFalse(inbox_task.exists())
        self.assertEqual((self.root / "failed" / "task-inbox" / "status").read_text(), "expired\n")
        self.assertIn("its deadline passed before the worker could start it",
                      (self.root / "failed" / "task-inbox" / "result.md").read_text())

        # Claimed task: stays while working even past deadline, fails once run is over.
        claimed = self.make_task("task-claimed", where="claimed", deadline=iso_at(100))
        self.write_runs(claimed, [(0, "woken"), (0, "started")])
        self.touch(claimed, 0)
        runs.settle(self.root, T0 + 200)
        self.assertTrue(claimed.exists(), "still working: do not cut it off")
        runs.settle(self.root, T0 + runs.RUN_OVER)
        self.assertFalse(claimed.exists())
        self.assertEqual((self.root / "failed" / "task-claimed" / "status").read_text(), "failed\n")
        self.assertIn("its deadline passed before it was finished",
                      (self.root / "failed" / "task-claimed" / "result.md").read_text())

        # Claimed task with no deadline never expires.
        no_due = self.make_task("task-open", where="claimed", deadline=None)
        self.write_runs(no_due, [(0, "woken"), (0, "started")])
        self.touch(no_due, 0)
        self.assertIsNone(runs.why_over(no_due, T0 + 100000))

    def test_a_cancelled_task_whose_run_is_over_moves_to_done(self):
        folder = self.make_task("task-cancel", where="claimed")
        self.write_runs(folder, [(0, "woken"), (0, "started")])
        self.touch(folder, 0)
        (folder / "cancel").write_text("cancel requested\n")
        # While working, cancel waits for the agent.
        self.assertIsNone(runs.why_over(folder, T0 + 100))
        # Once the run is over, settle ends it as cancelled in done/.
        self.assertEqual(runs.why_over(folder, T0 + runs.RUN_OVER), ("cancelled", "it was cancelled"))
        runs.settle(self.root, T0 + runs.RUN_OVER)
        self.assertFalse(folder.exists())
        self.assertEqual((self.root / "done" / "task-cancel" / "status").read_text(), "cancelled\n")
        self.assertIn("it was cancelled", (self.root / "done" / "task-cancel" / "result.md").read_text())

    def test_what_end_writes_and_where_it_moves(self):
        folder = self.make_task("task-end", where="claimed")
        self.write_runs(folder, [(0, "woken"), (10, "started"), (800, "woken")])
        (folder / "out" / "sub").mkdir(parents=True)
        (folder / "out" / "b.txt").write_bytes(b"bb")
        (folder / "out" / "sub" / "a.txt").write_bytes(b"a")
        (folder / "cancel").write_text("cancel requested\n")
        (folder / ".tmp").mkdir()
        (folder / ".tmp" / "half-a-file").write_bytes(b"x")
        runs.end(self.root, "claimed", "task-end", "failed", "its 6 runs were over before it was finished")
        moved = self.root / "failed" / "task-end"
        self.assertFalse(folder.exists())
        self.assertEqual((moved / "status").read_text(), "failed\n")
        self.assertEqual((moved / "result.md").read_text(), "\n".join([
            "muse-pool ended this task: its 6 runs were over before it was finished.",
            "",
            "Wakes: 2. Runs that started: 1. Files that came: 2.",
            "- out/b.txt",
            "- out/sub/a.txt",
            "",
        ]))
        self.assertEqual((moved / "out" / "b.txt").read_bytes(), b"bb")
        self.assertEqual(sorted(path.name for path in moved.iterdir()), ["in", "out", "result.md", "runs", "status", "task.md"])

        # A symlink in out/ does not stop end() from ending the task.
        bad = self.make_task("task-sym", where="claimed")
        (bad / "out").mkdir()
        os.symlink(self.home, bad / "out" / "link")
        runs.end(self.root, "claimed", "task-sym", "cancelled", "it was cancelled")
        moved_sym = self.root / "done" / "task-sym"
        self.assertIn("Files that came: 0.", (moved_sym / "result.md").read_text())


class NextRunAndStartTests(RunsCase):
    def test_one_task_at_a_time_and_oldest_first(self):
        self.assertEqual(runs.next_run(self.root, T0), (None, "no task is waiting"))
        # Three waiting tasks: oldest mtime first, then id on a tie.
        self.make_task("task-b", where="inbox", mtime=T0 - 20)
        self.make_task("task-c", where="inbox", mtime=T0 - 30)
        self.make_task("task-a", where="inbox", mtime=T0 - 30)
        with mock.patch.object(config, "now_utc", return_value=BASE):
            self.assertEqual(runs.next_run(self.root, T0), ("task-a", 1))
        self.assertTrue((self.root / "claimed" / "task-a").is_dir())
        self.assertFalse((self.root / "inbox" / "task-a").exists())

        # While task-a is starting, task-c and task-b wait.
        self.assertEqual(runs.next_run(self.root, T0 + 10), (None, "a task is being worked on"))

        # Start task-a: still working, other tasks wait.
        with mock.patch.object(config, "now_utc", return_value=at(20)):
            run_no, cut = runs.start(self.root / "claimed" / "task-a", "1")
        self.assertEqual((run_no, cut), (1, T0 + 20 + runs.RUN_LIMIT - 60))
        self.touch(self.root / "claimed" / "task-a", 20)
        self.assertEqual(runs.next_run(self.root, T0 + 300), (None, "a task is being worked on"))

        # Once task-a's run is over, task-a itself gets wake 2 (not task-c).
        with mock.patch.object(config, "now_utc", return_value=at(1000)):
            self.assertEqual(runs.next_run(self.root, T0 + 1000), ("task-a", 2))

        # Cancel task-a and let the wake expire: settle ends task-a, and task-c (oldest remaining) runs next.
        (self.root / "claimed" / "task-a" / "cancel").write_text("")
        with mock.patch.object(config, "now_utc", return_value=at(1200)):
            self.assertEqual(runs.next_run(self.root, T0 + 1200), ("task-c", 1))
        self.assertTrue((self.root / "done" / "task-a").is_dir())

    def test_the_number_check_in_start_and_repeated_claim_adds_no_run(self):
        folder = self.make_task("task-one", where="claimed")
        self.write_runs(folder, [(0, "woken"), (200, "woken")])
        for bad in ("1", "3", "0", "02", "two", ""):
            with self.subTest(number=bad):
                with self.assertRaisesRegex(paths.Refused, "another agent was woken"):
                    runs.start(folder, bad)
        with mock.patch.object(config, "now_utc", return_value=at(210)):
            first = runs.start(folder, "2")
        self.assertEqual(first, (1, T0 + 210 + runs.RUN_LIMIT - 60))
        lines_after_first = (folder / "runs").read_text().splitlines()
        self.assertEqual(len(lines_after_first), 3)

        # Claiming again with the same wake number adds no run and no line.
        with mock.patch.object(config, "now_utc", return_value=at(250)):
            again = runs.start(folder, "2")
        self.assertEqual(again, first)
        self.assertEqual((folder / "runs").read_text().splitlines(), lines_after_first)
        self.assertEqual(runs.Runs(folder).count, 1)

    def test_a_task_that_disappears_in_the_middle(self):
        # In waiting(): a task whose task.md disappears is skipped.
        vanishing = self.make_task("task-gone", where="inbox", mtime=T0 - 10)
        self.make_task("task-stay", where="inbox", mtime=T0)
        (vanishing / "task.md").unlink()
        self.assertEqual(runs.waiting(self.root), ["task-stay"])

        # In settle(): an OSError on one task does not stop settling another.
        self.make_task("task-a", where="inbox", deadline=iso_at(10))
        self.make_task("task-b", where="inbox", deadline=iso_at(10))
        real_end = runs.end
        calls = []

        def flaky_end(root, place, task_id, status, reason):
            calls.append(task_id)
            if task_id == "task-a":
                raise FileNotFoundError("taken back")
            return real_end(root, place, task_id, status, reason)

        with mock.patch.object(runs, "end", flaky_end):
            runs.settle(self.root, T0 + 100)
        self.assertEqual(calls, ["task-a", "task-b"])
        self.assertTrue((self.root / "failed" / "task-b").is_dir())


if __name__ == "__main__":
    unittest.main()
