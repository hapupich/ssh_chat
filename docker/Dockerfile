# SSH CHAT — messenger container
#
# One container runs OpenSSH (the only exposed surface). Every accepted
# connection is forced into the Python messenger via ForceCommand; there
# is no shell access whatsoever.

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-server openssh-client \
    && rm -rf /var/lib/apt/lists/*

# The single system account every visitor logs into. Empty password +
# PermitEmptyPasswords lets the SSH "none" auth succeed, so clients get
# no password prompt at all. The shell is only used by sshd to exec the
# ForceCommand — users can never reach it interactively.
RUN useradd --create-home --shell /bin/sh chat && passwd -d chat

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN chmod 755 docker/entrypoint.sh docker/run_messenger.sh \
    && mkdir -p /run/sshd /etc/ssh/keys /etc/messenger /var/log/messenger \
    && chown chat:chat /var/log/messenger

EXPOSE 2222

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD ssh-keyscan -p 2222 -T 3 localhost >/dev/null 2>&1 || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
