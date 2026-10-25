"""Runs one bot process end to end: join, transcribe or listen, optionally bridge voice.

Speaking bots (can_speak=True) bridge the meeting to the Cygnus LiveKit agent; every bot
saves (or not, for listeners) the caption transcript exactly the same way. Nothing in the
voice path may break caption saving.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from collections.abc import Callable

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.utils import timezone

from bots.google_meet.google_meet_adapter import GoogleMeetAdapter
from bots.live.audio_inject import AudioInjector
from bots.live.meeting_recorder import CHANNELS as RECORDING_CHANNELS
from bots.live.meeting_recorder import MeetingRecorder
from bots.live.screen_streamer import ScreenStreamer, find_free_ports
from bots.livekit_bridge.bridge import LiveKitBridge
from bots.livekit_bridge.config import BridgeConfig, capture_sink_name
from bots.livekit_bridge.pulse import NullSink
from bots.livekit_bridge.token_source import token_source_for
from bots.models import Bot, Meeting, Recording
from bots.recordings import (meeting_storage_key, recording_relative_path,
                             resolve_recording_path)

from .caption_tracker import CaptionTracker
from .closed_caption_manager import ClosedCaptionManager
from .transcript_store import TranscriptStore, flag_bot_participant
from .voice_status import VoiceStatusWriter, merge_bot_setting

logger = logging.getLogger(__name__)

# Voice_Status states after which nothing more is expected from the bridge (Req 6.14).
TERMINAL_VOICE_STATES = frozenset({"stopped", "gave_up", "unavailable"})


class SpeakingBotConflict(Exception):
    """A live speaking bot already holds the meeting's speaking claim (Req 3.2)."""

    def __init__(self, existing_object_id: str) -> None:
        self.existing_object_id = existing_object_id
        super().__init__(f"Meeting already has a live speaking bot: {existing_object_id}")


def _meeting_url_lock_key(meeting_url: str) -> int:
    """Stable signed 64-bit key for pg_advisory_xact_lock, derived from the URL."""
    return int.from_bytes(hashlib.sha256(meeting_url.encode()).digest()[:8], "big", signed=True)


def _lock_meeting_url(meeting_url: str) -> None:
    """Serialize bot creators for one meeting URL until the surrounding transaction ends.

    A row lock on Meeting isn't enough: the first creators for a new URL have no row to lock.
    - PostgreSQL: transaction-scoped advisory lock keyed on the URL.
    - SQLite: no-op; settings use transaction_mode=IMMEDIATE, so atomic() already holds the
      single writer lock before the existence checks run.
    - Anything else: refuse rather than run without race protection (Req 3.5).
    """
    vendor = connection.vendor
    if vendor == "sqlite":
        return
    if vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_meeting_url_lock_key(meeting_url)])
        return
    raise NotImplementedError(f"Meeting URL locking is not implemented for database '{vendor}'")


@transaction.atomic
def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot",
                         can_speak: bool = False) -> Bot:
    """
    Find (or start) the active meeting for this URL and create a bot with the right role.

    The FIRST live bot for an active meeting becomes the TRANSCRIBER; later ones become
    LISTENERs, regardless of can_speak (Req 3.7). A speaking request is refused with
    SpeakingBotConflict when a live speaking bot already exists (Req 3.1, 3.2, 3.6, 3.8).
    """
    _lock_meeting_url(meeting_url)
    meeting, _created = Meeting.objects.get_or_create(
        meeting_url=meeting_url, state=Meeting.State.ACTIVE
    )
    if can_speak:
        existing = meeting.live_speaking_bot()
        if existing is not None:
            raise SpeakingBotConflict(existing.object_id)
    role = Bot.Role.LISTENER if meeting.has_active_transcriber() else Bot.Role.TRANSCRIBER
    # Stamp an initial heartbeat so this freshly-created bot counts as "alive" right away.
    bot = Bot.objects.create(
        meeting=meeting, name=name, role=role, can_speak=can_speak,
        last_heartbeat=timezone.now(),
    )
    logger.info("Created %s bot %s for meeting %s", role, bot.object_id, meeting.object_id)
    return bot


class BotController:
    """
    Runs ONE bot from start to finish:
      JOINING -> vmic (+ meet_out_<id> for speaking bots and recording transcribers) ->
      browser -> join -> JOINED -> wait for admission -> (transcriber: start recording) ->
      (speaking: start the LiveKit bridge) ->
      (transcriber: captions loop | listener: heartbeat loop) ->
      cleanup (every step runs even if an earlier one fails) -> ENDED / FAILED.

    `adapter_factory` lets tests inject a FAKE adapter so the whole flow runs without a
    real browser.
    """

    def __init__(self, bot_id: int, adapter_factory: Callable[[], GoogleMeetAdapter] | None = None,
                 max_seconds: float = 3600, poll_seconds: float = 1.0,
                 enable_media: bool = True) -> None:
        self.bot = Bot.objects.select_related("meeting").get(id=bot_id)
        self.meeting = self.bot.meeting
        self.max_seconds = max_seconds
        self.poll_seconds = poll_seconds
        self._adapter_factory = adapter_factory or self._default_adapter
        self.store = TranscriptStore(self.meeting)
        self.manager = ClosedCaptionManager(self.store.save_utterance, label=self.bot.object_id)
        self.tracker = CaptionTracker()
        self.enable_media = enable_media
        self._streamer: ScreenStreamer | None = None
        self._audio: AudioInjector | None = None
        # Voice (speaking bots only). _livekit_config is set only once the capture sink
        # exists, i.e. "the bridge may start"; any problem leaves it None -> transcript-only.
        self._voice_status: VoiceStatusWriter | None = None
        self._livekit_config: BridgeConfig | None = None
        self._capture_sink: NullSink | None = None
        self._bridge: LiveKitBridge | None = None
        self._bridge_started = False
        # Meeting audio recording (transcribers only, P22).
        self._recorder: MeetingRecorder | None = None
        self._recording: Recording | None = None
        self._failed = False

    def _default_adapter(self) -> GoogleMeetAdapter:
        return GoogleMeetAdapter(self.meeting.meeting_url, self.bot.name)

    def _set_state(self, state: str) -> None:
        close_old_connections()  # drop any stale/dead connection so Django reopens a fresh one
        self.bot.state = state
        self.bot.save(update_fields=["state", "updated_at"])
        logger.info("Bot %s -> %s", self.bot.object_id, state)

    # ---- lifecycle ------------------------------------------------------------------
    def run(self) -> None:
        adapter = self._adapter_factory()
        try:
            self._set_state(Bot.State.JOINING)
            self._heartbeat()
            self._start_virtual_mic()        # vmic for every media bot (Talk_In needs it)
            self._prepare_capture(adapter)   # speakers/recorders: meet_out_<id>, BEFORE Chrome
            adapter.start()
            adapter.join()
            self._set_state(Bot.State.JOINED)
            self._debug_screenshot(adapter, "joined")
            self._start_screen_stream(adapter)
            self._start_audio_server()
            if self.bot.role == Bot.Role.TRANSCRIBER:
                self._transcribe(adapter)
            else:
                self._listen(adapter)
        except Exception:
            logger.exception("Bot %s failed", self.bot.object_id)
            self._debug_screenshot(adapter, "failed")
            # FAILED is written by _finish, AFTER the captions are flushed (Req 2.5).
            self._failed = True
            raise
        finally:
            self._cleanup(adapter)

    def _cleanup(self, adapter: GoogleMeetAdapter) -> None:
        """Every step runs even if an earlier one raises (Req 5.10, 5.12, 2.5)."""
        steps: tuple[Callable[[], None], ...] = (
            self._stop_livekit_bridge,      # <= 15 s, before the sinks it uses go away (Req 5.9)
            self._stop_recording,           # parec reads meet_out_<id>.monitor: stop it first
            self._remove_capture_sink,      # meet_out_<id>
            self._stop_audio_server,        # AudioInjector.stop() unloads vmic + remap source
            self._stop_screen_stream,
            self._save_final_captions,      # before the final state (Req 2.5)
            adapter.leave,
            self._close_voice_status,       # drain; ensure a terminal voice state (Req 6.14)
            self._finish,                   # ENDED, or FAILED if run() raised
        )
        for step in steps:
            try:
                step()
            except Exception:
                logger.exception("Bot %s: cleanup step %s failed", self.bot.object_id,
                                 getattr(step, "__name__", repr(step)))

    def _heartbeat(self) -> None:
        """Stamp 'I'm still alive' so a killed bot can be told apart from a live one."""
        self.bot.last_heartbeat = timezone.now()
        self.bot.save(update_fields=["last_heartbeat", "updated_at"])

    def _debug_screenshot(self, adapter: GoogleMeetAdapter, label: str) -> None:
        """Best-effort: save a PNG of the bot's screen to /tmp for debugging join issues."""
        try:
            driver = getattr(adapter, "driver", None)
            if driver is not None:
                path = f"/tmp/meetbot_{self.bot.object_id}_{label}.png"
                driver.save_screenshot(path)
                logger.info("Saved screenshot: %s", path)
        except Exception as exc:
            logger.warning("Screenshot failed: %s", exc)

    def _wait_until_in_meeting(self, adapter: GoogleMeetAdapter, deadline: float) -> bool:
        """
        Wait until the bot is actually INSIDE the meeting.

        After asking to join, the host usually has to ADMIT the bot, so there is a gap where
        the bot sits in the lobby and is_in_meeting() is False. Poll patiently (updating the
        heartbeat) until admitted or out of time. Nothing voice-related runs in the lobby,
        so a never-admitted bot makes zero LiveKit contact (Req 6.2, 6.3).
        """
        while time.time() < deadline:
            self._heartbeat()
            if adapter.is_in_meeting():
                return True
            time.sleep(self.poll_seconds)
        return False

    def _on_admitted(self, adapter: GoogleMeetAdapter) -> None:
        """Runs once, the first time is_in_meeting() is True (shared by both roles)."""
        self._debug_screenshot(adapter, "in_meeting")
        adapter.ensure_unmuted()
        self._start_recording()              # transcribers only; never raises
        if self.bot.can_speak:
            # Meet captions the agent's voice under the bot's name; flag it as a bot.
            flag_bot_participant(self.meeting, self.bot.name)   # Req 2.7, 2.8
            self._start_livekit_bridge()     # exactly once (Req 6.1); never raises

    def _transcribe(self, adapter: GoogleMeetAdapter) -> None:
        deadline = time.time() + self.max_seconds
        if not self._wait_until_in_meeting(adapter, deadline):
            logger.warning("Bot %s was never admitted to the meeting", self.bot.object_id)
            return
        self._on_admitted(adapter)
        if not adapter.enable_captions():
            # No STT fallback (Req 2.10): stay in the meeting, heartbeat only (Req 2.11).
            logger.error("Bot %s: captions could not be enabled; no transcript will be saved",
                         self.bot.object_id)
            self._idle_loop(adapter, deadline)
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

    def _listen(self, adapter: GoogleMeetAdapter) -> None:
        deadline = time.time() + self.max_seconds
        if not self._wait_until_in_meeting(adapter, deadline):
            logger.warning("Bot %s was never admitted to the meeting", self.bot.object_id)
            return
        self._on_admitted(adapter)
        self._idle_loop(adapter, deadline)

    def _idle_loop(self, adapter: GoogleMeetAdapter, deadline: float) -> None:
        """Stay in the meeting, refreshing the heartbeat, until we leave or time runs out."""
        try:
            while adapter.is_in_meeting() and time.time() < deadline:
                self._heartbeat()
                time.sleep(self.poll_seconds)
        except KeyboardInterrupt:
            logger.info("Bot %s stopped by user", self.bot.object_id)

    # ---- live view + Talk_In ----------------------------------------------------------
    def _start_screen_stream(self, adapter: GoogleMeetAdapter) -> None:
        """Start the live screen view. Best-effort: the transcript matters more."""
        try:
            display_number = adapter.get_display_number()
            if display_number is None:
                logger.info("No virtual display; skipping live view")
                return
            # Each bot gets its own free ports so many bots can run at once.
            vnc_port, ws_port = find_free_ports(2)
            self._streamer = ScreenStreamer(display_number, vnc_port, ws_port)
            self._streamer.start()
            live = {"viewer_url": self._streamer.viewer_url,
                    "vnc_port": vnc_port, "ws_port": ws_port}
            self.bot.settings = merge_bot_setting(self.bot.pk, "live", live)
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
        audio: AudioInjector | None = None
        try:
            ws_port = find_free_ports(1)[0]
            audio = AudioInjector(sink_name=f"vmic_{self.bot.object_id}", ws_port=ws_port)
            audio.create_mic()
            # Chrome must use the non-".monitor" remapped source (see audio_inject.py).
            os.environ["PULSE_SOURCE"] = audio.mic_source
            self._audio = audio
            logger.info("Virtual mic ready: %s", audio.mic_source)
        except Exception as exc:
            logger.warning("Could not create virtual mic: %s", exc)
            self._audio = None
            if audio is not None:
                self._discard_partial_mic(audio)

    def _discard_partial_mic(self, audio: AudioInjector) -> None:
        """Unload whatever create_mic() managed to load before failing (Req 5.10)."""
        try:
            audio.stop()
        except Exception:
            logger.exception("Bot %s: could not clean up the partial virtual mic",
                             self.bot.object_id)

    def _start_audio_server(self) -> None:
        """Start the websocket that receives your browser mic audio."""
        if not self._audio:
            return
        try:
            self._audio.start_server()
            talk = {"ws_port": self._audio.ws_port,
                    "talk_url": f"/api/bots/{self.bot.object_id}/talk/"}
            self.bot.settings = merge_bot_setting(self.bot.pk, "talk", talk)
            logger.info("Talk page: /api/bots/%s/talk/", self.bot.object_id)
        except Exception as exc:
            logger.warning("Could not start audio server: %s", exc)

    def _stop_audio_server(self) -> None:
        if self._audio:
            audio, self._audio = self._audio, None
            audio.stop()

    # ---- voice: speaking through the Cygnus LiveKit agent -----------------------------
    def _prepare_capture(self, adapter: GoogleMeetAdapter) -> None:
        """Create meet_out_<id> so Chrome plays the meeting into it. Must run before Chrome.

        The sink is shared by the LiveKit bridge (speaking bots) and the meeting recorder
        (transcribers). Never raises. Without a sink Chrome stays muted; a voice problem
        publishes voice=unavailable (naming the sink or settings, never values).
        """
        if not self.enable_media:
            return
        voice_config = self._voice_config() if self.bot.can_speak else None
        record = self._should_record()
        if voice_config is None and not record:
            return
        sink = NullSink(capture_sink_name(self.bot.object_id))
        try:
            sink.create()
        except Exception as exc:
            logger.warning("Bot %s: creating %s failed: %s", self.bot.object_id, sink.name,
                           type(exc).__name__)
            sink.remove()
            if voice_config is not None:
                self._voice_unavailable(f"capture sink {sink.name} could not be created")
            if record:
                logger.error("Bot %s: no meeting audio recording (capture sink %s could not "
                             "be created); captions are still saved", self.bot.object_id,
                             sink.name)
            return
        self._capture_sink = sink
        self._livekit_config = voice_config
        adapter.output_sink = sink.name

    def _voice_config(self) -> BridgeConfig | None:
        """Speaking bots: start Voice_Status and return a usable config, else None."""
        self._voice_status = VoiceStatusWriter(self.bot.pk, self.bot.object_id)
        self._voice_status.start()
        config = BridgeConfig.from_settings()
        problems = config.problems()
        if problems:   # env changed after the API/CLI check
            self._voice_unavailable("invalid voice settings: "
                                    + "; ".join(str(problem) for problem in problems))
            return None
        if self._audio is None:
            self._voice_unavailable(f"virtual mic vmic_{self.bot.object_id} could not be created")
            return None
        return config

    def _voice_unavailable(self, reason: str) -> None:
        logger.error("Bot %s: voice unavailable (%s); running transcript-only, captions are "
                     "still saved", self.bot.object_id, reason)
        if self._voice_status is not None:
            self._voice_status.publish("unavailable", reason)

    def _start_livekit_bridge(self) -> None:
        """Start the bridge once the bot is IN the meeting. Never raises (captions come first)."""
        if self._livekit_config is None or self._capture_sink is None or self._audio is None:
            return
        try:
            self._bridge = LiveKitBridge(
                self._livekit_config, bot_object_id=self.bot.object_id,
                capture_monitor=self._capture_sink.monitor,
                playback_sink=self._audio.sink_name,
                token_source=token_source_for(self._livekit_config, self.bot.object_id),
                on_state=self._voice_status.publish if self._voice_status else None,
            )
            self._bridge_started = True
            self._bridge.start()
            logger.info("Bot %s: LiveKit bridge started", self.bot.object_id)
        except Exception as exc:
            logger.exception("Bot %s: could not start the LiveKit bridge; continuing "
                             "transcript-only", self.bot.object_id)
            self._bridge = None
            self._bridge_started = False
            if self._voice_status is not None:
                self._voice_status.publish("stopped", f"start failed: {type(exc).__name__}")

    def _stop_livekit_bridge(self) -> None:
        if self._bridge is None:
            return
        bridge, self._bridge = self._bridge, None
        try:
            bridge.stop()
        except Exception:
            logger.exception("Bot %s: error stopping the LiveKit bridge", self.bot.object_id)

    def _remove_capture_sink(self) -> None:
        if self._capture_sink is not None:
            sink, self._capture_sink = self._capture_sink, None
            sink.remove()

    def _close_voice_status(self) -> None:
        """Make sure the last Voice_Status is terminal, then drain the writer (Req 6.14)."""
        writer = self._voice_status
        if writer is None:
            return
        if writer.last_state not in TERMINAL_VOICE_STATES:
            reason = "bridge did not stop in time" if self._bridge_started else ""
            if reason:
                logger.warning("Bot %s: %s", self.bot.object_id, reason)
            writer.publish("stopped", reason)
        writer.close()
        self._voice_status = None

    # ---- meeting audio recording (P22) ------------------------------------------------
    def _should_record(self) -> bool:
        """Only the transcriber records, so N bots in one meeting make one recording."""
        return (self.enable_media and self.bot.role == Bot.Role.TRANSCRIBER
                and bool(getattr(settings, "RECORDING_ENABLED", False)))

    def _start_recording(self) -> None:
        """Record meet_out_<id>.monitor once admitted. Never raises (captions come first)."""
        if self._recorder is not None or self._capture_sink is None or not self._should_record():
            return
        started_at = timezone.now()
        key = meeting_storage_key(self.meeting.meeting_url)
        relative = recording_relative_path(key, self.meeting.object_id, self.bot.object_id,
                                           started_at)
        sample_rate = int(getattr(settings, "RECORDING_SAMPLE_RATE", 16000))
        recorder: MeetingRecorder | None = None
        try:
            recorder = MeetingRecorder(self._capture_sink.monitor,
                                       resolve_recording_path(relative), sample_rate=sample_rate)
            recorder.start()
            close_old_connections()
            self._recording = Recording.objects.create(
                meeting=self.meeting, bot=self.bot, meeting_key=key, file_path=relative,
                sample_rate=sample_rate, channels=RECORDING_CHANNELS, started_at=started_at,
            )
            self._recorder = recorder
            logger.info("Bot %s: recording meeting audio to %s", self.bot.object_id, relative)
        except Exception:
            logger.exception("Bot %s: could not start the meeting audio recording; captions "
                             "are still saved", self.bot.object_id)
            if recorder is not None:
                recorder.stop()

    def _stop_recording(self) -> None:
        """Finish the WAV and close its Recording row (before the capture sink goes away)."""
        recorder, self._recorder = self._recorder, None
        if recorder is None:
            return
        result = recorder.stop()
        recording, self._recording = self._recording, None
        if recording is not None:
            close_old_connections()
            recording.mark_finished(result.duration_ms, result.size_bytes)
            logger.info("Bot %s: recording %s %s (%s ms)", self.bot.object_id,
                        recording.object_id, recording.state, result.duration_ms)

    # ---- end of run -------------------------------------------------------------------
    def _save_final_captions(self) -> None:
        # Finish whatever caption is still live, then save everything still pending.
        for event in self.tracker.flush():
            self.manager.upsert_caption(event)
        self.manager.flush()

    def _finish(self) -> None:
        """Write the final state (after the caption flush) and end an empty meeting."""
        self._set_state(Bot.State.FAILED if self._failed else Bot.State.ENDED)
        still_active = self.meeting.bots.exclude(
            state__in=[Bot.State.ENDED, Bot.State.FAILED]
        ).exists()
        if not still_active and self.meeting.state != Meeting.State.ENDED:
            self.meeting.state = Meeting.State.ENDED
            self.meeting.ended_at = timezone.now()
            self.meeting.save(update_fields=["state", "ended_at", "updated_at"])
            logger.info("Meeting %s ended", self.meeting.object_id)
