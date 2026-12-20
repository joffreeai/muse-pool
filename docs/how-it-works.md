# How muse-pool works

Muse is Meta's agent app. Each Muse account has a cloud computer of its own, where an agent runs. That agent can make things no other tool you use can make, such as voice and video with Meta's own models. `muse-pool` lets your own agents hand a self-contained task to a Muse account as files, and get the result back as files.

You set up one or more Muse accounts as **workers**. `muse-task submit` gives each task to the next worker that still has allowance left, round robin.

There are two kinds of worker:

- **A mail worker** (kind `mail`, the default way to start). When a Muse account has Muse Mail, `muse-task` emails each task from your verified address to the account's Muse Mail address, and reads Muse's reply from your mailbox. A mail worker needs no SSH key and no queue. See [docs/mail-workers.md](mail-workers.md).
- **A queue worker** (kind `gate`, or legacy `shell`). The worker reads tasks from a queue of folders on your computer over SSH, through one restricted key that can run only `bin/muse-gate`. See [docs/queue-workers.md](queue-workers.md).

## What it is for

- **Work only Muse can do:** voice, video and other output of Muse's own models.
- **Work you can write down in full,** and check by its output files: "a 30 second MP3 of this script, in this voice".
- **Work that can wait a minute or more.** `muse-task` reads a mail worker's replies every 30 seconds, a queue worker looks at its queue about once a minute, and a Muse agent takes time to start.

It is not for work that needs your accounts, your private files or a live conversation. A worker sees its task and the input files you give it, and nothing else of yours.

## The parts

| Part | Runs on | What it does |
|---|---|---|
| `bin/muse-task` | Your computer | The command you use: `workers`, `submit`, `status`, `wait`, `fetch`, `cancel`, `init` |
| `bin/muse-gate` | Your computer | The forced command of a queue worker's SSH key: seven verbs, each inside that worker's queue folder |
| `muse_pool/` | Your computer | The code of both: `config.py` (settings, names and limits), `paths.py` (safe file handling), `gate.py`, `pool.py` (choosing a worker, building and following tasks), `mail.py` (a mail worker: the task email, and reading the reply), `allowance.py` (the allowance block at the end of a result), `keys.py`, `task.py` |
| `workers.example.json` | | An example settings file |
| `worker/mail-protocol.md` | The worker, by email | A mail worker's rules: `muse-task` puts them at the top of every task email |
| `worker/setup-message.md` | The worker | The message that sets up a new queue worker's connection to your computer |
| `worker/charter.md` | The worker | The rules a queue worker follows, and how it works a task, once you have approved it |
| `worker/hook.sh` | The worker | The hook Muse runs every minute for a queue worker: polls the queue, sends the allowance report, wakes the agent |
| `worker/mac-ssh.sh`, `worker/proxy_connect.py` | The worker | The SSH wrapper and the relay through Muse's tailnet proxy. The setup message carries both |
| `tests/` | | The tests |

Nothing in `worker/` is installed by anything here. Only `worker/mail-protocol.md` goes by itself, at the top of every mail task. For a queue worker, you send the texts in `worker/` to the worker yourself, and it installs them.

## How a task travels

### Mail worker

```
your computer                                         the worker (a Muse account)
muse-task submit  -> email from sender to mailbox:
                     the protocol, the task, in.zip
                                                      Muse reads it, works in its own computer, and replies
muse-task status / wait / fetch  <- the reply, read from the sender's mailbox
```

A mail worker's `root` (`~/muse-pool/<name>/` unless the settings say another) holds `muse-task`'s own record of each task: `task.md`, `in/`, `sent.json`, `claimed`, `cancelled`, `result.md`, `out/` and `reply.json`. See [docs/mail-workers.md](mail-workers.md) for the full format.

### Queue worker

```
your computer                                     the worker (a Muse account's cloud computer)
muse-task submit  -> ~/muse-pool/<worker>/inbox/<id>/
                                                  hook, every minute: ssh ... 'poll 55'  (SSH over your tailnet)
                                                  agent: claim, get inputs, work, touch, put outputs, finish
muse-task wait / fetch  <- done/<id>/ (or failed/)
```

A queue worker's folder (`~/muse-pool/<worker>/` unless the settings say another `root`) holds:

```
inbox/<id>/        a waiting task: task.md, and in/ with the input files
claimed/<id>/      a task a worker has: its out/ holds the files the worker has made so far
done/<id>/         a task that ended done, blocked or cancelled: task.md, in/, out/, result.md, status
failed/<id>/       a task that ended failed, expired or invalid: the same files
tmp/               tasks being built
.alive             the heartbeat: the UTC time of the last poll, and "ok" or "stopped"
status.json        the worker's latest allowance report
STOP               a file you make to stop the worker: its polls answer "stopped" and name no task
```

A task is a folder because it moves in one `rename`: two workers can never both claim it. `task.md` starts with front matter, then your instructions:

```
---
id: task-20260115-060000-1a2b3c
created_by: muse-task
created_at: 2026-01-15T06:00:00Z
deadline: 2026-01-15T07:00:00Z
title: "Narrate the intro"
---

<your instructions>

When you finish, end your result with what `subscription-status status` prints, between a line `--- allowance ---` and a line `--- end ---`.
```

The last line asks for the allowance block (see [The allowance block](#the-allowance-block)).

## Choosing a worker

`muse-task submit` without `--worker` gives the task to the next eligible worker after the one it picked last, in the settings' order. It remembers that in `~/.local/state/muse-task/state.json`, under a lock, so two submits at once never pick the same worker. A worker is eligible when all of these hold:

- it is `enabled`, and its folder is there (for a mail worker, its folder for task records; for a queue worker, its queue folders);
- for a mail worker, the task's email fits in 24 MB. A mail worker has no heartbeat and no `STOP` file: it counts as running while it is `enabled`;
- for a queue worker, its heartbeat is less than 3 minutes old, says `ok`, and it has no `STOP` file;
- its allowance report is less than 10 minutes old, says `ok: true`, and shows less than 95% of the weekly allowance used. When it has no fresh report, the reading kept from a result's allowance block decides (see [The allowance block](#the-allowance-block)).

A worker with **no** allowance report counts as eligible only when no worker with a good report can take the task. A report that exists but is stale or malformed makes the worker ineligible, unless a reading from a result less than 10 minutes old shows it under 95% (see [The allowance block](#the-allowance-block)). A fresh report whose check failed (`ok: false`) makes it ineligible. `--worker NAME` skips the turn, but the worker must still be enabled, ready, running and not stopped, and a mail worker's email must fit. A weak allowance only produces a note on stderr. When a mail worker's email cannot be sent, `submit` says why on stderr and gives the task to the next eligible worker; a worker named with `--worker` is refused (exit 1). When nothing can take a task, `submit` exits 75 and says why for each worker.

## The allowance block

Every task's text ends with one request: end the result with what `subscription-status status` prints, between a line `--- allowance ---` and a line `--- end ---`. A mail worker's protocol asks the same. Here is a made-up sample in the form `subscription-status status` prints:

```
The user does not have a subscription.
Usage: 25% of free weekly limit.
Weekly limit resets Jan 18 at 10:00 AM +00
Additional tokens: 0% used (10B tokens left)
```

When `status`, `wait` or `fetch` reads a result, `muse-task` reads the last such block in it, and keeps the reading for that worker in `~/.local/state/muse-task/allowance.json`, never in a queue folder. A reading has the fields of a hook's report: the weekly percentage, the reset in UTC, the extra percentage, and `checked_at`, the time the result was written or received. The reset line has no year: the reading takes the year that puts the reset soonest after `checked_at`, so a December reading of `Jan 2` means next year. The parser reads the usage (`Usage: 27% of weekly limit.`, the form a subscriber is likely to see, is taken too), reset and additional-tokens lines, and skips any line it does not recognise, such as the subscription line or a line in another language. Both the usage and reset lines must be there, none of the three recognised lines may appear twice, and the block may hold at most 12 non-empty lines. A block that does not parse keeps nothing, and `status` says so in a `note=` line. The block stays in `result.md`.

`muse-task` judges a worker's allowance this way:

- a gate worker's valid `status.json` less than 10 minutes old decides;
- if there is none, a reading at or over 95% holds until its reset: the worker is passed over, and `muse-task workers` says until when;
- a reading under 95% counts only while it is less than 10 minutes old;
- with neither, a stale or malformed `status.json` makes the worker ineligible, and a worker with no report at all shows `no allowance report`.

So the block matters most for a worker that has no hook to report its allowance: a mail worker, and a shell worker.
