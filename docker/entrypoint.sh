#!/bin/sh
# Container entrypoint:
#   1. generate persistent SSH host keys (first boot only)
#   2. snapshot the container environment for forced-command sessions
#      (sshd wipes the environment before running the ForceCommand)
#   3. wait for PostgreSQL, run migrations, cleanup, bootstrap admin
#   4. exec sshd in the foreground
set -eu

echo "[entrypoint] ssh-chat starting"

mkdir -p /run/sshd /etc/ssh/keys /etc/messenger /var/log/messenger
chown chat:chat /var/log/messenger

# --- 1. host keys ------------------------------------------------------
if [ ! -f /etc/ssh/keys/ssh_host_ed25519_key ]; then
    echo "[entrypoint] generating ed25519 host key"
    ssh-keygen -q -t ed25519 -f /etc/ssh/keys/ssh_host_ed25519_key -N ""
fi
if [ ! -f /etc/ssh/keys/ssh_host_rsa_key ]; then
    echo "[entrypoint] generating rsa host key"
    ssh-keygen -q -t rsa -b 4096 -f /etc/ssh/keys/ssh_host_rsa_key -N ""
fi
chmod 600 /etc/ssh/keys/ssh_host_*_key
chmod 644 /etc/ssh/keys/ssh_host_*_key.pub

# --- 2. environment snapshot for SSH sessions ---------------------------
# Values are single-quoted (with embedded quotes escaped) so passwords
# containing spaces or symbols survive the round-trip through `sh`.
: > /etc/messenger/env
for var in DATABASE_URL POSTGRES_HOST POSTGRES_PORT POSTGRES_DB POSTGRES_USER \
           POSTGRES_PASSWORD LOG_DIR MAX_MESSAGE_LENGTH HISTORY_PAGE_SIZE \
           LOGIN_MAX_ATTEMPTS LOGIN_LOCK_MINUTES DEFAULT_THEME SSH_PORT; do
    eval "value=\${$var:-}"
    if [ -n "$value" ]; then
        escaped=$(printf '%s' "$value" | sed "s/'/'\\\\''/g")
        printf "%s='%s'\n" "$var" "$escaped" >> /etc/messenger/env
    fi
done
chown root:chat /etc/messenger/env
chmod 640 /etc/messenger/env

# --- 3. database ---------------------------------------------------------
echo "[entrypoint] waiting for postgres"
python -m server.wait_for_db

echo "[entrypoint] running migrations"
alembic upgrade head

echo "[entrypoint] closing stale sessions"
python -m server.maintenance

echo "[entrypoint] ensuring admin account"
python -m server.create_admin

# The bootstrap steps above run as root and create root-owned log files.
# SSH sessions run as the unprivileged 'chat' user and must be able to
# append to those same files, so hand ownership of the whole log tree to
# 'chat' before we start accepting connections. Without this the session
# loggers silently fall back to NullHandler and every traceback is lost.
chown -R chat:chat /var/log/messenger

# --- 4. sshd -------------------------------------------------------------
echo "[entrypoint] sshd listening on :2222 — ssh chat@<host> to join"
exec /usr/sbin/sshd -D -e -f /app/docker/sshd_config
