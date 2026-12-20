"""A mail worker: a Muse account that gets its tasks by email and answers by email.

Muse Mail gives a Muse account an address of its own, and Muse takes an email from an address the owner has verified
in Muse Mail settings as a request from the owner. So `muse-task` sends each task from that verified address (the
worker's `sender`) to the account's Muse Mail address (its `mailbox`) over SMTP, and reads Muse's reply from the
sender's mailbox over IMAP. Nothing on this computer is open to the worker: it has no key and no queue.

muse-task's record of a task is a folder in the worker's `root`, and only muse-task writes it:

    <id>/task.md       the exact text that was sent: worker/mail-protocol.md, then the task
    <id>/in/           the inputs, staged as for the other kinds; in.zip, attached to the email, holds the same tree
    <id>/sent.json     the Message-ID, the subject, the send time and the deadline
    <id>/claimed       a reply said `status: claimed`
    <id>/cancelled     `muse-task cancel` sent the cancel email: replies after it are ignored
    <id>/result.md     the final reply's text, without the quoted original
    <id>/out/          the final reply's attachments, under safe names
    <id>/reply.json    the final reply's status, when it came and what was skipped: the record that the task ended

Every reply is untrusted. A message counts only when it is from the mailbox, it names the task (its subject holds
`[muse-task <id>]`, or its In-Reply-To or References holds the task's Message-ID), and the topmost
Authentication-Results header that the owner's provider wrote (`auth_server`) shows DMARC or DKIM passing for the
mailbox's domain. No text of a reply is ever run, and none of it becomes a path outside out/.

The network is in one class, `Network`: `send` (SMTP) and `mailbox` (IMAP, read-only). The tests replace it with a fake
that has the same two methods. The password comes from the worker's `password_command` at each login, and is never
printed, logged, written, put in an exception or kept after the login.

Python 3.9 standard library only. Tests: tests/test_mail.py.
"""
import collections
import contextlib
import email
import email.headerregistry
import email.message
import email.policy
import email.utils
import fcntl
import html.parser
import imaplib
import io
import json
import os
import re
import shutil
import smtplib
import socket
import ssl
import stat
import subprocess
import zipfile
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.parser import BytesParser

from . import config
from .paths import CHUNK, Refused, atomic_write, clean, open_regular

MAX_SEND = 24 * 1000 * 1000        # the task email, encoded, so that it fits a 25 MB provider limit
MAX_REPLY = 35 * 1000 * 1000       # a reply bigger than this (its RFC822.SIZE) is skipped without being downloaded
MAX_OUT_BYTES = MAX_REPLY          # all the files saved from one reply
MAX_REPLIES = 20                   # replies to one task downloaded in one check
MAX_SCAN = 2000                    # messages from the mailbox whose headers one check reads, the newest
FETCH_BATCH = 100                  # UIDs in one FETCH command
# The header fields that say whether a message is a task's reply: the only ones read before a message is downloaded,
# and at most MAX_HEADER bytes of them. A message with more is skipped unread: a reply's take a few KiB, and a header
# of many KiB, such as a long list of addresses in From, takes seconds to parse.
HEADER_FIELDS = ("FROM", "SUBJECT", "IN-REPLY-TO", "REFERENCES", "AUTHENTICATION-RESULTS")
MAX_HEADER = 16 * 1024
FROM_MAX = 998                     # characters in a reply's From, a name and one address: a longer one is not parsed
EHLO_NAME = "[127.0.0.1]"          # the name muse-task gives an SMTP server: never this computer's own name
TIMEOUT = 60                       # seconds, on every connection
PASSWORD_TIMEOUT = 60              # seconds, for the password command (it may ask the owner to approve)
NAME_MAX = 100                     # characters in a saved attachment's name
SUFFIX_MAX = 16                    # characters in its extension, which a shortened name keeps
STATUS_LINES = 5                   # the status line is among the first 5 non-empty lines of a reply
FINAL = ("done", "blocked", "failed", "expired")
ARCHIVE = "in.zip"
PROTOCOL = "mail-protocol.md"      # in worker/: the text at the top of every task email
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
MESSAGE_ID_RE = re.compile(r"<[^<>\s]{1,250}>")
STATUS_RE = re.compile(r"[*_`]*status:[ \t]*([A-Za-z]{1,20})[ \t]*[*_`.!]*", re.IGNORECASE)
ATTRIBUTION_RE = re.compile(r"On\s.{1,300}\swrote:")          # "On Thu, 15 Jan 2026, Someone <...> wrote:"
ORIGINAL_RE = re.compile(r"-{2,}\s*Original Message\s*-{2,}", re.IGNORECASE)
UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
NEW_ITEM_RE = re.compile(rb"\d+ \(")
FETCHED_NUMBER = {"UID": re.compile(rb"\bUID (\d+)"), "RFC822.SIZE": re.compile(rb"\bRFC822\.SIZE (\d+)")}
INTERNALDATE_RE = re.compile(rb'INTERNALDATE "\s?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"')
CANCEL_TEXT = """status: cancel

Your owner has cancelled this task. Stop working on it now, at the next point where stopping leaves nothing half done.
Do not reply with results, and do not send any file.
"""

Head = collections.namedtuple("Head", "uid size received header")


def sending_policy():
    """The SMTP policy, except that In-Reply-To and References are message ids: a long one is kept whole on its line,
    where the default policy would fold it as encoded words that no mail program reads as an id."""
    registry = email.headerregistry.HeaderRegistry()
    for name in ("in-reply-to", "references"):
        registry.map_to_type(name, email.headerregistry.MessageIDHeader)
    return email.policy.SMTP.clone(header_factory=registry)


SENDING = sending_policy()


class MailError(Refused):
    """A mail server or the password command could not do its part. The message says what failed, never the password."""


class TooBig(Exception):
    """The task's email would be over MAX_SEND."""


# --- small things

def quoted(text):
    """An IMAP quoted string. The settings refuse a quote or a backslash in what is quoted here."""
    return '"' + text + '"'


def imap_date(moment):
    """An IMAP date such as 14-Dec-2026, with English month names whatever the locale."""
    return f"{moment.day:02d}-{IMAP_MONTHS[moment.month - 1]}-{moment.year:04d}"


def describe(error):
    """What went wrong with a connection, in a few words."""
    if isinstance(error, ssl.SSLCertVerificationError):
        return "its certificate could not be verified"
    if isinstance(error, ssl.SSLError):
        return "the TLS handshake failed"
    if isinstance(error, socket.timeout):
        return f"no answer in {TIMEOUT} seconds"
    if isinstance(error, socket.gaierror):
        return "its name could not be found"
    return error.strerror or error.__class__.__name__


def subject_for(task_id, title):
    tag = f"[muse-task {task_id}]"
    return f"{tag} {title}" if title else tag


def size_note(size=None):
    shown = f" ({size / 1e6:.1f} MB)" if size else ""
    return (f"its email would be over {MAX_SEND // 1000000} MB{shown}: give large inputs to a queue worker "
            "(kind gate or shell)")


# --- the password and the network

def password_for(worker, run=subprocess.run):
    """The first line that the worker's password command prints. The command runs without a shell, with a timeout.

    A failure names the failure, never what the command printed.
    """
    failure = password = done = line = None
    try:
        done = run(list(worker.password_command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                   stderr=subprocess.DEVNULL, timeout=PASSWORD_TIMEOUT, check=False)
    except FileNotFoundError:
        failure = "its password command is not there"
    except PermissionError:
        failure = "its password command cannot be run (permission denied)"
    except subprocess.TimeoutExpired:
        failure = f"its password command took more than {PASSWORD_TIMEOUT} seconds"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        failure = f"its password command could not be run ({error.__class__.__name__})"
    if failure is None:
        if done.returncode != 0:
            failure = f"its password command failed (exit {done.returncode})"
        else:
            line = (done.stdout or b"").split(b"\n", 1)[0].rstrip(b"\r")
            try:
                password = line.decode("utf-8")
            except UnicodeDecodeError:
                failure = "its password command printed something that is not UTF-8 text"
            if failure is None and not password:
                failure = "its password command printed no password"
    done = line = None
    if failure:
        password = None
        raise MailError(failure)
    return password


NOT_ASCII = "the password holds a character that is not ASCII, which the login cannot send"


def smtp_login(client, worker, run):
    """Log in. Returns what failed, or None. The password is dropped at once, here and in the client, which keeps it.

    A failure is said in words of our own: the message of an error raised with the password at hand may quote a part
    of it, as the one about a character that is not ASCII does.
    """
    password = password_for(worker, run)
    failure = None
    try:
        client.login(worker.login, password)
    except smtplib.SMTPAuthenticationError as error:
        failure = f"the SMTP server refused the login (code {error.smtp_code})"
    except smtplib.SMTPNotSupportedError:
        failure = "the SMTP server offers no login"
    except smtplib.SMTPException as error:
        failure = f"the SMTP login failed ({error.__class__.__name__})"
    except UnicodeError:
        failure = NOT_ASCII
    except OSError:
        raise                                       # the connection failed: `send` says how, in its own words
    except Exception as error:
        failure = f"the SMTP login failed ({error.__class__.__name__})"
    finally:
        password = None
        if getattr(client, "password", None) is not None:
            client.password = None
    return failure


def imap_login(client, worker, run):
    """Log in. Returns what failed, or None. imaplib keeps its last commands, the login among them: they are cleared.
    A failure is said in words of our own, as in `smtp_login`."""
    password = password_for(worker, run)
    failure = None
    try:
        client.login(quoted(worker.login), password)
    except imaplib.IMAP4.abort:
        failure = "the IMAP server closed the connection"
    except imaplib.IMAP4.error:
        failure = "the IMAP server refused the login"
    except UnicodeError:
        failure = NOT_ASCII
    except OSError:
        raise                                       # the connection failed: `mailbox` says how, in its own words
    except Exception as error:
        failure = f"the IMAP login failed ({error.__class__.__name__})"
    finally:
        password = None
        log = getattr(client, "_cmd_log", None)
        if isinstance(log, dict):
            log.clear()
    return failure


def close_quietly(client, how):
    if client is None:
        return
    try:
        getattr(client, how)()
    except Exception:
        try:
            client.close()
        except Exception:
            pass


class Network:
    """SMTP to send and IMAP to read: the only part of muse-pool that opens a network connection.

    The tests replace it with a fake that has the same two methods. The library classes can be swapped for fakes too.
    """

    def __init__(self, smtp=smtplib.SMTP, smtp_ssl=smtplib.SMTP_SSL, imap=imaplib.IMAP4_SSL, run=subprocess.run):
        self.smtp, self.smtp_ssl, self.imap, self.run = smtp, smtp_ssl, imap, run

    def send(self, worker, sender, recipient, data):
        """Send one message, as bytes, over TLS: implicit on port 465, STARTTLS on any other port. Else MailError.

        The client greets the server as EHLO_NAME: by default smtplib gives this computer's own name, which the server
        writes into the email's Received header, which reaches Muse Mail with the email.
        """
        host, port = worker.smtp
        failure, client = None, None
        try:
            context = ssl.create_default_context()
            if port == 465:
                client = self.smtp_ssl(host, port, local_hostname=EHLO_NAME, timeout=TIMEOUT, context=context)
            else:
                client = self.smtp(host, port, local_hostname=EHLO_NAME, timeout=TIMEOUT)
                client.ehlo()
                if not client.has_extn("starttls"):
                    failure = f"the SMTP server {host}:{port} does not offer STARTTLS, and nothing is sent without TLS"
                else:
                    client.starttls(context=context)
                    client.ehlo()
            if failure is None:
                failure = smtp_login(client, worker, self.run)
            if failure is None:
                client.sendmail(sender, [recipient], data)
        except smtplib.SMTPRecipientsRefused:
            failure = "the SMTP server refused the recipient"
        except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as error:
            failure = f"the SMTP server refused the message (code {error.smtp_code})"
        except smtplib.SMTPServerDisconnected:
            failure = "the SMTP server closed the connection"
        except smtplib.SMTPException as error:
            failure = f"the SMTP exchange failed ({error.__class__.__name__})"
        except OSError as error:
            failure = f"the SMTP server {host}:{port} could not be reached: {describe(error)}"
        finally:
            close_quietly(client, "quit")
        if failure:
            raise MailError(failure)

    @contextlib.contextmanager
    def mailbox(self, worker):
        """The worker's IMAP folder over TLS, opened read-only (EXAMINE): no flag changes, and nothing is deleted or moved."""
        host, port = worker.imap
        failure, client = None, None
        try:
            try:
                client = self.imap(host, port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT)
                failure = imap_login(client, worker, self.run)
                if failure is None:
                    kind, _ = client.select(quoted(worker.folder), readonly=True)
                    if kind != "OK":
                        failure = f"the IMAP folder {worker.folder} could not be opened"
            except imaplib.IMAP4.abort:
                failure = "the IMAP server closed the connection"
            except imaplib.IMAP4.error:
                failure = "the IMAP server refused a command"
            except OSError as error:
                failure = f"the IMAP server {host}:{port} could not be reached: {describe(error)}"
            if failure:
                raise MailError(failure)
            yield ImapFolder(client)
        finally:
            close_quietly(client, "logout")


def fetch_items(data):
    """[[text, literal]], one for each message in an imaplib FETCH answer. The text joins what came before and after
    the literal; the literal is None when the answer had none."""
    items = []
    for part in data or []:
        if isinstance(part, tuple) and len(part) == 2 and isinstance(part[0], bytes):
            items.append([part[0], part[1] if isinstance(part[1], bytes) else None])
        elif isinstance(part, bytes):
            if not items or NEW_ITEM_RE.match(part):
                items.append([part, None])
            else:
                items[-1][0] += b" " + part
    return items


def fetched_number(text, name):
    match = FETCHED_NUMBER[name].search(text)
    return int(match.group(1)) if match else None


def internal_date(text):
    """The INTERNALDATE in a FETCH answer, as an aware UTC time, or None."""
    match = INTERNALDATE_RE.search(text)
    if not match:
        return None
    day, month, year, hour, minute, second, sign, zone_hours, zone_minutes = match.groups()
    names = [name.encode("ascii").lower() for name in IMAP_MONTHS]
    if month.lower() not in names:
        return None
    try:
        offset = timedelta(hours=int(zone_hours), minutes=int(zone_minutes)) * (-1 if sign == b"-" else 1)
        moment = datetime(int(year), names.index(month.lower()) + 1, int(day), int(hour), int(minute), int(second),
                          tzinfo=timezone(offset))
    except ValueError:
        return None
    return moment.astimezone(timezone.utc)


class ImapFolder:
    """An open, read-only IMAP folder, addressed by UID, never by sequence number."""

    def __init__(self, client):
        self.client = client

    def command(self, *words):
        failure = None
        try:
            kind, data = self.client.uid(*words)
        except imaplib.IMAP4.abort:
            failure = "the IMAP server closed the connection"
        except imaplib.IMAP4.error:
            failure = "the IMAP server refused a command"
        except OSError as error:
            failure = f"the IMAP connection failed: {describe(error)}"
        if failure:
            raise MailError(failure)
        if kind != "OK":
            raise MailError(f"the IMAP server answered {clean(kind, 10)} to {words[0]}")
        return data

    def search(self, sender, since):
        """The UIDs of the messages FROM this address SINCE this IMAP date. The server's match is only a first sieve."""
        data = self.command("SEARCH", "FROM", quoted(sender), "SINCE", since)
        words = b" ".join(part for part in data if isinstance(part, bytes)).split()
        return sorted({int(word) for word in words if word.isdigit()})

    def headers(self, uids):
        """Head(uid, size, received, header fields) for each message, one batch at a time, without downloading a body
        or setting a flag. The header fields are the HEADER_FIELDS, in their order in the message, and at most
        MAX_HEADER + 1 bytes of them: a header longer than MAX_HEADER is over the cap."""
        fields = f"BODY.PEEK[HEADER.FIELDS ({' '.join(HEADER_FIELDS)})]<0.{MAX_HEADER + 1}>"
        for start in range(0, len(uids), FETCH_BATCH):
            batch = ",".join(str(uid) for uid in uids[start:start + FETCH_BATCH])
            for text, literal in fetch_items(self.command("FETCH", batch, f"(UID RFC822.SIZE INTERNALDATE {fields})")):
                uid, size = fetched_number(text, "UID"), fetched_number(text, "RFC822.SIZE")
                if uid is not None and size is not None:
                    yield Head(uid, size, internal_date(text), literal or b"")

    def message(self, uid):
        """One whole message, as bytes, without setting its \\Seen flag."""
        for text, literal in fetch_items(self.command("FETCH", str(uid), "(UID BODY.PEEK[])")):
            if fetched_number(text, "UID") == uid and literal is not None:
                return literal
        raise MailError("the IMAP server sent no message for a UID it had listed")


NETWORK = Network()


# --- the task email

def protocol_text():
    """worker/mail-protocol.md: the mail worker's charter, at the top of every task email."""
    path = config.skill_dir() / "worker" / PROTOCOL
    try:
        with open_regular(path, PROTOCOL) as stream:
            data = stream.read(1 << 16)
        return data.decode("utf-8").rstrip("\n")
    except (Refused, OSError, UnicodeDecodeError):
        raise Refused(f"worker/{PROTOCOL} cannot be read: it is the text every task email starts with") from None


def task_body(task_text):
    """What the email says, and what task.md keeps: the protocol, then the task (its front matter and instructions)."""
    return protocol_text() + "\n\n" + task_text


class Capped(io.BytesIO):
    """A buffer that stops keeping bytes once it passes its limit, and says so in `over`."""

    def __init__(self, limit):
        super().__init__()
        self.limit, self.over = limit, False

    def write(self, data):
        if self.over or self.tell() + len(data) > self.limit:
            self.over = True
            return len(data)                         # dropped: the archive is too big to send anyway
        return super().write(data)


def build_archive(staged, created, limit=None):
    """in.zip's bytes: each staged input under its path inside in/, deflated. TooBig when it cannot fit in an email.

    A file is read without following a symlink. The archive stops growing at the limit, so that a large input is
    never held in memory.
    """
    limit = MAX_SEND * 3 // 4 if limit is None else limit          # base64 makes 4 bytes of every 3
    buffer = Capped(limit)
    stamp = (max(created.year, 1980), created.month, created.day, created.hour, created.minute, created.second)
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative, source, size in staged:
            info = zipfile.ZipInfo(relative, date_time=stamp)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (stat.S_IFREG | 0o600) << 16
            info.file_size = size
            with open_regular(source, "an input file") as reader, archive.open(info, "w") as writer:
                while not buffer.over:
                    chunk = reader.read(CHUNK)
                    if not chunk:
                        break
                    writer.write(chunk)
            if buffer.over:
                break
    if buffer.over:
        raise TooBig()
    return buffer.getvalue()


def task_message(worker, task_id, title, body, archive, sent_at):
    """(the message as bytes, its Message-ID, its subject): text/plain in UTF-8, and in.zip when there are inputs."""
    message = EmailMessage(policy=SENDING)
    subject = subject_for(task_id, title)
    message_id = email.utils.make_msgid(idstring=task_id, domain=config.domain_of(worker.sender))
    message["From"] = worker.sender
    message["To"] = worker.mailbox
    message["Subject"] = subject
    message["Message-ID"] = message_id
    message["Date"] = email.utils.format_datetime(sent_at)
    message.set_content(body, subtype="plain", charset="utf-8", cte="quoted-printable")
    if archive is not None:
        message.add_attachment(archive, maintype="application", subtype="zip", filename=ARCHIVE)
    return message.as_bytes(), message_id, subject


def cancel_message(sent, task_id, now):
    """The cancel email: in the task's thread, first line `status: cancel`."""
    message = EmailMessage(policy=SENDING)
    message["From"] = sent["from"]
    message["To"] = sent["to"]
    message["Subject"] = "Re: " + sent["subject"]
    message["In-Reply-To"] = sent["message_id"]
    message["References"] = sent["message_id"]
    message["Message-ID"] = email.utils.make_msgid(idstring=f"{task_id}-cancel", domain=config.domain_of(sent["from"]))
    message["Date"] = email.utils.format_datetime(now)
    message.set_content(CANCEL_TEXT, subtype="plain", charset="utf-8", cte="quoted-printable")
    return message.as_bytes()


# --- the record

def read_json(path, limit=1 << 16):
    """A small JSON object that muse-task wrote, read as data: None when it is missing, too long or not an object."""
    try:
        with open_regular(path, "a record") as stream:
            data = stream.read(limit + 1)
        value = json.loads(data.decode("utf-8"), parse_constant=config.reject_constant) if len(data) <= limit else None
    except (Refused, OSError, UnicodeDecodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def one_line(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(char) < 32 or ord(char) == 127 for char in value)


def read_sent(record):
    """sent.json, when it holds what the cancel email and the search for replies need. Else None."""
    sent = read_json(record / "sent.json")
    if (sent is None or not isinstance(sent.get("message_id"), str) or not MESSAGE_ID_RE.fullmatch(sent["message_id"])
            or not one_line(sent.get("subject"), 400) or config.parse_iso(sent.get("sent_at")) is None
            or config.parse_iso(sent.get("deadline")) is None):
        return None
    for key in ("from", "to"):
        if not isinstance(sent.get(key), str) or not config.ADDRESS_RE.fullmatch(sent[key]):
            return None
    return sent


def read_reply(record):
    """reply.json, when the final reply has been read: its status is one of FINAL."""
    reply = read_json(record / "reply.json")
    if reply is None or reply.get("status") not in FINAL:
        return None
    notes = reply.get("notes")
    reply["notes"] = [note for note in notes if isinstance(note, str)] if isinstance(notes, list) else []
    return reply


def has_marker(record, name):
    return os.path.lexists(record / name)


def is_record(path):
    """A task's record folder: a real folder that holds a real sent.json."""
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and stat.S_ISREG(os.lstat(path / "sent.json").st_mode)
    except FileNotFoundError:
        return False


def count_open(worker):
    """(sent and not answered, claimed and not answered) among the worker's records."""
    waiting = claimed = 0
    try:
        names = os.listdir(worker.root)
    except OSError:
        return 0, 0
    for name in names:
        record = worker.root / name
        if not config.is_id(name) or not is_record(record):
            continue
        if has_marker(record, "reply.json") or has_marker(record, "cancelled"):
            continue
        if has_marker(record, "claimed"):
            claimed += 1
        else:
            waiting += 1
    return waiting, claimed


@contextlib.contextmanager
def task_lock(record):
    """One muse-task at a time reads a task's replies or cancels it."""
    handle = os.open(record / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def make_record(worker, task_id, body, staged, sent, copy):
    """The task's record, made before the email is sent: task.md, in/ and sent.json. `copy` copies one input file."""
    record = worker.root / task_id
    try:
        os.mkdir(record, 0o700)
    except FileExistsError:
        raise Refused(f"a task with the id {task_id} exists already") from None
    try:
        atomic_write(record / "task.md", body.encode("utf-8"))
        os.mkdir(record / "in", 0o700)
        for relative, source, _ in staged:
            copy(source, record / "in" / relative)
        atomic_write(record / "sent.json", (json.dumps(sent, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    except BaseException:
        shutil.rmtree(record, ignore_errors=True)
        raise
    return record


def remove(path):
    """Remove a file, a symlink (never what it points to) or a folder."""
    try:
        if stat.S_ISDIR(os.lstat(path).st_mode):
            shutil.rmtree(path, ignore_errors=True)
        else:
            os.unlink(path)
    except FileNotFoundError:
        pass


# --- reading a reply

def parse_message(data, headers_only=False):
    try:
        return BytesParser(policy=email.policy.default).parsebytes(data, headersonly=headers_only)
    except Exception:                    # mail is untrusted: a message the parser chokes on is no reply
        return None


def raw_values(message, name):
    """The values of the headers with this name, as the message has them: nothing is parsed, so nothing can raise."""
    return [str(value) for key, value in message.raw_items() if key.strip().lower() == name]


def sender_of(message):
    """The one address in the one From header, in lower case, or None. A From over FROM_MAX characters is not parsed:
    a reply's never is, and a long list of addresses takes seconds to parse."""
    raw = raw_values(message, "from")
    if len(raw) != 1 or len(raw[0]) > FROM_MAX:
        return None
    header = message["From"]
    addresses = getattr(header, "addresses", ()) if header is not None else ()
    if len(addresses) != 1 or not addresses[0].addr_spec:
        return None
    return addresses[0].addr_spec.lower()


def belongs(message, task_id, message_id):
    """The subject holds `[muse-task <id>]` exactly, or In-Reply-To or References holds the task's Message-ID."""
    if f"[muse-task {task_id}]" in str(message.get("Subject", "")):
        return True
    for name in ("In-Reply-To", "References"):
        for value in message.get_all(name) or ():
            if message_id in MESSAGE_ID_RE.findall(str(value)):
                return True
    return False


def without_comments(text):
    """An Authentication-Results value without its (comments), which may nest; quoted strings are kept."""
    out, depth, quoting, escaped = [], 0, False, False
    for char in text:
        if escaped:
            escaped = False
            if not depth:
                out.append(char)
        elif char == "\\" and (quoting or depth):
            escaped = True
            if not depth:
                out.append(char)
        elif quoting:
            out.append(char)
            quoting = char != '"'
        elif depth:
            depth += 1 if char == "(" else -1 if char == ")" else 0
        elif char == "(":
            depth = 1
            out.append(" ")
        else:
            quoting = char == '"'
            out.append(char)
    return "".join(out)


def split_outside_quotes(text, separator):
    parts, current, quoting, escaped = [], [], False, False
    for char in text:
        if escaped:
            escaped = False
        elif char == "\\" and quoting:
            escaped = True
        elif char == '"':
            quoting = not quoting
        elif char == separator and not quoting:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


PAIR_RE = re.compile(r'([A-Za-z0-9._/-]+)[ \t]*=[ \t]*("(?:[^"\\]|\\.)*"|[^\s;"]+)')


def parse_auth_results(value):
    """(authserv-id, [(method, result, {property: value})]) from one Authentication-Results header (RFC 8601)."""
    parts = split_outside_quotes(without_comments(re.sub(r"[\r\n]", "", value)), ";")
    first = parts[0].split()
    server = first[0].strip('"').lower() if first else None
    results = []
    for part in parts[1:]:
        pairs = PAIR_RE.findall(part)
        if not pairs:
            continue
        method, result = pairs[0][0].split("/", 1)[0].lower(), pairs[0][1].strip('"').lower()
        properties = {}
        for key, item in pairs[1:]:
            properties.setdefault(key.lower(), item[1:-1] if item.startswith('"') else item)
        results.append((method, result, properties))
    return server, results


def within(found, domain):
    found = found.lower().rstrip(".")
    return bool(found) and (found == domain or found.endswith("." + domain))


def authenticated(message, auth_server, domain):
    """The topmost Authentication-Results header whose authserv-id is `auth_server` (the provider prepends its own, so
    any below it may be forged) shows dmarc=pass for the domain, or dkim=pass for the domain or a subdomain of it."""
    for name, value in message.raw_items():
        if name.strip().lower() != "authentication-results":       # ARC-Authentication-Results is another name
            continue
        server, results = parse_auth_results(str(value))
        if server != auth_server.lower():
            continue
        for method, result, properties in results:
            if result != "pass":
                continue
            if method == "dmarc" and properties.get("header.from", "").lower().rstrip(".") == domain:
                return True
            if method == "dkim":
                signer = properties.get("header.d")
                if signer is None and "@" in properties.get("header.i", ""):
                    signer = properties["header.i"].rsplit("@", 1)[1]
                if signer and within(signer, domain):
                    return True
        return False                         # only the topmost of the provider's headers counts
    return False


def judge(message, expected, domain, task_id, message_id, auth_server):
    """"reply", "other" (not from the mailbox, or not about this task) or "unauthenticated"."""
    try:
        if sender_of(message) != expected or not belongs(message, task_id, message_id):
            return "other"
        if auth_server and not authenticated(message, auth_server, domain):
            return "unauthenticated"
    except Exception:                    # a header the parser cannot read: not a reply that can be trusted
        return "other"
    return "reply"


class HtmlText(html.parser.HTMLParser):
    """Crude text from HTML: the words, a line break at each block, nothing of scripts, styles or quoted mail."""

    BREAKS = {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "table", "ul", "ol", "hr"}
    # Not "head": its end tag may be left out, and nothing would mark where the body starts. Its text is in these.
    HIDDEN = {"script", "style", "title", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag in self.BREAKS and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BREAKS and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_to_text(text):
    parser = HtmlText()
    try:
        parser.feed(text)
        parser.close()
    except Exception:                    # crude: what was read so far
        pass
    lines = [re.sub(r"[ \t\f\v\xa0]+", " ", line).strip() for line in "".join(parser.parts).split("\n")]
    kept = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    return "\n".join(kept).strip("\n")


def part_text(part):
    try:
        text = part.get_content()
    except Exception:                    # an unknown charset, or a broken encoding
        text = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    return text if isinstance(text, str) else ""


def unsplit(part):
    """A multipart part, or one inside it, that the parser could not split into parts: its payload stayed text."""
    if part.get_content_maintype() != "multipart":
        return False
    children = part.get_payload()
    if not isinstance(children, list):
        return True
    return any(unsplit(child) for child in children if isinstance(child, email.message.Message))


def reply_text(message):
    """The reply's text/plain part, or crude text from its text/html part, without the quoted original.

    A message with a multipart part that the parser could not split raises ValueError: it is not read. Python's own
    search for the text gives up on such a part on 3.9, and passes over it on 3.12, where a damaged message would read
    as a reply with no text, and so end its task as failed.
    """
    if unsplit(message):
        raise ValueError("a multipart part could not be split into parts")
    body = message.get_body(preferencelist=("plain",))
    if body is not None:
        text = part_text(body)
    else:
        body = message.get_body(preferencelist=("html",))
        text = html_to_text(part_text(body)) if body is not None else ""
    return strip_quoted(text.replace("\r\n", "\n").replace("\r", "\n"))


def strip_quoted(text):
    """The text without the quoted original: no line that starts with >, and nothing from a line like "On ... wrote:"."""
    lines = text.split("\n")
    kept = []
    for number, line in enumerate(lines):
        bare = line.strip()
        both = bare + " " + lines[number + 1].strip() if number + 1 < len(lines) else bare
        if ORIGINAL_RE.fullmatch(bare) or ATTRIBUTION_RE.fullmatch(bare) or (
                bare.startswith("On ") and ATTRIBUTION_RE.fullmatch(both)):
            break
        if bare.startswith(">"):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip("\n")


def status_word(text):
    """The word of the first line, among the first 5 non-empty ones, that reads `status: <word>`. None if none does."""
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    for line in lines[:STATUS_LINES]:
        match = STATUS_RE.fullmatch(line)
        if match:
            return match.group(1).lower()
    return None


def final_status(word):
    """(the status a final reply gives the task, a line for the top of result.md or "")."""
    if word in FINAL:
        return word, ""
    if word is None:
        return "failed", "muse-task: the reply had no status line, so the task counts as failed.\n\n"
    return "failed", (f"muse-task: the reply's status line says {clean(word, 20)!r}, which is not done, blocked, failed "
                      "or expired, so the task counts as failed.\n\n")


def safe_name(raw, taken):
    """A name for a saved attachment: its basename, made of safe characters, no leading dot, never empty, never ..,
    capped in length, and numbered when it is taken already (ignoring case, as the file system may)."""
    name = UNSAFE_RE.sub("_", (raw or "").replace("\\", "/").split("/")[-1]).lstrip(".-")
    if not name.strip("._-"):
        name = "attachment"
    stem, suffix = name, ""
    if "." in name[1:]:
        head, tail = name.rsplit(".", 1)
        if tail and len(tail) <= SUFFIX_MAX:
            stem, suffix = head, "." + tail
    number = 1
    while True:
        mark = f"-{number}" if number > 1 else ""
        candidate = stem[:NAME_MAX - len(suffix) - len(mark)].rstrip(".") + mark + suffix
        if candidate.lower() not in taken:
            taken.add(candidate.lower())
            return candidate
        number += 1


def leaves(part):
    """The parts that are not multipart containers. A forwarded message is one leaf: it is never opened. A part whose
    type cannot be read, and a multipart part that the parser could not split into parts, hold no leaf."""
    try:
        container = part.get_content_maintype() == "multipart"
        children = part.get_payload() if container else None
    except Exception:                    # mail is untrusted: a part the parser chokes on is no file
        return
    if not container:
        yield part
    elif isinstance(children, list):     # a multipart part without its boundary keeps its payload as text
        for child in children:
            if isinstance(child, email.message.Message):
                yield from leaves(child)


def attachments(message):
    """[(the name it came with, its bytes)]: every part that is an attachment or has a file name, except the text.
    Nothing in it raises: a part that cannot be read is passed over."""
    try:
        body = message.get_body(preferencelist=("plain",)) or message.get_body(preferencelist=("html",))
    except Exception:
        body = None
    found = []
    for part in leaves(message):
        if part is body:
            continue
        try:
            name = part.get_filename()
            disposition = part.get_content_disposition()
        except Exception:
            name, disposition = None, None
        if disposition != "attachment" and not name:
            continue
        try:
            if part.get_content_maintype() == "message":
                data = part.get_content().as_bytes()
            else:
                data = part.get_payload(decode=True)
        except Exception:
            data = None
        if isinstance(data, bytes):
            found.append((name or "", data))
    return found


def received_time(head, message, now):
    """When the reply came: the provider's INTERNALDATE, else its Date header, never later than now."""
    moment = head.received
    if moment is None:
        try:
            moment = email.utils.parsedate_to_datetime(str(message["Date"]))
            moment = moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
        except Exception:
            moment = None
    return now if moment is None or moment > now else moment.replace(microsecond=0)


Reply = collections.namedtuple("Reply", "head message text word")
Outcome = collections.namedtuple("Outcome", "claimed finals notes")


def plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


def read_replies(worker, sent, task_id, network):
    """Read the mailbox once: (claimed, [final replies, earliest first], notes). The network may raise MailError."""
    expected, domain = sent["to"].lower(), config.domain_of(sent["to"])
    auth_server = None if worker.auth_server == config.NO_AUTH_CHECK else worker.auth_server
    since = imap_date(config.parse_iso(sent["sent_at"]) - timedelta(days=1))
    notes = [] if auth_server else ["replies are not authenticated: this worker's auth_server is none"]
    failed_auth = too_big = long_header = unreadable = 0
    replies, candidates = [], []
    with network.mailbox(worker) as folder:
        uids = folder.search(expected, since)
        if len(uids) > MAX_SCAN:
            notes.append(f"only the newest {MAX_SCAN} of {len(uids)} messages from the mailbox were looked at")
            uids = uids[-MAX_SCAN:]
        for head in folder.headers(uids):                  # a batch at a time: only the candidates are kept
            if len(head.header) > MAX_HEADER:
                long_header += 1
                continue
            message = parse_message(head.header, headers_only=True)
            verdict = "other" if message is None else judge(message, expected, domain, task_id, sent["message_id"], auth_server)
            if verdict == "unauthenticated":
                failed_auth += 1
            elif verdict == "reply" and head.size > MAX_REPLY:
                too_big += 1
            elif verdict == "reply":
                candidates.append(head)
        candidates.sort(key=lambda head: head.uid)        # UIDs grow as mail arrives: the earliest first
        for head in candidates[:MAX_REPLIES]:
            message = parse_message(folder.message(head.uid))
            # The message as it came, judged again: its headers are the ones the reply is read by.
            verdict = "other" if message is None else judge(message, expected, domain, task_id, sent["message_id"], auth_server)
            if verdict != "reply":
                failed_auth += verdict == "unauthenticated"
                unreadable += verdict != "unauthenticated"
                continue
            try:
                text = reply_text(message)
            except Exception:
                unreadable += 1
                continue
            replies.append(Reply(head, message, text, status_word(text)))
    if failed_auth:
        notes.append(f"ignored {plural(failed_auth, 'message that', 'messages that')} failed authentication")
    if too_big:
        notes.append(f"skipped {plural(too_big, 'message', 'messages')} over {MAX_REPLY // 1000000} MB, without reading")
    if long_header:
        notes.append(f"skipped {plural(long_header, 'message', 'messages')} with over {MAX_HEADER // 1024} KiB of "
                     "header, without reading")
    if unreadable:
        notes.append(f"{plural(unreadable, 'message', 'messages')} from the mailbox could not be read")
    if len(candidates) > MAX_REPLIES:
        notes.append(f"{len(candidates) - MAX_REPLIES} later replies were not read")
    finals = [reply for reply in replies if reply.word != "claimed"]
    if len(finals) > 1:
        notes.append(f"{len(finals)} final replies came; the earliest is used")
    return Outcome(any(reply.word == "claimed" for reply in replies), finals, notes)


def write_outputs(folder, files):
    """Save attachments into a new folder of ours: (files saved, bytes saved, notes). Never through a symlink."""
    taken, saved, total, over_count, over_bytes = set(), 0, 0, 0, 0
    for raw, data in files:
        if saved >= config.MAX_FILES:
            over_count += 1
            continue
        if total + len(data) > MAX_OUT_BYTES:
            over_bytes += 1
            continue
        name = safe_name(raw, taken)
        handle = os.open(folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        saved, total = saved + 1, total + len(data)
    notes = []
    if over_count:
        notes.append(f"{plural(over_count, 'attachment was', 'attachments were')} not saved: a reply brings at most "
                     f"{config.MAX_FILES} files")
    if over_bytes:
        notes.append(f"{plural(over_bytes, 'attachment was', 'attachments were')} not saved: a reply brings at most "
                     f"{MAX_OUT_BYTES // 1000000} MB")
    return saved, total, notes


def save_reply(record, reply, notes, now):
    """Write result.md, out/ and reply.json from the final reply. reply.json comes last: it is the record that the task
    ended, so a run that stops halfway leaves a task that is read again."""
    status, preface = final_status(reply.word)
    text = preface + reply.text.strip("\n") + "\n"
    data = text.encode("utf-8")
    if len(data) > config.MAX_TEXT:
        data = data[:config.MAX_TEXT].decode("utf-8", "ignore").encode("utf-8") + b"\n\nmuse-task: the reply's text was cut at 1 MiB.\n"
    scratch = record / f".reply-{config.random_suffix(8)}"
    os.mkdir(scratch, 0o700)
    try:
        os.mkdir(scratch / "out", 0o700)
        count, total, more = write_outputs(scratch / "out", attachments(reply.message))
        atomic_write(scratch / "result.md", data)
        for leftover in ("out", "result.md"):             # from a run that stopped before reply.json
            remove(record / leftover)
        os.rename(scratch / "out", record / "out")
        os.rename(scratch / "result.md", record / "result.md")
        # The raw header, never the parsed one: parsing a malformed Message-ID, such as <>, raises on some Pythons.
        message_id = MESSAGE_ID_RE.findall(" ".join(raw_values(reply.message, "message-id")[:1]))
        saved = {"status": status, "word": clean(reply.word, 20) if reply.word else None,
                 "received_at": config.iso(received_time(reply.head, reply.message, now)), "read_at": config.iso(now),
                 "message_id": message_id[0] if message_id else None, "files": count, "bytes": total,
                 "notes": notes + more}
        atomic_write(record / "reply.json", (json.dumps(saved, indent=1, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        remove(scratch)
    return saved


def settle(worker, record, task_id, network, now=None):
    """{"state", "notes", "deadline", "reply"} of a mail task. When it is still open, the mailbox is read once.

    A mailbox that cannot be read leaves the task as it stood, with a note that says why.
    """
    now = (now or config.now_utc()).replace(microsecond=0)
    sent = read_sent(record)
    if sent is None:
        raise Refused(f"the record of task {task_id} is damaged: its sent.json cannot be read")
    found = {"state": None, "notes": [], "deadline": sent["deadline"], "reply": None}
    with task_lock(record):
        reply = read_reply(record)
        if reply is not None:
            return dict(found, state=reply["status"], notes=reply["notes"], reply=reply)
        if has_marker(record, "cancelled"):
            return dict(found, state="cancelled")
        try:
            outcome = read_replies(worker, sent, task_id, network)
        except MailError as error:
            state = "claimed" if has_marker(record, "claimed") else "waiting"
            return dict(found, state=state, notes=[f"the mailbox of {worker.name} could not be read: {error}"])
        if outcome.finals:
            reply = save_reply(record, outcome.finals[0], outcome.notes, now)
            return dict(found, state=reply["status"], notes=reply["notes"], reply=reply)
        if outcome.claimed and not has_marker(record, "claimed"):
            atomic_write(record / "claimed", f"claimed {config.iso(now)}\n".encode("utf-8"))
        state = "claimed" if outcome.claimed or has_marker(record, "claimed") else "waiting"
        return dict(found, state=state, notes=outcome.notes)


def cancel(worker, record, task_id, network, now=None):
    """Mark the task cancelled, then send the cancel email in the task's thread. Returns what the task was.

    The mark comes first, as the record does in `submit`: a mark that cannot be written sends nothing, and a send that
    fails takes the mark back. The task's lock is held until then, so `status`, `wait` and `fetch`, which read the task
    under it, never see a mark that is taken back.
    """
    now = (now or config.now_utc()).replace(microsecond=0)
    sent = read_sent(record)
    if sent is None:
        raise Refused(f"the record of task {task_id} is damaged: its sent.json cannot be read")
    with task_lock(record):
        reply = read_reply(record)
        if reply is not None:
            raise Refused(f"the task has ended already: {reply['status']}")
        if has_marker(record, "cancelled"):
            raise Refused("the task has ended already: cancelled")
        was = "claimed" if has_marker(record, "claimed") else "waiting"
        try:
            atomic_write(record / "cancelled", f"cancelled {config.iso(now)}\n".encode("utf-8"))
        except OSError as error:
            raise Refused(f"the task could not be marked cancelled ({error.strerror or error.__class__.__name__}), so "
                          "no cancel email was sent") from None
        try:
            network.send(worker, sent["from"], sent["to"], cancel_message(sent, task_id, now))
        except BaseException as error:
            remove(record / "cancelled")
            if isinstance(error, MailError):
                raise Refused(f"{worker.name}: the cancel email could not be sent ({error}), so the task is not "
                              "cancelled") from None
            raise
    return was
