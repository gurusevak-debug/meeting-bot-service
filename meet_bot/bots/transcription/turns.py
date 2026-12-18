"""Turn_Builder: Speaker_Events plus Speech_Regions -> Speaker_Turns (design §5.3; Req 7).

Pure and Django-free: the pipeline turns database rows into the small input dataclasses
below, and `transcribe_file` builds them from JSON, so this logic is testable without a
meeting, a browser or a database.

Two clocks matter:

- **Recording_Clock** - milliseconds from the start of one WAV. The VAD works here.
- **Meeting_Clock** - milliseconds from the earliest Recording of the occurrence
  (`MeetingClock.origin_ms`). Events (epoch ms from the bot host) and turns live here.

`build()` runs the ten steps of design §5.3 in a fixed order, so the same input always gives
the same turns (Req 7.15).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from .vad import SpeechRegion, covered_ms, offsets, onsets, subtract, union

CAPTION = "caption"
TILE = "tile"
SNAPPED = "snapped"
RAW = "raw"

CAPTION_START = "caption_start"
CAPTION_UPDATE = "caption_update"
CAPTION_END = "caption_end"
TILE_ON = "tile_speaking_on"
TILE_OFF = "tile_speaking_off"

# How far a boundary may be snapped forward from the raw caption time (Req 7.5, 7.6).
SNAP_FORWARD_MS = 500


# ---- inputs ----------------------------------------------------------------------------
@dataclass(frozen=True)
class RecordingSpan:
    """One Recording on the wall clock: when it started, how long it is, how it is encoded."""

    recording_id: int
    started_at_ms: int          # epoch ms (Recording.started_at)
    duration_ms: int
    sample_rate: int = 16000
    channels: int = 1


@dataclass(frozen=True)
class EventRow:
    """One Speaker_Event, as the Turn_Builder needs it."""

    id: int
    kind: str
    at_ms: int                  # epoch ms
    participant_id: int | None
    name_seen: str = ""
    block_key: str = ""


@dataclass(frozen=True)
class UtteranceRow:
    """One caption row of a legacy occurrence (no Speaker_Events; Req 7.2)."""

    id: int
    participant_id: int
    timestamp_ms: int           # epoch ms
    duration_ms: int


@dataclass(frozen=True)
class ParticipantInfo:
    """What a turn needs to know about the person: display label and the two flags."""

    label: str
    is_bot: bool = False
    ambiguous: bool = False     # the name is in Meeting.flags["duplicate_names"] (Req 7.13)


@dataclass(frozen=True)
class TurnConfig:
    lookback_ms: int = 3000
    lookahead_ms: int = 2000
    split_silence_ms: int = 2000
    merge_gap_ms: int = 1000
    unattributed_min_ms: int = 1000


# ---- outputs ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RawSpan:
    participant_id: int
    label: str
    is_bot: bool
    ambiguous: bool
    source: str                 # caption | tile
    start_ms: int               # Meeting_Clock
    end_ms: int
    event_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Ownership:
    """Which Recording owns an instant of the Meeting_Clock (Req 8.12)."""

    recording_id: int
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class TurnDraft:
    participant_id: int
    label: str
    recording_id: int
    start_ms: int               # Meeting_Clock
    end_ms: int
    sources: frozenset[str]
    confidence: float
    start_kind: str             # snapped | raw
    end_kind: str
    event_ids: tuple[int, ...]
    ambiguous_name: bool
    is_bot: bool
    overlapping: bool

    @property
    def key(self) -> str:
        """Stable id used by units and stored lines (no database id exists yet)."""
        return f"t{self.recording_id}-{self.start_ms}-{self.participant_id}"

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True)
class UnattributedRegion:
    """Speech nobody could be attributed to (Req 7.11)."""

    recording_id: int
    start_ms: int               # Meeting_Clock
    end_ms: int

    @property
    def key(self) -> str:
        return f"u{self.recording_id}-{self.start_ms}"

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass(frozen=True)
class BuildResult:
    turns: tuple[TurnDraft, ...]
    unattributed: tuple[UnattributedRegion, ...]

    @property
    def speaker_timeline_available(self) -> bool:
        """False when nothing could be attributed at all (Req 7.14)."""
        return bool(self.turns)


# ---- the meeting clock -----------------------------------------------------------------
class MeetingClock:
    """Maps epoch milliseconds and Recording offsets onto one Meeting_Clock.

    The origin is the earliest Recording's `started_at`, so turn times are comparable
    across Recordings made by different transcribers (Req 3.13, 8.12).
    """

    def __init__(self, spans: Sequence[RecordingSpan]) -> None:
        if not spans:
            raise ValueError("a MeetingClock needs at least one Recording")
        self.spans = tuple(sorted(spans, key=lambda s: (s.started_at_ms, s.recording_id)))
        self.origin_ms = self.spans[0].started_at_ms
        self._by_id = {span.recording_id: span for span in self.spans}

    def meeting_ms(self, epoch_ms: int) -> int:
        return int(epoch_ms) - self.origin_ms

    def epoch_ms(self, meeting_ms: int) -> int:
        return int(meeting_ms) + self.origin_ms

    def span(self, recording_id: int) -> tuple[int, int]:
        """The Recording's [start, end) on the Meeting_Clock."""
        span = self._by_id[recording_id]
        start = span.started_at_ms - self.origin_ms
        return start, start + span.duration_ms

    def sample_rate(self, recording_id: int) -> int:
        return self._by_id[recording_id].sample_rate

    def channels(self, recording_id: int) -> int:
        return self._by_id[recording_id].channels

    def recording_ms(self, recording_id: int, meeting_ms: int) -> int:
        """A Meeting_Clock time as an offset into that Recording's WAV."""
        return int(meeting_ms) - self.span(recording_id)[0]

    def to_meeting_regions(self, recording_id: int,
                           regions: Iterable[SpeechRegion]) -> list[SpeechRegion]:
        """Speech_Regions of one Recording moved onto the Meeting_Clock."""
        offset = self.span(recording_id)[0]
        return [SpeechRegion(region.start_ms + offset, region.end_ms + offset)
                for region in regions]

    def ownership(self) -> list[Ownership]:
        """Disjoint intervals covering the union of the Recordings (Req 8.12).

        The Recording that started earlier owns its whole span; a later one only fills
        what is still uncovered, so no instant belongs to two Recordings and nothing is
        transcribed twice.
        """
        intervals: list[Ownership] = []
        covered_until: int | None = None
        for span in self.spans:
            start, end = self.span(span.recording_id)
            if covered_until is not None:
                start = max(start, covered_until)
            if end <= start:
                continue
            intervals.append(Ownership(span.recording_id, start, end))
            covered_until = end if covered_until is None else max(covered_until, end)
        return intervals

    def owner_at(self, meeting_ms: int) -> int | None:
        for interval in self.ownership():
            if interval.start_ms <= meeting_ms < interval.end_ms:
                return interval.recording_id
        return None


# ---- step 1: raw spans -----------------------------------------------------------------
def raw_spans(events: Sequence[EventRow], clock: MeetingClock,
              participants: Mapping[int, ParticipantInfo]) -> list[RawSpan]:
    """Caption spans per block and tile spans per participant (Req 7.1).

    An "on" tile that never got its "off" (the bot died) closes at the last event time,
    which is the last moment we know the bot was watching.
    """
    spans: list[RawSpan] = []
    last_tick = max((event.at_ms for event in events), default=None)
    spans.extend(_caption_spans(events, clock, participants))
    spans.extend(_tile_spans(events, clock, participants, last_tick))
    return sorted(spans, key=lambda s: (s.start_ms, s.participant_id, s.source))


def _info(participants: Mapping[int, ParticipantInfo], participant_id: int,
          name_seen: str = "") -> ParticipantInfo:
    return participants.get(participant_id) or ParticipantInfo(label=name_seen or "")


def _caption_spans(events: Sequence[EventRow], clock: MeetingClock,
                   participants: Mapping[int, ParticipantInfo]) -> list[RawSpan]:
    blocks: dict[tuple[int, str], list[EventRow]] = {}
    for event in events:
        if event.kind not in (CAPTION_START, CAPTION_UPDATE, CAPTION_END):
            continue
        if event.participant_id is None:
            continue           # the Participant row is gone: nothing to attribute to
        blocks.setdefault((event.participant_id, event.block_key), []).append(event)
    spans = []
    for (participant_id, _block), rows in blocks.items():
        rows = sorted(rows, key=lambda e: (e.at_ms, e.id))
        info = _info(participants, participant_id, rows[0].name_seen)
        spans.append(RawSpan(participant_id=participant_id, label=info.label,
                             is_bot=info.is_bot, ambiguous=info.ambiguous, source=CAPTION,
                             start_ms=clock.meeting_ms(rows[0].at_ms),
                             end_ms=clock.meeting_ms(rows[-1].at_ms),
                             event_ids=tuple(row.id for row in rows)))
    return spans


def _tile_spans(events: Sequence[EventRow], clock: MeetingClock,
                participants: Mapping[int, ParticipantInfo],
                last_tick_ms: int | None) -> list[RawSpan]:
    open_on: dict[int, EventRow] = {}
    spans = []

    def close(start: EventRow, end_at: int, end_event: EventRow | None) -> None:
        info = _info(participants, start.participant_id, start.name_seen)
        ids = (start.id,) if end_event is None else (start.id, end_event.id)
        spans.append(RawSpan(participant_id=start.participant_id, label=info.label,
                             is_bot=info.is_bot, ambiguous=info.ambiguous, source=TILE,
                             start_ms=clock.meeting_ms(start.at_ms),
                             end_ms=clock.meeting_ms(end_at), event_ids=ids))

    for event in sorted(events, key=lambda e: (e.at_ms, e.id)):
        if event.participant_id is None or event.kind not in (TILE_ON, TILE_OFF):
            continue
        if event.kind == TILE_ON:
            open_on.setdefault(event.participant_id, event)
            continue
        start = open_on.pop(event.participant_id, None)
        if start is not None:
            close(start, event.at_ms, event)
    for start in open_on.values():
        if last_tick_ms is not None and last_tick_ms > start.at_ms:
            close(start, last_tick_ms, None)
    return spans


def legacy_spans(utterances: Sequence[UtteranceRow], clock: MeetingClock,
                 participants: Mapping[int, ParticipantInfo]) -> list[RawSpan]:
    """One caption span per stored Utterance, for occurrences recorded before P23.4 (Req 7.2)."""
    spans = []
    for row in utterances:
        info = _info(participants, row.participant_id)
        start = clock.meeting_ms(row.timestamp_ms)
        spans.append(RawSpan(participant_id=row.participant_id, label=info.label,
                             is_bot=info.is_bot, ambiguous=info.ambiguous, source=CAPTION,
                             start_ms=start, end_ms=start + max(0, row.duration_ms),
                             event_ids=()))
    return sorted(spans, key=lambda s: (s.start_ms, s.participant_id))


# ---- the build ------------------------------------------------------------------------
@dataclass
class _Draft:
    """A turn while it is still being built (mutable, never returned)."""

    participant_id: int
    label: str
    is_bot: bool
    ambiguous: bool
    start_ms: int
    end_ms: int
    sources: set[str] = field(default_factory=set)
    event_ids: tuple[int, ...] = ()
    caption: list[tuple[int, int]] = field(default_factory=list)
    tile: list[tuple[int, int]] = field(default_factory=list)
    recording_id: int = 0
    start_kind: str = RAW
    end_kind: str = RAW
    # The owning Recording's bounds on the Meeting_Clock: no boundary may leave them, so a
    # turn never crosses two Recordings (Req 7.12).
    own_start: int = -(2 ** 62)
    own_end: int = 2 ** 62


def build(spans: Sequence[RawSpan], regions: Mapping[int, Sequence[SpeechRegion]],
          ownership: Sequence[Ownership], config: TurnConfig | None = None) -> BuildResult:
    """Raw_Spans + Speech_Regions -> Speaker_Turns and Unattributed_Regions.

    `regions` maps recording id -> Speech_Regions **on the Meeting_Clock**
    (`MeetingClock.to_meeting_regions`). The steps follow design §5.3 exactly.
    """
    config = config or TurnConfig()
    drafts = _per_participant(spans)                                   # steps 1-2
    drafts = _split_by_ownership(drafts, ownership)                    # step 3
    drafts.sort(key=lambda d: (d.start_ms, d.participant_id))
    _snap_starts(drafts, regions, config)                             # step 4
    _snap_ends(drafts, regions, config)                               # step 5
    drafts = _split_and_merge(drafts, regions, config)                # step 6
    turns = _finish(drafts, regions, config)                          # steps 7-8, 10
    unattributed = _unattributed(turns, regions, ownership, config)   # step 9
    return BuildResult(tuple(turns), tuple(unattributed))


def _per_participant(spans: Sequence[RawSpan]) -> list[_Draft]:
    """Step 2: a caption span beats another participant's tile span; then union per person."""
    captions: dict[int, list[tuple[int, int]]] = {}
    for span in spans:
        if span.source == CAPTION and span.end_ms >= span.start_ms:
            captions.setdefault(span.participant_id, []).append((span.start_ms, span.end_ms))
    pieces: dict[int, list[RawSpan]] = {}
    for span in spans:
        if span.source != TILE:
            pieces.setdefault(span.participant_id, []).append(span)
            continue
        holes = [interval for participant_id, intervals in captions.items()
                 if participant_id != span.participant_id for interval in intervals]
        for start, end in subtract([(span.start_ms, span.end_ms)], holes):
            pieces.setdefault(span.participant_id, []).append(
                replace(span, start_ms=start, end_ms=end))
    drafts: list[_Draft] = []
    for participant_id, participant_spans in pieces.items():
        drafts.extend(_union_spans(participant_id, participant_spans))
    return drafts


def _union_spans(participant_id: int, spans: list[RawSpan]) -> list[_Draft]:
    """Merge one participant's overlapping or touching spans, keeping their provenance."""
    drafts: list[_Draft] = []
    for span in sorted(spans, key=lambda s: (s.start_ms, s.end_ms)):
        interval = (span.start_ms, max(span.end_ms, span.start_ms))
        if drafts and span.start_ms <= drafts[-1].end_ms:
            draft = drafts[-1]
            draft.end_ms = max(draft.end_ms, span.end_ms)
        else:
            draft = _Draft(participant_id=participant_id, label=span.label,
                           is_bot=span.is_bot, ambiguous=span.ambiguous,
                           start_ms=span.start_ms, end_ms=max(span.end_ms, span.start_ms))
            drafts.append(draft)
        draft.sources.add(span.source)
        draft.event_ids = tuple(dict.fromkeys(draft.event_ids + span.event_ids))
        (draft.caption if span.source == CAPTION else draft.tile).append(interval)
        if span.label and not draft.label:
            draft.label = span.label
    return drafts


def _split_by_ownership(drafts: list[_Draft], ownership: Sequence[Ownership]) -> list[_Draft]:
    """Step 3: clip every draft to the Recording that owns that time; drop the rest."""
    out: list[_Draft] = []
    for draft in drafts:
        for interval in ownership:
            start = max(draft.start_ms, interval.start_ms)
            end = min(draft.end_ms, interval.end_ms)
            if end <= start:
                continue
            piece = replace(draft, start_ms=start, end_ms=end,
                            recording_id=interval.recording_id,
                            own_start=interval.start_ms, own_end=interval.end_ms,
                            sources=set(draft.sources),
                            caption=_clip(draft.caption, start, end),
                            tile=_clip(draft.tile, start, end))
            if not piece.caption and not piece.tile:
                # The owned part came from a zero-length span; keep the sources we know.
                piece.caption = list(draft.caption)
            out.append(piece)
    return out


def _clip(intervals: list[tuple[int, int]], start: int, end: int) -> list[tuple[int, int]]:
    return [(max(start, s), min(end, e)) for s, e in intervals
            if min(end, e) > max(start, s)]


def _snap_starts(drafts: list[_Draft], regions: Mapping[int, Sequence[SpeechRegion]],
                 config: TurnConfig) -> None:
    """Step 4: move each start to the latest Speech_Region onset in the window (Req 7.5)."""
    for index, draft in enumerate(drafts):
        floor = max(_earlier_other_end(drafts, index, draft), draft.own_start)
        window_start = draft.start_ms - config.lookback_ms
        window_end = draft.start_ms + SNAP_FORWARD_MS
        candidates = [onset for onset in onsets(list(regions.get(draft.recording_id, ())))
                      if window_start <= onset <= window_end and onset >= floor
                      and onset < draft.end_ms]
        if not candidates:
            draft.start_kind = RAW
            continue
        draft.start_ms = max(candidates)
        draft.start_kind = SNAPPED


def _earlier_other_end(drafts: list[_Draft], index: int, draft: _Draft) -> int:
    """The latest end of an earlier turn of a *different* participant that does not
    overlap this one; a start may never be snapped back across it (Req 7.7)."""
    ends = [other.end_ms for other in drafts[:index]
            if other.participant_id != draft.participant_id
            and other.recording_id == draft.recording_id
            and other.end_ms <= draft.start_ms]
    return max(ends, default=-(2 ** 62))


def _snap_ends(drafts: list[_Draft], regions: Mapping[int, Sequence[SpeechRegion]],
               config: TurnConfig) -> None:
    """Step 5: move each end to the earliest offset after the last speech it covers (Req 7.6)."""
    for draft in drafts:
        ceiling = min(_next_other_start(drafts, draft), draft.own_end)
        region_list = list(regions.get(draft.recording_id, ()))
        low = max(draft.end_ms - SNAP_FORWARD_MS,
                  _last_region_start(region_list, draft))
        candidates = [offset for offset in offsets(region_list)
                      if low <= offset <= draft.end_ms + config.lookahead_ms
                      and offset <= ceiling and offset > draft.start_ms]
        if not candidates:
            draft.end_kind = RAW
            continue
        draft.end_ms = min(candidates)
        draft.end_kind = SNAPPED


def _next_other_start(drafts: list[_Draft], draft: _Draft) -> int:
    starts = [other.start_ms for other in drafts
              if other.participant_id != draft.participant_id
              and other.recording_id == draft.recording_id
              and other.start_ms >= draft.start_ms]
    return min(starts, default=2 ** 62)


def _last_region_start(regions: Sequence[SpeechRegion], draft: _Draft) -> int:
    """Start of the last Speech_Region the draft covers (so an end never moves before it)."""
    inside = [region.start_ms for region in regions
              if region.start_ms < draft.end_ms and region.end_ms > draft.start_ms]
    return max(inside, default=draft.start_ms)


def _split_and_merge(drafts: list[_Draft], regions: Mapping[int, Sequence[SpeechRegion]],
                     config: TurnConfig) -> list[_Draft]:
    """Step 6: split at long silences inside a turn, then merge turns close together."""
    split: list[_Draft] = []
    for draft in drafts:
        region_list = list(regions.get(draft.recording_id, ()))
        holes = [gap for gap in subtract([(draft.start_ms, draft.end_ms)],
                                         [(r.start_ms, r.end_ms) for r in region_list])
                 if gap[1] - gap[0] >= config.split_silence_ms]
        pieces = subtract([(draft.start_ms, draft.end_ms)], holes) or []
        if len(pieces) <= 1:
            split.append(draft)
            continue
        for number, (start, end) in enumerate(pieces):
            piece = replace(draft, start_ms=start, end_ms=end, sources=set(draft.sources),
                            caption=_clip(draft.caption, start, end),
                            tile=_clip(draft.tile, start, end),
                            start_kind=draft.start_kind if number == 0 else RAW,
                            end_kind=draft.end_kind if number == len(pieces) - 1 else RAW)
            split.append(piece)
    split.sort(key=lambda d: (d.recording_id, d.participant_id, d.start_ms))
    merged: list[_Draft] = []
    for draft in split:
        previous = merged[-1] if merged else None
        if (previous is not None and previous.participant_id == draft.participant_id
                and previous.recording_id == draft.recording_id
                and draft.start_ms - previous.end_ms < config.merge_gap_ms):
            previous.end_ms = max(previous.end_ms, draft.end_ms)
            previous.sources |= draft.sources
            previous.event_ids = tuple(dict.fromkeys(previous.event_ids + draft.event_ids))
            previous.caption += draft.caption
            previous.tile += draft.tile
            previous.end_kind = draft.end_kind
            continue
        merged.append(draft)
    return merged


def _finish(drafts: list[_Draft], regions: Mapping[int, Sequence[SpeechRegion]],
            config: TurnConfig) -> list[TurnDraft]:
    """Steps 7, 8 and 10: overlap flags, confidence, then the final order."""
    kept = [draft for draft in drafts if draft.end_ms > draft.start_ms]
    turns = [TurnDraft(participant_id=draft.participant_id, label=draft.label,
                       recording_id=draft.recording_id, start_ms=draft.start_ms,
                       end_ms=draft.end_ms, sources=frozenset(draft.sources),
                       confidence=_confidence(draft),
                       start_kind=draft.start_kind, end_kind=draft.end_kind,
                       event_ids=draft.event_ids, ambiguous_name=draft.ambiguous,
                       is_bot=draft.is_bot, overlapping=False)
             for draft in kept]
    overlapping = set()
    for i, turn in enumerate(turns):
        for j in range(i + 1, len(turns)):
            other = turns[j]
            if turn.participant_id == other.participant_id:
                continue
            if turn.start_ms < other.end_ms and other.start_ms < turn.end_ms:
                overlapping.add(i)
                overlapping.add(j)
    turns = [replace(turn, overlapping=True) if index in overlapping else turn
             for index, turn in enumerate(turns)]
    return sorted(turns, key=lambda t: (t.start_ms, t.participant_id))


def _confidence(draft: _Draft) -> float:
    """Req 7.9: how much to trust this attribution."""
    duration = max(1, draft.end_ms - draft.start_ms)
    caption_share = covered_share(draft.caption, draft.start_ms, draft.end_ms, duration)
    tile_share = covered_share(draft.tile, draft.start_ms, draft.end_ms, duration)
    if caption_share >= 0.5 and tile_share >= 0.5:
        value = 0.9
    elif CAPTION in draft.sources:
        value = 0.75
    elif TILE in draft.sources:
        value = 0.6
    else:
        value = 0.6
    for kind in (draft.start_kind, draft.end_kind):
        if kind == RAW:
            value -= 0.2
    if draft.ambiguous:
        value -= 0.2
    return round(min(1.0, max(0.0, value)), 3)


def covered_share(intervals: list[tuple[int, int]], start: int, end: int,
                  duration: int) -> float:
    covered = sum(max(0, min(end, e) - max(start, s)) for s, e in union(intervals))
    return covered / duration


def _unattributed(turns: Sequence[TurnDraft],
                  regions: Mapping[int, Sequence[SpeechRegion]],
                  ownership: Sequence[Ownership],
                  config: TurnConfig) -> list[UnattributedRegion]:
    """Step 9: speech longer than the minimum that no turn covers (Req 7.11, 7.14)."""
    out: list[UnattributedRegion] = []
    for interval in ownership:
        region_spans = [(region.start_ms, region.end_ms)
                        for region in regions.get(interval.recording_id, ())]
        owned = [(max(interval.start_ms, s), min(interval.end_ms, e))
                 for s, e in region_spans if min(interval.end_ms, e) > max(interval.start_ms, s)]
        taken = [(turn.start_ms, turn.end_ms) for turn in turns
                 if turn.recording_id == interval.recording_id]
        for start, end in subtract(owned, taken):
            if end - start > config.unattributed_min_ms:
                out.append(UnattributedRegion(interval.recording_id, start, end))
    return sorted(out, key=lambda region: (region.start_ms, region.recording_id))
