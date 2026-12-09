"""Backing off when YouTube throttles us (HTTP 429, "confirm you're not a bot")."""

from __future__ import annotations

from typing import Sequence

# Wait 1 minute, then 5, then 15 before retrying. A fourth consecutive block
# ends the run (progress is saved) instead of failing every remaining video.
BACKOFF_SCHEDULE: tuple[int, ...] = (60, 5 * 60, 15 * 60)


class Backoff:
    """Tracks consecutive rate-limit blocks across a batch.

    ``next_delay()`` gives the wait before the next retry, or ``None`` once the
    schedule is used up. ``reset()`` is called after any download that was not
    blocked, so a single block later in the batch starts again at 1 minute.
    """

    def __init__(self, schedule: Sequence[int] = BACKOFF_SCHEDULE) -> None:
        if not schedule or any(s <= 0 for s in schedule):
            raise ValueError("schedule must be a non-empty list of positive delays")
        self.schedule = tuple(schedule)
        self.blocks = 0  # consecutive blocks so far
        self.total_waited = 0

    def next_delay(self) -> int | None:
        if self.blocks >= len(self.schedule):
            self.blocks += 1
            return None
        delay = self.schedule[self.blocks]
        self.blocks += 1
        self.total_waited += delay
        return delay

    def reset(self) -> None:
        self.blocks = 0

    @property
    def exhausted(self) -> bool:
        return self.blocks > len(self.schedule)

    @property
    def attempt(self) -> int:
        """1-based number of the retry that follows the current wait."""
        return self.blocks + 1

    @property
    def max_attempts(self) -> int:
        return len(self.schedule) + 1


def format_wait(seconds: int) -> str:
    minutes, secs = divmod(max(0, int(seconds)), 60)
    return f"{minutes}:{secs:02d}"
