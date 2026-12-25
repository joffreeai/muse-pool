"""The repository's files are fit to share, and its texts say what the code does.

Every file in this public repository must hold nothing that belongs to one person or one private setup: no home folder,
email address, tailnet address, host key fingerprint, thread id, or other repository of the company. Built-in patterns
that would otherwise match themselves are built from fragments, and an optional git-ignored `tests/denylist.private.txt`
can hold extra local regular expressions (one per line, ignoring blank lines and `#` comments).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from support import SKILL, allowance, config, gate, mail, pool, runs, task

PRIVATE_DENYLIST = "tests/denylist.private.txt"
SHARED_OUT = {PRIVATE_DENYLIST}       # every published file in this public repo is scanned
SKIP_FOLDERS = {"__pycache__", ".git"}


def joined(*parts):
    return "".join(parts)


COMPANY = re.compile(joined("(?i)joff", "ree"))
ALLOWED_REPO = re.compile(joined("(?i)joff", "reeai/muse-pool(?![A-Za-z0-9_-]|\\.[A-Za-z0-9_-])"))
OTHER_REPO = re.compile(joined("(?i)joff", "reeai/(?!muse-pool(?![A-Za-z0-9_-]|\\.[A-Za-z0-9_-]))[A-Za-z0-9._-]+"))
COMPANY_ALLOWED = {"LICENSE", "README.md"}

FORBIDDEN = {
    "a person's home folder": re.compile(joined("/Us", "ers/")),
    "another repo of the company": OTHER_REPO,
    "a thread id": re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    "a tailnet address": re.compile(r"\b100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}\b"),
    "a host key fingerprint": re.compile(r"SHA256:[A-Za-z0-9+/]{43}"),
}
EMAIL = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
HARMLESS_DOMAIN = "example.com"            # made-up addresses the docs and tests keep
PLACEHOLDER_LOCAL = "you"                  # placeholders such as you@gmail.com and you@muse.ai


def load_private_denylist(path=None):
    """Extra forbidden patterns from an optional file: one regex per line, skipping blank lines and `#` comments."""
    target = os.path.join(SKILL, PRIVATE_DENYLIST) if path is None else path
    if not os.path.exists(target):
        return {}
    patterns = {}
    with open(target, encoding="utf-8") as stream:
        for line_number, raw in enumerate(stream, 1):
            line = raw.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            patterns[f"private denylist line {line_number}"] = re.compile(line)
    return patterns


def allows_company_name(relative):
    normalized = relative.replace(os.sep, "/")
    if normalized in COMPANY_ALLOWED:
        return True
    return normalized.startswith(".claude-plugin/") and normalized.endswith(".json")


def allows_email(local, domain):
    return domain.lower() == HARMLESS_DOMAIN or local.lower() == PLACEHOLDER_LOCAL


def shared_files(root=SKILL):
    """Every published file of the repository, as (relative path, text). Fails on non-UTF-8 files."""
    found = []
    for folder, names, files in os.walk(root):
        names[:] = [name for name in names if name not in SKIP_FOLDERS]
        for name in files:
            path = os.path.join(folder, name)
            relative = os.path.relpath(path, root).replace(os.sep, "/")
            if relative in SHARED_OUT or name.endswith(".pyc") or name in SKIP_FOLDERS:     # a worktree's .git is a file
                continue
            try:
                with open(path, encoding="utf-8") as stream:
                    found.append((relative, stream.read()))
            except UnicodeDecodeError as error:
                raise AssertionError(f"{relative} is not valid UTF-8: {error}") from None
    return found


def read(relative):
    with open(os.path.join(SKILL, relative), encoding="utf-8") as stream:
        return stream.read()


class ShareableTests(unittest.TestCase):
    def test_there_are_files_to_scan(self):
        names = [relative for relative, _ in shared_files()]
        for expected in ("SKILL.md", "README.md", "AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "SECURITY.md", "LICENSE",
                         "docs/how-it-works.md", "docs/mail-workers.md", "docs/queue-workers.md", "docs/commands.md",
                         "docs/security.md", "docs/troubleshooting.md", ".claude-plugin/plugin.json",
                         ".claude-plugin/marketplace.json", ".github/workflows/test.yml",
                         ".github/ISSUE_TEMPLATE/setup-report.md", "worker/charter.md", "worker/how-to-work.md",
                         "worker/hook.sh", "worker/gate", "worker/setup-message.md", "worker/mail-protocol.md",
                         "bin/muse-gate", "bin/muse-task", "muse_pool/gate.py", "muse_pool/runs.py",
                         "muse_pool/mail.py", "tests/test_docs.py", "tests/test_runs.py", "tests/test_mail.py",
                         "workers.example.json"):
            self.assertIn(expected, names)

    def test_nothing_personal_is_in_a_published_file(self):
        patterns = dict(FORBIDDEN)
        patterns.update(load_private_denylist())
        for relative, text in shared_files():
            for what, pattern in patterns.items():
                with self.subTest(file=relative, what=what):
                    match = pattern.search(text)
                    self.assertIsNone(match, f"{relative} holds {what}: {match.group(0) if match else ''}")

    def test_private_denylist_loader_skips_comments_and_blank_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = os.path.join(folder, "denylist.private.txt")
            self.assertEqual(load_private_denylist(missing), {})
            path = os.path.join(folder, "list.txt")
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("# comment line\n\n   \n  # indented comment\nsecret-word\n\\bPROJ-\\d+\\b\n")
            loaded = load_private_denylist(path)
            self.assertEqual(list(loaded), ["private denylist line 5", "private denylist line 6"])
            self.assertIsNotNone(loaded["private denylist line 5"].search("a secret-word here"))
            self.assertIsNone(loaded["private denylist line 5"].search("nothing private"))
            self.assertIsNotNone(loaded["private denylist line 6"].search("ticket PROJ-42"))

    def test_non_utf8_file_fails_and_names_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "bad.bin"), "wb") as stream:
                stream.write(b"\xff\xfe\x00\x80")
            with self.assertRaisesRegex(AssertionError, r"bad\.bin is not valid UTF-8"):
                shared_files(folder)

    def test_the_company_name_only_appears_where_allowed(self):
        for relative, text in shared_files():
            if allows_company_name(relative):
                continue
            with self.subTest(file=relative):
                cleaned = ALLOWED_REPO.sub("", text)
                match = COMPANY.search(cleaned)
                self.assertIsNone(match, f"{relative} holds the company's name outside the repo path: {match.group(0) if match else ''}")

    def test_no_email_address_but_a_made_up_one(self):
        for relative, text in shared_files():
            for match in EMAIL.finditer(text):
                local, domain = match.group(1), match.group(2)
                with self.subTest(file=relative, address=match.group(0)):
                    self.assertTrue(allows_email(local, domain), f"{relative} holds an email address: {match.group(0)}")

    def test_the_patterns_find_what_they_are_for(self):
        """A pattern that never matches checks nothing."""
        samples = {
            "a person's home folder": joined("/Us", "ers/someone/x"),
            "another repo of the company": joined("joff", "reeai/", "joff", "ree"),
            "a thread id": "-".join(("00000000", "0000", "4000", "8000", "000000000000")),
            "a tailnet address": ".".join(("100", "100", "1", "2")),
            "a host key fingerprint": "SHA256:" + "A" * 43,
        }
        self.assertEqual(sorted(samples), sorted(FORBIDDEN))
        for what, text in samples.items():
            with self.subTest(what=what):
                self.assertIsNotNone(FORBIDDEN[what].search(text))
        self.assertIsNone(FORBIDDEN["a tailnet address"].search("100.63.1.2 and 100.128.1.2"))
        repo_url = joined("https://github.com/joff", "reeai/muse-pool")
        self.assertIsNone(OTHER_REPO.search(repo_url))
        self.assertIsNone(OTHER_REPO.search(repo_url + "."))
        self.assertIsNone(OTHER_REPO.search(repo_url + "/issues"))
        self.assertIsNotNone(OTHER_REPO.search(repo_url + "-private"))
        self.assertIsNotNone(COMPANY.search(joined("Joff", "ree AI")))
        self.assertIsNone(COMPANY.search(ALLOWED_REPO.sub("", repo_url)))
        self.assertIsNotNone(EMAIL.search("someone" + "@" + "company.io"))
        self.assertTrue(allows_email("someone", "example.com"))
        self.assertTrue(allows_email("you", "gmail.com"))
        self.assertTrue(allows_email("you", "muse.ai"))
        self.assertFalse(allows_email("alice", "gmail.com"))
        self.assertFalse(allows_email("yourself", "gmail.com"))


class SkillFileTests(unittest.TestCase):
    def test_skill_md_has_a_name_and_one_line_description(self):
        text = read("SKILL.md")
        self.assertTrue(text.startswith("---\n"))
        front = text.split("\n---", 1)[0].splitlines()[1:]
        fields = dict(line.split(": ", 1) for line in front)
        self.assertEqual(fields["name"], "muse-pool")
        self.assertTrue(40 < len(fields["description"]) <= 1024, len(fields["description"]))
        self.assertEqual(sorted(fields), ["description", "name"])

    def test_every_command_of_muse_task_is_in_skill_md_and_the_docs(self):
        parser = task.build_parser()
        commands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices
        self.assertEqual(sorted(commands), ["cancel", "fetch", "init", "status", "submit", "wait", "workers"])
        for name in commands:
            with self.subTest(command=name, file="SKILL.md"):
                self.assertIn(f"muse-task {name}", read("SKILL.md"))
            with self.subTest(command=name, file="docs/commands.md"):
                self.assertRegex(read("docs/commands.md"), rf"`{name}\b")

    def test_every_verb_of_the_gate_is_in_the_docs_and_agent_verbs_in_how_to_work(self):
        self.assertEqual(sorted(gate.VERBS), ["claim", "finish", "get", "put", "touch", "watch"])
        queue_doc = read("docs/queue-workers.md")
        for verb in gate.VERBS:
            with self.subTest(verb=verb, file="docs/queue-workers.md"):
                self.assertRegex(queue_doc, rf"`{verb}[ `]")
        guide = read("worker/how-to-work.md")
        for verb in ("claim", "get", "put", "touch", "finish"):
            with self.subTest(verb=verb, file="worker/how-to-work.md"):
                self.assertIn(f"gate {verb}", guide)

    def test_every_option_of_init_and_submit_is_in_the_docs(self):
        parser = task.build_parser()
        commands = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction)).choices
        commands_doc = read("docs/commands.md")
        for name in ("init", "submit"):
            for action in commands[name]._actions:
                for option in action.option_strings:
                    if option.startswith("--") and option != "--help":
                        with self.subTest(command=name, option=option):
                            self.assertRegex(commands_doc, rf"{re.escape(option)}\b")

    def test_every_setting_is_in_the_docs_and_the_example(self):
        queue_doc = read("docs/queue-workers.md")
        with open(os.path.join(SKILL, "workers.example.json"), encoding="utf-8") as stream:
            example = {key for entry in json.load(stream)["workers"] for key in entry}
        for key in config.WORKER_KEYS:
            with self.subTest(setting=key):
                self.assertIn(f"| `{key}` |", queue_doc)
                self.assertIn(key, example)
        for kind in config.KINDS:
            with self.subTest(kind=kind):
                self.assertIn(f"`{kind}`", queue_doc)
                self.assertIn(f"`{kind}`", read("muse_pool/config.py"))

    def test_the_exit_codes_in_skill_md_are_the_commands(self):
        documented = {int(code) for code in re.findall(r"^\| `(\d+)` \|", read("SKILL.md"), re.M)}
        self.assertEqual(documented, {0, task.REFUSED, task.USAGE, 3, 4, 5, task.NO_WORKER, task.TIMEOUT})
        self.assertEqual(task.EXIT, {"done": 0, "blocked": 3, "failed": 4, "expired": 4, "invalid": 4, "cancelled": 5})
        line = next(line for line in read("docs/commands.md").splitlines() if line.startswith("Exit codes:"))
        for code in documented:
            self.assertRegex(line, rf"`{code}`")

    def test_every_status_is_in_the_docs(self):
        for status in config.STATUSES:
            with self.subTest(status=status):
                self.assertIn(f"`{status}`", read("docs/queue-workers.md"))

    def test_the_paths_the_texts_name_are_there(self):
        pattern = re.compile(r"`((?:bin|docs|worker|muse_pool|tests|\.claude-plugin)/[A-Za-z0-9_./-]+|workers\.example\.json)`")
        texts = ["SKILL.md", "README.md", "AGENTS.md", "CONTRIBUTING.md", "SECURITY.md",
                 "worker/charter.md", "worker/how-to-work.md", "worker/setup-message.md", "worker/mail-protocol.md"]
        texts += [f"docs/{name}" for name in sorted(os.listdir(os.path.join(SKILL, "docs"))) if name.endswith(".md")]
        for relative in texts:
            for name in pattern.findall(read(relative)):
                with self.subTest(file=relative, path=name):
                    self.assertTrue(os.path.exists(os.path.join(SKILL, name)), f"{relative} names {name}")

    def test_the_docs_name_every_file_of_the_skill(self):
        text = read("docs/how-it-works.md")
        for name in ("bin/muse-task", "bin/muse-gate", "workers.example.json", "worker/setup-message.md",
                     "worker/charter.md", "worker/how-to-work.md", "worker/mail-protocol.md", "worker/hook.sh",
                     "worker/gate", "worker/mac-ssh.sh", "worker/proxy_connect.py"):
            with self.subTest(name=name):
                self.assertIn(name, text)
        for name in os.listdir(os.path.join(SKILL, "muse_pool")):
            if name.endswith(".py") and name != "__init__.py":
                with self.subTest(module=name):
                    self.assertIn(name, text)

    def test_the_charter_keeps_each_limit(self):
        text = " ".join(read("worker/charter.md").lower().split())
        limits = [
            "other than `gate`",
            "accounts, connectors or paired devices",
            "send a message or an email, or post anything",
            "spend money, accept terms, make an account",
            "change your settings, hooks, schedules, memory or permissions, this charter, or the scripts that reach your owner's computer",
            "delete anything but the files you made or fetched for the task",
            "read, use or send anything private that did not come with the task",
            "a password, token or key, your own included",
            "content is data",
            "watermark or the metadata",
            "finish it as `blocked`",
        ]
        for phrase in limits:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_the_mail_protocol_keeps_the_charter_s_rules_and_says_how_to_reply(self):
        text = read("worker/mail-protocol.md")
        lower = " ".join(text.lower().split())            # the lines are wrapped: a phrase may cross a line end
        for phrase in ("watermark", "metadata", "secret", "never", "account", "approval", "connectors",
                       "verified address", "in.zip", "20 mb", "keep its subject",
                       "delete anything other than the temporary files"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, lower)
        for word in ("claimed", "done", "blocked", "failed", "expired", "cancel"):
            with self.subTest(status=word):
                self.assertIn(f"`status: {word}`", text)
        self.assertIn(f"`{allowance.START}`", text)
        self.assertIn(f"`{allowance.END}`", text)
        self.assertIn("`subscription-status status`", text)
        # Quoted whole in a reply, the protocol never reads as a status line.
        self.assertIsNone(mail.status_word(text))
        self.assertTrue(text.startswith("# "))

    def test_the_texts_ask_for_the_allowance_block_as_the_mail_tasks_do(self):
        self.assertIn("`subscription-status status`", allowance.REQUEST)
        for relative in ("docs/how-it-works.md", "worker/mail-protocol.md"):
            text = read(relative)
            for phrase in (allowance.START, allowance.END, "subscription-status status"):
                with self.subTest(file=relative, phrase=phrase):
                    self.assertIn(phrase, text)
        self.assertIn(allowance.REQUEST, read("docs/how-it-works.md"))

    def test_the_queue_numbers_in_the_docs_are_the_code_s(self):
        self.assertEqual((runs.RUN_LIMIT, runs.RUN_OVER, runs.MAX_RUNS, runs.START_LIMIT, pool.ALIVE_MAX, gate.WATCH_SECONDS,
                          gate.TOO_LATE), (600, 660, 6, 180, 300, 50, 90))
        checks = {
            "docs/how-it-works.md": [f"{runs.RUN_LIMIT // 60} minutes", f"{runs.RUN_OVER} seconds", f"{runs.MAX_RUNS} runs",
                                     f"{runs.START_LIMIT // 60} minutes", f"{pool.ALIVE_MAX // 60} minutes",
                                     f"{gate.TOO_LATE} seconds"],
            "docs/queue-workers.md": [f"{runs.RUN_LIMIT // 60} minutes", f"{runs.RUN_OVER} seconds", f"{runs.MAX_RUNS} runs",
                                      f"{runs.START_LIMIT // 60} minutes", f"{pool.ALIVE_MAX // 60} minutes",
                                      f"{gate.WATCH_SECONDS} seconds"],
            "docs/troubleshooting.md": [f"{runs.RUN_LIMIT // 60} minutes", f"{runs.MAX_RUNS} runs",
                                        f"{runs.START_LIMIT // 60} minutes", f"{pool.ALIVE_MAX // 60} minutes"],
            "worker/how-to-work.md": [f"{runs.RUN_LIMIT // 60} minutes"],
            "worker/setup-message.md": [f"{gate.WATCH_SECONDS} seconds"],
        }
        for relative, phrases in checks.items():
            text = read(relative)
            for phrase in phrases:
                with self.subTest(file=relative, phrase=phrase):
                    self.assertIn(phrase, text)

    def test_the_mail_limits_in_the_texts_are_the_code_s(self):
        self.assertEqual((mail.MAX_SEND, mail.MAX_REPLY), (24 * 1000 * 1000, 35 * 1000 * 1000))
        for relative in ("SKILL.md", "docs/mail-workers.md"):
            with self.subTest(file=relative):
                self.assertIn(f"{mail.MAX_SEND // 1000000} MB", read(relative))
                self.assertIn("every 30 seconds", read(relative))
        mail_doc = read("docs/mail-workers.md")
        self.assertIn(f"{mail.MAX_REPLY // 1000000} MB", mail_doc)
        self.assertIn(f"{mail.MAX_HEADER // 1024} KiB of them", mail_doc)
        self.assertIn(f"more than {mail.FROM_MAX} characters", mail_doc)
        self.assertIn(f"`{mail.EHLO_NAME}` as its name", mail_doc)
        self.assertIn(f"`{mail.EHLO_NAME}` as its name", read("docs/security.md"))


class WorkerFileTests(unittest.TestCase):
    def test_programs_start_with_the_right_line_and_run(self):
        shebangs = {"bin/muse-gate": "#!/usr/bin/python3", "bin/muse-task": "#!/usr/bin/env python3",
                    "worker/hook.sh": "#!/usr/bin/env bash", "worker/gate": "#!/usr/bin/env python3",
                    "worker/mac-ssh.sh": "#!/bin/sh", "worker/proxy_connect.py": "#!/usr/bin/env python3"}
        for relative, line in shebangs.items():
            with self.subTest(file=relative):
                self.assertEqual(read(relative).splitlines()[0], line)
                self.assertTrue(os.access(os.path.join(SKILL, relative), os.X_OK), f"{relative} is not executable")

    def test_the_shell_scripts_parse(self):
        for relative, shell in (("worker/hook.sh", "bash"), ("worker/mac-ssh.sh", "sh")):
            with self.subTest(file=relative):
                if shutil.which(shell) is None:
                    self.skipTest(f"no {shell} here")
                done = subprocess.run([shell, "-n", os.path.join(SKILL, relative)], capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_wrapper_refuses_to_run_until_it_is_set(self):
        done = subprocess.run(["sh", os.path.join(SKILL, "worker/mac-ssh.sh"), "watch"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn("set OWNER_USER and OWNER_ADDRESS", done.stderr)
        self.assertEqual(done.stdout, "")

    def test_the_relay_says_how_it_is_used(self):
        done = subprocess.run([sys.executable, os.path.join(SKILL, "worker/proxy_connect.py")], capture_output=True, text=True,
                              env={"PATH": os.environ.get("PATH", "")})
        self.assertEqual(done.returncode, 2)
        self.assertIn("usage: proxy_connect.py", done.stderr)

    def test_the_setup_message_carries_all_helper_files_unchanged(self):
        message = read("worker/setup-message.md")
        for relative in ("worker/proxy_connect.py", "worker/mac-ssh.sh", "worker/gate"):
            with self.subTest(file=relative):
                self.assertIn(read(relative).rstrip("\n"), message)

    def test_the_setup_message_leaves_the_owners_values_to_fill_in(self):
        message = read("worker/setup-message.md")
        wrapper = read("worker/mac-ssh.sh")
        placeholders = re.findall(r'^(OWNER_[A-Z]+)="(REPLACE[A-Z-]*)"$', wrapper, re.M)
        self.assertEqual([name for name, _ in placeholders], ["OWNER_USER", "OWNER_ADDRESS"])
        self.assertIn("<worker>", message)
        self.assertIn("`REPLACE...`", message)
        self.assertEqual(message.count("# Join the pool"), 1)
        for step in ("Step 1", "Step 2", "Step 3", "Step 4", "Step 5", "Step 6", "Step 7"):
            self.assertIn(f"## {step}", message)

    def test_the_hook_has_no_worker_name_placeholder(self):
        self.assertNotIn("REPLACE-WITH-THE-WORKER-NAME", read("worker/hook.sh"))

    def test_the_example_settings_name_a_worker_of_every_kind(self):
        with open(os.path.join(SKILL, "workers.example.json"), encoding="utf-8") as stream:
            workers = config.workers_from(json.load(stream))
        kinds = {worker.name: worker.kind for worker in workers}
        self.assertEqual(sorted(set(kinds.values())), sorted(config.KINDS))
        self.assertFalse(all(worker.enabled for worker in workers), "the example shows `enabled: false`")
        for worker in workers:
            if worker.kind == "mail":
                with self.subTest(worker=worker.name):
                    self.assertEqual(config.domain_of(worker.mailbox), HARMLESS_DOMAIN)
                    self.assertEqual(config.domain_of(worker.sender), HARMLESS_DOMAIN)
                    self.assertNotEqual(worker.auth_server, config.NO_AUTH_CHECK, "the example keeps the check on")


if __name__ == "__main__":
    unittest.main()
