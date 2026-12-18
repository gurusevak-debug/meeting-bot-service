from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .models import Bot, Meeting, Recording, Utterance
from .recordings import meeting_storage_key, resolve_recording_path
from .serializers import (BotSerializer, JoinRequestSerializer, MeetingSerializer,
                          RecordingSerializer, TranscriptLineSerializer)

from django.http import FileResponse, Http404, HttpResponse

import logging
import subprocess
import sys
from pathlib import Path
from django.conf import settings

from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated

from .ranges import range_response
from .transcript_views import TokenOrStaffSession

from .livekit_bridge.config import voice_config_problems
from .services.join import JoinRequest, SpeakingBotConflict, join_meeting, join_response_urls
from .signing import make_access_token, verify_access_token

logger = logging.getLogger(__name__)

TALK_PAGE_HTML = """
<!doctype html>
<html><head><title>Talk to the meeting</title></head>
<body style="font-family: sans-serif; padding: 2rem;">
  <h2>Talk into the meeting</h2>
  <button id="start">Start talking</button>
  <pre id="log"></pre>
  <script>
    const WS_URL = "ws://" + location.hostname + ":__WS_PORT__";
    const log = (m) => { document.getElementById('log').textContent += m + "\\n"; };
    document.getElementById('start').onclick = async () => {
      const ws = new WebSocket(WS_URL);
      ws.binaryType = "arraybuffer";
      ws.onopen = async () => {
        log("connected; asking for microphone...");
        const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
        // Force 16 kHz mono so it matches what the server (pacat) expects.
        const ctx = new AudioContext({ sampleRate: 16000 });
        const source = ctx.createMediaStreamSource(stream);
        const proc = ctx.createScriptProcessor(4096, 1, 1);
        source.connect(proc); proc.connect(ctx.destination);
        proc.onaudioprocess = (e) => {
          const floats = e.inputBuffer.getChannelData(0);      // Float32 [-1, 1]
          const pcm = new Int16Array(floats.length);           // convert to 16-bit PCM
          for (let i = 0; i < floats.length; i++) {
            const s = Math.max(-1, Math.min(1, floats[i]));
            pcm[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
          }
          if (ws.readyState === 1) ws.send(pcm.buffer);
        };
        log("talking! speak now.");
      };
      ws.onerror = () => log("websocket error");
      ws.onclose = () => log("disconnected");
    };
  </script>
</body></html>
"""


def get_meeting_transcript(meeting: Meeting) -> QuerySet[Utterance]:
    """
    Build the ordered transcript for a meeting.

    Single source of truth for "what is this meeting's transcript" — both the
    meeting-transcript and bot-transcript endpoints call this so they can never
    drift apart. See REQUIREMENT.md §3: the Meeting owns the transcript, not the Bot.
    """
    return meeting.utterances.select_related("participant").order_by("timestamp_ms")


def utterance_to_transcript_line(utterance: Utterance) -> dict:
    """Map a stored Utterance row to the public transcript-line shape."""
    participant = utterance.participant
    return {
        "speaker": participant.full_name or participant.uuid,
        "text": utterance.text,
        "timestamp_ms": utterance.timestamp_ms,
        "duration_ms": utterance.duration_ms,
        "is_final": utterance.is_final,
    }

def spawn_bot_process(bot, max_seconds):
    """
    Run the bot in its OWN detached process so the HTTP request can return immediately.

    start_new_session=True detaches the child so it keeps running after the request ends
    (and isn't killed when you stop the web server). Output goes to a per-bot log file.
    """
    manage_py = Path(settings.BASE_DIR) / "manage.py"
    log_path = f"/tmp/meetbot_{bot.object_id}.log"
    log_file = open(log_path, "ab")
    subprocess.Popen(
        [sys.executable, str(manage_py), "run_bot",
         "--bot-id", str(bot.id), "--max-seconds", str(max_seconds)],
        stdout=log_file, stderr=log_file,
        start_new_session=True,
    )
    log_file.close()  # the child keeps its own copy of the file; we don't need ours
    return log_path


class MeetingViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only API for meetings. Write operations are out of scope for this prototype."""

    queryset = Meeting.objects.all()
    serializer_class = MeetingSerializer

    # Look up meetings by object_id (e.g. "mtg_A1b2...") instead of the internal pk.
    lookup_field = "object_id"
    lookup_value_regex = r"[^/]+"  # object_id isn't numeric, so allow any non-slash chars

    @action(detail=True, methods=["get"], url_path="transcript")
    def transcript(self, request, object_id=None):
        meeting = self.get_object()
        utterances = get_meeting_transcript(meeting)
        lines = [utterance_to_transcript_line(u) for u in utterances]
        serializer = TranscriptLineSerializer(lines, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="recordings",
            permission_classes=[IsAuthenticated])
    def recordings(self, request, object_id=None):
        """This meeting session's audio recordings (DRF token required: audio is sensitive)."""
        meeting = self.get_object()
        recordings = meeting.recordings.select_related("meeting", "bot")
        return Response(RecordingSerializer(recordings, many=True).data)


class RecordingViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Meeting audio recordings (P22). Every endpoint needs a DRF token: unlike transcripts,
    raw meeting audio is never served anonymously.

    Filters: `?meeting_url=<url>` (every session of that Meet code, any URL variant) and
    `?meeting=<meeting object_id>`.
    """

    serializer_class = RecordingSerializer
    # A staff Dashboard session may play the audio too (design §8); API clients still need
    # a token, and anonymous requests get nothing.
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated, TokenOrStaffSession]
    lookup_field = "object_id"
    lookup_value_regex = r"[^/]+"

    def get_queryset(self) -> QuerySet[Recording]:
        queryset = Recording.objects.select_related("meeting", "bot")
        meeting_url = self.request.query_params.get("meeting_url", "").strip()
        if meeting_url:
            queryset = queryset.filter(meeting_key=meeting_storage_key(meeting_url))
        meeting_object_id = self.request.query_params.get("meeting", "").strip()
        if meeting_object_id:
            queryset = queryset.filter(meeting__object_id=meeting_object_id)
        return queryset

    @action(detail=True, methods=["get"], url_path="audio")
    def audio(self, request, object_id=None):
        """Download the WAV. A recording still in progress is served up to its last chunk."""
        recording = self.get_object()
        try:
            path = resolve_recording_path(recording.file_path)
        except ValueError:
            logger.error("Recording %s has an invalid file_path", recording.object_id)
            raise Http404("Recording file not found.")
        if not path.is_file():
            raise Http404("Recording file not found.")
        # Byte ranges so <audio> can seek (Req 19.8); no Range header = the whole file.
        return range_response(path, request.headers.get("Range"),
                              content_type="audio/wav", filename=path.name)


class BotViewSet(viewsets.ReadOnlyModelViewSet):
    """Read-only API for bots. A bot's transcript resolves to its meeting's transcript."""

    queryset = Bot.objects.select_related("meeting").all()
    serializer_class = BotSerializer

    lookup_field = "object_id"
    lookup_value_regex = r"[^/]+"

    @action(detail=True, methods=["get"], url_path="transcript")
    def transcript(self, request, object_id=None):
        bot = self.get_object()
        utterances = get_meeting_transcript(bot.meeting)
        lines = [utterance_to_transcript_line(u) for u in utterances]
        serializer = TranscriptLineSerializer(lines, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=["get"], url_path="live")
    def live(self, request, object_id=None):
        bot = self.get_object()
        token = request.query_params.get("token", "")
        if not verify_access_token(token, bot.object_id):
            return Response({"detail": "Invalid or expired access token."}, status=403)

        live = (bot.settings or {}).get("live")
        if not live:
            # 404 = there is no live view right now (bot not running, or it already left).
            return Response({"detail": "No live view available."}, status=404)

        return Response(live)
    
    @action(detail=True, methods=["get"], url_path="talk")
    def talk(self, request, object_id=None):
        bot = self.get_object()
        token = request.query_params.get("token", "")
        if not verify_access_token(token, bot.object_id):
            return Response({"detail": "Invalid or expired access token."}, status=403)

        talk = (bot.settings or {}).get("talk")
        if not talk:
            return Response({"detail": "No talk session available."}, status=404)
        html = TALK_PAGE_HTML.replace("__WS_PORT__", str(talk["ws_port"]))
        return HttpResponse(html, content_type="text/html")
    
    @action(detail=False, methods=["post"], url_path="join", permission_classes=[IsAuthenticated])
    def join(self, request):
        # 1) Validate the incoming JSON.
        serializer = JoinRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # 2) A speaking bot needs working voice config; fail before any row exists (Req 4.5).
        if data["can_speak"]:
            problems = voice_config_problems()
            if problems:
                # One ERROR naming the settings; ConfigProblem never carries values (Req 4.10).
                logger.error("Refusing speaking bot for %s: voice is not configured: %s",
                             data["meeting_url"], "; ".join(str(p) for p in problems))
                response = Response({
                    "detail": "Voice is not configured.",
                    "problems": [{"setting": p.setting, "reason": p.reason} for p in problems],
                }, status=503)
                # We already logged the one ERROR above; stop django.request from adding a
                # second generic "Service Unavailable" ERROR for this 5xx (Req 4.10).
                response._has_been_logged = True
                return response

        # 3) Pick the occurrence, merge options, claim speaking, elect the role, create the
        #    bot row. The process starts only once that transaction commits, so a rolled-back
        #    join (400/409/500) never starts a bot.
        join_request = JoinRequest(
            meeting_url=data["meeting_url"], name=data["name"],
            max_seconds=data["max_seconds"], can_speak=data["can_speak"],
            title=data["title"], post_process=data["post_process"],
            translate_to=tuple(data["translate_to"]),
            language_hints=tuple(data["language_hints"]),
            callback_url=data["callback_url"],
        )
        try:
            with transaction.atomic():
                result = join_meeting(join_request)
                bot = result.bot
                transaction.on_commit(lambda: spawn_bot_process(bot, data["max_seconds"]))
        except SpeakingBotConflict as conflict:
            return Response({"detail": "Meeting already has a speaking bot.",
                             "speaking_bot": conflict.existing_object_id}, status=409)
        except DjangoValidationError as exc:
            return Response(exc.message_dict if hasattr(exc, "error_dict")
                            else {"detail": exc.messages}, status=400)
        except IntegrityError:
            # The key lock should make this impossible; never hide a duplicate (design §1).
            logger.exception("Join for %s hit an occurrence constraint", data["meeting_url"])
            raise

        # 4) Return the bot, its occurrence and helpful URLs (live/talk fill in once running).
        meeting = result.meeting
        body = BotSerializer(bot).data
        access_token = make_access_token(bot.object_id)
        body.update({
            "title": meeting.title,
            "occurrence_date": (meeting.occurrence_date.isoformat()
                                if meeting.occurrence_date else None),
            "occurrence_index": meeting.occurrence_index,
            "occurrence_outcome": result.outcome,
            "warnings": list(result.warnings),
            **join_response_urls(meeting),
        })
        body.update({
            "status_url": f"/api/bots/{bot.object_id}/",
            "transcript_url": f"/api/meetings/{bot.meeting.object_id}/transcript/",
            "recordings_url": f"/api/meetings/{bot.meeting.object_id}/recordings/",
            "live_url": f"/api/bots/{bot.object_id}/live/?token={access_token}",
            "talk_url": f"/api/bots/{bot.object_id}/talk/?token={access_token}",
            "live_ws_url": f"/ws/bots/{bot.object_id}/live/?token={access_token}",
            "talk_ws_url": f"/ws/bots/{bot.object_id}/talk/?token={access_token}",
            "session_url": f"/api/bots/{bot.object_id}/session/?token={access_token}"
        })
        
        return Response(body, status=201)
    
    @action(detail=True, methods=["get"], url_path="session")
    def session(self, request, object_id=None):
        from django.shortcuts import render

        bot = self.get_object()
        token = request.query_params.get("token", "")
        if not verify_access_token(token, bot.object_id):
            return Response({"detail": "Invalid or expired access token."}, status=403)

        return render(request, "bots/session.html", {
            "bot_object_id": bot.object_id,
            "live_ws_url": f"/ws/bots/{bot.object_id}/live/?token={token}",
            "talk_ws_url": f"/ws/bots/{bot.object_id}/talk/?token={token}",
        })