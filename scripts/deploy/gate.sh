#!/bin/sh
set -eu
[ "${SSH_ORIGINAL_COMMAND:-}" = "caitong-release" ] || { echo "Only caitong-release is allowed" >&2; exit 1; }
exec /usr/bin/sudo -n /usr/local/libexec/caitong/receive.py
