"""Authentication: registration, login, password changes.

* bcrypt for password hashing (executed in a thread so the event loop
  never blocks on the ~100 ms hash).
* Persistent rate limiting: after N failed logins the account is locked
  for a configurable number of minutes. The lock lives in the database,
  so reconnecting does not reset it.
* Strict input validation on usernames, display names and passwords.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from datetime import timedelta

import bcrypt
from sqlalchemy import func, select

from server.config import Settings
from server.database import Database
from server.logger import get_logger
from server.models import User, utcnow

USERNAME_RE = re.compile(r"^[a-zA-Z0-9_]{3,32}$")
RESERVED_USERNAMES = frozenset({"all", "everyone", "system", "server", "broadcast", "you", "me"})

_MAX_PASSWORD_BYTES = 72  # bcrypt hard limit
_MIN_PASSWORD_LEN = 8


class AuthError(Exception):
    """User-facing authentication failure. The message is safe to display."""


def _hash_password_sync(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def _verify_password_sync(password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("ascii"))
    except ValueError:
        return False


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_hash_password_sync, password)


async def verify_password(password: str, password_hash: str) -> bool:
    return await asyncio.to_thread(_verify_password_sync, password, password_hash)


def validate_username(username: str) -> str:
    username = username.strip().lower()
    if not USERNAME_RE.match(username):
        raise AuthError("username must be 3-32 characters: letters, digits, underscore")
    if username in RESERVED_USERNAMES:
        raise AuthError("that username is reserved")
    return username


def validate_display_name(name: str) -> str:
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not (1 <= len(name) <= 64):
        raise AuthError("display name must be 1-64 printable characters")
    return name


def validate_password(password: str) -> str:
    if len(password) < _MIN_PASSWORD_LEN:
        raise AuthError(f"password must be at least {_MIN_PASSWORD_LEN} characters")
    if len(password.encode("utf-8")) > _MAX_PASSWORD_BYTES:
        raise AuthError("password too long (max 72 bytes)")
    return password


class AuthService:
    def __init__(self, db: Database, settings: Settings) -> None:
        self._db = db
        self._settings = settings
        self._log = get_logger("auth")

    async def register(self, username: str, display_name: str, password: str) -> User:
        username = validate_username(username)
        display_name = validate_display_name(display_name)
        validate_password(password)
        password_hash = await hash_password(password)

        async with self._db.session() as session:
            exists = await session.scalar(
                select(func.count()).select_from(User).where(User.username == username)
            )
            if exists:
                raise AuthError("username already taken")
            user = User(
                username=username,
                display_name=display_name,
                password_hash=password_hash,
                theme=self._settings.default_theme,
            )
            session.add(user)
            await session.flush()
            self._log.info("registered user=%s id=%s", username, user.id)
            return user

    async def login(self, username: str, password: str) -> User:
        try:
            username = validate_username(username)
        except AuthError:
            raise AuthError("invalid credentials") from None

        async with self._db.session() as session:
            user = await session.scalar(select(User).where(User.username == username))
            now = utcnow()

            if user is None:
                # Still burn a bcrypt round so response timing does not
                # reveal whether the username exists.
                await verify_password(password, _DUMMY_HASH)
                self._log.warning("login failed (unknown user) username=%s", username)
                raise AuthError("invalid credentials")

            if user.locked_until is not None and user.locked_until > now:
                remaining = int((user.locked_until - now).total_seconds() // 60) + 1
                self._log.warning("login refused (locked) username=%s", username)
                raise AuthError(f"account locked — try again in ~{remaining} min")

            if not await verify_password(password, user.password_hash):
                user.failed_logins += 1
                if user.failed_logins >= self._settings.login_max_attempts:
                    user.locked_until = now + timedelta(
                        minutes=self._settings.login_lock_minutes
                    )
                    user.failed_logins = 0
                    self._log.warning("account locked username=%s", username)
                self._log.warning("login failed (bad password) username=%s", username)
                raise AuthError("invalid credentials")

            user.failed_logins = 0
            user.locked_until = None
            user.last_seen = now
            self._log.info("login ok username=%s id=%s", username, user.id)
            return user

    async def change_password(self, user_id: uuid.UUID, old: str, new: str) -> None:
        validate_password(new)
        new_hash = await hash_password(new)
        async with self._db.session() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise AuthError("user not found")
            if not await verify_password(old, user.password_hash):
                self._log.warning("password change failed (bad old) user=%s", user.username)
                raise AuthError("current password is incorrect")
            user.password_hash = new_hash
            self._log.info("password changed user=%s", user.username)

    async def set_display_name(self, user_id: uuid.UUID, display_name: str) -> str:
        display_name = validate_display_name(display_name)
        async with self._db.session() as session:
            user = await session.get(User, user_id)
            if user is None:
                raise AuthError("user not found")
            user.display_name = display_name
        return display_name

    async def set_theme(self, user_id: uuid.UUID, theme: str) -> None:
        async with self._db.session() as session:
            user = await session.get(User, user_id)
            if user is not None:
                user.theme = theme


# Decoy hash verified for unknown usernames to equalise response timing.
_DUMMY_HASH = bcrypt.hashpw(b"decoy-password-0000", bcrypt.gensalt(rounds=12)).decode("ascii")
