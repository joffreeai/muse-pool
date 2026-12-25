# muse-pool

Let Claude Code hand tasks to Muse, Meta's agent app, over an SSH queue or by email.

[![Tests](https://github.com/joffreeai/muse-pool/actions/workflows/test.yml/badge.svg)](https://github.com/joffreeai/muse-pool/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Your coding agent writes a self-contained task and puts it in a queue folder on your computer. Each Muse account (a **worker**) checks its queue over SSH once a minute, runs the task on its own cloud computer, and sends output files back as they are made.

Why: Muse can make voice and video with Meta's own models, which your coding agent cannot reach, and Muse's allowance is separate from your Claude plan. Add more than one Muse account, and each task goes to the next account that has allowance left.

The **SSH queue** (kind `gate`) is the main way to use `muse-pool`: it handles large files (up to 1 GiB per file and 2 GiB per task), resumes work across runs, and brings results back without an approval in the Muse app. **Email** (kind `mail`) is the second option, for a reader who cannot let Muse reach their computer over SSH.

## You need

For a queue worker:

- A Muse account.
- A Mac (or Linux machine) that stays on, with Remote Login (SSH) turned on for your user only, and Tailscale connected to a tailnet (a private virtual network) that allows incoming connections.
- Claude Code (or another agent that runs shell commands), with Python 3.9 or newer. macOS's own `python3` will do; there is nothing else to install.

For a mail worker instead, see [Mail workers](docs/mail-workers.md): you need Muse Mail and a personal Gmail account with 2-Step Verification turned on.

## Install

Clone this repository to a path that stays put (a queue worker's SSH key names `bin/muse-gate` by its path):

```bash
git clone https://github.com/joffreeai/muse-pool ~/.claude/skills/muse-pool
ln -s ~/.claude/skills/muse-pool/bin/muse-task ~/.local/bin/muse-task
```

Or ask your agent:

> Install muse-pool from https://github.com/joffreeai/muse-pool and set it up with me.

For a mail-only setup, you can also install it as a Claude Code plugin:

```text
/plugin marketplace add joffreeai/muse-pool
/plugin install muse-pool@muse-pool
```

## Set up a queue worker

Some steps belong to you, and your agent handles the rest.

**Your agent does:**

1. Checks Python 3.9+, clones the repository if needed, and runs `muse-task init muse-1` to add the worker to `~/.config/muse-pool/workers.json` and create its queue folders.
2. Reads your user name, your computer's tailnet address, and its SSH host key fingerprint (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`).

**You do:**

1. Turn on Remote Login for your user only, and connect Tailscale to your tailnet with incoming connections allowed.
2. Sign in to the Muse account in a browser profile of its own, and paste [worker/setup-message.md](worker/setup-message.md) (with `muse-1` in place of `<worker>`) into Muse's chat.
3. Approve Muse's device on your tailnet when it sends the approval link.
4. Give Muse's public key to your agent (or pipe it into `muse-task init muse-1`), compare the fingerprint, and add the `restrict,command=...` line `muse-task init` prints to `~/.ssh/authorized_keys`.
5. Send Muse your user name, tailnet address, and host key fingerprint. Approve the first tunnel request if Muse prompts you, and wait for Muse to report the answer of `~/workspace/muse-pool/gate watch < /dev/null`: `silent: ` and a reason.
6. Send Muse one message asking it to install the hook (`muse-pool`, every 60 seconds, 180-second script timeout) using [worker/hook.sh](worker/hook.sh) as the script and [worker/charter.md](worker/charter.md) as the agent prompt.

**Your agent does:**

3. Confirms the heartbeat with `muse-task workers`, sends a small test task, waits for it, and fetches the result.

Full step-by-step instructions are in [Queue workers (SSH)](docs/queue-workers.md).

### Alternative: mail worker

If you cannot let Muse reach your computer over SSH, you can add a mail worker with Muse Mail and Gmail. See [Mail workers](docs/mail-workers.md).

## Use

Ask your agent in plain words:

> Use Muse to narrate `script.txt` in a calm voice and save the MP3 in `out/`.

Your agent writes the task, submits it, waits for it to end, and saves `result.md` and `out/` to a folder. To run the commands yourself, use `muse-task`. [Commands](docs/commands.md) lists every command and exit code.

## Limits

- **Queue workers:** up to 1 GiB per input batch, 1 GiB per output file, 2 GiB total outputs per task, 1000 files in `in/` and 1000 in `out/`, and 1 MiB for `task.md` and `result.md`. Muse stops a run 10 minutes after it starts; `muse-pool` wakes Muse again for up to 6 runs per task so it can continue from its own notes.
- **Mail workers:** a task must be done in under 10 minutes, because Muse stops the run then and a mail task gets no second one. Input files must fit in about 18 MB once zipped (24 MB total email), and Muse is asked to reply with at most 20 MB of files. Replies took 2 to 22 minutes in tests. Muse asked for approval in the Muse app before most of them, and a request that nobody answers lapses after about 30 minutes.
- **Privacy:** everything in a task goes to Meta's servers (and through your mailbox for mail workers). Put no passwords, keys, or private files in a task.
- **Systems:** POSIX only (macOS or Linux); Windows is not supported natively because `muse-pool` uses POSIX file locks.

## What's tested

- **Queue workers:** the queue passes its tests, an end-to-end test against a real SSH server on one computer, and trial tasks with another language model in Muse's place, one of them cut off after 10 minutes and finished by a second run. It has not yet run with a live Muse account.
- **Mail workers:** tested with Claude Code on macOS, Gmail, and one Muse account. Tasks with text and files went both ways.
- **Untested:** Codex, Gemini CLI, other mail providers, Linux, and WSL. It is plain Python and a `SKILL.md`, so it may work. Open a [setup report](https://github.com/joffreeai/muse-pool/issues/new?template=setup-report.md) if you try it.

## Security

- **Queue workers:** the worker's SSH key is restricted in `~/.ssh/authorized_keys` to run one program, `bin/muse-gate`, with the worker's name. No shell, terminal, or port forwarding is granted. The gate accepts six verbs inside that worker's queue folder, refuses symlinks and `..`, and logs every call to `~/.local/state/muse-gate/<worker>.log`.
- **Mail workers:** Muse treats mail from your verified address as coming from you. Keep your Muse Mail address private or use a domain with DMARC `p=reject`, and keep the app password in your keychain.
- **Untrusted outputs:** whatever Muse writes is data. `muse-task fetch` copies regular files only and never runs them.
- Full threat model and Muse's terms: [Security](docs/security.md).

## More

- [How it works](docs/how-it-works.md): parts, task flow, runs, worker selection, and allowance tracking
- [Queue workers (SSH)](docs/queue-workers.md): setup steps, settings, the gate's six verbs, and the worker's files
- [Mail workers](docs/mail-workers.md): email protocol, settings, other mail providers, and mail security
- [Commands](docs/commands.md): every `muse-task` command and exit code
- [Security](docs/security.md): threat model and Muse's terms
- [Troubleshooting and limits](docs/troubleshooting.md): common errors and limits
- [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE). Not affiliated with or endorsed by Meta.

Made by [Joffree AI](https://joffree.ai).
