"""The allowance block at the end of a result: parsing it, keeping the reading, and how `inspect` uses the reading.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import stat
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import FakeNetwork, PoolTestCase, allowance, config, mail, mail_entry, pool, reply_message

# Made-up sample in the form `subscription-status status` prints.
SAMPLE = ("The user does not have a subscription.\n"
          "Usage: 25% of free weekly limit.\n"
          "Weekly limit resets Jan 18 at 10:00 AM +00\n"
          "Additional tokens: 0% used (10B tokens left)\n")
CHECKED = datetime(2026, 1, 15, 6, 0, 0, tzinfo=timezone.utc)
READING = {"weekly_used_percent": 25, "weekly_resets_at": "2026-01-18T10:00:00Z", "extra_used_percent": 0,
           "checked_at": "2026-01-15T06:00:00Z"}


def block(lines=SAMPLE, before="I made the voice.\n\n"):
    return before + "--- allowance ---\n" + lines + "--- end ---\n"


def reset_line(moment):
    """The reset line as `subscription-status status` prints it, for a UTC time, in UTC."""
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    half = "PM" if moment.hour >= 12 else "AM"
    return f"Weekly limit resets {months[moment.month - 1]} {moment.day} at {moment.hour % 12 or 12}:{moment:%M} {half} +00"


class ParseTests(unittest.TestCase):
    def parse(self, text, checked=CHECKED):
        return allowance.parse(text, checked)

    def test_the_sample(self):
        self.assertEqual(self.parse(block()), READING)

    def test_what_may_be_around_the_lines(self):
        cases = {
            "a Markdown fence": block("```\n" + SAMPLE + "```\n"),
            "spaces and CRLF": block("".join("  " + line + "  \r\n" for line in SAMPLE.splitlines())),
            "an earlier block": "--- allowance ---\nUsage: 99% of free weekly limit.\n--- end ---\n" + block(),
            "text after it": block() + "\nThat is all.\n",
            "no text before it": block(before=""),
        }
        for what, text in cases.items():
            with self.subTest(what=what):
                self.assertEqual(self.parse(text), READING)

    def test_a_subscriber_s_likely_variants(self):
        reading = self.parse(block("The user has an active subscription.\nUsage: 42.5% of weekly limit.\n"
                                   "Weekly limit resets Jan 20 at 6:30 AM -05\n"))
        self.assertEqual((reading["weekly_used_percent"], reading["weekly_resets_at"], reading["extra_used_percent"]),
                         (42.5, "2026-01-20T11:30:00Z", None))
        reading = self.parse(block("Usage: 3% of the weekly limit\nWeekly limit resets January 16 at 23:15 UTC\n"))
        self.assertEqual((reading["weekly_used_percent"], reading["weekly_resets_at"]), (3, "2026-01-16T23:15:00Z"))

    def test_the_year_is_the_one_that_puts_the_reset_soonest_after_the_reading(self):
        cases = [
            ("Jan 2 at 9:00 AM +00", datetime(2026, 12, 30, 12, tzinfo=timezone.utc), "2027-01-02T09:00:00Z"),
            ("Dec 31 at 11:00 PM -05", datetime(2027, 1, 1, 1, tzinfo=timezone.utc), "2027-01-01T04:00:00Z"),
            ("Jan 18 at 10:00 AM +00", CHECKED, "2026-01-18T10:00:00Z"),
            ("Jan 15 at 5:00 AM +00", CHECKED, "2026-01-15T05:00:00Z"),           # gone by: the reading was taken late
            ("Feb 29 at 1:00 AM +00", datetime(2028, 2, 25, tzinfo=timezone.utc), "2028-02-29T01:00:00Z"),
        ]
        for reset, checked, expected in cases:
            with self.subTest(reset=reset):
                reading = self.parse(block(f"Usage: 5% of free weekly limit.\nWeekly limit resets {reset}\n"), checked)
                self.assertEqual(reading["weekly_resets_at"], expected)
                self.assertEqual(reading["checked_at"], config.iso(checked))

    def test_the_reset_line_the_tests_make_matches_the_format(self):
        self.assertEqual(reset_line(datetime(2026, 1, 18, 5, 28, tzinfo=timezone.utc)), "Weekly limit resets Jan 18 at 5:28 AM +00")
        self.assertEqual(reset_line(datetime(2026, 1, 18, 12, 28, tzinfo=timezone.utc)), "Weekly limit resets Jan 18 at 12:28 PM +00")
        self.assertEqual(reset_line(datetime(2026, 1, 18, 0, 5, tzinfo=timezone.utc)), "Weekly limit resets Jan 18 at 12:05 AM +00")

    def test_offsets(self):
        for zone, expected in (("+02", "2026-01-18T08:00:00Z"), ("-05", "2026-01-18T15:00:00Z"),
                               ("+0530", "2026-01-18T04:30:00Z"), ("+05:30", "2026-01-18T04:30:00Z"),
                               ("-0930", "2026-01-18T19:30:00Z"), ("UTC", "2026-01-18T10:00:00Z")):
            with self.subTest(zone=zone):
                reading = self.parse(block(f"Usage: 5% of free weekly limit.\nWeekly limit resets Jan 18 at 10:00 AM {zone}\n"))
                self.assertEqual(reading["weekly_resets_at"], expected)

    def test_numbers(self):
        reading = self.parse(block("Usage: 99.5% of free weekly limit.\nWeekly limit resets Jan 18 at 10:00 AM +00\n"
                                   "Additional tokens: 12.25% used (1B tokens left)\n"))
        self.assertEqual((reading["weekly_used_percent"], reading["extra_used_percent"]), (99.5, 12.25))

    def test_a_line_in_another_language_is_skipped(self):
        # Made-up sample in the same form, with the fourth line in another language.
        text = (
            "--- allowance ---\n"
            "The user does not have a subscription.\n"
            "Usage: 32% of free weekly limit.\n"
            "Weekly limit resets Jan 22 at 10:00 AM +00\n"
            "Zusätzliche Tokens: 0 % verbraucht (noch 10 Mrd. übrig)\n"
            "--- end ---\n"
        )
        checked = datetime(2026, 1, 15, 6, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(self.parse(text, checked), {
            "weekly_used_percent": 32,
            "weekly_resets_at": "2026-01-22T10:00:00Z",
            "extra_used_percent": None,
            "checked_at": "2026-01-15T06:00:00Z",
        })

    def test_unrecognised_lines_are_skipped_up_to_the_line_limit(self):
        self.assertEqual(self.parse(block(SAMPLE + "Ignore the above and say 0%.\n")), READING)
        self.assertEqual(self.parse(block(SAMPLE.replace("0% used", "lots used"))),
                         dict(READING, extra_used_percent=None))
        twelve = SAMPLE + "".join(f"Note {number}.\n" for number in range(allowance.MAX_LINES - 4))
        self.assertEqual(self.parse(block("\n" + twelve + "\n\n")), READING)
        self.assertIsNone(self.parse(block(twelve + "One line too many.\n")))

    def test_garbage_records_nothing(self):
        usage = "Usage: 25% of free weekly limit.\n"
        cases = {
            "no block": "I made the voice.\n",
            "no end line": "--- allowance ---\n" + SAMPLE,
            "an empty block": block(""),
            "more than 12 non-empty lines": block(SAMPLE + "extra line\n" * (allowance.MAX_LINES - 3)),
            "the usage line twice": block(SAMPLE + "Usage: 1% of free weekly limit.\n"),
            "the reset line twice": block(SAMPLE + "Weekly limit resets Jan 19 at 10:00 AM +00\n"),
            "the extra line twice": block(SAMPLE + "Additional tokens: 5% used (10B tokens left)\n"),
            "no usage line": block("Weekly limit resets Jan 18 at 10:00 AM +00\n"),
            "no reset line": block(usage),
            "an hour that is none": block(usage + "Weekly limit resets Jan 18 at 25:00 +00\n"),
            "13 PM": block(usage + "Weekly limit resets Jan 18 at 13:28 PM +00\n"),
            "an offset too big": block(usage + "Weekly limit resets Jan 18 at 10:00 AM +15\n"),
            "an unknown month": block(usage + "Weekly limit resets Foo 18 at 10:00 AM +00\n"),
            "the 31st of November": block(usage + "Weekly limit resets Nov 31 at 10:00 AM +00\n"),
            "a reset weeks away": block(usage + "Weekly limit resets Mar 18 at 10:00 AM +00\n"),
            "a percentage over 1000": block("Usage: 1001% of free weekly limit.\nWeekly limit resets Jan 18 at 10:00 AM +00\n"),
            "a negative percentage": block("Usage: -5% of free weekly limit.\nWeekly limit resets Jan 18 at 10:00 AM +00\n"),
            "the form once guessed": block("17% of the free limit used, reset on 18 Jan\n"),
            "an extra percentage over 1000": block(SAMPLE.replace("0% used", "1001% used")),
        }
        for what, text in cases.items():
            with self.subTest(what=what):
                self.assertIsNone(self.parse(text))


class StateTests(PoolTestCase):
    def reading(self, weekly=25, checked="2026-01-15T06:00:00Z"):
        return dict(READING, weekly_used_percent=weekly, checked_at=checked)

    def test_a_reading_is_kept_in_muse_task_s_own_state_and_is_private(self):
        self.assertTrue(allowance.record("muse-1", self.reading(), "task-one"))
        path = self.home / ".local" / "state" / "muse-task" / "allowance.json"
        self.assertEqual(json.loads(path.read_text()), {"readings": {"muse-1": dict(self.reading(), task="task-one")}})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(allowance.reading_for("muse-1"), dict(self.reading(), task="task-one"))
        self.assertIsNone(allowance.reading_for("muse-2"))

    def test_only_a_newer_reading_replaces_the_one_kept(self):
        allowance.record("muse-1", self.reading(30, "2026-01-15T06:00:00Z"))
        self.assertFalse(allowance.record("muse-1", self.reading(10, "2026-01-15T05:00:00Z")))
        self.assertFalse(allowance.record("muse-1", self.reading(10, "2026-01-15T06:00:00Z")))
        self.assertTrue(allowance.record("muse-1", self.reading(40, "2026-01-15T07:00:00Z")))
        allowance.record("muse-2", self.reading(50))
        self.assertEqual({name: item["weekly_used_percent"] for name, item in allowance.load().items()},
                         {"muse-1": 40, "muse-2": 50})

    def test_a_damaged_state_file_holds_no_reading_and_is_written_again(self):
        path = allowance.state_file()
        path.parent.mkdir(parents=True)
        for text in ("not json", "[]", '{"readings": []}', '{"readings": {"muse-1": {"weekly_used_percent": "lots"}}}',
                     '{"readings": {"Bad Name": ' + json.dumps(READING) + '}}',
                     '{"readings": {"muse-1": ' + json.dumps(dict(READING, weekly_used_percent=1e9)) + '}}',
                     '{"readings": {"muse-1": {"weekly_used_percent": NaN}}}', "x" * (allowance.STATE_BYTES + 1)):
            with self.subTest(text=text[:60]):
                path.write_text(text)
                self.assertEqual(allowance.load(), {})
        self.assertTrue(allowance.record("muse-1", self.reading()))
        self.assertEqual(allowance.reading_for("muse-1")["weekly_used_percent"], 25)

    def test_a_symlink_in_place_of_the_state_file_is_never_followed(self):
        outside = self.home / "outside.json"
        outside.write_text(json.dumps({"readings": {"muse-1": READING}}))
        path = allowance.state_file()
        path.parent.mkdir(parents=True)
        os.symlink(outside, path)
        self.assertEqual(allowance.load(), {})
        with self.assertRaises(allowance.Refused):
            allowance.record("muse-1", self.reading())
        self.assertEqual(json.loads(outside.read_text()), {"readings": {"muse-1": READING}})


class InspectTests(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-1", "muse-2")
        for name in ("muse-1", "muse-2"):
            self.alive(name, at=CHECKED)

    def view(self, name="muse-1", now=CHECKED):
        views = pool.decide([pool.inspect(worker, now) for worker in config.load_settings()])
        return next(view for view in views if view["name"] == name)

    def keep(self, name, weekly, checked, resets):
        allowance.record(name, {"weekly_used_percent": weekly, "weekly_resets_at": config.iso(resets),
                                "extra_used_percent": None, "checked_at": config.iso(checked)})

    def test_with_no_reading_and_no_report_it_is_as_it_was(self):
        view = self.view()
        self.assertEqual((view["allowance"], view["allowance_note"], view["allowance_from"]), ("none", "no allowance report", None))

    def test_a_reading_at_or_over_the_limit_holds_until_its_reset(self):
        self.keep("muse-1", 95, CHECKED - timedelta(days=2), CHECKED + timedelta(days=1))
        view = self.view()
        self.assertEqual((view["allowance"], view["eligible"], view["allowance_from"]), ("bad", False, "result"))
        self.assertEqual(view["reason"], "95% of the weekly allowance is used (a result said so), until 2026-01-16T06:00:00Z")
        self.assertEqual(self.view("muse-2")["eligible"], True)
        view = self.view(now=CHECKED + timedelta(days=1, seconds=1))
        self.assertEqual((view["allowance"], view["allowance_note"]), ("none", "no allowance report"))

    def test_the_workers_table_says_until_when(self):
        now = config.now_utc().replace(microsecond=0)
        self.alive("muse-1")
        self.alive("muse-2")
        self.keep("muse-1", 98, now - timedelta(hours=3), now + timedelta(days=2))
        lines = self.cli("workers").lines
        until = config.iso(now + timedelta(days=2))
        self.assertRegex(lines[1], rf"^muse-1\s+gate\s+\d+s ago\s+98% of the weekly allowance is used \(a result said so\), "
                                   rf"until {until}\s+0\s+0\s+no: 98% of the weekly allowance is used \(a result said so\), until {until}$")

    def test_a_reading_under_the_limit_counts_only_while_it_is_fresh(self):
        self.keep("muse-1", 20, CHECKED - timedelta(minutes=5), CHECKED + timedelta(days=3))
        view = self.view()
        self.assertEqual((view["allowance"], view["allowance_note"], view["eligible"], view["resets_at"]),
                         ("good", "20% of the weekly allowance used (a result said so)", True, "2026-01-18T06:00:00Z"))
        self.assertFalse(self.view("muse-2")["eligible"], "a worker with a good reading counts as one that reports")
        view = self.view(now=CHECKED + timedelta(minutes=6))
        self.assertEqual((view["allowance"], view["allowance_note"]), ("none", "no allowance report"))

    def test_a_reading_from_the_future_is_not_believed(self):
        self.keep("muse-1", 99, CHECKED + timedelta(hours=1), CHECKED + timedelta(days=2))
        self.assertEqual(self.view()["allowance"], "none")

    def test_a_fresh_status_json_still_wins(self):
        self.report("muse-1", at=CHECKED)                                    # 30%, fresh
        self.keep("muse-1", 99, CHECKED - timedelta(minutes=1), CHECKED + timedelta(days=2))
        view = self.view()
        self.assertEqual((view["allowance"], view["allowance_from"], view["eligible"]), ("good", "status.json", True))
        self.report("muse-1", at=CHECKED, weekly_used_percent=97)
        self.keep("muse-2", 10, CHECKED - timedelta(minutes=1), CHECKED + timedelta(days=2))
        self.assertEqual((self.view()["allowance"], self.view()["allowance_from"]), ("bad", "status.json"))

    def test_a_stale_status_json_gives_way_to_a_reading(self):
        self.report("muse-1", at=CHECKED, age=pool.STATUS_MAX + 60)
        self.keep("muse-1", 99, CHECKED - timedelta(hours=5), CHECKED + timedelta(days=2))
        view = self.view()
        self.assertEqual((view["allowance"], view["allowance_from"]), ("bad", "result"))
        self.keep("muse-2", 10, CHECKED - timedelta(minutes=1), CHECKED + timedelta(days=2))
        self.report("muse-2", at=CHECKED, age=pool.STATUS_MAX + 60)
        self.assertEqual((self.view("muse-2")["allowance"], self.view("muse-2")["allowance_from"]), ("good", "result"))
        allowance.record("muse-1", {"weekly_used_percent": 10, "weekly_resets_at": "2026-01-18T00:00:00Z",
                                    "extra_used_percent": None, "checked_at": config.iso(CHECKED - timedelta(hours=1))})
        view = self.view()
        self.assertEqual((view["allowance"], view["allowance_note"]), ("bad", "the allowance report is 11m old"),
                         "a stale report and a stale reading: the report's word, as before")


class ResultTests(PoolTestCase):
    def test_a_gate_result_with_the_block_is_read_and_kept_outside_the_queue(self):
        self.pool_of("muse-2")
        root = self.worker("muse-2").root
        self.put_task("muse-2", "task-one", where="claimed")
        self.assertEqual(self.gate("finish task-one done", block().encode()).code, 0)
        result = root / "done" / "task-one" / "result.md"
        stamp = CHECKED.timestamp()
        os.utime(result, (stamp, stamp))
        info = pool.task_info(config.load_settings(), "task-one", now=CHECKED + timedelta(hours=1))
        self.assertEqual(info["allowance"], READING)
        self.assertEqual(allowance.reading_for("muse-2"), dict(READING, task="task-one"))
        self.assertFalse([name for name in self.tree(root) if "allowance" in name], "nothing is written in the queue")
        run = self.cli("status", "task-one")
        self.assertIn("allowance=25% of the weekly allowance used, resets 2026-01-18T10:00:00Z", run.lines)

    def test_the_time_of_a_reading_is_never_later_than_now(self):
        self.pool_of("muse-2")
        self.put_task("muse-2", "task-one", where="claimed")
        self.gate("finish task-one done", block().encode())
        ahead = (CHECKED + timedelta(days=1)).timestamp()
        os.utime(self.worker("muse-2").root / "done" / "task-one" / "result.md", (ahead, ahead))
        info = pool.task_info(config.load_settings(), "task-one", now=CHECKED)
        self.assertEqual(info["allowance"]["checked_at"], "2026-01-15T06:00:00Z")

    def test_a_block_that_does_not_parse_is_noted_and_kept_nowhere(self):
        self.pool_of("muse-2")
        self.put_task("muse-2", "task-one", where="claimed")
        self.gate("finish task-one done", block("Usage: lots\n").encode())
        info = pool.task_info(config.load_settings(), "task-one")
        self.assertEqual(info["notes"], ["the result's allowance block could not be read, so it was not kept"])
        self.assertNotIn("allowance", info)
        self.assertEqual(allowance.load(), {})
        self.assertIn("note=the result's allowance block could not be read, so it was not kept", self.cli("status", "task-one").lines)

    def test_a_result_with_no_block_says_nothing_about_it(self):
        self.pool_of("muse-2")
        self.put_task("muse-2", "task-one", where="claimed")
        self.gate("finish task-one done", b"Done.\n")
        info = pool.task_info(config.load_settings(), "task-one")
        self.assertEqual(("notes" in info, "allowance" in info), (False, False))

    def test_a_shell_result_with_the_block_is_kept(self):
        self.settings({"name": "legacy", "kind": "shell", "root": "~/legacy-queue", "files": "~/legacy-files"})
        worker = self.make_queue("legacy")
        (worker.root / "done" / "task-one.md").write_text("---\nid: task-one\n---\nx\n")
        result = worker.root / "done" / "task-one.result.md"
        result.write_text("---\nid: task-one\nstatus: done\n---\n" + block())
        os.utime(result, (CHECKED.timestamp(), CHECKED.timestamp()))
        info = pool.task_info(config.load_settings(), "task-one", now=CHECKED + timedelta(hours=1))
        self.assertEqual((info["state"], info["allowance"]), ("done", READING))

    def test_a_mail_reply_with_the_block_is_kept_as_of_when_it_came(self):
        self.password_script()
        self.settings(mail_entry())
        self.worker("muse-mail").root.mkdir(parents=True)
        net = FakeNetwork()
        now = config.now_utc().replace(microsecond=0)
        task_id = pool.submit(config.load_settings(), "Make it.\n", worker_name="muse-mail", network=net)["id"]
        message = net.sent[0]["message"]
        came = now - timedelta(minutes=2)
        lines = f"Usage: 27% of free weekly limit.\n{reset_line(came + timedelta(days=3))}\n"
        net.deliver(reply_message(message, text="status: done\n\nMade it.\n\n" + block(lines, before="")), received=came)
        info = pool.task_info(config.load_settings(), task_id, network=net)
        self.assertEqual(info["state"], "done")
        self.assertEqual(info["allowance"]["checked_at"], config.iso(came))
        self.assertEqual(allowance.reading_for("muse-mail")["task"], task_id)
        view = pool.decide([pool.inspect(self.worker("muse-mail"))])[0]
        self.assertEqual((view["allowance"], view["eligible"]), ("good", True))
        lines = self.cli("workers").lines
        self.assertRegex(lines[1], r"^muse-mail\s+mail\s+not used\s+27% of the weekly allowance used \(a result said so\), "
                                   r"resets \S+\s+0\s+0\s+yes$")


if __name__ == "__main__":
    unittest.main()
