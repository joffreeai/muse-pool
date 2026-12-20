"""The worker's hook, run for real under bash against the real gate.

    python3 -m unittest discover -s tests -v

The pieces Muse provides are stood in for: the runtime (`silent` and `wake` write what they were asked), the wrapper that
reaches the owner's computer (it runs the real `muse-gate` on this computer), the allowance command, and `flock`.
"""
import json
import os
import re
import stat
import subprocess
import sys
import time
import unittest

from support import SKILL, PoolTestCase, config

HOOK = SKILL / "worker" / "hook.sh"
BASH = "/bin/bash" if os.path.exists("/bin/bash") else "bash"
# Made-up sample in the form `subscription-status status` prints.
GOOD_ALLOWANCE = ("The user does not have a subscription.\n"
                  "Usage: 25% of free weekly limit.\n"
                  "Weekly limit resets Jan 18 at 10:00 AM +00\n"
                  "Additional tokens: 0% used (10B tokens left)\n")

RUNTIME = """\
silent() { printf 'silent\\t%s\\t%s\\n' "$1" "$2" >> "$HOOK_EVENTS"; }
wake() { printf 'wake\\t%s\\t%s\\n' "$1" "$2" >> "$HOOK_EVENTS"; }
"""

FAKE_MAC_SSH = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$HOOK_CALLS"
[ -n "${FAKE_MAC_FAIL:-}" ] && exit 255
[ -n "${FAKE_MAC_SAYS:-}" ] && { printf '%s\\n' "$FAKE_MAC_SAYS"; exit 0; }
SSH_ORIGINAL_COMMAND="$*" exec "$TEST_PYTHON" "$TEST_GATE" "$TEST_WORKER"
"""

FAKE_ALLOWANCE = """\
#!/bin/sh
printf 'allowance %s TZ=%s\\n' "$*" "${TZ:-unset}" >> "$HOOK_CALLS"
printf '%s\\n' "${FAKE_ALLOWANCE_TEXT:-}"
exit "${FAKE_ALLOWANCE_CODE:-0}"
"""

FLOCK = """\
#!%s
import fcntl, sys
arguments = sys.argv[1:]
descriptor = int([word for word in arguments if word.isdigit()][-1])
try:
    fcntl.flock(descriptor, fcntl.LOCK_EX | (fcntl.LOCK_NB if "-n" in arguments else 0))
except OSError:
    sys.exit(1)
""" % sys.executable


class HookCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.root = self.worker("muse-2").root
        self.shims = self.home / "shims"
        self.shims.mkdir()
        self.runtime = self.home / "runtime.sh"
        self.runtime.write_text(RUNTIME)
        self.events, self.calls = self.home / "events.log", self.home / "calls.log"
        self.mac_ssh = self.shim("mac-ssh.sh", FAKE_MAC_SSH)
        self.shim("subscription-status", FAKE_ALLOWANCE)
        self.shim("flock", FLOCK)
        self.lock = self.home / "locks" / "hook.lock"

    def shim(self, name, text):
        path = self.shims / name
        path.write_text(text)
        path.chmod(0o755)
        return path

    def run_hook(self, **env):
        settings = {"HOME": str(self.home), "PATH": f"{self.shims}:/usr/bin:/bin", "HATCH_HOOK_RUNTIME": str(self.runtime),
                    "HOOK_EVENTS": str(self.events), "HOOK_CALLS": str(self.calls), "MUSE_POOL_WORKER": "muse-2",
                    "MUSE_POOL_MAC_SSH": str(self.mac_ssh), "MUSE_POOL_POLL_SECONDS": "0", "MUSE_POOL_LOCK": str(self.lock),
                    "MUSE_POOL_NOW": "2026-01-15T06:00:00Z", "FAKE_ALLOWANCE_TEXT": GOOD_ALLOWANCE, "TEST_PYTHON": sys.executable,
                    "TEST_GATE": str(SKILL / "bin" / "muse-gate"), "TEST_WORKER": "muse-2"}
        settings.update(env)
        done = subprocess.run([BASH, str(HOOK)], capture_output=True, text=True, env=settings, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "", "the hook says nothing but through silent and wake")
        return done

    def said(self):
        """[(what, reason, payload)]: what the hook told Muse's runtime."""
        if not self.events.exists():
            return []
        return [tuple(line.split("\t")) for line in self.events.read_text().splitlines()]

    def one(self):
        said = self.said()
        self.assertEqual(len(said), 1, said)
        what, reason, payload = said[0]
        return what, reason, json.loads(payload)

    def sent(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def status_file(self):
        return json.loads((self.root / "status.json").read_text())


class QuietRunTests(HookCase):
    def test_an_empty_queue_is_silent_and_the_run_is_the_heartbeat(self):
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "the queue is empty", {}))
        stamp, state = (self.root / ".alive").read_text().split()
        self.assertEqual(state, "ok")
        self.assertLess((config.now_utc() - config.parse_iso(stamp)).total_seconds(), 30)

    def test_it_polls_with_the_55_second_wait_and_reports_the_allowance(self):
        self.run_hook(MUSE_POOL_POLL_SECONDS="55", FAKE_MAC_SAYS="state=ok")
        self.assertIn("poll 55", self.sent())
        self.assertIn("status", self.sent())
        self.assertIn("allowance status TZ=unset", self.sent(), "the allowance is `subscription-status status`, in the worker's own zone")

    def test_the_allowance_report_reaches_the_gate_and_is_what_subscription_status_said(self):
        self.run_hook()
        report = self.status_file()
        self.assertEqual((report["worker"], report["ok"], report["error"]), ("muse-2", True, None))
        self.assertEqual((report["weekly_used_percent"], report["weekly_resets_at"], report["extra_used_percent"]),
                         (25, "2026-01-18T10:00:00Z", 0))
        self.assertLess((config.now_utc() - config.parse_iso(report["checked_at"])).total_seconds(), 30)
        self.assertEqual(sorted(path.name for path in self.root.iterdir() if path.name.startswith(".") is False and path.is_file()),
                         ["status.json"])

    def test_the_report_makes_the_worker_eligible_for_the_owners_round_robin(self):
        from muse_pool import pool
        self.run_hook()
        view = pool.decide([pool.inspect(self.worker("muse-2"))])[0]
        self.assertEqual((view["usable"], view["allowance"], view["eligible"]), (True, "good", True))

    def test_the_owner_s_stop_file_makes_it_silent(self):
        (self.root / "STOP").write_text("")
        self.put_task("muse-2", "task-one")
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "the owner stopped the pool (STOP file)", {}))
        self.assertTrue((self.root / ".alive").read_text().endswith(" stopped\n"))

    def test_an_unreachable_computer_is_silent_and_does_not_fail(self):
        self.run_hook(FAKE_MAC_FAIL="1")
        what, reason, payload = self.one()
        self.assertEqual((what, payload), ("silent", {}))
        self.assertIn("unreachable", reason)
        self.assertFalse((self.root / ".alive").exists())

    def test_an_answer_that_is_not_the_gates_is_not_believed(self):
        self.run_hook(FAKE_MAC_SAYS="Welcome to the machine\ntask=task-one")
        self.assertEqual(self.one()[0], "silent")
        self.assertIn("not the gate's", self.one()[1])


class WakeTests(HookCase):
    def test_waiting_tasks_wake_it_with_their_ids_oldest_first(self):
        for name, age in (("task-b", 20), ("task-a", 10), ("task-c", 30)):
            folder = self.put_task("muse-2", name)
            moment = time.time() - age
            os.utime(folder / "task.md", (moment, moment))
        self.run_hook()
        self.assertEqual(self.one(), ("wake", "tasks are waiting in the queue", {"task_ids": ["task-c", "task-b", "task-a"]}))
        self.assertTrue((self.root / "inbox" / "task-a").is_dir(), "the hook polls; it never claims")

    def test_a_task_being_worked_on_keeps_it_silent_even_when_others_wait(self):
        self.put_task("muse-2", "task-one", where="claimed")
        self.put_task("muse-2", "task-two")
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "a task is being worked on", {}))

    def test_a_claimed_task_gone_quiet_wakes_it_to_resume_or_finish_the_task(self):
        folder = self.put_task("muse-2", "task-one", where="claimed")
        old = time.time() - 1300
        os.utime(folder / "task.md", (old, old))
        self.put_task("muse-2", "task-two")
        self.run_hook()
        what, reason, payload = self.one()
        self.assertEqual(what, "wake")
        self.assertIn("gone quiet", reason)
        self.assertEqual(payload["task_ids"], ["task-two"])
        self.assertEqual([item["id"] for item in payload["stale"]], ["task-one"])
        self.assertTrue(1299 <= payload["stale"][0]["age"] <= 1310, payload)

    def test_the_stale_limit_is_20_minutes(self):
        folder = self.put_task("muse-2", "task-one", where="claimed")
        for age, expected in ((1100, "silent"), (1210, "wake")):
            if self.events.exists():
                self.events.unlink()
            old = time.time() - age
            os.utime(folder / "task.md", (old, old))
            self.run_hook()
            self.assertEqual(self.one()[0], expected, age)

    def test_lines_that_are_not_task_ids_are_ignored_and_never_run(self):
        evil = "task=Bad_Id\ntask=a b\ntask=../x\ntask=$(touch pwned)\ntask=`touch pwned`\nclaimed=x age=abc\nclaimed=$(touch pwned) age=5\ntask=task-good"
        self.run_hook(FAKE_MAC_SAYS="state=ok\n" + evil)
        self.assertEqual(self.one(), ("wake", "tasks are waiting in the queue", {"task_ids": ["task-good"]}))
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])


class AllowanceTests(HookCase):
    def report_for(self, text, code="0"):
        self.run_hook(FAKE_ALLOWANCE_TEXT=text, FAKE_ALLOWANCE_CODE=code)
        return self.status_file()

    def test_the_forms_of_text_it_reads(self):
        cases = [
            (GOOD_ALLOWANCE, "2026-01-15T06:00:00Z", (25, "2026-01-18T10:00:00Z", 0)),
            # A subscriber's likely variant, with a zone west of UTC.
            ("The user has an active subscription.\nUsage: 42.5% of weekly limit.\n"
             "Weekly limit resets Jan 20 at 6:30 AM -05\n", "2026-01-15T06:00:00Z", (42.5, "2026-01-20T11:30:00Z", None)),
            # The year turns: in late December, Jan 2 is next year's. And a zone with minutes.
            ("Usage: 96% of free weekly limit.\nWeekly limit resets Jan 2 at 9:00 AM +0530\n"
             "Additional tokens: 12% used (2B tokens left)\n", "2026-12-30T10:00:00Z", (96, "2027-01-02T03:30:00Z", 12)),
            ("Usage: 5% of free weekly limit.\nWeekly limit resets Jan 21 at 12:05 AM +05:30", "2026-01-15T06:00:00Z",
             (5, "2026-01-20T18:35:00Z", None)),
            # A reset more than a week away is no weekly reset: the figure stands, the reset does not.
            ("Usage: 5% of free weekly limit.\nWeekly limit resets Mar 3 at 1:00 PM +00", "2026-01-15T06:00:00Z", (5, None, None)),
            ("Usage: 0% of free weekly limit.", "2026-01-15T06:00:00Z", (0, None, None)),
        ]
        for text, now, (weekly, resets, extra) in cases:
            with self.subTest(text=text):
                self.run_hook(FAKE_ALLOWANCE_TEXT=text, MUSE_POOL_NOW=now)
                report = self.status_file()
                self.assertEqual((report["ok"], report["weekly_used_percent"], report["weekly_resets_at"], report["extra_used_percent"]),
                                 (True, weekly, resets, extra))

    def test_text_with_no_weekly_percentage_is_a_failed_check_that_says_so_without_copying_the_text(self):
        for text in ("", "all fine, nothing to report", "Additional tokens: 3% used", "Usage: 99999% of free weekly limit.",
                     "17% of the free limit used, reset on 18 Jan", "Weekly limit resets Jan 18 at 10:00 AM +00"):
            with self.subTest(text=text):
                report = self.report_for(text)
                self.assertEqual((report["ok"], report["weekly_used_percent"], report["error"]),
                                 (False, None, "subscription-status gave no weekly percentage"))

    def test_a_failing_command_is_a_failed_check_whatever_it_printed(self):
        report = self.report_for(GOOD_ALLOWANCE, code="3")
        self.assertEqual((report["ok"], report["weekly_used_percent"], report["error"]), (False, None, "subscription-status failed"))

    def test_a_missing_command_is_a_failed_check(self):
        (self.shims / "subscription-status").unlink()
        self.run_hook()
        self.assertEqual((self.status_file()["ok"], self.status_file()["error"]), (False, "subscription-status failed"))
        self.assertEqual(self.one()[0], "silent", "the queue is still polled")

    def test_a_failed_check_makes_the_owner_pass_the_worker_over(self):
        from muse_pool import pool
        self.run_hook(FAKE_ALLOWANCE_TEXT="", FAKE_ALLOWANCE_CODE="1")
        view = pool.decide([pool.inspect(self.worker("muse-2"))])[0]
        self.assertEqual((view["usable"], view["allowance"], view["eligible"]), (True, "bad", False))

    def test_the_allowance_command_can_be_named(self):
        self.shim("my-allowance", "#!/bin/sh\n[ \"$1\" = status ] && echo 'Usage: 9% of free weekly limit.'\n")
        self.run_hook(MUSE_POOL_ALLOWANCE_COMMAND="my-allowance")
        self.assertEqual(self.status_file()["weekly_used_percent"], 9)

    def test_a_report_the_gate_would_refuse_is_never_made(self):
        for text in ("Usage: 1001% of free weekly limit.", "Usage: -5% of free weekly limit."):
            report = self.report_for(text)
            self.assertEqual((report["ok"], report["weekly_used_percent"]), (False, None), text)
            self.assertIn("worker", report)

    def test_the_hook_and_muse_task_read_the_same_output_the_same_way(self):
        from muse_pool import allowance
        self.run_hook(MUSE_POOL_NOW="2026-01-15T06:00:00Z")
        report = self.status_file()
        block = "Done.\n\n--- allowance ---\n" + GOOD_ALLOWANCE + "--- end ---\n"
        reading = allowance.parse(block, config.parse_iso("2026-01-15T06:00:00Z"))
        for key in ("weekly_used_percent", "weekly_resets_at", "extra_used_percent"):
            self.assertEqual(report[key], reading[key], key)


class SetupTests(HookCase):
    def test_a_dry_run_has_no_side_effects(self):
        self.run_hook(HATCH_HOOK_DRY_RUN="1")
        what, reason, _ = self.one()
        self.assertEqual(what, "silent")
        self.assertIn("dry run: ready", reason)
        self.assertEqual(self.sent(), [], "nothing is sent to the owner's computer")
        self.assertFalse(self.lock.parent.exists(), "no lock, and no folder for it")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), sorted(config.QUEUE_FOLDERS), "the queue is untouched")

    def test_a_dry_run_says_what_is_missing(self):
        self.mac_ssh.unlink()
        (self.shims / "subscription-status").unlink()
        self.run_hook(HATCH_HOOK_DRY_RUN="1")
        what, reason, _ = self.one()
        self.assertEqual(what, "silent")
        self.assertIn("not ready", reason)
        self.assertIn("mac-ssh.sh is not there", reason)
        self.assertIn("subscription-status is missing", reason)
        self.assertEqual(self.sent(), [])

    def test_a_worker_name_that_was_not_set_is_refused_before_anything_happens(self):
        for value in ("", "REPLACE-WITH-THE-WORKER-NAME", "Muse 2", "../x", "ab"):
            with self.subTest(worker=value):
                if self.events.exists():
                    self.events.unlink()
                self.run_hook(MUSE_POOL_WORKER=value)
                what, reason, _ = self.one()
                self.assertEqual(what, "silent")
                self.assertIn("WORKER is not set", reason)
        self.assertEqual(self.sent(), [])

    def test_wrong_numbers_are_refused(self):
        for env in ({"MUSE_POOL_POLL_SECONDS": "56"}, {"MUSE_POOL_POLL_SECONDS": "x"}, {"MUSE_POOL_STALE_SECONDS": "-1"}):
            with self.subTest(env=env):
                if self.events.exists():
                    self.events.unlink()
                self.run_hook(**env)
                self.assertIn("POLL_SECONDS", self.one()[1])
        self.assertEqual(self.sent(), [])

    def test_a_run_that_starts_while_another_is_going_stands_aside(self):
        import fcntl
        self.lock.parent.mkdir(parents=True)
        handle = os.open(self.lock, os.O_CREAT | os.O_RDWR)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            self.run_hook()
            self.assertEqual(self.one(), ("silent", "the previous run is still going", {}))
            self.assertEqual(self.sent(), [], "it did not poll")
        finally:
            os.close(handle)
        self.events.unlink()
        self.run_hook()
        self.assertEqual(self.one()[1], "the queue is empty", "the lock is free again")

    def test_the_lock_is_free_when_a_run_ends(self):
        self.run_hook()
        self.events.unlink()
        self.run_hook()
        self.assertEqual(self.one()[1], "the queue is empty")

    def test_the_script_is_valid_bash_and_executable_and_holds_no_personal_value(self):
        done = subprocess.run([BASH, "-n", str(HOOK)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertTrue(os.stat(HOOK).st_mode & stat.S_IXUSR)
        self.assertTrue(HOOK.read_text().startswith("#!/usr/bin/env bash\n"))
        self.assertNotIn(str(self.home), HOOK.read_text())
        self.assertIsNone(re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", HOOK.read_text()), "no IP address")


if __name__ == "__main__":
    unittest.main()
