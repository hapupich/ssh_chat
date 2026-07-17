"""Application entrypoint.

One process per SSH connection (spawned by sshd's ForceCommand). The
process owns the PTY, one small SQLAlchemy pool, and one LISTEN/NOTIFY
connection. Messages from other sessions arrive as PostgreSQL
notifications and are rendered instantly — no polling anywhere.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from rich.markup import escape
from rich.text import Text

from server.auth import AuthError, AuthService
from server.commands import CommandRouter, LogoutRequested, QuitRequested
from server.config import Settings
from server.database import Database
from server.logger import get_logger, setup_logging
from server.messaging import EventBus, MessageService, sanitize_text
from server.models import User, utcnow
from server.sessions import PresenceService
from server.terminal_ui import TerminalUI, fmt_ts
from server.messaging import parse_ts
from server.group_service import GroupService, GroupMessageRow


@dataclass
class ActiveGroup:
    """The group/channel currently open in the terminal (Discord-style view)."""

    group_id: uuid.UUID
    name: str
    channel_name: str

    @property
    def ref(self) -> str:
        return f"{self.name}#{self.channel_name}"


@dataclass
class SessionState:
    """Mutable per-connection state."""

    user: User | None = None
    session_id: uuid.UUID | None = None
    conversation: tuple[str, uuid.UUID] | None = None  # (username, user_id)
    last_from: str | None = None
    online: int = 0
    remote_addr: str | None = None
    connected_at: datetime = field(default_factory=utcnow)
    blocked_ids: set[uuid.UUID] = field(default_factory=set)
    muted_ids: set[uuid.UUID] = field(default_factory=set)
    # --- group chat ---
    group_ids: set[uuid.UUID] = field(default_factory=set)  # membership (event filter)
    muted_group_ids: set[uuid.UUID] = field(default_factory=set)
    active_group: ActiveGroup | None = None
    group_mentions: int = 0  # live @mentions this session


def _remote_addr() -> str | None:
    """Client address as reported by sshd."""
    for var in ("SSH_CONNECTION", "SSH_CLIENT"):
        value = os.environ.get(var, "")
        if value:
            return value.split()[0][:64]
    return None


class ChatApp:
    def __init__(self, settings: Settings, db: Database, ui: TerminalUI) -> None:
        self.settings = settings
        self.db = db
        self.ui = ui
        self.auth = AuthService(db, settings)
        self.presence = PresenceService(db)
        self.bus = EventBus(settings.asyncpg_dsn, self._on_event)
        self.messages = MessageService(db, self.bus, settings)
        self.groups = GroupService(db, self.bus, settings)
        self.router = CommandRouter(self)
        self.state = SessionState(remote_addr=_remote_addr())
        self._conn_log = get_logger("connections")
        self._err_log = get_logger("errors")
        self._last_typing_sent = 0.0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def run(self) -> None:
        self.ui.start()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            try:
                loop.add_signal_handler(sig, self.ui._push_eof)
            except (NotImplementedError, ValueError):
                pass

        self._conn_log.info("connection open addr=%s", self.state.remote_addr or "?")
        try:
            await self.bus.start()
            self.ui.banner()
            # One persistent loop for the lifetime of the SSH connection:
            #     auth screen -> main loop -> (/logout) -> auth screen -> …
            # Only an SSH disconnect (EOFError) or /quit may leave it. An
            # unexpected exception in either phase is logged and drops the
            # user back to the auth screen — it must never kill the session.
            while True:
                try:
                    user = await self._auth_phase()
                    await self._main_phase(user)  # returns on /logout
                    self.ui.info("logged out — /login to sign back in")
                except (EOFError, QuitRequested):
                    raise
                except Exception:
                    self._err_log.exception("session phase crashed")
                    self.ui.error("internal error — it has been logged; please sign in again")
        except (EOFError, QuitRequested):
            pass
        except Exception:
            self._err_log.exception("unhandled error in session")
        finally:
            await self._close_live_session()
            await self.bus.stop()
            await self.db.dispose()
            self.ui.stop()
            self._conn_log.info("connection closed addr=%s", self.state.remote_addr or "?")

    async def _close_live_session(self) -> None:
        state = self.state
        if state.session_id is None or state.user is None:
            return
        try:
            went_offline = await self.presence.close_session(state.session_id)
            if went_offline:
                await self.bus.publish(
                    {
                        "t": "presence",
                        "user_id": str(state.user.id),
                        "username": state.user.username,
                        "display": state.user.display_name,
                        "online": False,
                    }
                )
        except Exception:
            self._err_log.exception("failed to close session")
        state.session_id = None

    # ------------------------------------------------------------------
    # Auth phase
    # ------------------------------------------------------------------

    async def _auth_phase(self) -> User:
        ui = self.ui
        t = ui.theme
        ui.info(
            "sign in with [bold]/login <username>[/bold] or create an account with"
            " [bold]/register[/bold] — /help, /quit"
        )
        failures = 0
        while True:
            line = (await ui.read_line(Text.from_markup(f"[{t.prompt}]auth ❯ [/]"))).strip()
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].lower().lstrip("/")
            args = parts[1].strip() if len(parts) > 1 else ""

            try:
                if cmd == "login":
                    user = await self._do_login(args)
                    if user is not None:
                        return user
                    failures += 1
                elif cmd == "register":
                    user = await self._do_register(args)
                    if user is not None:
                        return user
                elif cmd == "help":
                    ui.info(
                        "/login <username> · /register · /version · /ping · /clear · /quit"
                    )
                elif cmd == "version":
                    await self.router.cmd_version("")
                elif cmd == "ping":
                    await self.router.cmd_ping("")
                elif cmd == "clear":
                    ui.clear()
                    ui.banner()
                elif cmd in ("quit", "exit", "q"):
                    raise QuitRequested
                else:
                    ui.error("log in first — /login, /register, /help")
            except AuthError as exc:
                ui.error(escape(str(exc)))
                if cmd == "login":
                    failures += 1

            if failures >= self.settings.login_max_attempts:
                ui.error("too many failed attempts — disconnecting")
                raise EOFError

    async def _do_login(self, args: str) -> User | None:
        ui = self.ui
        username = args or (await ui.read_line("username: ")).strip()
        if not username:
            return None
        password = await ui.read_line("password: ", password=True)
        user = await self.auth.login(username, password)
        return user

    async def _do_register(self, args: str) -> User | None:
        ui = self.ui
        username = args or (await ui.read_line("choose a username: ")).strip()
        if not username:
            return None
        display_name = (await ui.read_line("display name: ")).strip() or username
        password = await ui.read_line("password (min 8 chars): ", password=True)
        confirm = await ui.read_line("repeat password: ", password=True)
        if password != confirm:
            raise AuthError("passwords do not match")
        user = await self.auth.register(username, display_name, password)
        ui.ok(f"account created — welcome, [bold]{escape(user.display_name)}[/bold]")
        return user

    # ------------------------------------------------------------------
    # Main phase
    # ------------------------------------------------------------------

    async def _main_phase(self, user: User) -> None:
        state = self.state
        state.user = user
        state.conversation = None
        state.last_from = None
        state.connected_at = utcnow()
        state.active_group = None
        state.group_mentions = 0

        # Everything below runs under one try/finally: however this phase
        # ends (logout, disconnect, crash), the live session is closed and
        # per-login state is reset before we return to the auth screen.
        try:
            state.blocked_ids, state.muted_ids = await self.messages.blocked_and_muted_ids(
                user.id
            )
            await self.refresh_group_cache()
            self.ui.set_theme(user.theme)
            state.session_id = await self.presence.open_session(user.id, state.remote_addr)
            state.online = await self.presence.online_count()
            await self.bus.publish(
                {
                    "t": "presence",
                    "user_id": str(user.id),
                    "username": user.username,
                    "display": user.display_name,
                    "online": True,
                }
            )

            self.ui.clear()
            self.ui.banner()
            await self.show_header()
            await self._show_unread()
            self.ui.on_input_changed = self._on_input_changed
            self.ui.on_clear = lambda: asyncio.get_running_loop().create_task(self.show_header())

            while True:
                prompt = self._prompt()
                line = (await self.ui.read_line(prompt)).strip()
                if not line:
                    continue
                try:
                    if line.startswith("/"):
                        await self.router.dispatch(line)
                    elif state.active_group is not None:
                        await self.send_group_message(state.active_group.ref, line)
                    elif state.conversation is not None:
                        await self.send_message(state.conversation[0], line)
                    else:
                        self.ui.info(
                            "nothing open — [bold]/msg <user>[/bold] for a DM or "
                            "[bold]/g <group>[/bold] for a group"
                        )
                except (LogoutRequested, QuitRequested, EOFError):
                    raise
                except Exception:
                    self._err_log.exception("command failed: %r", line.split()[0])
                    self.ui.error("internal error — it has been logged")
        except LogoutRequested:
            pass
        finally:
            self.ui.on_input_changed = None
            self.ui.on_clear = None
            self.ui.set_typing(None)
            await self._close_live_session()
            state.user = None
            state.conversation = None
            state.active_group = None
            state.group_ids.clear()
            state.muted_group_ids.clear()

    def _prompt(self) -> Text:
        t = self.ui.theme
        if self.state.active_group is not None:
            ag = self.state.active_group
            return Text.from_markup(
                f"[{t.dim}]\\[#{escape(ag.name)}/{escape(ag.channel_name)}][/] "
                f"[{t.prompt}]❯ [/]"
            )
        if self.state.conversation is not None:
            return Text.from_markup(
                f"[{t.dim}]\\[{escape(self.state.conversation[0])}][/] [{t.prompt}]❯ [/]"
            )
        return Text.from_markup(f"[{t.prompt}]❯ [/]")

    async def show_header(self) -> None:
        user = self.state.user
        if user is None:
            return
        self.state.online = await self.presence.online_count()
        unread = sum(c for _, _, c in await self.messages.unread_summary(user.id))
        groups = await self.groups.list_my_groups(user)
        group_unread = sum(g.unread for g in groups)
        mentions = sum(g.mentions for g in groups) + self.state.group_mentions
        self.ui.header(
            user.username, user.display_name, self.state.online, unread,
            group_unread, mentions,
        )

    async def _show_unread(self) -> None:
        user = self.state.user
        if user is None:
            return
        t = self.ui.theme
        rows = await self.messages.unread_summary(user.id)
        groups = [g for g in await self.groups.list_my_groups(user) if g.unread]
        if not rows and not groups:
            return
        lines = Text()
        first = True
        for username, _display, count in rows:
            if not first:
                lines.append("\n")
            first = False
            lines.append("✉ ", style=t.warn)
            lines.append(username, style=f"bold {t.accent}")
            lines.append(f" — {count} unread", style=t.dim)
            lines.append(f"   /history {username}", style=t.dim)
        for g in groups:
            if not first:
                lines.append("\n")
            first = False
            lines.append("# ", style=t.primary)
            lines.append(g.name, style=f"bold {t.accent}")
            lines.append(f" — {g.unread} unread", style=t.dim)
            if g.mentions:
                lines.append(f"  @you ×{g.mentions}", style=t.error)
            lines.append(f"   /g {g.name}", style=t.dim)
        self.ui.panel(lines, title="WHILE YOU WERE AWAY")

    # ------------------------------------------------------------------
    # Messaging helpers
    # ------------------------------------------------------------------

    async def send_message(self, username: str, body: str) -> None:
        user = self.state.user
        assert user is not None
        message = await self.messages.send_private(user, username, body)
        t = self.ui.theme
        line = Text()
        line.append(f"{fmt_ts(message.created_at)} ", style=t.dim)
        line.append("you", style=f"bold {t.primary}")
        line.append(f" → {username} › ", style=t.dim)
        line.append(message.body)
        line.append("  ✓", style=t.dim)
        self.ui.print(line)

    # ------------------------------------------------------------------
    # Group helpers (used by group_commands)
    # ------------------------------------------------------------------

    async def refresh_group_cache(self) -> None:
        """Rebuild the per-session membership cache from the database.

        The cache is the security boundary for live group events: a session
        renders a ``gmsg`` only if its group_id is in ``group_ids``. Called
        at login and after any membership change (local or via event).
        """
        user = self.state.user
        if user is None:
            return
        rows = await self.groups.membership(user.id)
        self.state.group_ids = {gid for gid, _name, _muted in rows}
        self.state.muted_group_ids = {gid for gid, _name, muted in rows if muted}

    def set_active_group(self, group_id: uuid.UUID, name: str, channel_name: str) -> None:
        self.state.conversation = None  # only one context is active
        self.state.active_group = ActiveGroup(group_id, name, channel_name)

    def close_active_group_if(self, name: str) -> None:
        ag = self.state.active_group
        if ag is not None and ag.name == name.strip().lower():
            self.state.active_group = None

    async def send_group_message(self, ref: str, body: str) -> None:
        user = self.state.user
        assert user is not None
        row, gname, cname = await self.groups.send_message(user, ref, body)
        # If this group is the one open on screen, keep it marked read.
        if self.state.active_group is not None and self.state.active_group.group_id:
            await self.groups.mark_read(user.id, self.state.active_group.group_id)
        t = self.ui.theme
        line = Text()
        line.append(f"{fmt_ts(row.ts)} ", style=t.dim)
        line.append("you", style=f"bold {t.primary}")
        line.append(f" → #{gname}/{cname} › ", style=t.dim)
        line.append(row.message)
        self.ui.print(line)

    def render_group_history(
        self, messages: list[GroupMessageRow], highlight: str | None = None
    ) -> Text:
        """Render a list of group messages as a single Rich Text block."""
        t = self.ui.theme
        me = self.state.user
        my_name = me.username if me else ""
        needle = highlight.lower() if highlight else None
        out = Text()
        for i, m in enumerate(messages):
            if i:
                out.append("\n")
            mine = bool(me and m.sender_id == me.id)
            mentioned = f"@{my_name}" in m.message.lower()
            who_style = t.primary if mine else t.accent
            out.append(f"[{fmt_ts(m.ts)}] ", style=t.dim)
            out.append("you" if mine else m.username, style=f"bold {who_style}")
            if m.edited:
                out.append(" (edited)", style=t.dim)
            out.append(":\n", style=t.dim)
            body = Text("  " + m.message)
            if mentioned:
                body.stylize(f"bold {t.warn}")
            if needle and needle in m.message.lower():
                body.stylize(t.error)
            out.append_text(body)
        return out

    def _on_input_changed(self, buffer: str) -> None:
        """Throttled typing indicator towards the open conversation."""
        state = self.state
        if state.user is None or state.conversation is None:
            return
        if not buffer or buffer.startswith("/"):
            return
        now = time.monotonic()
        if now - self._last_typing_sent < 2.5:
            return
        self._last_typing_sent = now
        asyncio.get_running_loop().create_task(
            self.bus.publish(
                {
                    "t": "typing",
                    "from_id": str(state.user.id),
                    "from_name": state.user.username,
                    "to_id": str(state.conversation[1]),
                }
            )
        )

    # ------------------------------------------------------------------
    # Live events (PostgreSQL NOTIFY)
    # ------------------------------------------------------------------

    async def _on_event(self, evt: dict[str, Any]) -> None:
        me = self.state.user
        if me is None:
            return
        kind = evt.get("t")
        if kind == "msg":
            await self._on_msg(evt, me)
        elif kind == "bcast":
            await self._on_bcast(evt, me)
        elif kind == "presence":
            await self._on_presence(evt, me)
        elif kind == "typing":
            if evt.get("to_id") == str(me.id):
                sender_id = uuid.UUID(evt["from_id"])
                if sender_id not in self.state.muted_ids | self.state.blocked_ids:
                    self.ui.set_typing(sanitize_text(str(evt.get("from_name", ""))[:32]))
        elif kind == "gmsg":
            await self._on_group_msg(evt, me)
        elif kind == "gmeta":
            await self._on_group_meta(evt, me)
        # "delivered" receipts update the DB row; ticks are shown in /history.

    async def _on_msg(self, evt: dict[str, Any], me: User) -> None:
        if evt.get("to_id") != str(me.id):
            return
        sender_id = uuid.UUID(evt["from_id"])
        if sender_id in self.state.blocked_ids:
            return
        in_conversation = (
            self.state.conversation is not None and self.state.conversation[1] == sender_id
        )
        await self.messages.mark_delivered(uuid.UUID(evt["id"]), read=in_conversation)
        sender_name = sanitize_text(str(evt.get("from_name", "?"))[:32])
        self.state.last_from = sender_name
        if sender_id in self.state.muted_ids:
            return  # stored + delivered, but hidden live

        self.ui.set_typing(None)
        t = self.ui.theme
        line = Text()
        line.append(f"{fmt_ts(parse_ts(evt['ts']))} ", style=t.dim)
        line.append(sender_name, style=f"bold {t.accent}")
        line.append(" › ", style=t.dim)
        line.append(sanitize_text(str(evt.get("body", ""))))
        if not in_conversation:
            line.append(f"   (/reply)", style=t.dim)
        self.ui.bell()  # notify
        self.ui.print(line)

    async def _on_bcast(self, evt: dict[str, Any], me: User) -> None:
        if evt.get("from_id") == str(me.id):
            return  # sender already saw the confirmation
        sender_id = uuid.UUID(evt["from_id"])
        if sender_id in self.state.muted_ids | self.state.blocked_ids:
            return
        sender_name = sanitize_text(str(evt.get("from_name", "?"))[:32])
        body = Text(sanitize_text(str(evt.get("body", ""))))
        self.ui.bell()
        self.ui.panel(body, title=f"BROADCAST · {sender_name}")

    async def _on_group_msg(self, evt: dict[str, Any], me: User) -> None:
        # Security boundary: only members of the group react to the event.
        try:
            group_id = uuid.UUID(evt["group_id"])
        except (KeyError, ValueError):
            return
        if group_id not in self.state.group_ids:
            return
        if evt.get("from_id") == str(me.id):
            return  # sender already saw their own echo
        sender_id = uuid.UUID(evt["from_id"])
        if sender_id in self.state.blocked_ids:
            return

        active = self.state.active_group
        in_view = active is not None and active.group_id == group_id
        if in_view:
            # Reading live — keep the read pointer advanced.
            await self.groups.mark_read(me.id, group_id)

        if group_id in self.state.muted_group_ids and not in_view:
            return  # muted: stored, but hidden live

        mentions = [str(x).lower() for x in evt.get("mentions", [])]
        mentioned = me.username.lower() in mentions
        if mentioned and not in_view:
            self.state.group_mentions += 1

        t = self.ui.theme
        gname = sanitize_text(str(evt.get("group_name", "?"))[:32])
        cname = sanitize_text(str(evt.get("channel_name", "?"))[:32])
        sender = sanitize_text(str(evt.get("from_name", "?"))[:32])
        body = sanitize_text(str(evt.get("body", "")))

        line = Text()
        line.append(f"[{fmt_ts(parse_ts(evt['ts']))}] ", style=t.dim)
        if not in_view:
            line.append(f"#{gname}/{cname} ", style=t.primary)
        line.append(sender, style=f"bold {t.accent}")
        line.append(": ", style=t.dim)
        body_text = Text(body)
        if mentioned:
            body_text.stylize(f"bold {t.warn}")
        line.append_text(body_text)
        if mentioned:
            line.append("  ← @you", style=t.error)
        self.ui.bell()  # notify
        self.ui.print(line)

    async def _on_group_meta(self, evt: dict[str, Any], me: User) -> None:
        sub = evt.get("sub")
        try:
            group_id = uuid.UUID(evt["group_id"])
        except (KeyError, ValueError):
            return
        gname = sanitize_text(str(evt.get("group_name", "?"))[:32])
        actor = sanitize_text(str(evt.get("actor_name", "?"))[:32])
        target_id = evt.get("target_id")
        target_name = sanitize_text(str(evt.get("target_name", ""))[:32])
        is_target = target_id == str(me.id)
        is_member = group_id in self.state.group_ids
        t = self.ui.theme

        if evt.get("actor_id") == str(me.id):
            return  # actor already saw a confirmation

        # Events that change *my* membership → refresh cache + notify me.
        if sub == "invite" and is_target:
            await self.refresh_group_cache()
            self.ui.bell()
            self.ui.print(Text.from_markup(
                f"[{t.ok}]✦[/] [{t.dim}]{escape(actor)} added you to[/] "
                f"[bold {t.accent}]#{escape(gname)}[/] [{t.dim}]— /g {escape(gname)}[/]"
            ))
            return
        if sub == "kick" and is_target:
            self.close_active_group_if(gname)
            await self.refresh_group_cache()
            self.ui.print(Text.from_markup(
                f"[{t.warn}]✦ {escape(actor)} removed you from #{escape(gname)}[/]"
            ))
            return
        if sub == "delete" and is_member:
            self.close_active_group_if(gname)
            await self.refresh_group_cache()
            self.ui.print(Text.from_markup(
                f"[{t.warn}]✦ {escape(actor)} deleted #{escape(gname)}[/]"
            ))
            return

        # Informational events for existing members.
        if not is_member:
            return
        if sub == "rename":
            old = sanitize_text(str(evt.get("old", "?"))[:32])
            await self.refresh_group_cache()
            if self.state.active_group and self.state.active_group.name == old:
                self.state.active_group.name = gname
            self.ui.print(Text.from_markup(
                f"[{t.dim}]✦ #{escape(old)} was renamed to #{escape(gname)} by {escape(actor)}[/]"
            ))
        elif sub in ("join", "leave") and not is_target:
            verb = "joined" if sub == "join" else "left"
            self.ui.print(Text.from_markup(
                f"[{t.dim}]✦ {escape(target_name or actor)} {verb} #{escape(gname)}[/]"
            ))
        elif sub in ("promote", "demote"):
            role = sanitize_text(str(evt.get("role", "member"))[:16])
            note = f"{escape(target_name)} is now {escape(role)} in #{escape(gname)}"
            self.ui.print(Text.from_markup(f"[{t.dim}]✦ {note}[/]"))

    async def _on_presence(self, evt: dict[str, Any], me: User) -> None:
        if evt.get("user_id") == str(me.id):
            return
        self.state.online = await self.presence.online_count()
        t = self.ui.theme
        username = sanitize_text(str(evt.get("username", "?"))[:32])
        if evt.get("online"):
            self.ui.print(Text.from_markup(f"[{t.ok}]●[/] [{t.dim}]{escape(username)} connected[/]"))
        else:
            self.ui.print(
                Text.from_markup(f"[{t.dim}]○ {escape(username)} disconnected[/]")
            )


# ----------------------------------------------------------------------
# Entrypoint
# ----------------------------------------------------------------------


async def async_main() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_dir)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.stdout.write(
            "ssh-chat is interactive only — connect with a real terminal:\n"
            "    ssh <host>\n"
        )
        return

    db = Database(settings)
    ui = TerminalUI(theme=settings.default_theme, max_input=settings.max_message_length + 64)
    app = ChatApp(settings, db, ui)
    await app.run()


def main() -> None:
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
