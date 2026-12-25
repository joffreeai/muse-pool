#!/usr/bin/env bash
# Muse runs this every minute. It asks the owner's computer whether a task is ready, and wakes Muse only when one is.
# With the question goes what `subscription-status status` prints, so that the owner sees how much allowance is left.
# Everything else is decided on the owner's computer, so this script should not need to change.
set -u
source "$HATCH_HOOK_RUNTIME"

if [ "${HATCH_HOOK_DRY_RUN:-0}" = "1" ]; then
  silent "dry run: nothing was asked" '{}'
  exit 0
fi

allowance="$(timeout 20 subscription-status status 2>/dev/null)"
# Exit code 0 means that the whole answer came. A connection that breaks gives another code.
answer="$(timeout 120 "$HOME/workspace/muse-pool/gate" watch 2>/dev/null <<< "$allowance")" || answer=""

case "$answer" in
  "wake: "?*)   wake "${answer#wake: }" '{}' ;;
  "silent: "?*) silent "${answer#silent: }" '{}' ;;
  *)            silent "no answer from the owner's computer" '{}' ;;
esac
