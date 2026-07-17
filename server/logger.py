"""Structured file logging.

Four separate channels, each with its own file:

* ``auth``        — registrations, logins, lockouts, password changes
* ``connections`` — SSH session open/close, presence
* ``messages``    — message ids and routing metadata (never bodies)
* ``errors``      — unexpected exceptions

Nothing is ever written to stdout/stderr: those belong to the terminal UI.
"""

from __future__ import annotations

import logging
from pathlib import Path

_CHANNELS: dict[str, str] = {
    "auth": "auth.log",
    "connections": "connections.log",
    "messages": "messages.log",
    "errors": "errors.log",
}

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def _resolve_writable_dir(preferred: Path) -> Path:
    """Return the first directory we can actually *write* a file into.

    Checking ``mkdir`` alone is not enough: the configured directory may
    exist and be listable yet still reject writes (e.g. log files owned by
    root while the session runs as an unprivileged user). We probe with a
    real open() so every channel shares one genuinely writable location,
    rather than silently degrading individual channels to NullHandler and
    dropping tracebacks on the floor.
    """
    candidates = [preferred, Path.home() / ".ssh-chat-logs", Path("/tmp/ssh-chat-logs")]
    for candidate in candidates:
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            probe = candidate / ".write-test"
            with open(probe, "a", encoding="utf-8"):
                pass
            try:
                probe.unlink()
            except OSError:
                pass
            return candidate
        except OSError:
            continue
    return preferred  # nothing worked; handlers below will no-op safely


def setup_logging(log_dir: Path) -> None:
    """Initialise every channel. Safe to call multiple times."""
    log_dir = _resolve_writable_dir(log_dir)

    formatter = logging.Formatter(_FORMAT)
    for channel, filename in _CHANNELS.items():
        logger = logging.getLogger(f"messenger.{channel}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if logger.handlers:  # already configured
            continue
        try:
            handler: logging.Handler = logging.FileHandler(log_dir / filename, encoding="utf-8")
        except OSError:
            handler = logging.NullHandler()
        handler.setFormatter(formatter)
        logger.addHandler(handler)


def get_logger(channel: str) -> logging.Logger:
    """Return one of the pre-configured channel loggers."""
    if channel not in _CHANNELS:
        raise ValueError(f"unknown log channel: {channel!r}")
    return logging.getLogger(f"messenger.{channel}")
