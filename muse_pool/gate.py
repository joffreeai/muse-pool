"""muse-gate: the only program a gate worker's SSH key can run.

The owner adds a gate worker's key to `~/.ssh/authorized_keys` as one line, which `muse-task init` prints:

    restrict,command="<path of bin/muse-gate> muse-2" ssh-ed25519 AAAA... muse-2-2026-01-15

So sshd starts the gate with the worker's name and nothing else: no shell, no pty, no port forwarding. The gate reads
the command the worker sent from $SSH_ORIGINAL_COMMAND, splits it the way a shell splits words (but runs no shell, and
expands nothing), and runs one verb, or refuses. Every verb stays inside the worker's own folder and sees only tasks:

    poll [seconds]        write the heartbeat; name the claimed tasks; wait up to 55 s for a task and name the waiting ones
    claim <id>            move inbox/<id> to claimed/<id>; print task.md, then the inputs' manifest (again, if claimed)
    get <id> <path>       stream an input file, in/<path>
    put <id> <path>       read stdin into out/<path>: 1 GiB a file, 2 GiB and 1000 files a task
    touch <id>            mark the task as still being worked on; say whether it was cancelled
    finish <id> <status>  read the result from stdin; move the task to done/ or failed/
    status                read the worker's allowance report from stdin into status.json

Exit 0: done. Exit 2, `refused: <reason>` on stderr: the request breaks a rule, or names nothing there is. Exit 1,
`error: <reason>`: something failed on this computer. Each call adds one line to ~/.local/state/muse-gate/<worker>.log:
the time, the verb, the id, the path, the bytes and the exit code. Never a file's contents.

A refusal never names a folder of this computer, so that a stolen key learns nothing about it from the messages.

Python 3.9 standard library only. Tests: tests/test_gate.py.
"""
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
import sys
import time

from . import config, paths
from .paths import Refused, CHUNK, check_id, clean, last_touch, mark_touched, real_folder, split_relpath, task_folders

REFUSED = 2
ERROR = 1
MAX_FILE = 1 << 30                 # a file a worker puts: 1 GiB
MAX_TASK = 2 << 30                 # all the files of one task's out/: 2 GiB
MAX_FILES = config.MAX_FILES       # the files of one task's out/: 1000
MAX_RESULT = config.MAX_TEXT       # the result: 1 MiB
MAX_STATUS = 4 << 10               # the allowance report: 4 KiB
MAX_COMMAND = 4096                 # bytes of $SSH_ORIGINAL_COMMAND
POLL_MAX = 55                      # seconds: a hook run is a minute, and its SSH connection takes about 4 s to open
LOG_MAX = 1 << 20                  # a log over 1 MiB becomes <worker>.log.1, and a new log starts
SECONDS_RE = re.compile(r"[0-9]{1,2}")
EMPTY_LOG = {"verb": "-", "id": "-", "relpath": "-", "bytes": "-", "note": ""}
# The allowance report: an object with these keys, and no other.
REPORT_KEYS = ("worker", "checked_at", "weekly_used_percent", "weekly_resets_at", "extra_used_percent", "ok", "error")
PERCENT_MAX = 1000
TEXT_MAX = 500


def check_report(report, worker_name):
    """The allowance report, when it has exactly the seven keys and each holds what it should. Else Refused."""
    if not isinstance(report, dict):
        raise Refused("the allowance report is a JSON object")
    if set(report) != set(REPORT_KEYS):
        raise Refused("the allowance report has exactly these keys: " + ", ".join(REPORT_KEYS))
    if report["worker"] != worker_name:
        raise Refused(f"the report is for worker {clean(report['worker'], 40)!r}, not {worker_name}")
    if config.parse_iso(report["checked_at"]) is None:
        raise Refused("checked_at is a UTC time such as 2026-01-15T05:11:02Z")
    if report["weekly_resets_at"] is not None and config.parse_iso(report["weekly_resets_at"]) is None:
        raise Refused("weekly_resets_at is a UTC time such as 2026-01-15T05:11:02Z, or null")
    for key in ("weekly_used_percent", "extra_used_percent"):
        value = report[key]
        if value is None:
            continue
        if not config.is_number(value) or not math.isfinite(value) or not 0 <= value <= PERCENT_MAX:
            raise Refused(f"{key} is a number from 0 to {PERCENT_MAX}, or null")
    if not isinstance(report["ok"], bool):
        raise Refused("ok is true or false")
    error = report["error"]
    if error is not None and (not isinstance(error, str) or len(error) > TEXT_MAX
                              or any(ord(char) < 32 or ord(char) == 127 for char in error)):
        raise Refused(f"error is one line of text, at most {TEXT_MAX} characters, or null")
    if report["ok"] and report["weekly_used_percent"] is None:
        raise Refused("a report with ok true gives weekly_used_percent")
    if not report["ok"] and not error:
        raise Refused("a report with ok false says why, in error")
    return report


class Gate:
    """One call: the worker it is for, the one folder it may touch, and the line it writes to the log."""

    def __init__(self, worker, stdin, stdout):
        self.worker = worker
        self.root = worker.root
        self.stdin = stdin
        self.stdout = stdout
        self.log = dict(EMPTY_LOG)

    # --- output

    def say(self, text):
        self.stdout.write(text.encode("utf-8", "replace") + b"\n")

    def flush(self):
        self.stdout.flush()

    # --- the queue's folders

    def queue_folder(self, name):
        """One of the queue's folders: it must be there, be a folder and be no symlink."""
        try:
            return real_folder(self.root / name, "queue folder")
        except Refused:
            raise Refused("the worker's queue is not set up: a folder is missing (the owner runs `muse-task init`)") from None

    def task_folder(self, queue, task_id, what):
        self.queue_folder(queue)
        return real_folder(self.root / queue / task_id, what)

    def claimed(self, task_id):
        return self.task_folder("claimed", task_id, "claimed task")

    def one_id(self, args, verb):
        if len(args) != 1:
            raise Refused(f"{verb} takes one task id")
        task_id = check_id(args[0])
        self.log["id"] = task_id
        return task_id

    def waiting(self):
        """The tasks in inbox/, oldest first: by the time their task.md was written, then by id."""
        folder = self.root / "inbox"
        found = []
        for task_id in task_folders(folder):
            try:
                moment = os.lstat(folder / task_id / "task.md").st_mtime
            except OSError:
                moment = 0.0
            found.append((moment, task_id))
        return [task_id for _, task_id in sorted(found)]

    def claimed_ages(self):
        """[(id, seconds since the task was last touched)]"""
        found = []
        now = time.time()
        for task_id in task_folders(self.root / "claimed"):
            try:
                age = max(0, int(now - last_touch(self.root / "claimed" / task_id)))
            except OSError:
                age = 0
            found.append((task_id, age))
        return found

    # --- the verbs

    def poll(self, args):
        if len(args) > 1:
            raise Refused("poll takes one number of seconds at most")
        seconds = 0
        if args:
            if not SECONDS_RE.fullmatch(args[0]) or int(args[0]) > POLL_MAX:
                raise Refused(f"poll waits 0 to {POLL_MAX} seconds")
            seconds = int(args[0])
        self.queue_folder("inbox")
        self.queue_folder("claimed")
        stopped = os.path.lexists(self.root / "STOP")
        state = "stopped" if stopped else "ok"
        paths.atomic_write(self.root / ".alive", f"{config.iso()} {state}\n".encode())
        self.say(f"state={state}")
        for task_id, age in self.claimed_ages():
            self.say(f"claimed={task_id} age={age}")
        self.flush()
        if stopped:
            return
        # Wait for a task, looking every second, and answer the moment one is there.
        ends = time.monotonic() + seconds
        while True:
            waiting = self.waiting()
            if waiting:
                for task_id in waiting:
                    self.say(f"task={task_id}")
                return
            left = ends - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(1.0, left))

    def claim(self, args):
        task_id = self.one_id(args, "claim")
        self.queue_folder("claimed")
        target = self.root / "claimed" / task_id
        again = os.path.lexists(target)
        if again:
            # A claim whose answer was lost, or a worker resuming its task: the task is already this worker's, and the
            # claim shows it again. It counts as a touch.
            real_folder(target, "claimed task")
        else:
            try:
                source = self.task_folder("inbox", task_id, "task in the inbox")
                os.rename(source, target)       # one rename moves the task: two claims can never both have it
            except (Refused, OSError) as error:
                if not os.path.lexists(target):
                    if isinstance(error, Refused):
                        raise
                    raise Refused("no such task in the inbox") from None
                again = True                    # a claim of the same task, at the same moment, got there first
        mark_touched(target)                    # the claim is the task's first touch
        self.say(f"claimed={task_id}" + (" again=yes" if again else ""))
        task_file = target / "task.md"
        try:
            with paths.open_regular(task_file, "task.md") as stream:
                data = stream.read(config.MAX_TEXT + 1)
            if len(data) > config.MAX_TEXT:
                raise Refused("task.md is over 1 MiB")
            inputs = paths.files_under(target / "in", "the task's input files")
            lines = []
            for relative, path, size in inputs:
                lines.append(f"{relative}\t{size}\t{paths.sha256_of(path)}")
        except Refused as error:
            self.flush()
            raise Refused(f"the task is claimed, but it cannot be read ({error}): finish it as invalid") from None
        except FileNotFoundError:
            self.flush()
            raise Refused("the task is claimed, but task.md is missing: finish it as invalid") from None
        if data and not data.endswith(b"\n"):
            data += b"\n"
        # task.md comes with a count of its lines, so that its end is exact whatever it holds; then the manifest.
        line_count = data.count(b"\n")
        self.say(f"task_lines={line_count}")
        self.stdout.write(data)
        self.say(f"files={len(lines)}")
        for line in lines:
            self.say(line)

    def get(self, args):
        if len(args) != 2:
            raise Refused("get takes a task id and a path")
        task_id = check_id(args[0])
        self.log["id"], self.log["relpath"] = task_id, args[1]      # logged even when refused: what a key tried
        parts = split_relpath(args[1])
        task = self.claimed(task_id)
        path = paths.walk_to_file(task / "in", parts)
        total = 0
        with paths.open_regular(path, "input file") as stream:
            while True:
                chunk = stream.read(CHUNK)
                if not chunk:
                    break
                self.stdout.write(chunk)
                total += len(chunk)
        self.flush()
        self.log["bytes"] = str(total)

    def put(self, args):
        if len(args) != 2:
            raise Refused("put takes a task id and a path")
        task_id = check_id(args[0])
        self.log["id"], self.log["relpath"] = task_id, args[1]
        parts = split_relpath(args[1])
        relpath = "/".join(parts)
        task = self.claimed(task_id)
        outputs = task / "out"
        # Everything that could stand in the way is checked before a byte is read.
        exists, existing_size = self.check_output_path(outputs, parts)
        files = paths.files_under(outputs, "the task's output files")
        if not exists and len(files) >= MAX_FILES:
            raise Refused(f"the task already has {MAX_FILES} output files")
        used = sum(size for _, _, size in files) - existing_size
        room = min(MAX_FILE, MAX_TASK - used)
        if room <= 0:
            raise Refused("the task's output files are already over 2 GiB")
        scratch = self.scratch_folder(task)
        temp = paths.temp_name(scratch, "put")
        digest, total = hashlib.sha256(), 0
        handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(handle, "wb") as stream:
                while True:
                    chunk = self.stdin.read(CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > room:
                        which = "1 GiB a file" if room == MAX_FILE else "2 GiB a task"
                        raise Refused(f"the file is over {room} bytes ({which})")
                    digest.update(chunk)
                    stream.write(chunk)
            folder = self.output_folder(outputs, parts[:-1])
            os.replace(temp, folder / parts[-1])      # the file arrives whole, or not at all
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        self.log["bytes"] = str(total)
        self.say(f"put={relpath} bytes={total} sha256={digest.hexdigest()}")

    def check_output_path(self, outputs, parts):
        """Refuse a path whose folders or file would be a symlink or the wrong kind.

        Returns whether the file a put would replace is there, and its size.
        """
        if not os.path.lexists(outputs):
            return False, 0
        real_folder(outputs, "output folder")
        current = outputs
        for number, part in enumerate(parts):
            current = current / part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                return False, 0
            if stat.S_ISLNK(info.st_mode):
                raise Refused(f"a symlink is in the way: {clean(part)}")
            if number == len(parts) - 1:
                if not stat.S_ISREG(info.st_mode):
                    raise Refused("a folder is where the output file would go")
                return True, info.st_size
            if not stat.S_ISDIR(info.st_mode):
                raise Refused(f"a file is where a folder would go: {clean(part)}")
        return False, 0

    def output_folder(self, outputs, parts):
        """The folder for an output file, made when it is not there. A symlink or a file in the way is refused."""
        current = outputs
        for part in [None] + list(parts):
            if part is not None:
                current = current / part
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                os.mkdir(current, 0o700)
                continue
            if stat.S_ISLNK(info.st_mode):
                raise Refused("a symlink is in the way of an output file")
            if not stat.S_ISDIR(info.st_mode):
                raise Refused("a file is where a folder would go")
        return current

    def scratch_folder(self, task):
        """The task's own folder for files being written, so that a killed `put` leaves nothing in out/."""
        scratch = task / ".tmp"
        if os.path.lexists(scratch):
            return real_folder(scratch, "scratch folder")
        os.mkdir(scratch, 0o700)
        return scratch

    def touch(self, args):
        task = self.claimed(self.one_id(args, "touch"))
        mark_touched(task)
        self.say(f"cancel={'yes' if os.path.lexists(task / 'cancel') else 'no'}")

    def finish(self, args):
        if len(args) != 2:
            raise Refused("finish takes a task id and a status")
        task_id = check_id(args[0])
        status = args[1]
        self.log["id"] = task_id
        if status not in config.STATUSES:
            raise Refused(f"the status is one of {', '.join(config.STATUSES)}, not {clean(status, 32)!r}")
        place = "done" if status in config.ENDED_IN_DONE else "failed"
        self.queue_folder(place)
        target = self.root / place / task_id
        if os.path.lexists(self.root / "claimed" / task_id):
            task = self.claimed(task_id)
        elif status in ("expired", "invalid") and os.path.lexists(self.root / "inbox" / task_id):
            task = self.task_folder("inbox", task_id, "task in the inbox")      # refused without being claimed
        elif self.ended_with(target, status):
            self.say(f"finished={task_id} status={status} already=yes")           # a retry after a lost answer
            return
        else:
            raise Refused("no such claimed task" if not os.path.lexists(self.root / "inbox" / task_id)
                          else "a task that is not claimed can only be finished as expired or invalid")
        if os.path.lexists(target):
            raise Refused(f"a task with this id is already in {place}/")
        data = self.read_stdin(MAX_RESULT, "result")
        paths.atomic_write(task / "result.md", data)
        paths.atomic_write(task / "status", (status + "\n").encode())
        for leftover in ("cancel", ".tmp"):
            path = task / leftover
            if os.path.lexists(path):
                if stat.S_ISDIR(os.lstat(path).st_mode):
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    os.unlink(path)
        os.rename(task, target)
        self.log["bytes"] = str(len(data))
        self.say(f"finished={task_id} status={status}")

    def ended_with(self, folder, status):
        try:
            with paths.open_regular(folder / "status", "status") as stream:
                return stream.read(64).decode("utf-8", "replace").strip() == status
        except (Refused, OSError):
            return False

    def status(self, args):
        if args:
            raise Refused("status takes no argument")
        data = self.read_stdin(MAX_STATUS, "allowance report")
        try:
            report = json.loads(data.decode("utf-8"), parse_constant=config.reject_constant)
        except (UnicodeDecodeError, ValueError):
            raise Refused("the allowance report is not JSON") from None
        check_report(report, self.worker.name)
        self.queue_folder("inbox")
        paths.atomic_write(self.root / "status.json", (json.dumps(report, indent=1, sort_keys=True) + "\n").encode())
        self.say("status=saved")

    def read_stdin(self, limit, what):
        """All of stdin, or Refused when it is over the limit."""
        chunks, total = [], 0
        while True:
            chunk = self.stdin.read(CHUNK)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > limit:
                raise Refused(f"the {what} is over {limit} bytes")
            chunks.append(chunk)


VERBS = {
    "poll": Gate.poll,
    "claim": Gate.claim,
    "get": Gate.get,
    "put": Gate.put,
    "touch": Gate.touch,
    "finish": Gate.finish,
    "status": Gate.status,
}


def split_command(raw):
    """The worker's command as words, split as a shell splits them. No shell ever runs them, and nothing is expanded."""
    if raw is None:
        raise Refused("no command was sent")
    if len(raw) > MAX_COMMAND:
        raise Refused(f"the command is over {MAX_COMMAND} bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the command is not UTF-8 text") from None
    if not text.strip():
        raise Refused("no command was sent")
    try:
        words = shlex.split(text, posix=True)
    except ValueError:
        raise Refused("the command does not split into words (an unclosed quote?)") from None
    if not words:
        raise Refused("no command was sent")
    return words


def field(value):
    """A value for a log line: plain when it is made of safe characters, else quoted."""
    text = clean(value, 200)
    return text if re.fullmatch(r"[A-Za-z0-9_./:@=+,-]+", text) else json.dumps(text, ensure_ascii=False)


def write_log(name, log, code):
    """One line per call. A log that cannot be written changes nothing: the verb's answer stands."""
    try:
        folder = config.gate_log_dir()
        paths.make_private_folders(folder)
        path = folder / f"{name if config.is_id(name) else 'unknown'}.log"
        try:
            if os.lstat(path).st_size >= LOG_MAX:
                os.replace(path, str(path) + ".1")
        except FileNotFoundError:
            pass
        line = (f"{config.iso()} verb={field(log['verb'])} id={field(log['id'])} relpath={field(log['relpath'])} "
                f"bytes={field(log['bytes'])} exit={code}")
        if log["note"]:
            line += " note=" + json.dumps(clean(log["note"], 160), ensure_ascii=False)
        handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        try:
            os.write(handle, (line + "\n").encode("utf-8", "replace"))
        finally:
            os.close(handle)
    except Exception:
        pass


def run(name, raw_command, stdin, stdout, stderr):
    """One call, with $SSH_ORIGINAL_COMMAND's bytes. Returns the gate's exit code."""
    log, code = dict(EMPTY_LOG), ERROR
    try:
        try:
            if not config.is_id(name):
                raise Refused("the gate is started with one worker's name")
            words = split_command(raw_command)
            verb, args = words[0], words[1:]
            log["verb"] = clean(verb, 20)
            if verb not in VERBS:
                raise Refused(f"unknown verb: {clean(verb, 20)}")
            try:
                worker = config.find_worker(name)
            except config.SettingsError as error:
                log["note"] = f"settings: {error}"
                raise Refused("the pool's settings cannot be used (the owner reads the gate's log)") from None
            if worker is None or worker.kind != "gate":
                raise Refused(f"{clean(name, 40)} is not a gate worker of this pool")
            gate = Gate(worker, stdin, stdout)
            gate.log = log
            VERBS[verb](gate, args)
            stdout.flush()
            code = 0
        except Refused as error:
            code = REFUSED
            log["note"] = log["note"] or str(error)
            stderr.write(f"refused: {error}\n")
        except BrokenPipeError:
            code = ERROR
            log["note"] = "the client went away"
        except OSError as error:
            code = ERROR
            log["note"] = f"{error.__class__.__name__}: {error.strerror or error}"
            stderr.write(f"error: {error.strerror or error.__class__.__name__}\n")
        except Exception as error:            # a bug: say so, and leave no traceback with paths for the worker
            code = ERROR
            log["note"] = f"internal error: {error.__class__.__name__}"
            stderr.write("error: internal error\n")
    finally:
        write_log(name, log, code)
    return code


def main(argv):
    stdin, stdout, stderr = sys.stdin.buffer, sys.stdout.buffer, sys.stderr
    if len(argv) != 1:
        stderr.write("refused: the gate is started with one worker's name\n")
        return REFUSED
    try:
        return run(argv[0], os.environb.get(b"SSH_ORIGINAL_COMMAND"), stdin, stdout, stderr)
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        return ERROR
