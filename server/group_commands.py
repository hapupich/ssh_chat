"""Group-chat slash commands.

Kept entirely separate from the private-messaging commands in
:mod:`server.commands`. The main :class:`CommandRouter` instantiates
:class:`GroupCommands` and registers the specs below, so dispatch,
admin-gating and error handling are shared, but no logic is intermixed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich import box
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from server.group_models import ROLE_ADMIN, ROLE_OWNER
from server.group_service import GroupError, GroupView, split_ref
from server.terminal_ui import fmt_date, fmt_ts

if TYPE_CHECKING:
    from server.app import ActiveGroup, ChatApp

# Reuse the CommandSpec shape from the private command module.
from server.commands import CommandSpec

GROUP_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("group-create", "/group-create <name> [description]", "create a group"),
    CommandSpec("group-list", "/group-list", "groups you belong to", aliases=("groups",)),
    CommandSpec("group-info", "/group-info <group>", "group details"),
    CommandSpec("group-members", "/group-members <group>", "list members & roles"),
    CommandSpec("group-open", "/g <group>[#channel] [text]", "open a group / send", aliases=("g",)),
    CommandSpec("group-message", "/group-message <group> <text>", "send without opening"),
    CommandSpec("group-history", "/group-history <group> [n]", "recent messages"),
    CommandSpec("group-search", "/group-search <text>", "search the open group"),
    CommandSpec("group-invite", "/group-invite <group> <user>", "add a user (admin)"),
    CommandSpec("group-join", "/group-join <group>", "join a public group"),
    CommandSpec("group-leave", "/group-leave <group>", "leave a group"),
    CommandSpec("group-kick", "/group-kick <group> <user>", "remove a member (admin)"),
    CommandSpec("group-promote", "/group-promote <group> <user>", "make admin (owner)"),
    CommandSpec("group-demote", "/group-demote <group> <user>", "revoke admin (owner)"),
    CommandSpec("group-rename", "/group-rename <group> <newname>", "rename (owner)"),
    CommandSpec("group-delete", "/group-delete <group>", "delete a group (owner)"),
    CommandSpec("group-mute", "/group-mute <group>", "silence live group messages"),
    CommandSpec("group-unmute", "/group-unmute <group>", "unsilence a group"),
    CommandSpec("group-channels", "/group-channels <group>", "list channels"),
    CommandSpec(
        "group-channel-create", "/group-channel-create <group> <name>", "add a channel (admin)"
    ),
)


class GroupCommands:
    """Handlers for every ``/group-*`` command (and the ``/g`` alias)."""

    def __init__(self, app: "ChatApp") -> None:
        self.app = app

    # -- helpers --------------------------------------------------------

    @property
    def _user(self):
        return self.app.state.user

    def _role_badge(self, role: str) -> str:
        t = self.app.ui.theme
        if role == ROLE_OWNER:
            return f"[{t.warn}]★ owner[/]"
        if role == ROLE_ADMIN:
            return f"[{t.accent}]♦ admin[/]"
        return f"[{t.dim}]member[/]"

    # -- lifecycle ------------------------------------------------------

    async def cmd_group_create(self, args: str) -> None:
        parts = args.split(None, 1)
        if not parts:
            self.app.ui.error("usage: /group-create <name> [description]")
            return
        name, desc = parts[0], (parts[1] if len(parts) > 1 else "")
        summary = await self.app.groups.create_group(self._user, name, desc)
        await self.app.refresh_group_cache()
        self.app.ui.ok(
            f"created group [bold]{escape(summary.name)}[/bold] with #general — "
            f"[dim]/group-invite {escape(summary.name)} <user>[/dim]"
        )

    async def cmd_group_delete(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-delete <group>")
            return
        name = await self.app.groups.delete_group(self._user, ref)
        self.app.close_active_group_if(name)
        await self.app.refresh_group_cache()
        self.app.ui.ok(f"deleted group [bold]{escape(name)}[/bold]")

    async def cmd_group_rename(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-rename <group> <newname>")
            return
        old, new = await self.app.groups.rename_group(self._user, parts[0], parts[1])
        self.app.ui.ok(f"renamed [bold]{escape(old)}[/bold] → [bold]{escape(new)}[/bold]")

    # -- directory / info ----------------------------------------------

    async def cmd_group_list(self, args: str) -> None:
        groups = await self.app.groups.list_my_groups(self._user)
        if not groups:
            self.app.ui.info("you are not in any groups — /group-create <name> to start one")
            return
        t = self.app.ui.theme
        table = Table(box=box.ROUNDED, border_style=t.primary, header_style=f"bold {t.accent}")
        table.add_column("group", style=f"bold {t.primary}", no_wrap=True)
        table.add_column("role", no_wrap=True)
        table.add_column("members", justify="right", no_wrap=True)
        table.add_column("unread", justify="right", no_wrap=True)
        table.add_column("@you", justify="right", no_wrap=True)
        table.add_column("description")
        for g in groups:
            unread = f"[{t.warn}]{g.unread}[/]" if g.unread else f"[{t.dim}]0[/]"
            mentions = f"[{t.error}]{g.mentions}[/]" if g.mentions else f"[{t.dim}]0[/]"
            muted = " [dim]🔇[/]" if g.muted else ""
            table.add_row(
                Text.from_markup(f"{escape(g.name)}{muted}"),
                Text.from_markup(self._role_badge(g.role)),
                str(g.members),
                Text.from_markup(unread),
                Text.from_markup(mentions),
                escape(g.description or "—"),
            )
        self.app.ui.panel(table, title="MY GROUPS")

    async def cmd_group_info(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-info <group>")
            return
        summary, owner, channels = await self.app.groups.group_info(self._user, ref)
        t = self.app.ui.theme
        chan_list = "  ".join(f"#{escape(c.name)}" for c in channels) or "—"
        body = Text.from_markup(
            f"[bold {t.accent}]#{escape(summary.name)}[/]\n"
            f"[{t.dim}]{escape(summary.description or 'no description')}[/]\n\n"
            f"[{t.dim}]owner:[/]     {escape(owner)}\n"
            f"[{t.dim}]your role:[/] {self._role_badge(summary.role)}\n"
            f"[{t.dim}]members:[/]   {summary.members}\n"
            f"[{t.dim}]visibility:[/]{' public' if summary.is_public else ' private'}\n"
            f"[{t.dim}]channels:[/]  {chan_list}\n"
            f"[{t.dim}]unread:[/]    {summary.unread}   [{t.dim}]mentions:[/] {summary.mentions}"
        )
        self.app.ui.panel(body, title=f"GROUP · {escape(summary.name)}")

    async def cmd_group_members(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-members <group>")
            return
        name, members = await self.app.groups.list_members(self._user, ref)
        self._print_members(name, members)

    def _print_members(self, name: str, members) -> None:
        t = self.app.ui.theme
        table = Table(box=box.ROUNDED, border_style=t.primary, header_style=f"bold {t.accent}")
        table.add_column("", no_wrap=True)
        table.add_column("user", no_wrap=True)
        table.add_column("display name")
        table.add_column("role", no_wrap=True)
        table.add_column("last seen", style=t.dim, no_wrap=True)
        for m in members:
            dot = Text("●", style=t.ok) if m.online else Text("○", style=t.dim)
            last = "now" if m.online else (fmt_date(m.last_seen) if m.last_seen else "—")
            table.add_row(
                dot,
                Text.from_markup(f"[bold]{escape(m.username)}[/]" + (" 🔇" if m.muted else "")),
                escape(m.display_name),
                Text.from_markup(self._role_badge(m.role)),
                last,
            )
        self.app.ui.panel(table, title=f"MEMBERS · {escape(name)}")

    # -- open / send ----------------------------------------------------

    async def cmd_group_open(self, args: str) -> None:
        parts = args.split(None, 1)
        if not parts:
            self.app.ui.error("usage: /g <group>[#channel] [message]")
            return
        ref, rest = parts[0], (parts[1].strip() if len(parts) > 1 else "")
        if rest:
            await self.app.send_group_message(ref, rest)
            return
        view = await self.app.groups.open_view(
            self._user, ref, self.app.settings.history_page_size
        )
        self.app.set_active_group(view.summary.id, view.summary.name, view.channel_name)
        self._render_view(view)

    def _render_view(self, view: GroupView) -> None:
        """Discord/Telegram-style screen: header, online roster, history."""
        t = self.app.ui.theme
        s = view.summary
        online = [m for m in view.members if m.online]
        offline = [m for m in view.members if not m.online]

        head = Text()
        head.append(f"# {s.name}", style=f"bold {t.accent}")
        head.append(f"   {s.members} members", style=t.dim)
        head.append(f"   ·  #{view.channel_name}", style=t.primary)
        if s.description:
            head.append(f"\n{s.description}", style=t.dim)
        head.append("\n\nOnline:\n", style=t.dim)
        if online:
            for m in online:
                head.append("● ", style=t.ok)
                head.append(m.username, style="default")
                if m.role != "member":
                    head.append(f"  {m.role}", style=t.dim)
                head.append("\n")
        else:
            head.append("(nobody else online)\n", style=t.dim)
        if offline:
            head.append("Offline: ", style=t.dim)
            head.append(", ".join(m.username for m in offline[:20]), style=t.dim)
            head.append("\n")
        self.app.ui.panel(head, title=f"GROUP · {escape(s.name)}")

        if not view.messages:
            self.app.ui.info("no messages yet — say hello!")
        else:
            self.app.ui.print(self.app.render_group_history(view.messages))
        self.app.ui.info(
            f"you are in [bold]#{escape(s.name)}/{escape(view.channel_name)}[/bold] — "
            f"plain text sends here, /leave to exit"
        )

    async def cmd_group_message(self, args: str) -> None:
        parts = args.split(None, 1)
        if len(parts) < 2:
            self.app.ui.error("usage: /group-message <group> <text>")
            return
        await self.app.send_group_message(parts[0], parts[1])

    async def cmd_group_history(self, args: str) -> None:
        parts = args.split()
        if not parts:
            self.app.ui.error("usage: /group-history <group> [n]")
            return
        ref = parts[0]
        try:
            limit = min(500, max(1, int(parts[1]))) if len(parts) > 1 else self.app.settings.history_page_size
        except ValueError:
            self.app.ui.error("n must be a number")
            return
        name, channel, messages = await self.app.groups.history(self._user, ref, limit)
        if not messages:
            self.app.ui.info(f"no messages in [bold]#{escape(name)}[/bold] yet")
            return
        self.app.ui.panel(
            self.app.render_group_history(messages),
            title=f"HISTORY · {escape(name)}/{escape(channel)} · last {len(messages)}",
        )

    async def cmd_group_search(self, args: str) -> None:
        query = args.strip()
        active = self.app.state.active_group
        if active is None:
            self.app.ui.error("open a group first with /g <group>, then /group-search <text>")
            return
        if not query:
            self.app.ui.error("usage: /group-search <text>")
            return
        name, messages = await self.app.groups.search(self._user, active.name, query)
        if not messages:
            self.app.ui.info(f"no matches for [bold]{escape(query)}[/bold] in #{escape(name)}")
            return
        self.app.ui.panel(
            self.app.render_group_history(messages, highlight=query),
            title=f"SEARCH · {escape(name)} · {escape(query)}",
        )

    # -- membership / roles --------------------------------------------

    async def cmd_group_invite(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-invite <group> <user>")
            return
        name, target = await self.app.groups.invite(self._user, parts[0], parts[1])
        self.app.ui.ok(f"added [bold]{escape(target)}[/bold] to [bold]{escape(name)}[/bold]")

    async def cmd_group_join(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-join <group>")
            return
        name = await self.app.groups.join(self._user, ref)
        await self.app.refresh_group_cache()
        self.app.ui.ok(f"joined [bold]{escape(name)}[/bold]")

    async def cmd_group_kick(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-kick <group> <user>")
            return
        name, target = await self.app.groups.kick(self._user, parts[0], parts[1])
        self.app.ui.ok(f"removed [bold]{escape(target)}[/bold] from [bold]{escape(name)}[/bold]")

    async def cmd_group_leave(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-leave <group>")
            return
        name = await self.app.groups.leave(self._user, ref)
        self.app.close_active_group_if(name)
        await self.app.refresh_group_cache()
        self.app.ui.ok(f"left [bold]{escape(name)}[/bold]")

    async def cmd_group_promote(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-promote <group> <user>")
            return
        name, target, role = await self.app.groups.set_role(
            self._user, parts[0], parts[1], promote=True
        )
        self.app.ui.ok(f"[bold]{escape(target)}[/bold] is now {role} in [bold]{escape(name)}[/bold]")

    async def cmd_group_demote(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-demote <group> <user>")
            return
        name, target, role = await self.app.groups.set_role(
            self._user, parts[0], parts[1], promote=False
        )
        self.app.ui.ok(f"[bold]{escape(target)}[/bold] is now {role} in [bold]{escape(name)}[/bold]")

    # -- settings -------------------------------------------------------

    async def cmd_group_mute(self, args: str) -> None:
        await self._set_mute(args, True)

    async def cmd_group_unmute(self, args: str) -> None:
        await self._set_mute(args, False)

    async def _set_mute(self, args: str, muted: bool) -> None:
        ref = args.strip()
        verb = "mute" if muted else "unmute"
        if not ref:
            self.app.ui.error(f"usage: /group-{verb} <group>")
            return
        name = await self.app.groups.set_mute(self._user, ref, muted)
        await self.app.refresh_group_cache()
        self.app.ui.ok(f"{verb}d [bold]{escape(name)}[/bold]")

    # -- channels -------------------------------------------------------

    async def cmd_group_channels(self, args: str) -> None:
        ref = args.strip()
        if not ref:
            self.app.ui.error("usage: /group-channels <group>")
            return
        channels = await self.app.groups.list_channels(self._user, ref)
        t = self.app.ui.theme
        lines = Text()
        for i, c in enumerate(channels):
            if i:
                lines.append("\n")
            icon = {"text": "#", "voice": "🔊", "video": "📹"}.get(c.kind, "#")
            lines.append(f"{icon} ", style=t.primary)
            lines.append(c.name, style="default")
            if c.kind != "text":
                lines.append(f"  ({c.kind})", style=t.dim)
        self.app.ui.panel(lines, title=f"CHANNELS · {escape(split_ref(ref)[0])}")

    async def cmd_group_channel_create(self, args: str) -> None:
        parts = args.split()
        if len(parts) != 2:
            self.app.ui.error("usage: /group-channel-create <group> <name>")
            return
        name, channel = await self.app.groups.create_channel(self._user, parts[0], parts[1])
        self.app.ui.ok(
            f"created channel [bold]#{escape(channel)}[/bold] in [bold]{escape(name)}[/bold] — "
            f"[dim]/g {escape(name)}#{escape(channel)}[/dim]"
        )
