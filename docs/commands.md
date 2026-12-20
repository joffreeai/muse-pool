# Commands

`muse-task --help` lists them.

| Command | Does |
|---|---|
| `workers [--json]` | One row for each worker: its heartbeat (`not used` for a mail worker), allowance, waiting and claimed tasks, and whether it can take a task |
| `submit --instructions FILE [--in PATH ...] [--deadline 2h] [--worker NAME\|auto] [--title TEXT] [--id ID] [--created-by TEXT]` | Builds the task and gives it to a worker. `FILE` is `-` for stdin. `--in` copies files and folders in, under their own names (a symlink is refused). The deadline is `90m`, `2h`, `1d2h` or a future UTC time. `--created-by TEXT` says who made the task, as the worker is told. A mail worker gets the task by email. Prints `<id> <worker>` |
| `status <id> [--json]` | `waiting`, `claimed` (with its age, and whether a cancel is asked), or how the task ended; `allowance=` when it kept the result's allowance block, and a `note=` line for each thing you should know. For a mail task, it reads the mailbox once, until the reply has been read |
| `wait <id> [--timeout SECONDS]` | Looks every 30 seconds for a mail task, and every 2 seconds for a queue task. Without `--timeout`, gives up a minute after the deadline |
| `fetch <id> --to DIR` | Copies `result.md`, and the files the worker made into `DIR/out/`, from an ended task into `DIR`, which is new or empty. It refuses any other folder. It refuses a task that has not ended, and the refusal holds what `status` would note, such as a mailbox it could not read |
| `cancel <id>` | For a mail task, emails `status: cancel` in the task's thread, and the task is `cancelled` at once. For a queue task, takes a waiting task back; for a claimed one, leaves a marker that the worker sees at its next `touch` |
| `init <worker> [--kind gate\|shell\|mail] [--root PATH] [--files PATH]` | Adds the worker to the settings, makes its folder (a mail worker's folder for task records, or a queue worker's queue folders), and, with a public key on stdin, prints a gate worker's `authorized_keys` line. When `--mailbox ADDRESS` or `--sender ADDRESS` is given, `--kind` defaults to `mail` (otherwise `gate`). For a mail worker whose login (`--login`, else `--sender`) is a Gmail address, `--smtp HOST:PORT` defaults to `smtp.gmail.com:465`, `--imap HOST:PORT` to `imap.gmail.com:993` and `--auth-server NAME` to `mx.google.com`; any other login must give all three. On macOS, `--password-command COMMAND` defaults to `/usr/bin/security find-generic-password -s muse-pool -a <login> -w` (off macOS, `--password-command` is required). It also takes `--login NAME` and `--folder NAME`. `init` tries no login and prints the next steps after adding a mail worker |

## Exit codes

Exit codes: `0` done (for `wait`: the task ended `done`), `1` refused (the reason is on stderr), `2` usage, `3` blocked, `4` failed, expired or invalid, `5` cancelled, `75` no worker can take a task now, `124` `wait` ran out of time, `130` Ctrl-C.

A mail task's record stays when it is cancelled, as `cancelled`. A queue worker's task cancelled while it waits is removed, so `status` then says there is no such task.
