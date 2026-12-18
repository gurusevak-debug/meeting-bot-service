"""Run the offline part of the post-meeting pipeline on one WAV file (Req 27.5).

    manage.py transcribe_file meeting.wav
    manage.py transcribe_file meeting.wav --events events.json --json
    manage.py transcribe_file meeting.wav --captions captions.json --fake

It reads no database rows and makes no model call unless `--fake` is given (which uses a
scripted provider, so it still never reaches the network). This is the tool for tuning the
VAD and turn settings against real recordings: run it, listen to the file, compare.

Input files (both optional; `at_ms` values are offsets into the WAV, not epoch times):

    events.json    {"participants": {"1": {"label": "Asha"}},
                    "events": [{"id": 1, "kind": "caption_start", "at_ms": 1000,
                                "participant": 1, "block": "b1"}]}
    captions.json  {"participants": ..., "captions": [{"id": 1, "participant": 1,
                                                       "timestamp_ms": 1000,
                                                       "duration_ms": 2500}]}
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError

from bots.transcription import audio, config, turns as turns_mod, units as units_mod, vad

RECORDING_ID = 1
ORIGIN_MS = 0                 # the file starts the meeting clock; events are offsets


class Command(BaseCommand):
    help = "Print Speech_Regions, Raw_Spans, Speaker_Turns and units for one WAV file."

    def add_arguments(self, parser) -> None:
        parser.add_argument("wav", help="path to a 16-bit PCM WAV file")
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--events", help="Speaker_Events JSON (see the module docstring)")
        group.add_argument("--captions", help="legacy caption rows JSON (Req 7.2)")
        parser.add_argument("--fake", action="store_true",
                            help="also print one scripted transcript line per unit")
        parser.add_argument("--json", action="store_true", dest="as_json",
                            help="machine-readable output")

    def handle(self, *args: Any, **options: Any) -> None:
        path = Path(options["wav"]).expanduser()
        if not path.is_file():
            raise CommandError(f"no such file: {path}")
        try:
            probe = audio.probe(path)
            levels = audio.levels(path)
        except (audio.UnreadableAudio, OSError) as exc:
            raise CommandError(f"{path}: {exc}") from exc

        clock = turns_mod.MeetingClock([turns_mod.RecordingSpan(
            RECORDING_ID, ORIGIN_MS, probe.duration_ms, probe.layout.sample_rate,
            probe.layout.channels)])
        regions = vad.detect(levels, config.vad_config())
        meeting_regions = clock.to_meeting_regions(RECORDING_ID, regions)
        spans, source = self._spans(options, clock)
        result = turns_mod.build(spans, {RECORDING_ID: meeting_regions},
                                 clock.ownership(), config.turn_config())
        plan = units_mod.plan(result.turns, result.unattributed,
                              {RECORDING_ID: meeting_regions},
                              {RECORDING_ID: levels}, clock, config.unit_config())
        payload = {
            "file": str(path),
            "duration_ms": probe.duration_ms,
            "sample_rate": probe.layout.sample_rate,
            "speaker_source": source,
            "speaker_timeline_available": result.speaker_timeline_available,
            "speech_regions": [[r.start_ms, r.end_ms] for r in meeting_regions],
            "raw_spans": [self._span_row(span) for span in spans],
            "turns": [self._turn_row(turn) for turn in result.turns],
            "unattributed": [[r.start_ms, r.end_ms] for r in result.unattributed],
            "units": [self._unit_row(unit, options["fake"]) for unit in plan],
        }
        if options["as_json"]:
            self.stdout.write(json.dumps(payload, indent=2))
            return
        self._print_text(payload)

    # ---- input ------------------------------------------------------------------------
    def _spans(self, options: dict[str, Any],
               clock: turns_mod.MeetingClock) -> tuple[list[turns_mod.RawSpan], str]:
        if options.get("events"):
            data = self._load(options["events"])
            people = self._people(data)
            rows = [turns_mod.EventRow(
                id=int(item.get("id", index + 1)), kind=str(item["kind"]),
                at_ms=int(item["at_ms"]), participant_id=_participant(item),
                name_seen=str(item.get("name_seen", "")),
                block_key=str(item.get("block", item.get("block_key", ""))))
                for index, item in enumerate(data.get("events", data.get("items", [])))]
            return turns_mod.raw_spans(rows, clock, people), "events"
        if options.get("captions"):
            data = self._load(options["captions"])
            people = self._people(data)
            rows = [turns_mod.UtteranceRow(
                id=int(item.get("id", index + 1)), participant_id=_participant(item) or 0,
                timestamp_ms=int(item["timestamp_ms"]),
                duration_ms=int(item.get("duration_ms", 0)))
                for index, item in enumerate(data.get("captions", data.get("items", [])))]
            return turns_mod.legacy_spans(rows, clock, people), "legacy_captions"
        return [], "none"

    def _load(self, name: str) -> dict[str, Any]:
        path = Path(name).expanduser()
        if not path.is_file():
            raise CommandError(f"no such file: {path}")
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError as exc:
            raise CommandError(f"{path}: {exc}") from exc
        if isinstance(data, list):
            return {"items": data}
        if not isinstance(data, dict):
            raise CommandError(f"{path}: expected an object or a list")
        return data

    def _people(self, data: dict[str, Any]) -> dict[int, turns_mod.ParticipantInfo]:
        people = {}
        for key, value in (data.get("participants") or {}).items():
            if isinstance(value, str):
                value = {"label": value}
            people[int(key)] = turns_mod.ParticipantInfo(
                label=str(value.get("label", "")), is_bot=bool(value.get("is_bot")),
                ambiguous=bool(value.get("ambiguous")))
        return people

    # ---- output -----------------------------------------------------------------------
    @staticmethod
    def _span_row(span: turns_mod.RawSpan) -> dict[str, Any]:
        return {"participant": span.participant_id, "label": span.label,
                "source": span.source, "start_ms": span.start_ms, "end_ms": span.end_ms}

    @staticmethod
    def _turn_row(turn: turns_mod.TurnDraft) -> dict[str, Any]:
        return {"id": turn.key, "participant": turn.participant_id, "label": turn.label,
                "start_ms": turn.start_ms, "end_ms": turn.end_ms,
                "sources": sorted(turn.sources), "confidence": turn.confidence,
                "start_kind": turn.start_kind, "end_kind": turn.end_kind,
                "overlapping": turn.overlapping, "ambiguous_name": turn.ambiguous_name}

    @staticmethod
    def _unit_row(unit: units_mod.Unit, fake: bool) -> dict[str, Any]:
        row = {"key": unit.key[:12], "turn": unit.turn_id, "part": unit.part,
               "label": unit.label, "start_ms": unit.start_ms, "end_ms": unit.end_ms,
               "send_start_ms": unit.send_start_ms, "send_end_ms": unit.send_end_ms,
               "silent": unit.silent}
        if fake:
            row["text"] = "" if unit.silent else _fake_text(unit)
        return row

    def _print_text(self, payload: dict[str, Any]) -> None:
        write = self.stdout.write
        write(f"{payload['file']}  {payload['duration_ms']} ms  "
              f"{payload['sample_rate']} Hz  speakers from {payload['speaker_source']}")
        write(f"\nSpeech_Regions ({len(payload['speech_regions'])}):")
        for start, end in payload["speech_regions"]:
            write(f"  {_t(start)} - {_t(end)}  ({end - start} ms)")
        write(f"\nRaw_Spans ({len(payload['raw_spans'])}):")
        for span in payload["raw_spans"]:
            write(f"  {_t(span['start_ms'])} - {_t(span['end_ms'])}  {span['source']:7s} "
                  f"{span['label'] or span['participant']}")
        write(f"\nSpeaker_Turns ({len(payload['turns'])}):")
        for turn in payload["turns"]:
            flags = ",".join(filter(None, [
                "overlapping" if turn["overlapping"] else "",
                "ambiguous" if turn["ambiguous_name"] else ""]))
            write(f"  {_t(turn['start_ms'])} - {_t(turn['end_ms'])}  "
                  f"{turn['label'] or turn['participant']:12s} conf={turn['confidence']:.2f} "
                  f"{turn['start_kind']}/{turn['end_kind']} "
                  f"{'+'.join(turn['sources'])} {flags}")
        write(f"\nUnattributed ({len(payload['unattributed'])}):")
        for start, end in payload["unattributed"]:
            write(f"  {_t(start)} - {_t(end)}")
        write(f"\nUnits ({len(payload['units'])}):")
        for unit in payload["units"]:
            text = f"  {unit['text']!r}" if "text" in unit else ""
            write(f"  {_t(unit['start_ms'])} - {_t(unit['end_ms'])}  "
                  f"part={unit['part']} {'SILENT' if unit['silent'] else '      '} "
                  f"{unit['label'] or 'unknown speaker'}{text}")


def _participant(item: dict[str, Any]) -> int | None:
    value = item.get("participant", item.get("participant_id"))
    return None if value is None else int(value)


def _fake_text(unit: units_mod.Unit) -> str:
    """Stand-in for a model answer, so the whole shape can be seen without a key."""
    who = unit.label or "unknown speaker"
    return f"[fake] {who} said something for {unit.duration_ms} ms"


def _t(ms: int) -> str:
    seconds, milliseconds = divmod(max(0, int(ms)), 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}.{milliseconds:03d}"
