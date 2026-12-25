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
