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
