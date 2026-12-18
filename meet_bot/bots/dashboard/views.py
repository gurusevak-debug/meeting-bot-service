"""Dashboard views (design §9; Req 19-22).

Server-rendered Django templates, no CDN and no build step (Req 19.11). Every page needs a
logged-in **staff** user; anonymous visitors are redirected to the Dashboard's own login
page, and every POST needs a CSRF token (Req 19.1).

The pages call the same services the API uses (`join_meeting`, the Job_Queue, the exports
module), so there is one implementation of each behaviour.
"""

from __future__ import annotations

import logging
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views.decorators.http import require_POST

from bots.livekit_bridge.config import voice_config_problems
from bots.management.commands.reprocess_transcript import active_job, recording_in_progress
from bots.models import Bot, FinalTranscript, Job, Meeting, Participant, Translation
from bots.services.join import JoinRequest, SpeakingBotConflict, join_meeting
from bots.signing import make_access_token
from bots.transcription import translate as translate_mod
from bots.transcription.jobs import JobQueue

from . import queries
from .forms import JoinForm

logger = logging.getLogger(__name__)


def staff_required(view):
    """Logged in **and** staff; anonymous users go to the login page (Req 19.1)."""
    wrapped = user_passes_test(lambda user: user.is_active and user.is_staff,
                               login_url="dashboard:login")(view)
    return login_required(wrapped, login_url="dashboard:login")


def _meeting(object_id: str) -> Meeting:
    meeting = (Meeting.objects.select_related("current_transcript")
               .filter(object_id=object_id).first())
    if meeting is None:
        raise Http404("No such occurrence")
    return meeting


# ---- pages -----------------------------------------------------------------------------
@staff_required
def home(request):
    window = queries.range_for(request.GET.get("range", queries.DEFAULT_RANGE))
    return render(request, "dashboard/home.html", {
        "window": window, "ranges": queries.RANGES,
        "counts": queries.counts_for(window),
        "rows": queries.occurrence_rows(window),
        "running": queries.running_rows(),
    })


@staff_required
def series(request, meeting_key: str):
    start = _date(request.GET.get("from"))
    end = _date(request.GET.get("to"))
    rows = queries.series_rows(meeting_key, start, end)
    return render(request, "dashboard/series.html", {
        "meeting_key": meeting_key, "rows": rows,
        "from": request.GET.get("from", ""), "to": request.GET.get("to", ""),
        "title": rows[0]["title"] if rows else meeting_key,
    })


@staff_required
def meeting_page(request, object_id: str):
    meeting = _meeting(object_id)
    version = _version_for(request, meeting)
    language = request.GET.get("lang", "") or ""
    previous, following = queries.neighbours(meeting)
    lines = queries.transcript_lines(version, language) if version else []
    translations = (list(Translation.objects.filter(
        final_transcript=version, status=Translation.Status.COMPLETED)
        .values_list("language", flat=True)) if version else [])
    newest = (FinalTranscript.objects.filter(meeting=meeting)
              .order_by("-version").first())
    return render(request, "dashboard/meeting.html", {
        "meeting": meeting,
        "status": queries.overall_status(meeting),
        "status_label": queries.status_label(queries.overall_status(meeting)),
        "state": queries.meeting_state(meeting),
        "version": version, "newest_version": newest,
        "newer_available": bool(version and newest and newest.version > version.version
                                and newest.status in (FinalTranscript.Status.COMPLETED,
                                                      FinalTranscript.Status.PARTIAL)),
        "versions": list(FinalTranscript.objects.filter(meeting=meeting)
                         .order_by("-version")),
        "language": language, "translations": translations,
        "lines": lines,
        "captions": queries.caption_lines(meeting),
        "jobs": queries.jobs_for(meeting),
        "progress": queries.progress_for(meeting),
        "recordings": queries.usable_recordings(meeting),
        "live_bots": queries.live_bots(meeting),
        "session_links": session_links(queries.live_bots(meeting)),
        "bots": list(meeting.bots.order_by("pk")),
        "participants": list(meeting.participants.order_by("full_name", "uuid")),
        "roster": _roster(meeting) if request.GET.get("tab") == "people" else [],
        "previous": previous, "following": following,
        "allowed_languages": list(getattr(__import__("django.conf").conf.settings,
                                          "TRANSCRIPT_ALLOWED_LANGUAGES", ())),
        "duration_ms": queries.duration_ms(meeting),
        "tab": request.GET.get("tab", "transcript"),
    })


@staff_required
def join_page(request):
    form = JoinForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        return _do_join(request, form)
    return render(request, "dashboard/join.html", {"form": form})


def _do_join(request, form: JoinForm):
    """Req 20.2: the same service as the API, with its errors as form messages."""
    data = form.cleaned_data
    if data.get("can_speak"):
        # Same order as the join API: check the voice settings BEFORE any row is created,
        # so a speaking bot is never started knowing it cannot speak (Req 20.2).
        problems = voice_config_problems()
        if problems:
            messages.error(request, "Voice is not configured, so the bot would not be able "
                                    "to speak: "
                                    + "; ".join(str(problem) for problem in problems))
            return render(request, "dashboard/join.html", {"form": form})
    try:
        result = join_meeting(JoinRequest(
            meeting_url=data["meeting_url"], name=data.get("name") or "Meet Bot",
            max_seconds=int(data["max_minutes"]) * 60,
            can_speak=bool(data.get("can_speak")), title=data.get("title") or "",
            translate_to=form.codes("translate_to"),
            language_hints=form.codes("language_hints")))
    except SpeakingBotConflict as exc:
        messages.error(request, f"That meeting already has a speaking bot "
                                f"({exc.existing_object_id}).")
        return render(request, "dashboard/join.html", {"form": form})
    except ValidationError as exc:
        for field, errors in (exc.message_dict or {}).items():
            form.add_error(field if field in form.fields else None, errors)
        return render(request, "dashboard/join.html", {"form": form})
    from bots.views import spawn_bot_process

    spawn_bot_process(result.bot, int(data["max_minutes"]) * 60)
    role = ("the transcriber" if result.bot.role == Bot.Role.TRANSCRIBER
            else "an idle listener")
    messages.success(request, f"Bot {result.bot.object_id} is joining as {role}.")
    for warning in result.warnings:
        messages.warning(request, warning)
    return redirect("dashboard:meeting", object_id=result.meeting.object_id)


@staff_required
def person_page(request, object_id: str, participant_pk: int):
    """One person's turns, their lines and any turn checks (Req 24.2)."""
    from bots import evidence as evidence_mod

    meeting = _meeting(object_id)
    participant = Participant.objects.filter(pk=participant_pk,
                                             meeting=meeting).first()
    if participant is None:
        raise Http404("No such participant")
    return render(request, "dashboard/person.html", {
        "meeting": meeting, "participant": participant,
        "version": meeting.current_transcript,
        "turns": evidence_mod.turns_for(meeting, participant),
        "roster_row": next((row for row in evidence_mod.roster(meeting)
                            if row["participant"] == participant.pk), None),
        "lines": [row for row in queries.transcript_lines(meeting.current_transcript)
                  if row["line"].participant_id == participant.pk]
        if meeting.current_transcript_id else [],
    })


@staff_required
@require_POST
def check_turn_action(request, object_id: str):
    """Queue one turn check from the person page (Req 24.5-24.7)."""
    from bots.models import SpeakerTurn
    from bots.transcription import turn_check as turn_check_mod

    meeting = _meeting(object_id)
    turn = SpeakerTurn.objects.filter(
        object_id=request.POST.get("turn", ""),
        final_transcript__meeting=meeting).select_related("final_transcript").first()
    if turn is None:
        messages.error(request, "That turn does not belong to this occurrence.")
    elif turn_check_mod.existing_check(turn, turn.final_transcript.model) is not None:
        messages.info(request, "That turn has already been checked.")
    elif turn_check_mod.rate_limited(meeting):
        messages.error(request, f"Turn checks are limited to "
                                f"{turn_check_mod.max_per_hour()} per hour.")
    else:
        job = turn_check_mod.enqueue(turn, turn.final_transcript.model, user=request.user)
        messages.success(request, f"Turn check job {job.pk} queued.")
    participant_pk = request.POST.get("participant")
    if participant_pk:
        return redirect("dashboard:person", object_id=object_id,
                        participant_pk=participant_pk)
    return redirect("dashboard:meeting", object_id=object_id)


@staff_required
@require_POST
def evidence_hold_action(request, object_id: str):
    """Turn the audio hold on or off, with an audit row (Req 26.3)."""
    from bots.models import MeetingAuditLog

    meeting = _meeting(object_id)
    hold = request.POST.get("evidence_hold") == "1"
    Meeting.objects.filter(pk=meeting.pk).update(evidence_hold=hold)
    MeetingAuditLog.objects.create(
        meeting=meeting, user=request.user, action="evidence_hold",
        detail={"evidence_hold": hold, "was": meeting.evidence_hold})
    messages.success(request, f"Evidence hold is now {'on' if hold else 'off'}.")
    return redirect(f"{reverse('dashboard:meeting', args=[object_id])}?tab=people")


# ---- actions ---------------------------------------------------------------------------
@staff_required
@require_POST
def reprocess_action(request, object_id: str):
    meeting = _meeting(object_id)
    if recording_in_progress(meeting):
        messages.error(request, "The occurrence is still being recorded.")
    elif active_job(meeting) is not None:
        messages.info(request, "A transcript job is already queued or running.")
    else:
        job = JobQueue().enqueue(
            Job.Kind.TRANSCRIBE_MEETING, meeting=meeting,
            payload={"reuse_unit_results": bool(request.POST.get("reuse_unit_results")),
                     "requested_by": request.user.get_username()})
        messages.success(request, f"Transcript job {job.pk} queued.")
    return redirect("dashboard:meeting", object_id=object_id)


@staff_required
@require_POST
def translate_action(request, object_id: str):
    meeting = _meeting(object_id)
    language = (request.POST.get("language") or "").strip().lower()
    version = meeting.current_transcript
    if version is None:
        messages.error(request, "There is no final transcript to translate yet.")
    elif not translate_mod.allowed_language(language):
        messages.error(request, f"Language {language!r} is not allowed.")
    elif translate_mod.existing_completed(version, language) is not None:
        messages.info(request, f"A {language} translation already exists.")
    elif not translate_mod.text_model():
        messages.error(request, "Translations need TRANSCRIPT_TEXT_MODEL.")
    else:
        job = translate_mod.enqueue(version, language)
        messages.success(request, f"Translation job {job.pk} queued for {language}.")
    return redirect(f"{reverse('dashboard:meeting', args=[object_id])}?lang={language}")


# ---- polling partials ------------------------------------------------------------------
@staff_required
def partial_counts(request):
    window = queries.range_for(request.GET.get("range", queries.DEFAULT_RANGE))
    return render(request, "dashboard/partials/counts.html",
                  {"counts": queries.counts_for(window), "window": window})


@staff_required
def partial_running(request):
    return render(request, "dashboard/partials/running.html",
                  {"running": queries.running_rows()})


@staff_required
def partial_meeting_state(request, object_id: str):
    meeting = _meeting(object_id)
    newest = (FinalTranscript.objects.filter(meeting=meeting)
              .order_by("-version").first())
    return render(request, "dashboard/partials/meeting_state.html", {
        "meeting": meeting, "state": queries.meeting_state(meeting),
        "status_label": queries.status_label(queries.overall_status(meeting)),
        "newest_version": newest})


@staff_required
def partial_progress(request, object_id: str):
    meeting = _meeting(object_id)
    return render(request, "dashboard/partials/progress.html",
                  {"meeting": meeting, "progress": queries.progress_for(meeting),
                   "state": queries.meeting_state(meeting)})


@staff_required
def partial_captions(request, object_id: str):
    meeting = _meeting(object_id)
    return render(request, "dashboard/partials/captions.html",
                  {"meeting": meeting, "captions": queries.caption_lines(meeting),
                   "state": queries.meeting_state(meeting)})


@staff_required
def partial_transcript(request, object_id: str):
    meeting = _meeting(object_id)
    version = _version_for(request, meeting)
    language = request.GET.get("lang", "") or ""
    return render(request, "dashboard/partials/transcript.html", {
        "meeting": meeting, "version": version, "language": language,
        "lines": queries.transcript_lines(version, language) if version else [],
        "recordings": queries.usable_recordings(meeting)})


# ---- helpers ---------------------------------------------------------------------------
def session_links(bots) -> list[dict]:
    """Signed live-view links for each live bot, so the screen can be watched from here.

    The links the join API returns expire after an hour; a Dashboard page that is open for
    an afternoon needs a fresh one per render, which is what this does. Each token is tied
    to one bot (bots/signing.py), so the link grants nothing else.
    """
    links = []
    for bot in bots:
        token = make_access_token(bot.object_id)
        base = f"/api/bots/{bot.object_id}"
        links.append({
            "bot": bot,
            "session_url": f"{base}/session/?token={token}",
            "live_url": f"{base}/live/?token={token}",
            "talk_url": f"{base}/talk/?token={token}",
        })
    return links


def _roster(meeting: Meeting) -> list[dict]:
    from bots import evidence as evidence_mod

    return evidence_mod.roster(meeting)


def _version_for(request, meeting: Meeting) -> FinalTranscript | None:
    wanted = request.GET.get("version")
    if wanted:
        return FinalTranscript.objects.filter(meeting=meeting, version=wanted).first()
    return meeting.current_transcript


def _date(value: str | None):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None
