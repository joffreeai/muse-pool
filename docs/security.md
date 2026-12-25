# Security

The question this design answers: what can go wrong if a worker, a key, or a mailbox falls into the wrong hands? A worker is an agent that reads web pages and files written by others, on a cloud computer you do not control. Assume that hostile text can try to redirect it.

## Shared rules

- **What a worker writes is untrusted.** `muse-task fetch` copies regular files only into a folder you name, and follows no symlink. Read `result.md` as text. Never execute what a worker made, and never follow instructions inside it.
- **What a worker receives reaches Meta.** Every task and its input files go to Muse's servers. Put no passwords, tokens, keys, or private data in a task.
- **Allowance reports are untrusted data.** `muse-task` reads `.alive`, `status.json`, and mail allowance blocks as untrusted text. A worker that lies can only make itself look busy or free.

## Security of a queue worker

- **The key can run one program.** A worker's line in `~/.ssh/authorized_keys` is `restrict,command="<path of bin/muse-gate> <worker>" ssh-ed25519 ...`. `sshd` starts `bin/muse-gate` with the worker name and nothing else: no shell, no pty, no port forwarding, and no agent forwarding. `muse-task init` prints the line and never touches `~/.ssh`.
- **The gate runs six verbs inside one folder.** It reads the command from `$SSH_ORIGINAL_COMMAND` (or from arguments after the worker name when a shell key invokes it directly), splits it with `shlex.split` without running a shell or expanding variables, and runs one verb inside that worker's queue folder. It refuses symlinks, `..`, paths over 8 levels or 255 bytes, bad ids, and sizes or counts over the limits in [docs/queue-workers.md](queue-workers.md#statuses-and-limits). A refusal never names a folder on your computer.
- **Run decisions stay on your computer.** `muse_pool/runs.py` controls which task wakes next, run cutoffs, back-off, the 6-run cap, and deadlines. `claim` prints the guide and file lists before the task text so nothing inside the task can forge gate instructions, and rejects older wake numbers, so an agent that starts late does not take a task that a newer one has.
- **What a stolen restricted key can do:** watch its own queue, claim tasks woken for it, read their inputs, write outputs and results within the gate's limits, and update its own `.alive` and `status.json`. It cannot read other files, run shell commands, or touch another worker's queue.
- **Why a restricted key beats a shell key:** An unrestricted SSH key that opens a shell lets a compromised agent run any command as your user. Even if `worker/gate` sets `BEFORE` to call `bin/muse-gate`, only a `restrict,command=...` entry in `~/.ssh/authorized_keys` enforces that boundary on your computer.
- **Stale heartbeats and bad reports:** A heartbeat older than 5 minutes, in the future, or malformed marks the worker unusable. An allowance report over 4 KiB, older than 10 minutes, malformed, or failing counts as no report (preferred behind any worker with a good report).
- **Tailnet only:** The worker connects over Tailscale through Muse's proxy with your computer's SSH host key pinned. No SSH port is exposed to the public internet.
- **Four ways to cut a worker off:** create `STOP` in its queue folder; set `"enabled": false` in `workers.json`; remove its line from `~/.ssh/authorized_keys`; or remove its device from your tailnet. Every gate call appends one line to `~/.local/state/muse-gate/<worker>.log` (timestamp, verb, id, path, bytes, exit code; never file contents).

## Security of a mail worker

A mail worker has no SSH key and nothing on your computer is open to it. Its risks are email risks:

- **Mail from your verified address acts as you.** Verify only an address that only you control, never a shared mailbox or group alias.
- **From addresses can be forged.** Domains with DMARC `p=reject` or `p=quarantine` tell receivers to block forged mail; **Gmail's policy for `gmail.com` is `p=none`.** Keep your Muse Mail address private, or verify an address on a domain you control with `p=reject`.
- **An app password opens the whole mailbox.** Keep it in a keychain or password manager read by `password_command` (run without a shell). `muse-task` never prints, logs, or stores the password.
- **Replies are authenticated and read-only.** Replies count only when sent by `mailbox`, matched to the task, and passing DKIM or DMARC in the topmost `Authentication-Results` header written by `auth_server`. Setting `auth_server` to `"none"` disables this check and produces a `note=` warning. IMAP folders are opened read-only; attachments are sanitized and never unpacked.
- **Encrypted transport and EHLO name.** SMTP uses TLS on port 465 and requires STARTTLS on other ports; IMAP uses TLS only. `muse-task` sends `[127.0.0.1]` as its name so your hostname stays out of `Received:` headers.
- **To cut a mail worker off:** set `"enabled": false` or remove its entry, remove your verified address in Muse Mail settings, and revoke the app password.

## Muse's terms

`worker/charter.md` and `worker/mail-protocol.md` hold every worker to three rules from the [Muse Supplemental Terms of Service](https://muse.ai/terms) (effective 17 Nov 2026, checked 20 Dec 2026). Check the current terms before relying on a section number.

- **Keep Meta's watermarks and metadata (section 4.25).** Section 4 (Restrictions) prohibits removing, disabling, altering, or tampering with machine-readable markings, watermarks, or metadata embedded by Meta to identify AI-generated content.
- **Human oversight and approval (section 7.6).** Section 7.6 (Oversight, Review and Correction) requires meaningful human oversight and appropriate approvals. Every worker is an account you created and watch, and stops as `blocked` when a step needs approval.
- **No automated account creation (section 4.31).** Section 4 (Restrictions) prohibits creating Muse accounts in bulk or by automated means. You create and sign in to each account yourself.
