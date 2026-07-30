# ai_responder.py
import logging
import threading

from bots.bot_controller.turn_taking import turn_boundary_reached, claim_turn
from bots.ai import get_response_provider
from bots.ai.context import build_context
from bots.tts import get_tts_provider
from bots.tts.playback import play_wav_into_meeting

from bots.models import Participant


logger = logging.getLogger(__name__)

def register_self_participant(meeting, bot_display_name: str) -> None:
    """Ensure the bot's OWN Participant exists and is flagged is_bot=True, once, at join.

    This is what makes turn_boundary_reached ignore the bot's own captioned speech from the
    very first reply (prevents the bot answering itself). Relies on Google Meet attributing the
    bot's captions to `bot_display_name`; if Meet renames it, adjust here.
    """
    Participant.objects.update_or_create(
        meeting=meeting, uuid=bot_display_name,
        defaults={"full_name": bot_display_name, "is_bot": True},
    )
class AIResponder:
    """Runs the per-turn AI voice sequence for ONE bot, on its own thread."""

    def __init__(self, meeting, bot_identity, bot_display_name, audio_injector,
                 poll_seconds: float = 2.0) -> None:
        self.meeting = meeting
        self.bot_identity = bot_identity
        self.bot_display_name = bot_display_name
        self.audio_injector = audio_injector
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> None:
        if not turn_boundary_reached(self.meeting):
            return
        if not claim_turn(self.meeting, self.bot_identity):
            return
        try:
            context = build_context(self.meeting)
            reply = get_response_provider().generate_reply(context)
            if not (reply or "").strip():
                return
            wav = get_tts_provider().synthesize(reply)
            play_wav_into_meeting(self.audio_injector, wav)
        except Exception:
            # Turn already claimed; just stay silent this turn. Do NOT retry, do NOT crash.
            logger.exception("AI turn failed for %s; staying silent this turn", self.bot_identity)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:                # defensive: the thread must never die
                logger.exception("AI responder cycle crashed for %s", self.bot_identity)
            self._stop.wait(self.poll_seconds)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
