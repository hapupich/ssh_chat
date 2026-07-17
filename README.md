# SSH CHAT

A terminal messenger that lives entirely inside an SSH session. No app to
install, no web page, no TLS certificates — the only client anyone needs is
`ssh`.

```
  ███████╗███████╗██╗  ██╗   ██████╗██╗  ██╗ █████╗ ████████╗
  ██╔════╝██╔════╝██║  ██║  ██╔════╝██║  ██║██╔══██╗╚══██╔══╝
  ███████╗███████╗███████║  ██║     ███████║███████║   ██║
  ╚════██║╚════██║██╔══██║  ██║     ██╔══██║██╔══██║   ██║
  ███████║███████║██║  ██║  ╚██████╗██║  ██║██║  ██║   ██║
  ╚══════╝╚══════╝╚═╝  ╚═╝   ╚═════╝╚═╝  ╚═╝╚═╝  ╚═╝   ╚═╝
                                          hello, friend.
```

```
ssh chat@chat.example.com
```

…and you're in. OpenSSH's `ForceCommand` drops every connection straight
into the Python application — the Linux shell is never reachable. Register,
log in, and message other users in real time.

## How it works

```
┌──────────┐   ssh    ┌──────────────────────────── container ─┐
│ any ssh  │ ───────► │ sshd :2222                              │
│ client   │          │   └─ ForceCommand ─► python -m server.app  (1 process
└──────────┘          │                          │               per session)
                      │        SQLAlchemy async  │  LISTEN/NOTIFY
                      │                          ▼               │
                      └──────────────► PostgreSQL ◄──────────────┘
```

* **One process per SSH session.** sshd authenticates the transport and
  execs the messenger on the session's PTY.
* **Real-time without polling.** Every session holds a PostgreSQL
  `LISTEN chat_events` connection; messages, presence changes and typing
  indicators are fanned out with `pg_notify` and appear instantly.
* **Application-level accounts.** The SSH login is a single anonymous
  system account (`chat`, empty password — the SSH "none" auth succeeds so
  there is no password prompt). Identity comes from `/register` /
  `/login` inside the app, with bcrypt-hashed passwords.

### Tech stack

Python 3.12 · asyncio · PostgreSQL · SQLAlchemy 2.x · Alembic · Rich ·
bcrypt · OpenSSH · Docker Compose. (Textual was considered but not used:
the app runs directly on a raw PTY under `ForceCommand`, where a
hand-rolled Rich renderer with an IRC-style prompt is smaller, more robust
and easier to harden.)

## Project layout

```
server/
    app.py           # entrypoint & session orchestration
    config.py        # .env-driven settings
    database.py      # async engine / unit-of-work sessions
    models.py        # Users, Messages, Sessions, BlockedUsers
    auth.py          # bcrypt auth, registration, rate limiting
    sessions.py      # presence / session tracking
    messaging.py     # private message persistence + LISTEN/NOTIFY event bus
    commands.py      # /slash command router (private)
    group_models.py  # Groups, GroupChannels, GroupMembers, GroupMessages
    group_service.py # group logic: roles, permissions, real-time fan-out
    group_commands.py# /group-* command handlers
    terminal_ui.py   # raw-PTY Rich UI, themes, line editor
    logger.py        # per-channel log files
    create_admin.py  # bootstrap admin from env
    maintenance.py   # stale-session cleanup at boot
    wait_for_db.py   # startup DB wait
alembic/             # async migration env + versions/
docker/              # Dockerfile, compose, sshd_config, entrypoint
deploy/              # systemd unit, host-sshd + authorized_keys examples
```

## Installation (Docker — recommended)

Requirements: Docker with the compose plugin. Nothing else.

```bash
git clone <this repo> ssh-chat && cd ssh-chat

# 1. Configure
cp .env.example .env
$EDITOR .env          # set POSTGRES_PASSWORD and ADMIN_PASSWORD at minimum

# 2. Build & run
docker compose -f docker/docker-compose.yml --env-file .env up -d --build

# 3. Connect
ssh -p 2222 chat@localhost
```

On first boot the entrypoint generates persistent SSH host keys, waits for
PostgreSQL, runs `alembic upgrade head`, closes stale sessions and creates
the admin account from `ADMIN_USERNAME` / `ADMIN_PASSWORD`.

### Making `ssh chat.example.com` work with zero flags

Publish port 22 instead (set `SSH_PORT=22` in `.env` — move the host's own
sshd first) and give users a one-time client config entry:

```
# ~/.ssh/config on the *client*
Host chat.example.com
    User chat
    Port 2222        # omit if you published port 22
```

After that, `ssh chat.example.com` is all anyone types. (Plain OpenSSH has
no way to accept arbitrary usernames for a single account, so the shared
`chat` user + client config is the canonical pattern for services like
this.)

## Using the messenger

```
auth ❯ /register            # username, display name, password
auth ❯ /login elliot
```

After login:

```
╔══════════════════ SSH CHAT ══════════════════╗
║ Elliot @elliot            ● online: 17  ✉ 3 ║
╚═════════════════ /help for commands ═════════╝
```

| Command | Description |
|---|---|
| `/users` | user directory: ● online / ○ offline, display name, last seen |
| `/search <q>` | search users by username or display name |
| `/msg <user> <text>` | send a private message |
| `/msg <user>` | open a conversation — plain lines then go to that user |
| `/reply <text>` | reply to the last person who messaged you |
| `/leave` | leave the current conversation |
| `/history <user> [n]` | last *n* messages; `✓` sent, `✓✓` delivered, green `✓✓` read |
| `/me`, `/whoami` | profile / identity & session info |
| `/settings` | view settings; `theme dark|matrix|amber|mono`, `name …`, `password` |
| `/change-password` | change password (bcrypt) |
| `/block`, `/unblock` | refuse delivery from a user |
| `/mute`, `/unmute` | store but hide a user's live messages |
| `/blocks` | list blocks & mutes |
| `/broadcast <text>` | admin: message everyone |
| `/clear`, `/ping`, `/version` | housekeeping |
| `/logout`, `/quit` | leave |

Extras: unread counters at login ("while you were away"), presence
join/leave notices, typing indicator next to the prompt, terminal bell on
new messages, per-user color themes, delivery/read receipts.
Keys: `Ctrl+U` clear line · `Ctrl+L` redraw · `Ctrl+C`/`Ctrl+D` disconnect.

## Group chats

Discord/Telegram-style group conversations, kept fully separate from the
1:1 code ([group_models.py](server/group_models.py),
[group_service.py](server/group_service.py),
[group_commands.py](server/group_commands.py)) and delivered over the same
PostgreSQL `LISTEN/NOTIFY` bus — instant, no polling.

| Command | Description |
|---|---|
| `/group-create <name> [desc]` | create a group (you become owner); ships with `#general` |
| `/group-list` (`/groups`) | your groups with role, member count, unread & `@you` counters |
| `/group-info <group>` | details: owner, your role, channels, unread |
| `/group-members <group>` | roster with presence and roles |
| `/g <group>[#channel] [text]` | open the group view, or send in one line |
| `/group-message <group> <text>` | send without switching context |
| `/group-history <group> [n]` | recent messages (time · user · message) |
| `/group-search <text>` | search **inside the open group** only |
| `/group-invite <group> <user>` | add a member (owner/admin) |
| `/group-join <group>` | join a public group |
| `/group-leave <group>` | leave a group |
| `/group-kick <group> <user>` | remove a member (owner: anyone; admin: members) |
| `/group-promote` / `/group-demote` | grant/revoke admin (owner only) |
| `/group-rename`, `/group-delete` | owner only |
| `/group-mute`, `/group-unmute` | silence/unsilence live group messages |
| `/group-channels <group>` | list channels |
| `/group-channel-create <group> <name>` | add a channel (owner/admin) |

Opening a group renders the header, live online roster and recent history;
plain lines then post there (`/leave` closes the view without leaving the
group). `@username` mentions highlight the message, ring the bell and bump
a mention counter; on reconnect you see *N unread* (and `@you ×k`) per
group. **Roles:** owner (delete/rename/roles/kick-anyone), admin
(invite/kick-members/mute), member (send/leave). **Isolation:** every
read and write verifies membership first, and each session filters live
events against a membership cache — non-members never see group content.

**Channels & future voice/video:** every group has text channels
(address them as `group#channel`). Channels carry a `kind` column
(`text`/`voice`/`video`), so adding real-time audio/video later is a new
channel kind plus a transport service — **no schema change required**.

## Database & migrations

Schema is managed by Alembic and applied automatically at container start.
Manual control:

```bash
# inside the container
docker compose -f docker/docker-compose.yml exec messenger alembic upgrade head
docker compose -f docker/docker-compose.yml exec messenger alembic history

# create a new migration during development (local venv)
pip install -r requirements.txt
alembic revision --autogenerate -m "add something"
```

Tables: `users` (UUID, username, display name, bcrypt hash, admin flag,
theme, lockout counters, created/last-seen), `messages` (UUID, sender,
recipient — NULL = broadcast, body, created/delivered/read timestamps),
`sessions` (per-connection rows powering presence), `blocked_users`
(block/mute pairs). Group chat (migration `0002`): `groups`,
`group_channels` (with a `kind` column for future voice/video),
`group_members` (composite PK, role, muted, `last_read_message_id`) and
`group_messages` (soft-deletable, per-channel).

## Creating users

* Regular users self-register with `/register` over SSH.
* The admin comes from `.env` (`ADMIN_USERNAME`/`ADMIN_PASSWORD`) and is
  created/promoted at every container start:

```bash
docker compose -f docker/docker-compose.yml exec messenger python -m server.create_admin
```

## SSH integration in detail

The container ships a hardened [sshd_config](docker/sshd_config). The load-bearing lines:

```
AllowUsers chat                     # the only system account
PermitEmptyPasswords yes            # 'none' auth succeeds → no prompt
ForceCommand /app/docker/run_messenger.sh   # the messenger IS the shell
DisableForwarding yes               # no tunnels, no agent, no X11
PermitUserEnvironment no
# no Subsystem line → no SFTP/SCP
```

`ForceCommand` overrides anything the client asks to execute, so
`ssh chat@host bash`, SFTP and port-forwarding all fail — the messenger is
the only reachable code path. sshd scrubs the environment before running
forced commands, so [entrypoint.sh](docker/entrypoint.sh) snapshots the
container's configuration into `/etc/messenger/env`, which
[run_messenger.sh](docker/run_messenger.sh) re-sources before exec'ing
`python -m server.app`.

* **Key-based entry instead of open access:** see
  [deploy/authorized_keys.example](deploy/authorized_keys.example) — per-key
  `command=` plus `no-*` options, with password auth turned off.
* **Running under the host's own sshd** (no container sshd): see
  [deploy/host-sshd_config.example](deploy/host-sshd_config.example) — a
  `Match User chat` block with the same hardening.
* **systemd:** [deploy/ssh-chat.service](deploy/ssh-chat.service) starts the
  compose stack at boot.

## Configuration

Everything is in `.env` (see [.env.example](.env.example)): PostgreSQL
credentials or a full `DATABASE_URL`, published `SSH_PORT`, `LOG_DIR`,
`MAX_MESSAGE_LENGTH`, `HISTORY_PAGE_SIZE`, login rate limits
(`LOGIN_MAX_ATTEMPTS`, `LOGIN_LOCK_MINUTES`), `DEFAULT_THEME`
(`dark`/`matrix`/`amber`/`mono`) and the bootstrap admin credentials.

## Security model

* Transport encryption, host authentication: **OpenSSH**.
* Application auth: **bcrypt** (cost 12, hashed off the event loop); a
  decoy hash is verified for unknown usernames to equalise timing.
* Rate limiting: account locks for `LOGIN_LOCK_MINUTES` after
  `LOGIN_MAX_ATTEMPTS` failures (persisted in the DB), and each SSH
  connection is dropped after the same number of failures.
* SQL injection: impossible by construction — 100 % SQLAlchemy ORM with
  bound parameters, no string-built SQL.
* Terminal injection: all user-supplied text is stripped of control
  characters and escape sequences before storage and rendering; Rich
  markup is escaped; client keyboard escape sequences are swallowed by the
  line editor.
* UUIDv4 primary keys everywhere; the messenger container exposes only
  port 2222; PostgreSQL is not published to the host.

## Logging

Four separate files in `LOG_DIR` (a named volume):

```
auth.log          # registrations, logins, lockouts, password changes
connections.log   # session open/close, presence
messages.log      # message ids and routing metadata (never bodies)
errors.log        # stack traces
```

```bash
docker compose -f docker/docker-compose.yml exec messenger tail -f /var/log/messenger/auth.log
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Connection refused` | Container running? `docker compose ps`. Port collision with host sshd → change `SSH_PORT`. |
| Asked for a password at SSH level | Just press Enter (empty password), or check `PermitEmptyPasswords yes` survived your edits. The app's own login happens after connect. |
| `Permission denied (publickey)` | Your client may disable password/none auth: `ssh -o PreferredAuthentications=none,password chat@host`. |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | You deleted the `hostkeys` volume; clients must `ssh-keygen -R '[host]:2222'`. Keep the volume to keep the fingerprint. |
| Garbled box characters | Use a UTF-8 terminal (`echo $LANG`). The server side already forces `C.UTF-8`. |
| `ssh-chat is interactive only` message | You ran `ssh host somecommand` (no PTY). Connect plainly: `ssh -p 2222 chat@host`. |
| Migrations fail at boot | `docker compose logs messenger` — usually a wrong `POSTGRES_*`/`DATABASE_URL`. The entrypoint waits up to 60 s for the DB. |
| Locked out (rate limit) | Wait `LOGIN_LOCK_MINUTES`, or clear it in SQL: `docker compose exec postgres psql -U messenger -c "UPDATE users SET locked_until=NULL, failed_logins=0 WHERE username='elliot';"` |

## Development without Docker

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env       # point POSTGRES_HOST at a local postgres
alembic upgrade head
python -m server.app       # run in a real terminal
```

---

*Control is an illusion — but your messages are at least encrypted in
transit.*
