"""The producer side's tests: which worker can take a task, the round robin, submit, status, wait, fetch, cancel and init.

    python3 -m unittest discover -s tests -v

A gate worker's side of a task is done with the real gate (`self.gate`). Mail workers are tested in tests/test_mail.py.
"""
import hashlib
import json
import os
import shutil
import stat
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import PEM_HEAD, PEM_TAIL, PoolTestCase, config, fake_key, gate, mail_entry, paths, pool, runs

NOW = datetime(2026, 1, 15, 5, 11, 2, tzinfo=timezone.utc)


class Clock:
    """A clock and a sleep that agree: sleeping moves the clock, and nothing really waits."""

    def __init__(self, on_sleep=None):
        self.now, self.sleeps, self.on_sleep = 0.0, [], on_sleep

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep(len(self.sleeps))


def write_runs(folder, entries):
    """Write `runs` lines [(datetime_utc, word), ...]."""
    lines = [f"{config.iso(moment)} {word}" for moment, word in entries]
    (folder / "runs").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


class SmallThingsTests(PoolTestCase):
    def test_display_path(self):
        self.assertEqual(pool.display_path(self.home / "a" / "b"), "~/a/b")
        self.assertEqual(pool.display_path(self.home), "~")
        self.assertEqual(pool.display_path(self.home / "a" / ".." / "b"), "~/b")
        self.assertEqual(pool.display_path("/opt/queue"), "/opt/queue")

    def test_ages_and_percents(self):
        self.assertEqual([pool.fmt_age(seconds) for seconds in (0, 45, 89, 120, 3600, 10800, 100000, 259200)],
                         ["0s", "45s", "89s", "2m", "60m", "3h", "28h", "3d"])
        self.assertEqual([pool.fmt_percent(value) for value in (30, 30.0, 17.5, 0)], ["30%", "30%", "17.5%", "0%"])

    def test_yaml_scalars_are_plain_only_when_safe(self):
        self.assertEqual(pool.yaml_scalar("~/a/b-c_d.e"), "~/a/b-c_d.e")
        self.assertEqual(pool.yaml_scalar("a b"), '"a b"')
        self.assertEqual(pool.yaml_scalar("x: y # z"), '"x: y # z"')
        self.assertEqual(pool.yaml_scalar('say "hi"'), '"say \\"hi\\""')

    def test_front_matter_is_read_from_the_top_of_a_file(self):
        path = self.file("t.md", "---\nid: task-one\nstatus: 'blocked'\ndeadline: 2026-01-15T05:11:02Z\n---\nbody: not this\n")
        self.assertEqual(pool.read_front_matter(path), {"id": "task-one", "status": "blocked", "deadline": "2026-01-15T05:11:02Z"})
        for text in ("no fence\nid: x\n", "---\nid: x\nno closing fence\n", "", "\n---\nid: x\n---\n"):
            self.assertEqual(pool.read_front_matter(self.file("u.md", text)), {}, repr(text))
        self.assertEqual(pool.read_front_matter(self.home / "missing.md"), {})
        self.assertEqual(pool.read_front_matter(self.file("w.md", "---\r\nstatus: done\r\n---\r\n")), {"status": "done"})
        os.symlink(path, self.home / "link.md")
        self.assertEqual(pool.read_front_matter(self.home / "link.md"), {}, "a symlink is not read")

    def test_front_matter_finds_the_deadline_of_a_task_file_larger_than_8_kib(self):
        body = "Long task instructions. " * 1000           # ~24 KiB, well over 8192 bytes
        path = self.file("big.md", f"---\nid: task-big\ndeadline: 2026-01-15T09:00:00Z\n---\n\n{body}\n")
        self.assertGreater(os.path.getsize(path), 8192)
        self.assertEqual(pool.read_front_matter(path), {"id": "task-big", "deadline": "2026-01-15T09:00:00Z"})


class InspectTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1", "muse-2")

    def view(self, name="muse-1"):
        return pool.inspect(self.worker(name))

    def test_a_worker_that_polled_just_now_can_take_a_task(self):
        self.alive("muse-1")
        view = self.view()
        self.assertEqual((view["usable"], view["state"], view["waiting"], view["claimed"]), (True, "ok", 0, 0))
        self.assertLess(view["heartbeat_age"], 5)

    def test_the_heartbeat_is_good_for_5_minutes(self):
        for age, usable in ((0, True), (299, True), (300, True), (301, False), (3600, False)):
            self.alive("muse-1", age=age)
            self.assertEqual(self.view()["usable"], usable, age)
        self.assertEqual(self.view()["why_not"], "no heartbeat for 60m")

    def test_no_heartbeat_or_one_that_cannot_be_trusted_is_no_heartbeat(self):
        self.assertEqual(self.view()["why_not"], "no heartbeat")
        root = self.worker("muse-1").root
        for text in ("hello", "2026-01-15T05:11:02Z maybe", "", "\x00\x01", "2026-01-15T05:11:02Z", "a b c"):
            (root / ".alive").write_text(text)
            self.assertEqual(self.view()["why_not"], "no heartbeat", repr(text))
        (root / ".alive").write_text(f"{config.iso(config.now_utc() + timedelta(hours=1))} ok\n")
        self.assertEqual(self.view()["why_not"], "no heartbeat", "a heartbeat from the future says nothing")
        (root / ".alive").unlink()
        victim = self.file("victim", f"{config.iso()} ok\n")
        os.symlink(victim, root / ".alive")
        self.assertEqual(self.view()["why_not"], "no heartbeat", "a symlink is not read")

    def test_stopped_by_the_heartbeat_or_by_a_stop_file(self):
        self.alive("muse-1", state="stopped")
        self.assertEqual(self.view()["why_not"], "stopped (its STOP file is there)")
        self.alive("muse-1")
        self.assertTrue(self.view()["usable"])
        (self.worker("muse-1").root / "STOP").write_text("")
        self.assertFalse(self.view()["usable"])

    def test_a_worker_that_is_turned_off_or_has_no_queue_cannot_take_a_task(self):
        self.alive("muse-1")
        self.settings({"name": "muse-1", "enabled": False}, "muse-2")
        self.assertEqual(self.view()["why_not"], "turned off in the settings")
        self.settings("muse-1", "muse-2")
        os.rmdir(self.worker("muse-1").root / "tmp")
        view = self.view()
        self.assertEqual(view["why_not"], "its queue folders are missing (run: muse-task init muse-1)")
        self.assertEqual((view["waiting"], view["claimed"]), (None, None))

    def test_ignored_wakes_passes_over_a_worker_whose_agent_did_not_start(self):
        worker = self.worker("muse-1")
        self.alive("muse-1")
        self.assertEqual(pool.ignored_wakes(worker), 0)
        folder = self.put_task("muse-1", "task-one", where="claimed")

        # One unanswered wake may still be starting: usable.
        write_runs(folder, [(NOW, "woken")])
        self.assertEqual(pool.ignored_wakes(worker), 0)
        self.assertTrue(self.view()["usable"])

        # Two unanswered wakes: passed over.
        write_runs(folder, [(NOW, "woken"), (NOW + timedelta(minutes=3), "woken")])
        self.assertEqual(pool.ignored_wakes(worker), 2)
        view = self.view()
        self.assertEqual((view["usable"], view["why_not"]), (False, "its agent did not start after 2 wakes"))

        # Three unanswered wakes: reports 3.
        write_runs(folder, [(NOW, "woken"), (NOW + timedelta(minutes=3), "woken"), (NOW + timedelta(minutes=9), "woken")])
        self.assertEqual(pool.ignored_wakes(worker), 3)
        self.assertEqual(self.view()["why_not"], "its agent did not start after 3 wakes")

        # Once the agent starts, ignored_wakes drops back to 0.
        write_runs(folder, [(NOW, "woken"), (NOW + timedelta(minutes=3), "woken"), (NOW + timedelta(minutes=4), "started")])
        self.assertEqual(pool.ignored_wakes(worker), 0)
        self.assertTrue(self.view()["usable"])

    def test_the_queue_counts_gate_task_folders_only(self):
        self.put_task("muse-1", "task-a")
        self.put_task("muse-1", "task-b")
        self.put_task("muse-1", "task-c", where="claimed")
        (self.worker("muse-1").root / "inbox" / "README").write_text("x")
        (self.worker("muse-1").root / "inbox" / "Not_An_Id").mkdir()
        self.alive("muse-1")
        self.assertEqual((self.view()["waiting"], self.view()["claimed"]), (2, 1))


class AllowanceTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1")
        self.root = self.worker("muse-1").root

    def judge(self):
        report = pool.read_report(self.root, config.now_utc())
        return pool.judge_allowance(report)

    def test_no_report(self):
        self.assertEqual(self.judge(), ("none", "no allowance report"))

    def test_a_fresh_true_report_under_95_percent_is_good(self):
        self.report("muse-1", weekly_used_percent=30)
        self.assertEqual(self.judge(), ("good", "30% of the weekly allowance used"))
        for value, kind in ((0, "good"), (94.9, "good"), (95, "bad"), (100, "bad"), (250, "bad")):
            self.report("muse-1", weekly_used_percent=value)
            self.assertEqual(self.judge()[0], kind, value)
        self.assertEqual(self.judge(), ("bad", "250% of the weekly allowance is used"))

    def test_an_old_report_counts_as_none_and_does_not_block_the_only_worker(self):
        for age, kind in ((0, "good"), (599, "good"), (600, "good"), (601, "none"), (7200, "none")):
            self.report("muse-1", age=age)
            self.assertEqual(self.judge()[0], kind, age)
        self.assertEqual(self.judge(), ("none", "the allowance report is 2h old"))
        self.alive("muse-1")
        view = pool.decide([pool.inspect(self.worker("muse-1"))])[0]
        self.assertTrue(view["eligible"])
        self.assertIn("2h old", view["reason"])

    def test_a_failed_or_missing_percentage_report_counts_as_none_and_is_cleaned(self):
        self.report("muse-1", ok=False, error="the allowance text could not be read", weekly_used_percent=None)
        self.assertEqual(self.judge(), ("none", "the allowance text could not be read"))
        self.report("muse-1", ok=False, error="line one\nline two\x1b[31m " + "x" * 300)
        kind, note = self.judge()
        self.assertEqual(kind, "none")
        self.assertNotIn("\n", note)
        self.assertNotIn("\x1b", note)
        self.assertLess(len(note), 160)
        self.report("muse-1", ok=False, error=None, weekly_used_percent=None)
        self.assertEqual(self.judge(), ("none", "the allowance report has no weekly percentage"))
        self.report("muse-1", weekly_used_percent=None)
        self.assertEqual(self.judge(), ("none", "the allowance report has no weekly percentage"))

    def test_a_malformed_or_symlinked_report_counts_as_none_and_does_not_block_the_only_worker(self):
        good = {"checked_at": config.iso(), "weekly_used_percent": 30, "weekly_resets_at": None, "extra_used_percent": None,
                "ok": True, "error": None, "worker": "muse-1"}
        cases = {
            "not JSON": ("{nope", "not JSON"),
            "NaN": (json.dumps(good).replace("30", "NaN"), "not JSON"),
            "an array": ("[]", "not a JSON object"),
            "no time": (json.dumps({**good, "checked_at": None}), "checked_at"),
            "a bad time": (json.dumps({**good, "checked_at": "2026-01-15 05:11:02"}), "checked_at"),
            "the future": (json.dumps({**good, "checked_at": config.iso(config.now_utc() + timedelta(hours=1))}), "future"),
            "ok as text": (json.dumps({**good, "ok": "true"}), "ok is not true or false"),
            "percent as text": (json.dumps({**good, "weekly_used_percent": "30"}), "not a percentage"),
            "percent as bool": (json.dumps({**good, "weekly_used_percent": True}), "not a percentage"),
            "percent too big": (json.dumps({**good, "extra_used_percent": 5000}), "not a percentage"),
            "a bad reset": (json.dumps({**good, "weekly_resets_at": "soon"}), "weekly_resets_at"),
            "too long": (json.dumps(good) + " " * 5000, "too long"),
        }
        self.alive("muse-1")
        for label, (text, word) in cases.items():
            with self.subTest(label):
                (self.root / "status.json").write_text(text)
                kind, note = self.judge()
                self.assertEqual(kind, "none")
                self.assertIn(word, note)
                self.assertTrue(pool.decide([pool.inspect(self.worker("muse-1"))])[0]["eligible"])

        (self.root / "status.json").unlink()
        victim = self.file("victim.json", json.dumps({"checked_at": config.iso(), "ok": True, "weekly_used_percent": 1}))
        os.symlink(victim, self.root / "status.json")
        self.assertEqual(self.judge()[0], "none")

    def test_the_reset_time_is_kept_for_display(self):
        self.report("muse-1", weekly_resets_at="2026-01-18T00:00:00Z")
        self.assertEqual(pool.read_report(self.root, config.now_utc())["weekly_resets_at"], "2026-01-18T00:00:00Z")


class DecideAndPickTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1", "muse-2", "muse-3")

    def views(self):
        return pool.decide([pool.inspect(worker) for worker in config.load_settings()])

    def eligible(self):
        return [view["name"] for view in self.views() if view["eligible"]]

    def test_workers_with_a_good_report_are_all_eligible(self):
        for name in ("muse-1", "muse-2", "muse-3"):
            self.ready(name)
        self.assertEqual(self.eligible(), ["muse-1", "muse-2", "muse-3"])

    def test_a_worker_with_no_report_or_old_report_waits_while_one_with_a_good_report_can_take_the_task(self):
        self.ready("muse-1")
        self.alive("muse-2")
        self.ready("muse-3", age=pool.STATUS_MAX + 60)
        views = self.views()
        self.assertEqual([view["eligible"] for view in views], [True, False, False])
        self.assertIn("a worker that reports one can take the task", views[1]["reason"])
        self.assertIn("a worker that reports one can take the task", views[2]["reason"])

    def test_a_worker_with_no_report_or_old_report_is_used_when_no_reporting_worker_can(self):
        self.ready("muse-1", weekly_used_percent=96)
        self.alive("muse-2")
        self.ready("muse-3", age=pool.STATUS_MAX + 60)
        self.assertEqual(self.eligible(), ["muse-2", "muse-3"])

    def test_a_good_report_on_a_worker_that_is_not_running_does_not_hold_the_others_back(self):
        self.ready("muse-1")
        self.alive("muse-1", age=900)
        self.alive("muse-2")
        self.assertEqual(self.eligible(), ["muse-2"])

    def test_a_stopped_worker_and_a_worker_over_95_percent_are_not_eligible_and_say_why(self):
        self.ready("muse-1")
        (self.worker("muse-1").root / "STOP").write_text("")
        self.ready("muse-2", weekly_used_percent=99)
        self.ready("muse-3")
        views = self.views()
        self.assertEqual(self.eligible(), ["muse-3"])
        self.assertEqual(views[0]["reason"], "stopped (its STOP file is there)")
        self.assertEqual(views[1]["reason"], "99% of the weekly allowance is used")

    def test_pick_goes_round_in_the_order_of_the_settings_file(self):
        for name in ("muse-1", "muse-2", "muse-3"):
            self.ready(name)
        views = self.views()
        order, last = [], None
        for _ in range(7):
            last = pool.pick(views, last)["name"]
            order.append(last)
        self.assertEqual(order, ["muse-1", "muse-2", "muse-3", "muse-1", "muse-2", "muse-3", "muse-1"])

    def test_pick_skips_a_worker_that_cannot_take_the_task_and_comes_back_to_it_later(self):
        for name in ("muse-1", "muse-2", "muse-3"):
            self.ready(name)
        self.alive("muse-2", state="stopped")
        views = self.views()
        self.assertEqual([pool.pick(views, last)["name"] for last in (None, "muse-1", "muse-3")], ["muse-1", "muse-3", "muse-1"])
        self.alive("muse-2")
        self.assertEqual(pool.pick(self.views(), "muse-1")["name"], "muse-2")

    def test_pick_starts_at_the_first_when_the_last_one_is_not_in_the_pool(self):
        self.ready("muse-1")
        self.ready("muse-2")
        self.assertEqual(pool.pick(self.views(), "muse-gone")["name"], "muse-1")

    def test_pick_with_one_eligible_worker_keeps_choosing_it(self):
        self.ready("muse-2")
        views = self.views()
        self.assertEqual([pool.pick(views, last)["name"] for last in (None, "muse-2", "muse-1")], ["muse-2"] * 3)

    def test_no_worker_that_can_take_a_task_is_an_error_that_says_why_for_each(self):
        with self.assertRaises(pool.NoWorker) as caught:
            pool.pick(self.views(), None)
        message = str(caught.exception)
        for name in ("muse-1", "muse-2", "muse-3"):
            self.assertIn(f"{name}: no heartbeat", message)


class SubmitGateTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1", "muse-2", "muse-3")
        self.ready("muse-1")
        self.ready("muse-2")
        self.ready("muse-3")
        self.root = self.worker("muse-1").root

    def submit(self, text="Make the thing.\n", **more):
        more.setdefault("worker_name", "muse-1")
        if "now" in more:
            for name in ("muse-1", "muse-2", "muse-3"):
                self.ready(name, at=more["now"])
        return pool.submit(config.load_settings(), text, **more)

    def task_text(self, done, name=None):
        root = self.worker(name or done["worker"]).root
        return (root / "inbox" / done["id"] / "task.md").read_text(encoding="utf-8")

    def nothing_was_made(self):
        for name in ("muse-1", "muse-2", "muse-3"):
            root = self.worker(name).root
            for folder in ("inbox", "tmp"):
                self.assertEqual(list((root / folder).iterdir()), [], f"{name}/{folder}")

    def test_a_task_is_a_folder_with_task_md_and_the_inputs(self):
        inputs = [str(self.file("one.txt", b"1")), str(self.file("folder/two.bin", b"\x00\x02")), str(self.file("folder/sub/three", b"3"))]
        done = self.submit(inputs=[inputs[0], str(self.home / "folder")])
        self.assertEqual(done["worker"], "muse-1")
        folder = self.root / "inbox" / done["id"]
        self.assertEqual(self.tree(folder), ["in", "in/folder", "in/folder/sub", "in/folder/sub/three", "in/folder/two.bin",
                                             "in/one.txt", "task.md"])
        self.assertEqual((folder / "in" / "folder" / "two.bin").read_bytes(), b"\x00\x02")
        self.assertEqual(os.listdir(self.root / "tmp"), [], "the build folder is gone")
        for source in inputs:
            self.assertTrue(os.path.exists(source), "inputs are copied, never moved")

    def test_the_gate_task_file_holds_front_matter_and_instructions_without_mail_allowance_request(self):
        done = self.submit("First line.\n\nSecond line.\n\n\n", now=NOW, title='He said "hi" ✓', created_by="a-script")
        self.assertEqual(self.task_text(done), "\n".join([
            "---", f"id: {done['id']}", "created_by: a-script", "created_at: 2026-01-15T05:11:02Z",
            "deadline: 2026-01-15T07:11:02Z", 'title: "He said \\"hi\\" ✓"', "---", "", "First line.", "", "Second line.", ""]))

    def test_no_title_means_no_title_line_and_instructions_get_a_final_newline(self):
        done = self.submit("no newline at the end", now=NOW)
        text = self.task_text(done)
        self.assertNotIn("title:", text)
        self.assertTrue(text.endswith("---\n\nno newline at the end\n"))

    def test_modes_are_private(self):
        done = self.submit(inputs=[str(self.file("a/b.txt"))])
        folder = self.root / "inbox" / done["id"]
        self.assertEqual(stat.S_IMODE(os.stat(folder).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(folder / "task.md").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(folder / "in" / "b.txt").st_mode), 0o600)

    def test_the_gate_can_serve_what_submit_made(self):
        data = os.urandom(3000) * 400
        done = self.submit(inputs=[str(self.file("big.bin", data)), str(self.file("d/x y.txt", b"spaces"))], title="Round trip")
        with mock.patch.object(gate, "WATCH_SECONDS", 0):
            watch = self.gate("watch", worker="muse-1")
        self.assertEqual(watch.lines[0][:6], "wake: ")
        run = self.gate(f"claim {done['id']} 1", worker="muse-1")
        self.assertEqual(run.code, 0, run.err)
        self.assertIn(f"in/big.bin\t{len(data)} bytes\tsha256 {hashlib.sha256(data).hexdigest()}", run.lines)
        self.assertEqual(self.gate(f"get {done['id']} in/big.bin", worker="muse-1").out, data)

    def test_ids_are_made_up_in_a_known_shape_and_do_not_repeat(self):
        ids = {self.submit(now=NOW)["id"] for _ in range(20)}
        self.assertEqual(len(ids), 20)
        for task_id in ids:
            self.assertRegex(task_id, r"^task-20260115-051102-[0-9a-f]{6}$")

    def test_an_id_that_is_given_is_checked_and_must_be_new_everywhere(self):
        self.assertEqual(self.submit(task_id="my-task")["id"], "my-task")
        for bad in ("My-Task", "ab", "a" * 65, "my task", "../x"):
            with self.subTest(task_id=bad):
                with self.assertRaises(paths.Refused):
                    self.submit(task_id=bad)
        for place in ("inbox", "claimed", "done", "failed", "tmp"):
            self.worker("muse-3").root.joinpath(place, f"in-{place}").mkdir()
            with self.assertRaisesRegex(paths.Refused, "exists already"):
                self.submit(task_id=f"in-{place}")

    def test_deadlines(self):
        cases = {"90m": "2026-01-15T06:41:02Z", "2h": "2026-01-15T07:11:02Z", "1d": "2026-01-16T05:11:02Z", "1d2h": "2026-01-16T07:11:02Z",
                 "1h30m": "2026-01-15T06:41:02Z", "30s": "2026-01-15T05:11:32Z", " 2h ": "2026-01-15T07:11:02Z",
                 "2026-01-15T09:00:00Z": "2026-01-15T09:00:00Z"}
        for given, expected in cases.items():
            with self.subTest(deadline=given):
                text = self.task_text(self.submit(now=NOW, deadline=given))
                self.assertIn(f"deadline: {expected}\n", text)
        before = sorted(os.listdir(self.root / "inbox"))
        for bad in ("", "2", "2H", "-5m", "0m", "soon", "2 h", "1d 2h", "2026-01-15T05:11:02Z", "2026-01-14T05:00:00Z",
                    "2026-01-15T09:00:00", "2026-01-15T09:00:00+00:00", "999999999999d", "1.5h"):
            with self.subTest(deadline=bad):
                with self.assertRaises(paths.Refused):
                    self.submit(now=NOW, deadline=bad)
        self.assertEqual(sorted(os.listdir(self.root / "inbox")), before, "a refused deadline makes no task")
        self.assertEqual(os.listdir(self.root / "tmp"), [])

    def test_instructions_title_and_created_by_that_are_refused(self):
        too_long = "x" * config.MAX_TEXT
        for label, more in (("empty", dict(text="")), ("blank", dict(text=" \n\n")), ("NUL", dict(text="a\x00b")),
                            ("over 1 MiB", dict(text=too_long)), ("empty title", dict(title="  ")),
                            ("long title", dict(title="t" * 121)), ("title with a newline", dict(title="a\nb")),
                            ("created-by with a newline", dict(created_by="a\nb")), ("empty created-by", dict(created_by="")),
                            ("long created-by", dict(created_by="a" * 81))):
            with self.subTest(label):
                more.setdefault("text", "Fine.\n")
                with self.assertRaises(paths.Refused):
                    self.submit(**more)
        self.nothing_was_made()

    def test_inputs_that_are_refused_leave_nothing_behind_and_do_not_move_the_turn(self):
        real = self.file("real.txt", b"x")
        os.symlink(real, self.home / "link.txt")
        (self.home / "dir").mkdir()
        os.symlink(real, self.home / "dir" / "inner-link")
        (self.home / "dir2").mkdir()
        os.mkfifo(self.home / "dir2" / "pipe")
        os.mkfifo(self.home / "pipe")
        self.file("a/same.txt")
        self.file("b/same.txt")
        cases = {
            "a symlink": [str(self.home / "link.txt")],
            "a folder with a symlink in it": [str(self.home / "dir")],
            "a folder with a pipe in it": [str(self.home / "dir2")],
            "a pipe": [str(self.home / "pipe")],
            "a path that is not there": [str(self.home / "missing")],
            "two inputs with one name": [str(self.home / "a" / "same.txt"), str(self.home / "b" / "same.txt")],
            "the root folder": ["/"],
            "a good one and a bad one": [str(real), str(self.home / "link.txt")],
        }
        for label, inputs in cases.items():
            with self.subTest(label):
                with self.assertRaises(paths.Refused):
                    self.submit(worker_name="auto", inputs=inputs)
        self.assertFalse((config.task_state_dir() / "state.json").exists(), "a refused task does not move the round robin")
        self.nothing_was_made()

    def test_inputs_over_1_gib_in_all_are_refused(self):
        with mock.patch.object(pool, "MAX_INPUTS", 5):
            with self.assertRaisesRegex(paths.Refused, "over 1 GiB"):
                self.submit(inputs=[str(self.file("a", b"123")), str(self.file("b", b"456"))])
            self.submit(inputs=[str(self.file("c", b"12345"))])

    def test_more_than_1000_input_files_are_refused(self):
        for number in range(4):
            self.file(f"many/f{number}", b"x")
        with mock.patch.object(pool, "MAX_FILES", 3):
            with self.assertRaisesRegex(paths.Refused, "more than 3"):
                self.submit(inputs=[str(self.home / "many")])
            self.assertEqual(self.tree(self.root / "inbox"), [], "the refused task left nothing")
            self.submit(inputs=[str(self.home / "many" / "f0"), str(self.home / "many" / "f1"), str(self.home / "many" / "f2")])

    def test_a_tilde_in_an_input_means_the_home_folder_and_a_hidden_file_is_copied(self):
        self.file("proj/.hidden", b"h")
        done = self.submit(inputs=["~/proj"])
        self.assertEqual((self.root / "inbox" / done["id"] / "in" / "proj" / ".hidden").read_bytes(), b"h")

    def test_an_empty_folder_as_input_adds_no_files(self):
        (self.home / "empty").mkdir()
        done = self.submit(inputs=[str(self.home / "empty")])
        self.assertEqual(self.tree(self.root / "inbox" / done["id"] / "in"), [])

    def test_a_copy_that_fails_halfway_leaves_nothing(self):
        real_copy = pool.copy_file
        calls = []

        def flaky(source, destination):
            calls.append(destination)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return real_copy(source, destination)

        with mock.patch.object(pool, "copy_file", flaky):
            with self.assertRaises(OSError):
                self.submit(inputs=[str(self.file("one", b"1")), str(self.file("two", b"2"))])
        self.assertEqual(len(calls), 2)
        self.nothing_was_made()

    def test_a_name_that_is_chosen_must_be_able_to_take_the_task(self):
        with self.assertRaisesRegex(paths.Refused, "no worker is called"):
            self.submit(worker_name="muse-9")
        self.alive("muse-1", state="stopped")
        with self.assertRaisesRegex(paths.Refused, "muse-1 cannot take a task now: stopped"):
            self.submit(worker_name="muse-1")
        self.alive("muse-1", age=900)
        with self.assertRaisesRegex(paths.Refused, "no heartbeat for 15m"):
            self.submit(worker_name="muse-1")
        self.settings({"name": "muse-1", "enabled": False}, "muse-2", "muse-3")
        with self.assertRaisesRegex(paths.Refused, "turned off"):
            self.submit(worker_name="muse-1")
        self.nothing_was_made()

    def test_a_name_that_is_chosen_is_used_even_when_its_allowance_is_not_good_and_the_caller_is_told(self):
        self.report("muse-1", weekly_used_percent=99)
        done = self.submit(worker_name="muse-1")
        self.assertEqual(done["worker"], "muse-1")
        self.assertEqual(len(done["notes"]), 1)
        self.assertIn("99% of the weekly allowance is used", done["notes"][0])
        self.assertEqual(self.submit(worker_name="muse-2")["notes"], [])
        self.assertFalse((config.task_state_dir() / "state.json").exists(), "a chosen worker does not move the round robin")

    def test_auto_takes_the_workers_in_turn(self):
        names = [self.submit(worker_name="auto")["worker"] for _ in range(7)]
        self.assertEqual(names, ["muse-1", "muse-2", "muse-3", "muse-1", "muse-2", "muse-3", "muse-1"])
        self.assertEqual(json.loads((config.task_state_dir() / "state.json").read_text()), {"last": "muse-1"})

    def test_auto_skips_a_worker_that_stopped_and_goes_on_from_the_last_pick(self):
        self.assertEqual(self.submit(worker_name="auto")["worker"], "muse-1")
        self.alive("muse-2", state="stopped")
        self.assertEqual(self.submit(worker_name="auto")["worker"], "muse-3")
        self.assertEqual(self.submit(worker_name="auto")["worker"], "muse-1")

    def test_auto_with_nobody_able_is_an_error_and_makes_nothing(self):
        for name in ("muse-1", "muse-2", "muse-3"):
            self.alive(name, state="stopped")
        with self.assertRaises(pool.NoWorker):
            self.submit(worker_name="auto")
        self.nothing_was_made()

    def test_a_corrupt_state_file_is_ignored(self):
        folder = config.task_state_dir()
        folder.mkdir(parents=True)
        (folder / "state.json").write_text("{not json")
        self.assertEqual(self.submit(worker_name="auto")["worker"], "muse-1")
        (folder / "state.json").write_text(json.dumps({"last": ["muse-1"]}))
        self.assertEqual(self.submit(worker_name="auto")["worker"], "muse-1")

    def test_many_submits_at_once_still_go_round(self):
        picked, barrier = [], threading.Barrier(6)

        def run():
            barrier.wait()
            picked.append(self.submit(worker_name="auto")["worker"])

        threads = [threading.Thread(target=run) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(picked), ["muse-1", "muse-1", "muse-2", "muse-2", "muse-3", "muse-3"])

    def test_a_worker_with_no_queue_is_refused_when_named(self):
        self.alive("muse-1")
        os.rmdir(self.root / "tmp")
        with self.assertRaisesRegex(paths.Refused, "queue folders are missing"):
            self.submit(worker_name="muse-1")


class TaskStateTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.workers = config.load_settings()
        self.root = self.worker("muse-2").root

    def info(self, task_id="task-one", now=NOW):
        return pool.task_info(self.workers, task_id, now=now)

    def wake_and_claim(self, task_id="task-one"):
        with mock.patch.object(gate, "WATCH_SECONDS", 0):
            self.assertEqual(self.gate("watch").lines[0][:6], "wake: ")
        self.assertEqual(self.gate(f"claim {task_id} 1").code, 0)

    def test_a_gate_task_is_waiting_then_claimed_then_what_it_ended_with(self):
        self.alive("muse-2", at=NOW)
        self.put_task("muse-2", "task-one", text="---\nid: task-one\ndeadline: 2026-01-15T07:00:00Z\n---\nx\n")
        self.assertEqual(self.info(), {"id": "task-one", "worker": "muse-2", "kind": "gate", "state": "waiting",
                                       "deadline": "2026-01-15T07:00:00Z", "timed_out": False, "runs": 0})
        with mock.patch.object(config, "now_utc", return_value=NOW), mock.patch.object(time, "time", return_value=NOW.timestamp()):
            self.wake_and_claim("task-one")
        info = self.info()
        self.assertEqual((info["state"], info["runs"], info["cancel_requested"]), ("claimed", 1, False))
        self.assertLess(info["age"], 5)
        (self.root / "claimed" / "task-one" / "cancel").write_text("")
        self.assertTrue(self.info()["cancel_requested"])
        self.gate_finish("task-one blocked", b"needs approval")
        info = self.info()
        self.assertEqual((info["state"], info["runs"]), ("blocked", 1))

    def test_every_status_a_gate_task_can_end_with(self):
        for status in gate.AGENT_STATUSES:
            with self.subTest(status=status):
                self.put_task("muse-2", f"task-{status}", where="claimed")
                self.gate_finish(f"task-{status} {status}", b"r")
                self.assertEqual(self.info(f"task-{status}")["state"], status)
        for status in ("expired", "invalid"):
            with self.subTest(status=status):
                self.put_task("muse-2", f"task-{status}", where="claimed")
                runs.end(self.root, "claimed", f"task-{status}", status, "ended by gate")
                self.assertEqual(self.info(f"task-{status}")["state"], status)

    def test_task_info_settles_expired_tasks_by_itself(self):
        self.put_task("muse-2", "task-exp", text="---\nid: task-exp\ndeadline: 2026-01-15T06:00:00Z\n---\nx\n")
        self.assertEqual(self.info("task-exp", now=NOW)["state"], "waiting")
        self.assertEqual(self.info("task-exp", now=NOW + timedelta(hours=2))["state"], "expired")

    def test_notes_for_a_quiet_hook_and_for_an_agent_that_does_not_start(self):
        self.put_task("muse-2", "task-one", where="inbox")
        # No heartbeat at all.
        notes = self.info(now=NOW).get("notes", [])
        self.assertEqual(len(notes), 1)
        self.assertIn("muse-2 has no heartbeat", notes[0])
        self.assertIn("muse-task cancel", notes[0])

        # Stale heartbeat (> ALIVE_MAX = 5 minutes).
        self.alive("muse-2", age=360, at=NOW)
        notes = self.info(now=NOW).get("notes", [])
        self.assertEqual(len(notes), 1)
        self.assertIn("muse-2 has had no heartbeat for 6m", notes[0])

        # Fresh heartbeat (at or under ALIVE_MAX): no note.
        for age in (0, pool.ALIVE_MAX):
            self.alive("muse-2", age=age, at=NOW)
            self.assertNotIn("notes", self.info(now=NOW), age)

        # Agent did not start after 2 wakes (while hook heartbeat is fresh).
        folder = self.put_task("muse-2", "task-stuck", where="claimed")
        write_runs(folder, [(NOW - timedelta(minutes=4), "woken"), (NOW - timedelta(minutes=1), "woken")])
        self.alive("muse-2", age=10, at=NOW)
        notes = self.info("task-stuck", now=NOW).get("notes", [])
        self.assertEqual(len(notes), 1)
        self.assertIn("muse-2's agent did not start after 2 wakes", notes[0])
        self.assertIn("muse-task cancel", notes[0])

        # Ended tasks get no note even when the hook is quiet.
        self.alive("muse-2", age=3600, at=NOW)
        self.gate_finish("task-stuck done", b"r")
        self.assertNotIn("notes", self.info("task-stuck", now=NOW))

    def test_a_status_the_place_does_not_allow_is_not_believed(self):
        for place, word, expected in (("done", "failed", "done"), ("failed", "done", "failed"), ("done", "weird", "done"),
                                      ("failed", "", "failed"), ("done", None, "done"), ("failed", None, "failed")):
            with self.subTest(place=place, word=word):
                folder = self.put_task("muse-2", "task-x", where=place)
                if word is not None:
                    (folder / "status").write_text(word + "\n")
                self.assertEqual(self.info("task-x")["state"], expected)
                shutil.rmtree(folder)

    def test_an_unknown_task_and_a_bad_id(self):
        with self.assertRaises(pool.NotFound):
            self.info("task-none")
        with self.assertRaisesRegex(paths.Refused, "not a task id"):
            self.info("Bad Id")


class WaitTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.workers = config.load_settings()
        self.root = self.worker("muse-2").root
        self.put_task("muse-2", "task-one", text="---\nid: task-one\ndeadline: 2026-01-15T05:11:12Z\n---\nx\n")

    def test_an_ended_task_returns_at_once(self):
        with mock.patch.object(gate, "WATCH_SECONDS", 0), mock.patch.object(time, "time", return_value=NOW.timestamp()):
            self.gate("watch")
        self.gate("claim task-one 1")
        self.gate_finish("task-one done", b"r")
        clock = Clock()
        info = pool.wait(self.workers, "task-one", sleep=clock.sleep, clock=clock)
        self.assertEqual((info["state"], info["timed_out"], clock.sleeps), ("done", False, []))

    def test_it_looks_every_2_seconds_until_the_task_ends(self):
        def wake_claim():
            with mock.patch.object(gate, "WATCH_SECONDS", 0), mock.patch.object(time, "time", return_value=NOW.timestamp()):
                self.gate("watch")
            self.gate("claim task-one 1")

        steps = {1: wake_claim, 3: lambda: self.gate_finish("task-one blocked", b"r")}
        clock = Clock(on_sleep=lambda count: steps[count]() if count in steps else None)
        with mock.patch.object(config, "now_utc", return_value=NOW):
            info = pool.wait(self.workers, "task-one", sleep=clock.sleep, clock=clock, timeout=100)
        self.assertEqual((info["state"], clock.sleeps), ("blocked", [2, 2, 2]))

    def test_a_timeout_ends_the_wait_with_the_task_as_it_stands(self):
        clock = Clock()
        with mock.patch.object(config, "now_utc", return_value=NOW):
            info = pool.wait(self.workers, "task-one", timeout=5, sleep=clock.sleep, clock=clock)
        self.assertEqual((info["state"], info["timed_out"], clock.sleeps), ("waiting", True, [2, 2, 1]))
        clock = Clock()
        with mock.patch.object(config, "now_utc", return_value=NOW):
            info = pool.wait(self.workers, "task-one", timeout=0, sleep=clock.sleep, clock=clock)
        self.assertEqual((info["timed_out"], clock.sleeps), (True, []))

    def test_without_a_timeout_it_waits_for_deadline_plus_last_run_and_grace(self):
        clock = Clock()
        with mock.patch.object(config, "now_utc", return_value=NOW):
            info = pool.wait(self.workers, "task-one", sleep=clock.sleep, clock=clock)
        self.assertTrue(info["timed_out"])
        # 10 s to deadline + START_LIMIT (180) + RUN_OVER (660) + GRACE (60) = 910 s
        self.assertEqual(sum(clock.sleeps), 10 + runs.START_LIMIT + runs.RUN_OVER + pool.GRACE)

    def test_without_a_timeout_wait_settles_an_expired_task_on_its_own(self):
        clock = Clock()
        with mock.patch.object(config, "now_utc", side_effect=lambda: NOW + timedelta(seconds=clock())):
            info = pool.wait(self.workers, "task-one", sleep=clock.sleep, clock=clock)
        self.assertEqual((info["state"], info["timed_out"]), ("expired", False))
        self.assertEqual(sum(clock.sleeps), 10)

    def test_without_a_timeout_or_a_deadline_it_waits_2_hours(self):
        (self.root / "inbox" / "task-one" / "task.md").write_text("no front matter\n")
        clock = Clock()
        info = pool.wait(self.workers, "task-one", sleep=clock.sleep, clock=clock)
        self.assertTrue(info["timed_out"])
        self.assertEqual(sum(clock.sleeps), 7200)

    def test_wait_tells_the_quiet_hook_note_once_even_as_the_age_grows(self):
        self.alive("muse-2", age=360, at=NOW)
        told, clock = [], Clock()
        with mock.patch.object(config, "now_utc", side_effect=lambda: NOW + timedelta(seconds=clock())):
            # Use a task with no deadline so it doesn't settle while waiting.
            (self.root / "inbox" / "task-one" / "task.md").write_text("---\nid: task-one\n---\nx\n")
            info = pool.wait(self.workers, "task-one", timeout=180, sleep=clock.sleep, clock=clock, on_note=told.append)
        self.assertTrue(info["timed_out"])
        self.assertEqual(len(told), 1, told)
        self.assertIn("muse-2 has had no heartbeat for 6m", told[0])
        self.assertIn("muse-2 has had no heartbeat for 9m", info["notes"][0])

    def test_wait_gives_no_heartbeat_note_while_fresh_and_tells_once_if_it_goes_stale(self):
        (self.root / "inbox" / "task-one" / "task.md").write_text("---\nid: task-one\n---\nx\n")
        self.alive("muse-2", age=0, at=NOW)
        told, clock = [], Clock()
        with mock.patch.object(config, "now_utc", side_effect=lambda: NOW + timedelta(seconds=clock())):
            info = pool.wait(self.workers, "task-one", timeout=100, sleep=clock.sleep, clock=clock, on_note=told.append)
        self.assertEqual((info["timed_out"], told, info.get("notes")), (True, [], None))
        clock = Clock()
        with mock.patch.object(config, "now_utc", side_effect=lambda: NOW + timedelta(seconds=clock())):
            info = pool.wait(self.workers, "task-one", timeout=400, sleep=clock.sleep, clock=clock, on_note=told.append)
        self.assertEqual(len(told), 1, told)
        self.assertIn("muse-2 has had no heartbeat for 5m", told[0])

    def test_an_unknown_task_is_an_error(self):
        with self.assertRaises(pool.NotFound):
            pool.wait(self.workers, "task-none", timeout=1, sleep=lambda s: None)


class FetchTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.workers = config.load_settings()
        self.root = self.worker("muse-2").root
        self.dest = self.home / "fetched"

    def finished(self, task_id="task-one", status="done", outputs=None):
        self.put_task("muse-2", task_id, where="claimed")
        for relative, data in (outputs if outputs is not None else {"video.mp4": b"V" * 10, "notes/a.txt": b"a"}).items():
            self.assertEqual(self.gate_put(f"{task_id} out/{relative}", data).code, 0)
        if status in gate.AGENT_STATUSES:
            self.gate_finish(f"{task_id} {status}", b"The result.\n")
        else:
            runs.end(self.root, "claimed", task_id, status, "ended by gate")

    def fetch(self, task_id="task-one", to=None):
        return pool.fetch(self.workers, task_id, str(to or self.dest))

    def test_copies_the_result_and_every_output_file(self):
        self.finished()
        done = self.fetch()
        self.assertEqual((done["state"], done["files"], done["bytes"], done["result"]), ("done", 2, 11, True))
        self.assertEqual(self.tree(self.dest), ["out", "out/notes", "out/notes/a.txt", "out/video.mp4", "result.md"])
        self.assertEqual((self.dest / "result.md").read_bytes(), b"The result.\n")
        self.assertEqual((self.dest / "out" / "video.mp4").read_bytes(), b"V" * 10)
        self.assertTrue((self.root / "done" / "task-one" / "out" / "video.mp4").exists(), "the queue keeps its copy")

    def test_a_failed_task_has_a_result_too(self):
        self.finished(status="expired", outputs={})
        done = self.fetch()
        self.assertEqual((done["state"], done["files"]), ("expired", 0))
        self.assertEqual(self.tree(self.dest), ["result.md"])

    def test_a_task_that_has_not_ended_is_refused(self):
        self.put_task("muse-2", "task-one")
        with self.assertRaisesRegex(paths.Refused, "not ended: it is waiting"):
            self.fetch()
        self.assertFalse(self.dest.exists())

    def test_the_destination_must_be_new_or_an_empty_folder(self):
        self.finished()
        self.dest.mkdir()
        (self.dest / "keep.txt").write_text("keep")
        with self.assertRaisesRegex(paths.Refused, "not an empty folder"):
            self.fetch()
        self.assertEqual(self.tree(self.dest), ["keep.txt"])
        (self.dest / "keep.txt").unlink()
        self.assertEqual(self.fetch()["files"], 2, "an empty folder is fine")
        other = self.home / "a-file"
        other.write_text("x")
        with self.assertRaisesRegex(paths.Refused, "not an empty folder"):
            self.fetch(to=other)
        self.assertEqual(self.fetch(to=self.home / "deep" / "er" / "still")["files"], 2, "missing parents are made")

    def test_a_symlink_among_the_outputs_stops_the_fetch_before_anything_is_copied(self):
        self.finished()
        os.symlink(self.home, self.root / "done" / "task-one" / "out" / "planted")
        with self.assertRaisesRegex(paths.Refused, "symlink"):
            self.fetch()
        self.assertFalse(self.dest.exists())

    def test_a_symlinked_result_is_not_followed(self):
        self.finished()
        result = self.root / "done" / "task-one" / "result.md"
        victim = self.file("victim.txt", b"private")
        result.unlink()
        os.symlink(victim, result)
        done = self.fetch()
        self.assertFalse(done["result"])
        self.assertFalse((self.dest / "result.md").exists())


class CancelTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.workers = config.load_settings()
        self.root = self.worker("muse-2").root

    def test_a_waiting_gate_task_is_taken_back_and_cannot_be_claimed(self):
        self.put_task("muse-2", "task-one", inputs={"a": b"1"})
        done = pool.cancel(self.workers, "task-one")
        self.assertEqual((done["was"], done["result"], done["worker"]), ("waiting", "removed", "muse-2"))
        self.assertEqual(os.listdir(self.root / "inbox"), [])
        self.assertEqual(os.listdir(self.root / "tmp"), [], "nothing is left to clean up")
        self.assertEqual(self.gate("claim task-one 1").code, 2)

    def test_a_claimed_task_not_yet_started_or_whose_run_is_over_is_cancelled_at_once(self):
        # Woken, not started yet.
        folder = self.put_task("muse-2", "task-woken", where="claimed")
        write_runs(folder, [(config.now_utc(), "woken")])
        done = pool.cancel(self.workers, "task-woken")
        self.assertEqual((done["was"], done["result"]), ("claimed", "cancelled"))
        self.assertFalse(folder.exists())
        self.assertEqual((self.root / "done" / "task-woken" / "status").read_text(), "cancelled\n")

        # Started long ago and quiet (run is over).
        folder = self.put_task("muse-2", "task-over", where="claimed")
        old = config.now_utc() - timedelta(seconds=runs.RUN_OVER + 200)
        write_runs(folder, [(old, "woken"), (old, "started")])
        os.utime(folder / "task.md", (old.timestamp(), old.timestamp()))
        done = pool.cancel(self.workers, "task-over")
        self.assertEqual((done["was"], done["result"]), ("claimed", "cancelled"))
        self.assertFalse(folder.exists())
        self.assertEqual((self.root / "done" / "task-over" / "status").read_text(), "cancelled\n")

    def test_a_claimed_working_task_gets_a_cancel_marker_that_touch_and_put_show(self):
        folder = self.put_task("muse-2", "task-one", where="claimed")
        now = config.now_utc()
        write_runs(folder, [(now, "woken"), (now, "started")])
        done = pool.cancel(self.workers, "task-one")
        self.assertEqual((done["was"], done["result"]), ("claimed", "cancel requested"))
        self.assertTrue((folder / "cancel").is_file())
        self.assertEqual(self.gate("touch task-one").lines, ["cancel=yes"])
        self.assertIn("cancel=yes", self.gate_put("task-one out/a.txt", b"x").text)
        self.gate_finish("task-one cancelled", b"stopped")
        self.assertFalse((self.root / "done" / "task-one" / "cancel").exists())
        self.assertEqual(pool.task_info(self.workers, "task-one")["state"], "cancelled")

    def test_a_task_that_ended_or_is_unknown_is_refused(self):
        self.put_task("muse-2", "task-one", where="claimed")
        self.gate_finish("task-one done", b"r")
        with self.assertRaisesRegex(paths.Refused, "ended already: done"):
            pool.cancel(self.workers, "task-one")
        with self.assertRaises(pool.NotFound):
            pool.cancel(self.workers, "task-none")
        with self.assertRaises(paths.Refused):
            pool.cancel(self.workers, "Bad Id")

    def test_an_agent_that_starts_at_the_same_moment_gets_the_marker(self):
        """The task was only woken when the cancel began, and an agent claimed it before the cancel had the queue's lock."""
        folder = self.put_task("muse-2", "task-one", where="claimed")
        write_runs(folder, [(config.now_utc(), "woken")])
        done = []
        thread = threading.Thread(target=lambda: done.append(pool.cancel(self.workers, "task-one")))
        with runs.locked(self.root):
            thread.start()
            time.sleep(0.2)
            runs.note(folder, "started")
        thread.join(30)
        self.assertEqual((done[0]["was"], done[0]["result"]), ("claimed", "cancel requested"))
        self.assertTrue((folder / "cancel").is_file())

    def test_a_worker_that_claims_at_the_same_moment_is_handled(self):
        self.put_task("muse-2", "task-one", inputs={"a": b"1"})
        real_locate = pool.locate
        first = real_locate(self.workers, "task-one")
        calls = []

        def stale_then_real(workers, task_id):
            calls.append(task_id)
            if len(calls) == 1:
                with mock.patch.object(gate, "WATCH_SECONDS", 0):
                    self.gate("watch")
                self.gate("claim task-one 1")
                return first
            return real_locate(workers, task_id)

        with mock.patch.object(pool, "locate", stale_then_real):
            done = pool.cancel(self.workers, "task-one")
        self.assertEqual((done["was"], done["result"]), ("claimed", "cancel requested"))
        self.assertTrue((self.root / "claimed" / "task-one" / "cancel").is_file())


class InitTests(PoolTestCase):
    def init(self, name="muse-2", **more):
        more.setdefault("today", "2026-01-15")
        return pool.init_worker(name, **more)

    def test_a_new_worker_is_added_to_the_settings_and_gets_its_queue(self):
        done = self.init()
        root = self.home / "muse-pool" / "muse-2"
        self.assertTrue(done["added"])
        self.assertEqual(json.loads(config.settings_path().read_text()), {"workers": [{"name": "muse-2", "enabled": True}]})
        self.assertEqual(stat.S_IMODE(os.stat(config.settings_path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(config.settings_path().parent).st_mode), 0o700)
        for folder in config.QUEUE_FOLDERS:
            self.assertEqual(stat.S_IMODE(os.stat(root / folder).st_mode), 0o700, folder)
        self.assertEqual((done["line"], done["fingerprint"]), (None, None))

    def test_running_it_again_changes_nothing(self):
        self.init()
        before = config.settings_path().read_bytes()
        done = self.init()
        self.assertFalse(done["added"])
        self.assertEqual(config.settings_path().read_bytes(), before)

    def test_a_new_worker_joins_the_ones_that_are_there_and_keeps_their_entries(self):
        self.settings({"name": "muse-1", "note": "mine", "root": "~/q/one"})
        self.init("muse-2")
        data = json.loads(config.settings_path().read_text())
        self.assertEqual([entry["name"] for entry in data["workers"]], ["muse-1", "muse-2"])
        self.assertEqual(data["workers"][0], {"name": "muse-1", "note": "mine", "root": "~/q/one"})

    def test_what_is_given_must_agree_with_a_worker_that_is_listed(self):
        self.init("muse-1", kind="gate", root=str(self.home / "q"))
        before = config.settings_path().read_bytes()
        for more in (dict(kind="mail"), dict(root=str(self.home / "other"))):
            with self.subTest(more=more):
                with self.assertRaisesRegex(paths.Refused, "change the settings file"):
                    self.init("muse-1", **more)
        self.init("muse-1", kind="gate", root=str(self.home / "q"))
        self.assertEqual(config.settings_path().read_bytes(), before)

    def test_refusals_that_change_nothing(self):
        self.init("muse-1")
        before = config.settings_path().read_bytes()
        cases = [dict(name="Muse 2"), dict(name="muse-2", kind="shell"), dict(name="muse-2", root="relative/path"),
                 dict(name="muse-2", root=str(self.home / "muse-pool" / "muse-1")),
                 dict(name="muse-2", root=str(self.home / "muse-pool" / "muse-1" / "inside"))]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaises(paths.Refused):
                    self.init(**case)
        self.assertEqual(config.settings_path().read_bytes(), before)
        self.assertFalse((self.home / "muse-pool" / "muse-2").exists())

    def test_a_gate_workers_key_becomes_the_exact_authorized_keys_line(self):
        key = fake_key(seed=3, comment="muse-2")
        done = self.init(key_text=key)
        gate_path = config.gate_script()
        self.assertEqual(done["line"], f'restrict,command="{gate_path} muse-2" ssh-ed25519 {key.split()[1]} muse-2')
        self.assertRegex(done["fingerprint"], r"^SHA256:")
        self.assertTrue(str(gate_path).endswith("/bin/muse-gate"))
        self.assertTrue(os.access(gate_path, os.X_OK))

    def test_the_comment_is_made_up_when_the_key_s_is_not_the_workers(self):
        done = self.init(key_text=fake_key(comment="someone@elsewhere"))
        self.assertTrue(done["line"].endswith(" muse-2-2026-01-15"))

    def test_the_line_sets_the_settings_path_when_the_environment_names_one(self):
        other = self.home / "pool.json"
        with mock.patch.dict(os.environ, {"MUSE_POOL_CONFIG": str(other)}):
            done = self.init(key_text=fake_key())
        self.assertIn(f'command="env MUSE_POOL_CONFIG={other} ', done["line"])
        self.assertTrue(other.exists(), "the settings went where the environment said")

    def test_a_bad_key_is_refused_before_anything_is_changed(self):
        for text in ("ssh-rsa AAAA x", fake_key() + fake_key(seed=5), "", PEM_HEAD + "\nxx\n" + PEM_TAIL):
            with self.subTest(text=text[:20]):
                with self.assertRaises(paths.Refused):
                    self.init(key_text=text)
        self.assertFalse(config.settings_path().exists())
        self.assertFalse((self.home / "muse-pool").exists())

    def test_it_never_touches_the_ssh_folder(self):
        self.init(key_text=fake_key())
        self.assertFalse((self.home / ".ssh").exists())
        ssh = self.home / ".ssh"
        ssh.mkdir()
        (ssh / "authorized_keys").write_text("existing\n")
        before = {path.name: path.stat().st_mtime_ns for path in ssh.iterdir()}
        self.init("muse-3", key_text=fake_key(seed=9, comment="muse-3"))
        self.assertEqual((ssh / "authorized_keys").read_text(), "existing\n")
        self.assertEqual({path.name: path.stat().st_mtime_ns for path in ssh.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
