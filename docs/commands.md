# Commands

`muse-task --help` lists all commands and options.

| Command | Does |
|---|---|
| `workers [--json]` | One row per worker: kind, heartbeat (`not used` for a mail worker), allowance, waiting and claimed counts, and whether it can take a task |
| `submit --instructions FILE [--in PATH ...] [--deadline 2h] [--worker NAME\|auto] [--title TEXT] [--id ID] [--created-by TEXT]` | Stages the task and hands it to a worker. `FILE` is `-` for stdin. `--in` copies files and folders in under their own names (symlinks are refused). The deadline is `90m`, `2h`, `1d2h`, or a future UTC time. `--created-by TEXT` records who created the task. Prints `<id> <worker>` |
| `status <id> [--json]` | Prints `id=`, `worker=`, `state=` (`waiting`, `claimed`, or an ending status), `runs=` (once at least one run has started), `age=` and `cancel_requested=yes` (while claimed), `deadline=`, `allowance=` (for a mail reply with an allowance block), and `note=` lines (such as a quiet hook, unanswered wakes, or an unreadable mailbox). Settles expired queue tasks automatically; reads a mail worker's mailbox once until the reply arrives |
| `wait <id> [--timeout SECONDS]` | Polls every 2 seconds for a queue task (every 30 seconds for a mail task). Settles expired queue tasks automatically so it returns on its own when a task's time is over. Without `--timeout`, waits past the deadline plus one last run window (for queue tasks) and 60 seconds of grace |
| `fetch <id> --to DIR` | Copies `result.md` and `out/` from an ended task into `DIR`, which must be new or empty. Refuses unfinished tasks and includes any `status` notes in the error |
| `cancel <id>` | For a queue task: removes a waiting task, ends a claimed task at once when no agent is working on it, or writes a `cancel` marker that the agent sees on its next `put` or `touch`. For a mail task: emails `status: cancel` in the task's thread and marks it `cancelled` at once |
| `init <worker> [--kind gate\|mail] [--root PATH]` | Adds a worker to `~/.config/muse-pool/workers.json`, creates its folders, and with a public key on stdin prints a gate worker's `authorized_keys` line. Giving `--mailbox ADDRESS` or `--sender ADDRESS` defaults `--kind` to `mail` (otherwise `gate`). For a Gmail login (`--login`, else `--sender`), `--smtp HOST:PORT` defaults to `smtp.gmail.com:465`, `--imap HOST:PORT` to `imap.gmail.com:993`, and `--auth-server NAME` to `mx.google.com`; non-Gmail logins must pass all three. On macOS, `--password-command COMMAND` defaults to `/usr/bin/security find-generic-password -s muse-pool -a <login> -w` (required off macOS). Mail workers also accept `--login NAME` and `--folder NAME`. `init` makes no network connection |

## Exit codes

Exit codes: `0` done (for `wait`: the task ended `done`), `1` refused (reason on stderr), `2` usage, `3` blocked, `4` failed, expired or invalid, `5` cancelled, `75` no worker can take a task, `124` `wait` timed out, `130` Ctrl-C.

A waiting queue task removed by `cancel` disappears from the queue, so a later `status` exits 1. A claimed queue task or a mail task ended by `cancel` stays in `done/` (or the mail record) with state `cancelled`.
