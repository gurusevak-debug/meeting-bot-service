#!/usr/bin/env python3
"""LiveKit smoke test #1: talk to the Cygnus voice worker from a WAV file (no PulseAudio).

Flow: get a token (--token-mode cygnus|self) -> connect -> publish a mic track (silent) -> wait for the agent ->
optional --publish-delay -> stream the WAV as 48 kHz mono 10 ms frames -> --trailing-silence
of zeros (so VAD / turn detection can close the turn) -> keep listening until
--listen-seconds after connect -> disconnect -> print timeline + summary.

Every remote audio track is written to <out-dir>/<track-name>-<n>.wav.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import wave
from pathlib import Path

import numpy as np
from livekit import rtc

from common import (
    CHANNELS, SAMPLE_RATE, SAMPLES_PER_FRAME, Session, Timeline, add_common_args,
    print_summary, require_config, set_call_active, setup_logging, wait_for_agent_then_delay,
)
from tokens import get_credentials

logger = logging.getLogger("smoketest")


def load_wav_48k_mono(path: Path) -> np.ndarray:
    """Read a 16-bit PCM WAV, downmix to mono, resample to 48 kHz. Returns int16 samples."""
    with wave.open(str(path), "rb") as wf:
        rate, channels, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if width != 2:
        raise SystemExit(f"{path}: need 16-bit PCM WAV, got {width * 8}-bit. "
                         f"Convert: ffmpeg -i in.wav -ac 1 -ar 48000 -sample_fmt s16 out.wav")
    samples = np.frombuffer(raw, dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
    logger.info("WAV %s: %d Hz, %d ch, %.2fs", path, rate, channels, len(samples) / rate)
    if rate == SAMPLE_RATE:
        return samples
    resampler = rtc.AudioResampler(rate, SAMPLE_RATE, num_channels=1)
    out = [bytes(f.data) for f in resampler.push(bytearray(samples.tobytes()))]
    out += [bytes(f.data) for f in resampler.flush()]
    resampled = np.frombuffer(b"".join(out), dtype=np.int16)
    logger.info("Resampled %d Hz -> %d Hz (%d samples)", rate, SAMPLE_RATE, len(resampled))
    return resampled


async def push_samples(source: rtc.AudioSource, samples: np.ndarray) -> None:
    """Push int16 mono samples as 10 ms frames. capture_frame applies real-time backpressure."""
    for start in range(0, len(samples), SAMPLES_PER_FRAME):
        chunk = samples[start:start + SAMPLES_PER_FRAME]
        if len(chunk) < SAMPLES_PER_FRAME:
            chunk = np.pad(chunk, (0, SAMPLES_PER_FRAME - len(chunk)))
        frame = rtc.AudioFrame(chunk.tobytes(), SAMPLE_RATE, CHANNELS, SAMPLES_PER_FRAME)
        await source.capture_frame(frame)


async def speak(session: Session, source: rtc.AudioSource, samples: np.ndarray,
                args: argparse.Namespace) -> None:
    await wait_for_agent_then_delay(session, args.agent_timeout, args.publish_delay)
    tl = session.timeline
    tl.mark("question_start", f"{len(samples) / SAMPLE_RATE:.2f}s of audio")
    await push_samples(source, samples)
    await source.wait_for_playout()
    session.question_end_at = tl.mark("question_end", "")
    silence = np.zeros(int(args.trailing_silence * SAMPLE_RATE), dtype=np.int16)
    await push_samples(source, silence)
    await source.wait_for_playout()
    tl.mark("silence_end", f"{args.trailing_silence:.1f}s trailing silence sent")
    # Keep the track "live" with silence so the agent doesn't see the mic go quiet abruptly.
    keepalive = np.zeros(SAMPLES_PER_FRAME * 50, dtype=np.int16)  # 0.5 s
    while True:
        await push_samples(source, keepalive)


async def run(args: argparse.Namespace) -> None:
    require_config(args)
    samples = load_wav_48k_mono(args.wav)
    creds = await get_credentials(args)

    timeline = Timeline()
    room = rtc.Room()
    session = Session(room=room, timeline=timeline, out_dir=args.out_dir)
    session.install()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    timeline.mark("connecting", creds["url"])
    await room.connect(creds["url"], creds["token"])
    timeline.mark("connected", f"room={room.name} identity={room.local_participant.identity}")
    session.note_existing_participants()
    if args.set_call_active:
        session.spawn(set_call_active(session))

    source = rtc.AudioSource(SAMPLE_RATE, CHANNELS)
    track = rtc.LocalAudioTrack.create_audio_track("smoke-mic", source)
    pub = await room.local_participant.publish_track(
        track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
    timeline.mark("published", f"smoke-mic sid={pub.sid}")

    speaker = session.spawn(speak(session, source, samples, args))
    remaining = max(0.0, args.listen_seconds - timeline.now())
    try:
        await asyncio.wait_for(stop.wait(), timeout=remaining)
        timeline.mark("interrupted", "Ctrl-C / SIGTERM")
    except asyncio.TimeoutError:
        pass
    finally:
        timeline.mark("disconnect", "")
        await session.close()       # cancels + awaits the speaker so no frame is mid-capture
        await room.disconnect()
        await source.aclose()
        print_summary(session)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    parser.add_argument("--trailing-silence", type=float, default=8.0,
                        help="Seconds of silence sent after the question")
    args = parser.parse_args()
    setup_logging(args.verbose)
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
