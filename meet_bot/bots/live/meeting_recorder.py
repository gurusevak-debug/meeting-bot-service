"""Records a PulseAudio monitor source (the meeting audio Chrome plays) into a WAV file.

No Django here. `parec` writes raw 16-bit mono PCM to a pipe; a daemon thread copies it into
the file with the stdlib `wave` writer. `wave` re-patches the RIFF header after every chunk
when the frame count isn't known up front, so the file stays playable up to the last chunk
even if the bot process is killed without a clean stop.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import threading
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

SAMPLE_WIDTH_BYTES = 2      # s16le
CHANNELS = 1
CHUNK_MS = 100              # how much audio each read/write handles (and the max loss on a kill)
STOP_TIMEOUT_SECONDS = 3.0


@dataclass(frozen=True)
class RecordingResult:
    duration_ms: int
    size_bytes: int         # file size on disk, header included


class MeetingRecorder:
    """One recording: start() once, stop() once (stop is safe to call again)."""

    def __init__(self, monitor: str, path: Path, sample_rate: int = 16000,
                 popen: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be greater than 0")
        self.monitor = monitor
        self.path = Path(path)
        self.sample_rate = sample_rate
        self._popen = popen
        self._proc: subprocess.Popen | None = None
        self._wav: wave.Wave_write | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._pcm_bytes = 0
        self._result: RecordingResult | None = None

    @property
    def chunk_bytes(self) -> int:
        return self.sample_rate * SAMPLE_WIDTH_BYTES * CHANNELS * CHUNK_MS // 1000

    def command(self) -> list[str]:
        # --latency-msec: without it parec's default fragment holds ~2 s of audio, which
        # arrives late and is lost when parec is stopped (measured: 168 ms kept of 3 s).
        return ["parec", f"--device={self.monitor}", "--format=s16le",
                f"--rate={self.sample_rate}", f"--channels={CHANNELS}",
                f"--latency-msec={CHUNK_MS}"]

    def start(self) -> None:
        """Open the WAV file and start parec. Raises if either fails (nothing left running)."""
        if shutil.which("parec") is None:
            raise RuntimeError("'parec' is not installed (need PulseAudio tools: pulseaudio-utils).")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        wav = wave.open(str(self.path), "wb")
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH_BYTES)
        wav.setframerate(self.sample_rate)
        wav.writeframes(b"")            # write a valid (empty) header right away
        try:
            self._proc = self._popen(self.command(), stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        except OSError:
            wav.close()
            raise
        self._wav = wav
        self._thread = threading.Thread(target=self._pump, name=f"recorder:{self.path.name}",
                                        daemon=True)
        self._thread.start()
        logger.info("Recording %s -> %s (%s Hz mono)", self.monitor, self.path, self.sample_rate)

    def _pump(self) -> None:
        """Copy parec's stdout into the WAV until EOF (parec stopped or died)."""
        assert self._proc is not None and self._proc.stdout is not None and self._wav is not None
        frame = SAMPLE_WIDTH_BYTES * CHANNELS
        try:
            while True:
                data = self._proc.stdout.read(self.chunk_bytes)
                if not data:
                    break
                data = data[: len(data) - len(data) % frame]   # whole samples only
                if data:
                    self._wav.writeframes(data)
                    self._pcm_bytes += len(data)
        except (OSError, ValueError) as exc:
            if not self._stopping.is_set():
                logger.warning("Recorder %s: reading parec failed: %s", self.path.name, exc)
        if not self._stopping.is_set():
            logger.warning("Recorder %s: parec ended unexpectedly; the recording stops here",
                           self.path.name)

    def stop(self) -> RecordingResult:
        """Stop parec, finish the file and return its length. Never raises."""
        if self._result is not None:
            return self._result
        self._stopping.set()
        self._terminate()
        if self._thread is not None:
            self._thread.join(timeout=STOP_TIMEOUT_SECONDS)
            if self._thread.is_alive():
                logger.warning("Recorder %s: copy thread did not finish in time", self.path.name)
        if self._wav is not None:
            try:
                self._wav.close()
            except (OSError, wave.Error) as exc:
                logger.warning("Recorder %s: closing the file failed: %s", self.path.name, exc)
        frames = self._pcm_bytes // (SAMPLE_WIDTH_BYTES * CHANNELS)
        size = self.path.stat().st_size if self.path.exists() else 0
        self._result = RecordingResult(duration_ms=frames * 1000 // self.sample_rate,
                                       size_bytes=size)
        logger.info("Recording %s stopped: %s ms, %s bytes", self.path.name,
                    self._result.duration_ms, self._result.size_bytes)
        return self._result

    def _terminate(self) -> None:
        """SIGTERM parec; SIGKILL it if it ignores that."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("Recorder %s: parec ignored SIGTERM; killing", self.path.name)
            proc.kill()
            proc.wait()
        except ProcessLookupError:
            pass
