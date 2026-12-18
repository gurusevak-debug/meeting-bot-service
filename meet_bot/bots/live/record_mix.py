"""Recording mix for a speaking transcriber: meeting audio + the bot's own voice (Req 4.8, 4.9).

No Django here. Chrome plays the meeting into `meet_out_<id>`; the LiveKit bridge's pacat
and Talk_In play what the bot says into `vmic_<id>`. Neither monitor alone has both sides of
the conversation, so this module builds one more null sink and feeds it with two loopbacks:

    pactl load-module module-null-sink sink_name=rec_mix_<id>
    pactl load-module module-loopback source=meet_out_<id>.monitor sink=rec_mix_<id> latency_msec=30
    pactl load-module module-loopback source=vmic_<id>.monitor    sink=rec_mix_<id> latency_msec=30

The recorder then reads `rec_mix_<id>.monitor`. Both loopbacks use the same latency, so the
two sides stay aligned (drift over long meetings is unverified, see design §2.2).
"""

from __future__ import annotations

import logging
import subprocess

from bots.livekit_bridge.pulse import pactl, require_tool

logger = logging.getLogger(__name__)

LOOPBACK_LATENCY_MSEC = 30


def record_mix_sink_name(bot_object_id: str) -> str:
    return f"rec_mix_{bot_object_id}"


class RecordMix:
    """rec_mix_<id> null sink fed by two loopbacks; the recorder reads rec_mix_<id>.monitor.

    `create()` never raises: on any failure it unloads whatever it loaded, logs the reason
    and returns the capture monitor, so the caller records the meeting audio only (Req 4.9).
    `remove()` never raises and is safe to call more than once.
    """

    def __init__(self, bot_object_id: str) -> None:
        self.sink_name = record_mix_sink_name(bot_object_id)
        self.monitor = f"{self.sink_name}.monitor"
        self._module_ids: list[str] = []      # load order: sink, then the loopbacks
        self.active = False

    @property
    def includes_bot_audio(self) -> bool:
        """True while the mix is loaded, i.e. the recording has the bot's voice in it."""
        return self.active

    def create(self, capture_monitor: str, vmic_monitor: str) -> str:
        """Load the mix and return the monitor to record (the capture monitor on failure)."""
        if self.active:
            return self.monitor
        try:
            require_tool("pactl")
            self._load("module-null-sink", f"sink_name={self.sink_name}",
                       f"sink_properties=device.description={self.sink_name}")
            for source in (capture_monitor, vmic_monitor):
                self._load("module-loopback", f"source={source}", f"sink={self.sink_name}",
                           f"latency_msec={LOOPBACK_LATENCY_MSEC}")
        except (subprocess.CalledProcessError, OSError, RuntimeError, ValueError) as exc:
            logger.warning("Recording mix %s could not be created (%s); recording the meeting "
                           "audio only", self.sink_name, _reason(exc))
            self.remove()
            return capture_monitor
        self.active = True
        logger.info("Recording mix %s created (modules %s)", self.sink_name,
                    ", ".join(self._module_ids))
        return self.monitor

    def remove(self) -> None:
        """Unload the loopbacks, then the sink. Never raises; idempotent."""
        module_ids, self._module_ids = self._module_ids, []
        self.active = False
        for module_id in reversed(module_ids):
            try:
                result = subprocess.run(["pactl", "unload-module", module_id],
                                        capture_output=True, text=True)
                if result.returncode != 0:
                    logger.warning("unload-module %s (%s) failed: %s", module_id,
                                   self.sink_name, (result.stderr or "").strip())
            except OSError as exc:
                logger.warning("unload-module %s (%s) failed: %s", module_id,
                               self.sink_name, exc)
        if module_ids:
            logger.info("Recording mix %s removed", self.sink_name)

    def _load(self, *args: str) -> None:
        module_id = pactl("load-module", *args).strip()
        if not module_id.isdigit():
            raise ValueError(f"unexpected load-module output {module_id!r}")
        self._module_ids.append(module_id)


def _reason(exc: BaseException) -> str:
    """A short, log-safe failure reason (pactl's stderr carries no secrets)."""
    if isinstance(exc, subprocess.CalledProcessError):
        return (exc.stderr or "").strip() or f"pactl exited {exc.returncode}"
    return str(exc) or type(exc).__name__
