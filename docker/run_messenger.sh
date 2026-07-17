#!/bin/sh
# ForceCommand target: this is the ONLY thing an SSH session can run.
# sshd starts forced commands with a scrubbed environment, so we restore
# the app configuration snapshot written by entrypoint.sh first.
set -eu

if [ -f /etc/messenger/env ]; then
    set -a
    . /etc/messenger/env
    set +a
fi

export LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONUNBUFFERED=1
cd /app
exec python -m server.app
