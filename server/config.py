"""Application configuration.

Everything is driven by environment variables so the whole stack can be
configured from a single ``.env`` file (see ``.env.example``).

Inside the container OpenSSH wipes the environment before running the
ForceCommand, so we additionally load ``MESSENGER_ENV_FILE`` (written by
``docker/entrypoint.sh`` at boot) before reading any value.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

APP_NAME = "SSH CHAT"
APP_VERSION = "1.0.0"


def _load_env_files() -> None:
    """Load ``.env`` (dev) and the sshd-safe env file (prod container)."""
    load_dotenv(override=False)
    env_file = os.environ.get("MESSENGER_ENV_FILE", "/etc/messenger/env")
    if env_file and Path(env_file).is_file():
        load_dotenv(env_file, override=False)


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable, fully-resolved application settings."""

    db_url: str
    log_dir: Path
    ssh_port: int
    max_message_length: int
    history_page_size: int
    login_max_attempts: int
    login_lock_minutes: int
    default_theme: str
    admin_username: str | None
    admin_password: str | None
    admin_display_name: str

    @property
    def database_url(self) -> str:
        """SQLAlchemy URL (asyncpg driver)."""
        return self.db_url

    @property
    def asyncpg_dsn(self) -> str:
        """Raw DSN for direct asyncpg connections (LISTEN/NOTIFY bus)."""
        return self.db_url.replace("postgresql+asyncpg://", "postgresql://", 1)

    @classmethod
    def from_env(cls) -> "Settings":
        _load_env_files()

        url = os.environ.get("DATABASE_URL")
        if url:
            if url.startswith("postgresql://"):
                url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        else:
            host = os.environ.get("POSTGRES_HOST", "localhost")
            port = _int("POSTGRES_PORT", 5432)
            db = os.environ.get("POSTGRES_DB", "messenger")
            user = quote_plus(os.environ.get("POSTGRES_USER", "messenger"))
            password = quote_plus(os.environ.get("POSTGRES_PASSWORD", "messenger"))
            url = f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{db}"

        return cls(
            db_url=url,
            log_dir=Path(os.environ.get("LOG_DIR", "./logs")),
            ssh_port=_int("SSH_PORT", 2222),
            max_message_length=max(1, _int("MAX_MESSAGE_LENGTH", 2000)),
            history_page_size=max(1, _int("HISTORY_PAGE_SIZE", 50)),
            login_max_attempts=max(1, _int("LOGIN_MAX_ATTEMPTS", 5)),
            login_lock_minutes=max(1, _int("LOGIN_LOCK_MINUTES", 15)),
            default_theme=os.environ.get("DEFAULT_THEME", "dark"),
            admin_username=os.environ.get("ADMIN_USERNAME") or None,
            admin_password=os.environ.get("ADMIN_PASSWORD") or None,
            admin_display_name=os.environ.get("ADMIN_DISPLAY_NAME", "Administrator"),
        )
