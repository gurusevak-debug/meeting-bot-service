from django.db.models import QuerySet
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .models import Bot, Meeting, Utterance
from .serializers import BotSerializer, MeetingSerializer, TranscriptLineSerializer, JoinRequestSerializer

from django.http import HttpResponse

import subprocess
import sys
from pathlib import Path
from django.conf import settings

from rest_framework.permissions import IsAuthenticated

from .signing import make_access_token, verify_access_token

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

        # 2) Create the bot row (role election). Lazy import keeps Selenium out of the
        #    read-only API's startup path.
        from bots.bot_controller.bot_controller import elect_and_create_bot
        bot = elect_and_create_bot(
            data["meeting_url"], data["name"],
            can_speak=data["can_speak"], system_prompt=data["system_prompt"],
        )

        # 3) Start the bot in its own background process.
        spawn_bot_process(bot, data["max_seconds"])

        # 4) Return the bot + helpful URLs (live/talk fill in once the bot is running).
        body = BotSerializer(bot).data
        access_token = make_access_token(bot.object_id)
        body.update({
            "status_url": f"/api/bots/{bot.object_id}/",
            "transcript_url": f"/api/meetings/{bot.meeting.object_id}/transcript/",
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