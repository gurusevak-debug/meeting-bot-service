"""Per-person proof: roster, turns, clips, checks and the evidence download (Req 24).

Pure-ish helpers plus the Transcript_API views for the People tab. Clip ranges come only
from the stored Speaker_Turn, never from a query parameter (Req 24.4), and the integrity of
the Recording is checked before any audio is served (Req 24.3).
"""

from __future__ import annotations

import logging

from django.http import Http404, StreamingHttpResponse
from django.utils import timezone
from rest_framework import status as http_status
from rest_framework.response import Response

from bots.models import (
    FinalTranscript,
    Meeting,
    Participant,
    ParticipantPresence,
    Recording,
    SpeakerEvent,
    SpeakerTurn,
    TranscriptLine,
    TurnCheck,
)
from bots.recordings import resolve_recording_path
from bots.transcript_views import iso, meeting_or_404, transcript_endpoint
from bots.transcription import audio as audio_mod
from bots.transcription import turn_check as turn_check_mod

logger = logging.getLogger(__name__)

CLIP_BLOCK_BYTES = 64 * 1024


# ---- roster ----------------------------------------------------------------------------
def presence_rows(meeting: Meeting) -> dict[int, list[ParticipantPresence]]:
    rows: dict[int, list[ParticipantPresence]] = {}
    for presence in (ParticipantPresence.objects.filter(meeting=meeting)
                     .order_by("joined_at", "pk")):
        rows.setdefault(presence.participant_id, []).append(presence)
    return rows


def presence_ms(presences: list[ParticipantPresence], now=None) -> int:
    now = now or timezone.now()
    total = 0
    for presence in presences:
        end = presence.left_at or now
        total += max(0, int((end - presence.joined_at).total_seconds() * 1000))
    return total


def roster(meeting: Meeting) -> list[dict]:
    """Req 24.1: everyone seen, with presence and talk-time figures."""
    version = meeting.current_transcript
    turns: dict[int, list[SpeakerTurn]] = {}
    if version is not None:
        for turn in SpeakerTurn.objects.filter(final_transcript=version).order_by(
                "start_ms", "pk"):
            turns.setdefault(turn.participant_id, []).append(turn)
    presences = presence_rows(meeting)
    talk_total = sum(turn.end_ms - turn.start_ms
                     for rows in turns.values() for turn in rows) or 0
    out = []
    for participant in meeting.participants.order_by("full_name", "uuid"):
        own_turns = turns.get(participant.pk, [])
        talk_ms = sum(turn.end_ms - turn.start_ms for turn in own_turns)
        own_presences = presences.get(participant.pk, [])
        out.append({
            "participant": participant.pk,
            "name": participant.full_name or participant.uuid,
            "is_bot": participant.is_bot,
            "presence_intervals": [
                {"joined_at": iso(row.joined_at), "left_at": iso(row.left_at),
                 "joined_before_bot": row.joined_before_bot,
                 "left_at_estimated": row.left_at_estimated, "source": row.source}
                for row in own_presences],
            "presence_ms": presence_ms(own_presences),
            "talk_ms": talk_ms,
            "turns": len(own_turns),
            "talk_share": round(talk_ms / talk_total, 4) if talk_total else 0.0,
            "first_spoke_ms": own_turns[0].start_ms if own_turns else None,
            "last_spoke_ms": own_turns[-1].end_ms if own_turns else None,
            "never_spoke": not own_turns,
        })
    return out


def turn_payload(turn: SpeakerTurn, lines: list[TranscriptLine],
                 checks: list[TurnCheck]) -> dict:
    return {
        "turn": turn.object_id, "start_ms": turn.start_ms, "end_ms": turn.end_ms,
        "duration_ms": turn.end_ms - turn.start_ms, "sources": turn.sources,
        "confidence": turn.confidence, "start_kind": turn.start_kind,
        "end_kind": turn.end_kind, "overlapping": turn.overlapping,
        "ambiguous_name": turn.ambiguous_name, "is_bot": turn.is_bot,
        "recording": turn.recording.object_id,
        "audio_available": turn.recording.audio_deleted_at is None,
        "clip_url": f"/api/turns/{turn.object_id}/clip/",
        "lines": [{"seq": line.seq, "text": line.text, "language": line.language,
                   "suspect": line.suspect} for line in lines],
        "checks": [{"model": check.model, "text": check.text,
                    "language": check.language, "similarity": check.similarity,
                    "differs": check.differs, "reason": check.reason,
                    "created_at": iso(check.created_at)} for check in checks],
    }


def turns_for(meeting: Meeting, participant: Participant) -> list[dict]:
    version = meeting.current_transcript
    if version is None:
        return []
    turns = (SpeakerTurn.objects.filter(final_transcript=version,
                                        participant=participant)
             .select_related("recording").order_by("start_ms", "pk"))
    lines = {}
    for line in TranscriptLine.objects.filter(final_transcript=version,
                                              participant=participant).order_by("seq"):
        lines.setdefault(line.speaker_turn_id, []).append(line)
    checks = {}
    for check in TurnCheck.objects.filter(speaker_turn__final_transcript=version):
        checks.setdefault(check.speaker_turn_id, []).append(check)
    return [turn_payload(turn, lines.get(turn.pk, []), checks.get(turn.pk, []))
            for turn in turns]


# ---- endpoints -------------------------------------------------------------------------
@transcript_endpoint(["GET"])
def people(request, object_id: str):
    """Req 24.1, 24.9: the roster with presence and talk stats."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    return Response({"meeting": meeting.object_id,
                     "version": (meeting.current_transcript.version
                                 if meeting.current_transcript_id else None),
                     "people": roster(meeting)})


@transcript_endpoint(["GET"])
def person_turns(request, object_id: str, participant_pk: int):
    """Req 24.2, 24.9: one person's turns, their lines and any checks."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    participant = Participant.objects.filter(pk=participant_pk, meeting=meeting).first()
    if participant is None:
        return Response({"detail": "No such participant in this occurrence."},
                        status=http_status.HTTP_404_NOT_FOUND)
    return Response({"meeting": meeting.object_id, "participant": participant.pk,
                     "name": participant.full_name or participant.uuid,
                     "turns": turns_for(meeting, participant)})


def _turn_or_none(turn_object_id: str) -> SpeakerTurn | None:
    return (SpeakerTurn.objects.select_related("recording", "final_transcript",
                                               "final_transcript__meeting")
            .filter(object_id=turn_object_id).first())


@transcript_endpoint(["GET"])
def turn_clip(request, turn_object_id: str):
    """Req 24.3, 24.4: exactly that turn's audio (+250 ms), or 410 once it is deleted."""
    turn = _turn_or_none(turn_object_id)
    if turn is None:
        return Response({"detail": "No such turn."},
                        status=http_status.HTTP_404_NOT_FOUND)
    recording = turn.recording
    if recording.audio_deleted_at is not None:
        return Response({"detail": "The audio of this recording has been deleted.",
                         "deleted_at": iso(recording.audio_deleted_at)},
                        status=http_status.HTTP_410_GONE)
    if recording.integrity == Recording.Integrity.FAILED:
        return Response({"detail": "The recording failed its integrity check."},
                        status=http_status.HTTP_409_CONFLICT)
    try:
        path = resolve_recording_path(recording.file_path)
    except ValueError:
        raise Http404("Recording file not found.")
    if not path.is_file():
        return Response({"detail": "The recording file is missing."},
                        status=http_status.HTTP_410_GONE)
    start, end = turn_check_mod.clip_window(turn, recording)
    try:
        blob = audio_mod.clip(path, start, end, recording.hashed_bytes or None)
    except (audio_mod.UnreadableAudio, OSError):
        return Response({"detail": "The clip could not be read."},
                        status=http_status.HTTP_409_CONFLICT)
    response = StreamingHttpResponse(
        (blob[index:index + CLIP_BLOCK_BYTES]
         for index in range(0, len(blob), CLIP_BLOCK_BYTES)),
        content_type="audio/wav")
    response["Content-Length"] = str(len(blob))
    response["Content-Disposition"] = f'inline; filename="{turn.object_id}.wav"'
    return response


@transcript_endpoint(["POST"])
def check_turn(request, turn_object_id: str):
    """Req 24.5-24.7: queue a check, return an existing one, or 429 past the hourly cap."""
    turn = _turn_or_none(turn_object_id)
    if turn is None:
        return Response({"detail": "No such turn."},
                        status=http_status.HTTP_404_NOT_FOUND)
    model = str(request.data.get("model") or "")
    model = model or str(turn.final_transcript.model or "")
    existing = turn_check_mod.existing_check(turn, model)
    if existing is not None:
        return Response({"turn_check": existing.pk, "model": existing.model,
                         "text": existing.text, "similarity": existing.similarity,
                         "differs": existing.differs, "created": False})
    meeting = turn.final_transcript.meeting
    if turn_check_mod.rate_limited(meeting):
        return Response({"detail": "Too many turn checks for this occurrence this hour.",
                         "limit": turn_check_mod.max_per_hour()},
                        status=http_status.HTTP_429_TOO_MANY_REQUESTS)
    job = turn_check_mod.enqueue(turn, model, user=request.user)
    return Response({"job": job.pk, "turn": turn.object_id, "model": model},
                    status=http_status.HTTP_202_ACCEPTED)


@transcript_endpoint(["GET"])
def evidence(request, object_id: str):
    """Req 24.9: everything that proves who was there and who said what."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    version = meeting.current_transcript
    events = (SpeakerEvent.objects.filter(meeting=meeting).order_by("at_ms", "pk")
              .values("kind", "at_ms", "name_seen", "block_key", "participant_id"))
    turns = []
    checks = []
    if version is not None:
        for turn in (SpeakerTurn.objects.filter(final_transcript=version)
                     .select_related("recording").order_by("start_ms", "pk")):
            turns.append({"turn": turn.object_id, "participant": turn.participant_id,
                          "label": turn.label, "start_ms": turn.start_ms,
                          "end_ms": turn.end_ms, "sources": turn.sources,
                          "confidence": turn.confidence,
                          "recording": turn.recording.object_id,
                          "event_ids": turn.event_ids})
        checks = list(TurnCheck.objects.filter(speaker_turn__final_transcript=version)
                      .values("speaker_turn__object_id", "model", "text", "similarity",
                              "differs", "created_at"))
    recordings = list(Recording.objects.filter(meeting=meeting)
                      .values("object_id", "file_path", "sha256", "hashed_bytes",
                              "integrity", "usable", "started_at", "duration_ms", "host",
                              "timing_version", "includes_bot_audio", "audio_deleted_at"))
    return Response({
        "meeting": meeting.object_id, "meeting_key": meeting.meeting_key,
        "title": meeting.title,
        "occurrence_date": (meeting.occurrence_date.isoformat()
                            if meeting.occurrence_date else None),
        "occurrence_index": meeting.occurrence_index,
        "started_at": iso(meeting.started_at), "ended_at": iso(meeting.ended_at),
        "flags": meeting.flags, "evidence_hold": meeting.evidence_hold,
        "final_transcript": ({"object_id": version.object_id, "version": version.version,
                              "status": version.status, "reason": version.reason,
                              "model": version.model,
                              "prompt_version": version.prompt_version,
                              "clock_origin": iso(version.clock_origin)}
                             if version is not None else None),
        "roster": roster(meeting),
        "speaker_events": list(events),
        "speaker_turns": turns,
        "turn_checks": checks,
        "recordings": recordings,
    })
