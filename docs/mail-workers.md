# Mail workers

Muse Mail gives a Muse account an email address of its own, at `muse.ai`. Muse takes an email from an address that its owner has verified in Muse Mail settings (a **verified address**) as a request from the owner: Meta explains it in [How to safely use your external email address with Muse Mail](https://www.meta.com/help/superintelligence/1608220770565889/). A mail worker (kind `mail`) is built on that: `muse-task` sends each task from your verified address (the worker's `sender`) to the account's Muse Mail address (its `mailbox`) over SMTP, and reads Muse's reply from your mailbox over IMAP. The worker has no SSH key and no queue, and nothing on your computer is open to it.

```
your computer                                         the worker (a Muse account)
muse-task submit  -> email from sender to mailbox:
                     the protocol, the task, in.zip
                                                      Muse reads it, works in its own computer, and replies
muse-task status / wait / fetch  <- the reply, read from the sender's mailbox
```

## The task email and the reply

- **The task email** is plain text in UTF-8, from `sender` to `mailbox`. Its subject is `[muse-task <id>] <title>`, and its Message-ID is made from the task id and the sender's domain. It starts with `worker/mail-protocol.md`: the rules Muse follows for the task, and the form of its reply. Then come the task's front matter and your instructions, which end with the request for the allowance block. A task with input files has one attachment, `in.zip`, which holds them under their paths, as a queue worker's `in/` would. The whole email, encoded, is at most 24 MB, so that it fits a provider's 25 MB limit. Base64 makes `in.zip` a third bigger, so the input files can be about 18 MB once zipped.
- **The reply** answers that email, in its thread. One of its first five non-empty lines is `status: <word>`. `claimed` says that Muse has started; `done`, `blocked`, `failed` and `expired` end the task. A reply with no status line, or with another word, ends the task as `failed`, and its `result.md` starts with a line that says why. The reply's text, without the quoted original (the lines that start with `>`, and everything from a line such as "On ... wrote:"), becomes `result.md`. A reply in HTML only is turned into plain text first. Its attachments become the files in `out/`. The protocol asks Muse for at most 20 MB of files.
- **Which messages count.** `muse-task` looks in the folder (`INBOX` unless `folder` says another) for messages from the mailbox since the day before the task was sent, and reads only the header fields that say whose reply a message is: From, Subject, In-Reply-To, References and Authentication-Results. A message with more than 16 KiB of them is skipped without being read, and `status` counts it. A message whose From holds more than one address, or more than 998 characters, is not from the mailbox. A message is about the task when its subject holds `[muse-task <id>]`, or its In-Reply-To or References holds the task's Message-ID. It counts only when the topmost `Authentication-Results` header that your provider wrote (the one whose authserv-id is `auth_server`) shows `dmarc=pass` for the mailbox's domain, or `dkim=pass` for that domain or a subdomain of it. Your provider puts its header above the others, so a header lower down may be forged, and is passed over. A message that fails is not read, and `status` counts it. A message over 35 MB is skipped without being downloaded. When there are several final replies, the earliest counts.
- **Attachments** are saved under safe names: the file name only, made of letters, digits, `.`, `_` and `-`, with no dot at the start, at most 100 characters, and numbered when two are the same. One reply brings at most 1000 files and 35 MB. Nothing is unpacked, and no symlink is made or followed.

`muse-task status` reads the mailbox once, until the reply has been read, and prints a `note=` line for each thing you should know: messages that failed authentication, a message too big to read, a mailbox it could not read. `wait` reads it every 30 seconds, because each read is a login, with the same timeout and deadline as for other tasks. `fetch` reads it if the reply has not been read yet. Once the final reply is read, it is kept, and the mailbox is not read again for that task. `muse-task` opens the folder read-only: it never deletes, moves or marks a message.

`muse-task cancel` sends one email in the task's thread. Its first line is `status: cancel`, and it asks Muse to stop and to send no result. The task counts as `cancelled` at once, and replies that come after it are ignored. An email cannot take back work that Muse has done already.

A mail worker's `root` (`~/muse-pool/<name>/` unless the settings say another) holds `muse-task`'s own record of each task. Only `muse-task` writes it:

```
<id>/task.md       the exact text that was sent: the protocol, then the task
<id>/in/           the input files; in.zip holds the same tree
<id>/sent.json     the email's Message-ID and subject, the send time and the deadline
<id>/claimed       a reply said `status: claimed`
<id>/cancelled     `muse-task cancel` sent the cancel email
<id>/result.md     the final reply's text, without the quoted original
<id>/out/          the final reply's attachments
<id>/reply.json    the final reply's status, when it came, and what was skipped
```

The record is made before the email is sent, and removed when the send fails: a task whose email never left was never sent, and its id is free again. A record stays when the task ends, so `status` and `fetch` can read it later.

## A mail worker's protocol

`worker/mail-protocol.md` is the charter of a mail worker. `muse-task` puts it at the top of every task email, so nothing is installed on the worker. In short: the task comes from your verified address; the worker works only in its own computer, and never with your paired devices, accounts or connectors; it replies `status: expired` to a task past its deadline, may reply `status: claimed` when it starts, and replies once when it ends, with `status: done`, `blocked` or `failed`, the result, its output files as attachments (under 20 MB in all) and the allowance block; it stops when an email in the thread says `status: cancel`; and it keeps the charter's rules on messages, money, settings, deleting files, secrets, third-party content, Meta's marks, accounts and approvals.

## Its settings

A mail worker's entry in `~/.config/muse-pool/workers.json` (or `$MUSE_POOL_CONFIG`), with made-up values:

```json
{
  "name": "muse-mail",
  "kind": "mail",
  "mailbox": "muse-worker@example.com",
  "sender": "you@example.com",
  "smtp": "smtp.example.com:465",
  "imap": "imap.example.com:993",
  "password_command": ["security", "find-generic-password", "-s", "muse-pool-mail", "-w"],
  "auth_server": "mx.example.com"
}
```

`mailbox`, `sender`, `smtp`, `imap`, `password_command` and `auth_server` are required. No other kind may have them, or `login` and `folder`. See [docs/queue-workers.md](queue-workers.md#the-settings-file) for the full table of fields. An address is one plain address, with no name and no space. The password command here reads a password from the macOS keychain; any program that prints the password on its first line will do, such as your password manager's command line. The password is never in the settings.

## Set up a mail worker

1. **Get a Muse Mail address.** Ask your Muse to set up an email address, and follow the instructions in the Muse app. Note the address.
2. **Verify your sender address.** In the Muse app, open the **Mail** tab, then **Mail settings**. Under **Your verified email addresses**, choose **Add an email**. Add the address that `muse-task` will send from, and enter the code that Muse emails to it. Verify only an address that only you can use. Anyone can forge a From address, and a domain's DMARC policy decides how much a receiving server checks it: `dig +short TXT _dmarc.<your domain>` shows the policy. Gmail's is `p=none`; see [Security](#security) below for what that means.
3. **Keep the mailbox password in a keychain or password manager.** Most providers give an app password (a one-purpose password for a mail program, separate from your main account password) for a program such as this one. For Gmail, turn on 2-Step Verification, then create one at `https://myaccount.google.com/apppasswords`. Work and school accounts, accounts that sign in only with security keys, and accounts with Advanced Protection cannot make one. Changing your Google password revokes your app passwords. On macOS, store the app password in your keychain under the service name `muse-pool` and your Gmail address. `-U` replaces an older one, and `-w` at the end makes the command ask for the password (type the 16 letters without spaces), so it never shows on the screen or in your shell history:

   ```bash
   security add-generic-password -U -s muse-pool -a you@gmail.com -w
   ```

   Check that the item is there, without showing the password: `security find-generic-password -s muse-pool -a you@gmail.com > /dev/null && echo found`. On another system or password manager, pass `--password-command` when you run `init`.
4. **Find your provider's authserv-id (non-Gmail providers).** Gmail's authserv-id is `mx.google.com`, which is the default. For another provider, show the source of a message you received in your mail program and read the first `Authentication-Results:` header: the name before the first `;` is the authserv-id. If the header has no name there, the check cannot work with this mailbox: see [docs/troubleshooting.md](troubleshooting.md).
5. **Add the worker.** With Gmail on macOS:

   ```bash
   muse-task init my-muse --mailbox you@muse.ai --sender you@gmail.com
   ```

   When `--mailbox` or `--sender` is given, `--kind` defaults to `mail`. The login (`<login>`) is `--login` if given, else `--sender`. When it is a Gmail address (`gmail.com` or `googlemail.com`), `--smtp` defaults to `smtp.gmail.com:465`, `--imap` to `imap.gmail.com:993` and `--auth-server` to `mx.google.com`. For any other login, `init` refuses until you give all three, so that another provider's password never goes to Google. On macOS, `--password-command` defaults to `/usr/bin/security find-generic-password -s muse-pool -a <login> -w`, for any provider. Off macOS, `--password-command` is required.

   For another mail provider or system, override any default:

   ```bash
   muse-task init muse-mail --mailbox muse-worker@example.com --sender you@example.com \
     --smtp smtp.example.com:465 --imap imap.example.com:993 \
     --auth-server mx.example.com \
     --password-command 'security find-generic-password -s muse-pool-mail -w'
   ```

   `init` writes the entry, makes the folder for the task records, and prints the next steps. `--password-command` is split into words the way a shell would split it, and it is never run by a shell. `--login` and `--folder` are there when the login is not the sender, or replies come to another folder. `init` logs in to nothing: the first task's email shows whether the settings work.
6. **Expect to approve replies.** Muse's own documentation for its mail connector (checked 20 Dec 2026) says that an email from Muse Mail to a verified address needs no approval unless it attaches a file. In tests in December 2026, Muse asked before most replies, with or without files. The request shows in the Muse app, and lapses after about 30 minutes when nobody answers it. Until you approve it, the task stays `waiting`, or `claimed` if Muse said that it had started.
7. **Try one small task.** `echo 'Reply with the word pong.' | muse-task submit --instructions - --worker my-muse --title 'Setup test'`, then `muse-task wait <id>` and `muse-task fetch <id> --to DIR`. The first reply can take 20 minutes or more. If `status` says that messages failed authentication, see [docs/troubleshooting.md](troubleshooting.md).

## Security

- **Mail from your verified address is you, to Muse.** Muse takes it as a request from you, with your full authority over the account. Anyone who can send from that address can give Muse instructions, and can read what Muse sends back to it. Verify only an address that only you can use: not a shared mailbox, and not an alias that others can send from.
- **A From address can be forged.** Anyone can send an email that says it comes from your address, from a server of their own. Muse's docs do not say whether Muse Mail checks that mail from a verified address really comes from it, and we have not tested it. A domain that signs its mail with DKIM and publishes a DMARC policy of `p=reject` or `p=quarantine` tells a receiving server to refuse or set aside a message that fails the check. With `p=none`, or no policy, a forged email may reach Muse as a request from you. **Gmail's policy for `gmail.com` is `p=none`.** A forger needs your verified address and your Muse Mail address, so keep your Muse Mail address to yourself. Where that is not enough, verify an address at a domain of your own with `p=reject`, and pass its servers to `init`.
- **An app password opens the whole mailbox.** It reads and sends all of that mailbox's mail, not only Muse's. Keep it in a keychain or password manager, for `password_command` to read. `muse-task` runs the command only when it logs in, without a shell, and never prints, logs, writes or keeps the password; when the command fails, the refusal names the worker and what failed, never what the command printed. An address that you use for nothing else limits what a leaked password opens.
- **Replies are untrusted, and checked.** A message counts only when it is from the mailbox, names the task, and passes your provider's DKIM or DMARC check for the mailbox's domain. With `auth_server` set to `"none"` there is no check, and anyone who can forge the mailbox's address can write a task's result; `status` says so in a `note=` line.
- **Mail is only read.** The folder is opened read-only. An attachment is saved under a safe name in `out/`, never through a symlink, and never unpacked. No header or text of a reply is run or made into a path.
- **The connections are encrypted.** SMTP uses TLS from the start on port 465, and STARTTLS on any other port; a server that does not offer STARTTLS is refused. IMAP is over TLS only. Certificates are checked, and every connection gives up after 60 seconds.
- **A task reaches more parties.** A mail task and its input files pass through your mail provider and Muse Mail as well as Muse's servers, and stay in both mailboxes. Many providers also write your computer's public IP address into a `Received:` header of each email sent through their SMTP server, and that header reaches Muse Mail with the email. `muse-task` gives the server `[127.0.0.1]` as its name, so your computer's own name, which often holds yours, stays out of that header.
- **To cut a mail worker off,** set `"enabled": false` in the settings or remove its entry, remove your address from the verified addresses in Muse Mail settings, and revoke the app password.

See [docs/security.md](security.md) for the full threat model and Muse's terms.
