"""Slash-command router for the logged-in phase.

Each command is a small async handler on :class:`CommandRouter`. Handlers
only talk to the app's services — they never touch the database engine or
the PTY directly.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Awaitable, Callable

from rich import box
from rich.markup import escape
from rich.table import Table
from rich.text import Text
from sqlalchemy import text as sql_text

from server.auth import AuthError
from server.config import APP_NAME, APP_VERSION
from server.group_service import GroupError
from server.messaging import MessagingError
from server.terminal_ui import THEMES, fmt_date, fmt_ts

if TYPE_CHECKING:
    from server.app import ChatApp


class LogoutRequested(Exception):
    """Raised by /logout to unwind back to the auth phase."""


class QuitRequested(Exception):
    """Raised by /quit to terminate the session."""


@dataclass(frozen=True)
class CommandSpec:
    name: str
    usage: str
    desc: str
    admin: bool = False
    aliases: tuple[str, ...] = ()


COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("help", "/help", "show this help"),
    CommandSpec("users", "/users", "list all users with presence"),
    CommandSpec("search", "/search <query>", "search users by name"),
    CommandSpec("msg", "/msg <user> [text]", "send a message / open a conversation"),
    CommandSpec("reply", "/reply <text>", "reply to the last person who messaged you", aliases=("r",)),
    CommandSpec("leave", "/leave", "leave the current conversation"),
    CommandSpec("history", "/history <user> [n]", "show last n messages with a user"),
    CommandSpec("me", "/me", "show your profile"),
    CommandSpec("whoami", "/whoami", "show identity and session info"),
    CommandSpec("settings", "/settings [theme|name|password] …", "view or change settings"),
    CommandSpec("change-password", "/change-password", "change your password"),
    CommandSpec("block", "/block <user>", "refuse all messages from a user"),
    CommandSpec("unblock", "/unblock <user>", "remove a block"),
    CommandSpec("mute", "/mute <user>", "hide a user's live messages"),
    CommandSpec("unmute", "/unmute <user>", "remove a mute"),
    CommandSpec("blocks", "/blocks", "list blocked and muted users"),
    CommandSpec("broadcast", "/broadcast <text>", "message every user", admin=True),
    CommandSpec("clear", "/clear", "clear the screen"),
    CommandSpec("ping", "/ping", "round-trip time to the database"),
    CommandSpec("version", "/version", "show server version"),
    CommandSpec("logout", "/logout", "log out (stay connected)"),
    CommandSpec("quit", "/quit", "disconnect", aliases=("exit", "q")),
)


class CommandRouter:
    def __init__(self, app: "ChatApp") -> None:
        self.app = app
        self._handlers: dict[str, Callable[[str], Awaitable[None]]] = {}
        self._specs: dict[str, CommandSpec] = {}
        for spec in COMMANDS:
            handler = getattr(self, f"cmd_{spec.name.replace('-', '_')}")
            for name in (spec.name, *spec.aliases):
                self._handlers[name] = handler
                self._specs[name] = spec

        # Register the group-chat commands from their own module. Imported
        # lazily to avoid a circular import (group_commands re-uses
        # CommandSpec from this module).
        from server.group_commands import GROUP_COMMANDS, GroupCommands

        self.group_commands = GroupCommands(app)
        self.group_specs: tuple[CommandSpec, ...] = GROUP_COMMANDS
        for spec in GROUP_COMMANDS:
            handler = getattr(self.group_commands, f"cmd_{spec.name.replace('-', '_')}")
            for name in (spec.name, *spec.aliases):
                self._handlers[name] = handler
                self._specs[name] = spec

    async def dispatch(self, line: str) -> None:
        parts = line[1:].split(None, 1)
        if not parts:
            return
        name = parts[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        handler = self._handlers.get(name)
        spec = self._specs.get(name)
        if handler is None or spec is None:
            self.app.ui.error(f"unknown command: /{escape(name)} — try /help")
            return
        if spec.admin and not self.app.state.user.is_admin:
            self.app.ui.error("that command requires admin privileges")
            return
        try:
            await handler(args)
        except (AuthError, MessagingError, GroupError) as exc:
            self.app.ui.error(escape(str(exc)))

    # ------------------------------------------------------------------
    # Handlers
    # ------------------------------------------------------------------

    async def cmd_help(self, args: str) -> None:
        t = self.app.ui.theme
        table = Table(box=box.ROUNDED, border_style=t.primary, show_header=True, header_style=f"bold {t.accent}")
        table.add_column("command", style=f"bold {t.primary}", no_wrap=True)
        table.add_column("description", style="default")
        for spec in COMMANDS:
            if spec.admin and not self.app.state.user.is_admin:
                continue
            suffix = f" [{t.warn}](admin)[/]" if spec.admin else ""
            table.add_row(spec.usage, Text.from_markup(spec.desc + suffix))
        self.app.ui.panel(table, title="COMMANDS")

        gtable = Table(
            box=box.ROUNDED, border_style=t.primary, show_header=True,
            header_style=f"bold {t.accent}",
        )
        gtable.add_column("command", style=f"bold {t.primary}", no_wrap=True)
        gtable.add_column("description", style="default")
        for spec in self.group_specs:
            gtable.add_row(spec.usage, Text.from_markup(spec.desc))
        self.app.ui.panel(gtable, title="GROUP COMMANDS")

        self.app.ui.info(
            "tip: [bold]/msg user[/bold] or [bold]/g group[/bold] with no text opens it — "
            "then plain lines go there. [bold]@name[/bold] mentions a user in a group."
        )

    async def cmd_users(self, args: str) -> None:
        await self._render_users(None)

    async def cmd_search(self, args: str) -> None:
        query = args.strip()
        if not query:
            self.app.ui.error("usage: /search <query>")
            return
        await self._render_users(query)

    async def _render_users(self, query: str | None) -> None:
        t = self.app.ui.theme
        users = await self.app.presence.list_users(query)
        if not users:
            self.app.ui.info("no users found")
            return
        table = Table(box=box.ROUNDED, border_style=t.primary, header_style=f"bold {t.accent}")
        table.add_column("", no_wrap=True)
        table.add_column("user", no_wrap=True)
        table.add_column("display name")
        table.add_column("status", no_wrap=True)
        table.add_column("last seen", style=t.dim, no_wrap=True)
        me = self.app.state.user
        for u in users:
            dot = Text("●", style=t.ok) if u.is_online else Text("○", style=t.dim)
            marks = ""
            if u.is_admin:
                marks += " ★"
            if u.id == me.id:
                marks += " (you)"
            status = Text("online", style=t.ok) if u.is_online else Text("offline", style=t.dim)
            last = fmt_date(u.last_seen) if u.last_seen else "—"
            table.add_row(
                dot,
                Text.from_markup(f"[bold]{escape(u.username)}[/]{escape(marks)}"),
                escape(u.display_name),
                status,
                "now" if u.is_online else last,
            )
        title = f"SEARCH: {query}" if query else "USERS"
        self.app.ui.panel(table, title=title)

    async def cmd_msg(self, args: str) -> None:
        parts = args.split(None, 1)
        if not parts:
            self.app.ui.error("usage: /msg <user> [text]")
            return
        username = parts[0].lower()
        body = parts[1] if len(parts) > 1 else ""
        if body:
            await self.app.send_message(username, body)
        else:
            peer = await self.app.messages.resolve_user(username)
            if peer is None:
                self.app.ui.error(f"no such user: {escape(username)}")
                return
            if peer.id == self.app.state.user.id:
                self.app.ui.error("you cannot message yourself")
                return
            self.app.state.conversation = (peer.username, peer.id)
            self.app.state.active_group = None  # only one context is active
            self.app.ui.info(
                f"conversation with [bold]{escape(peer.username)}[/bold] — plain text sends"
                f" to them, /leave to exit"
            )

    async def cmd_reply(self, args: str) -> None:
        body = args.strip()
        if not body:
            self.app.ui.error("usage: /reply <text>")
            return
        last = self.app.state.last_from
        if last is None:
            self.app.ui.error("nobody has messaged you yet")
            return
        await self.app.send_message(last, body)

    async def cmd_leave(self, args: str) -> None:
        # Close whichever context is open — a group view or a private chat.
        # (This does NOT leave group membership; that is /group-leave.)
        if self.app.state.active_group is not None:
            name = self.app.state.active_group.name
            self.app.state.active_group = None
            self.app.ui.info(f"closed group [bold]{escape(name)}[/bold]")
            return
        if self.app.state.conversation is None:
            self.app.ui.info("you are not in a conversation")
            return
        peer = self.app.state.conversation[0]
        self.app.state.conversation = None
        self.app.ui.info(f"left conversation with [bold]{escape(peer)}[/bold]")

    async def cmd_history(self, args: str) -> None:
        parts = args.split()
        if not parts:
            self.app.ui.error("usage: /history <user> [n]")
            return
        username = parts[0]
        try:
            limit = min(500, max(1, int(parts[1]))) if len(parts) > 1 else self.app.settings.history_page_size
        except ValueError:
            self.app.ui.error("n must be a number")
            return

        me = self.app.state.user
        peer, messages = await self.app.messages.history(me, username, limit)
        t = self.app.ui.theme
        if not messages:
            self.app.ui.info(f"no messages with [bold]{escape(peer.username)}[/bold] yet")
            return
        lines = Text()
        for i, m in enumerate(messages):
            if i:
                lines.append("\n")
            mine = m.sender_id == me.id
            who = "you" if mine else peer.username
            style = t.primary if mine else t.accent
            lines.append(f"{fmt_ts(m.created_at)} ", style=t.dim)
            lines.append(f"{who}", style=f"bold {style}")
            lines.append(" › ", style=t.dim)
            lines.append(m.body)
            if mine:  # delivery status ticks for my own messages
                if m.read_at is not None:
                    lines.append("  ✓✓", style=t.ok)
                elif m.delivered_at is not None:
                    lines.append("  ✓✓", style=t.dim)
                else:
                    lines.append("  ✓", style=t.dim)
        self.app.ui.panel(lines, title=f"HISTORY · {escape(peer.username)} · last {len(messages)}")

    async def cmd_me(self, args: str) -> None:
        u = self.app.state.user
        t = self.app.ui.theme
        body = Text.from_markup(
            f"[bold {t.accent}]{escape(u.display_name)}[/] [{t.dim}]@{escape(u.username)}[/]\n"
            f"[{t.dim}]uuid:[/]    {u.id}\n"
            f"[{t.dim}]role:[/]    {'admin ★' if u.is_admin else 'user'}\n"
            f"[{t.dim}]theme:[/]   {escape(u.theme)}\n"
            f"[{t.dim}]joined:[/]  {fmt_date(u.created_at)}"
        )
        self.app.ui.panel(body, title="PROFILE")

    async def cmd_whoami(self, args: str) -> None:
        s = self.app.state
        t = self.app.ui.theme
        body = Text.from_markup(
            f"[bold]{escape(s.user.username)}[/]\n"
            f"[{t.dim}]session:[/] {s.session_id}\n"
            f"[{t.dim}]from:[/]    {escape(s.remote_addr or 'unknown')}\n"
            f"[{t.dim}]since:[/]   {fmt_date(s.connected_at)}\n"
            f"[{t.dim}]online:[/]  {s.online} user(s)"
        )
        self.app.ui.panel(body, title="WHOAMI")

    async def cmd_settings(self, args: str) -> None:
        parts = args.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        u = self.app.state.user
        t = self.app.ui.theme

        if not sub:
            body = Text.from_markup(
                f"[{t.dim}]display name:[/] {escape(u.display_name)}\n"
                f"[{t.dim}]theme:[/]        {escape(u.theme)}"
                f"  [{t.dim}](available: {', '.join(THEMES)})[/]\n\n"
                f"[{t.dim}]/settings name <display name>[/]\n"
                f"[{t.dim}]/settings theme <{'|'.join(THEMES)}>[/]\n"
                f"[{t.dim}]/settings password[/]"
            )
            self.app.ui.panel(body, title="SETTINGS")
            return

        if sub == "theme":
            if rest not in THEMES:
                self.app.ui.error(f"unknown theme — available: {', '.join(THEMES)}")
                return
            await self.app.auth.set_theme(u.id, rest)
            u.theme = rest
            self.app.ui.set_theme(rest)
            self.app.ui.ok(f"theme set to [bold]{rest}[/bold]")
        elif sub == "name":
            if not rest:
                self.app.ui.error("usage: /settings name <display name>")
                return
            new_name = await self.app.auth.set_display_name(u.id, rest)
            u.display_name = new_name
            self.app.ui.ok(f"display name set to [bold]{escape(new_name)}[/bold]")
        elif sub == "password":
            await self.cmd_change_password("")
        else:
            self.app.ui.error("usage: /settings [theme|name|password]")

    async def cmd_change_password(self, args: str) -> None:
        ui = self.app.ui
        old = await ui.read_line("current password: ", password=True)
        new = await ui.read_line("new password: ", password=True)
        confirm = await ui.read_line("repeat new password: ", password=True)
        if new != confirm:
            ui.error("passwords do not match")
            return
        await self.app.auth.change_password(self.app.state.user.id, old, new)
        ui.ok("password changed")

    async def cmd_block(self, args: str) -> None:
        await self._set_block(args, muted=False)

    async def cmd_mute(self, args: str) -> None:
        await self._set_block(args, muted=True)

    async def _set_block(self, args: str, muted: bool) -> None:
        username = args.strip().lower()
        verb = "mute" if muted else "block"
        if not username:
            self.app.ui.error(f"usage: /{verb} <user>")
            return
        target = await self.app.messages.set_block(self.app.state.user, username, muted)
        if muted:
            self.app.state.muted_ids.add(target.id)
            self.app.state.blocked_ids.discard(target.id)
        else:
            self.app.state.blocked_ids.add(target.id)
            self.app.state.muted_ids.discard(target.id)
        self.app.ui.ok(f"{verb}ed [bold]{escape(target.username)}[/bold]")

    async def cmd_unblock(self, args: str) -> None:
        await self._clear_block(args, muted=False)

    async def cmd_unmute(self, args: str) -> None:
        await self._clear_block(args, muted=True)

    async def _clear_block(self, args: str, muted: bool) -> None:
        username = args.strip().lower()
        verb = "unmute" if muted else "unblock"
        if not username:
            self.app.ui.error(f"usage: /{verb} <user>")
            return
        target = await self.app.messages.clear_block(self.app.state.user, username, muted)
        self.app.state.muted_ids.discard(target.id)
        self.app.state.blocked_ids.discard(target.id)
        self.app.ui.ok(f"{verb}d [bold]{escape(target.username)}[/bold]")

    async def cmd_blocks(self, args: str) -> None:
        rows = await self.app.messages.list_blocks(self.app.state.user.id)
        if not rows:
            self.app.ui.info("you have not blocked or muted anyone")
            return
        t = self.app.ui.theme
        lines = Text()
        for i, (username, muted) in enumerate(rows):
            if i:
                lines.append("\n")
            lines.append("muted  " if muted else "blocked", style=t.warn if muted else t.error)
            lines.append(f"  {username}")
        self.app.ui.panel(lines, title="BLOCKS & MUTES")

    async def cmd_broadcast(self, args: str) -> None:
        body = args.strip()
        if not body:
            self.app.ui.error("usage: /broadcast <text>")
            return
        await self.app.messages.send_broadcast(self.app.state.user, body)
        self.app.ui.ok("broadcast sent")

    async def cmd_clear(self, args: str) -> None:
        self.app.ui.clear()
        await self.app.show_header()

    async def cmd_ping(self, args: str) -> None:
        t0 = time.perf_counter()
        async with self.app.db.session() as session:
            await session.execute(sql_text("SELECT 1"))
        ms = (time.perf_counter() - t0) * 1000
        self.app.ui.ok(f"pong — db round-trip {ms:.1f} ms")

    async def cmd_version(self, args: str) -> None:
        py = ".".join(map(str, sys.version_info[:3]))
        self.app.ui.info(f"{APP_NAME} v{APP_VERSION} · python {py} · asyncio + postgres notify")

    async def cmd_logout(self, args: str) -> None:
        raise LogoutRequested

    async def cmd_quit(self, args: str) -> None:
        raise QuitRequested
