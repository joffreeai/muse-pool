"""The worker's hook and gate wrapper, run for real under bash against the real `bin/muse-gate`.

    python3 -m unittest discover -s tests -v

The pieces Muse provides are stood in for: the runtime (`silent` and `wake`), `mac-ssh.sh` (runs the real `bin/muse-gate`
with `SSH_ORIGINAL_COMMAND`), `subscription-status`, and `timeout` (macOS has none).
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from datetime import timedelta

from support import SKILL, PoolTestCase, config, pool

HOOK = SKILL / "worker" / "hook.sh"
GATE_WRAPPER = SKILL / "worker" / "gate"
BASH = "/bin/bash" if os.path.exists("/bin/bash") else "bash"


def good_allowance():
    reset = config.now_utc() + timedelta(days=3)
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    half = "PM" if reset.hour >= 12 else "AM"
    when = f"{months[reset.month - 1]} {reset.day} at {reset.hour % 12 or 12}:{reset:%M} {half} +00"
    return (f"The user does not have a subscription.\n"
            f"Usage: 25% of free weekly limit.\n"
            f"Weekly limit resets {when}\n"
            f"Additional tokens: 0% used (10B tokens left)\n")


RUNTIME = """\
silent() { printf 'silent\\t%s\\t%s\\n' "$1" "$2" >> "$HOOK_EVENTS"; }
wake() { printf 'wake\\t%s\\t%s\\n' "$1" "$2" >> "$HOOK_EVENTS"; }
"""

FAKE_MAC_SSH = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$HOOK_CALLS"
[ -n "${FAKE_MAC_FAIL:-}" ] && exit 255
[ -n "${FAKE_MAC_REFUSE:-}" ] && { printf 'refused: %s\\n' "$FAKE_MAC_REFUSE" >&2; exit 2; }
[ -n "${FAKE_MAC_SAYS:-}" ] && { printf '%s\\n' "$FAKE_MAC_SAYS"; exit "${FAKE_MAC_CODE:-0}"; }
SSH_ORIGINAL_COMMAND="$*" PYTHONPATH="$TEST_SITE" exec "$TEST_PYTHON" "$TEST_GATE" "$TEST_WORKER"
"""

FAKE_ALLOWANCE = """\
#!/bin/sh
printf 'allowance %s\\n' "$*" >> "$HOOK_CALLS"
printf '%s' "${FAKE_ALLOWANCE_TEXT:-}"
exit "${FAKE_ALLOWANCE_CODE:-0}"
"""

# macOS has no GNU `timeout`; this stand-in runs the command with the given timeout in seconds.
FAKE_TIMEOUT = f"""\
#!{sys.executable}
import subprocess, sys
try:
    sys.exit(subprocess.run(sys.argv[2:], timeout=float(sys.argv[1])).returncode)
except subprocess.TimeoutExpired:
    sys.exit(124)
"""

# Loaded via PYTHONPATH by the stand-in mac-ssh.sh so `bin/muse-gate` runs unmodified without sleeping 50 s.
SITECUSTOMIZE = f"""\
import os, sys
sys.path.insert(0, {str(SKILL)!r})
from muse_pool import gate
if "TEST_WATCH_SECONDS" in os.environ:
    gate.WATCH_SECONDS = float(os.environ["TEST_WATCH_SECONDS"])
"""


class HookCase(PoolTestCase):
    def setUp(self):
        super().setUp()
        self.pool_of("muse-2")
        self.root = self.worker("muse-2").root
        self.shims = self.home / "shims"
        self.shims.mkdir()
        self.site = self.home / "site"
        self.site.mkdir()
        (self.site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")

        # Install the real worker/gate and the stand-in mac-ssh.sh at the paths the worker uses.
        (self.home / "workspace" / "muse-pool").mkdir(parents=True)
        (self.home / "workspace" / "ssh-mac").mkdir(parents=True)
        self.gate_bin = self.home / "workspace" / "muse-pool" / "gate"
        shutil.copy(GATE_WRAPPER, self.gate_bin)
        self.gate_bin.chmod(0o755)
        self.mac_ssh = self.home / "workspace" / "ssh-mac" / "mac-ssh.sh"
        self.mac_ssh.write_text(FAKE_MAC_SSH, encoding="utf-8")
        self.mac_ssh.chmod(0o755)

        self.runtime = self.home / "runtime.sh"
        self.runtime.write_text(RUNTIME, encoding="utf-8")
        self.events, self.calls = self.home / "events.log", self.home / "calls.log"
        self.shim("subscription-status", FAKE_ALLOWANCE)
        self.shim("timeout", FAKE_TIMEOUT)

    def shim(self, name, text):
        path = self.shims / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def base_env(self, **more):
        py_dir = os.path.dirname(sys.executable)
        settings = {
            "HOME": str(self.home),
            "PATH": f"{self.shims}:{py_dir}:/usr/bin:/bin",
            "HATCH_HOOK_RUNTIME": str(self.runtime),
            "HOOK_EVENTS": str(self.events),
            "HOOK_CALLS": str(self.calls),
            "FAKE_ALLOWANCE_TEXT": good_allowance(),
            "TEST_PYTHON": sys.executable,
            "TEST_GATE": str(SKILL / "bin" / "muse-gate"),
            "TEST_SITE": str(self.site),
            "TEST_WORKER": "muse-2",
            "TEST_WATCH_SECONDS": "0",
        }
        settings.update(more)
        return settings

    def run_hook(self, **env):
        done = subprocess.run([BASH, str(HOOK)], capture_output=True, text=True, env=self.base_env(**env), timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, "", "the hook says nothing except through silent and wake")
        return done

    def one(self):
        said = [tuple(line.split("\t")) for line in self.events.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(said), 1, said)
        what, reason, payload = said[0]
        return what, reason, json.loads(payload)

    def sent(self):
        return self.calls.read_text(encoding="utf-8").splitlines() if self.calls.exists() else []


class HookTests(HookCase):
    def test_silent_on_empty_queue_writes_heartbeat_and_allowance_report(self):
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "no task is waiting", {}))
        stamp, state = (self.root / ".alive").read_text().split()
        self.assertEqual(state, "ok")
        self.assertLess((config.now_utc() - config.parse_iso(stamp)).total_seconds(), 30)
        report = json.loads((self.root / "status.json").read_text())
        self.assertEqual((report["worker"], report["ok"], report["weekly_used_percent"], report["extra_used_percent"]),
                         ("muse-2", True, 25, 0))
        view = pool.decide([pool.inspect(self.worker("muse-2"))])[0]
        self.assertEqual((view["usable"], view["allowance"], view["eligible"]), (True, "good", True))

    def test_wake_when_a_task_waits(self):
        self.put_task("muse-2", "task-one")
        self.run_hook()
        what, text, payload = self.one()
        self.assertEqual((what, payload), ("wake", {}))
        self.assertIn("~/workspace/muse-pool/gate claim task-one 1", text)
        self.assertTrue((self.root / "claimed" / "task-one").is_dir())

    def test_stop_file_keeps_it_silent(self):
        (self.root / "STOP").write_text("")
        self.put_task("muse-2", "task-one")
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "the owner stopped this worker", {}))
        self.assertTrue((self.root / ".alive").read_text().endswith(" stopped\n"))

    def test_dry_run_asks_nothing_and_touches_nothing(self):
        self.put_task("muse-2", "task-one")
        self.run_hook(HATCH_HOOK_DRY_RUN="1")
        self.assertEqual(self.one(), ("silent", "dry run: nothing was asked", {}))
        self.assertEqual(self.sent(), [])
        self.assertFalse((self.root / ".alive").exists())
        self.assertFalse((self.root / "status.json").exists())
        self.assertTrue((self.root / "inbox" / "task-one").is_dir())

    def test_owner_computer_away_is_silent(self):
        self.run_hook(FAKE_MAC_FAIL="1")
        self.assertEqual(self.one(), ("silent", "no answer from the owner's computer", {}))
        self.assertFalse((self.root / ".alive").exists())

    def test_a_refusal_is_silent_and_does_not_wake(self):
        self.run_hook(FAKE_MAC_REFUSE="muse-2 is not a gate worker of this pool")
        self.assertEqual(self.one(), ("silent", "no answer from the owner's computer", {}))

    def test_an_answer_that_did_not_come_whole_wakes_nobody(self):
        """A connection that breaks in the middle of an answer: ssh exits with 255."""
        for text in ("wake: A task from your owner's queue is ready. Run: ~/workspace/muse-pool/ga", "wake: ", "wake", "silent: no"):
            with self.subTest(text=text):
                self.run_hook(FAKE_MAC_SAYS=text, FAKE_MAC_CODE="255")
                self.assertEqual(self.one(), ("silent", "no answer from the owner's computer", {}))
                self.events.unlink()

    def test_an_answer_it_does_not_know_wakes_nobody(self):
        for text in ("wake", "wake: ", "Wake: up", "waken: up", "silent", "silent: ", "Last login: today\nwake: up"):
            with self.subTest(text=text):
                self.run_hook(FAKE_MAC_SAYS=text)
                self.assertEqual(self.one(), ("silent", "no answer from the owner's computer", {}))
                self.events.unlink()

    def test_allowance_command_failure_still_watches_and_wakes(self):
        self.put_task("muse-2", "task-one")
        self.run_hook(FAKE_ALLOWANCE_TEXT="", FAKE_ALLOWANCE_CODE="3")
        what, text, _ = self.one()
        self.assertEqual(what, "wake")
        self.assertIn("claim task-one 1", text)
        report = json.loads((self.root / "status.json").read_text())
        self.assertEqual((report["ok"], report["error"]), (False, "no allowance text came"))

        # Even if subscription-status is missing altogether, the queue is still checked.
        (self.shims / "subscription-status").unlink()
        self.events.unlink()
        self.run_hook()
        self.assertEqual(self.one(), ("silent", "a task is being worked on", {}))

    def test_text_with_quotes_and_dollar_signs_is_not_expanded(self):
        tricky = "he said 'hi' and \"$HOME\" and $(touch pwned) and `touch pwned`"
        self.run_hook(FAKE_MAC_SAYS="silent: " + tricky)
        self.assertEqual(self.one(), ("silent", tricky, {}))
        self.events.unlink()
        self.run_hook(FAKE_MAC_SAYS="wake: " + tricky)
        self.assertEqual(self.one(), ("wake", tricky, {}))
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_worker_gate_wrapper_quotes_arguments_with_quotes_and_dollar_signs(self):
        self.put_task("muse-2", "task-one")
        self.run_hook()
        claim = subprocess.run([str(self.gate_bin), "claim", "task-one", "1"],
                               capture_output=True, text=True, env=self.base_env(), timeout=30)
        self.assertEqual(claim.returncode, 0, claim.stderr)
        name = "a 'quoted' \"$HOME\" $(touch pwned) `id`.txt"
        put = subprocess.run([str(self.gate_bin), "put", "task-one", "out/" + name, "5"],
                             input=b"hello", capture_output=True, env=self.base_env(), timeout=30)
        self.assertEqual(put.returncode, 0, put.stderr)
        self.assertEqual((self.root / "claimed" / "task-one" / "out" / name).read_bytes(), b"hello")
        self.assertEqual([str(path) for path in self.home.rglob("pwned")], [])

    def test_hook_and_gate_are_valid_and_executable(self):
        done = subprocess.run([BASH, "-n", str(HOOK)], capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertTrue(os.stat(HOOK).st_mode & stat.S_IXUSR)
        self.assertTrue(os.stat(GATE_WRAPPER).st_mode & stat.S_IXUSR)


if __name__ == "__main__":
    unittest.main()
