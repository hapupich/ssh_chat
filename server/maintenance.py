"""Startup maintenance: close sessions left open by a crash/restart.

Run once at container boot, before sshd starts accepting connections:

    python -m server.maintenance
"""

from __future__ import annotations

import asyncio

from server.config import Settings
from server.database import Database
from server.logger import setup_logging
from server.sessions import PresenceService


async def main() -> None:
    settings = Settings.from_env()
    setup_logging(settings.log_dir)
    db = Database(settings)
    try:
        closed = await PresenceService(db).cleanup_stale_sessions()
        print(f"maintenance: closed {closed} stale session(s)")
    finally:
        await db.dispose()


if __name__ == "__main__":
    asyncio.run(main())
