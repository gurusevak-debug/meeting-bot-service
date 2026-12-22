"""Runs one bot process end to end: join, transcribe or listen, optionally bridge voice.

Speaking bots (can_speak=True) bridge the meeting to the Cygnus LiveKit agent; every bot
saves (or not, for listeners) the caption transcript exactly the same way. Nothing in the
voice path may break caption saving.
"""

from __future__ import annotations

import logging
import os
import shutil
import socket
import time
from collections.abc import Callable
from pathlib import Path

from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from bots.google_meet.google_meet_adapter import GoogleMeetAdapter
from bots.live.audio_inject import AudioInjector
from bots.live.meeting_recorder import CHANNELS as RECORDING_CHANNELS
from bots.live.meeting_recorder import MeetingRecorder
from bots.live.record_mix import RecordMix
from bots.live.screen_streamer import ScreenStreamer, find_free_ports
from bots.livekit_bridge.bridge import LiveKitBridge
from bots.livekit_bridge.config import BridgeConfig, capture_sink_name
from bots.livekit_bridge.pulse import NullSink
from bots.livekit_bridge.token_source import token_source_for
from bots.models import Bot, Job, Meeting, Recording
from bots.recordings import (meeting_storage_key, recording_relative_path,
                             resolve_recording_path)
# SpeakingBotConflict is re-exported here for existing callers and tests.
from bots.services.join import JoinRequest, SpeakingBotConflict, join_meeting  # noqa: F401
from bots.services.occurrences import lock_meeting_key
from bots.transcription.jobs import JobQueue

from .activity_recorder import ActivityRecorder
from .alone import AloneDetector, humans
from .caption_tracker import CaptionTracker
from .closed_caption_manager import ClosedCaptionManager
from .transcript_store import TranscriptStore, flag_bot_participant
from .voice_status import VoiceStatusWriter, merge_bot_setting

logger = logging.getLogger(__name__)

# Voice_Status states after which nothing more is expected from the bridge (Req 6.14).
TERMINAL_VOICE_STATES = frozenset({"stopped", "gave_up", "unavailable"})

# 2-miss exit rule (design §2.3): one is_in_meeting() False can be a DOM glitch while Meet
# re-renders its toolbar, so the bot re-checks after this pause and leaves only on 2 in a row.
EXIT_RECHECK_SECONDS = 1.0
EXIT_MISSES = 2
# tick() callbacks during long adapter waits heartbeat at most this often (well under the
# 5 s staleness budget, without a DB write per retry).
TICK_HEARTBEAT_SECONDS = 1.0
# How often the people list is read for leave-when-alone (design §2.3). Listeners read
# less often: they have nothing else to do with the list, and each read opens a panel.
PEOPLE_READ_SECONDS_TRANSCRIBER = 15.0
PEOPLE_READ_SECONDS_LISTENER = 30.0
# A transcriber re-reads its role from the DB this often: if a listener took over while it
# was stalled, it demotes itself within one check (Req 2.7).
ROLE_CHECK_SECONDS = 5.0
# A listener looks for a live transcriber this often (design §2.4).
TAKEOVER_CHECK_SECONDS = 5.0
# While waiting for admission, log what is on screen this often (a blank page means
# Chrome is wedged, not that the host is slow).
LOBBY_REPORT_SECONDS = 30.0
# While waiting to be admitted, read the page this often (quietly, TASK-003). A refusal,
# "Are you still there?" or a page back at the pre-join screen must be seen this many
# times in a row before the bot acts on it (one read can catch a page mid-change).
LOBBY_POLL_SECONDS = 3.0
LOBBY_LOST_READS = 2
# Bot.settings["join"]["outcome"] values.
JOIN_ASKED = "asked"
JOIN_ADMITTED = "admitted"
JOIN_REFUSED = "refused_by_google"
JOIN_DENIED = "denied"          # a person in the call said no
# enable_captions timeout at promotion (shorter than at first admission, design §2.3).
PROMOTE_CAPTIONS_TIMEOUT_SECONDS = 30
# A transcriber whose captions did not come on keeps trying this often, each try this long,
# so one slow or missed attempt does not cost the whole meeting its speaker names.
CAPTIONS_RETRY_SECONDS = 30.0
CAPTIONS_RETRY_TIMEOUT_SECONDS = 10
# Recording.timing_version for recordings whose started_at is taken right before the
# recorder starts (Req 4.1).
RECORDING_TIMING_VERSION = 2


def _existing_ancestor(path: Path) -> Path:
    """`path` or its nearest existing parent (RECORDINGS_DIR may not exist yet)."""
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return path


def claim_transcriber(bot: Bot) -> bool:
    """Try to make `bot` (a listener) the occurrence's transcriber; True if it won.

    Runs under the Meeting_Key lock and re-checks for a live, admitted transcriber inside
    it, so of several listeners claiming at once exactly one wins (Req 2.4, 2.5). A
    transcriber that is live but still outside the meeting does not block the claim. Old (stalled or dead)
    transcribers lose the role here, so a resumed one demotes itself (Req 2.7). The speaking
    claim (`can_speak`) is not touched (Req 2.8).
    """
    with transaction.atomic():
        lock_meeting_key(bot.meeting.meeting_key)
        meeting = Meeting.objects.get(pk=bot.meeting_id)
        if meeting.state != Meeting.State.ACTIVE or meeting.has_admitted_transcriber():
            return False
        now = timezone.now()
        won = Bot.objects.filter(pk=bot.pk, role=Bot.Role.LISTENER).update(
            role=Bot.Role.TRANSCRIBER, promoted_at=now, updated_at=now) == 1
        if won:
            meeting.bots.filter(role=Bot.Role.TRANSCRIBER).exclude(pk=bot.pk).update(
                role=Bot.Role.LISTENER, demoted_at=now, updated_at=now)
    return won


def end_reason_for_exit(kind: str | None) -> str:
    """Map adapter.exit_kind() to an end reason; anything unclassifiable is connection_lost."""
    if kind == Bot.EndReason.MEETING_ENDED:
        return Bot.EndReason.MEETING_ENDED
    return Bot.EndReason.CONNECTION_LOST


def elect_and_create_bot(meeting_url: str, name: str = "Meet Bot",
                         can_speak: bool = False) -> Bot:
    """Thin wrapper over the Join_Service, kept for existing callers and tests.

    The first live bot of the occurrence becomes the TRANSCRIBER, later ones LISTENERs,
    regardless of can_speak; only the first live bot may speak, later ones join silent.
    """
    return join_meeting(JoinRequest(meeting_url=meeting_url, name=name,
                                    can_speak=can_speak)).bot


class BotController:
    """
    Runs ONE bot from start to finish:
      JOINING -> vmic (+ meet_out_<id> for speaking bots and, with recording on, every
      bot) -> browser -> join -> JOINED -> wait for admission ->
      (transcriber: start recording) -> (speaking: start the LiveKit bridge) ->
      (transcriber: enable captions) -> one meeting loop for both roles, where a listener
      can be promoted and a transcriber demoted (design §2.3, §2.4) ->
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
        self._record_mix: RecordMix | None = None   # speaking transcribers only (Req 4.8)
        self._failed = False
        # Why the run ended (Bot.EndReason value); written by _finish. "" = not decided.
        self._end_reason: str = ""
        self._last_heartbeat_at = float("-inf")
        # Meeting loop state (design §2.3, §2.4); all times are module time.time().
        self._captions_on = False
        self._next_captions_try = float("-inf")
        self._next_role_check = float("-inf")
        self._next_takeover_check = float("-inf")
        self._no_transcriber_since: float | None = None
        self._next_people_read = float("-inf")
        self._lobby_evidence_taken = False
        # Live speaker activity and attendance capture (transcribers only, Req 3).
        self._activity: ActivityRecorder | None = None
        self._next_activity_tick = float("-inf")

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
            # The live view starts before the join, so the ~1 minute slow join can be watched.
            self._start_screen_stream(adapter)
            set_tick = getattr(adapter, "set_tick", None)
            if set_tick is not None:
                set_tick(self._tick_heartbeat)     # the slow join waits for minutes
            if adapter.join() is False:
                # Google refused every attempt (or the page never became usable, or a
                # person said no): end now with the attempts on record instead of
                # waiting for the whole max time.
                logger.warning("Bot %s: no join attempt got through; giving up",
                               self.bot.object_id)
                self._record_join(adapter, self._join_failure(adapter))
                self._debug_screenshot(adapter, "refused")
                self._end_reason = Bot.EndReason.NEVER_ADMITTED
                return
            self._record_join(adapter, JOIN_ASKED)
            self._set_state(Bot.State.JOINED)
            self._debug_screenshot(adapter, "joined")
            self._start_audio_server()
            self._end_reason = self._attend(adapter)
        except KeyboardInterrupt:
            # SIGINT, or SIGTERM via run_bot's handler: a clean stop with full cleanup.
            logger.info("Bot %s stopped", self.bot.object_id)
            self._end_reason = Bot.EndReason.STOPPED
        except Exception:
            logger.exception("Bot %s failed", self.bot.object_id)
            self._debug_screenshot(adapter, "failed")
            # FAILED is written by _finish, AFTER the captions are flushed (Req 2.5).
            self._failed = True
            self._end_reason = Bot.EndReason.ERROR
            raise
        finally:
            self._cleanup(adapter)

    def _cleanup(self, adapter: GoogleMeetAdapter) -> None:
        """Every step runs even if an earlier one raises (Req 5.10, 5.12, 2.5)."""
        steps: tuple[Callable[[], None], ...] = (
            self._stop_livekit_bridge,      # <= 15 s, before the sinks it uses go away (Req 5.9)
            self._stop_recording,           # parec reads the mix / meet_out monitor: stop first
            self._remove_record_mix,        # rec_mix_<id> + loopbacks, before their sources go
            self._remove_capture_sink,      # meet_out_<id>
            self._stop_audio_server,        # AudioInjector.stop() unloads vmic + remap source
            self._stop_screen_stream,
            self._save_final_captions,      # before the final state (Req 2.5)
            self._close_activity,           # after the flush, before leaving (Req 3.9)
            adapter.leave,
            self._close_voice_status,       # drain; ensure a terminal voice state (Req 6.14)
            self._finish,                   # ENDED, or FAILED if run() raised
            self._enqueue_finish_check,     # last: the worker decides (Req 5.6)
        )
        self._run_steps("cleanup", steps)

    def _run_steps(self, phase: str, steps: tuple[Callable[[], None], ...]) -> None:
        """Run every step even if an earlier one raises; log each failure with context."""
        for step in steps:
            try:
                step()
            except Exception:
                logger.exception("Bot %s: %s step %s failed", self.bot.object_id, phase,
                                 getattr(step, "__name__", repr(step)))

    def _heartbeat(self) -> None:
        """Stamp 'I'm still alive' so a killed bot can be told apart from a live one."""
        self._last_heartbeat_at = time.time()
        self.bot.last_heartbeat = timezone.now()
        self.bot.save(update_fields=["last_heartbeat", "updated_at"])

    def _tick_heartbeat(self) -> None:
        """tick() for long adapter waits: heartbeat at most once per TICK_HEARTBEAT_SECONDS."""
        if time.time() - self._last_heartbeat_at >= TICK_HEARTBEAT_SECONDS:
            self._heartbeat()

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

        With a quiet adapter (`lobby_state`, TASK-003) the page is read without running
        any script in it, and losing the place in the queue - Google's refusal, being sent
        home, "Are you still there?", or the pre-join screen again - starts a new join
        attempt (`retry_join`); when none is left the wait ends at once.
        """
        lobby_state = getattr(adapter, "lobby_state", None)
        next_report = time.time() + LOBBY_REPORT_SECONDS
        lost_reads, last_lost = 0, ""
        while time.time() < deadline:
            self._heartbeat()
            state = lobby_state() if lobby_state is not None else None
            if not isinstance(state, str):
                # A plain adapter: the old check, polled every poll_seconds.
                if adapter.is_in_meeting():
                    return True
            elif state == "in_meeting":
                # Confirmed by the full check before anything else runs.
                if adapter.is_in_meeting():
                    return True
            elif state == "denied":
                # A person said no: asking again would be rude.
                logger.warning("Bot %s: the request to join was turned down",
                               self.bot.object_id)
                self._record_join(adapter, JOIN_DENIED)
                return False
            elif state in ("refused", "unanswered", "still_there", "pre_join"):
                lost_reads = lost_reads + 1 if state == last_lost else 1
                last_lost = state
                if lost_reads >= LOBBY_LOST_READS:
                    lost_reads, last_lost = 0, ""
                    if not self._join_again(adapter, state):
                        return False
                    next_report = time.time() + LOBBY_REPORT_SECONDS
                    continue
            else:
                lost_reads, last_lost = 0, ""
            if time.time() >= next_report:
                next_report = time.time() + LOBBY_REPORT_SECONDS
                self._report_lobby(adapter)
            time.sleep(self.poll_seconds if not isinstance(state, str)
                       else max(self.poll_seconds, LOBBY_POLL_SECONDS))
        return False

    def _join_again(self, adapter: GoogleMeetAdapter, reason: str) -> bool:
        """The bot lost its place while waiting: try a new join attempt, or give up."""
        logger.warning("Bot %s: while waiting to be admitted the page shows %s",
                       self.bot.object_id, reason)
        self._debug_screenshot(adapter, f"lobby_{reason}")
        retry = getattr(adapter, "retry_join", None)
        asked = False
        if retry is not None:
            try:
                asked = bool(retry(reason))
            except Exception:
                logger.exception("Bot %s: the new join attempt failed", self.bot.object_id)
        self._record_join(adapter, JOIN_ASKED if asked else JOIN_REFUSED)
        if not asked:
            logger.warning("Bot %s: no join attempt left; it was not let in",
                           self.bot.object_id)
        return asked

    @staticmethod
    def _join_failure(adapter: GoogleMeetAdapter) -> str:
        """refused_by_google, or denied when the last attempt was turned down in the call."""
        attempts = getattr(adapter, "join_attempts", None) or []
        last = attempts[-1].get("outcome") if attempts and isinstance(attempts[-1], dict) else None
        return JOIN_DENIED if last == "denied" else JOIN_REFUSED

    def _record_join(self, adapter: GoogleMeetAdapter, outcome: str) -> None:
        """Write the join attempts and their outcome to Bot.settings["join"]. Never raises."""
        summary = getattr(adapter, "join_summary", None)
        if summary is None:                  # an adapter without the slow join
            return
        try:
            join = dict(summary())
            join["outcome"] = outcome
            close_old_connections()
            self.bot.settings = merge_bot_setting(self.bot.pk, "join", join)
        except Exception:
            logger.exception("Bot %s: could not record the join outcome", self.bot.object_id)

    def _report_lobby(self, adapter: GoogleMeetAdapter) -> None:
        """Log what the bot sees while it waits, so a stuck lobby explains itself.

        Without this, "never admitted" covers two very different causes - nobody let the
        bot in, or Chrome rendered nothing - and they are indistinguishable afterwards.
        """
        page_state = getattr(adapter, "page_state", None)
        if page_state is None:
            logger.info("Bot %s is still waiting to be admitted", self.bot.object_id)
            return
        try:
            state = page_state()
        except Exception as exc:
            logger.warning("Bot %s: the page state could not be read (%s)",
                           self.bot.object_id, type(exc).__name__)
            return
        logger.warning("Bot %s is waiting to be admitted; page: %s", self.bot.object_id,
                       state)
        if self._lobby_evidence_taken:
            return
        self._lobby_evidence_taken = True
        # One screenshot and one DOM dump, the first time only: if the bot really is in the
        # call and only our selectors disagree, these name the control we are missing.
        self._debug_screenshot(adapter, "lobby")
        dump = getattr(adapter, "dump_dom", None)
        if dump is not None:
            dump(f"/tmp/meetbot_{self.bot.object_id}_lobby_dom.json")
        if not state.get("text_len"):
            logger.error("Bot %s: Chrome is showing a blank page, so this is not the host "
                         "keeping us out. Check PulseAudio (a dead daemon wedges Chrome's "
                         "media stack) and the Xvfb display.", self.bot.object_id)

    def _on_admitted(self, adapter: GoogleMeetAdapter) -> None:
        """Runs once, the first time is_in_meeting() is True (shared by both roles)."""
        logger.info("Bot %s was admitted to the meeting", self.bot.object_id)
        self._record_join(adapter, JOIN_ADMITTED)
        self._settle_role_on_admission()
        self._dismiss_overlays(adapter)
        self._mark_occurrence_started()
        self._debug_screenshot(adapter, "in_meeting")
        adapter.ensure_unmuted(tick=self._tick_heartbeat)
        self._start_recording()              # transcribers only; never raises
        if self.bot.can_speak:
            # Meet captions the agent's voice under the bot's name; flag it as a bot.
            flag_bot_participant(self.meeting, self.bot.name)   # Req 2.7, 2.8
            self._start_livekit_bridge()     # exactly once (Req 6.1); never raises

    def _settle_role_on_admission(self) -> None:
        """Record the admission, then make sure the meeting has exactly one transcriber.

        The Join_Service makes the first bot to ASK the transcriber, but the host may admit
        a later bot first, or never admit the first one. So on admission: a transcriber that
        lost the role while it waited in the lobby becomes a listener, and a listener that
        finds no admitted transcriber claims the role at once. Either way the first bot
        inside the meeting transcribes, whether or not it can speak. Never raises: on a
        database error the bot keeps its role and the takeover check repairs it later.
        """
        try:
            close_old_connections()
            now = timezone.now()
            Bot.objects.filter(pk=self.bot.pk).update(admitted_at=now, updated_at=now)
            self.bot.admitted_at = now
            if self._db_role() == Bot.Role.LISTENER:
                if self.bot.role == Bot.Role.TRANSCRIBER:
                    logger.warning("Bot %s: another bot got into the meeting first and "
                                   "transcribes; this bot listens", self.bot.object_id)
                self.bot.role = Bot.Role.LISTENER
                if claim_transcriber(self.bot):
                    logger.info("Bot %s: first bot inside the meeting; it transcribes",
                                self.bot.object_id)
                    self.bot.role = Bot.Role.TRANSCRIBER
        except Exception:
            logger.exception("Bot %s: could not settle its role on admission",
                             self.bot.object_id)

    def _dismiss_overlays(self, adapter: GoogleMeetAdapter) -> None:
        """Close Meet's join-time toasts (e.g. "Camera not found"). Never raises.

        A container has no camera, so Meet shows that toast exactly where the captions
        dialog opens; clearing it on admission keeps the later clicks clean and the live
        view readable.
        """
        dismiss = getattr(adapter, "dismiss_overlays", None)
        if dismiss is None:
            return
        try:
            dismiss()
        except Exception:
            logger.exception("Bot %s: the join-time overlays could not be dismissed",
                             self.bot.object_id)

    def _mark_occurrence_started(self) -> None:
        """Set Meeting.started_at at the first admission of any of its bots (Req 1.10).

        A conditional update, so later admissions (other bots, takeovers) never move it.
        Never raises: the transcript matters more than this timestamp.
        """
        try:
            close_old_connections()
            now = timezone.now()
            Meeting.objects.filter(pk=self.meeting.pk, started_at__isnull=True).update(
                started_at=now, updated_at=now)
        except Exception:
            logger.exception("Bot %s: could not set the occurrence start time",
                             self.bot.object_id)

    def _admit(self, adapter: GoogleMeetAdapter) -> float | None:
        """Wait for admission and run the admission steps; returns the deadline or None."""
        deadline = time.time() + self.max_seconds
        if not self._wait_until_in_meeting(adapter, deadline):
            logger.warning("Bot %s was never admitted to the meeting", self.bot.object_id)
            return None
        self._on_admitted(adapter)
        return deadline

    def _attend(self, adapter: GoogleMeetAdapter) -> str:
        """Admission, then the meeting loop for whichever role the bot has; the end reason."""
        deadline = self._admit(adapter)
        if deadline is None:
            return Bot.EndReason.NEVER_ADMITTED
        if self.bot.role == Bot.Role.TRANSCRIBER:
            # The recording already started in _on_admitted (P22 order kept).
            self._captions_on = self._enable_captions(adapter, timeout=None)
            self._start_activity(adapter)
        return self._meeting_loop(adapter, deadline)

    def _enable_captions(self, adapter: GoogleMeetAdapter, timeout: int | None) -> bool:
        """Turn Meet captions on, heart-beating during the wait. False = heartbeat-only.

        There is no STT fallback (Req 2.10): without captions the transcriber stays in the
        meeting, still recording, but saves no transcript (Req 2.11).
        """
        kwargs = {"tick": self._tick_heartbeat}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if adapter.enable_captions(**kwargs):
            return True
        logger.error("Bot %s: captions could not be enabled; retrying every %ss",
                     self.bot.object_id, int(CAPTIONS_RETRY_SECONDS))
        self._next_captions_try = time.time() + CAPTIONS_RETRY_SECONDS
        # Same evidence as a stuck lobby: which controls the page really has.
        dump = getattr(adapter, "dump_dom", None)
        if dump is not None:
            dump(f"/tmp/meetbot_{self.bot.object_id}_captions_dom.json")
        self._debug_screenshot(adapter, "no_captions")
        return False

    def _read_captions_once(self, adapter: GoogleMeetAdapter) -> None:
        """Read the caption rows once: save the transcript, then record the activity.

        The same rows feed both, so activity capture costs no extra DOM round trip, and it
        runs last so a capture problem can never come between a caption and its row
        (Req 3.12, 3.14).
        """
        rows = adapter.read_captions()
        for event in self.tracker.observe(rows):
            self.manager.upsert_caption(event)
        self.manager.process()
        self._capture("captions", lambda: self._activity.observe_captions(rows))

    def _meeting_loop(self, adapter: GoogleMeetAdapter, deadline: float) -> str:
        """Stay in the meeting until the deadline or 2 misses in a row; return the end reason.

        One loop for both roles (design §2.3), so promotion and demotion are plain state
        changes: a transcriber reads captions once per poll and re-checks its DB role every
        ROLE_CHECK_SECONDS; a listener only heartbeats and watches for a missing transcriber.
        The people list is read every 15 s (transcriber) / 30 s (listener); with no human
        for LEAVE_WHEN_ALONE_SECONDS (or none within the initial wait) the bot leaves with
        `alone` (Req 1.5, 1.8). Unknown readings never make it leave (Req 1.9).
        """
        misses = 0
        alone = AloneDetector(getattr(settings, "LEAVE_WHEN_ALONE_SECONDS", 120),
                              getattr(settings, "LEAVE_WHEN_ALONE_INITIAL_SECONDS", 900),
                              started_at=time.time())
        if self._next_people_read == float("-inf"):
            self._next_people_read = time.time()   # no admission snapshot: read at once
        while True:
            if time.time() >= deadline:
                return Bot.EndReason.MAX_DURATION
            if not adapter.is_in_meeting():
                misses += 1
                if misses >= EXIT_MISSES:
                    return self._exit_reason(adapter)
                time.sleep(EXIT_RECHECK_SECONDS)
                continue
            misses = 0
            self._heartbeat()
            self._tick_role(adapter, time.time())
            if self._tick_people(adapter, alone, time.time()):
                logger.info("Bot %s is alone in the meeting; leaving", self.bot.object_id)
                return Bot.EndReason.ALONE
            self._idle(adapter, self.poll_seconds)

    def _tick_role(self, adapter: GoogleMeetAdapter, now: float) -> None:
        """The role-specific part of one loop iteration."""
        if self.bot.role != Bot.Role.TRANSCRIBER:
            self._tick_takeover(adapter, now)
            return
        if now >= self._next_role_check:
            self._next_role_check = now + ROLE_CHECK_SECONDS
            if self._db_role() == Bot.Role.LISTENER:   # someone took over during a stall
                self._demote(adapter)
                return
        if self._captions_on:
            self._read_captions_once(adapter)
        elif now >= self._next_captions_try:
            self._next_captions_try = now + CAPTIONS_RETRY_SECONDS
            if adapter.enable_captions(timeout=CAPTIONS_RETRY_TIMEOUT_SECONDS,
                                       tick=self._tick_heartbeat):
                logger.info("Bot %s: captions are on now (retry)", self.bot.object_id)
                self._captions_on = True

    def _tick_people(self, adapter: GoogleMeetAdapter, alone: AloneDetector,
                     now: float) -> bool:
        """Read the people list when due; True when the bot should leave for being alone.

        One read serves both users of the list: attendance capture (Req 3.6) and
        leave-when-alone (Req 1.5). A transcriber therefore reads it even when
        leave-when-alone is switched off.
        """
        if now < self._next_people_read:
            return False
        if not alone.enabled and self._activity is None:
            return False
        self._next_people_read = now + self._people_read_seconds()
        reading = self._read_people(adapter)
        self._capture("people", lambda: self._activity.observe_people(reading))   # Req 3.8
        if not alone.enabled:
            return False
        try:
            alone.observe(self._humans_in(reading), now)
            return alone.should_leave(now)
        except Exception:
            logger.exception("Bot %s: the leave-when-alone check failed; staying in the "
                             "meeting", self.bot.object_id)
            return False

    # ---- takeover and demotion (design §2.4) ------------------------------------------
    def _db_role(self) -> str | None:
        close_old_connections()
        return Bot.objects.filter(pk=self.bot.pk).values_list("role", flat=True).first()

    def _tick_takeover(self, adapter: GoogleMeetAdapter, now: float) -> None:
        """Every TAKEOVER_CHECK_SECONDS: claim the role once no live transcriber has been
        seen for TRANSCRIBER_TAKEOVER_SECONDS (Req 2.4)."""
        if now < self._next_takeover_check:
            return
        self._next_takeover_check = now + TAKEOVER_CHECK_SECONDS
        close_old_connections()
        if self.meeting.has_admitted_transcriber():
            self._no_transcriber_since = None
            return
        if self._no_transcriber_since is None:
            self._no_transcriber_since = now
        wait = int(getattr(settings, "TRANSCRIBER_TAKEOVER_SECONDS", 60))
        if now - self._no_transcriber_since >= wait and claim_transcriber(self.bot):
            self._promote(adapter)

    def _promote(self, adapter: GoogleMeetAdapter) -> None:
        """Won the claim: captions (with heartbeats), activity, then a new Recording (Req 2.6).

        The capture sink already exists (every media bot gets one, design §2.1), so the
        recording starts without restarting Chrome.
        """
        logger.info("Bot %s: no live transcriber; taking over", self.bot.object_id)
        self.bot.role = Bot.Role.TRANSCRIBER
        self._no_transcriber_since = None
        self._next_role_check = time.time() + ROLE_CHECK_SECONDS
        self._captions_on = self._enable_captions(adapter,
                                                  timeout=PROMOTE_CAPTIONS_TIMEOUT_SECONDS)
        self._start_activity(adapter)
        self._start_recording()

    def _demote(self, adapter: GoogleMeetAdapter) -> None:
        """Lost the role during a stall: keep what was saved, stop capturing (Req 2.7).

        Captions are flushed once here; the cleanup flush later finds nothing pending, so
        nothing is saved twice. The recording is closed conditionally (the sweeper may have
        recovered it meanwhile). Captions stay on in Meet's UI, which is harmless.
        """
        logger.warning("Bot %s: another bot took over transcribing; continuing as listener",
                       self.bot.object_id)
        self._run_steps("demotion", (self._save_final_captions, self._stop_activity,
                                     self._stop_recording, self._remove_record_mix))
        self.bot.role = Bot.Role.LISTENER
        self._captions_on = False
        self._no_transcriber_since = None
        self._next_takeover_check = time.time() + TAKEOVER_CHECK_SECONDS

    # ---- live speaker activity (Req 3, design §3.2) ------------------------------------
    def _start_activity(self, adapter: GoogleMeetAdapter) -> None:
        """Start speaker-activity capture (transcribers only). Never raises (Req 3.12).

        Takes an immediate people reading so everyone already in the call is recorded with
        `joined_before_bot` (Req 3.8). The capture is pure evidence: any failure here leaves
        captions and recording untouched.
        """
        if self._activity is not None:
            return
        recorder: ActivityRecorder | None = None
        try:
            recorder = ActivityRecorder(
                self.meeting, self.bot,
                tile_signal=bool(getattr(settings, "MEET_TILE_SIGNAL", True)))
            recorder.start()
            self._activity = recorder
            self._next_activity_tick = float("-inf")
        except Exception:
            logger.exception("Bot %s: speaker activity capture could not be started; "
                             "captions and recording are unaffected", self.bot.object_id)
            self._activity = None
            self._abandon_activity(recorder)
            return
        # Snapshot who is already in the call right now (Req 3.8), before the first caption
        # read can attribute anyone. It counts as this period's people read, so the loop
        # does not open the People panel again straight away.
        reading = self._read_people(adapter)
        self._capture("the admission snapshot",
                      lambda: recorder.observe_people(reading, admission=True))
        self._next_people_read = time.time() + self._people_read_seconds()

    def _abandon_activity(self, recorder: ActivityRecorder | None) -> None:
        """Make sure a half-started recorder's writer thread cannot outlive the bot."""
        if recorder is None:
            return
        try:
            recorder.abandon()
        except Exception:
            logger.exception("Bot %s: the activity writer thread could not be stopped",
                             self.bot.object_id)

    def _stop_activity(self) -> None:
        """Stop speaker-activity capture (demotion and cleanup). Never raises."""
        recorder, self._activity = self._activity, None
        if recorder is None:
            return
        try:
            recorder.close()
        except Exception:
            logger.exception("Bot %s: closing speaker activity capture failed",
                             self.bot.object_id)
            self._abandon_activity(recorder)   # the thread must not outlive the cleanup

    def _close_activity(self) -> None:
        """Cleanup step: close capture after the caption flush, before leaving (Req 3.9)."""
        self._stop_activity()

    def _tick_activity(self, adapter: GoogleMeetAdapter, now: float) -> None:
        """Read the speaking tiles when due (Req 3.2). Never raises."""
        recorder = self._activity
        if recorder is None or now < self._next_activity_tick:
            return
        self._next_activity_tick = now + self._activity_tick_seconds()
        if not getattr(settings, "MEET_TILE_SIGNAL", True):
            return
        read_activity = getattr(adapter, "read_activity", None)
        if read_activity is None:
            return
        try:
            snapshot = read_activity()
        except Exception as exc:
            logger.warning("Bot %s: reading the speaking tiles failed (%s)",
                           self.bot.object_id, type(exc).__name__)
            return
        self._capture("tiles", lambda: recorder.observe_tiles(snapshot))

    def _capture(self, label: str, call: Callable[[], None]) -> None:
        """Hand one reading to the activity recorder. Never raises (Req 3.12, Property 17).

        The recorder swallows its own errors; this second guard means even a bug in the
        recorder itself cannot reach the caption loop.
        """
        if self._activity is None:
            return
        try:
            call()
        except Exception:
            logger.exception("Bot %s: recording %s activity failed; captions and recording "
                             "are unaffected", self.bot.object_id, label)

    def _activity_tick_seconds(self) -> float:
        return float(getattr(settings, "ACTIVITY_TICK_SECONDS", 0.3))

    def _idle(self, adapter: GoogleMeetAdapter, seconds: float) -> None:
        """Wait out one loop iteration, reading the speaking tiles every tick (Req 3.2)."""
        if self._activity is None:
            time.sleep(seconds)
            return
        deadline = time.time() + seconds
        while True:
            now = time.time()
            if now >= deadline:
                return
            time.sleep(min(self._activity_tick_seconds(), deadline - now))
            self._tick_activity(adapter, time.time())

    def _people_read_seconds(self) -> float:
        """Transcribers read people every 15 s (presence needs it later), listeners 30 s."""
        if self.bot.role == Bot.Role.TRANSCRIBER:
            return PEOPLE_READ_SECONDS_TRANSCRIBER
        return PEOPLE_READ_SECONDS_LISTENER

    def _count_humans(self, adapter: GoogleMeetAdapter) -> int | None:
        """One people read turned into a human count (kept for callers and tests)."""
        return self._humans_in(self._read_people(adapter))

    def _read_people(self, adapter: GoogleMeetAdapter) -> object | None:
        """One people reading, or None when it cannot be read. Never raises.

        A fake/older adapter without read_people and a read error both give None, which
        never makes the bot leave (Req 1.9) and is not a presence miss (Req 3.6).
        """
        read_people = getattr(adapter, "read_people", None)
        if read_people is None:
            return None
        try:
            return read_people()
        except Exception as exc:
            logger.warning("Bot %s: could not read the participant list (%s)",
                           self.bot.object_id, type(exc).__name__)
            return None

    def _humans_in(self, reading: object | None) -> int | None:
        """Humans in `reading`, or None when unknown. Never raises (captions come first)."""
        if reading is None:
            return None
        try:
            close_old_connections()
            # Re-read every time: bots join the occurrence (and get flagged) while we run.
            bot_names = Bot.objects.filter(meeting_id=self.meeting.pk).values_list(
                "name", flat=True)
            flagged = self.meeting.participants.filter(is_bot=True).values_list(
                "full_name", "uuid")
            flagged_names = [name for pair in flagged for name in pair if name]
            return humans(reading, list(bot_names), flagged_names)
        except Exception as exc:
            logger.warning("Bot %s: could not count the people in the meeting (%s); not "
                           "leaving for being alone", self.bot.object_id, type(exc).__name__)
            return None

    def _exit_reason(self, adapter: GoogleMeetAdapter) -> str:
        """Classify why the bot is out of the meeting from the exit page (design §2.3)."""
        try:
            kind = adapter.exit_kind()
        except Exception:
            logger.exception("Bot %s: could not classify the exit page", self.bot.object_id)
            kind = None
        reason = end_reason_for_exit(kind)
        logger.info("Bot %s is out of the meeting (%s)", self.bot.object_id, reason)
        return reason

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
        (whichever bot is the transcriber at the time). Never raises. Without a sink Chrome stays muted; a voice problem
        publishes voice=unavailable (naming the sink or settings, never values).
        """
        if not self.enable_media:
            return
        voice_config = self._voice_config() if self.bot.can_speak else None
        # Every bot gets the sink when recording is on, listeners included, so a promoted
        # listener can record without restarting Chrome (design §2.1, Req 2.3).
        record = self._recording_enabled()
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
                logger.error("Bot %s: no meeting audio recording possible (capture sink %s "
                             "could not be created); captions are still saved",
                             self.bot.object_id, sink.name)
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
    def _recording_enabled(self) -> bool:
        """Recording is possible for this bot at all (media on and RECORDING_ENABLED)."""
        return self.enable_media and bool(getattr(settings, "RECORDING_ENABLED", False))

    def _should_record(self) -> bool:
        """Only the CURRENT transcriber records, so N bots in one meeting make one recording
        at a time; a promoted listener records, a demoted transcriber stops."""
        return self._recording_enabled() and self.bot.role == Bot.Role.TRANSCRIBER

    def _start_recording(self) -> None:
        """Record the meeting audio once admitted (or promoted). Never raises (Req 4.11).

        A speaking transcriber records rec_mix_<id>.monitor (meeting + its own voice,
        Req 4.8); everyone else, or a failed mix, records meet_out_<id>.monitor (Req 4.9).
        Below RECORDING_MIN_FREE_MB free nothing is recorded (Req 4.10).
        """
        if self._recorder is not None or self._capture_sink is None or not self._should_record():
            return
        recorder: MeetingRecorder | None = None
        try:
            if self._low_disk():
                return
            monitor, includes_bot_audio = self._recording_source()
            key = meeting_storage_key(self.meeting.meeting_url)
            sample_rate = int(getattr(settings, "RECORDING_SAMPLE_RATE", 16000))
            started_at = timezone.now()   # right before the recorder starts (Req 4.1)
            relative = recording_relative_path(key, self.meeting.object_id,
                                               self.bot.object_id, started_at)
            recorder = MeetingRecorder(monitor, resolve_recording_path(relative),
                                       sample_rate=sample_rate)
            recorder.start()
            close_old_connections()
            self._recording = Recording.objects.create(
                meeting=self.meeting, bot=self.bot, meeting_key=key, file_path=relative,
                sample_rate=sample_rate, channels=RECORDING_CHANNELS, started_at=started_at,
                host=socket.gethostname(), timing_version=RECORDING_TIMING_VERSION,
                includes_bot_audio=includes_bot_audio,
            )
            self._recorder = recorder
            logger.info("Bot %s: recording %s to %s", self.bot.object_id, monitor, relative)
        except Exception:
            logger.exception("Bot %s: could not start the meeting audio recording; captions "
                             "are still saved", self.bot.object_id)
            if recorder is not None:
                recorder.stop()
            self._remove_record_mix()

    def _recording_source(self) -> tuple[str, bool]:
        """(monitor to record, includes_bot_audio). The mix is for speaking transcribers."""
        assert self._capture_sink is not None
        capture_monitor = self._capture_sink.monitor
        if not self.bot.can_speak or self._audio is None:
            return capture_monitor, False
        if self._record_mix is None:
            self._record_mix = RecordMix(self.bot.object_id)
        try:
            monitor = self._record_mix.create(capture_monitor,
                                              f"{self._audio.sink_name}.monitor")
        except Exception:
            # create() handles pactl failures itself; this covers a bug in the mix. The
            # meeting audio still gets recorded, without the bot's own voice (Req 4.9).
            logger.exception("Bot %s: the recording mix failed; recording the meeting audio "
                             "only", self.bot.object_id)
            self._remove_record_mix()
            return capture_monitor, False
        if not self._record_mix.includes_bot_audio:
            logger.warning("Bot %s: the recording will not include the bot's own voice; "
                           "captions and the voice bridge are unaffected", self.bot.object_id)
        return monitor, self._record_mix.includes_bot_audio

    def _low_disk(self) -> bool:
        """True (and Meeting.flags["recording_skipped"]="low_disk") below the free-space floor.

        An unreadable free-space figure does not block recording: the recorder's own errors
        are handled anyway, and a false "low disk" would lose audio for nothing.
        """
        minimum_mb = int(getattr(settings, "RECORDING_MIN_FREE_MB", 1024))
        try:
            free = shutil.disk_usage(_existing_ancestor(Path(settings.RECORDINGS_DIR))).free
        except OSError as exc:
            logger.warning("Bot %s: could not read free space in RECORDINGS_DIR (%s); "
                           "recording anyway", self.bot.object_id, exc)
            return False
        if free >= minimum_mb * 1024 * 1024:
            return False
        logger.error("Bot %s: only %d MB free in RECORDINGS_DIR (minimum %d MB); not "
                     "recording, captions are still saved", self.bot.object_id,
                     free // (1024 * 1024), minimum_mb)
        self._flag_meeting("recording_skipped", "low_disk")
        return True

    def _flag_meeting(self, name: str, value: str) -> None:
        """Merge one key into Meeting.flags without overwriting concurrent writers' keys."""
        close_old_connections()
        with transaction.atomic():
            meeting = Meeting.objects.select_for_update().get(pk=self.meeting.pk)
            meeting.flags = {**(meeting.flags or {}), name: value}
            meeting.save(update_fields=["flags", "updated_at"])
        self.meeting.flags = meeting.flags

    def _remove_record_mix(self) -> None:
        """Unload rec_mix_<id> and its loopbacks (after the recorder stopped). Never raises."""
        mix, self._record_mix = self._record_mix, None
        if mix is not None:
            mix.remove()

    def _stop_recording(self) -> None:
        """Finish the WAV and close its Recording row (before the capture sink goes away)."""
        recorder, self._recorder = self._recorder, None
        if recorder is None:
            return
        result = recorder.stop()
        recording, self._recording = self._recording, None
        if recording is not None:
            close_old_connections()
            # Conditional close (Req 5.11): if the sweeper already recovered the row,
            # mark_finished warns and leaves it alone.
            if recording.mark_finished(result.duration_ms, result.size_bytes):
                logger.info("Bot %s: recording %s %s (%s ms)", self.bot.object_id,
                            recording.object_id, recording.state, result.duration_ms)

    # ---- end of run -------------------------------------------------------------------
    def _save_final_captions(self) -> None:
        # Finish whatever caption is still live, then save everything still pending.
        for event in self.tracker.flush():
            self.manager.upsert_caption(event)
        self.manager.flush()

    def _final_end_reason(self) -> str:
        """The end reason set by run(); a failed run without one counts as `error`."""
        reason = getattr(self, "_end_reason", "")
        if not reason and getattr(self, "_failed", False):
            reason = Bot.EndReason.ERROR
        return reason

    def _finish(self) -> None:
        """Write the final state and end reason (after the caption flush) and end an empty
        meeting. Without a decided end reason the stored one is left unchanged."""
        close_old_connections()
        self.bot.state = Bot.State.FAILED if self._failed else Bot.State.ENDED
        fields = ["state", "updated_at"]
        reason = self._final_end_reason()
        if reason:
            self.bot.end_reason = reason
            fields.append("end_reason")
        self.bot.save(update_fields=fields)
        logger.info("Bot %s -> %s (%s)", self.bot.object_id, self.bot.state,
                    reason or "no end reason")
        self._end_meeting_if_empty()

    def _enqueue_finish_check(self) -> None:
        """Ask the worker whether the meeting is finished: one insert, deduped by the queue.

        Runs on every exit; the finish_check handler decides whether to transcribe. The bot
        makes no model call and reads no audio. A DB error is logged and never undoes the
        earlier cleanup steps (Req 5.6, 5.10).
        """
        try:
            JobQueue().enqueue(Job.Kind.FINISH_CHECK, meeting=self.meeting)
        except Exception:  # noqa: BLE001 - post-processing must never break bot cleanup
            logger.exception("Bot %s: _enqueue_finish_check failed for meeting %s",
                             self.bot.object_id, self.meeting.object_id)

    def _end_meeting_if_empty(self) -> None:
        """End the occurrence if no bot is left, judged on DB state under the key lock.

        `self.meeting` is cached from start-up and may be stale: the occurrence can have been
        stale-ended (keep its `ended_at`), reopened, or joined by a new bot meanwhile. The
        lock serializes this with join_meeting, and the conditional update only touches an
        ACTIVE occurrence with no unfinished bot.
        """
        with transaction.atomic():
            lock_meeting_key(self.meeting.meeting_key)
            now = timezone.now()
            unfinished = Bot.objects.filter(meeting_id=OuterRef("pk")).exclude(
                state__in=[Bot.State.ENDED, Bot.State.FAILED])
            ended = Meeting.objects.filter(pk=self.meeting.pk, state=Meeting.State.ACTIVE) \
                .exclude(Exists(unfinished)) \
                .update(state=Meeting.State.ENDED, ended_at=now, updated_at=now)
        self.meeting.refresh_from_db(fields=["state", "ended_at", "updated_at"])
        if ended:
            logger.info("Meeting %s ended", self.meeting.object_id)
