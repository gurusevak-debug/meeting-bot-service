"""Unit_Planner: Speaker_Turns -> Transcription_Units (design §5.4; Req 8). Pure, no Django.

One unit is one clip that gets sent to the model: a single known speaker (or an explicitly
unattributed stretch), inside exactly one Recording, short enough to upload.

Two time pairs per unit:

- `start_ms` / `end_ms` - the **unpadded** span on the Meeting_Clock. The stored transcript
  line uses these, so no line ever claims the padding as speech.
- `send_start_ms` / `send_end_ms` - the **padded** span on the Recording_Clock. These cut the
  WAV clip, and the padding is clipped so it can never pull in a neighbour's words (Req 8.2).

The steps run in the order of Req 8.1-8.7: create, merge short, split long, pad, then mark
silent units.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from .audio import WAV_HEADER_BYTES, Levels
from .turns import MeetingClock, TurnDraft, UnattributedRegion
from .vad import SpeechRegion

UNKNOWN_LABEL = ""           # an unattributed region has no speaker


@dataclass(frozen=True)
class UnitConfig:
    pad_ms: int = 200
    min_ms: int = 700
    max_seconds: int = 120
    merge_window_ms: int = 3000
    silence_dbfs: float = -50.0
    include_bot_speech: bool = True
    max_upload_bytes: int = 24 * 1024 * 1024
    bytes_per_sample: int = 2

    def max_unit_ms(self, sample_rate: int, channels: int = 1) -> int:
        """The unit length limit: the configured seconds, or less if the clip would be
        too big to upload (Req 8.4, 8.5)."""
        per_ms = max(1, sample_rate * channels * self.bytes_per_sample // 1000)
        by_bytes = max(1, (self.max_upload_bytes - WAV_HEADER_BYTES) // per_ms)
        return max(1, min(self.max_seconds * 1000, by_bytes))


@dataclass(frozen=True)
class Unit:
    key: str                       # sha1 of (recording, send window): the reuse key
    recording_id: int
    turn_id: str | None            # None for an unattributed region
    part: int                      # 0 unless a long unit was split
    start_ms: int                  # unpadded, Meeting_Clock (line times)
    end_ms: int
    send_start_ms: int             # padded, Recording_Clock (the clip)
    send_end_ms: int
    participant_id: int | None
    label: str
    is_bot: bool
    silent: bool = False

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    @property
    def send_duration_ms(self) -> int:
        return self.send_end_ms - self.send_start_ms


@dataclass
class _Item:
    """A unit while it is being planned (Meeting_Clock, still unpadded)."""

    recording_id: int
    start_ms: int
    end_ms: int
    participant_id: int | None
    label: str
    is_bot: bool
    turn_id: str | None
    part: int = 0

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


def plan(turns: Sequence[TurnDraft], unattributed: Sequence[UnattributedRegion],
         regions: Mapping[int, Sequence[SpeechRegion]],
         levels: Mapping[int, Levels], clock: MeetingClock,
         config: UnitConfig | None = None) -> list[Unit]:
    """Plan every clip to send for one occurrence (Req 8.1-8.9)."""
    config = config or UnitConfig()
    items = _create(turns, unattributed, config)
    items = _merge_short(items, config)
    items = _split_long(items, regions, clock, config)
    return _finish(items, turns, levels, clock, config)


def _create(turns: Sequence[TurnDraft], unattributed: Sequence[UnattributedRegion],
            config: UnitConfig) -> list[_Item]:
    """Req 8.1: one item per turn and per unattributed region (Req 8.7 skips bot turns)."""
    items = [_Item(recording_id=turn.recording_id, start_ms=turn.start_ms,
                   end_ms=turn.end_ms, participant_id=turn.participant_id,
                   label=turn.label, is_bot=turn.is_bot, turn_id=turn.key)
             for turn in turns if config.include_bot_speech or not turn.is_bot]
    items += [_Item(recording_id=region.recording_id, start_ms=region.start_ms,
                    end_ms=region.end_ms, participant_id=None, label=UNKNOWN_LABEL,
                    is_bot=False, turn_id=None)
              for region in unattributed]
    return sorted(items, key=lambda i: (i.recording_id, i.start_ms, i.participant_id or 0))


def _merge_short(items: list[_Item], config: UnitConfig) -> list[_Item]:
    """Req 8.3: a very short unit joins a nearby unit of the same participant."""
    out: list[_Item] = []
    for item in sorted(items, key=lambda i: (i.recording_id, i.participant_id or 0,
                                             i.start_ms)):
        previous = out[-1] if out else None
        joinable = (previous is not None and previous.turn_id is not None
                    and item.turn_id is not None
                    and previous.recording_id == item.recording_id
                    and previous.participant_id == item.participant_id
                    and item.start_ms - previous.end_ms <= config.merge_window_ms
                    and (item.duration_ms < config.min_ms
                         or previous.duration_ms < config.min_ms))
        if joinable:
            previous.end_ms = max(previous.end_ms, item.end_ms)
            continue
        out.append(replace(item))
    return sorted(out, key=lambda i: (i.recording_id, i.start_ms, i.participant_id or 0))


def _split_long(items: list[_Item], regions: Mapping[int, Sequence[SpeechRegion]],
                clock: MeetingClock, config: UnitConfig) -> list[_Item]:
    """Req 8.4: split anything longer than the limit, at the best silence before it."""
    out: list[_Item] = []
    for item in items:
        limit = config.max_unit_ms(clock.sample_rate(item.recording_id),
                                   clock.channels(item.recording_id))
        pieces = _split_item(item, regions.get(item.recording_id, ()), limit)
        for part, (start, end) in enumerate(pieces):
            out.append(replace(item, start_ms=start, end_ms=end,
                               part=part if len(pieces) > 1 else 0))
    return out


def _split_item(item: _Item, regions: Sequence[SpeechRegion],
                limit: int) -> list[tuple[int, int]]:
    """The item's span cut into parts that cover it exactly (Req 8.11)."""
    pieces: list[tuple[int, int]] = []
    start = item.start_ms
    while item.end_ms - start > limit:
        cut = _cut_point(start, start + limit, regions)
        pieces.append((start, cut))
        start = cut
    pieces.append((start, item.end_ms))
    return pieces


def _cut_point(start: int, limit_at: int, regions: Sequence[SpeechRegion]) -> int:
    """The longest silence gap ending before the limit, else a hard cut at the limit."""
    best: tuple[int, int] | None = None               # (length, midpoint)
    previous_end: int | None = None
    for region in sorted(regions, key=lambda r: r.start_ms):
        if region.end_ms <= start:
            previous_end = max(previous_end or region.end_ms, region.end_ms)
            continue
        if region.start_ms >= limit_at:
            break
        if previous_end is not None and region.start_ms > previous_end:
            gap_start, gap_end = max(previous_end, start), min(region.start_ms, limit_at)
            length = gap_end - gap_start
            if length > 0 and gap_start > start:
                candidate = (length, (gap_start + gap_end) // 2)
                if best is None or candidate >= best:
                    best = candidate
        previous_end = max(previous_end or region.end_ms, region.end_ms)
    if best is not None and start < best[1] < limit_at:
        return best[1]
    return limit_at


def _finish(items: list[_Item], turns: Sequence[TurnDraft], levels: Mapping[int, Levels],
            clock: MeetingClock, config: UnitConfig) -> list[Unit]:
    """Req 8.2, 8.6: pad (clipped at neighbours), convert clocks, mark silent units."""
    units: list[Unit] = []
    for item in sorted(items, key=lambda i: (i.recording_id, i.start_ms,
                                             i.participant_id or 0)):
        own_start, own_end = clock.span(item.recording_id)
        low = max(own_start, item.start_ms - config.pad_ms,
                  _previous_boundary(item, turns, own_start))
        high = min(own_end, item.end_ms + config.pad_ms,
                   _next_boundary(item, turns, own_end))
        low = min(low, item.start_ms)
        high = max(high, item.end_ms)
        send_start = clock.recording_ms(item.recording_id, low)
        send_end = clock.recording_ms(item.recording_id, high)
        level = levels.get(item.recording_id)
        silent = bool(level is not None
                      and level.peak_dbfs(send_start, send_end) < config.silence_dbfs)
        units.append(Unit(key=unit_key(item.recording_id, send_start, send_end),
                          recording_id=item.recording_id, turn_id=item.turn_id,
                          part=item.part, start_ms=item.start_ms, end_ms=item.end_ms,
                          send_start_ms=send_start, send_end_ms=send_end,
                          participant_id=item.participant_id, label=item.label,
                          is_bot=item.is_bot, silent=silent))
    return units


def _previous_boundary(item: _Item, turns: Sequence[TurnDraft], floor: int) -> int:
    """The end of the latest non-overlapping turn of someone else before this item."""
    ends = [turn.end_ms for turn in turns
            if turn.recording_id == item.recording_id
            and turn.participant_id != item.participant_id
            and turn.end_ms <= item.start_ms]
    return max(ends, default=floor)


def _next_boundary(item: _Item, turns: Sequence[TurnDraft], ceiling: int) -> int:
    """The start of the earliest non-overlapping turn of someone else after this item."""
    starts = [turn.start_ms for turn in turns
              if turn.recording_id == item.recording_id
              and turn.participant_id != item.participant_id
              and turn.start_ms >= item.end_ms]
    return min(starts, default=ceiling)


def unit_key(recording_id: int, send_start_ms: int, send_end_ms: int) -> str:
    """Stable id for one clip: the same window of the same Recording reuses its result."""
    raw = f"{recording_id}:{send_start_ms}:{send_end_ms}".encode()
    return hashlib.sha1(raw).hexdigest()
