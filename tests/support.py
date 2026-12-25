"""What the muse-pool tests share: a home folder of their own, a pool in it, and ways to run the gate and the command.

Every test runs with HOME pointing at a fresh temporary folder, and with MUSE_POOL_CONFIG unset, so that nothing it does
can reach the real settings, the real queues, the real logs or ~/.ssh. No test uses the network: the mail worker's
network (`mail.NETWORK`) is a guard that fails the test, and so is opening a socket. A test that needs mail gives
`FakeNetwork`, which keeps what is sent and serves a mailbox of messages made by `reply_message`.
"""
import base64
import contextlib
import email.policy
import email.utils
import io
import json
import os
import re
import socket
import sys
import tempfile
import unittest
from datetime import timedelta
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SKILL))

from muse_pool import allowance, config, gate, mail, paths, pool, runs, task  # noqa: E402

KEY_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
# The lines around a private key, each in two pieces, so that no scanner takes a test file for a file that holds one.
PEM_HEAD = "-----BEGIN OPENSSH " + "PRIVATE KEY-----"
PEM_TAIL = "-----END OPENSSH " + "PRIVATE KEY-----"


def fake_key(seed=1, comment="muse-2"):
    """A public key line in the right shape. Its 32 bytes are made up: the pool checks the shape, not the curve."""
    blob = KEY_PREFIX + bytes((seed + number) % 256 for number in range(32))
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii") + (f" {comment}" if comment else "") + "\n"


class Run:
    """The outcome of one call."""

    def __init__(self, code, out, err):
        self.code, self.out, self.err = code, out, err

    @property
    def text(self):
        return self.out.decode("utf-8", "replace")

    @property
    def lines(self):
        return self.text.splitlines()


class FakeStdin:
    """A stand-in for sys.stdin: text for `read`, bytes for `buffer`, and no file descriptor."""

    def __init__(self, text=""):
        self.buffer = io.BytesIO(text.encode("utf-8"))
        self._text = io.StringIO(text)

    def read(self, size=-1):
        return self._text.read(size)

    def fileno(self):
        raise io.UnsupportedOperation("fileno")


# The addresses of a mail worker in the tests: made-up ones, at the one domain that the shared files may name.
SENDER = "owner" + "@" + "example.com"
MAILBOX = "muse" + "@" + "example.com"
AUTH_SERVER = "mx.example.com"
GOOD_AUTH = f"{AUTH_SERVER}; dkim=pass header.i=@example.com header.s=one; spf=pass; dmarc=pass header.from=example.com"
PASSWORD = "Pa55-w0rd-that-must-never-show"


def mail_entry(name="muse-mail", **changes):
    """A mail worker's settings entry. Its password command is ~/bin/password in the test's home folder, the script
    that `PoolTestCase.password_script` makes. A change to None leaves the key out."""
    entry = {"name": name, "kind": "mail", "mailbox": MAILBOX, "sender": SENDER, "smtp": "smtp.example.com:587",
             "imap": "imap.example.com:993", "password_command": [os.path.expanduser("~/bin/password")],
             "auth_server": AUTH_SERVER}
    entry.update(changes)
    return {key: value for key, value in entry.items() if value is not None}


class NoNetwork:
    """`mail.NETWORK` in every test that did not give a fake one: any use fails the test."""

    def send(self, *args, **kwargs):
        raise AssertionError("a test tried to send an email")

    def mailbox(self, *args, **kwargs):
        raise AssertionError("a test tried to read a mailbox")


def no_socket(*args, **kwargs):
    raise AssertionError("a test tried to open a network connection")


class Stored:
    """One message in the fake mailbox."""

    def __init__(self, uid, data, received, size=None):
        self.uid, self.data, self.received, self.size = uid, data, received, size


def header_fields(data, names, limit):
    """What an IMAP server sends for BODY.PEEK[HEADER.FIELDS (names)]<0.limit>: the message's header fields with
    those names, in their order in the message, with their folded lines, then a blank line; at most `limit` bytes."""
    wanted, kept, keep = {name.lower() for name in names}, [], False
    for line in data.split(b"\r\n\r\n", 1)[0].split(b"\r\n"):
        if line[:1] not in (b" ", b"\t"):
            keep = line.split(b":", 1)[0].strip().decode("ascii", "replace").lower() in wanted
        if keep:
            kept.append(line + b"\r\n")
    return (b"".join(kept) + b"\r\n")[:limit]


class FakeFolder:
    """The read-only IMAP folder of `FakeNetwork`: the three calls `mail.read_replies` makes. Its search matches every
    message, as a server that matches loosely might: the code must filter on its own. Its headers are those that
    `mail.ImapFolder.headers` asks a server for."""

    def __init__(self, network):
        self.network = network

    def search(self, sender, since):
        self.network.searches.append((sender, since))
        return [item.uid for item in self.network.stored]

    def headers(self, uids):
        found = []
        for item in self.network.stored:
            if item.uid in uids:
                head = header_fields(item.data, mail.HEADER_FIELDS, mail.MAX_HEADER + 1)
                found.append(mail.Head(item.uid, item.size if item.size is not None else len(item.data), item.received, head))
        return found

    def message(self, uid):
        self.network.downloaded.append(uid)
        return next(item.data for item in self.network.stored if item.uid == uid)


class FakeNetwork:
    """The seam `mail.Network` stands for: `send` keeps each message, and `mailbox` serves `stored`. A failure to give
    is raised the way the real one raises it: as mail.MailError.

    Each send, failed or not, is also kept in `attempts`, with what the task's record folder held at that moment
    (`record`: its sorted names, or None when there was no folder): muse-task makes the record before it sends."""

    def __init__(self):
        self.sent, self.attempts, self.stored, self.searches, self.downloaded = [], [], [], [], []
        self.opened = 0
        self.send_failures = {}            # worker name: the MailError its send raises
        self.mailbox_failure = None

    def send(self, worker, sender, recipient, data):
        message = email.message_from_bytes(data, policy=email.policy.default)
        tag = re.search(r"\[muse-task ([a-z0-9][a-z0-9-]{2,63})\]", str(message["Subject"]))
        folder = worker.root / tag.group(1) if tag else None
        self.attempts.append({"worker": worker.name, "task": tag.group(1) if tag else None,
                              "record": sorted(os.listdir(folder)) if folder and folder.is_dir() else None})
        if worker.name in self.send_failures:
            raise self.send_failures[worker.name]
        self.sent.append({"worker": worker.name, "from": sender, "to": recipient, "data": data, "message": message})

    @contextlib.contextmanager
    def mailbox(self, worker):
        if self.mailbox_failure:
            raise self.mailbox_failure
        self.opened += 1
        yield FakeFolder(self)

    def deliver(self, data, received=None, size=None):
        """Put a message in the mailbox, as the owner's provider would. Returns its UID."""
        uid = len(self.stored) + 1
        self.stored.append(Stored(uid, data, received, size))
        return uid


def reply_message(task_message=None, text="status: done\n\nIt is done.\n", subject=None, sender=MAILBOX, auth=(GOOD_AUTH,),
                  in_reply_to=True, attachments=(), html=None, date=None, extra_headers=()):
    """A reply as Muse Mail would send it and the owner's provider would store it: Authentication-Results first.

    `task_message` is the task email (an email.message.EmailMessage) that it answers; its subject and Message-ID are used
    unless `subject` or `in_reply_to` say otherwise. `attachments` are (filename, bytes)."""
    message = EmailMessage(policy=email.policy.SMTP)
    for value in auth:
        message["Authentication-Results"] = value
    for name, value in extra_headers:
        message[name] = value
    message["From"] = sender
    message["To"] = SENDER
    original = str(task_message["Subject"]) if task_message is not None else "[muse-task task-one]"
    message["Subject"] = subject if subject is not None else "Re: " + original
    if in_reply_to is True and task_message is not None:
        message["In-Reply-To"] = str(task_message["Message-ID"])
        if message["References"] is None:          # a test may give its own; Python 3.13+ refuses a second one
            message["References"] = str(task_message["Message-ID"])
    elif isinstance(in_reply_to, str):
        message["In-Reply-To"] = in_reply_to
    message["Message-ID"] = email.utils.make_msgid(domain="example.com")
    message["Date"] = date or "Thu, 15 Jan 2026 07:00:00 +0000"
    message.set_content(text)
    if html is not None:
        message.add_alternative(html, subtype="html")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return message.as_bytes()


class PoolTestCase(unittest.TestCase):
    """HOME is a temporary folder; `self.home` is its real path."""

    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="muse-pool-test-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MUSE_POOL_CONFIG", None)
        for patcher in (mock.patch.object(mail, "NETWORK", NoNetwork()),
                        mock.patch.object(socket.socket, "connect", no_socket),
                        mock.patch.object(socket, "create_connection", no_socket)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.workers = []

    # --- the pool's settings and queues

    def settings(self, *entries):
        """Write the settings file with these worker entries (dicts), or names for default gate workers."""
        data = {"workers": [{"name": entry} if isinstance(entry, str) else entry for entry in entries]}
        path = config.settings_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        self.workers = config.load_settings()
        return self.workers

    def worker(self, name):
        return next(worker for worker in config.load_settings() if worker.name == name)

    def make_queue(self, name):
        worker = self.worker(name)
        for folder in config.QUEUE_FOLDERS:
            (worker.root / folder).mkdir(parents=True, exist_ok=True)
        return worker

    def pool_of(self, *names):
        """A gate pool whose workers have queues, with default roots."""
        self.settings(*names)
        for name in names:
            self.make_queue(name if isinstance(name, str) else name["name"])
        return self.workers

    def alive(self, name, age=0, state="ok", at=None):
        """The worker's heartbeat, `age` seconds old (before `at`, which is now unless given)."""
        worker = self.worker(name)
        moment = (at or config.now_utc()) - timedelta(seconds=age)
        (worker.root / ".alive").write_text(f"{config.iso(moment)} {state}\n", encoding="utf-8")

    def report(self, name, age=0, at=None, **fields):
        """The worker's allowance report: a good one unless fields change it."""
        worker = self.worker(name)
        data = {"worker": name, "checked_at": config.iso((at or config.now_utc()) - timedelta(seconds=age)),
                "weekly_used_percent": 30, "weekly_resets_at": "2026-01-18T00:00:00Z", "extra_used_percent": None,
                "ok": True, "error": None}
        data.update(fields)
        (worker.root / "status.json").write_text(json.dumps(data), encoding="utf-8")

    def ready(self, name, at=None, **report_fields):
        """A worker that polled just now (at `at`, if given) and reports a good allowance."""
        self.alive(name, at=at)
        self.report(name, at=at, **report_fields)

    # --- tasks made by hand, as a producer would leave them

    def put_task(self, name, task_id="task-one", text="---\nid: task-one\n---\n\nDo it.\n", inputs=None, where="inbox"):
        """A gate task folder in a worker's queue, with input files {relative path: bytes}."""
        folder = self.worker(name).root / where / task_id
        (folder / "in").mkdir(parents=True)
        (folder / "task.md").write_text(text, encoding="utf-8")
        for relative, data in (inputs or {}).items():
            path = folder / "in" / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return folder

    # --- running the gate and the command, in this process

    def gate(self, command, stdin=b"", worker="muse-2", stdout=None, words=None):
        """One gate call, as sshd would make it. `command` is what the worker sent (or `words` as argv)."""
        if isinstance(command, str):
            command = command.encode("utf-8")
        out, err = stdout or io.BytesIO(), io.StringIO()
        code = gate.run(worker, command, io.BytesIO(stdin) if isinstance(stdin, bytes) else stdin, out, err, words=words)
        return Run(code, out.getvalue() if hasattr(out, "getvalue") else b"", err.getvalue())

    def gate_put(self, words, data=b"", **more):
        """`put <words>` with the data and its size, as the agent is told to send a file."""
        return self.gate(f"put {words} {len(data)}", data, **more)

    def gate_finish(self, words, result=b"", **more):
        """`finish <words>` with the result and its size."""
        return self.gate(f"finish {words} {len(result)}", result, **more)

    def cli(self, *argv, stdin=""):
        """One `muse-task` call, in this process."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, "stdin", FakeStdin(stdin)):
            code = task.main(list(argv))
        return Run(code, out.getvalue().encode("utf-8"), err.getvalue())

    def password_script(self, text=PASSWORD, code=0):
        """~/bin/password: prints `text` and exits with `code`, as a password command would."""
        path = self.home / "bin" / "password"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\ncat <<'END'\n{text}\nEND\nexit {code}\n", encoding="utf-8")
        path.chmod(0o700)
        return path

    def instructions(self, text="Make the thing.\n", name="instructions.md"):
        path = self.home / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def file(self, relative, data=b"data"):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))
        return path

    def gate_log(self, name="muse-2"):
        path = config.gate_log_dir() / f"{name}.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def tree(self, folder):
        """Every file and folder under a folder, as sorted relative paths: for "nothing changed" checks."""
        folder = Path(folder)
        return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))
