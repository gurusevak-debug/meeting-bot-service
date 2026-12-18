"""The `transcribe_meeting` job: one occurrence -> one Final_Transcript (design §5; Req 13).

The whole post-meeting path lives here, in the order of the design:

    requeue while a bot is still live -> start a version -> pick usable Recordings ->
    levels + VAD -> raw spans (events, else legacy captions) -> turns -> units ->
    transcribe (with the audio and cost caps) -> transliterate -> assemble ->
    store version + turns + lines in ONE transaction -> make it current if it is better

Nothing here touches `Utterance`: the caption transcript stays exactly as the bot saved it
(Req 13.10). Every exit path removes the job's work folder (Req 8.10).
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    Recording,
    SpeakerEvent,
    SpeakerTurn,
    TranscriptLine,
    UnitResult,
    Utterance,
)
from bots.recordings import resolve_recording_path

from . import assemble as assemble_mod
from . import audio, config, jobs, transliterate, turns as turns_mod, units as units_mod, vad
from .client import AuthFailed, LLMClient, Usage
from .jobs import JobContext, PermanentJobError
from .providers.base import ProviderError
from .transcribe import PROMPT_VERSION, TranscribeOptions, UnitTranscriber
from .validate import MIXED, UNDETERMINED

logger = logging.getLogger(__name__)

WORK_DIR_NAME = ".work"
MIN_USABLE_MS = 1000
REQUEUE_SECONDS = 60

# Reasons a transcript was not produced (Req 13.4, 13.5).
NO_RECORDING = "no_recording"
RECORDING_DISABLED = "recording_disabled"
LOW_DISK = "low_disk"
NEVER_ADMITTED = "never_admitted"
NO_SPEECH_AUDIO = "no_speech_audio"
AUTH_FAILED = "auth_failed"
ALL_UNITS_FAILED = "all_units_failed"


@dataclass
class Prepared:
    """Everything the model-calling part needs, after all the offline work is done."""

    clock: turns_mod.MeetingClock
    recordings: list[Recording]
    paths: dict[int, Path]
    hashed: dict[int, int]
    levels: dict[int, audio.Levels]
    regions: dict[int, list[vad.SpeechRegion]]
    turns: tuple[turns_mod.TurnDraft, ...]
    unattributed: tuple[turns_mod.UnattributedRegion, ...]
    units: list[units_mod.Unit]
    speaker_source: str
    timeline_available: bool


# ---- settings snapshot ------------------------------------------------------------------
SNAPSHOT_SETTINGS: tuple[str, ...] = (
    "TRANSCRIPT_LLM_PROVIDER", "TRANSCRIPT_LLM_MODEL", "TRANSCRIPT_HINDI_SCRIPT",
    "TRANSCRIPT_TEXT_MODEL", "TRANSCRIPT_PROMPT_CONTEXT_CHARS",
    "TRANSCRIPT_MAX_WORDS_PER_SECOND", "TRANSCRIPT_MAX_AUDIO_MINUTES",
    "TRANSCRIPT_MAX_COST_PER_MEETING", "TRANSCRIPT_INCLUDE_BOT_SPEECH",
    "TRANSCRIPT_UNIT_PAD_MS", "TRANSCRIPT_UNIT_MIN_MS", "TRANSCRIPT_UNIT_MAX_SECONDS",
    "TRANSCRIPT_SILENCE_DBFS", "TRANSCRIPT_TURN_LOOKBACK_MS",
    "TRANSCRIPT_TURN_LOOKAHEAD_MS", "TRANSCRIPT_TURN_SPLIT_SILENCE_MS",
    "TRANSCRIPT_VAD_MARGIN_DB", "TRANSCRIPT_VAD_ABS_MIN_DBFS",
    "TRANSCRIPT_VAD_HANGOVER_MS", "TRANSCRIPT_VAD_MIN_SPEECH_MS",
    "TRANSCRIPT_VAD_MERGE_GAP_MS", "TRANSCRIPT_LANGUAGE_HINTS", "TRANSCRIPT_KEYWORDS",
)


def settings_snapshot() -> dict:
    """Every setting that shaped this version, never a secret (Req 13.1, 16.2)."""
    snapshot: dict[str, Any] = {}
    for name in SNAPSHOT_SETTINGS:
        value = getattr(settings, name, None)
        snapshot[name] = list(value) if isinstance(value, (list, tuple)) else value
    return snapshot


# ---- providers --------------------------------------------------------------------------
_speech_provider_factory = None
_text_provider_factory = None


def set_provider_factories(speech=None, text=None) -> None:
    """Tests (and `--fake`) install scripted providers here instead of calling OpenAI."""
    global _speech_provider_factory, _text_provider_factory
    _speech_provider_factory = speech
    _text_provider_factory = text


def speech_provider():
    if _speech_provider_factory is not None:
        return _speech_provider_factory()
    from .providers.openai_provider import OpenAISpeechProvider

    return OpenAISpeechProvider(settings.TRANSCRIPT_LLM_API_KEY,
                                float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS))


def text_provider():
    if _text_provider_factory is not None:
        return _text_provider_factory()
    from .providers.openai_provider import OpenAITextProvider

    key = (getattr(settings, "TRANSCRIPT_TEXT_API_KEY", "")
           or settings.TRANSCRIPT_LLM_API_KEY)
    return OpenAITextProvider(key, float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS))


# ---- recordings and inputs --------------------------------------------------------------
def live_transcriber_or_open_recording(meeting: Meeting, now: datetime) -> bool:
    """Req 5.8: the meeting is not finished yet, so the job waits."""
    if meeting.live_bots().filter(role=Bot.Role.TRANSCRIBER).exists():
        return True
    return meeting.recordings.filter(state=Recording.State.RECORDING).exists()


def usable_recordings(meeting: Meeting) -> list[Recording]:
    """Completed, present, long enough and not failing their fingerprint (Req 4.6, 13.4)."""
    out = []
    for recording in meeting.recordings.filter(
            state=Recording.State.COMPLETED,
            audio_deleted_at__isnull=True).exclude(
                integrity=Recording.Integrity.FAILED).exclude(
                    usable=Recording.Usable.NO).order_by("started_at", "pk"):
        if recording.duration_ms < MIN_USABLE_MS:
            continue
        out.append(recording)
    return out


def skip_reason(meeting: Meeting) -> str:
    """Why an occurrence has no audio at all (Req 13.5)."""
    flags = meeting.flags or {}
    if flags.get("recording_skipped") == "low_disk":
        return LOW_DISK
    if not meeting.bots.exclude(end_reason=Bot.EndReason.NEVER_ADMITTED).exists() \
            and meeting.bots.exists():
        return NEVER_ADMITTED
    if not getattr(settings, "RECORDING_ENABLED", True):
        return RECORDING_DISABLED
    return NO_RECORDING


def participant_infos(meeting: Meeting) -> dict[int, turns_mod.ParticipantInfo]:
    """Participant label, bot flag and the `duplicate_names` flag (Req 7.13)."""
    duplicates = {str(name).strip().casefold()
                  for name in (meeting.flags or {}).get("duplicate_names", [])}
    infos: dict[int, turns_mod.ParticipantInfo] = {}
    for participant in meeting.participants.all():
        label = participant.full_name or participant.uuid or ""
        infos[participant.pk] = turns_mod.ParticipantInfo(
            label=label, is_bot=participant.is_bot,
            ambiguous=label.strip().casefold() in duplicates)
    return infos


def raw_spans_for(meeting: Meeting, clock: turns_mod.MeetingClock,
                 infos: dict[int, turns_mod.ParticipantInfo]) -> tuple[list, str]:
    """Speaker_Events if there are any, else the legacy caption rows (Req 7.1, 7.2)."""
    events = [turns_mod.EventRow(id=row.pk, kind=row.kind, at_ms=row.at_ms,
                                 participant_id=row.participant_id,
                                 name_seen=row.name_seen, block_key=row.block_key)
              for row in SpeakerEvent.objects.filter(meeting=meeting)
              .order_by("at_ms", "pk")]
    if events:
        return turns_mod.raw_spans(events, clock, infos), FinalTranscript.SpeakerSource.EVENTS
    rows = [turns_mod.UtteranceRow(id=row.pk, participant_id=row.participant_id,
                                   timestamp_ms=row.timestamp_ms,
                                   duration_ms=row.duration_ms)
            for row in Utterance.objects.filter(meeting=meeting).order_by("timestamp_ms",
                                                                          "pk")]
    if rows:
        return (turns_mod.legacy_spans(rows, clock, infos),
                FinalTranscript.SpeakerSource.LEGACY_CAPTIONS)
    return [], FinalTranscript.SpeakerSource.NONE


# ---- the job ----------------------------------------------------------------------------
def handle_transcribe_meeting(job: Job, ctx: JobContext) -> dict:
    """The `transcribe_meeting` handler (design §5)."""
    if job.meeting_id is None:
        raise PermanentJobError("transcribe_meeting job without a meeting")
    meeting = Meeting.objects.get(pk=job.meeting_id)
    now = timezone.now()
    if live_transcriber_or_open_recording(meeting, now):
        ctx.requeue(REQUEUE_SECONDS, count_attempt=False)
        logger.info("Meeting %s is still live; the transcript job waits",
                    meeting.object_id)
        return {"requeued": "still_live"}
    work_dir = Path(settings.RECORDINGS_DIR) / WORK_DIR_NAME / str(job.pk)
    try:
        return _run(job, ctx, meeting)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)       # Req 8.10


def _run(job: Job, ctx: JobContext, meeting: Meeting) -> dict:
    version = _start_version(meeting)
    ctx.progress(phase="preparing", final_transcript=version.object_id)
    recordings = usable_recordings(meeting)
    if not recordings:
        reason = skip_reason(meeting)
        status = (FinalTranscript.Status.FAILED if reason == NO_RECORDING
                  else FinalTranscript.Status.SKIPPED)
        return _finish(meeting, version, status, reason)
    prepared = _prepare(meeting, recordings)
    if not any(not unit.silent for unit in prepared.units):
        return _finish(meeting, version, FinalTranscript.Status.SKIPPED, NO_SPEECH_AUDIO,
                       prepared=prepared)
    options, usage = _options(meeting, job)
    client = LLMClient(timeout_s=float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS),
                       max_concurrency=int(settings.TRANSCRIPT_LLM_MAX_CONCURRENCY),
                       usage=usage, secrets=tuple(_secrets()))
    sendable = [unit for unit in prepared.units
                if not (unit.is_bot and not options_include_bot(options))]
    ctx.progress(phase="transcribing", units_total=len(sendable),
                 audio_total_s=round(sum(u.send_duration_ms for u in sendable) / 1000, 1))
    transcriber = UnitTranscriber(
        speech_provider(), client, options, prepared.paths, prepared.hashed,
        meeting_label=meeting.object_id, cancel=ctx.cancel_event,
        progress=lambda done, _total: ctx.progress(units_done=done))
    try:
        outcome = transcriber.run(prepared.units)
    except AuthFailed as exc:
        logger.error("Meeting %s: the provider rejected our credentials; no further calls",
                     meeting.object_id)
        return _finish(meeting, version, FinalTranscript.Status.FAILED, AUTH_FAILED,
                       prepared=prepared, usage=usage, error=str(exc))
    if ctx.cancelled():
        ctx.requeue(REQUEUE_SECONDS, count_attempt=False)
        logger.info("Meeting %s: shutting down; the stored unit results will be reused",
                    meeting.object_id)
        version.delete()
        return {"requeued": "shutdown"}
    rows = _result_rows(outcome.results)
    if getattr(settings, "TRANSCRIPT_HINDI_SCRIPT", "roman") == "roman":
        ctx.progress(phase="normalizing")
        rows, script_normalized = _transliterate(rows, client)
    else:
        script_normalized = False
    assembled = assemble_mod.assemble(rows, prepared.units, prepared.turns)
    ctx.progress(phase="saving", lines=len(assembled.lines))
    status, reason = _status_for(prepared, outcome, assembled)
    return _finish(meeting, version, status, reason, prepared=prepared, usage=usage,
                   assembled=assembled, script_normalized=script_normalized,
                   outcome=outcome)


def options_include_bot(options: TranscribeOptions) -> bool:
    return True          # bot turns are filtered in the Unit_Planner (Req 8.7)


def _secrets() -> list[str]:
    from .redact import configured_secrets

    return configured_secrets()


def _start_version(meeting: Meeting) -> FinalTranscript:
    """A new `processing` version; the current one stays current until this finishes."""
    with transaction.atomic():
        latest = FinalTranscript.objects.select_for_update().filter(
            meeting=meeting).order_by("-version").values_list("version", flat=True).first()
        return FinalTranscript.objects.create(
            meeting=meeting, version=(latest or 0) + 1,
            status=FinalTranscript.Status.PROCESSING,
            provider=str(getattr(settings, "TRANSCRIPT_LLM_PROVIDER", "")),
            model=str(getattr(settings, "TRANSCRIPT_LLM_MODEL", "")),
            prompt_version=PROMPT_VERSION, settings_snapshot=settings_snapshot())


def _prepare(meeting: Meeting, recordings: list[Recording]) -> Prepared:
    """All the offline work: audio levels, VAD, turns and units."""
    spans, paths, hashed = [], {}, {}
    for recording in recordings:
        path = resolve_recording_path(recording.file_path)
        paths[recording.pk] = path
        if recording.hashed_bytes:
            hashed[recording.pk] = recording.hashed_bytes
        spans.append(turns_mod.RecordingSpan(
            recording_id=recording.pk,
            started_at_ms=int(recording.started_at.timestamp() * 1000),
            duration_ms=recording.duration_ms, sample_rate=recording.sample_rate,
            channels=recording.channels))
    clock = turns_mod.MeetingClock(spans)
    levels: dict[int, audio.Levels] = {}
    regions: dict[int, list[vad.SpeechRegion]] = {}
    vad_config = config.vad_config()
    for recording in recordings:
        level = audio.levels(paths[recording.pk], hashed.get(recording.pk))
        levels[recording.pk] = level
        regions[recording.pk] = clock.to_meeting_regions(
            recording.pk, vad.detect(level, vad_config))
    infos = participant_infos(meeting)
    spans_list, speaker_source = raw_spans_for(meeting, clock, infos)
    built = turns_mod.build(spans_list, regions, clock.ownership(), config.turn_config())
    planned = units_mod.plan(built.turns, built.unattributed, regions, levels, clock,
                             config.unit_config())
    return Prepared(clock=clock, recordings=recordings, paths=paths, hashed=hashed,
                    levels=levels, regions=regions, turns=built.turns,
                    unattributed=built.unattributed, units=planned,
                    speaker_source=speaker_source,
                    timeline_available=built.speaker_timeline_available)


def _options(meeting: Meeting, job: Job) -> tuple[TranscribeOptions, Usage]:
    from .validate import clean_keywords

    options_data = meeting.options or {}
    hints = tuple(options_data.get("language_hints") or ()) or tuple(
        getattr(settings, "TRANSCRIPT_LANGUAGE_HINTS", ()) or ())
    names = [participant.full_name or participant.uuid
             for participant in meeting.participants.all()]
    keywords = clean_keywords(list(names) + list(
        getattr(settings, "TRANSCRIPT_KEYWORDS", ()) or ()), logger=logger)
    usage = Usage(
        audio_price_per_minute=float(getattr(settings, "TRANSCRIPT_AUDIO_PRICE_PER_MINUTE",
                                             0.0)),
        text_price_in_per_mtok=float(getattr(settings, "TRANSCRIPT_TEXT_PRICE_IN_PER_MTOK",
                                             0.0)),
        text_price_out_per_mtok=float(getattr(settings,
                                              "TRANSCRIPT_TEXT_PRICE_OUT_PER_MTOK", 0.0)))
    options = TranscribeOptions(
        model=str(settings.TRANSCRIPT_LLM_MODEL), keywords=keywords, languages=hints,
        title=meeting.title or "",
        context_chars=int(getattr(settings, "TRANSCRIPT_PROMPT_CONTEXT_CHARS", 500)),
        max_words_per_second=float(getattr(settings, "TRANSCRIPT_MAX_WORDS_PER_SECOND",
                                           6.0)),
        max_audio_seconds=float(getattr(settings, "TRANSCRIPT_MAX_AUDIO_MINUTES", 240)) * 60,
        max_cost=float(getattr(settings, "TRANSCRIPT_MAX_COST_PER_MEETING", 0.0) or 0.0),
        reuse_unit_results=bool((job.payload or {}).get("reuse_unit_results")))
    return options, usage


def _result_rows(results: dict[str, UnitResult]) -> dict[str, assemble_mod.ResultRow]:
    return {key: assemble_mod.ResultRow(key=key, status=result.status, text=result.text,
                                        language=result.language or UNDETERMINED,
                                        text_original=result.text_original)
            for key, result in results.items()}


def _transliterate(rows: dict[str, assemble_mod.ResultRow],
                   client: LLMClient) -> tuple[dict[str, assemble_mod.ResultRow], bool]:
    """Devanagari -> Roman on the unit texts, before the lines are assembled (Req 10.8)."""
    model = str(getattr(settings, "TRANSCRIPT_TEXT_MODEL", "") or "")
    keys = [key for key, row in rows.items() if transliterate.needs_roman(row.text)]
    if not keys:
        return rows, True
    items = [transliterate.TextItem(id=index, text=rows[key].text)
             for index, key in enumerate(keys)]
    try:
        result = transliterate.apply(items, text_provider(), client, model)
    except (ProviderError, AuthFailed) as exc:
        logger.warning("Transliteration was skipped (%s); the Devanagari text is kept", exc)
        return rows, False
    out = dict(rows)
    for item in result.items:
        key = keys[item.id]
        if item.text != out[key].text:
            out[key] = assemble_mod.ResultRow(key=key, status=out[key].status,
                                              text=item.text, language=out[key].language,
                                              text_original=item.text_original
                                              or out[key].text)
    return out, result.script_normalized


def _status_for(prepared: Prepared, outcome, assembled) -> tuple[str, str]:
    """Req 13.2-13.4: completed, partial (with a reason) or failed."""
    sent = [unit for unit in prepared.units if not unit.silent]
    statuses = [outcome.results[unit.key].status for unit in sent
                if unit.key in outcome.results]
    failed = [status for status in statuses if status == UnitResult.Status.FAILED]
    missing = len(sent) - len(statuses)
    if sent and len(failed) == len(sent):
        return FinalTranscript.Status.FAILED, ALL_UNITS_FAILED
    if outcome.reason:
        return FinalTranscript.Status.PARTIAL, outcome.reason
    if failed or missing:
        return FinalTranscript.Status.PARTIAL, "units_failed"
    return FinalTranscript.Status.COMPLETED, ""


def _finish(meeting: Meeting, version: FinalTranscript, status: str, reason: str,
            prepared: Prepared | None = None, usage: Usage | None = None,
            assembled=None, script_normalized: bool = False, outcome=None,
            error: str = "") -> dict:
    """Store the version, its turns and its lines in one transaction (Req 13.6)."""
    now = timezone.now()
    with transaction.atomic():
        version.status = status
        version.reason = reason
        version.completed_at = now
        version.script_normalized = script_normalized
        if prepared is not None:
            version.recording_ids = sorted(r.pk for r in prepared.recordings)
            version.clock_origin = datetime.fromtimestamp(
                prepared.clock.origin_ms / 1000, tz=dt_timezone.utc)
            version.speaker_source = prepared.speaker_source
            version.speaker_timeline_available = prepared.timeline_available
            version.timing_legacy = any(r.timing_version == 1 for r in prepared.recordings)
        if usage is not None:
            version.audio_seconds_sent = round(usage.audio_seconds, 3)
            version.text_input_tokens = usage.input_tokens
            version.text_output_tokens = usage.output_tokens
            version.cost_estimate = round(usage.cost, 4)
        if assembled is not None:
            version.languages = list(assembled.languages)
            version.stats = dict(assembled.stats)
            version.failed_ranges = list(assembled.failed_ranges)
        if error:
            version.stats = {**(version.stats or {}), "error": error[:500]}
        version.save()
        turn_rows = _save_turns(version, prepared) if prepared is not None else {}
        if assembled is not None:
            _save_lines(version, assembled.lines, turn_rows)
        _make_current_if_better(meeting, version)
    _enqueue_followups(meeting, version)
    logger.info("Meeting %s: final transcript %s v%d %s%s", meeting.object_id,
                version.object_id, version.version, status,
                f" ({reason})" if reason else "")
    return {"final_transcript": version.object_id, "status": status, "reason": reason,
            "lines": len(assembled.lines) if assembled is not None else 0,
            "units": len(prepared.units) if prepared is not None else 0,
            "reused": getattr(outcome, "reused", 0)}


def _enqueue_followups(meeting: Meeting, version: FinalTranscript) -> None:
    """Translations and webhooks for the stored version (Req 15.2, 23.1). Never raises:
    the transcript is already saved, and a follow-up problem must not undo it."""
    from . import translate as translate_mod
    from . import webhooks as webhooks_mod

    try:
        translate_mod.enqueue_for_version(version)
    except Exception:
        logger.exception("Meeting %s: the translation jobs could not be queued",
                         meeting.object_id)
    try:
        webhooks_mod.enqueue_for_version(version)
    except Exception:
        logger.exception("Meeting %s: the webhook jobs could not be queued",
                         meeting.object_id)


def _save_turns(version: FinalTranscript, prepared: Prepared) -> dict[str, SpeakerTurn]:
    rows = {}
    for turn in prepared.turns:
        row = SpeakerTurn.objects.create(
            final_transcript=version, participant_id=turn.participant_id,
            label=turn.label, recording_id=turn.recording_id, turn_key=turn.key,
            start_ms=turn.start_ms, end_ms=turn.end_ms, sources=sorted(turn.sources),
            confidence=turn.confidence, start_kind=turn.start_kind,
            end_kind=turn.end_kind, event_ids=list(turn.event_ids),
            ambiguous_name=turn.ambiguous_name, is_bot=turn.is_bot,
            overlapping=turn.overlapping)
        rows[turn.key] = row
    return rows


def _save_lines(version: FinalTranscript, lines, turn_rows: dict[str, SpeakerTurn]) -> None:
    TranscriptLine.objects.bulk_create([
        TranscriptLine(
            final_transcript=version, seq=line.seq, start_ms=line.start_ms,
            end_ms=line.end_ms, participant_id=line.participant_id,
            speaker_name=line.speaker_name, is_bot=line.is_bot, text=line.text,
            text_original=line.text_original, language=line.language,
            attribution=line.attribution,
            speaker_turn=turn_rows.get(line.turn_key) if line.turn_key else None,
            turn_ids=[turn_rows[key].object_id for key in line.turn_keys
                      if key in turn_rows],
            overlapping=line.overlapping, suspect=line.suspect)
        for line in lines])


def _make_current_if_better(meeting: Meeting, version: FinalTranscript) -> None:
    """Req 13.7, 13.8: only a completed or partial version becomes current."""
    if version.status not in (FinalTranscript.Status.COMPLETED,
                              FinalTranscript.Status.PARTIAL):
        return
    current = meeting.current_transcript
    if current is not None and current.version > version.version:
        return
    Meeting.objects.filter(pk=meeting.pk).update(current_transcript=version,
                                                 updated_at=timezone.now())
    meeting.current_transcript = version


jobs.register(Job.Kind.TRANSCRIBE_MEETING, handle_transcribe_meeting)
