"""Session tracking and presence.

Every SSH connection creates a row in ``sessions`` when its user logs in
and closes it on disconnect/logout. A user is *online* while they have at
least one open session. ``last_seen`` is refreshed when the final session
closes.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from server.database import Database
from server.logger import get_logger
from server.models import Session, User, utcnow


class PresenceService:
    def __init__(self, db: Database) -> None:
        self._db = db
        self._log = get_logger("connections")

    async def open_session(self, user_id: uuid.UUID, remote_addr: str | None) -> uuid.UUID:
        """Register a live session; marks the user online."""
        async with self._db.session() as session:
            row = Session(user_id=user_id, remote_addr=remote_addr)
            session.add(row)
            user = await session.get(User, user_id)
            if user is not None:
                user.is_online = True
                user.last_seen = utcnow()
            await session.flush()
            self._log.info(
                "session open id=%s user=%s addr=%s", row.id, user_id, remote_addr or "?"
            )
            return row.id

    async def close_session(self, session_id: uuid.UUID) -> bool:
        """Close a session. Returns True if the user is now fully offline."""
        async with self._db.session() as session:
            row = await session.get(Session, session_id)
            if row is None or row.disconnected_at is not None:
                return False
            row.disconnected_at = utcnow()
            went_offline = False
            if row.user_id is not None:
                still_open = await session.scalar(
                    select(func.count())
                    .select_from(Session)
                    .where(
                        Session.user_id == row.user_id,
                        Session.disconnected_at.is_(None),
                        Session.id != session_id,
                    )
                )
                if not still_open:
                    user = await session.get(User, row.user_id)
                    if user is not None:
                        user.is_online = False
                        user.last_seen = utcnow()
                    went_offline = True
            self._log.info("session close id=%s user=%s", session_id, row.user_id)
            return went_offline

    async def online_count(self) -> int:
        """Distinct users with at least one live session."""
        async with self._db.session() as session:
            count = await session.scalar(
                select(func.count(func.distinct(Session.user_id))).where(
                    Session.disconnected_at.is_(None), Session.user_id.is_not(None)
                )
            )
            return int(count or 0)

    async def list_users(self, query: str | None = None) -> list[User]:
        """User directory, online first, then alphabetical."""
        async with self._db.session() as session:
            stmt = select(User)
            if query:
                like = f"%{query.strip().lower()}%"
                stmt = stmt.where(
                    (func.lower(User.username).like(like))
                    | (func.lower(User.display_name).like(like))
                )
            stmt = stmt.order_by(User.is_online.desc(), User.username.asc()).limit(200)
            result = await session.scalars(stmt)
            return list(result)

    async def cleanup_stale_sessions(self) -> int:
        """Close sessions left dangling by a crashed/killed container."""
        async with self._db.session() as session:
            rows = await session.scalars(
                select(Session).where(Session.disconnected_at.is_(None))
            )
            count = 0
            for row in rows:
                row.disconnected_at = utcnow()
                count += 1
            users = await session.scalars(select(User).where(User.is_online.is_(True)))
            for user in users:
                user.is_online = False
            if count:
                self._log.info("cleaned %d stale sessions", count)
            return count
