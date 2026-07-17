"""Terminal UI over a raw PTY.

The app runs directly on the SSH session's PTY (stdin/stdout). We put the
terminal into raw *input* mode (no echo, no line buffering) but keep
output post-processing (ONLCR) enabled so ``\\n`` still moves to column 0.

Rendering model — classic IRC style:

* Incoming events are printed as lines/panels above a persistent input
  prompt. When an async event arrives we clear the prompt line, print,
  and redraw the prompt with the current buffer intact.
* A tiny line editor handles backspace, Ctrl+U, Ctrl+L, Ctrl+C/Ctrl+D
  and silently swallows ANSI escape sequences sent by the client, so a
  hostile terminal can't inject control codes into the stream.
"""

from __future__ import annotations

import asyncio
import codecs
import os
import re
import sys
import termios
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from rich import box
from rich.console import Console, RenderableType
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from server.config import APP_NAME, APP_VERSION

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize(text: str) -> str:
    """Remove terminal control characters from untrusted text."""
    return _CONTROL_RE.sub("", text)


def fmt_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%H:%M:%S")


def fmt_date(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# ----------------------------------------------------------------------
# Themes
# ----------------------------------------------------------------------


@dataclass(frozen=True)
class ThemeSpec:
    name: str
    primary: str  # main accent (borders, own nick)
    accent: str  # highlights, peer nicks
    ok: str
    warn: str
    error: str
    dim: str
    prompt: str


THEMES: dict[str, ThemeSpec] = {
    "dark": ThemeSpec("dark", "cyan", "bright_cyan", "green", "yellow", "red", "grey58", "bright_cyan"),
    "matrix": ThemeSpec("matrix", "green", "bright_green", "bright_green", "yellow", "red", "green4", "bright_green"),
    "amber": ThemeSpec("amber", "dark_orange", "orange1", "green", "yellow", "red", "grey58", "orange1"),
    "mono": ThemeSpec("mono", "white", "bright_white", "white", "white", "bright_white", "grey58", "white"),
}

LOGO = r"""
  ███████╗███████╗██╗  ██╗   ██████╗██╗  ██╗ █████╗ ████████╗
  ██╔════╝██╔════╝██║  ██║  ██╔════╝██║  ██║██╔══██╗╚══██╔══╝
  ███████╗███████╗███████║  ██║     ███████║███████║   ██║
  ╚════██║╚════██║██╔══██║  ██║     ██╔══██║██╔══██║   ██║
  ███████║███████║██║  ██║  ╚██████╗██║  ██║██║  ██║   ██║
  ╚══════╝╚══════╝╚═╝  ╚═╝   ╚═════╝╚═╝  ╚═╝╚═╝  ╚═╝   ╚═╝
"""


class _EOFSentinel:
    pass


_EOF = _EOFSentinel()


class TerminalUI:
    """Raw-mode terminal renderer + async line editor."""

    def __init__(self, theme: str = "dark", max_input: int = 2048) -> None:
        self.console = Console(
            file=sys.stdout, force_terminal=True, highlight=False, emoji=False
        )
        self.theme: ThemeSpec = THEMES.get(theme, THEMES["dark"])
        self._max_input = max_input
        self._fd = sys.stdin.fileno()
        self._saved_attrs: Optional[list] = None
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="ignore")
        self._esc_state = 0  # 0=normal 1=after ESC 2=inside CSI
        self._buffer: list[str] = []
        self._prompt: Optional[Text] = None
        self._password = False
        self._line_q: asyncio.Queue[str | _EOFSentinel] = asyncio.Queue()
        self._typing_from: Optional[str] = None
        self._typing_task: Optional[asyncio.Task] = None
        self._started = False
        self._closed = False  # PTY gone (client disconnected) → writes no-op
        # Hooks the app can attach.
        self.on_input_changed: Optional[Callable[[str], None]] = None
        self.on_clear: Optional[Callable[[], None]] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def set_theme(self, name: str) -> None:
        """Switch the active color theme; unknown names keep the current one."""
        self.theme = THEMES.get(name, self.theme)

    def start(self) -> None:
        self._saved_attrs = termios.tcgetattr(self._fd)
        mode = termios.tcgetattr(self._fd)
        # Raw-ish input: no echo, no canonical mode, no signals, no flow
        # control. Output flags untouched so \n -> \r\n still happens.
        mode[0] &= ~(
            termios.BRKINT | termios.ICRNL | termios.INPCK | termios.ISTRIP | termios.IXON
        )
        mode[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
        mode[6][termios.VMIN] = 1
        mode[6][termios.VTIME] = 0
        termios.tcsetattr(self._fd, termios.TCSANOW, mode)
        asyncio.get_running_loop().add_reader(self._fd, self._on_readable)
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        try:
            asyncio.get_running_loop().remove_reader(self._fd)
        except Exception:
            pass
        if self._saved_attrs is not None:
            try:
                # TCSANOW, not TCSADRAIN: DRAIN blocks until the peer reads
                # the pty output buffer, so a stalled SSH client would wedge
                # the process in teardown forever.
                termios.tcsetattr(self._fd, termios.TCSANOW, self._saved_attrs)
            except termios.error:
                pass
        try:
            self.console.file.write("\r\n")
            self.console.file.flush()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Input pipeline
    # ------------------------------------------------------------------

    def _on_readable(self) -> None:
        try:
            data = os.read(self._fd, 4096)
        except OSError:
            data = b""
        if not data:  # EOF: SSH connection dropped
            self._push_eof()
            return
        for ch in self._decoder.decode(data):
            self._feed_char(ch)

    def _push_eof(self) -> None:
        self._line_q.put_nowait(_EOF)

    def _feed_char(self, ch: str) -> None:
        # Swallow escape sequences (arrows, function keys, pasted ANSI).
        if self._esc_state == 1:
            self._esc_state = 2 if ch in "[O" else 0
            return
        if self._esc_state == 2:
            if "@" <= ch <= "~":
                self._esc_state = 0
            return
        if ch == "\x1b":
            self._esc_state = 1
            return

        if ch in ("\r", "\n"):
            self._submit_line()
        elif ch in ("\x7f", "\x08"):  # backspace
            if self._buffer:
                self._buffer.pop()
                self._notify_input()
                self._redraw_input()
        elif ch == "\x15":  # Ctrl+U — clear line
            self._buffer.clear()
            self._notify_input()
            self._redraw_input()
        elif ch == "\x0c":  # Ctrl+L — clear screen
            self.clear()
            if self.on_clear:
                self.on_clear()
            self._redraw_input()
        elif ch == "\x03":  # Ctrl+C — disconnect
            self._push_eof()
        elif ch == "\x04":  # Ctrl+D — disconnect when line empty
            if not self._buffer:
                self._push_eof()
        elif ch >= " ":
            if len(self._buffer) < self._max_input:
                self._buffer.append(ch)
                self._notify_input()
                self._redraw_input()

    def _notify_input(self) -> None:
        if self.on_input_changed and not self._password:
            try:
                self.on_input_changed("".join(self._buffer))
            except Exception:
                pass

    def _submit_line(self) -> None:
        line = "".join(self._buffer)
        self._buffer.clear()
        self._prompt = None  # stop redrawing until the next read_line
        if not self._guarded_write("\r\n", flush=True):
            return
        self._line_q.put_nowait(line)

    async def read_line(self, prompt: str | Text, password: bool = False) -> str:
        """Await one line of input, rendering ``prompt`` persistently."""
        if self._closed:
            raise EOFError
        if isinstance(prompt, str):
            prompt = Text.from_markup(prompt)
        self._prompt = prompt
        self._password = password
        self._buffer.clear()
        self._redraw_input()
        line = await self._line_q.get()
        self._password = False
        if isinstance(line, _EOFSentinel):
            raise EOFError
        return line

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------

    def _on_write_error(self) -> None:
        """A write failed because the PTY is gone. Treat it as a disconnect.

        The client is no longer there, so we stop writing (further calls
        become no-ops) and push EOF so the input loop unwinds cleanly
        instead of crashing on every subsequent render.
        """
        if not self._closed:
            self._closed = True
            self._push_eof()

    def _guarded_write(self, data: str, flush: bool = False) -> bool:
        """Low-level write that survives a dead terminal. Returns success."""
        if self._closed:
            return False
        try:
            self.console.file.write(data)
            if flush:
                self.console.file.flush()
            return True
        except OSError:
            self._on_write_error()
            return False

    def _render(self, renderable: RenderableType, end: str = "\n") -> bool:
        if self._closed:
            return False
        try:
            self.console.print(renderable, end=end, soft_wrap=True)
            return True
        except OSError:
            self._on_write_error()
            return False

    def _redraw_input(self) -> None:
        if self._closed or self._prompt is None:
            return
        text = Text()
        if self._typing_from:
            text.append(f"({self._typing_from} is typing…) ", style=self.theme.dim)
        text.append_text(self._prompt)
        raw = "".join(self._buffer)
        text.append("•" * len(raw) if self._password else raw)
        if self._guarded_write("\r\x1b[2K"):
            if self._render(text, end=""):
                self._guarded_write("", flush=True)

    def print(self, renderable: RenderableType = "") -> None:
        """Print above the prompt, then restore the prompt line."""
        if self._closed:
            return
        if self._guarded_write("\r\x1b[2K"):
            self._render(renderable)
            self._redraw_input()

    def bell(self) -> None:
        """Ring the terminal bell (notification), ignoring a dead PTY."""
        self._guarded_write("\a", flush=True)

    def clear(self) -> None:
        if self._closed:
            return
        try:
            self.console.clear()
        except OSError:
            self._on_write_error()

    # ------------------------------------------------------------------
    # Typing indicator
    # ------------------------------------------------------------------

    def set_typing(self, username: Optional[str]) -> None:
        """Show '(user is typing…)' next to the prompt for a few seconds."""
        if self._closed:
            return
        self._typing_from = username
        self._redraw_input()
        if self._typing_task:
            self._typing_task.cancel()
            self._typing_task = None
        if username is not None:
            self._typing_task = asyncio.get_running_loop().create_task(self._expire_typing())

    async def _expire_typing(self) -> None:
        try:
            await asyncio.sleep(4)
        except asyncio.CancelledError:
            return
        self._typing_from = None
        self._typing_task = None
        self._redraw_input()

    # ------------------------------------------------------------------
    # High-level widgets
    # ------------------------------------------------------------------

    def banner(self) -> None:
        t = self.theme
        logo = Text(LOGO, style=f"bold {t.primary}")
        self.print(logo)
        self.print(
            Text.from_markup(
                f"  [{t.dim}]{APP_NAME} v{APP_VERSION} — encrypted transport courtesy of your"
                f" SSH client.[/]\n"
                f"  [{t.dim}]Hello, friend.[/]\n"
            )
        )

    def header(
        self,
        username: str,
        display_name: str,
        online: int,
        unread: int,
        group_unread: int = 0,
        mentions: int = 0,
    ) -> None:
        t = self.theme
        grid = Table.grid(expand=True)
        grid.add_column(justify="left")
        grid.add_column(justify="right")
        stats = f"[{t.ok}]● online: {online}[/]   [{t.warn}]✉ unread: {unread}[/]"
        if group_unread:
            stats += f"   [{t.warn}]# groups: {group_unread}[/]"
        if mentions:
            stats += f"   [{t.error}]@ mentions: {mentions}[/]"
        grid.add_row(
            Text.from_markup(
                f"[bold {t.accent}]{escape(display_name)}[/] [{t.dim}]@{escape(username)}[/]"
            ),
            Text.from_markup(stats),
        )
        self.print(
            Panel(
                grid,
                box=box.DOUBLE,
                border_style=t.primary,
                title=f"[bold {t.primary}]{APP_NAME}[/]",
                subtitle=f"[{t.dim}]/help for commands[/]",
                padding=(0, 2),
            )
        )

    def info(self, markup: str) -> None:
        self.print(Text.from_markup(f"[{self.theme.dim}]{markup}[/]"))

    def ok(self, markup: str) -> None:
        self.print(Text.from_markup(f"[{self.theme.ok}]✔ {markup}[/]"))

    def error(self, markup: str) -> None:
        self.print(Text.from_markup(f"[{self.theme.error}]✘ {markup}[/]"))

    def panel(self, renderable: RenderableType, title: str = "") -> None:
        self.print(
            Panel(
                renderable,
                box=box.ROUNDED,
                border_style=self.theme.primary,
                title=f"[bold {self.theme.primary}]{title}[/]" if title else None,
                padding=(0, 1),
            )
        )
