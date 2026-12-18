"""Transcript_API: occurrences, final transcripts, processing, exports (design §8; Req 18, 22).

Every endpoint here needs a DRF token **or** a staff Dashboard session; session writes also
need a CSRF token (DRF's `SessionAuthentication` enforces that). The authentication classes
are set per view, so the older unauthenticated caption endpoints keep exactly the behaviour
they have today (Req 18.1, 18.8).

Line times are integer milliseconds on the Meeting_Clock, and every response that carries
lines also carries `clock_origin` in UTC, so a reader can place them on the wall clock
(Req 18.7).
"""

from __future__ import annotations

import logging
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status as http_status
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.decorators import (api_view, authentication_classes,
                                       permission_classes)
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response

from bots.models import (
    FinalTranscript,
    Job,
    Meeting,
    Recording,
    TranscriptLine,
    Translation,
    TranslationLine,
    UnitResult,
    Utterance,
)
from bots.recordings import meeting_storage_key
from bots.transcription import exports as exports_mod
from bots.transcription import translate as translate_mod
from bots.transcription.jobs import JobQueue

logger = logging.getLogger(__name__)

PAGE_SIZE = 50


class TranscriptPagination(PageNumberPagination):
    page_size = PAGE_SIZE
    page_size_query_param = "page_size"
    max_page_size = 200


class TokenOrStaffSession(BasePermission):
    """A DRF token is enough; a browser session must belong to a staff user (Req 18.1)."""

    message = "A DRF token or a staff session is required."

    def has_permission(self, request, view) -> bool:
        user = request.user
        if not (user and user.is_authenticated):
            return False
        if isinstance(request.successful_authenticator, SessionAuthentication):
            return bool(user.is_staff)
        return True


API_AUTH = [TokenAuthentication, SessionAuthentication]
API_PERMISSIONS = [IsAuthenticated, TokenOrStaffSession]


def transcript_endpoint(methods: list[str]):
    """One decorator for every endpoint in this module."""
    def decorate(view):
        return api_view(methods)(authentication_classes(API_AUTH)(
            permission_classes(API_PERMISSIONS)(view)))
    return decorate


# ---- helpers ---------------------------------------------------------------------------
def display_zone() -> ZoneInfo:
    return ZoneInfo(getattr(settings, "DISPLAY_TIME_ZONE", "UTC") or "UTC")


def iso(value) -> str | None:
    return value.isoformat() if value else None


def meeting_or_404(object_id: str) -> Meeting | None:
    return Meeting.objects.filter(object_id=object_id).select_related(
        "current_transcript").first()


def line_payload(line: TranscriptLine, text: str | None = None) -> dict:
    return {"seq": line.seq, "start_ms": line.start_ms, "end_ms": line.end_ms,
            "speaker": line.speaker_name, "participant": line.participant_id,
            "is_bot": line.is_bot, "text": text if text is not None else line.text,
            "language": line.language, "attribution": line.attribution,
            "turn": line.speaker_turn.object_id if line.speaker_turn_id else None,
            "overlapping": line.overlapping, "suspect": line.suspect}


def version_payload(version: FinalTranscript) -> dict:
    return {"object_id": version.object_id, "version": version.version,
            "status": version.status, "reason": version.reason,
            "provider": version.provider, "model": version.model,
            "languages": version.languages, "speaker_source": version.speaker_source,
            "speaker_timeline_available": version.speaker_timeline_available,
            "script_normalized": version.script_normalized,
            "timing_legacy": version.timing_legacy,
            "failed_ranges": version.failed_ranges, "stats": version.stats,
            "audio_seconds_sent": version.audio_seconds_sent,
            "cost_estimate": str(version.cost_estimate),
            "clock_origin": iso(version.clock_origin),
            "created_at": iso(version.created_at),
            "completed_at": iso(version.completed_at),
            "recording_ids": version.recording_ids}


def translated_texts(version: FinalTranscript, language: str) -> dict[int, str] | None:
    """The completed Translation's text per line id, or None when there is none."""
    translation = Translation.objects.filter(final_transcript=version, language=language,
                                             status=Translation.Status.COMPLETED).first()
    if translation is None:
        return None
    return dict(TranslationLine.objects.filter(translation=translation)
                .values_list("line_id", "text"))


def transcript_jobs(meeting: Meeting):
    return Job.objects.filter(meeting=meeting).order_by("-created_at", "-pk")


def final_expected(meeting: Meeting) -> bool:
    """True while a transcript job for this occurrence is queued or running (Req 18.4)."""
    return Job.objects.filter(meeting=meeting, kind=Job.Kind.TRANSCRIBE_MEETING,
                              status__in=Job.ACTIVE_STATUSES).exists()


def recording_in_progress(meeting: Meeting) -> bool:
    from bots.management.commands.reprocess_transcript import recording_in_progress as check

    return check(meeting)


def occurrence_status(meeting: Meeting) -> str:
    """One word for the Dashboard and the occurrences list (Req 18.2)."""
    if meeting.state == Meeting.State.ACTIVE:
        return "running"
    version = meeting.current_transcript
    if version is not None:
        return version.status
    if final_expected(meeting):
        return "processing"
    latest = FinalTranscript.objects.filter(meeting=meeting).order_by("-version").first()
    if latest is not None:
        return latest.status
    return "no_transcript"


def occurrence_payload(meeting: Meeting) -> dict:
    duration_ms = None
    if meeting.started_at and meeting.ended_at:
        duration_ms = int((meeting.ended_at - meeting.started_at).total_seconds() * 1000)
    return {
        "object_id": meeting.object_id, "meeting_url": meeting.meeting_url,
        "meeting_key": meeting.meeting_key, "title": meeting.title,
        "occurrence_date": (meeting.occurrence_date.isoformat()
                            if meeting.occurrence_date else None),
        "occurrence_index": meeting.occurrence_index, "state": meeting.state,
        "started_at": iso(meeting.started_at), "ended_at": iso(meeting.ended_at),
        "duration_ms": duration_ms, "status": occurrence_status(meeting),
        "urls": {
            "final_transcript": f"/api/meetings/{meeting.object_id}/final-transcript/",
            "best_transcript": f"/api/meetings/{meeting.object_id}/best-transcript/",
            "captions": f"/api/meetings/{meeting.object_id}/transcript/",
            "processing": f"/api/meetings/{meeting.object_id}/processing/",
            "export": f"/api/meetings/{meeting.object_id}/export/",
        },
    }


def _parse_date(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None


# ---- endpoints -------------------------------------------------------------------------
@transcript_endpoint(["GET"])
def occurrences(request):
    """Req 18.2: every occurrence of a Meet link, newest first, filterable and paginated."""
    queryset = Meeting.objects.select_related("current_transcript").order_by(
        "-occurrence_date", "-occurrence_index", "-created_at")
    url = request.query_params.get("meeting_url")
    if url:
        queryset = queryset.filter(meeting_key=meeting_storage_key(url))
    key = request.query_params.get("meeting_key")
    if key:
        queryset = queryset.filter(meeting_key=key)
    for name, lookup in (("date", "occurrence_date"), ("from", "occurrence_date__gte"),
                         ("to", "occurrence_date__lte")):
        raw = request.query_params.get(name)
        if not raw:
            continue
        parsed = _parse_date(raw)
        if parsed is None:
            return Response({"detail": f"{name} must be a date (YYYY-MM-DD)."},
                            status=http_status.HTTP_400_BAD_REQUEST)
        queryset = queryset.filter(**{lookup: parsed.date()})
    paginator = TranscriptPagination()
    page = paginator.paginate_queryset(queryset, request)
    return paginator.get_paginated_response([occurrence_payload(m) for m in page])


@transcript_endpoint(["GET"])
def final_transcript(request, object_id: str):
    """Req 18.3: the current version (or `version=`), optionally in a translation."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    wanted = request.query_params.get("version")
    if wanted:
        version = FinalTranscript.objects.filter(meeting=meeting, version=wanted).first()
    else:
        version = meeting.current_transcript
    if version is None:
        latest = FinalTranscript.objects.filter(meeting=meeting).order_by(
            "-version").first()
        return Response({"detail": "No final transcript for this occurrence.",
                         "status": latest.status if latest else None,
                         "reason": latest.reason if latest else None,
                         "final_expected": final_expected(meeting)},
                        status=http_status.HTTP_404_NOT_FOUND)
    language = request.query_params.get("lang") or ""
    texts = None
    if language:
        texts = translated_texts(version, language)
        if texts is None:
            return Response({"detail": f"No completed translation for {language!r}.",
                             "status": version.status},
                            status=http_status.HTTP_404_NOT_FOUND)
    lines = TranscriptLine.objects.filter(final_transcript=version).select_related(
        "speaker_turn").order_by("seq")
    payload = version_payload(version)
    payload.update({
        "meeting": meeting.object_id, "language": language,
        "available_translations": list(
            Translation.objects.filter(final_transcript=version,
                                       status=Translation.Status.COMPLETED)
            .values_list("language", flat=True)),
        "lines": [line_payload(line, texts.get(line.pk) if texts else None)
                  for line in lines],
    })
    return Response(payload)


@transcript_endpoint(["GET"])
def best_transcript(request, object_id: str):
    """Req 18.4: the final transcript when there is one, else the captions."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    version = meeting.current_transcript
    language = request.query_params.get("lang") or ""
    if version is not None:
        texts = translated_texts(version, language) if language else None
        if language and texts is None:
            return Response({"detail": f"No completed translation for {language!r}."},
                            status=http_status.HTTP_404_NOT_FOUND)
        lines = TranscriptLine.objects.filter(final_transcript=version).select_related(
            "speaker_turn").order_by("seq")
        return Response({
            "meeting": meeting.object_id, "source": "final",
            "status": version.status, "reason": version.reason,
            "final_expected": False, "version": version.version,
            "language": language, "clock_origin": iso(version.clock_origin),
            "lines": [{"start_ms": line.start_ms, "end_ms": line.end_ms,
                       "speaker": line.speaker_name,
                       "text": texts.get(line.pk) if texts else line.text,
                       "language": line.language} for line in lines]})
    latest = FinalTranscript.objects.filter(meeting=meeting).order_by("-version").first()
    utterances = Utterance.objects.filter(meeting=meeting).select_related(
        "participant").order_by("timestamp_ms", "pk")
    return Response({
        "meeting": meeting.object_id, "source": "captions",
        "status": latest.status if latest else None,
        "reason": latest.reason if latest else None,
        "final_expected": final_expected(meeting), "version": None,
        "language": "", "clock_origin": None,
        "lines": [{"start_ms": row.timestamp_ms,
                   "end_ms": row.timestamp_ms + row.duration_ms,
                   "speaker": str(row.participant), "text": row.text, "language": ""}
                  for row in utterances]})


@transcript_endpoint(["GET"])
def processing(request, object_id: str):
    """Req 18.5, 21.7: the occurrence's jobs, their progress and the unit counts."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    recordings = list(meeting.recordings.values_list("pk", flat=True))
    counts = dict(UnitResult.objects.filter(recording_id__in=recordings)
                  .values_list("status").annotate(total=Count("pk")))
    versions = FinalTranscript.objects.filter(meeting=meeting).order_by("-version")
    return Response({
        "meeting": meeting.object_id,
        "final_expected": final_expected(meeting),
        "recording_in_progress": recording_in_progress(meeting),
        "current_version": (meeting.current_transcript.version
                            if meeting.current_transcript_id else None),
        "unit_counts": counts,
        "versions": [{"version": v.version, "status": v.status, "reason": v.reason,
                      "created_at": iso(v.created_at), "completed_at": iso(v.completed_at)}
                     for v in versions],
        "jobs": [{"id": job.pk, "kind": job.kind, "status": job.status,
                  "ref": job.ref, "attempts": job.attempts,
                  "max_attempts": job.max_attempts, "progress": job.progress,
                  "result": job.result, "last_error": job.last_error,
                  "created_at": iso(job.created_at), "started_at": iso(job.started_at),
                  "finished_at": iso(job.finished_at), "run_after": iso(job.run_after)}
                 for job in transcript_jobs(meeting)[:50]],
    })


@transcript_endpoint(["POST"])
def reprocess(request, object_id: str):
    """Req 14.1, 14.2, 14.5: queue one job, or report the active one with 409."""
    from bots.management.commands.reprocess_transcript import active_job

    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    if recording_in_progress(meeting):
        return Response({"detail": "The occurrence is still being recorded.",
                         "reason": "recording_in_progress"},
                        status=http_status.HTTP_409_CONFLICT)
    existing = active_job(meeting)
    if existing is not None:
        return Response({"detail": "A transcript job is already queued or running.",
                         "job": existing.pk, "status": existing.status},
                        status=http_status.HTTP_409_CONFLICT)
    reuse = bool(request.data.get("reuse_unit_results"))
    job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=meeting,
                             payload={"reuse_unit_results": reuse,
                                      "requested_by": request.user.get_username()})
    return Response({"job": job.pk, "status": job.status,
                     "reuse_unit_results": reuse},
                    status=http_status.HTTP_202_ACCEPTED)


@transcript_endpoint(["POST"])
def translations(request, object_id: str):
    """Req 15.2-15.4, 16.7: queue a translation, return an existing one, or refuse."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    language = str(request.data.get("language") or "").strip().lower()
    if not translate_mod.allowed_language(language):
        return Response({"detail": f"Language {language!r} is not allowed.",
                         "allowed": list(settings.TRANSCRIPT_ALLOWED_LANGUAGES)},
                        status=http_status.HTTP_400_BAD_REQUEST)
    version = meeting.current_transcript
    if request.data.get("version"):
        version = FinalTranscript.objects.filter(
            meeting=meeting, version=request.data["version"]).first()
    if version is None:
        return Response({"detail": "No final transcript to translate yet."},
                        status=http_status.HTTP_404_NOT_FOUND)
    existing = translate_mod.existing_completed(version, language)
    if existing is not None:
        return Response({"translation": existing.pk, "language": language,
                         "status": existing.status, "created": False})
    if not translate_mod.text_model():
        return Response({"detail": "Translations need a text model.",
                         "setting": "TRANSCRIPT_TEXT_MODEL"},
                        status=http_status.HTTP_503_SERVICE_UNAVAILABLE)
    job = translate_mod.enqueue(version, language)
    return Response({"job": job.pk, "language": language, "status": job.status,
                     "version": version.version},
                    status=http_status.HTTP_202_ACCEPTED)


@transcript_endpoint(["GET"])
def export(request, object_id: str):
    """Req 22: download one version (or the captions) as TXT, MD, SRT or JSON."""
    meeting = meeting_or_404(object_id)
    if meeting is None:
        return Response({"detail": "No such meeting."},
                        status=http_status.HTTP_404_NOT_FOUND)
    fmt = (request.query_params.get("format") or exports_mod.TXT).lower()
    if fmt not in exports_mod.FORMATS:
        return Response({"detail": f"format must be one of "
                                   f"{', '.join(exports_mod.FORMATS)}."},
                        status=http_status.HTTP_400_BAD_REQUEST)
    language = request.query_params.get("lang") or ""
    wanted = request.query_params.get("version")
    version = (FinalTranscript.objects.filter(meeting=meeting, version=wanted).first()
               if wanted else meeting.current_transcript)
    texts = None
    if version is not None and language:
        texts = translated_texts(version, language)
        if texts is None:
            return Response({"detail": f"No completed translation for {language!r}."},
                            status=http_status.HTTP_404_NOT_FOUND)
    header, lines = export_payload(meeting, version, language, texts)
    body = exports_mod.render(header, lines, fmt)
    response = HttpResponse(body, content_type=exports_mod.CONTENT_TYPES[fmt])
    response["Content-Disposition"] = \
        f'attachment; filename="{exports_mod.file_name(header, fmt)}"'
    return response


def export_payload(meeting: Meeting, version: FinalTranscript | None, language: str,
                   texts: dict[int, str] | None):
    """The header and lines for one export (the final version, else the captions)."""
    participants = list(meeting.participants.order_by("pk").values_list("full_name",
                                                                        flat=True))
    duration_ms = 0
    if meeting.started_at and meeting.ended_at:
        duration_ms = int((meeting.ended_at - meeting.started_at).total_seconds() * 1000)
    started_display = ""
    if meeting.started_at:
        started_display = timezone.localtime(meeting.started_at,
                                             display_zone()).strftime("%Y-%m-%d %H:%M")
    if version is not None:
        lines = [exports_mod.ExportLine(
            seq=line.seq, start_ms=line.start_ms, end_ms=line.end_ms,
            speaker=line.speaker_name,
            text=(texts.get(line.pk) if texts else line.text),
            language=line.language, participant=line.participant_id,
            is_bot=line.is_bot, attribution=line.attribution,
            turn=line.speaker_turn.object_id if line.speaker_turn_id else None,
            overlapping=line.overlapping, suspect=line.suspect)
            for line in TranscriptLine.objects.filter(final_transcript=version)
            .select_related("speaker_turn").order_by("seq")]
        header = exports_mod.ExportHeader(
            title=meeting.title, meeting_key=meeting.meeting_key,
            meeting=meeting.object_id,
            occurrence_date=(meeting.occurrence_date.isoformat()
                             if meeting.occurrence_date else ""),
            occurrence_index=meeting.occurrence_index or 1,
            started_at_display=started_display, duration_ms=duration_ms,
            participants=tuple(name for name in participants if name),
            status=version.status, version=version.version, source="final",
            language=language, clock_origin=iso(version.clock_origin) or "",
            time_zone=str(getattr(settings, "DISPLAY_TIME_ZONE", "UTC")))
        return header, lines
    rows = Utterance.objects.filter(meeting=meeting).select_related(
        "participant").order_by("timestamp_ms", "pk")
    lines = [exports_mod.ExportLine(seq=index, start_ms=row.timestamp_ms,
                                     end_ms=row.timestamp_ms + row.duration_ms,
                                     speaker=str(row.participant), text=row.text,
                                     attribution="captions")
             for index, row in enumerate(rows, start=1)]
    header = exports_mod.ExportHeader(
        title=meeting.title, meeting_key=meeting.meeting_key, meeting=meeting.object_id,
        occurrence_date=(meeting.occurrence_date.isoformat()
                         if meeting.occurrence_date else ""),
        occurrence_index=meeting.occurrence_index or 1,
        started_at_display=started_display, duration_ms=duration_ms,
        participants=tuple(name for name in participants if name),
        status="captions", version=None, source="captions", language="",
        time_zone=str(getattr(settings, "DISPLAY_TIME_ZONE", "UTC")))
    return header, lines
