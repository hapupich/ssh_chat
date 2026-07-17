"""Group-chat service layer.

All group business logic lives here — creation, membership, roles,
permissions, message persistence and real-time fan-out. It reuses the
existing :class:`server.messaging.EventBus` (PostgreSQL LISTEN/NOTIFY);
there is no polling.

Security model
--------------
Every read/write verifies membership first. Because NOTIFY is a shared
channel, non-members can technically observe a payload at the transport
layer, but the application never *renders or acts on* a group event unless
the receiving session is a verified member (enforced both here, before
publishing, and in the app's event handler via a per-session membership
cache that is rebuilt on every membership change).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from server.config import Settings
from server.database import Database
from server.logger import get_logger
from server.messaging import EventBus, sanitize_text
from server.group_models import (
    CHANNEL_TEXT,
    DEFAULT_CHANNEL,
    ROLE_ADMIN,
    ROLE_MEMBER,
    ROLE_OWNER,
    ROLE_RANK,
    Group,
    GroupChannel,
    GroupMember,
    GroupMessage,
)
from server.models import User, utcnow

# Slug rules shared by group and channel names.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_MENTION_RE = re.compile(r"@([a-z0-9_]{3,32})")
_RESERVED_NAMES = frozenset({"all", "here", "everyone", "general", "none", "new"})


class GroupError(Exception):
    """User-facing group failure; the message is safe to display."""


# ----------------------------------------------------------------------
# Lightweight read models handed to the UI (ORM-detached, no lazy loads).
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class GroupSummary:
    id: uuid.UUID
    name: str
    description: str
    role: str
    is_public: bool
    members: int
    unread: int
    mentions: int
    muted: bool


@dataclass(frozen=True)
class MemberRow:
    username: str
    display_name: str
    role: str
    online: bool
    muted: bool
    last_seen: datetime | None


@dataclass(frozen=True)
class GroupMessageRow:
    id: uuid.UUID
    ts: datetime
    username: str
    display_name: str
    sender_id: uuid.UUID
    message: str
    edited: bool


@dataclass(frozen=True)
class ChannelRow:
    id: uuid.UUID
    name: str
    kind: str


@dataclass(frozen=True)
class ResolvedTarget:
    """A resolved (group, channel) pair plus the caller's membership."""

    group_id: uuid.UUID
    group_name: str
    channel_id: uuid.UUID
    channel_name: str
    role: str


@dataclass(frozen=True)
class GroupView:
    """Everything needed to render the Discord/Telegram-style group screen."""

    summary: GroupSummary
    owner: str
    channel_name: str
    channels: list[ChannelRow]
    members: list[MemberRow]
    messages: list["GroupMessageRow"]


def validate_group_name(name: str) -> str:
    name = name.strip().lower()
    if not _NAME_RE.match(name):
        raise GroupError(
            "group name must be 2-32 chars: letters, digits, dash or underscore, no spaces"
        )
    if name in _RESERVED_NAMES:
        raise GroupError("that group name is reserved")
    return name


def validate_channel_name(name: str) -> str:
    name = name.strip().lower().lstrip("#")
    if not _NAME_RE.match(name):
        raise GroupError("channel name must be 2-32 chars: letters, digits, dash or underscore")
    return name


def split_ref(ref: str) -> tuple[str, str | None]:
    """Parse ``group`` or ``group#channel`` into its parts."""
    ref = ref.strip().lower().lstrip("#")
    if "#" in ref:
        group, channel = ref.split("#", 1)
        return group, channel or None
    return ref, None


def extract_mentions(body: str) -> list[str]:
    """Lowercased @usernames referenced in a message body."""
    return sorted({m.lower() for m in _MENTION_RE.findall(body)})


class GroupService:
    def __init__(self, db: Database, bus: EventBus, settings: Settings) -> None:
        self._db = db
        self._bus = bus
        self._settings = settings
        self._log = get_logger("messages")

    # ------------------------------------------------------------------
    # Internal resolution / permission helpers
    # ------------------------------------------------------------------

    async def _get_group(self, session, name: str) -> Group:
        group = await session.scalar(select(Group).where(Group.name == name))
        if group is None:
            raise GroupError(f"no such group: {name}")
        return group

    async def _get_member(self, session, group_id: uuid.UUID, user_id: uuid.UUID) -> GroupMember:
        member = await session.get(GroupMember, (group_id, user_id))
        if member is None:
            raise GroupError("you are not a member of that group")
        return member

    @staticmethod
    def _require_rank(member: GroupMember, minimum: str) -> None:
        if ROLE_RANK[member.role] < ROLE_RANK[minimum]:
            raise GroupError(f"requires {minimum} privileges in this group")

    async def _resolve(self, session, ref: str, user_id: uuid.UUID) -> ResolvedTarget:
        """Resolve ``group[#channel]`` and verify caller membership."""
        group_name, channel_name = split_ref(ref)
        group = await self._get_group(session, group_name)
        member = await self._get_member(session, group.id, user_id)
        channel = await self._get_channel(session, group.id, channel_name)
        return ResolvedTarget(group.id, group.name, channel.id, channel.name, member.role)

    async def _get_channel(
        self, session, group_id: uuid.UUID, channel_name: str | None
    ) -> GroupChannel:
        if channel_name:
            channel = await session.scalar(
                select(GroupChannel).where(
                    GroupChannel.group_id == group_id, GroupChannel.name == channel_name
                )
            )
            if channel is None:
                raise GroupError(f"no such channel: #{channel_name}")
            return channel
        # Default channel: prefer #general, else the earliest by position.
        channel = await session.scalar(
            select(GroupChannel)
            .where(GroupChannel.group_id == group_id)
            .order_by(
                (GroupChannel.name == DEFAULT_CHANNEL).desc(),
                GroupChannel.position.asc(),
                GroupChannel.created_at.asc(),
            )
            .limit(1)
        )
        if channel is None:  # should never happen; every group has #general
            raise GroupError("group has no channels")
        return channel

    async def _unread_and_mentions(
        self, session, group_id: uuid.UUID, member: GroupMember, username: str
    ) -> tuple[int, int]:
        base = select(GroupMessage).where(
            GroupMessage.group_id == group_id,
            GroupMessage.deleted.is_(False),
            GroupMessage.sender_id != member.user_id,
        )
        if member.last_read_message_id is not None:
            cutoff = select(GroupMessage.created_at).where(
                GroupMessage.id == member.last_read_message_id
            ).scalar_subquery()
            base = base.where(GroupMessage.created_at > cutoff)
        unread = await session.scalar(
            select(func.count()).select_from(base.subquery())
        )
        mention_like = f"%@{username}%"
        mentions = await session.scalar(
            select(func.count()).select_from(
                base.where(GroupMessage.message.ilike(mention_like)).subquery()
            )
        )
        return int(unread or 0), int(mentions or 0)

    # ------------------------------------------------------------------
    # Group lifecycle
    # ------------------------------------------------------------------

    async def create_group(
        self, owner: User, name: str, description: str = "", public: bool = False
    ) -> GroupSummary:
        name = validate_group_name(name)
        description = sanitize_text(description).strip()[:200]
        async with self._db.session() as session:
            exists = await session.scalar(select(Group).where(Group.name == name))
            if exists is not None:
                raise GroupError(f"group '{name}' already exists")
            group = Group(
                name=name, description=description, owner_id=owner.id, is_public=public
            )
            session.add(group)
            await session.flush()
            session.add(
                GroupMember(group_id=group.id, user_id=owner.id, role=ROLE_OWNER)
            )
            session.add(
                GroupChannel(
                    group_id=group.id, name=DEFAULT_CHANNEL, kind=CHANNEL_TEXT, position=0
                )
            )
            gid = group.id
            self._log.info("group create name=%s owner=%s id=%s", name, owner.username, gid)
        await self._publish_meta("create", gid, name, owner)
        return GroupSummary(gid, name, description, ROLE_OWNER, public, 1, 0, 0, False)

    async def delete_group(self, user: User, ref: str) -> str:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            if member.role != ROLE_OWNER:
                raise GroupError("only the owner can delete a group")
            gid, name = group.id, group.name
            await session.delete(group)  # cascades channels/members/messages
            self._log.info("group delete name=%s by=%s", name, user.username)
        await self._publish_meta("delete", gid, name, user)
        return name

    async def rename_group(self, user: User, ref: str, new_name: str) -> tuple[str, str]:
        group_name, _ = split_ref(ref)
        new_name = validate_group_name(new_name)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            if member.role != ROLE_OWNER:
                raise GroupError("only the owner can rename a group")
            clash = await session.scalar(
                select(Group).where(Group.name == new_name, Group.id != group.id)
            )
            if clash is not None:
                raise GroupError(f"group '{new_name}' already exists")
            old = group.name
            group.name = new_name
            gid = group.id
            self._log.info("group rename %s -> %s by=%s", old, new_name, user.username)
        await self._publish_meta("rename", gid, new_name, user, extra={"old": old})
        return old, new_name

    # ------------------------------------------------------------------
    # Membership
    # ------------------------------------------------------------------

    async def invite(self, user: User, ref: str, username: str) -> tuple[str, str]:
        group_name, _ = split_ref(ref)
        username = username.strip().lower()
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            self._require_rank(member, ROLE_ADMIN)
            target = await session.scalar(select(User).where(User.username == username))
            if target is None:
                raise GroupError(f"no such user: {username}")
            existing = await session.get(GroupMember, (group.id, target.id))
            if existing is not None:
                raise GroupError(f"{target.username} is already a member")
            session.add(
                GroupMember(group_id=group.id, user_id=target.id, role=ROLE_MEMBER)
            )
            gid, gname, tid, tname = group.id, group.name, target.id, target.username
            self._log.info("group invite %s -> %s by=%s", tname, gname, user.username)
        await self._publish_meta("invite", gid, gname, user, target_id=tid, target_name=tname)
        return gname, tname

    async def join(self, user: User, ref: str) -> str:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            if not group.is_public:
                raise GroupError("that group is private — you need an invite")
            existing = await session.get(GroupMember, (group.id, user.id))
            if existing is not None:
                raise GroupError("you are already a member")
            session.add(GroupMember(group_id=group.id, user_id=user.id, role=ROLE_MEMBER))
            gid, gname = group.id, group.name
            self._log.info("group join %s by=%s", gname, user.username)
        await self._publish_meta("join", gid, gname, user, target_id=user.id,
                                 target_name=user.username)
        return gname

    async def kick(self, user: User, ref: str, username: str) -> tuple[str, str]:
        group_name, _ = split_ref(ref)
        username = username.strip().lower()
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            actor = await self._get_member(session, group.id, user.id)
            self._require_rank(actor, ROLE_ADMIN)
            target_user = await session.scalar(select(User).where(User.username == username))
            if target_user is None:
                raise GroupError(f"no such user: {username}")
            target = await session.get(GroupMember, (group.id, target_user.id))
            if target is None:
                raise GroupError(f"{username} is not a member")
            if target.user_id == actor.user_id:
                raise GroupError("use /group-leave to remove yourself")
            # Owner may remove anyone; admin may remove members only.
            if actor.role != ROLE_OWNER and ROLE_RANK[target.role] >= ROLE_RANK[ROLE_ADMIN]:
                raise GroupError("admins can only remove regular members")
            if target.role == ROLE_OWNER:
                raise GroupError("the owner cannot be removed")
            await session.delete(target)
            gid, gname, tid = group.id, group.name, target_user.id
            self._log.info("group kick %s from %s by=%s", username, gname, user.username)
        await self._publish_meta("kick", gid, gname, user, target_id=tid, target_name=username)
        return gname, username

    async def leave(self, user: User, ref: str) -> str:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            if member.role == ROLE_OWNER:
                raise GroupError(
                    "the owner cannot leave — promote a new owner is not supported; "
                    "use /group-delete instead"
                )
            await session.delete(member)
            gid, gname = group.id, group.name
            self._log.info("group leave %s by=%s", gname, user.username)
        await self._publish_meta("leave", gid, gname, user, target_id=user.id,
                                 target_name=user.username)
        return gname

    async def set_role(self, user: User, ref: str, username: str, promote: bool) -> tuple[str, str, str]:
        group_name, _ = split_ref(ref)
        username = username.strip().lower()
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            actor = await self._get_member(session, group.id, user.id)
            if actor.role != ROLE_OWNER:
                raise GroupError("only the owner can change roles")
            target_user = await session.scalar(select(User).where(User.username == username))
            if target_user is None:
                raise GroupError(f"no such user: {username}")
            target = await session.get(GroupMember, (group.id, target_user.id))
            if target is None:
                raise GroupError(f"{username} is not a member")
            if target.role == ROLE_OWNER:
                raise GroupError("cannot change the owner's role")
            if promote:
                if target.role == ROLE_ADMIN:
                    raise GroupError(f"{username} is already an admin")
                target.role = ROLE_ADMIN
            else:
                if target.role == ROLE_MEMBER:
                    raise GroupError(f"{username} is already a regular member")
                target.role = ROLE_MEMBER
            new_role = target.role
            gid, gname, tid = group.id, group.name, target_user.id
            self._log.info("group role %s -> %s in %s", username, new_role, gname)
        sub = "promote" if promote else "demote"
        await self._publish_meta(sub, gid, gname, user, target_id=tid, target_name=username,
                                 extra={"role": new_role})
        return gname, username, new_role

    async def set_mute(self, user: User, ref: str, muted: bool) -> str:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            member.muted = muted
            return group.name

    # ------------------------------------------------------------------
    # Channels (forward-compatible with voice/video via `kind`)
    # ------------------------------------------------------------------

    async def create_channel(
        self, user: User, ref: str, channel_name: str, kind: str = CHANNEL_TEXT
    ) -> tuple[str, str]:
        group_name, _ = split_ref(ref)
        channel_name = validate_channel_name(channel_name)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            self._require_rank(member, ROLE_ADMIN)
            existing = await session.scalar(
                select(GroupChannel).where(
                    GroupChannel.group_id == group.id, GroupChannel.name == channel_name
                )
            )
            if existing is not None:
                raise GroupError(f"channel #{channel_name} already exists")
            count = await session.scalar(
                select(func.count()).select_from(GroupChannel).where(
                    GroupChannel.group_id == group.id
                )
            )
            session.add(
                GroupChannel(
                    group_id=group.id, name=channel_name, kind=kind, position=int(count or 0)
                )
            )
            gname = group.name
        return gname, channel_name

    async def list_channels(self, user: User, ref: str) -> list[ChannelRow]:
        async with self._db.session() as session:
            target = await self._resolve(session, ref, user.id)
            rows = await session.scalars(
                select(GroupChannel)
                .where(GroupChannel.group_id == target.group_id)
                .order_by(GroupChannel.position.asc(), GroupChannel.created_at.asc())
            )
            return [ChannelRow(c.id, c.name, c.kind) for c in rows]

    # ------------------------------------------------------------------
    # Messaging + real-time
    # ------------------------------------------------------------------

    def _validate_body(self, body: str) -> str:
        body = sanitize_text(body).strip()
        if not body:
            raise GroupError("message is empty")
        if len(body) > self._settings.max_message_length:
            raise GroupError(
                f"message too long (max {self._settings.max_message_length} characters)"
            )
        return body

    async def send_message(
        self, sender: User, ref: str, body: str
    ) -> tuple[GroupMessageRow, str, str]:
        body = self._validate_body(body)
        async with self._db.session() as session:
            target = await self._resolve(session, ref, sender.id)
            message = GroupMessage(
                group_id=target.group_id,
                channel_id=target.channel_id,
                sender_id=sender.id,
                message=body,
            )
            session.add(message)
            await session.flush()
            # Sending advances the sender's own read pointer.
            member = await session.get(GroupMember, (target.group_id, sender.id))
            if member is not None:
                member.last_read_message_id = message.id
            row = GroupMessageRow(
                message.id, message.created_at, sender.username, sender.display_name,
                sender.id, body, False,
            )
            gname, cname = target.group_name, target.channel_name
            self._log.info(
                "group msg id=%s group=%s#%s from=%s", message.id, gname, cname, sender.username
            )
        await self._bus.publish(
            {
                "t": "gmsg",
                "id": str(row.id),
                "group_id": str(target.group_id),
                "group_name": gname,
                "channel_id": str(target.channel_id),
                "channel_name": cname,
                "from_id": str(sender.id),
                "from_name": sender.username,
                "from_display": sender.display_name,
                "body": body,
                "ts": row.ts.isoformat(),
                "mentions": extract_mentions(body),
            }
        )
        return row, gname, cname

    async def history(
        self, user: User, ref: str, limit: int
    ) -> tuple[str, str, list[GroupMessageRow]]:
        async with self._db.session() as session:
            target = await self._resolve(session, ref, user.id)
            rows = await session.execute(
                select(GroupMessage, User.username, User.display_name)
                .join(User, User.id == GroupMessage.sender_id)
                .where(
                    GroupMessage.channel_id == target.channel_id,
                    GroupMessage.deleted.is_(False),
                )
                .order_by(GroupMessage.created_at.desc())
                .limit(limit)
            )
            out = [
                GroupMessageRow(
                    m.id, m.created_at, uname, dname, m.sender_id, m.message,
                    m.edited_at is not None,
                )
                for (m, uname, dname) in rows.all()
            ][::-1]
            # Opening history marks the group read up to the latest message.
            await self._mark_read_latest(session, target.group_id, user.id)
            return target.group_name, target.channel_name, out

    async def search(
        self, user: User, ref: str, query: str, limit: int = 50
    ) -> tuple[str, list[GroupMessageRow]]:
        query = query.strip()
        if not query:
            raise GroupError("usage: /group-search <text>")
        async with self._db.session() as session:
            target = await self._resolve(session, ref, user.id)
            like = f"%{query.lower()}%"
            rows = await session.execute(
                select(GroupMessage, User.username, User.display_name)
                .join(User, User.id == GroupMessage.sender_id)
                .where(
                    GroupMessage.group_id == target.group_id,
                    GroupMessage.deleted.is_(False),
                    func.lower(GroupMessage.message).like(like),
                )
                .order_by(GroupMessage.created_at.desc())
                .limit(limit)
            )
            out = [
                GroupMessageRow(
                    m.id, m.created_at, uname, dname, m.sender_id, m.message,
                    m.edited_at is not None,
                )
                for (m, uname, dname) in rows.all()
            ][::-1]
            return target.group_name, out

    async def open_view(self, user: User, ref: str, history_limit: int) -> GroupView:
        """Resolve a group, gather header + members + recent history, mark read.

        A single round-trip powering the ``/g <group>`` open screen.
        """
        group_name, channel_name = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            channel = await self._get_channel(session, group.id, channel_name)
            owner = await session.get(User, group.owner_id)

            member_count = await session.scalar(
                select(func.count()).select_from(GroupMember).where(
                    GroupMember.group_id == group.id
                )
            )
            unread, mentions = await self._unread_and_mentions(
                session, group.id, member, user.username
            )
            summary = GroupSummary(
                group.id, group.name, group.description, member.role, group.is_public,
                int(member_count or 0), unread, mentions, member.muted,
            )

            channels = await session.scalars(
                select(GroupChannel)
                .where(GroupChannel.group_id == group.id)
                .order_by(GroupChannel.position.asc(), GroupChannel.created_at.asc())
            )
            chan_rows = [ChannelRow(c.id, c.name, c.kind) for c in channels]

            member_rows_q = await session.execute(
                select(User, GroupMember)
                .join(GroupMember, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == group.id)
            )
            members = [
                MemberRow(u.username, u.display_name, m.role, u.is_online, m.muted, u.last_seen)
                for (u, m) in member_rows_q.all()
            ]
            members.sort(key=lambda r: (-ROLE_RANK.get(r.role, 0), not r.online, r.username))

            msgs_q = await session.execute(
                select(GroupMessage, User.username, User.display_name)
                .join(User, User.id == GroupMessage.sender_id)
                .where(
                    GroupMessage.channel_id == channel.id,
                    GroupMessage.deleted.is_(False),
                )
                .order_by(GroupMessage.created_at.desc())
                .limit(history_limit)
            )
            messages = [
                GroupMessageRow(
                    m.id, m.created_at, uname, dname, m.sender_id, m.message,
                    m.edited_at is not None,
                )
                for (m, uname, dname) in msgs_q.all()
            ][::-1]

            await self._mark_read_latest(session, group.id, user.id)
            return GroupView(summary, owner.username if owner else "?", channel.name,
                             chan_rows, members, messages)

    async def _mark_read_latest(self, session, group_id: uuid.UUID, user_id: uuid.UUID) -> None:
        latest = await session.scalar(
            select(GroupMessage.id)
            .where(GroupMessage.group_id == group_id, GroupMessage.deleted.is_(False))
            .order_by(GroupMessage.created_at.desc())
            .limit(1)
        )
        member = await session.get(GroupMember, (group_id, user_id))
        if member is not None and latest is not None:
            member.last_read_message_id = latest

    async def mark_read(self, user_id: uuid.UUID, group_id: uuid.UUID) -> None:
        async with self._db.session() as session:
            await self._mark_read_latest(session, group_id, user_id)

    # ------------------------------------------------------------------
    # Directory / info
    # ------------------------------------------------------------------

    async def list_my_groups(self, user: User) -> list[GroupSummary]:
        async with self._db.session() as session:
            memberships = await session.execute(
                select(Group, GroupMember)
                .join(GroupMember, GroupMember.group_id == Group.id)
                .where(GroupMember.user_id == user.id)
                .order_by(Group.name.asc())
            )
            summaries: list[GroupSummary] = []
            for group, member in memberships.all():
                members = await session.scalar(
                    select(func.count()).select_from(GroupMember).where(
                        GroupMember.group_id == group.id
                    )
                )
                unread, mentions = await self._unread_and_mentions(
                    session, group.id, member, user.username
                )
                summaries.append(
                    GroupSummary(
                        group.id, group.name, group.description, member.role,
                        group.is_public, int(members or 0), unread, mentions, member.muted,
                    )
                )
            return summaries

    async def group_info(self, user: User, ref: str) -> tuple[GroupSummary, str, list[ChannelRow]]:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            member = await self._get_member(session, group.id, user.id)
            owner = await session.get(User, group.owner_id)
            members = await session.scalar(
                select(func.count()).select_from(GroupMember).where(
                    GroupMember.group_id == group.id
                )
            )
            unread, mentions = await self._unread_and_mentions(
                session, group.id, member, user.username
            )
            channels = await session.scalars(
                select(GroupChannel)
                .where(GroupChannel.group_id == group.id)
                .order_by(GroupChannel.position.asc())
            )
            chan_rows = [ChannelRow(c.id, c.name, c.kind) for c in channels]
            summary = GroupSummary(
                group.id, group.name, group.description, member.role, group.is_public,
                int(members or 0), unread, mentions, member.muted,
            )
            return summary, owner.username if owner else "?", chan_rows

    async def list_members(self, user: User, ref: str) -> tuple[str, list[MemberRow]]:
        group_name, _ = split_ref(ref)
        async with self._db.session() as session:
            group = await self._get_group(session, group_name)
            await self._get_member(session, group.id, user.id)  # membership gate
            rows = await session.execute(
                select(User, GroupMember)
                .join(GroupMember, GroupMember.user_id == User.id)
                .where(GroupMember.group_id == group.id)
                .order_by(User.is_online.desc(), User.username.asc())
            )
            members = [
                MemberRow(u.username, u.display_name, m.role, u.is_online, m.muted, u.last_seen)
                for (u, m) in rows.all()
            ]
            # owner/admin first, then online, then name
            members.sort(
                key=lambda r: (-ROLE_RANK.get(r.role, 0), not r.online, r.username)
            )
            return group.name, members

    # ------------------------------------------------------------------
    # Membership cache (used by the app to filter live events)
    # ------------------------------------------------------------------

    async def membership(self, user_id: uuid.UUID) -> list[tuple[uuid.UUID, str, bool]]:
        """[(group_id, group_name, muted)] for every group the user belongs to."""
        async with self._db.session() as session:
            rows = await session.execute(
                select(GroupMember.group_id, Group.name, GroupMember.muted)
                .join(Group, Group.id == GroupMember.group_id)
                .where(GroupMember.user_id == user_id)
            )
            return [(gid, name, bool(m)) for gid, name, m in rows.all()]

    # ------------------------------------------------------------------
    # Event publishing
    # ------------------------------------------------------------------

    async def _publish_meta(
        self,
        sub: str,
        group_id: uuid.UUID,
        group_name: str,
        actor: User,
        target_id: uuid.UUID | None = None,
        target_name: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        event: dict[str, Any] = {
            "t": "gmeta",
            "sub": sub,
            "group_id": str(group_id),
            "group_name": group_name,
            "actor_id": str(actor.id),
            "actor_name": actor.username,
        }
        if target_id is not None:
            event["target_id"] = str(target_id)
        if target_name is not None:
            event["target_name"] = target_name
        if extra:
            event.update(extra)
        await self._bus.publish(event)
