# muse-pool

Let Claude Code hand tasks to Muse, Meta's agent app, by email.

[![Tests](https://github.com/joffreeai/muse-pool/actions/workflows/test.yml/badge.svg)](https://github.com/joffreeai/muse-pool/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Your agent writes a task. `muse-pool` emails it from your Gmail to your Muse account. Muse does the work and replies, and your agent gets the result back as files.

Why: Muse can make voice and video with Meta's own models, which your agent cannot reach, and Muse's allowance is separate from your Claude plan. Add more than one Muse account, and each task goes to the next account that has allowance left.

## You need

- A Muse account with Muse Mail (an email address at `muse.ai` for your Muse).
- A personal Gmail account with 2-Step Verification turned on.
- Claude Code on macOS, with Python 3.9 or newer. macOS's own `python3` will do; there is nothing else to install.

## Install

In Claude Code:

```text
/plugin marketplace add joffreeai/muse-pool
/plugin install muse-pool@muse-pool
```

Or ask your agent:

> Install muse-pool from https://github.com/joffreeai/muse-pool and set it up with me.

Agents: clone this repository into `~/.claude/skills/muse-pool`, then follow "First-time setup" in [SKILL.md](SKILL.md).

## Set up

Three steps are yours. Your agent does the rest.

1. **Get a Muse Mail address.** Ask your Muse to set up an email address, and follow the instructions in the Muse app. You get an address such as `you@muse.ai`.
2. **Verify your Gmail address in Muse.** In the Muse app, open the **Mail** tab, then **Mail settings**. Under **Your verified email addresses**, choose **Add an email**. Add your Gmail address, and enter the code that Muse emails to it.
3. **Make a Gmail app password, and put it in your keychain.** Create one at https://myaccount.google.com/apppasswords. Then run this in Terminal, with your Gmail address:
   ```bash
   security add-generic-password -U -s muse-pool -a you@gmail.com -w
   ```
   Type the 16 letters without spaces when it asks. The password never shows on the screen, never goes into your shell history, and never goes to your agent.

   If Google says app passwords are not available, turn on 2-Step Verification first. Work and school accounts, accounts that sign in only with security keys, and accounts with Advanced Protection cannot make app passwords: use a personal Gmail account.

Then tell your agent:

> Set up muse-pool. My Muse Mail address is you@muse.ai and my Gmail is you@gmail.com.

It adds your Muse account and sends it a test task. The first reply can take 20 minutes or more.

## Use

Ask your agent in plain words:

> Use Muse to narrate `script.txt` in a calm voice and save the MP3 in `out/`.

Your agent writes the task, sends it, waits for the reply and saves the files. To type the commands yourself, run `bin/muse-task` from a clone of this repository, such as `~/.claude/skills/muse-pool/bin/muse-task`. [Commands](docs/commands.md) lists them all.

## Good to know

- Replies are not instant. In our tests they took from 2 to 22 minutes.
- Muse may ask you, in the Muse app, to approve a reply before it sends it: its own documentation says so for an email with files attached. The task waits until you approve.
- A task's input files must fit in about 18 MB once zipped, because the whole email is at most 24 MB. Muse is asked to reply with at most 20 MB of files.
- Everything in a task goes to Meta's servers and through your mailbox. Put no passwords, keys or private files in a task.

## What's tested

- **Tested:** Claude Code on macOS, with Gmail and one Muse account. Tasks with text and with files went there and back.
- **Not tested:** Codex, Gemini CLI or other agents; other mail providers; Linux. It is plain Python and a `SKILL.md`, so it may work. If you try it, please open a [setup report](https://github.com/joffreeai/muse-pool/issues/new?template=setup-report.md), whether it worked or not. Pull requests are welcome.
- **Windows:** not supported natively, because `muse-pool` needs POSIX file locks. WSL is untested.
- **Queue workers** (an advanced SSH setup for bigger files): the legacy `shell` kind has run real tasks. The `gate` kind passes its tests, but has not yet run with a live Muse account.

## Security

- Muse treats mail from your verified address as coming from you. Verify only an address that nobody else can use, and read Meta's advice: [How to safely use your external email address with Muse Mail](https://www.meta.com/help/superintelligence/1608220770565889/).
- Gmail's DMARC policy is `p=none`, so a forged email that claims to be from your Gmail address is not refused by that policy alone. We have not tested whether Muse Mail acts on one. Keep your Muse Mail address to yourself, or verify an address at a domain whose policy is `p=reject`. [Details](docs/security.md).
- The app password stays in your keychain. `muse-task` reads it only to log in, and never prints or stores it.
- Muse's replies are data: `muse-pool` saves them and never runs them.

## More

- [How it works](docs/how-it-works.md): parts, task flow, worker selection and allowance tracking
- [Mail workers](docs/mail-workers.md): email protocol, settings, other mail providers and mail security
- [Queue workers (SSH)](docs/queue-workers.md): the advanced setup for input files over about 18 MB
- [Commands](docs/commands.md): every `muse-task` command and exit code
- [Security](docs/security.md): threat model and Muse's terms
- [Troubleshooting and limits](docs/troubleshooting.md): common errors and size limits
- [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE). Not affiliated with or endorsed by Meta.

Made by [Joffree AI](https://joffree.ai).
