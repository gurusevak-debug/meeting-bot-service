"""Shared helpers for the LiveKit smoke tests (no Django imports).

Covers: CLI/env config, room event logging, per-track recording/statistics, the
lk.transcription text stream, the --set-call-active experiment, and the timeline/summary
output. Token sources live in tokens.py.

SECURITY: API keys, the LiveKit secret and tokens are never logged.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

from livekit import rtc

from diagnostics import AUDIBLE_RMS, LevelMeter, dbfs
from tokens import TOKEN_MODES, missing_config

logger = logging.getLogger("smoketest")

SAMPLE_RATE = 48000
CHANNELS = 1
FRAME_MS = 10
SAMPLES_PER_FRAME = SAMPLE_RATE * FRAME_MS // 1000  # 480
TRANSCRIPTION_TOPIC = "lk.transcription"
# Tracks Cygnus publishes besides its main TTS track (Cygnus doc §5).
SIDE_TRACKS = {"hold-music", "thinking-filler"}
# Attribute the Cygnus worker waits up to 30 s for before greeting non-SIP callers (doc §9.2).
CALL_STATUS_KEY, CALL_STATUS_VALUE = "sip.callStatus", "active"
CALL_ACTIVE_ECHO_TIMEOUT = 5.0


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )
    # The SDK's own logger is chatty at DEBUG; keep it at WARNING unless verbose.
    logging.getLogger("livekit").setLevel(logging.DEBUG if verbose else logging.WARNING)


def add_common_args(parser: argparse.ArgumentParser) -> None:
    """Args shared by both scripts. Secrets are env-only so they stay out of shell history."""
    parser.add_argument("--token-mode", choices=TOKEN_MODES,
                        default=os.getenv("TOKEN_MODE", "self") or "self",
                        help="cygnus: Cygnus token endpoint; self: mint with LIVEKIT_* "
                             "(env TOKEN_MODE, default self)")
    parser.add_argument("--set-call-active", action="store_true",
                        help="Experiment: after connecting, set attribute sip.callStatus=active")
    parser.add_argument("--api-url", default=os.getenv("CYGNUS_API_URL", ""),
                        help="Cygnus base URL (env CYGNUS_API_URL)")
    parser.add_argument("--voice-integration-id", default=os.getenv("VOICE_INTEGRATION_ID", ""),
                        help="VoiceIntegration id (env VOICE_INTEGRATION_ID); "
                             "required for cygnus mode, optional metadata in self mode")
    parser.add_argument("--wav", required=True, type=Path, help="Recorded question (PCM WAV)")
    parser.add_argument("--listen-seconds", type=float, default=90.0,
                        help="Total time to stay in the room after connecting")
    parser.add_argument("--out-dir", type=Path, default=Path("./smoke_out"))
    parser.add_argument("--publish-delay", type=float, default=0.0,
                        help="Seconds to wait after the agent joins before speaking")
    parser.add_argument("--agent-timeout", type=float, default=30.0,
                        help="Max seconds to wait for the agent before speaking anyway")
    parser.add_argument("-v", "--verbose", action="store_true")


def require_config(args: argparse.Namespace) -> None:
    """Fail fast if the selected token mode's settings, or the WAV, are missing."""
    missing = missing_config(args)
    if missing:
        raise SystemExit(f"Missing config for --token-mode={args.token_mode}: "
                         f"{', '.join(missing)} (set the env vars; see .env.example)")
    if not args.wav.is_file():
        raise SystemExit(f"WAV not found: {args.wav}")
    args.out_dir.mkdir(parents=True, exist_ok=True)


class Timeline:
    """Relative-time event log, printed live and replayed at the end."""

    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.events: list[tuple[float, str, str]] = []

    def now(self) -> float:
        return time.monotonic() - self.t0

    def mark(self, kind: str, detail: str = "") -> float:
        t = self.now()
        self.events.append((t, kind, detail))
        logger.info("[+%7.3fs] %-18s %s", t, kind, detail)
        return t

    def first(self, kind: str) -> float | None:
        return next((t for t, k, _ in self.events if k == kind), None)


@dataclass
class TrackStats:
    name: str
    sid: str
    participant: str
    source: str
    path: Path | None
    subscribed_at: float
    first_frame_at: float | None = None
    first_audible_at: float | None = None
    first_audible_after_question: float | None = None
    rate: int | None = None
    channels: int | None = None
    frames: int = 0
    audible_frames: int = 0
    skipped: bool = False
    meter: LevelMeter | None = None


@dataclass
class Transcript:
    t: float
    speaker: str            # "you" for our own (user) transcript, else the sender identity
    is_user: bool           # transcript of OUR audio (sender is us or it names our track)
    final: bool
    text: str


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name or "unnamed")


FrameSink = Callable[[rtc.AudioFrame], Awaitable[None]]


@dataclass
class Session:
    """Wires room events to the timeline and records every remote audio track."""

    room: rtc.Room
    timeline: Timeline
    out_dir: Path
    write_track_wavs: bool = True
    # Optional per-track sink factory: (track name) -> async frame sink, or None to skip.
    sink_factory: Callable[[str], FrameSink | None] | None = None
    agent_joined: asyncio.Event = field(default_factory=asyncio.Event)
    # Set when a remote participant subscribes to OUR mic track (the agent can now hear us).
    mic_subscribed: asyncio.Event = field(default_factory=asyncio.Event)
    agent_identity: str | None = None
    call_active_echo: asyncio.Event = field(default_factory=asyncio.Event)
    call_active_result: str = "not requested"
    question_end_at: float | None = None
    tracks: list[TrackStats] = field(default_factory=list)
    transcripts: list[Transcript] = field(default_factory=list)
    _tasks: set[asyncio.Task] = field(default_factory=set)
    _name_counts: dict[str, int] = field(default_factory=dict)

    def user_transcripts(self, after: float | None) -> list[Transcript]:
        return [x for x in self.transcripts
                if x.is_user and x.text.strip() and (after is None or x.t >= after)]

    def agent_transcripts(self, after: float | None) -> list[Transcript]:
        return [x for x in self.transcripts
                if not x.is_user and x.text.strip() and (after is None or x.t >= after)]

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def install(self) -> None:
        r = self.room
        r.on("participant_connected", self._on_participant_connected)
        r.on("participant_disconnected",
             lambda p: self.timeline.mark("participant_left", f"{p.identity}"))
        r.on("participant_attributes_changed", self._on_attributes_changed)
        r.on("track_published", lambda pub, p: self.timeline.mark(
            "track_published", f"name={pub.name!r} sid={pub.sid} kind={rtc.TrackKind.Name(pub.kind)} "
                               f"from={p.identity}"))
        r.on("participant_metadata_changed",
             lambda p, old, new: self.timeline.mark("metadata", f"{p.identity} {old!r} -> {new!r}"))
        r.on("track_subscribed", self._on_track_subscribed)
        r.on("track_unsubscribed",
             lambda t, pub, p: self.timeline.mark("track_unsubscribed", f"{pub.name} ({pub.sid})"))
        r.on("local_track_subscribed", self._on_local_track_subscribed)
        r.on("disconnected", lambda reason: self.timeline.mark("room_disconnected", str(reason)))
        r.register_text_stream_handler(TRANSCRIPTION_TOPIC, self._on_transcription)

    def note_existing_participants(self) -> None:
        """Participants already in the room at connect time don't fire participant_connected."""
        for p in self.room.remote_participants.values():
            self._on_participant_connected(p)

    def _on_participant_connected(self, p: rtc.RemoteParticipant) -> None:
        kind = rtc.ParticipantKind.Name(p.kind)
        self.timeline.mark("participant_joined",
                           f"{p.identity} kind={kind} attrs={dict(p.attributes)} meta={p.metadata!r}")
        if p.kind == rtc.ParticipantKind.PARTICIPANT_KIND_AGENT or p.identity.startswith("agent"):
            if not self.agent_joined.is_set():
                self.agent_identity = p.identity
                self.timeline.mark("agent_joined", f"identity={p.identity} kind={kind}")
                self.agent_joined.set()

    def _on_attributes_changed(self, changed: dict, p: rtc.Participant) -> None:
        local = p.identity == self.room.local_participant.identity
        who = "local(us)" if local else p.identity
        self.timeline.mark("attributes", f"{who} {dict(changed)}")
        if local and changed.get(CALL_STATUS_KEY) == CALL_STATUS_VALUE:
            self.call_active_echo.set()

    def _on_local_track_subscribed(self, track: rtc.LocalTrack) -> None:
        self.timeline.mark("mic_subscribed", f"remote side subscribed to {track.name!r}")
        self.mic_subscribed.set()

    def _on_track_subscribed(self, track: rtc.Track, pub: rtc.RemoteTrackPublication,
                             p: rtc.RemoteParticipant) -> None:
        if track.kind != rtc.TrackKind.KIND_AUDIO:
            self.timeline.mark("track_ignored", f"non-audio {pub.name} ({pub.sid})")
            return
        base = safe_name(pub.name)
        n = self._name_counts.get(base, 0) + 1
        self._name_counts[base] = n
        stats = TrackStats(
            name=pub.name, sid=pub.sid, participant=p.identity,
            source=rtc.TrackSource.Name(pub.source),
            path=(self.out_dir / f"{base}-{n}.wav") if self.write_track_wavs else None,
            subscribed_at=self.timeline.now(),
            meter=LevelMeter(f"track {pub.name!r}", interval=5.0),
        )
        self.tracks.append(stats)
        self.timeline.mark("track_subscribed",
                           f"name={pub.name!r} sid={pub.sid} source={stats.source} "
                           f"mime={pub.mime_type} from={p.identity}")
        sink = self.sink_factory(pub.name) if self.sink_factory else None
        if self.sink_factory and sink is None:
            stats.skipped = True
            self.timeline.mark("track_skipped", f"{pub.name!r} not played into sink")
        self.spawn(self._consume(track, stats, sink))

    async def _consume(self, track: rtc.Track, stats: TrackStats, sink: FrameSink | None) -> None:
        # The SDK resamples to the requested rate/channels; we request 48k mono and log what
        # actually arrives on each frame.
        stream = rtc.AudioStream(track, sample_rate=SAMPLE_RATE, num_channels=CHANNELS)
        wav: wave.Wave_write | None = None
        try:
            async for ev in stream:
                frame = ev.frame
                t = self.timeline.now()
                if stats.first_frame_at is None:
                    stats.first_frame_at, stats.rate, stats.channels = t, frame.sample_rate, frame.num_channels
                    self.timeline.mark("first_frame", f"{stats.name!r} {frame.sample_rate}Hz "
                                                      f"{frame.num_channels}ch {frame.samples_per_channel} spc")
                    if stats.path:
                        wav = wave.open(str(stats.path), "wb")
                        wav.setnchannels(frame.num_channels)
                        wav.setsampwidth(2)
                        wav.setframerate(frame.sample_rate)
                stats.frames += 1
                if stats.meter.observe(frame.data) >= AUDIBLE_RMS:
                    stats.audible_frames += 1
                    if stats.first_audible_at is None:
                        stats.first_audible_at = t
                        self.timeline.mark("first_audio", f"{stats.name!r} (audible)")
                    # Hold music / filler play while the agent waits; they are not a reply.
                    if (self.question_end_at is not None and t > self.question_end_at
                            and stats.name not in SIDE_TRACKS
                            and stats.first_audible_after_question is None):
                        stats.first_audible_after_question = t
                        self.timeline.mark("reply_audio", f"{stats.name!r} "
                                           f"{t - self.question_end_at:.2f}s after question end")
                if wav:
                    wav.writeframes(bytes(frame.data))
                if sink:
                    await sink(frame)
        finally:
            if wav:
                wav.close()
            await stream.aclose()
            self._report_track(stats)

    def _report_track(self, stats: TrackStats) -> None:
        stats.meter.flush()
        logger.info("track %r final: %s, %d frames, file=%s",
                    stats.name, stats.meter.describe(), stats.frames, stats.path)
        if stats.meter.silent:
            logger.warning("TRACK SILENT: %r (%s) peak is 0 for the whole run (%d frames)",
                           stats.name, stats.sid, stats.frames)
        elif stats.meter.near_silent:
            logger.warning("TRACK NEAR-SILENT: %r (%s) peak %s for the whole run: codec noise "
                           "only, nothing was said on it", stats.name, stats.sid,
                           dbfs(stats.meter.peak))

    def _on_transcription(self, reader: rtc.TextStreamReader, participant_identity: str) -> None:
        self.spawn(self._read_transcription(reader, participant_identity))

    async def _read_transcription(self, reader: rtc.TextStreamReader, who: str) -> None:
        opened = self.timeline.now()
        text = await reader.read_all()  # trailer attributes are merged into info on close
        attrs = reader.info.attributes or {}
        final = attrs.get("lk.transcription_final", "").lower() == "true"
        # LiveKit Agents sends the USER transcript with our identity as sender and/or the id of
        # the track it transcribed; everything else is the agent's own speech.
        local = self.room.local_participant
        track_id = attrs.get("lk.transcribed_track_id", "")
        is_user = who == local.identity or (bool(track_id) and track_id in local.track_publications)
        speaker = "you" if is_user else who
        t = self.timeline.mark("transcript", f"speaker={speaker} final={final} "
                               f"seg={attrs.get('lk.segment_id', '?')} track={track_id or '-'} "
                               f"opened=+{opened:.2f}s text={text!r}")
        self.transcripts.append(Transcript(t, speaker, is_user, final, text))

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


async def set_call_active(session: Session) -> None:
    """Experiment: set sip.callStatus=active and report whether the server accepted it.

    set_attributes() does not raise when the token lacks canUpdateOwnMetadata, so "accepted"
    means the server echoed the change back to us as a participant_attributes_changed event.
    """
    tl = session.timeline
    tl.mark("call_active_set", f"{CALL_STATUS_KEY}={CALL_STATUS_VALUE}")
    try:
        await session.room.local_participant.set_attributes({CALL_STATUS_KEY: CALL_STATUS_VALUE})
    except Exception as exc:  # SDK/FFI error: report it, the rest of the test still runs
        session.call_active_result = f"SDK error: {exc}"
        tl.mark("call_active_error", session.call_active_result)
        return
    try:
        await asyncio.wait_for(session.call_active_echo.wait(), CALL_ACTIVE_ECHO_TIMEOUT)
        session.call_active_result = f"accepted (server echoed at +{tl.now():.2f}s)"
    except asyncio.TimeoutError:
        session.call_active_result = (f"NOT confirmed: no echo within {CALL_ACTIVE_ECHO_TIMEOUT:.0f}s "
                                      f"(token may lack canUpdateOwnMetadata)")
    tl.mark("call_active_result", session.call_active_result)


async def wait_for_agent_then_delay(session: Session, agent_timeout: float, delay: float) -> None:
    """Wait for the agent to join AND subscribe to our mic (else early audio is lost)."""
    try:
        await asyncio.wait_for(session.agent_joined.wait(), timeout=agent_timeout)
        await asyncio.wait_for(session.mic_subscribed.wait(), timeout=agent_timeout)
    except asyncio.TimeoutError:
        session.timeline.mark("agent_timeout", f"agent missing or not subscribed after "
                                               f"{agent_timeout:.0f}s; speaking anyway")
    if delay > 0:
        await asyncio.sleep(delay)


def _fmt(t: float | None) -> str:
    return f"+{t:.2f}s" if t is not None else "-"


def print_summary(session: Session) -> None:
    tl = session.timeline
    print("\n==== TIMELINE ====")
    for t, kind, detail in tl.events:
        print(f"+{t:8.3f}s  {kind:<18} {detail}")
    print("\n==== TRACKS ====")
    header = f"{'name':<22}{'sid':<18}{'from':<26}{'source':<20}{'fmt':<11}" \
             f"{'1st frame':>10}{'1st audio':>10}{'reply':>9}{'audible s':>10}{'peak':>12}  file"
    print(header)
    print("-" * len(header))
    for s in session.tracks:
        fmt = f"{s.rate}/{s.channels}" if s.rate else "-"
        audible = s.audible_frames * FRAME_MS / 1000
        file = "(skipped) " if s.skipped else ""
        file += str(s.path) if s.path else ""
        print(f"{s.name[:21]:<22}{s.sid[:17]:<18}{s.participant[:25]:<26}{s.source:<20}{fmt:<11}"
              f"{_fmt(s.first_frame_at):>10}{_fmt(s.first_audible_at):>10}"
              f"{_fmt(s.first_audible_after_question):>9}{audible:>10.1f}"
              f"{dbfs(s.meter.peak):>12}  {file}")
    finals = sum(1 for x in session.transcripts if x.final)
    joined_at = tl.first("agent_joined")
    main_audio = [s.first_audible_at for s in session.tracks
                  if s.name not in SIDE_TRACKS and s.first_audible_at is not None]
    first_main = min(main_audio) if main_audio else None
    greeting = (f"{first_main - joined_at:.2f}s" if first_main is not None and joined_at is not None
                else "-")
    print("\n==== KEY NUMBERS ====")
    for label, value in (
        ("connected", _fmt(tl.first("connected"))),
        ("agent joined", _fmt(tl.first("agent_joined"))),
        ("agent hears our mic", _fmt(tl.first("mic_subscribed"))),
        ("first agent audio", _fmt(tl.first("first_audio"))),
        ("first main-track audio", _fmt(first_main)),
        ("greeting delay", f"{greeting} (agent join -> first non hold-music/filler audio)"),
        ("sip.callStatus=active", session.call_active_result),
        ("question start", _fmt(tl.first("question_start"))),
        ("question end", _fmt(session.question_end_at)),
        ("first reply audio", _fmt(tl.first("reply_audio"))),
        ("transcript segments", f"{len(session.transcripts)} ({finals} final)"),
        ("disconnect", _fmt(tl.first("disconnect"))),
    ):
        print(f"  {label:<24}{value}")
    print("\n==== AGENT ====")
    names = sorted({f"{s.name}({s.participant})" for s in session.tracks}) or ["none"]
    print(f"  remote audio tracks: {', '.join(names)}")
    verdict = f"yes ({session.agent_identity}, {_fmt(joined_at)})" if joined_at is not None else "no"
    print(f"agent joined: {verdict}")
