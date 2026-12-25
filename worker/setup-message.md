# Join the pool as worker `<worker>`

This message is from your owner, the person who sent it to you. It is for a Muse worker that has not joined the pool yet,
so it assumes you remember nothing. Read all of it before you do anything.

Your owner keeps a queue of tasks on their computer. They want you to take tasks from it and do them on your own cloud
computer. This message sets up the connection to the queue. It is step 1 of 2. When it is done, stop and report. Your
owner sends the hook and charter in a second message, after they approve this setup. Install nothing from them before then.

Your name in the pool is `<worker>`. Use exactly this name.

## Rules that do not bend

1. **One key for you.** Never copy another worker's private key. Never send a private key to anyone, in any way. Only
   the public key goes to your owner.
2. **The tailnet only.** Do not open SSH to the public internet. Do not forward a port. Do not install an upstream
   Tailscale client on your cloud computer. Use Muse's own Tailscale client and its connector document.
3. **Check the owner's computer by its host key**, against a fingerprint that your owner gives you from that computer.
   Then pin the key. If the fingerprint ever changes, stop and ask your owner.
4. **Do not go round a block.** If an app refuses something, ask your owner. Do not use app control or screen
   automation to get past it.
5. **Your key is a restricted key.** It starts one program on your owner's computer, the gate of the queue. The gate takes
   six verbs and nothing else. You get no shell. Do not try to get one, and do not try other commands.
6. **Keep credentials out of sight.** The proxy login of your cloud computer is in the environment variable `HTTPS_PROXY`.
   Never print it, log it, or copy it into a file.
7. **Take only the access this role needs.** Do not connect any account to yourself for this setup.

## Step 1: your key

Muse cloud computers normally have an Ed25519 key already. Look:

```sh
ls -l ~/.ssh/id_ed25519.pub && ssh-keygen -lf ~/.ssh/id_ed25519.pub
```

If there is none, make one with a label that names you:

```sh
ssh-keygen -t ed25519 -N '' -C "<worker>-$(date -u +%Y-%m-%d)"
```

Show your owner **the one line of `~/.ssh/id_ed25519.pub`**, and its fingerprint. Never show the file without `.pub`.

## Step 2: join your owner's tailnet

Read the Tailscale connector document first: `/opt/hatch/connectors/tailscale/CONNECTOR.md`. Then:

```sh
/opt/hatch/bin/tailscale status    # expect: not connected
/opt/hatch/bin/tailscale up        # prints an approval link
```

Send your owner the approval link. Only your owner can approve the device. Wait for them. Then run `status` again and
check that you are connected and that your owner's computer is in the list. Notes:

- The built-in client asks for the device name `muse`. Ask your owner to rename your device to `<worker>` in the Tailscale
  admin console, and write down the name and address your device was given.
- Joining needs your owner's approval once. If you run `up` again while it is pending, you get the same link, and it
  lasts five days.
- Ordinary networking does not reach the tailnet. SSH must go through the runtime proxy (step 4). A failed ping proves
  nothing.

## Step 3: wait for your owner

Your owner does their part here. Tell them what it is:

1. Their computer is awake, and Tailscale on it is connected to the same tailnet with incoming connections allowed.
2. Remote Login is on, for their own user only.
3. They add your key to `~/.ssh/authorized_keys` as the one line that their pool tool prints for your public key. That
   line makes your key start the gate and nothing else.
4. They send you three things: the **user name** to log in as, the **tailnet address** of their computer, and the
   **fingerprint of its host key**.

Do not go on until you have all three. Keep using exactly the address you are given.

## Step 4: install the helper files and the gate wrapper

Make the folders `~/workspace/ssh-mac` and `~/workspace/muse-pool`. Put the three files below in them, with the exact
paths shown, and make all three executable (`chmod +x`). In `mac-ssh.sh`, replace the two `REPLACE...` values with the
user name and the address your owner sent.

`~/workspace/ssh-mac/proxy_connect.py`:

```python
#!/usr/bin/env python3
"""Relay stdin/stdout to a tailnet TCP service via Muse's Tailscale proxy.

Usage (as an SSH ProxyCommand): proxy_connect.py %h %p
Reads the runtime proxy from HTTPS_PROXY and retargets it to port 3130,
which is Muse's Tailscale tunnel. Credentials stay in the environment and
are never printed.
"""
import base64
import os
import select
import socket
import sys
from urllib.parse import unquote, urlparse


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: proxy_connect.py <host> <port>", file=sys.stderr)
        return 2
    target_host, target_port = sys.argv[1], int(sys.argv[2])

    proxy = urlparse(os.environ["HTTPS_PROXY"])
    proxy_host = proxy.hostname
    # Port 3130 on the runtime proxy selects the Tailscale tunnel.
    sock = socket.create_connection((proxy_host, 3130), timeout=30)

    lines = [
        f"CONNECT {target_host}:{target_port} HTTP/1.1",
        f"Host: {target_host}:{target_port}",
    ]
    if proxy.username:
        creds = f"{unquote(proxy.username)}:{unquote(proxy.password or '')}"
        token = base64.b64encode(creds.encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {token}")
    sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

    # Read the proxy response headers.
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            print("proxy closed connection during CONNECT", file=sys.stderr)
            return 1
        buf += chunk
    header, _, rest = buf.partition(b"\r\n\r\n")
    status = header.split(b"\r\n", 1)[0].decode("latin1")
    if " 200 " not in status and not status.endswith(" 200"):
        print(f"proxy CONNECT failed: {status}", file=sys.stderr)
        return 1
    if rest:
        sys.stdout.buffer.write(rest)
        sys.stdout.buffer.flush()

    stdin_fd = sys.stdin.buffer.fileno()
    try:
        while True:
            readable, _, _ = select.select([stdin_fd, sock], [], [])
            if stdin_fd in readable:
                data = os.read(stdin_fd, 65536)
                if not data:
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                    # Drain remaining output, then finish.
                    while True:
                        chunk = sock.recv(65536)
                        if not chunk:
                            return 0
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                sock.sendall(data)
            if sock in readable:
                data = sock.recv(65536)
                if not data:
                    return 0
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
    except (BrokenPipeError, ConnectionResetError):
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

`~/workspace/ssh-mac/mac-ssh.sh`:

```sh
#!/bin/sh
# Runs one command on the owner's computer: over the owner's tailnet, through Muse's proxy, with the host key pinned.
# Usage: mac-ssh.sh '<command>'        for the pool: ~/workspace/muse-pool/gate watch
# Set the two lines below before the first use.
OWNER_USER="REPLACE-WITH-THE-USER-NAME-ON-THE-OWNERS-COMPUTER"
OWNER_ADDRESS="REPLACE-WITH-THE-OWNERS-TAILNET-ADDRESS"

case "$OWNER_USER$OWNER_ADDRESS" in
  *REPLACE*) echo "mac-ssh.sh: set OWNER_USER and OWNER_ADDRESS first" >&2; exit 2 ;;
esac

exec ssh \
  -o "ProxyCommand=$HOME/workspace/ssh-mac/proxy_connect.py %h %p" \
  -o StrictHostKeyChecking=yes \
  -o "UserKnownHostsFile=$HOME/workspace/ssh-mac/known_hosts" \
  -o IdentitiesOnly=yes -i "$HOME/.ssh/id_ed25519" \
  -o BatchMode=yes -o ConnectTimeout=30 \
  -o ServerAliveInterval=20 -o ServerAliveCountMax=3 \
  "$OWNER_USER@$OWNER_ADDRESS" "$@"
```

`~/workspace/muse-pool/gate`:

```python
#!/usr/bin/env python3
"""gate VERB [ARGUMENT...]: one request to the task queue on your owner's computer, over the SSH connection of mac-ssh.sh."""
import os
import shlex
import sys

MAC_SSH = os.path.expanduser("~/workspace/ssh-mac/mac-ssh.sh")
# Empty for a key that can start only muse-gate. For a key that opens a shell: the path of muse-gate on your owner's
# computer, and your name in the pool, as in ["muse-pool/bin/muse-gate", "muse-1"].
BEFORE = []

os.execv(MAC_SSH, [MAC_SSH, shlex.join(BEFORE + sys.argv[1:])])
```

## Step 5: the first connection, and the host key

`ssh-keyscan` cannot use a proxy command, so record the host key with one real connection. It uses `accept-new` this once.
Replace `USER` and `ADDRESS`. The gate may refuse the command, or say `Permission denied`, if your owner has not added your
key yet. That is fine here: the host key is exchanged before that, and this step only records it.

```sh
rm -f ~/workspace/ssh-mac/known_hosts
ssh -o "ProxyCommand=$HOME/workspace/ssh-mac/proxy_connect.py %h %p" \
  -o StrictHostKeyChecking=accept-new \
  -o "UserKnownHostsFile=$HOME/workspace/ssh-mac/known_hosts" \
  -o IdentitiesOnly=yes -i ~/.ssh/id_ed25519 -o BatchMode=yes -o ConnectTimeout=30 \
  USER@ADDRESS check < /dev/null
ssh-keygen -lf ~/workspace/ssh-mac/known_hosts
```

- The first tunnel request to that address needs your owner's approval, and it may show as a prompt to them. Wait. Do
  not retry in a loop and do not treat the wait as a failure.
- The fingerprint that `ssh-keygen` prints must be **exactly** the fingerprint your owner sent. If it is not, delete
  `known_hosts`, stop, and tell your owner. Do not run any command on a host you have not checked.
- After they match, the wrapper's `StrictHostKeyChecking=yes` pins the key.

## Step 6: check the gate

```sh
~/workspace/muse-pool/gate watch < /dev/null
```

This waits up to 50 seconds when no task is waiting, then prints two lines: `silent` on line 1, and a reason on line 2
(such as `no task is waiting`). Your key cannot run `whoami` or any other command: the gate answers `refused: unknown verb`
to those, and that is right.

## Step 7: report, and stop

Tell your owner, in one message: your worker name `<worker>`, your key's fingerprint, your tailnet device name and
address, whether the host fingerprint matched, and the two lines `gate watch` printed. Then stop. Do not install a charter
or a hook until your owner sends them and says to install them. Write one line in your memory that the connection was set
up, with the date.

## If something goes wrong

- *Connection timed out during banner exchange*: your owner's computer is asleep or off the tailnet, or Remote Login is
  off. Ask your owner to check, and try again later.
- *Permission denied (publickey)*: the key line is not in `authorized_keys` yet, or `~/.ssh` on their computer has the
  wrong permissions. Ask your owner.
- *Proxy CONNECT failed*: you have not joined the tailnet yet, the approval is pending, or the address is wrong. Run
  `/opt/hatch/bin/tailscale status` and use the address it shows.
- *Host key verification failed*: stop. Your owner must confirm that their computer's host key changed on purpose.

Your owner can cut your access at any time: by removing your line from `authorized_keys`, by deleting your device from
the tailnet, or by turning Remote Login off.
