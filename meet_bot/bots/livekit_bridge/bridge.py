"""LiveKitBridge: one bot's two-way audio link to the Cygnus LiveKit voice agent.

  meet_out_<id>.monitor --parec s16le 48k mono--> LiveKit track "meet-audio"  (the agent hears the meeting)
  agent tracks (minus LIVEKIT_EXCLUDED_TRACKS) --pacat--> vmic_<id>             (the meeting hears the agent)

Runs asyncio on its own daemon thread inside the per-bot process.
FAILURE ISOLATION: nothing here may raise into BotController. Every error is logged; on
disconnect (or a credential failure) we reconnect with exponential backoff
(BridgeConfig.max_reconnects), then give up and the bot carries on transcript-only.

Credentials come from a TokenSource (self-minted or Cygnus-issued), fetched fresh for every
connect attempt, so room and identity are per-session values.

State changes leave the bridge only through `on_state(state, last_error)`; the bridge itself
never touches the ORM.

SECURITY: secrets and tokens are never logged; `last_error` is redacted before it leaves.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from livekit import rtc

from .config import TOKEN_MODE_SELF, reconnect_delay
from .levels import LevelMeter, dbfs
from .pulse import ManagedProcesses
from .token_source import LiveKitCredentials, TokenError, TokenSource
from .tokens import livekit_host

if TYPE_CHECKING:
    from .config import BridgeConfig

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48000
CHANNELS = 1
SAMPLES_PER_FRAME = SAMPLE_RATE // 100          # 10 ms
FRAME_BYTES = SAMPLES_PER_FRAME * CHANNELS * 2   # s16le
PA_FORMAT = ("--format=s16le", f"--rate={SAMPLE_RATE}", f"--channels={CHANNELS}")
PUBLISHED_TRACK_NAME = "meet-audio"
TRANSCRIPTION_TOPIC = "lk.transcription"
CALL_STATUS_ATTRIBUTES = {"sip.callStatus": "active"}
CONNECT_TIMEOUT_SECONDS = 30.0
STOP_JOIN_TIMEOUT_SECONDS = 15.0
CAPTURE_RESTART_DELAY_SECONDS = 1.0
MAX_PACAT_RESTARTS = 5
MAX_ERROR_CHARS = 500
REDACTED = "[redacted]"

BridgeState = Literal["connecting", "connected", "reconnecting", "gave_up", "stopped"]
StateCallback = Callable[[str, str], None]   # (state, last_error); must be non-blocking


def redact(text: str, secrets: tuple[str, ...]) -> str:
    """Replace every non-empty secret in `text` (longest first, so overlaps can't leak)."""
    for secret in sorted((s for s in secrets if s), key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def describe_error(exc: BaseException) -> str:
    """Short, log-safe description; TokenError shows its kind and status (Req 7.5)."""
    if isinstance(exc, TokenError):
        status = f" {exc.status}" if exc.status is not None else ""
        return f"{exc.kind}{status}: {exc}"
    if isinstance(exc, asyncio.TimeoutError):
        return f"TimeoutError: connect did not finish within {CONNECT_TIMEOUT_SECONDS:.0f}s"
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


@dataclass
class BridgeStats:
    """Counters read by the 10 s INFO line (touched only on the bridge's event loop)."""

    connected: bool = False
    sessions: int = 0
    frames_published: int = 0
    agent_frames_received: int = 0
    agent_frames_played: int = 0
    agent_identity: str | None = None
    capture_meter: LevelMeter = field(default_factory=lambda: LevelMeter("capture", None))
    track_meters: dict[str, LevelMeter] = field(default_factory=dict)
    skipped_tracks: set[str] = field(default_factory=set)


class LiveKitBridge:
    def __init__(self, config: BridgeConfig, *, bot_object_id: str, capture_monitor: str,
                 playback_sink: str, token_source: TokenSource,
                 on_state: StateCallback | None = None) -> None:
        self.config = config
        self.bot_object_id = bot_object_id
        self.capture_monitor = capture_monitor    # e.g. meet_out_<id>.monitor
        self.playback_sink = playback_sink        # e.g. vmic_<id>
        self.room_name: str | None = None         # per session, from the credentials
        self.identity: str | None = None          # per session, from the credentials
        self.stats = BridgeStats()
        self.gave_up = False                      # True after max_reconnects failures
        self._token_source = token_source
        self._on_state = on_state
        self._current_token = ""                  # redacted from every emitted error
        self._stopped_emitted = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._stop_requested = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None
        self._tasks: set[asyncio.Task] = set()
        self._track_tasks: dict[str, asyncio.Task] = {}   # publication.sid -> _play_track task
        self._procs: ManagedProcesses | None = None
        self._disconnect_reason: str = ""

    # ---- thread lifecycle (called from BotController's thread) -------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._thread_main, daemon=True,
                                        name=f"livekit-bridge-{self.bot_object_id}")
        self._thread.start()

    def stop(self, timeout: float = STOP_JOIN_TIMEOUT_SECONDS) -> None:
        """Ask the bridge to disconnect and clean up, and wait for it. Never raises."""
        self._stop_requested.set()
        with self._lock:
            if self._loop is not None and self._stop_event is not None:
                try:
                    self._loop.call_soon_threadsafe(self._stop_event.set)
                except RuntimeError:
                    pass                          # loop already closed
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                logger.warning("LiveKit bridge for bot %s did not stop within %.0fs",
                               self.bot_object_id, timeout)

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # the thread must never take the bot down
            logger.error("LiveKit bridge %s crashed (%s); continuing transcript-only\n%s",
                         self.bot_object_id, type(exc).__name__, self._redacted_traceback(exc))
            if not self._stopped_emitted:     # `stopped` is always the last state
                self._emit("stopped", f"crashed: {type(exc).__name__}")

    # ---- state reporting ----------------------------------------------------------------
    def _emit(self, state: str, error: str = "") -> None:
        """Report a state change. Redacts and truncates `error`; a failing callback is logged."""
        if state == "stopped":
            self._stopped_emitted = True
        error = redact(error, self.config.secret_values() + (self._current_token,))
        error = error[:MAX_ERROR_CHARS]
        if self._on_state is None:
            return
        try:
            self._on_state(state, error)
        except Exception:
            logger.warning("LiveKit bridge %s: on_state callback failed for state %r",
                           self.bot_object_id, state, exc_info=True)

    # ---- reconnect loop ---------------------------------------------------------------
    async def _main(self) -> None:
        with self._lock:
            self._loop = asyncio.get_running_loop()
            self._stop_event = asyncio.Event()
        cfg = self.config
        if not self._stop_requested.is_set():
            logger.info("LiveKit bridge %s starting: token_mode=%s capture=%s playback=%s "
                        "excluded=%s latency=%sms set_call_active=%s",
                        self.bot_object_id, cfg.token_mode, self.capture_monitor,
                        self.playback_sink, sorted(cfg.excluded_tracks),
                        cfg.playback_latency_ms, cfg.set_call_active)
            if cfg.set_call_active and cfg.token_mode != TOKEN_MODE_SELF:
                logger.warning("LiveKit bridge %s: LIVEKIT_SET_CALL_ACTIVE is ignored in %s "
                               "mode; participant attributes are only set in self mode",
                               self.bot_object_id, cfg.token_mode)
            await self._reconnect_loop()
            self._log_stats("final")
        logger.info("LiveKit bridge %s stopped", self.bot_object_id)
        self._emit("stopped")

    async def _reconnect_loop(self) -> None:
        cfg = self.config
        failures = 0
        while not self._stop_requested.is_set():
            self._emit("connecting")
            connected_for = 0.0
            try:
                connected_for = await self._session()
                if self._stop_requested.is_set():
                    break
                error = f"disconnected (reason={self._disconnect_reason})"
                logger.warning("LiveKit bridge %s: disconnected from %s",
                               self.bot_object_id, self.room_name)
            except Exception as exc:
                error = self._log_attempt_failure(exc)
                connected_for = getattr(exc, "connected_for", 0.0)
            if self._stop_requested.is_set():
                break
            if connected_for >= cfg.stable_seconds:
                failures = 0                      # it was healthy for a while: fresh budget
            failures += 1
            if failures > cfg.max_reconnects:
                self.gave_up = True
                logger.error("LiveKit bridge %s: giving up after %d reconnect attempts; the "
                             "bot continues transcript-only", self.bot_object_id,
                             cfg.max_reconnects)
                self._emit("gave_up", error)
                break
            delay = reconnect_delay(failures, cfg.backoff_base_seconds, cfg.backoff_max_seconds)
            logger.warning("LiveKit bridge %s: reconnecting in %.1fs (attempt %d/%d)",
                           self.bot_object_id, delay, failures, cfg.max_reconnects)
            self._emit("reconnecting", error)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def _log_attempt_failure(self, exc: Exception) -> str:
        """Log one failed attempt without secrets; returns the redacted description."""
        error = redact(describe_error(exc),
                       self.config.secret_values() + (self._current_token,))
        if isinstance(exc, (TokenError, ConnectionError, OSError, asyncio.TimeoutError)):
            logger.warning("LiveKit bridge %s: connect attempt failed: %s",
                           self.bot_object_id, error)
        else:
            logger.error("LiveKit bridge %s: session error: %s\n%s", self.bot_object_id, error,
                         self._redacted_traceback(exc))
        return error

    def _redacted_traceback(self, exc: BaseException) -> str:
        """The traceback text with secrets/token removed (exc_info= would print them raw)."""
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        return redact(trace, self.config.secret_values() + (self._current_token,))

    # ---- one connected session ----------------------------------------------------------
    async def _session(self) -> float:
        """Fetch credentials, connect, run until disconnect/stop. Returns seconds connected.

        Exceptions after connecting carry `connected_for` so the stability reset still works.
        """
        creds = await self._token_source.fetch()   # TokenError -> failed attempt, no connect
        self._current_token = creds.token
        self.room_name, self.identity = creds.room, creds.identity
        room = rtc.Room()
        disconnected = asyncio.Event()
        self._procs = ManagedProcesses(log=logger)
        self._tasks = set()
        self._track_tasks = {}
        self.stats.agent_identity = None          # the watchdog checks each session
        self._disconnect_reason = ""
        self._install_handlers(room, disconnected)
        source: rtc.AudioSource | None = None
        connected_at: float | None = None
        try:
            await asyncio.wait_for(room.connect(creds.url, creds.token),
                                   timeout=CONNECT_TIMEOUT_SECONDS)
            connected_at = time.monotonic()
            source = await self._publish_capture(room, creds)
            self._emit("connected")
            await self._wait_for_stop_or(disconnected)
            return time.monotonic() - connected_at
        except Exception as exc:
            if connected_at is not None:
                exc.connected_for = time.monotonic() - connected_at  # type: ignore[attr-defined]
            raise
        finally:
            await self._teardown(room, source)

    async def _publish_capture(self, room: rtc.Room, creds: LiveKitCredentials) -> rtc.AudioSource:
        """Publish the single meet-audio track and start the session's background tasks."""
        cfg = self.config
        self.stats.connected = True
        self.stats.sessions += 1
        logger.info("LiveKit bridge %s connected: room=%s identity=%s host=%s",
                    self.bot_object_id, creds.room, creds.identity, livekit_host(creds.url))
        for participant in list(room.remote_participants.values()):
            self._on_participant_connected(participant)
        source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
        track = rtc.LocalAudioTrack.create_audio_track(PUBLISHED_TRACK_NAME, source)
        pub = await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        logger.info("LiveKit bridge %s published %r (sid %s) from %s",
                    self.bot_object_id, PUBLISHED_TRACK_NAME, pub.sid, self.capture_monitor)
        self._spawn(self._capture_loop(source))
        self._spawn(self._stats_loop())
        self._spawn(self._agent_watchdog(creds.room))
        if cfg.set_call_active and cfg.token_mode == TOKEN_MODE_SELF:
            self._spawn(self._set_call_active(room))
        return source

    async def _teardown(self, room: rtc.Room, source: rtc.AudioSource | None) -> None:
        self.stats.connected = False
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._procs.stop_all()
        try:
            await room.disconnect()
        except Exception as exc:
            logger.warning("LiveKit bridge %s: disconnect error: %s", self.bot_object_id,
                           type(exc).__name__)
        if source is not None:
            try:
                await source.aclose()
            except Exception as exc:
                logger.debug("AudioSource close error: %s", type(exc).__name__)

    async def _wait_for_stop_or(self, disconnected: asyncio.Event) -> None:
        waiters = [asyncio.create_task(self._stop_event.wait()),
                   asyncio.create_task(disconnected.wait())]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("LiveKit bridge %s: task failed: %s", self.bot_object_id,
                         self._redacted_traceback(task.exception()))

    # ---- room events (logged at INFO so UNKNOWN worker behavior is visible) --------------
    def _install_handlers(self, room: rtc.Room, disconnected: asyncio.Event) -> None:
        def on_disconnected(reason) -> None:
            self._disconnect_reason = str(reason)
            logger.warning("LiveKit bridge %s: room disconnected (reason=%s)",
                           self.bot_object_id, reason)
            disconnected.set()

        room.on("disconnected", on_disconnected)
        room.on("participant_connected", self._on_participant_connected)
        room.on("participant_disconnected", lambda p: logger.info(
            "LiveKit bridge %s: participant left: %s", self.bot_object_id, p.identity))
        room.on("participant_attributes_changed", lambda changed, p: logger.info(
            "LiveKit bridge %s: attributes %s: %s", self.bot_object_id, p.identity, dict(changed)))
        room.on("track_published", lambda pub, p: logger.info(
            "LiveKit bridge %s: track published name=%r sid=%s by %s",
            self.bot_object_id, pub.name, pub.sid, p.identity))
        room.on("track_subscribed", self._on_track_subscribed)
        room.on("track_unsubscribed", self._on_track_unsubscribed)
        room.register_text_stream_handler(TRANSCRIPTION_TOPIC, self._on_transcription)

    def _on_participant_connected(self, participant) -> None:
        is_agent = participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
        logger.info("LiveKit bridge %s: participant joined: %s kind=%s attributes=%s",
                    self.bot_object_id, participant.identity,
                    rtc.ParticipantKind.Name(participant.kind), dict(participant.attributes))
        if is_agent and self.stats.agent_identity is None:
            self.stats.agent_identity = participant.identity
            logger.info("LiveKit bridge %s: agent joined: %s", self.bot_object_id, participant.identity)

    def _on_track_subscribed(self, track, publication, participant) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            return
        name = publication.name
        if participant.identity == self.identity:
            logger.info("LiveKit bridge %s: ignoring our own track %r", self.bot_object_id, name)
            return
        if name in self.config.excluded_tracks:
            self.stats.skipped_tracks.add(name)
            logger.info("LiveKit bridge %s: NOT playing track %r from %s (LIVEKIT_EXCLUDED_TRACKS)",
                        self.bot_object_id, name, participant.identity)
            return
        logger.info("LiveKit bridge %s: playing track %r (sid %s) from %s into %s",
                    self.bot_object_id, name, publication.sid, participant.identity,
                    self.playback_sink)
        sid = publication.sid
        task = self._spawn(self._play_track(track, name))
        self._track_tasks[sid] = task
        task.add_done_callback(lambda t: self._track_tasks.pop(sid, None)
                               if self._track_tasks.get(sid) is t else None)

    def _on_track_unsubscribed(self, track, publication, participant) -> None:
        """Stop playing that track now (Req 5.11); other tracks keep playing."""
        task = self._track_tasks.pop(publication.sid, None)
        if task is None:
            return
        logger.info("LiveKit bridge %s: track %r (sid %s) from %s unsubscribed; stopping it",
                    self.bot_object_id, publication.name, publication.sid, participant.identity)
        task.cancel()

    def _on_transcription(self, reader, participant_identity: str) -> None:
        self._spawn(self._log_transcription(reader, participant_identity))

    async def _log_transcription(self, reader, sender: str) -> None:
        text = await reader.read_all()
        attrs = reader.info.attributes or {}
        logger.info("LiveKit bridge %s: lk.transcription from=%s final=%s text=%r",
                    self.bot_object_id, "us" if sender == self.identity else sender,
                    attrs.get("lk.transcription_final", "?"), text)

    # ---- audio paths --------------------------------------------------------------------
    async def _capture_loop(self, source: rtc.AudioSource) -> None:
        """meet_out_<id>.monitor -> LiveKit. Restarts parec if it exits."""
        while True:
            try:
                parec = await self._procs.start(
                    "parec[meet_out]", "parec", f"--device={self.capture_monitor}", *PA_FORMAT,
                    "--latency-msec=20", "--raw", stdout=True)
            except OSError as exc:
                logger.error("LiveKit bridge %s: cannot start parec (%s); the agent will not "
                             "hear the meeting", self.bot_object_id, exc)
                return
            try:
                while True:
                    data = await parec.stdout.readexactly(FRAME_BYTES)  # real-time paced
                    self.stats.capture_meter.observe(data)
                    await source.capture_frame(
                        rtc.AudioFrame(data, SAMPLE_RATE, CHANNELS, SAMPLES_PER_FRAME))
                    self.stats.frames_published += 1
            except asyncio.IncompleteReadError:
                logger.warning("LiveKit bridge %s: parec ended; restarting in %.0fs",
                               self.bot_object_id, CAPTURE_RESTART_DELAY_SECONDS)
            await asyncio.sleep(CAPTURE_RESTART_DELAY_SECONDS)

    async def _play_track(self, track, name: str) -> None:
        """Agent track -> pacat -> vmic_<id>. Restarts pacat a few times if it dies.

        On cancel (unsubscribe or session end) it closes the stream and stops its own pacat.
        """
        meter = self.stats.track_meters.setdefault(name, LevelMeter(f"agent {name}", None))
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=CHANNELS)
        pacat = None
        restarts = 0
        try:
            async for event in stream:
                data = bytes(event.frame.data)
                self.stats.agent_frames_received += 1
                meter.observe(data)
                if pacat is None:
                    if restarts > MAX_PACAT_RESTARTS:
                        continue                  # gave up playing; keep metering
                    pacat = await self._procs.start(
                        f"pacat[{name}]", "pacat", "--playback", f"--device={self.playback_sink}",
                        *PA_FORMAT, f"--latency-msec={self.config.playback_latency_ms}", "--raw",
                        stdin=True)
                try:
                    pacat.stdin.write(data)
                    await pacat.stdin.drain()
                    self.stats.agent_frames_played += 1
                except (BrokenPipeError, ConnectionResetError):
                    restarts += 1
                    logger.warning("LiveKit bridge %s: pacat for %r closed (restart %d/%d)",
                                   self.bot_object_id, name, restarts, MAX_PACAT_RESTARTS)
                    pacat = None
        finally:
            await stream.aclose()
            if pacat is not None:
                await self._procs.stop_one(pacat)
            logger.info("LiveKit bridge %s: track %r ended: %s", self.bot_object_id, name,
                        meter.describe())

    # ---- observability --------------------------------------------------------------------
    async def _stats_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.stats_interval_seconds)
            self._log_stats(f"{self.config.stats_interval_seconds:g}s")

    def _log_stats(self, label: str) -> None:
        s = self.stats
        rms, peak, chunks = s.capture_meter.take_window()
        tracks = ", ".join(f"{n}={dbfs(m.peak)}" for n, m in s.track_meters.items()) or "none"
        logger.info("LiveKit bridge %s [%s]: connected=%s agent=%s | capture rms=%s peak=%s "
                    "frames=%d | published=%d | agent audio received=%d played=%d | "
                    "tracks peak: %s | skipped: %s",
                    self.bot_object_id, label, s.connected, s.agent_identity or "none",
                    dbfs(rms), dbfs(peak), chunks, s.frames_published, s.agent_frames_received,
                    s.agent_frames_played, tracks, sorted(s.skipped_tracks) or "none")

    async def _agent_watchdog(self, room: str) -> None:
        """One WARNING per session if no agent joined in time; the session stays connected."""
        await asyncio.sleep(self.config.agent_join_warn_seconds)
        if self.stats.agent_identity is None:
            logger.warning("LiveKit bridge %s: no agent joined room %s within %.0fs. Is the "
                           "Cygnus worker running on the same LiveKit project?",
                           self.bot_object_id, room, self.config.agent_join_warn_seconds)

    async def _set_call_active(self, room: rtc.Room) -> None:
        """Self mode only: mark the call active so the agent skips its idle timer (Req 7.8)."""
        try:
            await room.local_participant.set_attributes(dict(CALL_STATUS_ATTRIBUTES))
            logger.info("LiveKit bridge %s: requested attributes %s", self.bot_object_id,
                        CALL_STATUS_ATTRIBUTES)
        except Exception as exc:
            logger.warning("LiveKit bridge %s: set_attributes failed (%s); continuing",
                           self.bot_object_id, type(exc).__name__)
