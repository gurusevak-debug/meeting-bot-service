"""Live speaker activity and attendance logic (design §3.2; Req 3). Pure: no Django.

The controller feeds this tracker the three Meet signals it already reads - caption rows,
the speaking-tile snapshot and the people list - and gets back a flat list of *updates*
that the `ActivityRecorder` writes to the database:

- `ActivityEvent`   one Speaker_Event row (caption block or speaking tile)
- `PresenceOpen` / `PresenceClose`   a Participant_Presence row opened / closed
- `DuplicateName`   the same display name was listed twice at once (Req 3.5)
- `SignalUnavailable`   a signal produced nothing for 60 s after admission (Req 3.11)

All times are epoch milliseconds taken by the caller from the same clock as
`Recording.started_at` (Req 3.13), so events and audio line up later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

# Req 3.1: a caption block's text change is reported at most this often...
CAPTION_UPDATE_MIN_MS = 500
# ...and the block ends once its text has not changed for this long.
CAPTION_END_IDLE_MS = 1500
# Req 3.3: a speaking-tile state shorter than this is noise (2 ticks at 0.3 s).
TILE_DEBOUNCE_MS = 300
# Req 3.6: a person missing from this many consecutive people reads has left.
PRESENCE_MISSES = 2
# Req 3.11: how long a signal may stay silent after admission before it is "unavailable".
SIGNAL_GRACE_MS = 60_000

CAPTION_START = "caption_start"
CAPTION_UPDATE = "caption_update"
CAPTION_END = "caption_end"
TILE_SPEAKING_ON = "tile_speaking_on"
TILE_SPEAKING_OFF = "tile_speaking_off"

SOURCE_PANEL = "panel"
SOURCE_TILES = "tiles"
SOURCE_CAPTION = "caption"

SIGNAL_CAPTION = "caption"
SIGNAL_TILE = "tile"
SIGNAL_PEOPLE = "people"


class _Reading(Protocol):
    names: tuple[str, ...]
    source: str


class _Snapshot(Protocol):
    speaking: tuple[str, ...]
    tile_signal_found: bool


@dataclass(frozen=True)
class ActivityEvent:
    """One Speaker_Event: who, what, when (epoch ms), and which caption block."""

    kind: str
    at_ms: int
    name_seen: str
    block_key: str = ""


@dataclass(frozen=True)
class PresenceOpen:
    name_seen: str
    at_ms: int
    source: str
    joined_before_bot: bool = False


@dataclass(frozen=True)
class PresenceClose:
    name_seen: str
    at_ms: int
    estimated: bool = False


@dataclass(frozen=True)
class DuplicateName:
    """The people list showed this display name more than once at the same time (Req 3.5)."""

    name_seen: str


@dataclass(frozen=True)
class SignalUnavailable:
    """`caption` / `tile` / `people` produced nothing in the first 60 s (Req 3.11)."""

    signal: str


Update = ActivityEvent | PresenceOpen | PresenceClose | DuplicateName | SignalUnavailable


def fold(name: str) -> str:
    """Compare display names the way `alone.humans()` does: squeezed and case-folded."""
    return " ".join((name or "").split()).casefold()


@dataclass
class _Block:
    """One caption block of one speaker (Meet keeps rewriting the row while they talk)."""

    key: str
    name_seen: str
    text: str
    started_at_ms: int
    last_change_ms: int
    last_update_ms: int
    ended: bool = False


@dataclass
class _Tile:
    """Debounce state of one participant's speaking tile."""

    speaking: bool = False
    pending: bool | None = None
    pending_since_ms: int = 0


@dataclass
class _Presence:
    """One open Participant_Presence row, as the tracker sees it."""

    name_seen: str
    at_ms: int
    source: str
    joined_before_bot: bool
    misses: int = 0
    first_missing_ms: int = 0


@dataclass
class _Signals:
    """Which signals have produced something, and which were already reported."""

    seen: set[str] = field(default_factory=set)
    reported: set[str] = field(default_factory=set)


class ActivityTracker:
    """Turns Meet readings into Speaker_Events and Participant_Presence changes.

    Stateful but pure and single-threaded: the caller (the controller's loop) is the only
    writer, and every method returns the updates caused by that one reading. The bot's own
    display name is dropped everywhere (Req 3.10); other bots are kept and flagged by the
    recorder.
    """

    def __init__(self, bot_name: str = "", tile_signal: bool = True,
                 started_at_ms: int = 0) -> None:
        self._bot_name = fold(bot_name)
        self._tile_signal = bool(tile_signal)
        self._started_at_ms = int(started_at_ms)
        self._blocks: dict[str, _Block] = {}
        self._block_counter = 0
        self._tiles: dict[str, _Tile] = {}
        self._presences: dict[str, _Presence] = {}       # folded name -> open row
        self._duplicates: set[str] = set()
        self._signals = _Signals()
        self._first_people_read = True

    # ---- captions (Req 3.1) ------------------------------------------------------------
    def observe_captions(self, rows: list[dict], at_ms: int) -> list[Update]:
        """One `read_captions()` result. Starts, updates and ends caption blocks."""
        updates: list[Update] = []
        present: set[str] = set()
        for row in rows or ():
            text = (row.get("text") or "").strip()
            name_seen = (row.get("speaker_name") or row.get("speaker_id") or "").strip()
            # The bot's own captions are kept: they are how its speech gets its name in the
            # transcript (the adapter renames Meet's "You" to the bot's display name). It
            # still never gets a presence row (_open_presence skips it).
            if not text or not name_seen:
                continue
            key = str(row.get("speaker_id") or name_seen)
            present.add(key)
            self._signals.seen.add(SIGNAL_CAPTION)
            updates.extend(self._observe_caption_row(key, name_seen, text, at_ms))
        for key, block in self._blocks.items():
            if key not in present and not block.ended:
                updates.append(self._end_block(block))
        return updates

    def _observe_caption_row(self, key: str, name_seen: str, text: str,
                             at_ms: int) -> list[Update]:
        block = self._blocks.get(key)
        if block is not None and block.ended and text == block.text:
            # Meet leaves a finished row on screen. The same text is not new speech; starting
            # a block for it made zero-length blocks every few seconds, which the transcript
            # then snapped onto whoever was really talking (seen 2026-12-20).
            return []
        if block is None or block.ended:
            return self._start_block(key, name_seen, text, at_ms)
        block.name_seen = name_seen
        if text != block.text:
            block.text = text
            block.last_change_ms = at_ms
            if at_ms - block.last_update_ms >= CAPTION_UPDATE_MIN_MS:
                block.last_update_ms = at_ms
                return [ActivityEvent(CAPTION_UPDATE, at_ms, name_seen, block.key)]
            return []
        if at_ms - block.last_change_ms >= CAPTION_END_IDLE_MS:
            return [self._end_block(block)]
        return []

    def _start_block(self, key: str, name_seen: str, text: str, at_ms: int) -> list[Update]:
        self._block_counter += 1
        block = _Block(key=f"{self._block_counter}:{key}"[:64], name_seen=name_seen, text=text,
                       started_at_ms=at_ms, last_change_ms=at_ms, last_update_ms=at_ms)
        self._blocks[key] = block
        updates: list[Update] = [ActivityEvent(CAPTION_START, at_ms, name_seen, block.key)]
        # A speaker heard but never listed (panel unreadable, tiles only) still gets a
        # presence row, with source `caption` (Req 3.7).
        updates.extend(self._open_presence(name_seen, at_ms, SOURCE_CAPTION))
        return updates

    def _end_block(self, block: _Block) -> ActivityEvent:
        """End a block at the last time its text changed (speech stopped there)."""
        block.ended = True
        return ActivityEvent(CAPTION_END, block.last_change_ms, block.name_seen, block.key)

    # ---- speaking tiles (Req 3.2, 3.3) -------------------------------------------------
    def observe_tiles(self, snapshot: _Snapshot | None, at_ms: int) -> list[Update]:
        """One `read_activity()` snapshot; `None` (unreadable) changes nothing."""
        if not self._tile_signal or snapshot is None:
            return []
        if getattr(snapshot, "tile_signal_found", False):
            self._signals.seen.add(SIGNAL_TILE)
        speaking = {fold(name): name for name in snapshot.speaking
                    if fold(name) and fold(name) != self._bot_name}
        updates: list[Update] = []
        for folded in set(self._tiles) | set(speaking):
            tile = self._tiles.setdefault(folded, _Tile())
            raw = folded in speaking
            if raw == tile.speaking:
                tile.pending = None
                continue
            if tile.pending != raw:
                tile.pending = raw
                tile.pending_since_ms = at_ms
                continue
            if at_ms - tile.pending_since_ms >= TILE_DEBOUNCE_MS:
                name_seen = speaking.get(folded, folded)
                kind = TILE_SPEAKING_ON if raw else TILE_SPEAKING_OFF
                updates.append(ActivityEvent(kind, tile.pending_since_ms, name_seen))
                tile.speaking = raw
                tile.pending = None
        return updates

    # ---- attendance (Req 3.5-3.10) -----------------------------------------------------
    def observe_people(self, reading: _Reading | None, at_ms: int,
                       admission: bool = False) -> list[Update]:
        """One people read. `None` (unreadable) is not a miss: it never closes a row."""
        if reading is None:
            return []
        self._signals.seen.add(SIGNAL_PEOPLE)
        source = getattr(reading, "source", SOURCE_PANEL) or SOURCE_PANEL
        before_bot = admission or self._first_people_read
        self._first_people_read = False
        updates: list[Update] = []
        seen: dict[str, str] = {}
        for name in reading.names:
            folded = fold(name)
            if not folded or folded == self._bot_name:
                continue
            if folded in seen:
                if folded not in self._duplicates:
                    self._duplicates.add(folded)
                    updates.append(DuplicateName(name.strip()))
                continue
            seen[folded] = name.strip()
        for folded, name_seen in seen.items():
            presence = self._presences.get(folded)
            if presence is None:
                updates.extend(self._open_presence(name_seen, at_ms, source, before_bot))
            else:
                presence.misses = 0
                presence.name_seen = name_seen
        for folded in list(self._presences):
            if folded in seen:
                continue
            updates.extend(self._miss_presence(folded, at_ms))
        return updates

    def _open_presence(self, name_seen: str, at_ms: int, source: str,
                       joined_before_bot: bool = False) -> list[Update]:
        folded = fold(name_seen)
        if not folded or folded == self._bot_name or folded in self._presences:
            return []
        self._presences[folded] = _Presence(name_seen=name_seen, at_ms=at_ms, source=source,
                                            joined_before_bot=joined_before_bot)
        return [PresenceOpen(name_seen, at_ms, source, joined_before_bot)]

    def _miss_presence(self, folded: str, at_ms: int) -> list[Update]:
        presence = self._presences[folded]
        presence.misses += 1
        if presence.misses == 1:
            presence.first_missing_ms = at_ms
        if presence.misses < PRESENCE_MISSES:
            return []
        del self._presences[folded]
        return [PresenceClose(presence.name_seen, presence.first_missing_ms, estimated=False)]

    # ---- signals and shutdown ----------------------------------------------------------
    def check_signals(self, at_ms: int) -> list[Update]:
        """Report each signal that has produced nothing 60 s after admission, once."""
        if at_ms - self._started_at_ms < SIGNAL_GRACE_MS:
            return []
        wanted = [SIGNAL_CAPTION, SIGNAL_PEOPLE]
        if self._tile_signal:
            wanted.append(SIGNAL_TILE)
        updates: list[Update] = []
        for signal in wanted:
            if signal in self._signals.seen or signal in self._signals.reported:
                continue
            self._signals.reported.add(signal)
            updates.append(SignalUnavailable(signal))
        return updates

    def close(self, at_ms: int) -> list[Update]:
        """End open blocks and close open presences as estimated (Req 3.9). Idempotent."""
        updates: list[Update] = [self._end_block(block) for block in self._blocks.values()
                                 if not block.ended]
        for folded in list(self._presences):
            presence = self._presences.pop(folded)
            updates.append(PresenceClose(presence.name_seen, at_ms, estimated=True))
        return updates
