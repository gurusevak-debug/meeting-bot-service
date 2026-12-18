"""Turn checks: re-transcribe one turn's audio as evidence (design §7; Req 24.5-24.8).

The clip goes to the Speech_Provider with **no prompt and no keywords**, so the answer is
what the model hears without any of our context. The similarity against the stored lines is
a plain `difflib` ratio over normalised word lists; below `SIMILARITY_THRESHOLD` the check
is marked `differs`, which the Dashboard shows next to the line.

Checks are capped per occurrence per hour (Req 24.7) and never edited once written
(Req 24.10).
"""

from __future__ import annotations

import difflib
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bots.models import Job, Meeting, Recording, SpeakerTurn, TranscriptLine, TurnCheck
from bots.recordings import resolve_recording_path

from . import audio, jobs
from .client import AuthFailed, LLMClient, Usage
from .jobs import JobContext, PermanentJobError
from .providers.base import ProviderError, SpeechRequest
from .validate import clean_text, language_of

logger = logging.getLogger(__name__)

# Req 24.3: the clip is the turn plus this much on each side, clipped to the file.
CLIP_PAD_MS = 250
SIMILARITY_THRESHOLD = 0.6
DEFAULT_MAX_PER_HOUR = 60


def max_per_hour() -> int:
    return int(getattr(settings, "TURN_CHECK_MAX_PER_HOUR", DEFAULT_MAX_PER_HOUR))


def checks_in_last_hour(meeting: Meeting, now=None) -> int:
    now = now or timezone.now()
    return TurnCheck.objects.filter(
        speaker_turn__final_transcript__meeting=meeting,
        created_at__gte=now - timedelta(hours=1)).count()


def rate_limited(meeting: Meeting, now=None) -> bool:
    return checks_in_last_hour(meeting, now) >= max_per_hour()


def existing_check(turn: SpeakerTurn, model: str) -> TurnCheck | None:
    return TurnCheck.objects.filter(speaker_turn=turn, model=model).first()


def clip_window(turn: SpeakerTurn, recording: Recording) -> tuple[int, int]:
    """The turn's span on the Recording_Clock, padded and clipped to the file (Req 24.3)."""
    origin = turn.final_transcript.clock_origin
    start_ms = turn.start_ms
    end_ms = turn.end_ms
    if origin is not None and recording.started_at is not None:
        offset = int((recording.started_at - origin).total_seconds() * 1000)
        start_ms -= offset
        end_ms -= offset
    start = max(0, start_ms - CLIP_PAD_MS)
    end = min(max(start + 1, end_ms + CLIP_PAD_MS), recording.duration_ms or end_ms
              + CLIP_PAD_MS)
    return start, end


def normalised_words(text: str) -> list[str]:
    return [word for word in re.split(r"\W+", (text or "").casefold()) if word]


def similarity(left: str, right: str) -> float:
    """Word-level ratio in [0, 1]; two empty texts count as identical."""
    a, b = normalised_words(left), normalised_words(right)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return round(difflib.SequenceMatcher(None, a, b).ratio(), 4)


def stored_text(turn: SpeakerTurn) -> str:
    """The transcript text linked to this turn, as stored in its version."""
    lines = TranscriptLine.objects.filter(final_transcript=turn.final_transcript).filter(
        speaker_turn=turn)
    if not lines.exists():
        lines = TranscriptLine.objects.filter(
            final_transcript=turn.final_transcript,
            turn_ids__contains=turn.object_id)
    return " ".join(lines.order_by("seq").values_list("text", flat=True))


def enqueue(turn: SpeakerTurn, model: str = "", user=None) -> Job:
    model = model or str(settings.TRANSCRIPT_LLM_MODEL)
    return jobs.JobQueue().enqueue(
        Job.Kind.CHECK_TURN, meeting=turn.final_transcript.meeting, ref=turn.object_id,
        payload={"turn": turn.object_id, "model": model,
                 "requested_by": getattr(user, "pk", None)})


def handle_check_turn(job: Job, ctx: JobContext) -> dict:
    payload = job.payload or {}
    turn = SpeakerTurn.objects.filter(
        object_id=payload.get("turn") or job.ref).select_related(
            "final_transcript", "recording").first()
    if turn is None:
        raise PermanentJobError(f"no speaker turn {payload.get('turn') or job.ref!r}")
    model = str(payload.get("model") or settings.TRANSCRIPT_LLM_MODEL)
    existing = existing_check(turn, model)
    if existing is not None:
        return {"turn_check": existing.pk, "skipped": "already_checked"}
    recording = turn.recording
    if recording.audio_deleted_at is not None:
        return _store(turn, model, "", "", reason="audio_deleted",
                      requested_by_id=payload.get("requested_by")).pk and {
            "status": "audio_deleted"}
    clip = _clip(turn, recording)
    if clip is None:
        return _store(turn, model, "", "", reason="clip_unreadable",
                      requested_by_id=payload.get("requested_by")).pk and {
            "status": "clip_unreadable"}
    from .pipeline import speech_provider

    usage = Usage(audio_price_per_minute=float(
        getattr(settings, "TRANSCRIPT_AUDIO_PRICE_PER_MINUTE", 0.0)))
    client = LLMClient(timeout_s=float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS),
                       max_concurrency=int(settings.TRANSCRIPT_LLM_MAX_CONCURRENCY),
                       usage=usage)
    start, end = clip_window(turn, recording)
    seconds = max(0.0, (end - start) / 1000)
    # No prompt and no keywords: the point is what the model hears on its own (Req 24.5).
    request = SpeechRequest(audio=clip, filename=f"{turn.object_id}.wav", model=model,
                            prompt="", keywords=(),
                            languages=tuple(getattr(settings,
                                                     "TRANSCRIPT_LANGUAGE_HINTS", ())
                                            or ()),
                            clip_seconds=seconds)
    try:
        response = client.call(lambda timeout: speech_provider().transcribe(request,
                                                                            timeout),
                               kind="speech", model=model,
                               meeting=turn.final_transcript.meeting.object_id,
                               unit_id=turn.object_id, audio_seconds=seconds)
    except (ProviderError, AuthFailed) as exc:
        check = _store(turn, model, "", "", reason=f"provider:{type(exc).__name__}",
                       requested_by_id=payload.get("requested_by"))
        return {"turn_check": check.pk, "status": "failed"}
    text = clean_text(response.text or "")
    check = _store(turn, model, text, language_of(response.languages),
                   requested_by_id=payload.get("requested_by"))
    return {"turn_check": check.pk, "similarity": check.similarity,
            "differs": check.differs}


def _clip(turn: SpeakerTurn, recording: Recording) -> bytes | None:
    """The turn's audio, after the recording's integrity check (Req 24.3, 4.6)."""
    if recording.integrity == Recording.Integrity.FAILED:
        return None
    try:
        path = resolve_recording_path(recording.file_path)
    except ValueError:
        return None
    if not path.is_file():
        return None
    start, end = clip_window(turn, recording)
    try:
        return audio.clip(path, start, end, recording.hashed_bytes or None)
    except (audio.UnreadableAudio, OSError) as exc:
        logger.warning("Turn %s: the clip could not be cut (%s)", turn.object_id, exc)
        return None


def _store(turn: SpeakerTurn, model: str, text: str, language: str, reason: str = "",
           requested_by_id=None) -> TurnCheck:
    score = similarity(stored_text(turn), text) if text else 0.0
    with transaction.atomic():
        check, _created = TurnCheck.objects.get_or_create(
            speaker_turn=turn, model=model,
            defaults={"text": text, "language": language, "similarity": score,
                      "differs": bool(text) and score < SIMILARITY_THRESHOLD,
                      "reason": reason, "requested_by_id": requested_by_id})
    return check


jobs.register(Job.Kind.CHECK_TURN, handle_check_turn)
