"""Non-blocking single-key input, used to pause and resume downloads.

On Windows this uses ``msvcrt`` (console keyboard buffer). Elsewhere it puts
the terminal in cbreak mode and uses ``select``. When stdin is not an
interactive terminal, keys are simply never reported.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from typing import Iterator, Protocol


class KeySource(Protocol):
    def poll(self) -> str | None:
        """Return one pending key (lower-cased) or ``None``. Never blocks."""
        ...


class NoKeys:
    def poll(self) -> str | None:
        return None


class WindowsKeys:
    def __init__(self) -> None:
        import msvcrt

        self._msvcrt = msvcrt

    def poll(self) -> str | None:
        msvcrt = self._msvcrt
        while msvcrt.kbhit():
            char = msvcrt.getwch()
            if char in ("\x00", "\xe0"):  # arrow/function key: a second code follows
                msvcrt.getwch()
                continue
            if char == "\x03":  # Ctrl+C arriving as a key
                raise KeyboardInterrupt
            return char.lower()
        return None


class PosixKeys:
    def __init__(self, fd: int) -> None:
        self._fd = fd

    def poll(self) -> str | None:
        import select

        ready, _, _ = select.select([self._fd], [], [], 0)
        if not ready:
            return None
        data = os.read(self._fd, 1)
        return data.decode(errors="ignore").lower() or None


@contextmanager
def key_listener() -> Iterator[KeySource]:
    """Listen for single key presses for the duration of the ``with`` block."""
    stdin = sys.stdin
    if stdin is None or not stdin.isatty():
        yield NoKeys()
        return
    if sys.platform == "win32":
        yield WindowsKeys()
        return

    import termios
    import tty

    fd = stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        yield PosixKeys(fd)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
