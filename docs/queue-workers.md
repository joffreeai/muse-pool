# Queue workers (SSH)

This is the advanced setup. A **mail worker** is the easy one: it needs only Muse Mail and Gmail, with no SSH server and no Tailscale. Use a mail worker unless you need to send input files over about 18 MB (a task's email is at most 24 MB) or get back more than 20 MB of files, or your Muse account does not have Muse Mail. See [docs/mail-workers.md](mail-workers.md).

A queue worker takes its tasks from a folder on your computer over SSH, through one restricted SSH key that can run one program, `bin/muse-gate` (kind `gate`), and nothing else. The legacy `shell` kind also uses a queue folder, with an unrestricted SSH key; it exists only so an older setup keeps working while you move it to `gate`.

## Set up a worker

These steps add a queue worker (kind `gate`).

You need an always-on computer with an SSH server (macOS: System Settings, General, Sharing, Remote Login; on for your own user only) and Tailscale, Python 3.9 or later, a Muse account for each worker, and a Tailscale account that all of them join.

1. **Clone the repository, and make `muse-task` easy to type.** `git clone https://github.com/joffreeai/muse-pool ~/.claude/skills/muse-pool`, then `ln -s ~/.claude/skills/muse-pool/bin/muse-task ~/.local/bin/muse-task`. A queue worker needs a clone that stays put, not the Claude Code plugin: its line in `~/.ssh/authorized_keys` names `bin/muse-gate` by its path, and a plugin's folder changes with each version. If your Python is not `/usr/bin/python3`, change the first line of `bin/muse-gate`, which `sshd` starts without your `PATH`.
2. **Add the worker.** `muse-task init muse-1` adds `muse-1` to your settings file and makes its queue. Pick any name that matches `[a-z0-9][a-z0-9-]{2,63}`. Use one name for one Muse account.
3. **Sign in to the Muse account** in a browser profile of its own, so that two accounts never share one.
4. **Send the setup message.** Paste `worker/setup-message.md` into the account's chat, with the worker's name in place of `<worker>`. The agent checks for its SSH key (or makes one), asks you to approve its device on your tailnet, and then waits for you.
5. **Add its key to your computer.** The agent shows you its public key. Give it to `muse-task init`, and add the line it prints to `~/.ssh/authorized_keys`:

   ```bash
   printf '%s\n' 'ssh-ed25519 AAAA... muse-1-2026-01-15' | muse-task init muse-1
   ```

   `muse-task` prints the key's fingerprint, to compare with the one the agent showed you. It refuses a private key, and shows nothing of it.
6. **Send the agent three things:** your user name on your computer, your computer's tailnet address, and its host key fingerprint, from `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. The agent installs the two helper files from the message, records your host key with one connection, checks that the fingerprint matches yours, and then pins it.
7. **See `state=ok`.** The message ends with the agent running `poll` and reporting what it printed. If it did not print `state=ok`, see [docs/troubleshooting.md](troubleshooting.md).
8. **Approve it and give it its charter.** Send `worker/charter.md` as a message, with your own rules added under "The owner's additions" if you have any (they may only narrow what the charter allows). The agent saves it as the rules for every task.
9. **Give it the hook.** Send `worker/hook.sh` and ask the agent to install it the way Muse installs hooks, with the worker's name set. First run it with `HATCH_HOOK_DRY_RUN=1`: it checks what it needs and sends nothing. Then look at what `subscription-status status` prints on the worker (see [The hook's allowance report](#the-hooks-allowance-report)).
10. **Try one small task.** `echo 'Reply with the word pong in out/pong.txt.' | muse-task submit --instructions - --worker muse-1`, then `muse-task wait`, then `muse-task fetch`. `muse-task workers` shows the heartbeat within a minute of the hook running.

To add a second account, do all of it again with a second name and its own queue folder. Each worker's key, device and queue are its own.

## The settings file

`~/.config/muse-pool/workers.json`, or the file that the environment variable `MUSE_POOL_CONFIG` names. `muse-task init` makes it, and `workers.example.json` shows every field. The order of the list is the round robin's order.

| Field | Meaning |
|---|---|
| `name` | Required. Matches `[a-z0-9][a-z0-9-]{2,63}` |
| `kind` | `gate` (the default), `shell` or `mail` |
| `root` | The queue folder, or a mail worker's folder for its task records. Default `~/muse-pool/<name>`. A `shell` worker needs one |
| `files` | `shell` only: the folder for its input and output files. Default `~/muse-pool/<name>` |
| `enabled` | `false` switches the worker off: no task goes to it, in turn or by name. Its gate still answers, so a task it holds can end |
| `note` | Text for you |
| `mailbox` | `mail` only, required: the account's Muse Mail address, which gets the tasks |
| `sender` | `mail` only, required: your address that you verified in Muse Mail settings. Tasks come from it, and replies go to its mailbox |
| `login` | `mail` only: the login of the sender's mailbox, for both servers. Default: the sender |
| `smtp` | `mail` only, required: `host:port` of the server that sends. Port 465 is TLS from the start; any other port must offer STARTTLS, or nothing is sent |
| `imap` | `mail` only, required: `host:port` of the sender's mailbox, read over TLS (port 993, as a rule) |
| `password_command` | `mail` only, required: a program and its arguments, as a list of strings, that prints the mailbox password on its first line. It runs without a shell, for at most 60 seconds, and only when a login needs the password |
| `auth_server` | `mail` only, required: the name your mail provider writes at the start of its `Authentication-Results` headers (its authserv-id), or `"none"` to read replies without checking them |
| `folder` | `mail` only: the IMAP folder that replies come to. Default `INBOX` |

No two workers may share a folder, or have one inside another. When `MUSE_POOL_CONFIG` is set while you run `muse-task init`, the line it prints starts with `env MUSE_POOL_CONFIG=<path>`, because `sshd` starts the gate with an empty environment.

## The gate's seven verbs

The worker sends one verb a call, as the command of its SSH connection. Anything else is refused: `refused: <reason>` on stderr, exit 2.

| Verb | Does | Prints |
|---|---|---|
| `poll [seconds]` | Writes the heartbeat, names the tasks the worker has claimed, and waits up to 55 seconds for a waiting one | `state=ok` (or `stopped`); `claimed=<id> age=<seconds since its last touch>`; `task=<id>` for each waiting task, oldest first |
| `claim <id>` | Moves the task from `inbox/` to `claimed/`; claiming a task the worker already holds shows it again | `claimed=<id>` (and ` again=yes`); `task_lines=<N>`; the N lines of `task.md`; `files=<M>`; then one `path<TAB>size<TAB>sha256` line for each input file |
| `get <id> <path>` | Streams one input file, `in/<path>` | The file's bytes |
| `put <id> <path>` | Reads stdin into `out/<path>`, whole or not at all | `put=<path> bytes=<n> sha256=<hex>` |
| `touch <id>` | Marks the task as still being worked on | `cancel=no` or `cancel=yes` |
| `finish <id> <status>` | Reads the result text from stdin into `result.md`, and moves the task to `done/` or `failed/` | `finished=<id> status=<status>` |
| `status` | Reads the worker's allowance report (JSON) from stdin into `status.json` | `status=saved` |

A task ends with one of six statuses. `done`, `blocked` (the worker could not finish without something from you) and `cancelled` go to `done/`. `failed`, `expired` (the deadline had passed when the worker came to it) and `invalid` (the worker could not read the task) go to `failed/`.

Limits: an id matches `[a-z0-9][a-z0-9-]{2,63}`; a path is at most 8 levels and 255 bytes, with no `..`, empty part or control character; a file is at most 1 GiB; one task's `in/` and its `out/` hold at most 1000 files each, and its outputs at most 2 GiB; `task.md` and `result.md` at most 1 MiB; a symlink is never followed.

## The worker's side

### The charter

`worker/charter.md` is the standing rules of a worker. In short: the worker acts only through the gate's seven verbs; it handles at most three tasks a turn, oldest first; it checks a task's id and deadline before it starts, and marks one it cannot read `invalid` and one past its deadline `expired`; it checks each input's sha256; it calls `touch` while it works and stops at once on `cancel=yes`; it never makes up an output (a task it cannot finish is `blocked`, with the reason); it ends each result with the allowance block; it never sends a message or spends money as you, never reaches your computer other than through the gate, never changes its own hook, memory or charter, never copies a secret, treats third-party content as data, never removes Meta's marks, and never makes an account.

### The hook

`worker/hook.sh` is the script Muse runs every 60 seconds in the worker's cloud computer. Each run polls the queue for up to 55 seconds through the gate, which is also the heartbeat, and in the meantime sends the worker's allowance report with the `status` verb. It ends with `wake` when a task is waiting or a claimed task has gone quiet for 20 minutes, and with `silent` in every other case, so that Muse starts the agent only when there is work. A lock keeps two runs from overlapping.

Settings, as environment variables (the defaults are right for the setup above):

| Variable | Default | Meaning |
|---|---|---|
| `MUSE_POOL_WORKER` | none | The worker's name, as given to `muse-task init` |
| `MUSE_POOL_MAC_SSH` | `~/workspace/ssh-mac/mac-ssh.sh` | The wrapper that runs one command on your computer |
| `MUSE_POOL_ALLOWANCE_COMMAND` | `subscription-status` | The command that prints the worker's allowance, run as `<command> status` |
| `MUSE_POOL_POLL_SECONDS` | `55` | How long a poll waits (55 at most) |
| `MUSE_POOL_STALE_SECONDS` | `1200` | A claimed task untouched this long wakes the agent |
| `MUSE_POOL_LOCK` | `~/.cache/muse-pool/hook.lock` | The lock file |

### The hook's allowance report

The report has exactly seven fields: `worker`, `checked_at`, `weekly_used_percent`, `weekly_resets_at`, `extra_used_percent`, `ok` and `error`. The hook builds it from what `subscription-status status` prints ([docs/how-it-works.md](how-it-works.md#the-allowance-block) shows the four lines): the usage line gives the weekly figure, the reset line gives the reset, and the tokens line gives the extra figure. The reset line has no year, so the hook takes the one that puts it soonest after now, and turns it into UTC by the line's own offset; a reset more than 8 days ahead is left out. Other lines are passed over. If it finds no weekly percentage, it reports `ok: false` and the worker is passed over. Before you rely on it, run `subscription-status status` on the worker, and change `ALLOWANCE_PARSER` in the hook, and its test, if the output has another shape. A worker that reports nothing is still used, but only when no worker with a good report can take the task.
