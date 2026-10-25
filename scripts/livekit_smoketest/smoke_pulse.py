#!/usr/bin/env python3
"""LiveKit smoke test #2: the same Cygnus conversation, routed through PulseAudio.

Mirrors the device layout the meet bot would use (see bots/live/audio_inject.py), without
Chrome, Meet or Django:

  question.wav --paplay--> meet_out_smoke (null sink, stands in for Chrome's speaker)
  meet_out_smoke.monitor --parec s16le/48k/mono--> LiveKit mic track  ("meeting audio")
                                                \\-> <out-dir>/published_to_livekit.wav
  remote agent tracks --pacat--> vmic_smoke (null sink, stands in for the bot's mic)
  vmic_smoke.monitor --remap--> vmic_smoke_mic (the source Chrome would open)
  vmic_smoke.monitor --parec--> <out-dir>/vmic_smoke_recording.wav (what Meet would hear)

Diagnostics: pactl snapshots, 1 s capture meters (parec read / LiveKit published), 5 s
meters per remote track, stderr + exit code of every child process, and a VERDICT block.
Tracks named hold-music / thinking-filler are NOT played into vmic_smoke. All modules and
subprocesses are removed on exit, Ctrl-C and SIGTERM; leftovers are removed at startup.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import shutil
import signal
import wave
from dataclasses import dataclass, field
from pathlib import Path

from livekit import rtc

from common import (
    CHANNELS, SAMPLE_RATE, SAMPLES_PER_FRAME, SIDE_TRACKS, FrameSink, Session, Timeline,
    add_common_args, print_summary, require_config, set_call_active, setup_logging,
    wait_for_agent_then_delay,
)
from diagnostics import LevelMeter, Verdict, dbfs, print_verdict
from pulse import (MEET_SINK, VMIC_SINK, Processes, PulseDevices, log_pactl, log_pactl_async,
                   pactl)
from tokens import get_credentials

logger = logging.getLogger("smoketest")

FRAME_BYTES = SAMPLES_PER_FRAME * CHANNELS * 2  # 10 ms of s16le
PA_FORMAT = ["--format=s16le", f"--rate={SAMPLE_RATE}", f"--channels={CHANNELS}"]
CAPTURE_READY_TIMEOUT = 5.0


@dataclass
class Capture:
    """State of the meeting-audio capture path (meet_out_smoke.monitor -> LiveKit)."""

    read_meter: LevelMeter = field(default_factory=lambda: LevelMeter("capture: parec read", 1.0))
    published_meter: LevelMeter = field(
        default_factory=lambda: LevelMeter("capture: published to LiveKit", 1.0))
    playback_meter: LevelMeter = field(  # only frames read while paplay is running
        default_factory=lambda: LevelMeter("capture during paplay", None))
    vmic_meter: LevelMeter = field(default_factory=lambda: LevelMeter("vmic_smoke recording", 5.0))
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    playing: bool = False
    played: bool = False


def make_sink_factory(procs: Processes, session: Session):
    """Per remote track: a pacat into vmic_smoke, or None to skip hold-music/filler."""

    def factory(track_name: str) -> FrameSink | None:
        if track_name in SIDE_TRACKS:
            return None
        state: dict[str, asyncio.subprocess.Process] = {}

        async def sink(frame: rtc.AudioFrame) -> None:
            proc = state.get("p")
            if proc is None:
                proc = state["p"] = await procs.start(
                    f"pacat[{track_name}]", "pacat", "--playback", f"--device={VMIC_SINK}",
                    *PA_FORMAT, "--latency-msec=100", "--raw", stdin=True)
            if proc.stdin is None or proc.returncode is not None:
                return
            try:
                proc.stdin.write(bytes(frame.data))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                session.timeline.mark("pacat_closed", track_name)

        return sink

    return factory


async def pump_meeting_audio(procs: Processes, source: rtc.AudioSource, cap: Capture,
                             tl: Timeline, out_dir: Path) -> None:
    """meet_out_smoke.monitor -> LiveKit, metered, and saved to published_to_livekit.wav."""
    parec = await procs.start("parec[meet_out]", "parec", f"--device={MEET_SINK}.monitor",
                              *PA_FORMAT, "--latency-msec=20", "--raw", stdout=True)
    tl.mark("capture_started", f"parec pid={parec.pid} on {MEET_SINK}.monitor")
    assert parec.stdout is not None
    path = out_dir / "published_to_livekit.wav"
    signal_seen = False
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        try:
            while True:
                data = await parec.stdout.readexactly(FRAME_BYTES)  # real-time paced
                cap.read_meter.observe(data)
                if cap.playing:
                    cap.playback_meter.observe(data)
                await source.capture_frame(
                    rtc.AudioFrame(data, SAMPLE_RATE, CHANNELS, SAMPLES_PER_FRAME))
                cap.published_meter.observe(data)
                wf.writeframes(data)
                if not cap.ready.is_set():
                    tl.mark("first_frame_published", f"{FRAME_BYTES} bytes -> LiveKit")
                    cap.ready.set()
                if not signal_seen and cap.read_meter.peak > 0:
                    signal_seen = True
                    tl.mark("capture_signal", f"first non-zero sample from {MEET_SINK}.monitor")
        except asyncio.IncompleteReadError:
            (logger.info if procs.stopping else logger.warning)("parec[meet_out] stdout ended")
        finally:
            cap.read_meter.flush()
            cap.published_meter.flush()
            logger.info("published audio saved: %s (%s)", path, cap.published_meter.describe())


async def record_vmic(procs: Processes, cap: Capture, out_dir: Path) -> None:
    """vmic_smoke.monitor -> WAV (written in Python so the header is always valid)."""
    path = out_dir / "vmic_smoke_recording.wav"
    parec = await procs.start("parec[vmic]", "parec", f"--device={VMIC_SINK}.monitor",
                              *PA_FORMAT, "--latency-msec=100", "--raw", stdout=True)
    assert parec.stdout is not None
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        while chunk := await parec.stdout.read(FRAME_BYTES * 10):
            cap.vmic_meter.observe(chunk)
            wf.writeframes(chunk)
    cap.vmic_meter.flush()
    logger.info("vmic recording saved: %s (%s)", path, cap.vmic_meter.describe())
    if cap.vmic_meter.silent or cap.vmic_meter.near_silent:
        logger.warning("VMIC SILENT: nothing audible was played into %s (%s)",
                       VMIC_SINK, cap.vmic_meter.describe())


async def speak(session: Session, procs: Processes, cap: Capture, args: argparse.Namespace) -> None:
    tl = session.timeline
    await wait_for_agent_then_delay(session, args.agent_timeout, args.publish_delay)
    try:  # capture + publishing must already be running, or the start of the question is lost
        await asyncio.wait_for(cap.ready.wait(), CAPTURE_READY_TIMEOUT)
    except asyncio.TimeoutError:
        logger.warning("capture not publishing after %.0fs; playing the question anyway",
                       CAPTURE_READY_TIMEOUT)
    session.timeline.mark("question_start", f"{args.wav} -> {MEET_SINK}")
    cap.playing = True
    paplay = await procs.start("paplay", "paplay", f"--device={MEET_SINK}", str(args.wav))
    tl.mark("paplay_started", f"pid={paplay.pid}")
    await asyncio.sleep(0.3)  # let paplay connect before listing streams
    await log_pactl_async("while paplay plays", "sink-inputs", "source-outputs")
    rc = await paplay.wait()
    cap.playing, cap.played = False, True
    session.question_end_at = tl.mark("question_end", f"paplay finished rc={rc}")
    pm = cap.playback_meter
    logger.info("capture during paplay: %s", pm.describe())
    if pm.chunks == 0:
        logger.warning("CAPTURE SILENT: no frames were read from %s.monitor while paplay ran",
                       MEET_SINK)
    elif pm.silent:
        logger.warning("CAPTURE SILENT: peak is 0 for all %d frames while paplay ran", pm.chunks)
    elif not pm.heard_speech:
        logger.warning("CAPTURE QUIET: only %s while paplay ran (is the WAV itself quiet?)",
                       pm.describe())


def verdict_rows(session: Session, cap: Capture) -> list[Verdict]:
    tl = session.timeline
    asked = tl.first("question_start")
    pm = cap.playback_meter
    user = session.user_transcripts(after=asked) if asked is not None else []
    agent_text = session.agent_transcripts(after=asked) if asked is not None else []
    main = [s for s in session.tracks if s.name not in SIDE_TRACKS]
    replied = [s for s in main if s.first_audible_after_question is not None]
    side = [s for s in session.tracks if s.name in SIDE_TRACKS]
    return [
        ("capture heard speech (during paplay)", pm.heard_speech if cap.played else False,
         pm.describe() if cap.played else "paplay never ran"),
        ("user transcript received for my question", bool(user),
         repr(user[-1].text) if user else f"{len(session.transcripts)} segments total, none of ours"),
        ("agent reply text received", bool(agent_text),
         repr(" ".join(x.text for x in agent_text))[:120] if agent_text else "none after question"),
        ("agent reply audio non-silent", bool(replied),
         "; ".join(f"{s.name}: {dbfs(s.meter.peak)}" for s in main) or "no main track"),
        ("vmic_smoke_recording.wav non-silent", cap.vmic_meter.audible_chunks > 0,
         cap.vmic_meter.describe()),
        ("hold music excluded from vmic playback", all(s.skipped for s in side) if side else None,
         ", ".join(f"{s.name}: {'skipped' if s.skipped else 'PLAYED'}" for s in side)
         or "no hold-music/filler track seen"),
    ]


async def run(args: argparse.Namespace) -> None:
    require_config(args)
    for tool in ("pactl", "paplay", "parec", "pacat"):
        if shutil.which(tool) is None:
            raise SystemExit(f"'{tool}' not found (install pulseaudio-utils)")
    logger.info("PulseAudio server:\n%s", pactl("info"))  # fails fast if no server
    log_pactl("at start", "sinks", "sources", "modules")
    creds = await get_credentials(args)

    devices, procs, cap = PulseDevices(), Processes(), Capture()
    timeline = Timeline()
    room = rtc.Room()
    session = Session(room=room, timeline=timeline, out_dir=args.out_dir)
    session.sink_factory = make_sink_factory(procs, session)
    session.install()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
    try:
        devices.remove_stale()
        devices.create()
        log_pactl("after creating smoke devices", "sinks", "sources")
        session.spawn(record_vmic(procs, cap, args.out_dir))

        timeline.mark("connecting", creds["url"])
        await room.connect(creds["url"], creds["token"])
        timeline.mark("connected", f"room={room.name} identity={room.local_participant.identity}")
        session.note_existing_participants()
        if args.set_call_active:
            session.spawn(set_call_active(session))

        track = rtc.LocalAudioTrack.create_audio_track("meet-audio", source)
        pub = await room.local_participant.publish_track(
            track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        timeline.mark("published", f"meet-audio sid={pub.sid} (from {MEET_SINK}.monitor)")
        session.spawn(pump_meeting_audio(procs, source, cap, timeline, args.out_dir))
        session.spawn(speak(session, procs, cap, args))

        remaining = max(0.0, args.listen_seconds - timeline.now())
        try:
            await asyncio.wait_for(stop.wait(), timeout=remaining)
            timeline.mark("interrupted", "Ctrl-C / SIGTERM")
        except asyncio.TimeoutError:
            pass
    finally:
        timeline.mark("disconnect", "")
        await procs.stop_all()      # parec EOF lets the recorders close their WAVs cleanly
        await asyncio.sleep(0.2)
        await session.close()       # cancels capture/playback tasks before the room goes
        await room.disconnect()
        await source.aclose()
        devices.destroy()
        print_summary(session)
        print_verdict(verdict_rows(session, cap))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    args = parser.parse_args()
    setup_logging(args.verbose)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
