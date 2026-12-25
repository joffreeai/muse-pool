# Queue workers (SSH)

A **queue worker** (kind `gate`) is the main way to use `muse-pool`. It takes tasks from a queue folder on your computer over SSH, through one restricted SSH key that can run one program, `bin/muse-gate`, and nothing else.

If you cannot let Muse reach your computer over SSH, use a mail worker instead (see [docs/mail-workers.md](mail-workers.md)).

## Set up a worker

You need a computer that stays on with an SSH server (on macOS: System Settings, General, Sharing, Remote Login; turned on for your user only), Tailscale connected to a tailnet with incoming connections allowed, Python 3.9 or newer, a Muse account for each worker, and a Tailscale account that each worker joins.

1. **Clone the repository to a fixed path.**
   ```bash
   git clone https://github.com/joffreeai/muse-pool ~/.claude/skills/muse-pool
   ln -s ~/.claude/skills/muse-pool/bin/muse-task ~/.local/bin/muse-task
   ```
   A queue worker needs a clone whose path stays put, not the Claude Code plugin: its line in `~/.ssh/authorized_keys` names `bin/muse-gate` by its path, and a plugin's folder changes on updates. If your Python is not `/usr/bin/python3`, update the first line of `bin/muse-gate`, which `sshd` starts without your `PATH`.
2. **Add the worker.** Run `muse-task init muse-1` to add `muse-1` to `~/.config/muse-pool/workers.json` and create its queue folders (`~/muse-pool/muse-1/` by default). Pick any name matching `[a-z0-9][a-z0-9-]{2,63}`, one per Muse account.
3. **Sign in to the Muse account** in a browser profile of its own, so two accounts never share a profile.
4. **Send the first message.** Paste `worker/setup-message.md` into the account's chat, with the worker's name in place of `<worker>`. Muse checks for its SSH key (or creates one), sends a Tailscale device approval link, and waits for you. Approve its device on your tailnet.
5. **Add its restricted key to your computer.** Pipe the public key Muse printed into `muse-task init`:
   ```bash
   printf '%s\n' 'ssh-ed25519 AAAA... muse-1-2026-01-15' | muse-task init muse-1
   ```
   Compare the fingerprint `muse-task` prints with the one Muse showed. Add the `restrict,command=...` line to `~/.ssh/authorized_keys`. `muse-task` refuses private keys and never edits `~/.ssh`.
6. **Send Muse your host details.** Give Muse three values: your user name on your computer, its tailnet address, and its SSH host key fingerprint from `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. Muse installs `~/workspace/ssh-mac/proxy_connect.py`, `~/workspace/ssh-mac/mac-ssh.sh`, and `~/workspace/muse-pool/gate`, pins your host key after checking the fingerprint, and runs `~/workspace/muse-pool/gate watch < /dev/null` once.
7. **Check the test answer.** Muse reports the line `gate watch` printed after up to 50 seconds: `silent: ` and a reason, such as `silent: no task is waiting`. If it failed, see [docs/troubleshooting.md](troubleshooting.md).
8. **Send the second message (hook and charter).** Ask Muse to create one hook with these exact settings:
   - **Name:** `muse-pool`
   - **Schedule:** every 60 seconds
   - **Script timeout:** 180 seconds
   - **Script:** the full contents of `worker/hook.sh`
   - **Prompt for the agent it wakes:** the full contents of `worker/charter.md`
9. **Run a small test task.** Wait up to a minute for `muse-task workers` to show a fresh heartbeat, then run:
   ```bash
   echo 'Write the word pong in out/pong.txt.' | muse-task submit --instructions - --worker muse-1 --title 'Setup test'
   muse-task wait <id>
   muse-task fetch <id> --to <a new folder>
   ```

To add a second Muse account, repeat these steps with a second name. Each worker has its own key, tailnet device, and queue folder.

## The settings file

`~/.config/muse-pool/workers.json`, or the file named by `$MUSE_POOL_CONFIG`. `muse-task init` creates and updates it, and `workers.example.json` shows every field. The list order is the round-robin order.

| Field | Meaning |
|---|---|
| `name` | Required. Matches `[a-z0-9][a-z0-9-]{2,63}` |
| `kind` | `gate` (default) or `mail` |
| `root` | The queue folder, or a mail worker's task-record folder. Default `~/muse-pool/<name>` |
| `enabled` | `false` switches the worker off: no task goes to it, in turn or by name. Its gate still answers so a claimed task can finish |
| `note` | Optional note for you |
| `mailbox` | `mail` only, required: the account's Muse Mail address |
| `sender` | `mail` only, required: your verified address in Muse Mail settings |
| `login` | `mail` only: the login for SMTP and IMAP. Default: `sender` |
| `smtp` | `mail` only, required: `host:port` of the outgoing mail server (port 465 uses TLS; other ports require STARTTLS) |
| `imap` | `mail` only, required: `host:port` of the incoming mail server (TLS only) |
| `password_command` | `mail` only, required: a list of strings (program and arguments) that prints the mailbox password on line 1, run without a shell |
| `auth_server` | `mail` only, required: the authserv-id in your provider's `Authentication-Results` headers, or `"none"` to skip checks |
| `folder` | `mail` only: the IMAP folder for replies. Default `INBOX` |

No two workers may share a folder or nest one inside another. If `$MUSE_POOL_CONFIG` is set when you run `muse-task init`, the `authorized_keys` line begins with `env MUSE_POOL_CONFIG=<path>` because `sshd` starts the gate with a minimal environment.

## The gate's six verbs

A worker sends one verb per SSH call. The gate reads the verb from `$SSH_ORIGINAL_COMMAND` (for a restricted key) or from its command-line arguments after the worker name (for a shell key). Anything else exits 2 with `refused: <reason>` on stderr.

| Verb | Does | Prints |
|---|---|---|
| `watch` | Reads raw `subscription-status status` output from stdin into `status.json`, writes `.alive`, and waits up to 50 seconds for a ready task | One line: `wake: ` and the `claim` command to run, or `silent: ` and a reason |
| `claim <id> <number>` | Starts the run for wake `<number>` (refusing older wake numbers; repeating the same wake number adds no run) | Run header, `worker/how-to-work.md` (with `<id>` filled in), the list of input files, the list of output files sent so far, and `task.md` last |
| `get <id> in/<path>` | Streams one input file | The file's exact bytes |
| `put <id> out/<path> <bytes>` | Writes stdin into one output file, whole or not at all: when anything but `<bytes>` bytes comes, it keeps nothing and exits 1. When the same file is sent again meanwhile, the later call wins and this one is refused | `put=out/<path> bytes=<n> sha256=<hex> cancel=no\|yes` |
| `touch <id>` | Asks whether the task was cancelled, and shows you that the agent is at work (`age=` in `muse-task status`). It does not make a run longer | `cancel=no` or `cancel=yes` |
| `finish <id> <status> <bytes>` | Writes stdin (exactly `<bytes>` bytes) into `result.md`, records `<status>`, and moves the task to `done/` or `failed/` | `finished=<id> status=<status>` (or `already=yes` on a retry) |

A connection that breaks in the middle of a file looks like the end of that file to the gate. That is why `put` and `finish` take the size: `"$(wc -c < 'out/NAME')"`.

A file has one name everywhere: `in/...` for an input file and `out/...` for an output file, in the task's text, in the lists that `claim` prints, and in the commands. `get` and `put` refuse a path without that folder.

## Statuses and limits

A task ends with one of six statuses:

- Agent statuses (accepted by `finish`): `done`, `blocked` (missing a file, decision, or approval), and `cancelled` move to `done/`; `failed` moves to `failed/`.
- Gate statuses (set by `runs.py` or `claim`, refused by `finish`): `expired` (deadline passed before a run started) and `invalid` (task files could not be read) move to `failed/`.

Limits:

- Task and worker ids: `[a-z0-9][a-z0-9-]{2,63}`.
- Relative paths in `in/` and `out/`: at most 8 levels deep and 255 bytes, with no `..`, empty segment, or control character. Symlinks are never followed.
- File sizes and counts: up to 1 GiB per input batch, 1 GiB per output file, 2 GiB total outputs per task (a file still on its way counts in full, and a file that replaces another counts once), 1000 files in `in/` and 1000 in `out/`, 1 MiB for `task.md` and `result.md`, 4 KiB for the allowance text piped to `watch`, and 4096 bytes for `$SSH_ORIGINAL_COMMAND`.
- Run timing: Muse cuts an agent run off after 10 minutes (`600` seconds; `muse-pool` counts it as over 660 seconds after its claim). Each task gets at most 6 runs. An unanswered wake repeats after 3 minutes (180 seconds), doubling each time. A worker whose hook has been quiet for 5 minutes (300 seconds) or whose agent left two or more wakes unanswered is passed over.

## The worker's files

- `worker/charter.md`: the prompt for the woken agent. It tells Muse to run the `claim` command and states the fixed limits no task can widen.
- `worker/how-to-work.md`: the step-by-step work guide. `muse-gate claim` prints it from your computer on every run, so edits take effect without changing anything on the worker.
- `worker/hook.sh`: the 1-minute hook script. It sends what `subscription-status status` prints to `~/workspace/muse-pool/gate watch`, and passes the one-line answer (`wake: ...` or `silent: ...`) to Muse's hook runtime. An answer that did not come whole wakes nobody. All scheduling, run counting, and allowance parsing happen on your computer.
- `worker/gate`: the worker's small Python wrapper around `~/workspace/ssh-mac/mac-ssh.sh`. It quotes every argument cleanly with `shlex.join`.
- `worker/mac-ssh.sh` and `worker/proxy_connect.py`: the SSH wrapper and Tailscale proxy relay, installed by `worker/setup-message.md`.

## Using an existing key that opens a shell

If a worker already has an unrestricted SSH key that opens a shell on your computer, you can still route its calls through `muse-gate`. In `~/workspace/muse-pool/gate` on the worker, set `BEFORE` to the path of `bin/muse-gate` on your computer and the worker's name:

```python
BEFORE = [".claude/skills/muse-pool/bin/muse-gate", "muse-1"]
```

The path is relative to your home folder, where an SSH command starts. An absolute path works too, but `~` does not: the wrapper quotes every word, so no shell expands it.

`muse-gate` then finds the verb and its arguments after the worker's name. With a restricted key there is nothing after the name, and it reads `$SSH_ORIGINAL_COMMAND`.

A restricted key (`restrict,command=...` in `~/.ssh/authorized_keys`, with `BEFORE = []`) is the better choice. A shell key can run any command on your computer if prompt injection tricks the agent; a restricted key can run only `muse-gate`'s six verbs inside that worker's queue folder.
