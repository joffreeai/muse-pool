# Troubleshooting and limits

## Troubleshooting

### Mail workers

| You see | Likely cause | Do |
|---|---|---|
| `there is no settings file` | No worker has been added yet | Add one with `muse-task init`: see [docs/mail-workers.md](mail-workers.md#set-up-a-mail-worker) |
| `give --smtp, --imap, --auth-server: the defaults are Gmail's` | The login is not a Gmail address, and the defaults would send its password to Google | Give your provider's servers and authserv-id: see [docs/mail-workers.md](mail-workers.md#set-up-a-mail-worker) |
| Google says app passwords are not available | 2-Step Verification is off, or the account is a work or school account, signs in only with security keys, or has Advanced Protection | Turn on 2-Step Verification, or use a personal Gmail account |
| `the task's email could not be sent` | The password command failed, the SMTP server refused the login, or a server on a port other than 465 offers no STARTTLS. Changing your Google password revokes its app passwords | Run the password command with its output thrown away, so that the password never shows: `<command> > /dev/null && echo works`. Check `smtp` and `login`. If the app password was revoked, make a new one and save it with `security add-generic-password -U ...` |
| `note=the mailbox of <worker> could not be read` | The same, for the IMAP server | Check `imap`, `login`, `folder` and the app password. `wait` keeps trying |
| `note=ignored 1 message that failed authentication` | `auth_server` is not the name your provider writes, the reply's DKIM and DMARC did not pass for the mailbox's domain, or someone sent a forged reply | Show the source of Muse's reply in your mail program, and compare its first `Authentication-Results:` header with `auth_server`. If the header has no name before its first `;`, this mailbox cannot be checked: use a mailbox at another provider. `"none"` turns the check off, and lets a forged reply through |
| A mail task stays `waiting` or `claimed` | Muse has not replied yet (a reply can take 20 minutes or more), Muse is waiting for you to approve a reply that attaches files, your address is not verified, or the reply went to another folder, such as spam | Look for an approval in the Muse app, and check your verified addresses in Muse's Mail settings. Set `folder` to the folder that replies come to |
| `result.md` starts with `muse-task: the reply had no status line` | Muse's reply did not start with `status: <word>` | The task counts as `failed`. Read the reply, and submit the task again if the work is not there |
| `its email would be over 24 MB` | The inputs are too big for an email: they can be about 18 MB once zipped | Make the inputs smaller, or give the task to a queue worker: `--worker` and a gate worker's name |

### Pool and queue workers

| You see | Likely cause | Do |
|---|---|---|
| `no worker can take a task now` | Every worker is switched off, stopped, silent or over 95%, or every mail worker's email was too big or could not be sent | Read the reasons `submit` prints; fix one, or wait for a reset |
| `muse-task workers` shows `no allowance report` | No result in the last 10 minutes had an allowance block; or, for a queue worker, the hook's parser found nothing in what `subscription-status status` printed | See [docs/how-it-works.md](how-it-works.md#the-allowance-block) and [docs/queue-workers.md](queue-workers.md#the-hooks-allowance-report) |
| `muse-task workers` says `no heartbeat` | The hook is not running, or its SSH calls fail | On the worker, run `~/workspace/ssh-mac/mac-ssh.sh poll 0`. Look at `~/.local/state/muse-gate/<worker>.log` on your computer: a call that got through leaves a line |
| `no heartbeat for 12m` | The hook stopped, your computer slept, or Remote Login or Tailscale is off | Wake the computer and check both; the heartbeat comes back with the next poll |
| `Permission denied (publickey)` in the worker | Its line is not in `~/.ssh/authorized_keys`, or that file or `~/.ssh` is writable by others | Add the line `muse-task init` printed; `chmod 700 ~/.ssh; chmod 600 ~/.ssh/authorized_keys` |
| `Connection timed out during banner exchange` | Your computer is asleep or off the tailnet | Wake it, and check that Tailscale is connected and allows incoming connections |
| `Host key verification failed` | Your computer's host key changed | Stop. Check the new fingerprint yourself before the worker pins it again |
| `refused: unknown verb` | The worker sent something other than the seven verbs | Right behaviour. Tell the worker to use only the verbs |
| `refused: the worker's queue is not set up` | A queue folder is missing | `muse-task init <worker>` |
| A reply has other text before `state=`, or a file that `get` brings is damaged | `sshd` starts the gate through your account's login shell, and a startup file of that shell prints text (`~/.zshenv` for zsh; `~/.bashrc` for bash) | Make the file print nothing when the shell is not interactive, or give the pool a user account of its own |
| A task stays in `claimed/` and the worker does not come back | The agent stopped before it finished | The hook wakes the agent once the task is 20 minutes quiet. If the worker is gone for good, move the task's folder from `claimed/` to `failed/` |

### Removing a worker

- **For a mail worker:** let its tasks end, remove its entry from the settings, remove your address from the verified addresses in Muse Mail settings, revoke the app password, and delete its folder of task records.
- **For a queue worker:** let its tasks end, remove its line from `~/.ssh/authorized_keys`, delete its device from your tailnet, remove its entry from the settings, and delete its queue folder.

## Limits

- POSIX only: macOS or Linux, not Windows (WSL is untested). Python 3.9 standard library only, on your computer; a queue worker's hook needs `bash`, `python3` and `flock` on the worker, which Muse's cloud computers have.
- A mail task's email is at most 24 MB, its inputs included, and base64 makes them a third bigger, so the inputs can be about 18 MB once zipped. The protocol asks Muse for at most 20 MB of files in a reply. `muse-task` skips a reply over 35 MB without reading it, and keeps at most 1000 files and 35 MB from one reply. One look reads at most 20 replies to a task, among the newest 2000 messages from the mailbox, and at most 16 KiB of each one's header fields before it is downloaded.
- A mail worker is only as current as its replies: `muse-task` knows that Muse has started a task only when Muse replies `status: claimed`, and a cancel can only ask Muse to stop.
- A queue worker takes up to three tasks a turn, one after another, and a turn is about a minute plus the time an agent takes to start. The pool is for jobs of minutes, not seconds.
- There are no priorities, retries or schedules. A task that fails is yours to submit again.
- It cannot see how much of a worker's allowance a task will use. It passes over a worker at 95% of its weekly allowance and trusts the worker's own report.
- A queue task's files are limited as listed under [docs/queue-workers.md](queue-workers.md#the-gates-seven-verbs). A `shell` worker's output paths are held to the same 8 levels and 255 bytes at `fetch`.
