"""The pool's settings, and the names and limits that `muse-gate` and `muse-task` share.

A worker is one Muse account. Which workers a computer has, and where each one's queue folder is, is in a settings file
that belongs to the user and never to this repository:

    ~/.config/muse-pool/workers.json       or the file $MUSE_POOL_CONFIG names

`workers.example.json` beside this package shows its shape; `muse-task init <worker>` writes the entries. Three kinds
of worker:

- `gate`: its SSH key can run only `muse-gate`, which works inside the worker's own folder (its `root`, by default
  `~/muse-pool/<name>/`). A task is a folder there: `task.md` and the input files in `in/`.
- `shell`: its SSH key opens a shell. Its queue is a flat folder of one Markdown file per task, and its inputs and
  outputs are in a folder of their own (`files`, by default `~/muse-pool/<name>/`). The pool supports it for a worker
  that already works this way; `docs/security.md` says why a gate worker is the safer choice.
- `mail`: it has no key and no queue. `muse-task` sends each task by email from the owner's verified address (`sender`)
  to the account's Muse Mail address (`mailbox`), and reads the reply from the sender's mailbox (`mail.py`). Its `root`,
  by default `~/muse-pool/<name>/`, holds muse-task's own record of each task.

Python 3.9 standard library only. POSIX only (it relies on `O_NOFOLLOW` and `rename`).
"""
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path

ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,63}")          # matched with fullmatch, never with $: $ lets a newline through
STATUSES = ("done", "blocked", "cancelled", "failed", "expired", "invalid")
ENDED_IN_DONE = ("done", "blocked", "cancelled")          # the other statuses end in failed/
KINDS = ("gate", "shell", "mail")
QUEUE_FOLDERS = ("inbox", "claimed", "done", "failed", "tmp")
MAIL_REQUIRED = ("mailbox", "sender", "smtp", "imap", "password_command", "auth_server")
MAIL_KEYS = MAIL_REQUIRED + ("login", "folder")             # a mail worker's settings, which no other kind may have
WORKER_KEYS = ("name", "kind", "root", "files", "enabled", "note") + MAIL_KEYS
# One plain address: no display name, no space, no newline, no quote. Its parts are kept to what every server accepts.
ADDRESS_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
                        r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+")
HOST_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
SERVER_RE = re.compile(r"(" + HOST_RE.pattern + r"):([0-9]{1,5})")
LOGIN_RE = re.compile(r"[!#-\[\]-~]{1,254}")              # printable ASCII without a space, a quote or a backslash
FOLDER_RE = re.compile(r"[ !#$&-)+-\[\]-~]{1,200}")        # printable ASCII without a quote, a backslash, % or *
NO_AUTH_CHECK = "none"                                    # auth_server "none" turns the check of replies off
MAX_TEXT = 1 << 20                                        # task.md and result.md: 1 MiB
MAX_FILES = 1000                                          # files in one task's in/, and in its out/
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class SettingsError(Exception):
    """The settings file is missing, unreadable or does not describe a pool. `missing` says it is not there at all."""

    def __init__(self, message, missing=False):
        super().__init__(message)
        self.missing = missing


def is_id(text):
    return isinstance(text, str) and ID_RE.fullmatch(text) is not None


def is_number(value):
    """A JSON number: not a bool, which Python counts as an int."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def reject_constant(name):
    """For json.loads(parse_constant=...): NaN and Infinity are not JSON."""
    raise ValueError(f"{name} is not JSON")


def now_utc():
    return datetime.now(timezone.utc)


def iso(moment=None):
    """A UTC time as 2026-01-15T05:11:02Z."""
    return (moment or now_utc()).strftime(TIME_FORMAT)


def parse_iso(text):
    """A UTC time such as 2026-01-15T05:11:02Z as an aware datetime, or None when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.strptime(text, TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def random_suffix(length=6):
    return secrets.token_hex(length // 2 + 1)[:length]


def settings_path():
    """The settings file: $MUSE_POOL_CONFIG, else ~/.config/muse-pool/workers.json."""
    named = os.environ.get("MUSE_POOL_CONFIG")
    if named:
        return Path(os.path.expanduser(named))
    return Path.home() / ".config" / "muse-pool" / "workers.json"


def default_settings_path():
    return Path.home() / ".config" / "muse-pool" / "workers.json"


def state_root():
    return Path.home() / ".local" / "state"


def gate_log_dir():
    """Where `muse-gate` writes one line per call."""
    return state_root() / "muse-gate"


def task_state_dir():
    """What `muse-task` keeps between its runs: the worker it picked last."""
    return state_root() / "muse-task"


def skill_dir():
    return Path(__file__).resolve().parent.parent


def gate_script():
    """The real, absolute path of `bin/muse-gate`, wherever this copy of the skill is installed."""
    return Path(os.path.realpath(skill_dir() / "bin" / "muse-gate"))


def location(text, what):
    """A folder from the settings file: absolute, or starting with ~/ for the home folder."""
    if not isinstance(text, str) or not text or "\x00" in text:
        raise SettingsError(f"{what} is a path")
    if not (text.startswith("~/") or text.startswith("/")):
        raise SettingsError(f"{what} is an absolute path, or one that starts with ~/ (not {text!r})")
    return Path(os.path.normpath(os.path.expanduser(text)))


def address(text, what):
    """One plain email address, such as muse@example.com: no display name, no space, no newline."""
    if not isinstance(text, str) or len(text) > 254 or not ADDRESS_RE.fullmatch(text):
        raise SettingsError(f"{what} is one plain email address, such as someone@example.com: no name, no space")
    return text


def domain_of(text):
    """The domain of an address that `address` accepted, in lower case."""
    return text.rsplit("@", 1)[1].lower()


def server(text, what):
    """`host:port` as (host, port)."""
    match = SERVER_RE.fullmatch(text) if isinstance(text, str) else None
    if not match or not 1 <= int(match.group(2)) <= 65535:
        raise SettingsError(f"{what} is host:port, such as mail.example.com:993")
    return match.group(1), int(match.group(2))


def command(value, what):
    """A program and its arguments, as a list of strings. It is run without a shell, so nothing in it is expanded."""
    if (not isinstance(value, list) or not value or not all(isinstance(word, str) for word in value)
            or not value[0] or any("\x00" in word for word in value)):
        raise SettingsError(f'{what} is a list of strings: a program and its arguments, such as ["program", "--flag"]')
    return tuple(value)


class Worker:
    """One entry of the settings file, checked."""

    def __init__(self, data):
        if not isinstance(data, dict):
            raise SettingsError("a worker is an object")
        unknown = sorted(set(data) - set(WORKER_KEYS))
        if unknown:
            raise SettingsError(f"a worker has a key that is not one of {', '.join(WORKER_KEYS)}: {unknown[0]}")
        name = data.get("name")
        if not is_id(name):
            raise SettingsError(f"a worker's name matches {ID_RE.pattern}, not {name!r}")
        self.name = name
        self.kind = data.get("kind", "gate")
        if self.kind not in KINDS:
            raise SettingsError(f"{name}: kind is one of {', '.join(KINDS)}, not {self.kind!r}")
        self.enabled = data.get("enabled", True)
        if not isinstance(self.enabled, bool):
            raise SettingsError(f"{name}: enabled is true or false")
        self.note = data.get("note")
        if self.note is not None and not isinstance(self.note, str):
            raise SettingsError(f"{name}: note is text")
        root = data.get("root")
        if root is None and self.kind == "shell":
            raise SettingsError(f"{name}: a shell worker needs a root, the folder of its flat queue")
        self.root = location(root, f"{name}: root") if root is not None else Path.home() / "muse-pool" / name
        files = data.get("files")
        if files is not None and self.kind != "shell":
            raise SettingsError(f"{name}: only a shell worker has files")
        self.files = None
        if self.kind == "shell":
            self.files = location(files, f"{name}: files") if files is not None else Path.home() / "muse-pool" / name
        self.mailbox = self.sender = self.login = self.smtp = self.imap = None
        self.password_command = self.auth_server = self.folder = None
        given = [key for key in MAIL_KEYS if key in data]
        if self.kind != "mail" and given:
            raise SettingsError(f"{name}: only a mail worker has {given[0]}")
        if self.kind == "mail":
            self.check_mail(data)

    def check_mail(self, data):
        """The settings of a mail worker. None of their values is quoted back: a password command may hold a secret."""
        name = self.name
        missing = [key for key in MAIL_REQUIRED if data.get(key) is None]
        if missing:
            raise SettingsError(f"{name}: a mail worker needs {', '.join(missing)}")
        self.mailbox = address(data["mailbox"], f"{name}: mailbox")
        self.sender = address(data["sender"], f"{name}: sender")
        if self.mailbox.lower() == self.sender.lower():
            raise SettingsError(f"{name}: the mailbox (Muse's address) and the sender (your verified address) are two addresses")
        login = data.get("login", self.sender)
        if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
            raise SettingsError(f"{name}: login is one word of printable text, with no quote or backslash")
        self.login = login
        self.smtp = server(data["smtp"], f"{name}: smtp")
        self.imap = server(data["imap"], f"{name}: imap")
        self.password_command = command(data["password_command"], f"{name}: password_command")
        auth_server = data["auth_server"]
        if not isinstance(auth_server, str) or not (auth_server == NO_AUTH_CHECK or HOST_RE.fullmatch(auth_server)):
            raise SettingsError(f'{name}: auth_server is the name your mail provider writes in its Authentication-Results '
                                f'headers, such as mx.example.com, or "{NO_AUTH_CHECK}"')
        self.auth_server = auth_server
        folder = data.get("folder", "INBOX")
        if not isinstance(folder, str) or not FOLDER_RE.fullmatch(folder) or folder != folder.strip():
            raise SettingsError(f"{name}: folder is the name of an IMAP folder: printable ASCII, with no quote, "
                                "backslash, % or *")
        self.folder = folder

    def folders(self):
        """Every folder this worker owns, for the check that no two workers share one."""
        return [self.root] + ([self.files] if self.files else [])


def load_settings(path=None):
    """The workers, in the order of the file (the round robin's order)."""
    path = Path(path) if path else settings_path()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise SettingsError("there is no settings file: add a mail worker with `muse-task init <worker> --mailbox "
                            "<Muse Mail address> --sender <your Gmail address>` (SKILL.md says how)", missing=True) from None
    except (OSError, ValueError) as error:
        raise SettingsError(f"the settings file cannot be read: {error.__class__.__name__}") from None
    return workers_from(data)


def workers_from(data):
    if not isinstance(data, dict) or not isinstance(data.get("workers"), list) or not data["workers"]:
        raise SettingsError('the settings file holds no list of workers: {"workers": [...]}')
    workers = [Worker(item) for item in data["workers"]]
    names = [worker.name for worker in workers]
    if len(set(names)) != len(names):
        raise SettingsError("a worker is listed twice")
    claimed = []
    for worker in workers:
        for folder in worker.folders():
            for other_name, other in claimed:
                if folder == other or folder in other.parents or other in folder.parents:
                    raise SettingsError(f"{worker.name} and {other_name} have folders that are the same or inside one another")
            claimed.append((worker.name, folder))
    return workers


def find_worker(name):
    for worker in load_settings():
        if worker.name == name:
            return worker
    return None


def read_raw(path=None):
    """The settings file's data as it stands, or an empty pool when there is no file."""
    path = Path(path) if path else settings_path()
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"workers": []}
    except (OSError, ValueError) as error:
        raise SettingsError(f"the settings file cannot be read: {error.__class__.__name__}") from None
    if not isinstance(data, dict) or not isinstance(data.get("workers"), list):
        raise SettingsError('the settings file holds no list of workers: {"workers": [...]}')
    return data
