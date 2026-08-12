import logging
import time

from django.db import transaction, close_old_connections
from django.utils import timezone

from bots.google_meet.google_meet_adapter import GoogleMeetAdapter
from bots.models import Bot, Meeting

from .caption_tracker import CaptionTracker
from .closed_caption_manager import ClosedCaptionManager
from .transcript_store import TranscriptStore

import os
from bots.live.screen_streamer import ScreenStreamer, find_free_ports
from bots.live.audio_inject import AudioInjector

from bots.bot_controller.ai_responder import AIResponder, register_self_participant

from django.conf import settings

logger = logging.getLogger(__name__)


@transaction.atomic
def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot", can_speak: bool = False, system_prompt: str = "") -> Bot:
    """
    Find (or start) the active meeting for this URL and create a bot with the right role.

    The FIRST bot for an active meeting becomes the TRANSCRIBER. Every later bot becomes a
    LISTENER. This is what makes 'many bots share one transcript' work.
    """
    meeting, _created = Meeting.objects.get_or_create(
        meeting_url=meeting_url, state=Meeting.State.ACTIVE
    )
    role = Bot.Role.LISTENER if meeting.has_active_transcriber() else Bot.Role.TRANSCRIBER
    # Stamp an initial heartbeat so this freshly-created bot counts as "alive" right away.
    bot = Bot.objects.create(
        meeting=meeting, name=name, role=role, can_speak=can_speak,
        system_prompt=system_prompt, last_heartbeat=timezone.now(),
    )
    logger.info("Created %s bot %s for meeting %s", role, bot.object_id, meeting.object_id)
    return bot


class BotController:
    """
    Runs ONE bot from start to finish:
      set JOINING -> start browser -> join -> set JOINED ->
      (transcriber: turn on captions + loop reading them | listener: just wait) ->
      finally: save last caption, leave browser, set ENDED.

    `adapter_factory` lets tests inject a FAKE adapter so we can test this whole flow
    without opening a real browser.
    """

    def __init__(self, bot_id: int, adapter_factory=None,
                 max_seconds: int = 3600, poll_seconds: float = 1.0,
                 enable_media: bool = True) -> None:
        self.bot = Bot.objects.select_related("meeting").get(id=bot_id)
        self.meeting = self.bot.meeting
        self.max_seconds = max_seconds
        self.poll_seconds = poll_seconds
        self._adapter_factory = adapter_factory or self._default_adapter
        self.store = TranscriptStore(self.meeting)
        self.manager = ClosedCaptionManager(self.store.save_utterance)
        self.tracker = CaptionTracker()
        self._streamer : ScreenStreamer | None = None
        self._audio : AudioInjector | None = None
        self.enable_media = enable_media
        self._ai_responder = None

    def _default_adapter(self):
        return GoogleMeetAdapter(self.meeting.meeting_url, self.bot.name)

    def _set_state(self, state: str) -> None:
        close_old_connections()  # drop any stale/dead connection so Django reopens a fresh one
        self.bot.state = state
        self.bot.save(update_fields=["state", "updated_at"])
        logger.info("Bot %s -> %s", self.bot.object_id, state)

    def run(self) -> None:
        adapter = self._adapter_factory()
        try:
            self._set_state(Bot.State.JOINING)
            self._heartbeat()
            self._start_virtual_mic()            # NEW: create the fake mic BEFORE Chrome
            adapter.start()
            adapter.join()
            self._set_state(Bot.State.JOINED)
            self._debug_screenshot(adapter, "joined")  # NEW: save a picture of the bot's screen

            self._start_screen_stream(adapter)   # begin live screen view
            self._start_audio_server()           # NEW: start browser-mic -> meeting server
            
            # --- P16: start the AI voice loop (its own thread; every bot competes, claim_turn
            # picks the single responder each turn). Register self so we ignore our own speech.
            # Only when media is enabled AND we actually have an audio path to speak through —
            # otherwise the bot can't talk anyway, and we must not spin a DB-polling thread
            # (e.g. in unit tests with enable_media=False, which would lock the test SQLite DB).
            if self.bot.can_speak and self.enable_media and self._audio is not None:
                register_self_participant(self.meeting, self.bot.name)
                self._ai_responder = AIResponder(
                    meeting=self.meeting, bot_identity=self.bot.object_id,
                    bot_display_name=self.bot.name, audio_injector=self._audio,
                    poll_seconds=self.poll_seconds, system_prompt=self.bot.system_prompt,
                )
                self._ai_responder.start()

            if self.bot.role == Bot.Role.TRANSCRIBER:
                self._transcribe(adapter)
            else:
                self._listen(adapter)
        except Exception:
            logger.exception("Bot %s failed", self.bot.object_id)
            self._debug_screenshot(adapter, "failed")  # NEW: capture the screen on error
            self._set_state(Bot.State.FAILED)
            raise
        finally:
            if getattr(self, "_ai_responder", None) is not None:
                self._ai_responder.stop()
            self._stop_audio_server()
            self._stop_screen_stream()           # stop live screen view
            self._save_final_captions()
            adapter.leave()
            self._finish()

    def _heartbeat(self) -> None:
        """Stamp 'I'm still alive' so a killed bot can be told apart from a live one."""
        self.bot.last_heartbeat = timezone.now()
        self.bot.save(update_fields=["last_heartbeat", "updated_at"])

    def _debug_screenshot(self, adapter, label: str) -> None:
        """Best-effort: save a PNG of the bot's screen to /tmp for debugging join issues."""
        try:
            driver = getattr(adapter, "driver", None)
            if driver is not None:
                path = f"/tmp/meetbot_{self.bot.object_id}_{label}.png"
                driver.save_screenshot(path)
                logger.info("Saved screenshot: %s", path)
        except Exception as exc:
            logger.warning("Screenshot failed: %s", exc)

    def _wait_until_in_meeting(self, adapter, deadline) -> bool:
        """
        Wait until the bot is actually INSIDE the meeting.

        After asking to join, the host usually has to ADMIT the bot, so there is a gap where
        the bot sits in the lobby and is_in_meeting() is False. Without this wait, the idle
        loop below would see False on its very first check and quit in seconds — that is the
        bug that made the 2nd bot disappear before you could admit it. Here we poll patiently
        (updating the heartbeat) until we're admitted or we run out of time.
        """
        while time.time() < deadline:
            self._heartbeat()
            if adapter.is_in_meeting():
                return True
            time.sleep(self.poll_seconds)
        return False

    def _transcribe(self, adapter) -> None:
        deadline = time.time() + self.max_seconds
        if not self._wait_until_in_meeting(adapter, deadline):
            logger.warning("Bot %s was never admitted to the meeting", self.bot.object_id)
            return
        self._debug_screenshot(adapter, "in_meeting")  # shows the real meeting, once admitted
        adapter.ensure_unmuted()
        captions_on = adapter.enable_captions()
        if not captions_on and settings.STT_PROVIDER:
            self._run_stt_loop(adapter, deadline)      # new method, below
            return
        try:
            while adapter.is_in_meeting() and time.time() < deadline:
                self._heartbeat()
                for event in self.tracker.observe(adapter.read_captions()):
                    self.manager.upsert_caption(event)
                self.manager.process()
                time.sleep(self.poll_seconds)
        except KeyboardInterrupt:
            logger.info("Transcriber stopped by user")
    
    def _run_stt_loop(self, adapter, deadline) -> None:
        import time, subprocess
        from django.conf import settings
        from bots.stt import get_stt_provider
        from bots.stt.save import save_stt_segments
        provider_name = settings.STT_PROVIDER
        provider = get_stt_provider()
        monitor = f"meeting_audio_{self.bot.name}.monitor"
        secs = settings.STT_CHUNK_SECONDS
        while adapter.is_in_meeting() and time.time() < deadline:
            self._heartbeat()
            chunk_start_ms = int(time.time() * 1000)
            # Record `secs` seconds of the meeting audio as a WAV (adjust flags for your PA setup):
            wav = subprocess.run(
                ["parec", f"--device={monitor}", "--format=s16le", "--rate=16000",
                 "--channels=1", "--file-format=wav", f"--latency-msec=100"],
                capture_output=True, timeout=secs + 5,
            ).stdout   # NOTE: parec streams; in practice use `timeout {secs} parec ... > chunk.wav`
            try:
                segments = provider.transcribe(wav)
                save_stt_segments(self.meeting, segments,
                                  provider=provider_name, chunk_start_ms=chunk_start_ms)
            except Exception:
                logger.exception("STT chunk failed; skipping")

    def _listen(self, adapter) -> None:
        deadline = time.time() + self.max_seconds
        if not self._wait_until_in_meeting(adapter, deadline):
            logger.warning("Bot %s was never admitted to the meeting", self.bot.object_id)
            return
        self._debug_screenshot(adapter, "in_meeting")
        adapter.ensure_unmuted()
        try:
            while adapter.is_in_meeting() and time.time() < deadline:
                self._heartbeat()
                time.sleep(self.poll_seconds)
        except KeyboardInterrupt:
            logger.info("Listener stopped by user")
    
    def _start_screen_stream(self, adapter) -> None:
        """
        Start the live screen view. Best-effort: if anything fails, we log it and keep going,
        because recording the transcript is more important than the live view.
        """
        try:
            display_number = adapter.get_display_number()
            if display_number is None:
                logger.info("No virtual display; skipping live view")
                return
            # Give each bot its own free ports so many bots can run at once without clashing.
            vnc_port, ws_port = find_free_ports(2)
            self._streamer = ScreenStreamer(display_number, vnc_port, ws_port)
            self._streamer.start()
            # Save the viewer URL on the bot so the API can show it (see step 7.6).
            self.bot.settings = {
                **self.bot.settings,
                "live": {
                    "viewer_url": self._streamer.viewer_url,
                    "vnc_port": vnc_port,
                    "ws_port": ws_port,
                },
            }
            self.bot.save(update_fields=["settings", "updated_at"])
            logger.info("Live view ready: %s", self._streamer.viewer_url)
        except Exception as exc:
            logger.warning("Could not start live view: %s", exc)
            self._streamer = None
    
    def _stop_screen_stream(self) -> None:
        if self._streamer:
            self._streamer.stop()
            self._streamer = None
    
    def _start_virtual_mic(self) -> None:
        """Create the fake microphone and point Chrome at it (before Chrome launches)."""
        if not self.enable_media:
            return
        try:
            ws_port = find_free_ports(1)[0]
            self._audio = AudioInjector(sink_name=f"vmic_{self.bot.object_id}", ws_port=ws_port)
            self._audio.create_mic()
            # Tell Chrome (which we launch next) to use our virtual mic as its microphone.
            # Must be the non-".monitor" remapped source (self._audio.mic_source) --
            # Chrome on Linux refuses to enumerate/open PulseAudio sources literally named
            # "*.monitor" (see the docstring in audio_inject.py for the confirmed reason).
            os.environ["PULSE_SOURCE"] = self._audio.mic_source
            logger.info("Virtual mic ready: %s", self._audio.mic_source)
        except Exception as exc:
            logger.warning("Could not create virtual mic: %s", exc)
            self._audio = None
    
    def _start_audio_server(self) -> None:
        """Start the websocket that receives your browser mic audio."""
        if not self._audio:
            return
        try:
            self._audio.start_server()
            self.bot.settings = {
                **self.bot.settings,
                "talk": {
                    "ws_port": self._audio.ws_port,
                    "talk_url": f"/api/bots/{self.bot.object_id}/talk/",
                },
            }
            self.bot.save(update_fields=["settings", "updated_at"])
            logger.info("Talk page: /api/bots/%s/talk/", self.bot.object_id)
        except Exception as exc:
            logger.warning("Could not start audio server: %s", exc)
    
    def _stop_audio_server(self) -> None:
        if self._audio:
            self._audio.stop()
            self._audio = None


    def _save_final_captions(self) -> None:
        # Finish whatever caption is still live, then save everything still pending.
        for event in self.tracker.flush():
            self.manager.upsert_caption(event)
        self.manager.flush()

    def _finish(self) -> None:
        if self.bot.state != Bot.State.FAILED:
            self._set_state(Bot.State.ENDED)
        # If no bots are still active in this meeting, mark the meeting ended.
        still_active = self.meeting.bots.exclude(
            state__in=[Bot.State.ENDED, Bot.State.FAILED]
        ).exists()
        if not still_active and self.meeting.state != Meeting.State.ENDED:
            self.meeting.state = Meeting.State.ENDED
            self.meeting.ended_at = timezone.now()
            self.meeting.save(update_fields=["state", "ended_at", "updated_at"])
            logger.info("Meeting %s ended", self.meeting.object_id)