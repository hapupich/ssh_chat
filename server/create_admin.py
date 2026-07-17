"""Bootstrap the admin account from ADMIN_* environment variables.

Run at container start (see docker/entrypoint.sh):

    python -m server.create_admin

* If the user does not exist it is created with the configured password.
* If it exists it is promoted to admin (the password is left untouched).
* If ADMIN_USERNAME / ADMIN_PASSWORD are unset, this is a no-op.
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from server.auth import AuthService, AuthError
from server.config import Settings
from server.database import Database
from server.logger import setup_logging
from server.models import User


async def main() -> int:
    settings = Settings.from_env()
    setup_logging(settings.log_dir)

    if not settings.admin_username or not settings.admin_password:
        print("create_admin: ADMIN_USERNAME/ADMIN_PASSWORD not set — skipping")
        return 0

    db = Database(settings)
    try:
        async with db.session() as session:
            existing = await session.scalar(
                select(User).where(User.username == settings.admin_username.lower())
            )
            if existing is not None:
                if not existing.is_admin:
                    existing.is_admin = True
                    print(f"create_admin: promoted existing user '{existing.username}'")
                else:
                    print(f"create_admin: admin '{existing.username}' already present")
                return 0

        auth = AuthService(db, settings)
        try:
            user = await auth.register(
                settings.admin_username,
                settings.admin_display_name,
                settings.admin_password,
            )
        except AuthError as exc:
            print(f"create_admin: cannot create admin: {exc}", file=sys.stderr)
            return 1

        async with db.session() as session:
            row = await session.get(User, user.id)
            if row is not None:
                row.is_admin = True
        print(f"create_admin: created admin '{user.username}'")
        return 0
    finally:
        await db.dispose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
