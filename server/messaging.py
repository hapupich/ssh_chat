"""Messaging: persistence + real-time fan-out.

Real-time design
----------------
Every SSH connection is its own Python process (spawned by sshd's
ForceCommand). Processes never talk to each other directly — they all
LISTEN on a single PostgreSQL notification channel (``chat_events``) and
publish JSON events with ``pg_notify``. Delivery is push-based and
instant; there is no polling anywhere.

Event types (``t`` field):

* ``msg``       — private message
* ``bcast``     — admin broadcast
* ``presence``  — user came online / went offline
* ``typing``    — typing indicator
* ``delivered`` — delivery receipt for a message id
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable

import asyncpg
from sqlalchemy import func, or_, select

from server.config import Settings
from server.database import Database
from server.logger import get_logger
from server.models import BlockedUser, Message, User, utcnow

CHANNEL = "chat_events"

# Strip terminal control characters (except plain whitespace) from any
# user-supplied text before it is stored or rendered.
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_text(text: str) -> str:
    return _CONTROL_RE.sub("", text)


class MessagingError(Exception):
    """User-facing messaging failure. The message is safe to display."""


EventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class EventBus:
    """Thin wrapper around one asyncpg connection doing LISTEN/NOTIFY."""

    def __init__(self, dsn: str, handler: EventHandler) -> None:
        self._dsn = dsn
        self._handler = handler
        self._conn: asyncpg.Connection | None = None
        self._lock = asyncio.Lock()
        self._log = get_logger("errors")

    async def start(self) -> None:
        self._conn = await asyncpg.connect(self._dsn)
        await self._conn.add_listener(CHANNEL, self._on_notify)

    def _on_notify(
        self, conn: asyncpg.Connection, pid: int, channel: str, payload: str
    ) -> None:
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            return
        asyncio.get_running_loop().create_task(self._dispatch(event))

    async def _dispatch(self, event: dict[str, Any]) -> None:
        try:
            await self._handler(event)
        except Exception:  # never let one bad event kill the loop
            self._log.exception("event handler failed: %r", event.get("t"))

    async def publish(self, event: dict[str, Any]) -> None:
        if self._conn is None:
            return
        payload = json.dumps(event, separators=(",", ":"), default=str)
        # asyncpg connections are not safe for concurrent use.
        async with self._lock:
            await self._conn.execute("SELECT pg_notify($1, $2)", CHANNEL, payload)

    async def stop(self) -> None:
        if self._conn is not None:
            try:
                await self._conn.remove_listener(CHANNEL, self._on_notify)
                await self._conn.close()
            except Exception:
                pass
            self._conn = None


class MessageService:
    def __init__(self, db: Database, bus: EventBus, settings: Settings) -> None:
        self._db = db
        self._bus = bus
        self._settings = settings
        self._log = get_logger("messages")

    # ------------------------------------------------------------------
    # Sending
    # ------------------------------------------------------------------

    def _validate_body(self, body: str) -> str:
        body = sanitize_text(body).strip()
        if not body:
            raise MessagingError("message is empty")
        if len(body) > self._settings.max_message_length:
            raise MessagingError(
                f"message too long (max {self._settings.max_message_length} characters)"
            )
        return body

    async def send_private(self, sender: User, recipient_username: str, body: str) -> Message:
        body = self._validate_body(body)
        recipient_username = recipient_username.strip().lower()

        async with self._db.session() as session:
            recipient = await session.scalar(
                select(User).where(User.username == recipient_username)
            )
            if recipient is None:
                raise MessagingError(f"no such user: {recipient_username}")
            if recipient.id == sender.id:
                raise MessagingError("you cannot message yourself")

            # Hard block by the recipient -> refuse delivery.
            hard_block = await session.scalar(
                select(BlockedUser).where(
                    BlockedUser.blocker_id == recipient.id,
                    BlockedUser.blocked_id == sender.id,
                    BlockedUser.muted.is_(False),
                )
            )
            if hard_block is not None:
                raise MessagingError(f"{recipient.username} is not accepting your messages")

            # Sender blocked the recipient themselves.
            own_block = await session.scalar(
                select(BlockedUser).where(
                    BlockedUser.blocker_id == sender.id,
                    BlockedUser.blocked_id == recipient.id,
                    BlockedUser.muted.is_(False),
                )
            )
            if own_block is not None:
                raise MessagingError(
                    f"you blocked {recipient.username} — /unblock them first"
                )

            message = Message(sender_id=sender.id, recipient_id=recipient.id, body=body)
            session.add(message)
            await session.flush()
            msg_id, created_at = message.id, message.created_at

        await self._bus.publish(
            {
                "t": "msg",
                "id": str(msg_id),
                "from_id": str(sender.id),
                "from_name": sender.username,
                "from_display": sender.display_name,
                "to_id": str(recipient.id),
                "to_name": recipient.username,
                "body": body,
                "ts": created_at.isoformat(),
            }
        )
        self._log.info("msg id=%s %s -> %s", msg_id, sender.username, recipient.username)
        return message

    async def send_broadcast(self, sender: User, body: str) -> Message:
        if not sender.is_admin:
            raise MessagingError("only admins can broadcast")
        body = self._validate_body(body)

        async with self._db.session() as session:
            message = Message(
                sender_id=sender.id, recipient_id=None, body=body, is_broadcast=True
            )
            session.add(message)
            await session.flush()
            msg_id, created_at = message.id, message.created_at

        await self._bus.publish(
            {
                "t": "bcast",
                "id": str(msg_id),
                "from_id": str(sender.id),
                "from_name": sender.username,
                "from_display": sender.display_name,
                "body": body,
                "ts": created_at.isoformat(),
            }
        )
        self._log.info("broadcast id=%s from=%s", msg_id, sender.username)
        return message

    # ------------------------------------------------------------------
    # Reading / receipts
    # ------------------------------------------------------------------

    async def resolve_user(self, username: str) -> User | None:
        async with self._db.session() as session:
            return await session.scalar(
                select(User).where(User.username == username.strip().lower())
            )

    async def history(
        self, me: User, peer_username: str, limit: int
    ) -> tuple[User, list[Message]]:
        """Two-way history with ``peer``; marks incoming messages read."""
        async with self._db.session() as session:
            peer = await session.scalar(
                select(User).where(User.username == peer_username.strip().lower())
            )
            if peer is None:
                raise MessagingError(f"no such user: {peer_username}")

            rows = await session.scalars(
                select(Message)
                .where(
                    or_(
                        (Message.sender_id == me.id) & (Message.recipient_id == peer.id),
                        (Message.sender_id == peer.id) & (Message.recipient_id == me.id),
                    )
                )
                .order_by(Message.created_at.desc())
                .limit(limit)
            )
            messages = list(rows)[::-1]

            now = utcnow()
            for m in messages:
                if m.recipient_id == me.id and m.read_at is None:
                    m.read_at = now
                    if m.delivered_at is None:
                        m.delivered_at = now
            return peer, messages

    async def unread_summary(self, user_id: uuid.UUID) -> list[tuple[str, str, int]]:
        """[(username, display_name, count)] of unread messages per sender."""
        async with self._db.session() as session:
            rows = await session.execute(
                select(User.username, User.display_name, func.count(Message.id))
                .join(User, User.id == Message.sender_id)
                .where(Message.recipient_id == user_id, Message.read_at.is_(None))
                .group_by(User.username, User.display_name)
                .order_by(func.count(Message.id).desc())
            )
            return [(u, d, int(c)) for u, d, c in rows.all()]

    async def mark_delivered(self, message_id: uuid.UUID, read: bool = False) -> None:
        async with self._db.session() as session:
            message = await session.get(Message, message_id)
            if message is None:
                return
            now = utcnow()
            if message.delivered_at is None:
                message.delivered_at = now
            if read and message.read_at is None:
                message.read_at = now
            sender_id = message.sender_id
        await self._bus.publish(
            {"t": "delivered", "id": str(message_id), "to_id": str(sender_id), "read": read}
        )

    # ------------------------------------------------------------------
    # Block / mute
    # ------------------------------------------------------------------

    async def set_block(self, me: User, username: str, muted: bool) -> User:
        async with self._db.session() as session:
            target = await session.scalar(
                select(User).where(User.username == username.strip().lower())
            )
            if target is None:
                raise MessagingError(f"no such user: {username}")
            if target.id == me.id:
                raise MessagingError("you cannot block yourself")
            existing = await session.scalar(
                select(BlockedUser).where(
                    BlockedUser.blocker_id == me.id, BlockedUser.blocked_id == target.id
                )
            )
            if existing is None:
                session.add(BlockedUser(blocker_id=me.id, blocked_id=target.id, muted=muted))
            else:
                existing.muted = muted
            return target

    async def clear_block(self, me: User, username: str, muted: bool) -> User:
        async with self._db.session() as session:
            target = await session.scalar(
                select(User).where(User.username == username.strip().lower())
            )
            if target is None:
                raise MessagingError(f"no such user: {username}")
            existing = await session.scalar(
                select(BlockedUser).where(
                    BlockedUser.blocker_id == me.id,
                    BlockedUser.blocked_id == target.id,
                    BlockedUser.muted.is_(muted),
                )
            )
            if existing is None:
                kind = "muted" if muted else "blocked"
                raise MessagingError(f"{target.username} is not {kind}")
            await session.delete(existing)
            return target

    async def list_blocks(self, me_id: uuid.UUID) -> list[tuple[str, bool]]:
        """[(username, muted)] of everyone I have blocked or muted."""
        async with self._db.session() as session:
            rows = await session.execute(
                select(User.username, BlockedUser.muted)
                .join(User, User.id == BlockedUser.blocked_id)
                .where(BlockedUser.blocker_id == me_id)
                .order_by(User.username)
            )
            return [(u, bool(m)) for u, m in rows.all()]

    async def blocked_and_muted_ids(
        self, me_id: uuid.UUID
    ) -> tuple[set[uuid.UUID], set[uuid.UUID]]:
        """(hard-blocked ids, muted ids) — cached by the app for live filtering."""
        async with self._db.session() as session:
            rows = await session.execute(
                select(BlockedUser.blocked_id, BlockedUser.muted).where(
                    BlockedUser.blocker_id == me_id
                )
            )
            blocked: set[uuid.UUID] = set()
            muted: set[uuid.UUID] = set()
            for blocked_id, is_muted in rows.all():
                (muted if is_muted else blocked).add(blocked_id)
            return blocked, muted


def parse_ts(value: str) -> datetime:
    """Parse an ISO timestamp from an event payload."""
    return datetime.fromisoformat(value)
