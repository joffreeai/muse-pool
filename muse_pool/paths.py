"""The path rules and the safe file operations that `muse-gate` and `muse-task` share.

One set of rules, so that a file the producer puts in a task can always be fetched by the worker, and a file the worker
puts back can always be fetched by the producer. Nothing here follows a symlink: a path is checked part by part with
`lstat`, and a file is opened with `O_NOFOLLOW`.

Python 3.9 standard library only.
"""
import errno
import hashlib
import os
import re
import secrets
import stat

from . import config

MAX_RELPATH = 255          # bytes, of the whole path
MAX_DEPTH = 8              # levels, the file's name included
CHUNK = 1 << 20


class Refused(Exception):
    """The request breaks a rule, or names nothing there is. The reason goes to whoever asked."""


def check_id(text):
    """The task id, when it is one."""
    if not config.is_id(text):
        raise Refused(f"not a task id (a-z, 0-9 and -, 3 to 64 characters, starting with a letter or digit): {clean(text)!r}")
    return text


def clean(text, limit=80):
    """Text for a message or a log: one line, without control characters, not too long."""
    text = "".join("?" if (ord(char) < 32 or ord(char) == 127) else char for char in str(text))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def split_relpath(text):
    """The parts of a path inside a task's in/ or out/ folder. It is relative, and nothing in it can climb out."""
    if not isinstance(text, str) or not text:
        raise Refused("an empty path")
    if "\x00" in text:
        raise Refused("a NUL in the path")
    try:
        encoded = text.encode("utf-8")
    except UnicodeEncodeError:
        raise Refused("the path is not UTF-8 text") from None
    if text.startswith("/"):
        raise Refused("the path must be relative to the task's folder")
    if len(encoded) > MAX_RELPATH:
        raise Refused(f"a path is at most {MAX_RELPATH} bytes")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise Refused("a control character in the path")
    parts = text.split("/")
    if len(parts) > MAX_DEPTH:
        raise Refused(f"a path is at most {MAX_DEPTH} levels deep")
    for part in parts:
        if part in ("", ".", ".."):
            raise Refused("a path has no empty part, no . and no ..")
    return parts


def lstat_of(path, what):
    """The status of a path itself. A symlink is refused, wherever it points."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise Refused(f"no such {what}") from None
    if stat.S_ISLNK(info.st_mode):
        raise Refused(f"a symlink where {what} was expected")
    return info


def real_folder(path, what):
    """A folder that is there, is a folder and is no symlink."""
    if not stat.S_ISDIR(lstat_of(path, what).st_mode):
        raise Refused(f"not a folder: {what}")
    return path


def walk_to_file(base, parts, what="input file"):
    """base/parts for reading: every folder on the way is there and is no symlink, and the last part is a regular file."""
    real_folder(base, what + "'s folder")
    current = base
    for part in parts[:-1]:
        current = current / part
        real_folder(current, what + "'s folder")
    current = current / parts[-1]
    if not stat.S_ISREG(lstat_of(current, what).st_mode):
        raise Refused(f"not a regular file: {what}")
    return current


def open_regular(path, what="file"):
    """A file opened for reading as a Python file object. A symlink at the last step, or anything that is not a regular
    file, is refused."""
    try:
        # O_NONBLOCK: opening a named pipe for reading would otherwise wait for a writer that never comes.
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.EMLINK):          # O_NOFOLLOW met a symlink
            raise Refused(f"a symlink where {what} was expected") from None
        raise
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise Refused(f"not a regular file: {what}")
    return os.fdopen(handle, "rb")


def read_text(path, limit):
    """At most `limit` bytes of a regular file as text, or None when it is not there, not a regular file, or too long."""
    try:
        with open_regular(path, "file") as stream:
            data = stream.read(limit + 1)
    except (Refused, OSError):
        return None
    return None if len(data) > limit else data.decode("utf-8", "replace")


def read_front_matter(path, limit=8192):
    """{key: value} from the `key: value` lines between the first two `---` lines of a file. {} when there are none."""
    try:
        with open_regular(path, "file") as stream:
            text = stream.read(limit).decode("utf-8", "replace")
    except (Refused, OSError):
        return {}
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    found = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return found
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):[ \t]*(.*)", line)
        if match:
            found[match.group(1)] = match.group(2).strip().strip("\"'")
    return {}


def files_under(folder, what="the task's files"):
    """[(relative path, path, size)]: the regular files under a folder, in name order.

    A symlink anywhere in it, a file that is neither a folder nor a regular file, or a name the path rules refuse, is
    refused. A folder that is not there holds no files.
    """
    found = []
    if not os.path.lexists(folder):
        return found
    real_folder(folder, what)

    def visit(current, prefix):
        for entry in sorted(os.listdir(current)):
            path = os.path.join(current, entry)
            relative = prefix + entry
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                raise Refused(f"a symlink is among {what}")
            if stat.S_ISDIR(info.st_mode):
                visit(path, relative + "/")
            elif stat.S_ISREG(info.st_mode):
                split_relpath(relative)
                found.append((relative, path, info.st_size))
            else:
                raise Refused(f"something that is neither a folder nor a regular file is among {what}")

    visit(str(folder), "")
    return sorted(found)


def sha256_of(path):
    """The SHA-256 of a regular file, read without following a symlink."""
    digest = hashlib.sha256()
    with open_regular(path) as stream:
        while True:
            chunk = stream.read(CHUNK)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)


def temp_name(folder, label):
    """A name for a temporary file in `folder`, which no other call could be using."""
    return os.path.join(str(folder), f".{label}.{os.getpid()}.{secrets.token_hex(4)}.tmp")


def atomic_write(path, data, mode=0o600):
    """Write a file whole: into a temporary file beside it, then a rename. `path` is never a partial file.

    A symlink or a folder at `path` is refused.
    """
    path = str(path)
    if os.path.lexists(path) and not stat.S_ISREG(os.lstat(path).st_mode):
        raise Refused(f"not a regular file: {os.path.basename(path)}")
    temp = temp_name(os.path.dirname(path), os.path.basename(path)[:40])
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def make_private_folders(path):
    """Make a folder and any parents it lacks, each with mode 0700. A folder that is there is left as it is."""
    missing = []
    current = str(path)
    while current and not os.path.lexists(current):
        missing.append(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    for folder in reversed(missing):
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:                 # another call made it a moment ago
            if not os.path.isdir(folder):
                raise


# The queue's layout, which both programs read the same way.

def last_touch(task):
    """When a claimed task was last touched: the time of its task.md, or of its folder when it has none."""
    task_file = os.path.join(str(task), "task.md")
    try:
        if stat.S_ISREG(os.lstat(task_file).st_mode):
            return os.lstat(task_file).st_mtime
    except FileNotFoundError:
        pass
    return os.lstat(task).st_mtime


def mark_touched(task):
    task_file = os.path.join(str(task), "task.md")
    try:
        if stat.S_ISREG(os.lstat(task_file).st_mode):
            os.utime(task_file, None)
            return
    except FileNotFoundError:
        pass
    os.utime(task, None)


def task_folders(folder):
    """[id]: the task folders in a queue folder. Anything else there is left alone."""
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        if config.is_id(name):
            try:
                if stat.S_ISDIR(os.lstat(os.path.join(str(folder), name)).st_mode):
                    found.append(name)
            except FileNotFoundError:
                continue
    return sorted(found)
