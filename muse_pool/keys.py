"""A worker's public key, checked, and the line the owner adds to `~/.ssh/authorized_keys` for it.

Nothing here reads or writes `~/.ssh`: `muse-task init` prints the line, and the owner adds it. The key comes in as text
(the worker's `.pub` file); it is never echoed back in a message, and a private key is refused.

Python 3.9 standard library only.
"""
import base64
import binascii
import hashlib
import re
import shlex

from .paths import Refused

KEY_TYPE = "ssh-ed25519"
BLOB_PREFIX = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"      # the key type, then the 32-byte key
BLOB_LENGTH = len(BLOB_PREFIX) + 32
MAX_KEY_INPUT = 8192
COMMENT_RE = re.compile(r"[A-Za-z0-9._@-]{1,100}")


def parse_public_key(text, worker, today):
    """(base64 of the key, comment, fingerprint) for exactly one `ssh-ed25519` public key. Else Refused.

    The comment is the worker's own when it starts with the worker's name and has only safe characters; otherwise it is
    `<worker>-<today>`, so that a stranger's text never lands in `authorized_keys`.
    """
    if "PRIVATE KEY" in text:
        raise Refused("that is a private key: never give one to anyone. Give the public key (the .pub file)")
    lines = [line.strip() for line in text.replace("\r", "").split("\n") if line.strip()]
    if not lines:
        raise Refused("no public key was given")
    if len(lines) != 1:
        raise Refused("give exactly one public key, on one line")
    fields = lines[0].split(None, 2)
    if len(fields) < 2 or fields[0] != KEY_TYPE:
        raise Refused(f"expected one line `{KEY_TYPE} <key> [comment]`: only {KEY_TYPE} keys, with no options before them")
    try:
        blob = base64.b64decode(fields[1], validate=True)
    except (binascii.Error, ValueError):
        raise Refused("the key is not valid base64") from None
    if len(blob) != BLOB_LENGTH or not blob.startswith(BLOB_PREFIX):
        raise Refused(f"the key is not a {KEY_TYPE} public key")
    comment = fields[2].strip() if len(fields) == 3 else ""
    if not (COMMENT_RE.fullmatch(comment) and comment.startswith(worker)):
        comment = f"{worker}-{today}"
    return fields[1], comment, fingerprint(blob)


def fingerprint(blob):
    """The SHA256 fingerprint `ssh-keygen -l` shows."""
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")


def authorized_line(worker, gate_path, key, comment, config_path=None):
    """The line for `~/.ssh/authorized_keys`: this key can run the gate for this worker, and nothing else.

    `restrict` turns off the shell's extras (no pty, no forwarding, no agent, no X11, no rc file), and `command=` makes
    sshd run only the gate, whatever the key's owner asks for. When the pool's settings are not in the default place,
    the command sets `MUSE_POOL_CONFIG`, because sshd starts a forced command with a clean environment.
    """
    command = shlex.quote(str(gate_path)) + " " + worker
    if config_path:
        command = "env MUSE_POOL_CONFIG=" + shlex.quote(str(config_path)) + " " + command
    if '"' in command or "\\" in command or any(ord(char) < 32 or ord(char) == 127 for char in command):
        raise Refused("the gate's path (or the settings path) has a character that cannot go inside an authorized_keys option")
    return f'restrict,command="{command}" {KEY_TYPE} {key} {comment}'
