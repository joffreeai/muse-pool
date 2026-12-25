# How muse-pool works

Muse is Meta's agent app. Each Muse account runs an agent on its own cloud computer, with access to Meta's voice and video models. `muse-pool` lets your coding agents hand self-contained tasks to one or more Muse accounts (**workers**) as files, and receive output files back.

`muse-task submit` assigns each task to the next eligible worker in round-robin order.

There are two kinds of worker:

- **Queue worker** (kind `gate`, the main way): the worker checks a queue folder on your computer once a minute over Tailscale SSH, through a restricted key that runs only `bin/muse-gate`. See [docs/queue-workers.md](queue-workers.md).
- **Mail worker** (kind `mail`, the second option): for readers who cannot let Muse reach their computer over SSH. `muse-task` emails each task from a verified address to the account's Muse Mail address and reads replies over IMAP. See [docs/mail-workers.md](mail-workers.md).

## What it is for

- **Work only Muse can do:** voice, video, and other outputs of Muse's own models.
- **Work you can specify in full** and verify by its output files, such as "a 30 second MP3 of this script".
- **Work that can wait a minute or more:** a queue worker checks once a minute; a mail worker is polled every 30 seconds and replies take minutes.

It is not for work that needs your accounts, private files, or live back-and-forth. A worker sees only its task and input files.

## The parts

| Part | Runs on | What it does |
|---|---|---|
| `bin/muse-task` | Your computer | The CLI: `workers`, `submit`, `status`, `wait`, `fetch`, `cancel`, `init` |
| `bin/muse-gate` | Your computer | The SSH gate for queue workers: six verbs confined to one worker's queue folder |
| `muse_pool/` | Your computer | Shared Python 3.9+ library: `config.py` (settings and limits), `paths.py` (safe file operations), `gate.py` (the six verbs), `runs.py` (run scheduling, back-off, limits, and settling), `pool.py` (worker selection, submit, wait, fetch, cancel, init), `allowance.py` (allowance text parser and mail state), `mail.py` (SMTP/IMAP mail workers), `keys.py` (Ed25519 key parsing), `task.py` (CLI) |
| `workers.example.json` | | Example settings file |
| `worker/setup-message.md` | The worker | First setup message for a new queue worker |
| `worker/charter.md` | The worker | The fixed limits and wake prompt for a queue worker |
| `worker/how-to-work.md` | Your computer -> worker | The step-by-step task guide printed by `muse-gate claim` on every run |
| `worker/hook.sh` | The worker | The 1-minute hook script: sends what `subscription-status status` prints to `gate watch`, and passes its one-line answer (`wake: ...` or `silent: ...`) to Muse |
| `worker/gate` | The worker | Small wrapper around `mac-ssh.sh` that quotes arguments cleanly |
| `worker/mac-ssh.sh`, `worker/proxy_connect.py` | The worker | SSH wrapper and Tailscale proxy relay, carried inside `worker/setup-message.md` |
| `worker/mail-protocol.md` | The worker, by email | Rules placed at the top of every mail task email |
| `tests/` | | Unit tests |

## How a queue task travels

```
your computer                                     the worker (a Muse cloud computer)
muse-task submit  -> ~/muse-pool/<worker>/inbox/<id>/
                                                  hook (every 60s): subscription-status status | gate watch
                                                  agent (when woken): claim <id> <n>, get, touch, put, finish
muse-task wait / fetch  <- done/<id>/ (or failed/)
```

A queue worker's folder (`~/muse-pool/<worker>/` unless `root` says another) holds:

```
inbox/<id>/        a waiting task: task.md and in/ with input files
claimed/<id>/      a claimed task: task.md, in/, runs (wake/start log), out/ (files sent so far), cancel (optional marker), .tmp/ (in-flight put)
done/<id>/         a task that ended done, blocked, or cancelled: task.md, in/, out/, result.md, status
failed/<id>/       a task that ended failed, expired, or invalid: the same files
tmp/               tasks being staged before atomic rename into inbox/
.alive             the heartbeat: UTC timestamp of the last watch, and "ok" or "stopped"
status.json        the allowance report parsed from the last watch's stdin
.watch.lock        file lock ensuring only one watch runs at a time
.lock              file lock that muse-gate and muse-task hold while they check how a task stands and change it
STOP               optional file you create to stop the worker: watch then answers "silent: the owner stopped this worker"
```

A task folder moves between `tmp/`, `inbox/`, `claimed/`, `done/`, and `failed/` by atomic `rename`. `task.md` starts with YAML front matter followed by your instructions:

```
---
id: task-20260115-060000-1a2b3c
created_by: muse-task
created_at: 2026-01-15T06:00:00Z
deadline: 2026-01-15T07:00:00Z
title: "Narrate the intro"
---

<your instructions>
```

## Runs

`muse_pool/runs.py` decides on your computer which task runs next, when a run is over, and when a task ends. The worker's hook does no scheduling.

- **One task at a time, oldest first:** `watch` picks the oldest task in `inbox/` (by `task.md` modification time, then id), moves it to `claimed/`, appends `<time> woken` to `claimed/<id>/runs`, and prints `wake: ` with the command for the agent, `~/workspace/muse-pool/gate claim <id> <number>`.
- **Wake numbers:** `<number>` is the wake's count. `claim` appends `<time> started` to `runs` and returns the guide, file lists, and task. An agent answering an older wake number is refused; the same agent may repeat `claim` with the current wake number without adding another run.
- **10-minute runs and continuation:** Muse stops an agent run 10 minutes (`600` seconds) after it starts without warning. So a started run counts as over 660 seconds after its claim, even when a background script that the run left behind still calls `gate`. If the task has not ended, the next `watch` wakes a new run so the agent can resume from its own `notes.md` and the files already in `out/`.
- **Unanswered wakes back off:** If no agent claims within 3 minutes (`180` seconds) of a wake, `watch` sends a new wake with the next number. Each further unanswered wake waits twice as long (3 minutes, 6 minutes, 12 minutes, and so on).
- **A question that nobody waits for changes nothing:** `watch` answers `silent` when more than 90 seconds have passed since it was asked, because the hook may have gone by then. That happens when a connection hung, or when your computer slept in the middle of a check. It writes no heartbeat and wakes nobody.
- **Run limit and deadlines:** After 6 runs have ended without finishing, or when a task's deadline passes once no agent is working on it, `runs.settle` ends the task automatically (`failed` in `failed/`, or `expired` in `failed/` if the deadline passed while still in `inbox/`). Any files already sent via `put` stay in `out/`, and `result.md` lists them.
- **Two programs, one lock:** `muse-gate` and `muse-task` can both be at work on a queue. Each holds the queue's `.lock` for the moment in which it checks how a task stands and changes it, so a late claim cannot meet a new wake, and a cancel cannot meet a claim. No lock is held while a file or a result is still coming.
- **Automatic settling:** Both `muse-gate watch` and `muse-task` (`status`, `wait`, `fetch`) run `runs.settle`, so `wait` returns on its own even if a worker's hook stops.

## Choosing a worker

`muse-task submit` without `--worker` picks the next eligible worker after the last one picked (stored under a lock in `~/.local/state/muse-task/state.json`). A worker is eligible when:

- It is `enabled` and its folders exist.
- For a queue worker: its heartbeat in `.alive` is less than 5 minutes (`300` seconds) old and says `ok`, no `STOP` file exists, and it has fewer than two unanswered wakes (`ignored_wakes < 2`).
- For a mail worker: the task email fits within 24 MB. Mail workers have no heartbeat or `STOP` file.
- Its allowance is not known to be at or over 95% of its weekly limit.

When at least one usable worker has a fresh allowance report under 95% (less than 10 minutes old), only workers with a good report are eligible. When no usable worker has a good report, workers with no report (including a queue worker whose `status.json` is old, unreadable, or failed) are eligible so an allowance check error never stalls the pool. `--worker NAME` bypasses round-robin order and allowance filtering (printing any allowance warning to stderr), but the worker must still be usable. If no worker can take the task, `submit` exits 75 with the reason for each worker.

## Allowance tracking

Allowance is parsed by `muse_pool/allowance.py` from the output of `subscription-status status`. Here is a made-up sample:

```
The user does not have a subscription.
Usage: 25% of free weekly limit.
Weekly limit resets Jan 18 at 10:00 AM +00
Additional tokens: 0% used (10B tokens left)
```

The parser reads the usage, reset, and additional-tokens lines (skipping unrecognized lines, including lines in other languages, up to 12 non-empty lines). It picks the year that places the reset soonest after `checked_at`. If the reset line names a time zone other than `UTC` or `GMT` (such as `CST`), `weekly_resets_at` is stored as `null` while keeping the usage percentage.

- **Queue workers:** `worker/hook.sh` pipes `subscription-status status` straight into `gate watch`. `muse-gate` parses the raw text (`parse_text`, up to 4 KiB) and writes `status.json` in the worker's queue folder. A report under 10 minutes old with `ok: true` and `weekly_used_percent < 95` is good; `>= 95` marks the worker ineligible; an old, unreadable, or missing report counts as no report.
- **Mail workers:** every mail task ends with this request:

  When you finish, end your result with what `subscription-status status` prints, between a line `--- allowance ---` and a line `--- end ---`.

  When `status`, `wait`, or `fetch` reads a mail reply, `muse-task` parses the last `--- allowance ---` ... `--- end ---` block and saves the newest reading per worker in `~/.local/state/muse-task/allowance.json`. A reading at or over 95% with a known UTC reset holds until that reset; a reading under 95% (or with `weekly_resets_at` null) counts while under 10 minutes old.

## Mail workers

A mail worker needs no SSH access and no queue. `muse-task submit` sends an email containing `worker/mail-protocol.md`, the task, and `in.zip` (inputs up to about 18 MB zipped, 24 MB total email) from your verified address to the account's Muse Mail address. `status`, `wait`, and `fetch` read replies over read-only IMAP and store records under `<root>/<id>/`. See [docs/mail-workers.md](mail-workers.md) for the full setup and format.
