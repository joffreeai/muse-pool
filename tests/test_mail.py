"""The mail worker: its settings, the task email, reading replies, cancel, and a password that never shows.

    python3 -m unittest discover -s tests -v

No test sends an email or opens a connection. `FakeNetwork` (support.py) stands in for `mail.Network`, the seam the
code reaches the network through; the tests of `mail.Network` itself give it fake smtplib and imaplib classes.
"""
import email
import email.headerregistry
import email.policy
import imaplib
import io
import json
import os
import re
import smtplib
import socket
import ssl
import subprocess
import sys
import traceback
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import (AUTH_SERVER, GOOD_AUTH, MAILBOX, PASSWORD, SENDER, FakeNetwork, PoolTestCase, allowance, config,
                     header_fields, mail, mail_entry, paths, pool, reply_message)

GMAIL = "you" + "@" + "gmail.com"                  # a Gmail login, which gets Gmail's servers by default
NOW = datetime(2026, 1, 15, 6, 0, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=1)
# Made-up sample in the form `subscription-status status` prints.
BLOCK = ("--- allowance ---\nThe user does not have a subscription.\nUsage: 25% of free weekly limit.\n"
         "Weekly limit resets Jan 18 at 10:00 AM +00\nAdditional tokens: 0% used (10B tokens left)\n--- end ---\n")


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


class MailCase(PoolTestCase):
    """A pool of one mail worker, set up as `muse-task init` sets it up, and a fake network."""

    def setUp(self):
        super().setUp()
        self.password_script()
        self.net = FakeNetwork()
        self.settings(mail_entry())
        self.mail_worker = self.worker("muse-mail")
        self.mail_worker.root.mkdir(parents=True)

    def submit(self, text="Make the thing.\n", **more):
        more.setdefault("network", self.net)
        more.setdefault("worker_name", "muse-mail")
        more.setdefault("now", NOW)
        return pool.submit(config.load_settings(), text, **more)

    def task_email(self, index=-1):
        return self.net.sent[index]["message"]

    def info(self, task_id, now=LATER):
        return pool.task_info(config.load_settings(), task_id, network=self.net, now=now)

    def answer(self, text="status: done\n\nIt is done.\n", received=None, size=None, **more):
        """A reply to the last task email, in the owner's mailbox."""
        return self.net.deliver(reply_message(self.task_email(), text=text, **more),
                                received=received or NOW + timedelta(minutes=30), size=size)

    def record(self, task_id):
        return self.mail_worker.root / task_id


class MailSettingsTests(PoolTestCase):
    def test_a_mail_worker_has_its_defaults(self):
        worker = self.settings(mail_entry())[0]
        self.assertEqual((worker.kind, worker.root), ("mail", self.home / "muse-pool" / "muse-mail"))
        self.assertEqual((worker.mailbox, worker.sender, worker.login), (MAILBOX, SENDER, SENDER))
        self.assertEqual((worker.smtp, worker.imap), (("smtp.example.com", 587), ("imap.example.com", 993)))
        self.assertEqual((worker.folder, worker.auth_server), ("INBOX", AUTH_SERVER))
        self.assertIsInstance(worker.password_command, tuple)
        worker = self.settings(mail_entry(login="owner-login", folder="Muse replies", root="~/mail-records",
                                          auth_server="none"))[0]
        self.assertEqual((worker.login, worker.folder, worker.root, worker.auth_server),
                         ("owner-login", "Muse replies", self.home / "mail-records", "none"))

    def test_settings_a_mail_worker_cannot_have_are_refused(self):
        secret = "s3cret-in-a-command"
        cases = {
            "no mailbox": mail_entry(mailbox=None),
            "no sender": mail_entry(sender=None),
            "no smtp": mail_entry(smtp=None),
            "no imap": mail_entry(imap=None),
            "no password command": mail_entry(password_command=None),
            "no auth server": mail_entry(auth_server=None),
            "a display name": mail_entry(mailbox="Muse <" + MAILBOX + ">"),
            "a space": mail_entry(sender="owner @example.com"),
            "a newline": mail_entry(sender=SENDER + "\nBcc: x"),
            "two addresses": mail_entry(mailbox=MAILBOX + "," + SENDER),
            "the same address twice": mail_entry(sender=MAILBOX.upper()),
            "a server without a port": mail_entry(smtp="smtp.example.com"),
            "port 0": mail_entry(imap="imap.example.com:0"),
            "a port too high": mail_entry(imap="imap.example.com:70000"),
            "a server with a space": mail_entry(smtp="smtp example.com:587"),
            "a password command that is text": mail_entry(password_command="security find-generic-password -w"),
            "an empty password command": mail_entry(password_command=[]),
            "a password command with no program": mail_entry(password_command=["", secret]),
            "a password command with a number": mail_entry(password_command=["get", 5, secret]),
            "an auth server with a space": mail_entry(auth_server="mx example.com"),
            "an empty auth server": mail_entry(auth_server=""),
            "a login with a quote": mail_entry(login='owner"x'),
            "a login with a space": mail_entry(login="owner x"),
            "a folder with a quote": mail_entry(folder='In"box'),
            "a folder with a wildcard": mail_entry(folder="Inbox*"),
            "a folder with a leading space": mail_entry(folder=" Inbox"),
            "an unknown key": mail_entry(password="hunter2"),
        }
        for what, entry in cases.items():
            with self.subTest(what=what):
                with self.assertRaises(config.SettingsError) as caught:
                    config.workers_from({"workers": [entry]})
                self.assertNotIn(secret, str(caught.exception))
                self.assertNotIn("hunter2", str(caught.exception))

    def test_a_refusal_never_quotes_a_password_command(self):
        secret = "s3cret-in-a-command"
        with self.assertRaises(config.SettingsError) as caught:
            config.workers_from({"workers": [mail_entry(password_command=["get-password", "--token", secret], smtp="bad")]})
        self.assertIn("smtp", str(caught.exception))
        self.assertNotIn(secret, str(caught.exception))

    def test_mail_settings_are_refused_on_the_other_kinds(self):
        for kind, extra in (("gate", {"mailbox": MAILBOX}), ("gate", {"login": SENDER}), ("gate", {"folder": "INBOX"}),
                            ("shell", {"sender": SENDER, "root": "~/q"}), ("gate", {"auth_server": AUTH_SERVER}),
                            ("shell", {"password_command": ["x"], "root": "~/q"})):
            with self.subTest(kind=kind, key=list(extra)[0]):
                with self.assertRaisesRegex(config.SettingsError, "only a mail worker has"):
                    config.workers_from({"workers": [dict({"name": "muse-2", "kind": kind}, **extra)]})

    def test_a_mail_worker_has_no_files_folder(self):
        with self.assertRaisesRegex(config.SettingsError, "only a shell worker has files"):
            config.workers_from({"workers": [mail_entry(files="~/files")]})

    def test_two_workers_cannot_share_a_folder(self):
        with self.assertRaisesRegex(config.SettingsError, "same or inside one another"):
            config.workers_from({"workers": [mail_entry(), {"name": "muse-2", "root": "~/muse-pool/muse-mail/x"}]})


class TaskEmailTests(MailCase):
    def test_the_email_has_its_headers_and_the_protocol_then_the_task(self):
        done = self.submit("Make a voice.\n", title="A voice ✓", deadline="2h")
        task_id = done["id"]
        message = self.task_email()
        self.assertEqual((self.net.sent[0]["from"], self.net.sent[0]["to"]), (SENDER, MAILBOX))
        self.assertEqual((str(message["From"]), str(message["To"])), (SENDER, MAILBOX))
        self.assertEqual(str(message["Subject"]), f"[muse-task {task_id}] A voice ✓")
        self.assertEqual(email.utils.parsedate_to_datetime(str(message["Date"])), NOW)
        message_id = str(message["Message-ID"])
        self.assertRegex(message_id, rf"^<[0-9.]+\.{task_id}@example\.com>$")
        self.assertEqual((message.get_content_type(), message.get_content_charset()), ("text/plain", "utf-8"))
        body = message.get_content().replace("\r\n", "\n")
        protocol = (config.skill_dir() / "worker" / "mail-protocol.md").read_text(encoding="utf-8")
        self.assertTrue(body.startswith(protocol.rstrip("\n") + "\n\n---\n"))
        self.assertIn(f"\nid: {task_id}\ncreated_by: muse-task\ncreated_at: 2026-01-15T06:00:00Z\n"
                      "deadline: 2026-01-15T08:00:00Z\ntitle: \"A voice ✓\"\n---\n\nMake a voice.\n", body)
        self.assertTrue(body.endswith("\n\n" + allowance.REQUEST + "\n"))
        record = self.record(task_id)
        self.assertEqual((record / "task.md").read_text(encoding="utf-8"), body, "task.md is the exact text sent")
        sent = json.loads((record / "sent.json").read_text())
        self.assertEqual({key: sent[key] for key in ("message_id", "subject", "sent_at", "deadline", "from", "to")},
                         {"message_id": message_id, "subject": f"[muse-task {task_id}] A voice ✓",
                          "sent_at": "2026-01-15T06:00:00Z", "deadline": "2026-01-15T08:00:00Z", "from": SENDER, "to": MAILBOX})
        self.assertEqual(sorted(os.listdir(record)), ["in", "sent.json", "task.md"])
        self.assertEqual(os.listdir(record / "in"), [])
        self.assertFalse(message.is_multipart(), "no inputs, no attachment")
        self.assertEqual(self.net.attempts, [{"worker": "muse-mail", "task": task_id, "record": ["in", "sent.json", "task.md"]}],
                         "the record is whole before the email is sent")

    def test_a_long_message_id_stays_whole_in_the_cancel_email(self):
        self.settings(mail_entry(sender="owner@" + "a-rather-long-subdomain-of-the-owner.example.com"))
        task_id = self.submit()["id"]
        pool.cancel(config.load_settings(), task_id, network=self.net)
        raw = self.net.sent[1]["data"].decode("ascii")
        message_id = str(self.task_email(0)["Message-ID"])
        self.assertGreater(len(message_id), 78)
        self.assertIn("\r\nIn-Reply-To: " + message_id + "\r\n", raw)
        self.assertIn("\r\nReferences: " + message_id + "\r\n", raw)

    def test_without_a_title_the_subject_is_the_tag(self):
        task_id = self.submit()["id"]
        self.assertEqual(str(self.task_email()["Subject"]), f"[muse-task {task_id}]")

    def test_the_inputs_travel_as_one_in_zip_with_their_paths(self):
        one = self.file("one.txt", b"first")
        self.file("folder/two.bin", bytes(range(256)) * 40)
        self.file("folder/deeper/three.txt", "drei ✓")
        task_id = self.submit(inputs=[str(one), str(self.home / "folder")])["id"]
        message = self.task_email()
        parts = list(message.iter_attachments())
        self.assertEqual([(part.get_filename(), part.get_content_type()) for part in parts], [("in.zip", "application/zip")])
        archive = zipfile.ZipFile(io.BytesIO(parts[0].get_content()))
        self.assertEqual(sorted(archive.namelist()), ["folder/deeper/three.txt", "folder/two.bin", "one.txt"])
        self.assertEqual(archive.read("one.txt"), b"first")
        self.assertEqual(archive.read("folder/two.bin"), bytes(range(256)) * 40)
        self.assertEqual(archive.read("folder/deeper/three.txt"), "drei ✓".encode())
        self.assertTrue(all(info.compress_type == zipfile.ZIP_DEFLATED for info in archive.infolist()))
        record = self.record(task_id)
        self.assertEqual(self.tree(record / "in"), ["folder", "folder/deeper", "folder/deeper/three.txt", "folder/two.bin", "one.txt"])
        self.assertTrue(one.exists(), "inputs are copied, never moved")

    def test_an_email_over_the_cap_is_refused_before_anything_is_sent(self):
        big = self.file("big.bin", os.urandom(60000))
        with mock.patch.object(mail, "MAX_SEND", 40000):
            with self.assertRaisesRegex(paths.Refused, "over 0 MB.*give large inputs to a queue worker"):
                self.submit(inputs=[str(big)])
            with self.assertRaisesRegex(paths.Refused, r"muse-mail cannot take a task now: its email would be over"):
                self.submit(inputs=[str(big)])
        self.assertEqual(self.net.sent, [])
        self.assertEqual(os.listdir(self.mail_worker.root), [])

    def test_the_whole_encoded_message_is_measured_against_the_cap(self):
        small = self.file("small.txt", b"x" * 100)
        self.submit(inputs=[str(small)], task_id="task-one")
        size = len(self.net.sent[0]["data"])
        self.assertLess(size, 5000)
        with mock.patch.object(mail, "MAX_SEND", size - 200):        # in.zip alone is far smaller than that
            with self.assertRaisesRegex(paths.Refused, r"its email would be over 0 MB \(0\.0 MB\)"):
                self.submit(inputs=[str(small)], task_id="task-two")
        with mock.patch.object(mail, "MAX_SEND", size + 200):
            self.submit(inputs=[str(small)], task_id="task-three")
        self.assertEqual(len(self.net.sent), 2)

    def test_in_auto_mode_a_mail_worker_that_cannot_take_the_inputs_is_passed_over(self):
        self.settings(mail_entry(), "muse-1")
        self.make_queue("muse-1")
        self.ready("muse-1")
        allowance.record("muse-mail", {"weekly_used_percent": 10, "weekly_resets_at": "2026-01-18T10:00:00Z",
                                       "extra_used_percent": 0, "checked_at": config.iso()})
        self.assertEqual(self.submit(worker_name="auto", now=None)["worker"], "muse-mail", "it is first in turn")
        big = self.file("big.bin", os.urandom(60000))
        with mock.patch.object(mail, "MAX_SEND", 40000):
            done = self.submit(worker_name="auto", inputs=[str(big)], now=None)
            self.assertEqual(done["worker"], "muse-1")
            self.settings(mail_entry())
            with self.assertRaisesRegex(pool.NoWorker, "muse-mail: its email would be over"):
                self.submit(worker_name="auto", inputs=[str(big)], now=None)
        self.assertEqual(len(self.net.sent), 1)


class SendFailureTests(MailCase):
    def setUp(self):
        super().setUp()
        self.settings(mail_entry(), mail_entry("muse-mail-2", mailbox="muse-two" + "@" + "example.com"))
        self.worker("muse-mail-2").root.mkdir(parents=True)
        self.failure = mail.MailError("the SMTP server refused the login (code 535)")

    def test_auto_mode_says_so_and_tries_the_next_worker(self):
        self.net.send_failures["muse-mail"] = self.failure
        told = []
        done = self.submit(worker_name="auto", tell=told.append, task_id="task-one")
        self.assertEqual(done["worker"], "muse-mail-2")
        self.assertEqual(told, ["muse-mail: the task's email could not be sent (the SMTP server refused the login "
                                "(code 535)): trying the next eligible worker"])
        self.assertEqual(os.listdir(self.mail_worker.root), [], "no record is left where the send failed")
        self.assertTrue(mail.is_record(self.worker("muse-mail-2").root / "task-one"))
        self.assertEqual([item["worker"] for item in self.net.sent], ["muse-mail-2"])
        self.assertEqual([(item["worker"], item["record"]) for item in self.net.attempts],
                         [("muse-mail", ["in", "sent.json", "task.md"]), ("muse-mail-2", ["in", "sent.json", "task.md"])],
                         "each record was made before its send, and the failed one was removed after it")

    def test_auto_mode_with_no_worker_left_is_no_worker_exit_75(self):
        self.net.send_failures.update({"muse-mail": self.failure, "muse-mail-2": self.failure})
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("submit", "--instructions", self.instructions(), "--id", "task-one")
        self.assertEqual(run.code, 75, run.err)
        self.assertEqual(run.out, b"")
        self.assertIn("muse-mail: the task's email could not be sent", run.err)
        self.assertIn("no worker can take a task now", run.err)
        self.assertIn("muse-mail-2: its email could not be sent (the SMTP server refused the login (code 535))", run.err)
        self.assertEqual(os.listdir(self.mail_worker.root), [])
        self.assertEqual(os.listdir(self.worker("muse-mail-2").root), [])

    def test_a_named_worker_whose_send_fails_is_exit_1_and_the_id_is_free_again(self):
        self.net.send_failures["muse-mail"] = self.failure
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-mail", "--id", "task-one")
            self.assertEqual(run.code, 1)
            self.assertEqual(run.err, "muse-task: muse-mail: the task's email could not be sent: the SMTP server refused "
                                      "the login (code 535)\n")
            self.assertEqual(os.listdir(self.mail_worker.root), [])
            del self.net.send_failures["muse-mail"]
            run = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-mail", "--id", "task-one")
        self.assertEqual((run.code, run.text), (0, "task-one muse-mail\n"))

    def test_a_send_interrupted_midway_leaves_no_record(self):
        self.net.send_failures["muse-mail"] = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.submit(task_id="task-one")
        self.assertEqual(self.net.attempts[0]["record"], ["in", "sent.json", "task.md"])
        self.assertEqual(os.listdir(self.mail_worker.root), [])


class ReplyTests(MailCase):
    def test_a_reply_named_by_its_subject_ends_the_task(self):
        task_id = self.submit(title="Voice")["id"]
        self.assertEqual(self.info(task_id)["state"], "waiting")
        self.answer(in_reply_to=False)
        info = self.info(task_id)
        self.assertEqual((info["state"], info["kind"], info["deadline"]), ("done", "mail", "2026-01-15T08:00:00Z"))
        self.assertEqual((self.record(task_id) / "result.md").read_text(), "status: done\n\nIt is done.\n")
        self.assertEqual(self.net.searches[0], (MAILBOX, "14-Jan-2026"), "from the mailbox, since the day before")

    def test_a_reply_found_by_in_reply_to_or_references_alone(self):
        for header in ("In-Reply-To", "References"):
            with self.subTest(header=header):
                task_id = self.submit()["id"]
                message_id = str(self.task_email()["Message-ID"])
                self.answer(subject="Re: your request", in_reply_to=False,
                            extra_headers=[(header, "<other@example.com> " + message_id)])
                self.assertEqual(self.info(task_id)["state"], "done")

    def test_mail_about_another_task_or_from_another_sender_is_not_the_reply(self):
        task_id = self.submit(task_id="task-one")["id"]
        self.answer(subject="Re: [muse-task task-onex]", in_reply_to=False)
        self.answer(subject="Re: [muse-task task-two]", in_reply_to="<123.task-two@example.com>")
        self.answer(sender="someone" + "@" + "example.com")
        self.answer(sender="Muse <" + MAILBOX + ">, other" + "@" + "example.com")
        info = self.info(task_id)
        self.assertEqual((info["state"], info.get("notes")), ("waiting", None))
        self.assertEqual(self.net.downloaded, [], "nothing that is not the reply is downloaded")

    def test_claimed_then_done(self):
        task_id = self.submit()["id"]
        self.answer("status: claimed\n\nStarting now.\n")
        self.assertEqual(self.info(task_id)["state"], "claimed")
        view = pool.inspect(self.worker("muse-mail"))
        self.assertEqual((view["waiting"], view["claimed"]), (0, 1))
        self.answer("Status: Done\n\nHere it is.\n")
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual((self.record(task_id) / "result.md").read_text(), "Status: Done\n\nHere it is.\n")
        view = pool.inspect(self.worker("muse-mail"))
        self.assertEqual((view["waiting"], view["claimed"]), (0, 0))

    def test_each_final_status(self):
        for word in ("done", "blocked", "failed", "expired"):
            with self.subTest(word=word):
                task_id = self.submit()["id"]
                self.answer(f"status: {word}\n\nWhy.\n")
                self.assertEqual(self.info(task_id)["state"], word)

    def test_a_reply_with_no_status_line_is_failed_and_its_result_says_so(self):
        task_id = self.submit()["id"]
        self.answer("Here is your file.\n\nstatus: done comes too late, on line 7\n" + "x\n" * 6)
        self.assertEqual(self.info(task_id)["state"], "failed")
        result = (self.record(task_id) / "result.md").read_text()
        self.assertTrue(result.startswith("muse-task: the reply had no status line, so the task counts as failed.\n\n"
                                          "Here is your file."), result)

    def test_the_status_line_is_among_the_first_five_non_empty_lines(self):
        cases = [("Hello.\n\n\n\nThanks for the task.\n\nstatus: done\n", "done"),
                 ("a\nb\nc\nd\nstatus: blocked\n", "blocked"),
                 ("a\nb\nc\nd\ne\nstatus: done\n", "failed"),
                 ("**Status: DONE**\n\nok\n", "done"),
                 ("status:done.\n", "done"),
                 ("The status: done\n", "failed"),
                 ("status: finished\n", "failed")]
        for text, expected in cases:
            with self.subTest(text=text):
                task_id = self.submit()["id"]
                self.answer(text)
                self.assertEqual(self.info(task_id)["state"], expected)

    def test_a_status_word_that_is_none_of_the_four_says_so(self):
        task_id = self.submit()["id"]
        self.answer("status: finished\n\nAll good.\n")
        self.assertEqual(self.info(task_id)["state"], "failed")
        result = (self.record(task_id) / "result.md").read_text()
        self.assertTrue(result.startswith("muse-task: the reply's status line says 'finished', which is not done, blocked, "
                                          "failed or expired, so the task counts as failed."), result)

    def test_the_quoted_original_is_left_out_of_the_result(self):
        task_id = self.submit()["id"]
        self.answer("status: done\n\nMade the voice.\n> a line quoted inline\n\nOn Thu, 15 Jan 2026 at 06:00, Owner\n"
                    "<" + SENDER + "> wrote:\n> status: failed\n> the whole task\n")
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual((self.record(task_id) / "result.md").read_text(), "status: done\n\nMade the voice.\n")

    def test_an_html_only_reply_is_read_as_crude_text(self):
        task_id = self.submit()["id"]
        data = reply_message(self.task_email(), text="placeholder")
        message = email.message_from_bytes(data, policy=email.policy.SMTP)
        message.set_content("<html><head><style>p {color: red}</style></head><body><p>Status: blocked</p>"
                            "<p>It needs a <b>voice</b> sample.</p><blockquote>status: done<br>the task</blockquote>"
                            "<script>alert(1)</script></body></html>", subtype="html")
        self.net.deliver(message.as_bytes(), received=NOW)
        self.assertEqual(self.info(task_id)["state"], "blocked")
        self.assertEqual((self.record(task_id) / "result.md").read_text(), "Status: blocked\n\nIt needs a voice sample.\n")

    def test_an_html_reply_whose_head_is_never_closed_is_read(self):
        """HTML lets the end tag of <head> out, and <body> starts the body all the same."""
        task_id = self.submit()["id"]
        message = email.message_from_bytes(reply_message(self.task_email(), text="placeholder"), policy=email.policy.SMTP)
        message.set_content('<html><head><meta charset="utf-8"><title>Re</title><body><p>status: done</p>'
                            "<p>Made it.</p></body></html>", subtype="html")
        self.net.deliver(message.as_bytes(), received=NOW)
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual((self.record(task_id) / "result.md").read_text(), "status: done\n\nMade it.\n")

    def test_several_final_replies_the_earliest_counts_and_the_status_says_how_many(self):
        task_id = self.submit()["id"]
        self.answer("status: blocked\n\nfirst\n")
        self.answer("status: done\n\nsecond\n")
        info = self.info(task_id)
        self.assertEqual(info["state"], "blocked")
        self.assertIn("2 final replies came; the earliest is used", info["notes"])
        self.assertIn("first", (self.record(task_id) / "result.md").read_text())

    def test_a_reply_read_once_is_kept_and_the_mailbox_is_not_read_again(self):
        task_id = self.submit()["id"]
        self.answer()
        self.assertEqual(self.info(task_id)["state"], "done")
        opened = self.net.opened
        self.answer("status: failed\n")
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(self.net.opened, opened)
        reply = json.loads((self.record(task_id) / "reply.json").read_text())
        self.assertEqual((reply["status"], reply["received_at"], reply["read_at"]),
                         ("done", "2026-01-15T06:30:00Z", "2026-01-15T07:00:00Z"))

    def test_a_reply_over_the_size_cap_is_skipped_without_downloading_it(self):
        task_id = self.submit()["id"]
        self.answer(size=36 * 1000 * 1000)
        info = self.info(task_id)
        self.assertEqual(info["state"], "waiting")
        self.assertEqual(info["notes"], ["skipped 1 message over 35 MB, without reading"])
        self.assertEqual(self.net.downloaded, [])

    def test_a_mailbox_that_cannot_be_read_leaves_the_task_as_it_was_with_a_note(self):
        task_id = self.submit()["id"]
        self.net.mailbox_failure = mail.MailError("its password command failed (exit 1)")
        info = self.info(task_id)
        self.assertEqual(info["state"], "waiting")
        self.assertEqual(info["notes"], ["the mailbox of muse-mail could not be read: its password command failed (exit 1)"])
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("status", task_id)
        self.assertEqual(run.code, 0)
        self.assertIn("note=the mailbox of muse-mail could not be read: its password command failed (exit 1)", run.lines)

    def test_fetch_of_an_open_task_says_why_the_mailbox_was_not_read(self):
        task_id = self.submit()["id"]
        self.net.mailbox_failure = mail.MailError("the IMAP server refused the login")
        with self.assertRaisesRegex(paths.Refused, r"^the task has not ended: it is waiting; the mailbox of muse-mail "
                                                   r"could not be read: the IMAP server refused the login$"):
            pool.fetch(config.load_settings(), task_id, str(self.home / "fetched"), network=self.net)
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("fetch", task_id, "--to", str(self.home / "fetched"))
        self.assertEqual((run.code, run.out), (1, b""))
        self.assertEqual(run.err, "muse-task: the task has not ended: it is waiting; the mailbox of muse-mail could not be "
                                  "read: the IMAP server refused the login\n")
        self.assertFalse((self.home / "fetched").exists())

    def test_a_damaged_message_is_passed_over_and_the_real_reply_still_counts(self):
        task_id = self.submit()["id"]
        good = reply_message(self.task_email())
        self.net.deliver(good.replace(b"Content-Type: text/plain", b"Content-Type: multipart/mixed; boundary=\"x\""),
                         received=NOW)
        info = self.info(task_id)
        self.assertEqual((info["state"], info["notes"]), ("waiting", ["1 message from the mailbox could not be read"]))
        self.assertFalse((self.record(task_id) / "reply.json").exists(), "a damaged message never ends the task")
        self.answer()
        info = self.info(task_id)
        self.assertEqual(info["state"], "done")
        self.assertIn("1 message from the mailbox could not be read", info["notes"])

    def test_a_malformed_message_id_does_not_stop_the_reply_being_kept(self):
        for value in (b"<>", b"<a@[b>", b"<<a@b>>"):
            with self.subTest(value=value):
                task_id = self.submit()["id"]
                data = re.sub(rb"\r\nMessage-ID: [^\r\n]*", b"\r\nMessage-ID: " + value, reply_message(self.task_email()))
                self.assertIn(b"\r\nMessage-ID: " + value + b"\r\n", data)
                self.net.deliver(data, received=NOW)
                with mock.patch.object(mail, "NETWORK", self.net):
                    run = self.cli("status", task_id)
                self.assertEqual(run.code, 0, run.err)
                self.assertIn("state=done", run.lines)
                reply = json.loads((self.record(task_id) / "reply.json").read_text())
                self.assertEqual(reply["status"], "done")
                self.assertEqual((self.record(task_id) / "result.md").read_text(), "status: done\n\nIt is done.\n")

    def unsplit_reply(self, task_message):
        """A reply whose text and file are fine, with a part between them that the parser cannot split."""
        return "\r\n".join([
            "Authentication-Results: " + GOOD_AUTH, "From: " + MAILBOX, "To: " + SENDER,
            "Subject: Re: " + str(task_message["Subject"]), "In-Reply-To: " + str(task_message["Message-ID"]),
            "Message-ID: <reply.1@example.com>", "Date: Thu, 15 Jan 2026 07:00:00 +0000", "MIME-Version: 1.0",
            'Content-Type: multipart/mixed; boundary="outer"', "",
            "--outer", 'Content-Type: text/plain; charset="utf-8"', "", "status: done", "", "Made it.",
            "--outer", "Content-Type: multipart/mixed; boundary=", "", "a part the parser cannot split",
            "--outer", "Content-Type: application/octet-stream", 'Content-Disposition: attachment; filename="voice.mp3"',
            "Content-Transfer-Encoding: base64", "", "TVAz",
            "--outer--", ""]).encode("ascii")

    def test_a_reply_with_a_part_the_parser_cannot_split_is_passed_over_on_every_python(self):
        task_id = self.submit()["id"]
        self.net.deliver(self.unsplit_reply(self.task_email()), received=NOW)
        info = self.info(task_id)
        self.assertEqual((info["state"], info["notes"]), ("waiting", ["1 message from the mailbox could not be read"]))
        self.answer()
        self.assertEqual(self.info(task_id)["state"], "done")

    def test_the_files_of_a_message_with_a_part_that_cannot_be_split_are_read_without_an_error(self):
        self.submit()
        message = mail.parse_message(self.unsplit_reply(self.task_email()))
        self.assertEqual([part.get_content_type() for part in mail.leaves(message)],
                         ["text/plain", "application/octet-stream"])
        self.assertEqual(mail.attachments(message), [("voice.mp3", b"MP3")])

    def test_a_message_with_a_huge_header_is_skipped_without_being_read(self):
        task_id = self.submit()["id"]
        self.answer(extra_headers=[("References", " ".join(f"<{number}.x@example.com>" for number in range(1500)))])
        info = self.info(task_id)
        self.assertEqual((info["state"], info["notes"]), ("waiting", ["skipped 1 message with over 16 KiB of header, "
                                                                       "without reading"]))
        self.assertEqual(self.net.downloaded, [])
        self.answer(extra_headers=[("X-Not-Read-First", "words " * 20000)])      # a long header of another name
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(self.net.downloaded, [2])


class AuthenticationTests(unittest.TestCase):
    def trusted(self, *headers, server=AUTH_SERVER, domain="example.com", arc=()):
        lines = [f"ARC-Authentication-Results: {value}" for value in arc]
        lines += [f"Authentication-Results: {value}" for value in headers]
        data = ("\r\n".join(lines + ["From: " + MAILBOX, "Subject: x", "", ""])).encode()
        message = email.message_from_bytes(data, policy=email.policy.default)
        return mail.authenticated(message, server, domain)

    def test_only_the_topmost_header_of_the_owners_provider_counts(self):
        self.assertTrue(self.trusted(GOOD_AUTH))
        self.assertFalse(self.trusted(f"{AUTH_SERVER}; dkim=fail header.d=example.com; dmarc=fail header.from=example.com",
                                      GOOD_AUTH), "a forged header below the provider's is ignored")
        self.assertTrue(self.trusted(GOOD_AUTH, f"{AUTH_SERVER}; dkim=fail; dmarc=fail"))
        self.assertTrue(self.trusted("relay.example.net; dkim=fail", GOOD_AUTH), "another server's header is not the provider's")
        self.assertFalse(self.trusted("relay.example.net; dkim=pass header.d=example.com; dmarc=pass header.from=example.com"))
        self.assertFalse(self.trusted(GOOD_AUTH, server="mx.other.example.net"))
        self.assertFalse(self.trusted())

    def test_arc_authentication_results_are_ignored(self):
        self.assertFalse(self.trusted(arc=[f"i=1; {AUTH_SERVER}; dkim=pass header.d=example.com; dmarc=pass header.from=example.com",
                                           GOOD_AUTH]))
        self.assertFalse(self.trusted(f"{AUTH_SERVER}; dkim=fail", arc=[GOOD_AUTH]))

    def test_dkim_must_pass_for_the_mailbox_domain_or_a_subdomain(self):
        cases = {
            "dkim=pass header.d=example.com": True,
            "dkim=pass header.d=mail.example.com": True,
            "dkim=pass header.d=Example.COM.": True,
            "dkim=pass header.i=@example.com": True,
            "dkim=pass header.i=@mail.example.com": True,
            "dkim=pass header.d=example.net": False,
            "dkim=pass header.d=notexample.com": False,
            "dkim=pass header.d=example.com.attacker.example.net": False,
            "dkim=pass header.i=@example.net": False,
            "dkim=pass header.d=example.net header.i=@example.com": False,
            "dkim=fail header.d=example.com": False,
            "dkim=neutral header.d=example.com": False,
            "dkim=pass": False,
            "spf=pass smtp.mailfrom=example.com": False,
        }
        for result, expected in cases.items():
            with self.subTest(result=result):
                self.assertEqual(self.trusted(f"{AUTH_SERVER}; {result}"), expected)

    def test_dmarc_must_pass_for_the_mailbox_domain_itself(self):
        cases = {
            "dmarc=pass header.from=example.com": True,
            "dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=example.com": True,
            "dmarc=pass header.from=mail.example.com": False,
            "dmarc=pass header.from=example.net": False,
            "dmarc=fail header.from=example.com": False,
            "dmarc=pass": False,
        }
        for result, expected in cases.items():
            with self.subTest(result=result):
                self.assertEqual(self.trusted(f"{AUTH_SERVER}; {result}"), expected)

    def test_the_header_s_syntax(self):
        cases = {
            f'{AUTH_SERVER} 1; dkim=pass header.d="example.com"': True,
            f"{AUTH_SERVER.upper()}; DKIM=Pass header.D=EXAMPLE.com": True,
            f"{AUTH_SERVER} (a comment; with (nested) parts); dkim=pass (good; sig) header.d=example.com": True,
            f'{AUTH_SERVER}; dkim=fail reason="a; dkim=pass header.d=example.com"': False,
            f"{AUTH_SERVER}; none": False,
            f"{AUTH_SERVER};\r\n dkim=pass\r\n header.d=example.com": True,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.trusted(value), expected)


class SenderTests(unittest.TestCase):
    def sender(self, *from_values):
        data = "".join(f"From: {value}\r\n" for value in from_values) + "Subject: x\r\n\r\n"
        return mail.sender_of(email.message_from_bytes(data.encode(), policy=email.policy.default))

    def test_the_one_address_in_the_one_from_header(self):
        self.assertEqual(self.sender(MAILBOX.upper()), MAILBOX)
        self.assertEqual(self.sender("Muse <" + MAILBOX + ">"), MAILBOX)
        self.assertIsNone(self.sender())
        self.assertIsNone(self.sender(MAILBOX, MAILBOX), "two From headers: which one the provider checked is unknown")
        self.assertIsNone(self.sender(MAILBOX + ", other" + "@" + "example.com"))

    def test_a_from_header_too_long_for_a_reply_is_not_parsed(self):
        name = '"' + "n" * (mail.FROM_MAX - 30) + '" '
        self.assertEqual(self.sender(name + "<" + MAILBOX + ">"), MAILBOX)
        many = ", ".join(f"x{number}" + "@" + "example.com" for number in range(2000))     # seconds to parse
        with mock.patch.object(email.headerregistry.AddressHeader, "parse", side_effect=AssertionError("parsed")):
            self.assertIsNone(self.sender(many + ", " + MAILBOX))
            self.assertIsNone(self.sender('"' + "n" * mail.FROM_MAX + '" <' + MAILBOX + ">"))


class AuthenticatedRepliesTests(MailCase):
    def test_a_reply_that_fails_authentication_is_never_read(self):
        task_id = self.submit()["id"]
        self.answer(auth=(f"{AUTH_SERVER}; dkim=fail; spf=fail; dmarc=fail header.from=example.com",))
        self.answer(auth=(f"{AUTH_SERVER}; dkim=fail", GOOD_AUTH))
        info = self.info(task_id)
        self.assertEqual(info["state"], "waiting")
        self.assertEqual(info["notes"], ["ignored 2 messages that failed authentication"])
        self.assertEqual(self.net.downloaded, [])
        self.answer()
        info = self.info(task_id)
        self.assertEqual(info["state"], "done")
        self.assertIn("ignored 2 messages that failed authentication", info["notes"])

    def test_auth_server_none_turns_the_check_off_and_status_says_so(self):
        self.settings(mail_entry(auth_server="none"))
        task_id = self.submit()["id"]
        self.answer(auth=())
        info = self.info(task_id)
        self.assertEqual(info["state"], "done")
        self.assertIn("replies are not authenticated: this worker's auth_server is none", info["notes"])


class QuoteTests(unittest.TestCase):
    def test_what_is_left_out(self):
        cases = [
            ("status: done\n\nok\n> quoted\n>> deeper\nafter\n", "status: done\n\nok\nafter"),
            ("status: done\nok\n\nOn Thu, 15 Jan 2026, 06:00 Owner <" + SENDER + "> wrote:\nstatus: failed\n", "status: done\nok"),
            ("status: done\nok\nOn Thu, 15 Jan 2026 at 06:00, Owner\n<" + SENDER + "> wrote:\n> x\n", "status: done\nok"),
            ("status: done\nok\n-----Original Message-----\nFrom: someone\n", "status: done\nok"),
            ("status: done\nOn the second page, the logo is bigger.\n", "status: done\nOn the second page, the logo is bigger."),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(mail.strip_quoted(text), expected)


class AttachmentNameTests(unittest.TestCase):
    def names(self, *raw):
        taken = set()
        return [mail.safe_name(name, taken) for name in raw]

    def test_a_name_is_a_safe_basename(self):
        cases = {
            "../../etc/passwd": "passwd",
            "..\\..\\boot.ini": "boot.ini",
            "/abs/path/voice.mp3": "voice.mp3",
            ".hidden": "hidden",
            "..": "attachment",
            ".": "attachment",
            "": "attachment",
            None: "attachment",
            "---": "attachment",
            "-rf": "rf",
            "a b?c*.mp3": "a_b_c_.mp3",
            "旁白.mp3": "__.mp3",
            "x\x00y\n.txt": "x_y_.txt",
            "name.": "name",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(self.names(raw), [expected])

    def test_a_long_name_is_cut_and_keeps_its_extension(self):
        name = self.names("v" * 300 + ".mp4")[0]
        self.assertEqual((len(name), name[-4:]), (mail.NAME_MAX, ".mp4"))
        self.assertEqual(len(self.names("x" * 300)[0]), mail.NAME_MAX)

    def test_names_that_collide_are_numbered_ignoring_case(self):
        self.assertEqual(self.names("x.txt", "X.TXT", "x.txt", "../x.txt", "", None, "x-2.txt"),
                         ["x.txt", "X-2.TXT", "x-3.txt", "x-4.txt", "attachment", "attachment-2", "x-2-2.txt"])


class AttachmentTests(MailCase):
    def test_attachments_go_to_out_under_safe_names(self):
        task_id = self.submit()["id"]
        self.answer(attachments=[("voice.mp3", b"MP3"), ("../../evil.sh", b"#!/bin/sh"), (".profile", b"p"),
                                 ("voice.mp3", b"second"), ("outputs.zip", b"PK\x03\x04 not opened")])
        self.assertEqual(self.info(task_id)["state"], "done")
        out = self.record(task_id) / "out"
        self.assertEqual(sorted(os.listdir(out)), ["evil.sh", "outputs.zip", "profile", "voice-2.mp3", "voice.mp3"])
        self.assertEqual(((out / "voice.mp3").read_bytes(), (out / "voice-2.mp3").read_bytes()), (b"MP3", b"second"))
        self.assertEqual((out / "outputs.zip").read_bytes(), b"PK\x03\x04 not opened", "an archive is never opened")
        self.assertFalse((self.home / "evil.sh").exists())
        for name in os.listdir(out):
            self.assertEqual(os.stat(out / name).st_mode & 0o777, 0o600)

    def test_rfc_2231_names_are_decoded_then_made_safe(self):
        task_id = self.submit()["id"]
        data = reply_message(self.task_email(), attachments=[("placeholder.bin", b"data")])
        data = data.replace(b'filename="placeholder.bin"',
                            b"filename*=utf-8''..%2F..%2Fmy%20report%E2%9C%93.txt")
        self.net.deliver(data, received=NOW)
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(os.listdir(self.record(task_id) / "out"), ["my_report_.txt"])

    def test_an_attachment_with_no_name_is_still_saved(self):
        task_id = self.submit()["id"]
        data = reply_message(self.task_email(), attachments=[("placeholder.bin", b"one")])
        data = data.replace(b'; filename="placeholder.bin"', b"")
        self.net.deliver(data, received=NOW)
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(os.listdir(self.record(task_id) / "out"), ["attachment"])

    def test_a_forwarded_message_is_one_file_and_is_not_opened(self):
        task_id = self.submit()["id"]
        inner = reply_message(None, text="status: failed\n", attachments=[("inner.txt", b"inner")])
        data = reply_message(self.task_email())
        message = email.message_from_bytes(data, policy=email.policy.SMTP)
        message.add_attachment(email.message_from_bytes(inner, policy=email.policy.SMTP), filename="forwarded.eml")
        self.net.deliver(message.as_bytes(), received=NOW)
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(os.listdir(self.record(task_id) / "out"), ["forwarded.eml"])

    def test_the_number_of_files_and_their_bytes_are_capped(self):
        task_id = self.submit()["id"]
        self.answer(attachments=[(f"f{number}.txt", b"x" * 10) for number in range(4)] + [("big.bin", b"y" * 100)])
        with mock.patch.object(config, "MAX_FILES", 3), mock.patch.object(mail, "MAX_OUT_BYTES", 25):
            info = self.info(task_id)
        self.assertEqual(sorted(os.listdir(self.record(task_id) / "out")), ["f0.txt", "f1.txt"])
        self.assertIn("3 attachments were not saved: a reply brings at most 0 MB", info["notes"])
        task_id = self.submit()["id"]
        self.answer(attachments=[(f"f{number}.txt", b"x") for number in range(5)])
        with mock.patch.object(config, "MAX_FILES", 3):
            info = self.info(task_id)
        self.assertEqual(sorted(os.listdir(self.record(task_id) / "out")), ["f0.txt", "f1.txt", "f2.txt"])
        self.assertIn("2 attachments were not saved: a reply brings at most 3 files", info["notes"])

    def test_a_symlink_where_out_would_go_is_removed_never_followed(self):
        task_id = self.submit()["id"]
        outside = self.home / "outside"
        outside.mkdir()
        os.symlink(outside, self.record(task_id) / "out")
        os.symlink(self.home / "elsewhere.md", self.record(task_id) / "result.md")
        self.answer(attachments=[("voice.mp3", b"MP3")])
        self.assertEqual(self.info(task_id)["state"], "done")
        self.assertEqual(os.listdir(outside), [])
        self.assertFalse((self.home / "elsewhere.md").exists())
        self.assertFalse(os.path.islink(self.record(task_id) / "out"))
        self.assertEqual(os.listdir(self.record(task_id) / "out"), ["voice.mp3"])

    def test_saving_never_writes_through_a_symlink(self):
        folder = self.home / "out"
        folder.mkdir()
        target = self.home / "target.txt"
        os.symlink(target, folder / "voice.mp3")
        with self.assertRaises(OSError):
            mail.write_outputs(folder, [("voice.mp3", b"MP3")])
        self.assertFalse(target.exists())

    def test_fetch_copies_the_result_and_the_files_and_refuses_a_symlink_among_them(self):
        task_id = self.submit()["id"]
        self.answer(attachments=[("voice.mp3", b"MP3")])
        done = pool.fetch(config.load_settings(), task_id, str(self.home / "fetched"), network=self.net)
        self.assertEqual((done["state"], done["files"], done["bytes"], done["result"]), ("done", 1, 3, True))
        self.assertEqual((self.home / "fetched" / "out" / "voice.mp3").read_bytes(), b"MP3")
        self.assertEqual((self.home / "fetched" / "result.md").read_text(), "status: done\n\nIt is done.\n")
        os.symlink(self.home / "secret", self.record(task_id) / "out" / "link")
        with self.assertRaisesRegex(paths.Refused, "a symlink is among"):
            pool.fetch(config.load_settings(), task_id, str(self.home / "fetched-2"), network=self.net)


class CancelTests(MailCase):
    def test_cancel_sends_one_email_in_the_thread_and_the_task_ends_at_once(self):
        task_id = self.submit(title="Voice")["id"]
        done = pool.cancel(config.load_settings(), task_id, network=self.net)
        self.assertEqual((done["was"], done["result"]), ("waiting", "cancelled"))
        self.assertEqual(len(self.net.sent), 2)
        original, cancel = self.task_email(0), self.task_email(1)
        self.assertEqual(str(cancel["In-Reply-To"]), str(original["Message-ID"]))
        self.assertEqual(str(cancel["References"]), str(original["Message-ID"]))
        self.assertEqual(str(cancel["Subject"]), "Re: " + str(original["Subject"]))
        self.assertEqual((str(cancel["From"]), str(cancel["To"])), (SENDER, MAILBOX))
        text = cancel.get_content().replace("\r\n", "\n")
        self.assertEqual(text.split("\n")[0], "status: cancel")
        self.assertIn("Stop working on it", text)
        self.assertIn("Do not reply with results", text)
        self.assertIn("cancelled", self.net.attempts[1]["record"], "the task is marked cancelled before the email leaves")
        self.assertEqual(self.info(task_id)["state"], "cancelled")
        self.answer("status: done\n\nDone anyway.\n", attachments=[("x.bin", b"x")])
        self.assertEqual(self.info(task_id)["state"], "cancelled", "a reply after the cancel is ignored")
        self.assertFalse((self.record(task_id) / "result.md").exists())
        clock = Clock()
        info = pool.wait(config.load_settings(), task_id, sleep=clock.sleep, clock=clock, network=self.net)
        self.assertEqual((info["state"], clock.sleeps), ("cancelled", []))
        with mock.patch.object(mail, "NETWORK", self.net):
            self.assertEqual(self.cli("wait", task_id).code, 5)
            self.assertEqual(self.cli("cancel", task_id).code, 1)
        self.assertEqual(len(self.net.sent), 2, "one cancel email")

    def test_a_claimed_task_is_cancelled_the_same_way(self):
        task_id = self.submit()["id"]
        self.answer("status: claimed\n")
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("cancel", task_id)
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.lines, [f"id={task_id}", "worker=muse-mail", "was=claimed", "result=cancelled"])

    def test_a_task_whose_reply_has_come_is_not_cancelled(self):
        task_id = self.submit()["id"]
        self.answer()
        with self.assertRaisesRegex(paths.Refused, "the task has ended already: done"):
            pool.cancel(config.load_settings(), task_id, network=self.net)
        self.assertEqual(len(self.net.sent), 1, "no cancel email")
        self.assertEqual(self.info(task_id)["state"], "done")

    def test_a_cancel_email_that_cannot_be_sent_cancels_nothing(self):
        task_id = self.submit()["id"]
        self.net.send_failures["muse-mail"] = mail.MailError("the SMTP server closed the connection")
        with self.assertRaisesRegex(paths.Refused, "muse-mail: the cancel email could not be sent \\(the SMTP server "
                                                   "closed the connection\\), so the task is not cancelled"):
            pool.cancel(config.load_settings(), task_id, network=self.net)
        self.assertIn("cancelled", self.net.attempts[1]["record"])
        self.assertEqual(self.info(task_id)["state"], "waiting")
        self.assertFalse((self.record(task_id) / "cancelled").exists(), "the failed send took the mark back")

    def test_a_task_that_cannot_be_marked_cancelled_is_sent_no_cancel_email(self):
        task_id = self.submit()["id"]
        real = mail.atomic_write

        def disk_full(path, data, mode=0o600):
            if os.path.basename(str(path)) == "cancelled":
                raise OSError(28, "No space left on device")
            return real(path, data, mode)

        with mock.patch.object(mail, "atomic_write", disk_full), mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("cancel", task_id)
        self.assertEqual((run.code, run.out), (1, b""))
        self.assertEqual(run.err, "muse-task: the task could not be marked cancelled (No space left on device), so no "
                                  "cancel email was sent\n")
        self.assertEqual(len(self.net.sent), 1, "only the task's own email")
        self.assertEqual(self.info(task_id)["state"], "waiting")
        with mock.patch.object(mail, "NETWORK", self.net):
            self.assertEqual(self.cli("cancel", task_id).code, 0, "once the disk has room, cancel works")
        self.assertEqual(len(self.net.sent), 2)
        self.assertEqual(self.info(task_id)["state"], "cancelled")


class WaitTests(MailCase):
    def test_wait_looks_every_30_seconds(self):
        task_id = self.submit(now=None, deadline="1h")["id"]
        clock = Clock(on_sleep=lambda count: self.answer() if count == 3 else None)
        info = pool.wait(config.load_settings(), task_id, sleep=clock.sleep, clock=clock, network=self.net)
        self.assertEqual((info["state"], clock.sleeps), ("done", [30, 30, 30]))
        self.assertEqual(self.net.opened, 4, "one look at the mailbox each time")

    def test_a_timeout_and_the_deadline_rule_are_those_of_the_other_kinds(self):
        task_id = self.submit(now=None, deadline="2m")["id"]
        clock = Clock()
        info = pool.wait(config.load_settings(), task_id, timeout=75, sleep=clock.sleep, clock=clock, network=self.net)
        self.assertEqual((info["state"], info["timed_out"], clock.sleeps), ("waiting", True, [30, 30, 15]))
        clock = Clock()
        info = pool.wait(config.load_settings(), task_id, sleep=clock.sleep, clock=clock, network=self.net)
        self.assertTrue(info["timed_out"])
        self.assertEqual(clock.sleeps[:5], [30] * 5)
        self.assertTrue(170 < sum(clock.sleeps) <= 180, "two minutes to the deadline, and a minute of grace")

    def test_each_note_is_told_once(self):
        task_id = self.submit(now=None)["id"]
        self.net.mailbox_failure = mail.MailError("the IMAP server refused the login")
        told, clock = [], Clock()
        pool.wait(config.load_settings(), task_id, timeout=100, sleep=clock.sleep, clock=clock, network=self.net,
                  on_note=told.append)
        self.assertEqual(told, ["the mailbox of muse-mail could not be read: the IMAP server refused the login"])
        self.assertEqual(len(clock.sleeps), 4)

    def test_the_command_says_the_notes_on_stderr_and_exits_by_the_reply(self):
        task_id = self.submit(now=None)["id"]
        self.answer("status: blocked\n\nNeeds a sample.\n")
        with mock.patch.object(mail, "NETWORK", self.net):
            run = self.cli("wait", task_id, "--timeout", "5")
        self.assertEqual(run.code, 3)
        self.assertIn("state=blocked", run.lines)


class InspectTests(MailCase):
    def test_a_mail_worker_has_no_heartbeat_and_runs_when_enabled(self):
        view = pool.decide([pool.inspect(self.worker("muse-mail"))])[0]
        self.assertEqual((view["usable"], view["heartbeat_age"], view["waiting"], view["claimed"], view["eligible"]),
                         (True, None, 0, 0, True))
        self.submit()
        lines = self.cli("workers").lines
        self.assertRegex(lines[1], r"^muse-mail\s+mail\s+not used\s+no report\s+1\s+0\s+yes \(no allowance report\)$")

    def test_a_mail_worker_turned_off_or_without_its_folder(self):
        self.settings(mail_entry(enabled=False))
        self.assertEqual(pool.inspect(self.worker("muse-mail"))["why_not"], "turned off in the settings")
        self.settings(mail_entry())
        os.rmdir(self.mail_worker.root)
        self.assertEqual(pool.inspect(self.worker("muse-mail"))["why_not"],
                         "its folder for task records is missing (run: muse-task init muse-mail)")
        with self.assertRaisesRegex(pool.NoWorker, "its folder for task records is missing"):
            self.submit(worker_name="auto")


class InitTests(PoolTestCase):
    OPTIONS = ("--kind", "mail", "--mailbox", MAILBOX, "--sender", SENDER, "--smtp", "smtp.example.com:465",
               "--imap", "imap.example.com:993", "--auth-server", AUTH_SERVER,
               "--password-command", "security find-generic-password -s 'muse mail' -w")

    def test_init_adds_a_mail_worker_and_its_folder_and_logs_in_nowhere(self):
        run = self.cli("init", "muse-mail", *self.OPTIONS)
        self.assertEqual(run.code, 0, run.err)
        self.assertEqual(run.out, b"")
        self.assertIn("muse-mail added to", run.err)
        self.assertIn("its folder for task records is ready", run.err)
        self.assertIn("nothing logged in", run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual(entry, {"name": "muse-mail", "kind": "mail", "mailbox": MAILBOX, "sender": SENDER,
                                 "smtp": "smtp.example.com:465", "imap": "imap.example.com:993",
                                 "password_command": ["security", "find-generic-password", "-s", "muse mail", "-w"],
                                 "auth_server": AUTH_SERVER, "enabled": True})
        self.assertTrue((self.home / "muse-pool" / "muse-mail").is_dir())
        self.assertEqual(os.stat(self.home / "muse-pool" / "muse-mail").st_mode & 0o777, 0o700)
        run = self.cli("init", "muse-mail", *self.OPTIONS)
        self.assertEqual(run.code, 0, run.err)
        self.assertIn("muse-mail is listed in", run.err)
        run = self.cli("init", "muse-mail", "--login", "other-login", "--folder", "Muse")
        self.assertEqual(run.code, 1)
        self.assertIn("listed with another login", run.err)

    def test_init_refuses_what_a_mail_worker_cannot_be(self):
        cases = [
            (("--smtp", "smtp.example.com:465"), "--smtp is for a mail worker: add --kind mail"),
            (("--kind", "gate", "--sender", SENDER), "--sender is for a mail worker, not a gate worker"),
            (("--kind", "gate", "--mailbox", MAILBOX), "--mailbox is for a mail worker, not a gate worker"),
            (("--kind", "mail", "--mailbox", MAILBOX, "--password-command", "x"), "a mail worker needs sender"),
            (self.OPTIONS[:-1] + ("security 'unclosed",), "--password-command cannot be split into words: check its quotes"),
            (self.OPTIONS[:-1] + ("",), "--password-command is empty"),
            (self.OPTIONS + ("--files", "~/files"), "only a shell worker has files"),
        ]
        for options, reason in cases:
            with self.subTest(options=options):
                run = self.cli("init", "muse-mail", *options)
                self.assertEqual(run.code, 1)
                self.assertIn(reason, run.err)
                self.assertNotIn("unclosed", run.err)
                self.assertFalse(config.settings_path().exists())

    def test_init_gmail_defaults_on_macos(self):
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(subprocess, "run", side_effect=AssertionError("ran a subprocess")):
            run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", GMAIL)
        self.assertEqual((run.code, run.out), (0, b""), run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual(entry, {
            "name": "my-muse",
            "kind": "mail",
            "mailbox": MAILBOX,
            "sender": GMAIL,
            "smtp": "smtp.gmail.com:465",
            "imap": "imap.gmail.com:993",
            "password_command": ["/usr/bin/security", "find-generic-password", "-s", "muse-pool", "-a", GMAIL, "-w"],
            "auth_server": "mx.google.com",
            "enabled": True,
        })
        self.assertIn(f"security add-generic-password -U -s muse-pool -a {GMAIL} -w", run.err)
        check = next(line for line in run.err.splitlines() if "without showing it" in line)
        self.assertIn(f"security find-generic-password -s muse-pool -a {GMAIL} > /dev/null", check)
        self.assertNotIn(" -w", check, "the check never prints the password")
        self.assertIn("muse-task submit --instructions - --worker my-muse", run.err)
        self.assertNotIn("pong.txt", run.err, "the test task asks for no file, so no reply waits for an approval")

    def test_init_gives_gmail_defaults_to_gmail_logins_only(self):
        for address in ("you" + "@" + "googlemail.com", "you" + "@" + "GMail.com"):
            with self.subTest(address=address):
                if config.settings_path().exists():
                    config.settings_path().unlink()
                with mock.patch.object(sys, "platform", "darwin"):
                    run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", address)
                self.assertEqual(run.code, 0, run.err)
                entry = json.loads(config.settings_path().read_text())["workers"][0]
                self.assertEqual((entry["smtp"], entry["imap"], entry["auth_server"]),
                                 ("smtp.gmail.com:465", "imap.gmail.com:993", "mx.google.com"))
        config.settings_path().unlink()
        for given in ((), ("--smtp", "smtp.example.com:465"), ("--login", GMAIL + ".example.com")):
            with self.subTest(given=given):
                with mock.patch.object(sys, "platform", "darwin"):
                    run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", SENDER, *given)
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertIn("not a Gmail address", run.err)
                self.assertIn("--imap, --auth-server", run.err)
                self.assertFalse(config.settings_path().exists(), "a password for another provider never goes to Google")
        with mock.patch.object(sys, "platform", "darwin"):
            run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", SENDER, "--login", GMAIL)
        self.assertEqual(run.code, 0, run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual((entry["smtp"], entry["password_command"][-2]), ("smtp.gmail.com:465", GMAIL),
                         "a Gmail login with another sender address is Gmail's")

    def test_init_without_server_flags_for_another_provider_names_them(self):
        with mock.patch.object(sys, "platform", "darwin"):
            run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", SENDER,
                           "--smtp", "smtp.example.com:465", "--imap", "imap.example.com:993", "--auth-server", AUTH_SERVER)
        self.assertEqual(run.code, 0, run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual(entry["password_command"],
                         ["/usr/bin/security", "find-generic-password", "-s", "muse-pool", "-a", SENDER, "-w"],
                         "the keychain default is macOS's, not Gmail's")

    def test_init_re_running_listed_non_gmail_worker_without_server_flags_still_passes(self):
        self.assertEqual(self.cli("init", "muse-mail", *self.OPTIONS).code, 0)
        with mock.patch.object(sys, "platform", "darwin"):
            run = self.cli("init", "muse-mail", "--mailbox", MAILBOX, "--sender", SENDER)
        self.assertEqual(run.code, 0, run.err)
        self.assertIn("muse-mail is listed in", run.err)

    def test_init_defaults_kind_to_mail_for_sender_only_and_gate_without_mail_flags(self):
        with mock.patch.object(sys, "platform", "darwin"):
            run = self.cli("init", "only-sender", "--sender", SENDER)
            self.assertEqual(run.code, 1)
            self.assertIn("a mail worker needs mailbox", run.err)
            run = self.cli("init", "only-mailbox", "--mailbox", MAILBOX)
            self.assertEqual(run.code, 1)
            self.assertIn("a mail worker needs sender", run.err)
            run = self.cli("init", "gate-worker")
            self.assertEqual(run.code, 0, run.err)
        self.assertEqual(self.worker("gate-worker").kind, "gate")

    def test_init_default_password_command_uses_login_when_given(self):
        with mock.patch.object(sys, "platform", "darwin"):
            run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", SENDER, "--login", GMAIL)
        self.assertEqual(run.code, 0, run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual(entry["password_command"],
                         ["/usr/bin/security", "find-generic-password", "-s", "muse-pool", "-a", GMAIL, "-w"])
        self.assertIn(f"security add-generic-password -U -s muse-pool -a {GMAIL} -w", run.err)

    def test_init_explicit_flags_override_every_gmail_default(self):
        overrides = [
            ("smtp", "--smtp", "smtp.example.com:587", "smtp.example.com:587"),
            ("imap", "--imap", "imap.example.com:993", "imap.example.com:993"),
            ("auth_server", "--auth-server", "mx.example.com", "mx.example.com"),
            ("password_command", "--password-command", "pass show mail", ["pass", "show", "mail"]),
        ]
        for key, flag, value, expected in overrides:
            with self.subTest(override=key):
                if config.settings_path().exists():
                    config.settings_path().unlink()
                with mock.patch.object(sys, "platform", "darwin"):
                    run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", GMAIL, flag, value)
                self.assertEqual(run.code, 0, run.err)
                entry = json.loads(config.settings_path().read_text())["workers"][0]
                self.assertEqual(entry[key], expected)
                if key == "password_command":
                    self.assertNotIn("security add-generic-password", run.err)
                else:
                    self.assertIn("security add-generic-password", run.err)
                self.assertIn("muse-task submit --instructions - --worker my-muse", run.err)

    def test_init_refuses_missing_password_command_off_macos(self):
        for platform in ("linux", "win32"):
            with self.subTest(platform=platform):
                with mock.patch.object(sys, "platform", platform):
                    run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", GMAIL)
                self.assertEqual((run.code, run.out), (1, b""))
                self.assertIn("--password-command", run.err)
                self.assertFalse(config.settings_path().exists())
        with mock.patch.object(sys, "platform", "linux"):
            run = self.cli("init", "my-muse", "--mailbox", MAILBOX, "--sender", GMAIL,
                           "--password-command", "pass show mail")
        self.assertEqual(run.code, 0, run.err)
        entry = json.loads(config.settings_path().read_text())["workers"][0]
        self.assertEqual((entry["smtp"], entry["imap"], entry["auth_server"], entry["password_command"]),
                         ("smtp.gmail.com:465", "imap.gmail.com:993", "mx.google.com", ["pass", "show", "mail"]))
        self.assertNotIn("security add-generic-password", run.err)
        self.assertIn("muse-task submit --instructions - --worker my-muse", run.err)

    def test_a_key_is_refused_for_a_mail_worker(self):
        from support import fake_key
        run = self.cli("init", "muse-mail", *self.OPTIONS, stdin=fake_key())
        self.assertEqual(run.code, 1)
        self.assertIn("muse-mail is a mail worker: it has no key", run.err)
        self.assertFalse(config.settings_path().exists())

    def test_a_listed_mail_worker_must_agree(self):
        self.assertEqual(self.cli("init", "muse-mail", *self.OPTIONS).code, 0)
        for options, word in ((("--mailbox", "other" + "@" + "example.com"), "mailbox"), (("--smtp", "smtp.example.com:587"), "smtp"),
                              (("--password-command", "other-command"), "password_command"), (("--kind", "gate"), "mail worker")):
            with self.subTest(options=options):
                run = self.cli("init", "muse-mail", *options)
                self.assertEqual(run.code, 1)
                self.assertIn(word, run.err)
        self.assertEqual(self.cli("init", "muse-mail", "--smtp", "SMTP.example.com:465").code, 1, "the host is compared as written")
        self.assertEqual(self.cli("init", "muse-mail", "--smtp", "smtp.example.com:0465").code, 0)


class FakeServer:
    """What a fake SMTP and IMAP server pair knows and does. Its client classes take the place of smtplib.SMTP,
    smtplib.SMTP_SSL and imaplib.IMAP4_SSL in a real `mail.Network`, so that no connection is opened. `contexts` keeps
    each TLS context a client was given, so that a test can see it checks certificates."""

    def __init__(self, starttls=True, smtp_login_error=None, imap_login_error=None, connect_error=None):
        self.calls, self.passwords, self.messages, self.mailbox, self.clients, self.contexts = [], [], [], [], [], []
        self.starttls, self.connect_error = starttls, connect_error
        self.smtp_login_error, self.imap_login_error = smtp_login_error, imap_login_error

    def smtp(self, implicit_tls):
        server = self

        class Client:
            def __init__(self, host, port, local_hostname=None, timeout=None, context=None):
                if server.connect_error:
                    raise server.connect_error
                server.calls.append(("SMTP_SSL" if implicit_tls else "SMTP", host, port, local_hostname, timeout,
                                     type(context).__name__))
                if context is not None:
                    server.contexts.append(context)
                self.password = None
                server.clients.append(self)

            def ehlo(self):
                server.calls.append(("ehlo",))

            def has_extn(self, name):
                return server.starttls and name.lower() == "starttls"

            def starttls(self, context=None):
                server.calls.append(("starttls", type(context).__name__))
                server.contexts.append(context)

            def login(self, user, password):
                server.calls.append(("login", user))
                server.passwords.append(password)
                self.user, self.password = user, password             # smtplib keeps them, so the fake does too
                ("\0" + user + "\0" + password).encode("ascii")       # as smtplib encodes AUTH PLAIN
                if server.smtp_login_error:
                    raise server.smtp_login_error

            def sendmail(self, sender, recipients, data):
                server.calls.append(("sendmail", sender, tuple(recipients)))
                server.messages.append(data)

            def quit(self):
                server.calls.append(("quit",))

            def close(self):
                pass

        return Client

    def imap(self):
        server = self

        class Client:
            def __init__(self, host, port, ssl_context=None, timeout=None):
                if server.connect_error:
                    raise server.connect_error
                server.calls.append(("IMAP4_SSL", host, port, timeout, type(ssl_context).__name__))
                server.contexts.append(ssl_context)
                self._cmd_log = {}
                server.clients.append(self)

            def login(self, user, password):
                server.calls.append(("login", user))
                server.passwords.append(password)
                self._cmd_log[0] = (f'LOGIN {user} "{password}"', 0.0)   # imaplib keeps its last commands
                f'LOGIN {user} "{password}"'.encode("ascii")                 # as imaplib encodes a command
                if server.imap_login_error:
                    raise server.imap_login_error
                return "OK", [b"logged in"]

            def select(self, mailbox, readonly=False):
                server.calls.append(("select", mailbox, readonly))
                return "OK", [str(len(server.mailbox)).encode()]

            def uid(self, command, *args):
                server.calls.append(("uid", command) + args)
                if command == "SEARCH":
                    return "OK", [" ".join(str(uid) for uid, _, _ in server.mailbox).encode()]
                wanted, data = {int(item) for item in args[0].split(",")}, []
                fields = re.search(r"BODY\.PEEK\[HEADER\.FIELDS \(([A-Z -]+)\)\]<0\.([0-9]+)>", args[1])
                for uid, message, date in server.mailbox:
                    if uid not in wanted:
                        continue
                    if fields:                     # as a server sends them: the named fields, cut at the length asked
                        head = header_fields(message, fields.group(1).split(), int(fields.group(2)))
                        data.append((f'{uid} (RFC822.SIZE {len(message)} INTERNALDATE "{date}" BODY[HEADER.FIELDS '
                                     f'({fields.group(1)})]<0> {{{len(head)}}}'.encode(), head))
                        data.append(f" UID {uid})".encode())
                    else:
                        data.append((f"{uid} (UID {uid} BODY[] {{{len(message)}}}".encode(), message))
                        data.append(b")")
                return "OK", data

            def logout(self):
                server.calls.append(("logout",))

            def close(self):
                pass

        return Client

    def network(self, run=subprocess.run):
        return mail.Network(smtp=self.smtp(False), smtp_ssl=self.smtp(True), imap=self.imap(), run=run)


class NetworkTests(MailCase):
    def assert_certificates_are_checked(self, server, count):
        """Each TLS context checks the server's certificate and its name, as ssl.create_default_context() makes it."""
        self.assertEqual(len(server.contexts), count)
        for context in server.contexts:
            self.assertIsInstance(context, ssl.SSLContext)
            self.assertEqual((context.verify_mode, context.check_hostname), (ssl.CERT_REQUIRED, True))

    def test_port_465_is_implicit_tls_and_the_client_forgets_the_password(self):
        self.settings(mail_entry(smtp="smtp.example.com:465"))
        server = FakeServer()
        server.network().send(self.worker("muse-mail"), SENDER, MAILBOX, b"data")
        self.assertEqual(server.calls, [("SMTP_SSL", "smtp.example.com", 465, "[127.0.0.1]", mail.TIMEOUT, "SSLContext"),
                                        ("login", SENDER), ("sendmail", SENDER, (MAILBOX,)), ("quit",)])
        self.assert_certificates_are_checked(server, 1)
        self.assertEqual(server.passwords, [PASSWORD])
        self.assertIsNone(server.clients[0].password)

    def test_another_port_must_offer_starttls(self):
        server = FakeServer()
        server.network().send(self.worker("muse-mail"), SENDER, MAILBOX, b"data")
        self.assertEqual(server.calls[:4], [("SMTP", "smtp.example.com", 587, "[127.0.0.1]", mail.TIMEOUT, "NoneType"),
                                            ("ehlo",), ("starttls", "SSLContext"), ("ehlo",)])
        self.assert_certificates_are_checked(server, 1)
        self.assertIn(("sendmail", SENDER, (MAILBOX,)), server.calls)
        runs = []
        server = FakeServer(starttls=False)
        with self.assertRaisesRegex(mail.MailError, "does not offer STARTTLS, and nothing is sent without TLS"):
            server.network(run=lambda *a, **k: runs.append(a)).send(self.worker("muse-mail"), SENDER, MAILBOX, b"data")
        self.assertEqual((runs, server.messages), ([], []), "no password is read and nothing is sent")
        self.assertNotIn(("login", SENDER), server.calls)

    def test_connection_failures_are_said_in_a_few_words(self):
        for error, words in ((ConnectionRefusedError(61, "Connection refused"), "could not be reached: Connection refused"),
                             (socket.timeout("timed out"), f"no answer in {mail.TIMEOUT} seconds"),
                             (ssl.SSLCertVerificationError("certificate verify failed"), "its certificate could not be verified"),
                             (socket.gaierror(8, "nodename nor servname provided"), "its name could not be found")):
            with self.subTest(error=error):
                with self.assertRaisesRegex(mail.MailError, words):
                    FakeServer(connect_error=error).network().send(self.worker("muse-mail"), SENDER, MAILBOX, b"data")

    def test_the_imap_folder_is_opened_read_only_over_tls_and_the_login_is_forgotten(self):
        server = FakeServer()
        server.mailbox.append((7, reply_message(None, extra_headers=[("X-Long", "words " * 5000)]),
                               "15-Jan-2026 07:00:00 +0000"))
        with server.network().mailbox(self.worker("muse-mail")) as folder:
            self.assertEqual(server.clients[0]._cmd_log, {}, "imaplib's log of the LOGIN command is cleared")
            uids = folder.search(MAILBOX, "14-Jan-2026")
            heads = list(folder.headers(uids))
            whole = folder.message(7)
        self.assertEqual(server.calls[:3], [("IMAP4_SSL", "imap.example.com", 993, mail.TIMEOUT, "SSLContext"),
                                            ("login", '"' + SENDER + '"'), ("select", '"INBOX"', True)])
        self.assert_certificates_are_checked(server, 1)
        self.assertIn(("uid", "SEARCH", "FROM", '"' + MAILBOX + '"', "SINCE", "14-Jan-2026"), server.calls)
        self.assertIn(("uid", "FETCH", "7", "(UID RFC822.SIZE INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT "
                                            "IN-REPLY-TO REFERENCES AUTHENTICATION-RESULTS)]<0.16385>)"), server.calls)
        self.assertEqual(server.calls[-1], ("logout",))
        self.assertEqual(uids, [7])
        self.assertEqual([(head.uid, head.size, head.received) for head in heads],
                         [(7, len(server.mailbox[0][1]), datetime(2026, 1, 15, 7, 0, tzinfo=timezone.utc))])
        self.assertEqual([line.split(b":", 1)[0] for line in heads[0].header.split(b"\r\n") if line[:1] not in (b"", b" ", b"\t")],
                         [b"Authentication-Results", b"From", b"Subject"], "only the fields that say whose reply it is")
        self.assertIn(b"dmarc=pass header.from=example.com", heads[0].header, "with their folded lines")
        self.assertEqual(whole, server.mailbox[0][1])
        commands = [call[1] for call in server.calls if call[0] == "uid"]
        self.assertEqual(sorted(set(commands)), ["FETCH", "SEARCH"], "nothing is stored, copied, moved or expunged")
        self.assertTrue(all("PEEK" in call[3] for call in server.calls if call[:2] == ("uid", "FETCH")))

    def test_a_header_over_the_cap_is_cut_by_the_server_and_skipped_unread(self):
        server = FakeServer()
        long_one = reply_message(None, extra_headers=[("References", " ".join(f"<{n}.x@example.com>" for n in range(1500)))])
        server.mailbox.extend([(1, long_one, "15-Jan-2026 07:00:00 +0000"), (2, reply_message(None), "15-Jan-2026 07:01:00 +0000")])
        with server.network().mailbox(self.worker("muse-mail")) as folder:
            heads = list(folder.headers([1, 2]))
        self.assertEqual([head.uid for head in heads], [1, 2])
        self.assertEqual(len(heads[0].header), mail.MAX_HEADER + 1, "the server sends one byte over the cap, which shows it")
        self.assertLess(len(heads[1].header), 1000)
        sent = {"to": MAILBOX, "sent_at": "2026-01-15T06:00:00Z", "message_id": "<1.task-one@example.com>"}
        outcome = mail.read_replies(self.worker("muse-mail"), sent, "task-one", server.network())
        self.assertEqual(len(outcome.finals), 1)
        self.assertIn("skipped 1 message with over 16 KiB of header, without reading", outcome.notes)
        self.assertEqual([call[2] for call in server.calls if call[:2] == ("uid", "FETCH") and "BODY.PEEK[]" in call[3]],
                         ["2"], "only the message under the cap is downloaded")

    def test_an_imap_login_that_fails_says_so_and_nothing_more(self):
        server = FakeServer(imap_login_error=imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials " + PASSWORD))
        with self.assertRaises(mail.MailError) as caught:
            with server.network().mailbox(self.worker("muse-mail")):
                pass
        self.assertEqual(str(caught.exception), "the IMAP server refused the login")
        self.assertEqual(server.clients[0]._cmd_log, {})
        self.assertEqual(server.calls[-1], ("logout",))


class PasswordTests(MailCase):
    def everything_said(self, error):
        return "".join(traceback.format_exception(type(error), error, error.__traceback__))

    def test_the_password_is_the_first_line_of_the_command_s_output(self):
        self.password_script(text=PASSWORD + "\nsecond line")
        self.assertEqual(mail.password_for(self.worker("muse-mail")), PASSWORD)

    def test_a_command_that_fails_is_named_by_its_failure_never_by_its_output(self):
        cases = [(1, PASSWORD, "its password command failed (exit 1)"),
                 (0, "", "its password command printed no password")]
        for code, text, reason in cases:
            with self.subTest(reason=reason):
                self.password_script(text=text, code=code)
                with self.assertRaises(mail.MailError) as caught:
                    mail.password_for(self.worker("muse-mail"))
                self.assertEqual(str(caught.exception), reason)
                self.assertNotIn(PASSWORD, self.everything_said(caught.exception))
        os.unlink(self.home / "bin" / "password")
        with self.assertRaisesRegex(mail.MailError, "^its password command is not there$"):
            mail.password_for(self.worker("muse-mail"))

    def test_a_command_that_hangs_or_prints_bytes_is_refused_without_its_output(self):
        def hangs(command, **settings):
            self.assertEqual((settings["timeout"], settings["stdin"], settings["stderr"]),
                             (mail.PASSWORD_TIMEOUT, subprocess.DEVNULL, subprocess.DEVNULL))
            self.assertNotIn("shell", settings)
            raise subprocess.TimeoutExpired(command, settings["timeout"], output=PASSWORD.encode())

        def binary(command, **settings):
            return subprocess.CompletedProcess(command, 0, stdout=b"\xff" + PASSWORD.encode())

        for run, reason in ((hangs, "took more than 60 seconds"), (binary, "printed something that is not UTF-8 text")):
            with self.subTest(reason=reason):
                with self.assertRaises(mail.MailError) as caught:
                    mail.password_for(self.worker("muse-mail"), run=run)
                self.assertIn(reason, str(caught.exception))
                said = self.everything_said(caught.exception)
                self.assertNotIn(PASSWORD, said)
                self.assertIsNone(caught.exception.__context__)

    def test_a_password_that_is_not_ascii_is_refused_in_words_that_hold_none_of_it(self):
        secret = "Pa55-w\u00f6rt-" + PASSWORD
        self.password_script(text=secret)
        server = FakeServer()
        with self.assertRaises(mail.MailError) as caught:
            server.network().send(self.worker("muse-mail"), SENDER, MAILBOX, b"data")
        self.assertEqual(str(caught.exception), mail.NOT_ASCII)
        with self.assertRaises(mail.MailError) as reading:
            with server.network().mailbox(self.worker("muse-mail")):
                pass
        self.assertEqual(str(reading.exception), mail.NOT_ASCII)
        for error in (caught.exception, reading.exception):
            said = self.everything_said(error)
            self.assertNotIn("\u00f6", said)
            self.assertNotIn(PASSWORD, said)
        self.assertEqual(server.messages, [])
        self.assertIsNone(server.clients[0].password)
        self.assertEqual(server.clients[1]._cmd_log, {})

    def test_a_refused_smtp_login_never_shows_the_password(self):
        error = smtplib.SMTPAuthenticationError(535, b"5.7.8 rejected: " + PASSWORD.encode())
        server = FakeServer(smtp_login_error=error)
        with mock.patch.object(mail, "NETWORK", server.network()):
            run = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-mail")
        self.assertEqual(run.code, 1)
        self.assertIn("the SMTP server refused the login (code 535)", run.err)
        self.assertNotIn(PASSWORD, run.err + run.text)
        self.assertIsNone(server.clients[0].password)
        self.assertEqual(os.listdir(self.mail_worker.root), [])

    def test_a_whole_task_leaves_the_password_in_no_output_and_no_file(self):
        server = FakeServer()
        network = server.network()
        said = []
        with mock.patch.object(mail, "NETWORK", network):
            run = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-mail", "--title", "Voice")
            said.append(run.text + run.err)
            task_id = run.text.split()[0]
            task_message = email.message_from_bytes(server.messages[0], policy=email.policy.default)
            server.mailbox.append((1, reply_message(task_message, text="status: done\n\nok\n" + BLOCK,
                                                    attachments=[("voice.mp3", b"MP3")]), "15-Jan-2026 07:00:00 +0000"))
            for argv in (("status", task_id), ("status", task_id, "--json"), ("wait", task_id),
                         ("fetch", task_id, "--to", str(self.home / "fetched")), ("workers",), ("workers", "--json")):
                run = self.cli(*argv)
                self.assertIn(run.code, (0,), run.err)
                said.append(run.text + run.err)
            server.imap_login_error = imaplib.IMAP4.error("LOGIN failed for " + PASSWORD)
            task_id = self.cli("submit", "--instructions", self.instructions(), "--worker", "muse-mail").text.split()[0]
            run = self.cli("status", task_id)
            said.append(run.text + run.err)
            self.assertIn("note=the mailbox of muse-mail could not be read: the IMAP server refused the login", run.lines)
        self.assertEqual(server.passwords, [PASSWORD] * len(server.passwords), "the password reached the servers")
        self.assertGreaterEqual(len(server.passwords), 4)
        for text in said:
            self.assertNotIn(PASSWORD, text)
        script = self.home / "bin" / "password"
        for folder, _, names in os.walk(self.home):
            for name in names:
                path = os.path.join(folder, name)
                if path == str(script) or os.path.islink(path):
                    continue
                with open(path, "rb") as stream:
                    self.assertNotIn(PASSWORD.encode(), stream.read(), path)


if __name__ == "__main__":
    unittest.main()
