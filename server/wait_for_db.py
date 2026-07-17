"""Block until PostgreSQL accepts connections (used by entrypoint.sh)."""

from __future__ import annotations

import asyncio
import sys

import asyncpg

from server.config import Settings

TIMEOUT_SECONDS = 60


async def main() -> int:
    settings = Settings.from_env()
    deadline = asyncio.get_running_loop().time() + TIMEOUT_SECONDS
    attempt = 0
    while True:
        attempt += 1
        try:
            conn = await asyncpg.connect(settings.asyncpg_dsn, timeout=5)
            await conn.close()
            print(f"wait_for_db: postgres is up (attempt {attempt})")
            return 0
        except Exception as exc:
            if asyncio.get_running_loop().time() > deadline:
                print(f"wait_for_db: giving up after {TIMEOUT_SECONDS}s: {exc}", file=sys.stderr)
                return 1
            await asyncio.sleep(1)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
