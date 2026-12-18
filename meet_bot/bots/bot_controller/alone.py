"""Leave-when-alone decision (design §2.3; Req 1.5, 1.8, 1.9). Pure: no Django, no browser.

The controller reads the people list every 15 s (transcriber) or 30 s (listener), turns it
into a human count with `humans()` and feeds it to `AloneDetector`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol


class _Reading(Protocol):
    names: tuple[str, ...]


def _fold(name: str) -> str:
    return " ".join(name.split()).casefold()


def humans(reading: _Reading | None, bot_names: Iterable[str],
           bot_participant_names: Iterable[str] = ()) -> int | None:
    """Count the people in `reading` that are not bots; None when the reading is unknown.

    Bot names are this occurrence's `Bot.name`s and the `Participant.is_bot` names, compared
    case-insensitively. Third-party note-taker bots count as humans (documented limitation).
    """
    if reading is None:
        return None
    excluded = {_fold(name) for name in (*bot_names, *bot_participant_names) if name}
    return sum(1 for name in reading.names if _fold(name) and _fold(name) not in excluded)


class AloneDetector:
    """Decides when an admitted bot should leave an empty meeting.

    - Before the first human is seen: leave once `initial_seconds` have passed since
      `started_at` (Req 1.8).
    - After that: leave once there were no humans for `alone_seconds` (Req 1.5).
    - `alone_seconds == 0` disables it.
    - An unknown reading (None) never triggers and breaks the alone streak, so leaving
      always rests on readings that were actually made (Req 1.9).
    """

    def __init__(self, alone_seconds: float, initial_seconds: float, started_at: float) -> None:
        self.alone_seconds = float(alone_seconds)
        self.initial_seconds = float(initial_seconds)
        self.started_at = float(started_at)
        self._seen_human = False
        self._last_known_zero = False
        self._alone_since: float | None = None

    @property
    def enabled(self) -> bool:
        return self.alone_seconds > 0

    def observe(self, human_count: int | None, t: float) -> None:
        """Record one reading made at time `t`."""
        if human_count is None:
            self._last_known_zero = False
            self._alone_since = None
            return
        if human_count > 0:
            self._seen_human = True
            self._last_known_zero = False
            self._alone_since = None
            return
        self._last_known_zero = True
        if self._alone_since is None:
            self._alone_since = t

    def should_leave(self, t: float) -> bool:
        if not self.enabled or not self._last_known_zero:
            return False
        if not self._seen_human:
            return t - self.started_at >= self.initial_seconds
        return self._alone_since is not None and t - self._alone_since >= self.alone_seconds
