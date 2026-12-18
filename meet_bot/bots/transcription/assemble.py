"""Line_Assembler: Unit_Results + Speaker_Turns -> Transcript_Lines (design §5.7; Req 12).

Pure and deterministic. One line per `ok`/`suspect` result, with the unit's **unpadded**
times, then neighbouring lines of the same person are merged when that is safe (Req 12.4),
and the shares that go into `FinalTranscript.stats` are computed from the finished lines.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from .turns import TurnDraft
from .units import Unit
from .validate import MIXED, UNDETERMINED

UNKNOWN_SPEAKER = "Unknown speaker"
ATTRIBUTION_TURN = "turn"
ATTRIBUTION_UNKNOWN = "unknown"

# Req 12.4: when two neighbouring lines of one person become one.
MERGE_GAP_MS = 1500
MERGE_MAX_SPAN_MS = 60_000


@dataclass(frozen=True)
class ResultRow:
    """What the assembler needs about one transcribed unit."""

    key: str
    status: str                 # ok | suspect (others are not lines)
    text: str
    language: str = UNDETERMINED
    text_original: str = ""


@dataclass(frozen=True)
class LineDraft:
    seq: int
    start_ms: int
    end_ms: int
    participant_id: int | None
    speaker_name: str
    is_bot: bool
    text: str
    language: str
    attribution: str
    turn_key: str | None
    turn_keys: tuple[str, ...]
    overlapping: bool
    suspect: bool
    text_original: str = ""

    @property
    def duration_ms(self) -> int:
        return max(0, self.end_ms - self.start_ms)


@dataclass(frozen=True)
class AssembleResult:
    lines: tuple[LineDraft, ...]
    languages: tuple[str, ...] = ()          # by total spoken time (Req 13.9)
    stats: dict = field(default_factory=dict)
    failed_ranges: tuple[dict, ...] = ()


def lines(results: Mapping[str, ResultRow], units: Sequence[Unit],
          turns: Sequence[TurnDraft]) -> tuple[LineDraft, ...]:
    """Steps 1-3 of design §5.7: create, order, merge."""
    by_key = {turn.key: turn for turn in turns}
    drafts: list[LineDraft] = []
    for unit in units:
        result = results.get(unit.key)
        if result is None or result.status not in ("ok", "suspect") or not result.text:
            continue
        turn = by_key.get(unit.turn_id) if unit.turn_id else None
        drafts.append(_line_for(unit, result, turn))
    drafts.sort(key=lambda line: (line.start_ms,
                                  line.participant_id if line.participant_id is not None
                                  else 2 ** 31, line.seq))
    merged = _merge(drafts)
    return tuple(replace(line, seq=index) for index, line in enumerate(merged, start=1))


def _line_for(unit: Unit, result: ResultRow, turn: TurnDraft | None) -> LineDraft:
    if turn is not None:
        return LineDraft(seq=unit.part, start_ms=unit.start_ms, end_ms=unit.end_ms,
                         participant_id=turn.participant_id,
                         speaker_name=turn.label or UNKNOWN_SPEAKER, is_bot=turn.is_bot,
                         text=result.text, language=result.language,
                         attribution=ATTRIBUTION_TURN, turn_key=turn.key,
                         turn_keys=(turn.key,), overlapping=turn.overlapping,
                         suspect=result.status == "suspect",
                         text_original=result.text_original)
    return LineDraft(seq=unit.part, start_ms=unit.start_ms, end_ms=unit.end_ms,
                     participant_id=None, speaker_name=UNKNOWN_SPEAKER, is_bot=False,
                     text=result.text, language=result.language,
                     attribution=ATTRIBUTION_UNKNOWN, turn_key=None, turn_keys=(),
                     overlapping=False, suspect=result.status == "suspect",
                     text_original=result.text_original)


def _merge(drafts: Sequence[LineDraft]) -> list[LineDraft]:
    """Req 12.4, 12.5: join a person's consecutive lines; `mixed` when languages differ."""
    out: list[LineDraft] = []
    for line in drafts:
        previous = out[-1] if out else None
        if previous is None or not _mergeable(previous, line):
            out.append(line)
            continue
        out[-1] = replace(
            previous, end_ms=max(previous.end_ms, line.end_ms),
            text=f"{previous.text} {line.text}".strip(),
            text_original=" ".join(part for part in
                                   (previous.text_original, line.text_original) if part),
            language=previous.language if previous.language == line.language else MIXED,
            turn_keys=tuple(dict.fromkeys(previous.turn_keys + line.turn_keys)),
            suspect=previous.suspect or line.suspect)
    return out


def _mergeable(previous: LineDraft, line: LineDraft) -> bool:
    return (previous.participant_id is not None
            and previous.participant_id == line.participant_id
            and not previous.overlapping and not line.overlapping
            and 0 <= line.start_ms - previous.end_ms < MERGE_GAP_MS
            and max(previous.end_ms, line.end_ms) - previous.start_ms <= MERGE_MAX_SPAN_MS)


def languages_by_time(drafts: Sequence[LineDraft]) -> tuple[str, ...]:
    """Req 13.9: the languages of the lines, most spoken time first."""
    totals: dict[str, int] = {}
    for line in drafts:
        if not line.language or line.language == UNDETERMINED:
            continue
        totals[line.language] = totals.get(line.language, 0) + line.duration_ms
    return tuple(code for code, _ms in sorted(totals.items(),
                                              key=lambda item: (-item[1], item[0])))


def stats_for(drafts: Sequence[LineDraft], turns: Sequence[TurnDraft],
              units: Sequence[Unit], results: Mapping[str, ResultRow]) -> dict:
    """Req 12.8: shares of spoken time by attribution and by turn source, plus counts."""
    by_key = {turn.key: turn for turn in turns}
    spoken = sum(line.duration_ms for line in drafts) or 0
    attribution: dict[str, int] = {}
    sources: dict[str, int] = {}
    for line in drafts:
        attribution[line.attribution] = attribution.get(line.attribution, 0) \
            + line.duration_ms
        turn = by_key.get(line.turn_key) if line.turn_key else None
        label = "+".join(sorted(turn.sources)) if turn is not None else "none"
        sources[label] = sources.get(label, 0) + line.duration_ms
    statuses: dict[str, int] = {}
    for result in results.values():
        statuses[result.status] = statuses.get(result.status, 0) + 1
    return {
        "spoken_ms": spoken,
        "lines": len(drafts),
        "units": len(units),
        "unit_statuses": statuses,
        "attribution_share": _share(attribution, spoken),
        "source_share": _share(sources, spoken),
    }


def _share(totals: Mapping[str, int], spoken: int) -> dict:
    if not spoken:
        return {key: 0.0 for key in totals}
    return {key: round(value / spoken, 4) for key, value in sorted(totals.items())}


def failed_ranges(units: Sequence[Unit], results: Mapping[str, ResultRow]) -> tuple[dict, ...]:
    """Req 13.3: the time ranges that have no text, so a partial transcript says where."""
    out = []
    for unit in sorted(units, key=lambda u: (u.start_ms, u.part)):
        result = results.get(unit.key)
        if result is not None and result.status in ("ok", "suspect", "empty", "silent"):
            continue
        out.append({"start_ms": unit.start_ms, "end_ms": unit.end_ms,
                    "speaker": unit.label or UNKNOWN_SPEAKER,
                    "reason": result.status if result is not None else "not_sent"})
    return tuple(out)


def assemble(results: Mapping[str, ResultRow], units: Sequence[Unit],
             turns: Sequence[TurnDraft]) -> AssembleResult:
    """Everything the pipeline needs to store one version."""
    drafts = lines(results, units, turns)
    return AssembleResult(lines=drafts, languages=languages_by_time(drafts),
                          stats=stats_for(drafts, turns, units, results),
                          failed_ranges=failed_ranges(units, results))
