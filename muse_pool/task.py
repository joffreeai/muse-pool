"""muse-task: hand a self-contained task to a Muse worker, and get its result back.

    muse-task workers [--json]                         each worker: heartbeat, allowance, queue, and whether it can take a task
    muse-task submit --instructions FILE [--in PATH ...] [--deadline 2h] [--worker NAME|auto] [--title TEXT] [--id ID]
    muse-task status <id> [--json]                     waiting, claimed, or the status the task ended with
    muse-task wait <id> [--timeout SECONDS]            until it ends (0 done, 3 blocked, 4 failed, expired or invalid, 5 cancelled)
    muse-task fetch <id> --to DIR                      result.md and out/... of a task that has ended
    muse-task cancel <id>                              take a waiting task back, or ask a worker to stop
    muse-task init <worker> [--kind gate|shell|mail] ...
                                                       add a worker to the settings and make its folders; a public key on
                                                       stdin gives a gate worker's line for ~/.ssh/authorized_keys, and
                                                       --mailbox, --sender, --smtp, --imap, --auth-server and
                                                       --password-command give a mail worker's settings

`submit --worker auto` (the default) picks the next eligible worker in turn. `submit` prints `<id> <worker>`, and then
only `wait` and `fetch` are needed. A mail worker gets the task by email, and `status`, `wait` and `fetch` read its reply
from the mailbox. Exit codes: 0 done, 1 refused (the reason is on stderr), 2 usage, 3 blocked, 4 failed, 5 cancelled,
75 no worker can take a task now (try again later), 124 `wait` ran out of time.

Python 3.9 standard library only. Tests: tests/test_task.py.
"""
import argparse
import json
import math
import os
import select
import shlex
import stat
import sys

from . import config, keys, pool
from .paths import Refused, clean

EXIT = {"done": 0, "blocked": 3, "failed": 4, "expired": 4, "invalid": 4, "cancelled": 5}
REFUSED, USAGE, NO_WORKER, TIMEOUT = 1, 2, 75, 124
PROG = "muse-task"


def say(text=""):
    print(text)


def fail(text):
    print(f"{PROG}: {text}", file=sys.stderr)


def load_workers():
    try:
        return config.load_settings()
    except config.SettingsError as error:
        raise Refused(str(error)) from None


def read_instructions(path):
    """The instructions as text: a file, or `-` for stdin. At most 1 MiB, and UTF-8."""
    try:
        if path == "-":
            data = sys.stdin.buffer.read(config.MAX_TEXT + 1)
        else:
            with open(path, "rb") as stream:
                data = stream.read(config.MAX_TEXT + 1)
    except OSError as error:
        raise Refused(f"the instructions cannot be read: {error.strerror or error.__class__.__name__}") from None
    if len(data) > config.MAX_TEXT:
        raise Refused("the instructions are over 1 MiB")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused("the instructions are not UTF-8 text") from None


def read_piped(stream):
    """Text piped to the command, or None when nothing is: a terminal, /dev/null, an idle pipe, or an empty one."""
    limit = keys.MAX_KEY_INPUT
    try:
        mode = os.fstat(stream.fileno()).st_mode
    except (AttributeError, OSError, ValueError):               # not a real file: a test's stand-in
        data = stream.read(limit + 1)
    else:
        if stat.S_ISCHR(mode):
            return None
        if (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)) and not select.select([stream.fileno()], [], [], 1.0)[0]:
            return None
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise Refused("that is too much text for a public key")
    return data if data.strip() else None


# --- the commands

def cmd_workers(args):
    views = pool.decide([pool.inspect(worker) for worker in load_workers()])
    if args.json:
        say(json.dumps(views, indent=2))
        return 0
    rows = [("NAME", "KIND", "HEARTBEAT", "ALLOWANCE", "WAITING", "CLAIMED", "CAN TAKE A TASK")]
    for view in views:
        if view["kind"] == "mail":
            heartbeat = "not used"                  # a mail worker has no heartbeat: enabled is running
        elif view["heartbeat_age"] is None:
            heartbeat = "none"
        else:
            heartbeat = f"{pool.fmt_age(view['heartbeat_age'])} ago" + (", stopped" if view["state"] == "stopped" else "")
        allowance = "no report" if view["allowance"] == "none" else view["allowance_note"]
        if view["allowance"] == "good" and view["resets_at"]:
            allowance += f", resets {view['resets_at']}"
        if view["eligible"]:
            answer = "yes" if view["allowance"] == "good" else "yes (no allowance report)"
        else:
            answer = f"no: {view['reason']}"
        waiting, claimed = ("-" if view[key] is None else str(view[key]) for key in ("waiting", "claimed"))
        rows.append((view["name"], view["kind"], heartbeat, allowance, waiting, claimed, answer))
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    for row in rows:
        say("  ".join(cell.ljust(widths[column]) for column, cell in enumerate(row[:-1])) + "  " + row[-1])
    return 0


def cmd_submit(args):
    workers = load_workers()
    text = read_instructions(args.instructions)
    done = pool.submit(workers, text, inputs=args.inputs or [], deadline=args.deadline, worker_name=args.worker,
                       title=args.title, task_id=args.id, created_by=args.created_by, tell=fail)
    for note in done["notes"]:
        fail(note)
    say(f"{done['id']} {done['worker']}")
    return 0


def print_info(info):
    say(f"id={info['id']}")
    say(f"worker={info['worker']}")
    say(f"state={info['state']}")
    if info.get("age") is not None:
        say(f"age={info['age']}")
    if info.get("cancel_requested"):
        say("cancel_requested=yes")
    if info.get("deadline"):
        say(f"deadline={clean(info['deadline'], 40)}")
    if info.get("timed_out"):
        say("timed_out=yes")
    reading = info.get("allowance")
    if reading:
        say(f"allowance={pool.fmt_percent(reading['weekly_used_percent'])} of the weekly allowance used, "
            f"resets {reading['weekly_resets_at']}")
    print_notes(info)


def print_notes(info):
    for note in info.get("notes") or ():
        say(f"note={clean(note, 300)}")


def cmd_status(args):
    info = pool.task_info(load_workers(), args.id)
    if args.json:
        say(json.dumps(info, indent=2))
    else:
        print_info(info)
    return 0


def cmd_wait(args):
    if args.timeout is not None and not (math.isfinite(args.timeout) and args.timeout >= 0):
        raise Refused("the timeout is a number of seconds, 0 or more")
    info = pool.wait(load_workers(), args.id, timeout=args.timeout, on_note=fail)
    print_info(info)
    if info["timed_out"]:
        return TIMEOUT
    return EXIT[info["state"]]


def cmd_fetch(args):
    done = pool.fetch(load_workers(), args.id, args.to)
    say(f"id={done['id']}")
    say(f"worker={done['worker']}")
    say(f"state={done['state']}")
    say(f"to={done['to']}")
    say(f"result={'result.md' if done['result'] else 'none'}")
    say(f"files={done['files']} bytes={done['bytes']}")
    print_notes(done)
    return 0


def cmd_cancel(args):
    done = pool.cancel(load_workers(), args.id)
    say(f"id={done['id']}")
    say(f"worker={done['worker']}")
    say(f"was={done['was']}")
    say(f"result={done['result']}")
    print_notes(done)
    return 0


def password_command(text):
    """--password-command split into words the way a shell splits them. It is never run by a shell."""
    if text is None:
        return None
    try:
        words = shlex.split(text)
    except ValueError:
        raise Refused("--password-command cannot be split into words: check its quotes") from None
    if not words:
        raise Refused("--password-command is empty")
    return words


def cmd_init(args):
    key_text = read_piped(sys.stdin)
    mail_settings = {"mailbox": args.mailbox, "sender": args.sender, "login": args.login, "smtp": args.smtp,
                     "imap": args.imap, "password_command": password_command(args.password_command),
                     "auth_server": args.auth_server, "folder": args.folder}
    done = pool.init_worker(args.worker, kind=args.kind, root=args.root, files=args.files, key_text=key_text,
                            today=config.now_utc().strftime("%Y-%m-%d"), mail_settings=mail_settings)
    worker = done["worker"]
    fail(f"{worker.name} {'added to' if done['added'] else 'is listed in'} {done['settings']}")
    if worker.kind == "mail":
        fail(f"its folder for task records is ready: {worker.root}")
        fail("nothing logged in to the mail servers: the first task's email will show whether the settings work")
        if done["added"]:
            if done["used_keychain_default"]:
                login = shlex.quote(worker.login)
                fail(f"save the app password in your keychain (if you have not yet), in your own terminal: "
                     f"security add-generic-password -U -s {pool.KEYCHAIN_SERVICE} -a {login} -w")
                fail(f"check that it is there, without showing it: "
                     f"security find-generic-password -s {pool.KEYCHAIN_SERVICE} -a {login} > /dev/null && echo found")
            fail(f"send a test task: echo 'Reply with the word pong.' | "
                 f"{PROG} submit --instructions - --worker {worker.name} --title 'Setup test'")
            fail(f"then: {PROG} wait <id> --timeout 540 (again while it exits 124), and {PROG} fetch <id> --to <a new folder>")
        return 0
    fail(f"its queue folders are ready: {worker.root}")
    if done["line"]:
        fail(f"public key fingerprint {done['fingerprint']}: compare it with `ssh-keygen -lf` on the worker's side")
        fail("add this line to ~/.ssh/authorized_keys on this computer; muse-task never changes that file")
        say(done["line"])
    elif worker.kind == "gate":
        fail(f"to get the authorized_keys line, give the worker's public key on stdin: cat muse-key.pub | {PROG} init {worker.name}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog=PROG, description="Hand a self-contained task to a Muse worker and get its result back.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    one = commands.add_parser("workers", help="list the workers and which can take a task")
    one.add_argument("--json", action="store_true", help="print the data as JSON")
    one.set_defaults(run=cmd_workers)

    one = commands.add_parser("submit", help="hand a task to a worker; prints `<id> <worker>`")
    one.add_argument("--instructions", required=True, metavar="FILE", help="the task's text (`-` reads stdin)")
    one.add_argument("--in", dest="inputs", action="extend", nargs="+", metavar="PATH",
                     help="a file or folder to copy into the task (never moved; symlinks are refused)")
    one.add_argument("--deadline", default="2h", help="90m, 2h, 1d, or a UTC time: the task expires then (default 2h)")
    one.add_argument("--worker", default="auto", metavar="NAME|auto", help="a worker's name, or the next eligible one in turn")
    one.add_argument("--title", help="a short title")
    one.add_argument("--id", help="the task's id (default: made up)")
    one.add_argument("--created-by", default="muse-task", help="who made the task, as the worker is told")
    one.set_defaults(run=cmd_submit)

    one = commands.add_parser("status", help="how a task stands")
    one.add_argument("id")
    one.add_argument("--json", action="store_true")
    one.set_defaults(run=cmd_status)

    one = commands.add_parser("wait", help="wait for a task to end")
    one.add_argument("id")
    one.add_argument("--timeout", type=float, metavar="SECONDS", help="give up after this long (default: a minute past the task's deadline)")
    one.set_defaults(run=cmd_wait)

    one = commands.add_parser("fetch", help="copy a finished task's result and files into a new folder")
    one.add_argument("id")
    one.add_argument("--to", required=True, metavar="DIR")
    one.set_defaults(run=cmd_fetch)

    one = commands.add_parser("cancel", help="cancel a task")
    one.add_argument("id")
    one.set_defaults(run=cmd_cancel)

    one = commands.add_parser("init", help="add a worker, make its folders, and print a gate worker's authorized_keys line")
    one.add_argument("worker", help="the worker's name, such as muse-2")
    one.add_argument("--kind", choices=config.KINDS, help="gate (default), shell or mail (default with --mailbox or --sender)")
    one.add_argument("--root", metavar="PATH",
                     help="the worker's queue folder, or a mail worker's folder for task records (default ~/muse-pool/<worker>)")
    one.add_argument("--files", metavar="PATH", help="a shell worker's folder for input and output files")
    one.add_argument("--mailbox", metavar="ADDRESS", help="a mail worker's Muse Mail address, that gets the tasks")
    one.add_argument("--sender", metavar="ADDRESS", help="the address you verified in Muse Mail settings, that sends them")
    one.add_argument("--login", metavar="NAME", help="the login of the sender's mailbox (default: the sender)")
    one.add_argument("--smtp", metavar="HOST:PORT",
                     help="the server that sends (default for a Gmail login smtp.gmail.com:465): port 465 is TLS, another port "
                          "must offer STARTTLS")
    one.add_argument("--imap", metavar="HOST:PORT",
                     help="the server of the sender's mailbox, read over TLS (default for a Gmail login imap.gmail.com:993)")
    one.add_argument("--auth-server", metavar="NAME",
                     help="the authserv-id your provider writes in Authentication-Results headers (default for a Gmail "
                          "login mx.google.com), or none")
    one.add_argument("--password-command", metavar="COMMAND",
                     help="a command that prints the mailbox password (default on macOS: keychain item muse-pool), "
                          "split like a shell would split it, and never run by one")
    one.add_argument("--folder", metavar="NAME", help="the IMAP folder that replies come to (default INBOX)")
    one.set_defaults(run=cmd_init)
    return parser


def main(argv):
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else USAGE
    try:
        return args.run(args)
    except pool.NoWorker as error:
        fail(str(error))
        return NO_WORKER
    except Refused as error:
        fail(str(error))
        return REFUSED
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return REFUSED
    except OSError as error:
        fail(f"{error.strerror or error.__class__.__name__}")
        return REFUSED
