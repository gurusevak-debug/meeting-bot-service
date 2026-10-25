"""PulseAudio pieces for smoke_pulse.py, built on the bot's shared helpers
(bots/livekit_bridge/pulse.py: pactl, log_pactl, NullSink, ManagedProcesses).

Smoke-test device layout (module args mirror meet_bot/bots/live/audio_inject.py):
  meet_out_smoke  null sink, stands in for Chrome's speaker (the bot uses meet_out_<id>)
  vmic_smoke      null sink, stands in for the bot's vmic_<id>
  vmic_smoke_mic  remapped, non-".monitor" source Chrome would open
"""

from __future__ import annotations

import logging
import subprocess

import _repo_path  # noqa: F401  (makes bots.livekit_bridge importable)
from bots.livekit_bridge.pulse import (  # noqa: F401  (re-exported for smoke_pulse.py)
    ManagedProcesses as Processes, NullSink, log_pactl, log_pactl_async, pactl,
)

logger = logging.getLogger("smoketest")

MEET_SINK = "meet_out_smoke"
VMIC_SINK = "vmic_smoke"
VMIC_SOURCE = "vmic_smoke_mic"
OUR_MODULE_MARKERS = (f"sink_name={MEET_SINK}", f"sink_name={VMIC_SINK}",
                      f"source_name={VMIC_SOURCE}")


class PulseDevices:
    """The three smoke-test modules: two null sinks plus the vmic remap source."""

    def __init__(self) -> None:
        self.sinks = [NullSink(MEET_SINK), NullSink(VMIC_SINK)]
        self.remap_module_id: str | None = None

    def remove_stale(self) -> None:
        for line in pactl("list", "short", "modules").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and any(m in parts[2] for m in OUR_MODULE_MARKERS):
                logger.warning("Unloading leftover module %s (%s %s)", parts[0], parts[1], parts[2])
                subprocess.run(["pactl", "unload-module", parts[0]], check=False)

    def create(self) -> None:
        for sink in self.sinks:
            sink.create()
        self.remap_module_id = pactl("load-module", "module-remap-source",
                                     f"master={VMIC_SINK}.monitor", f"source_name={VMIC_SOURCE}",
                                     "source_properties=device.description=Virtual_Microphone")
        logger.info("PulseAudio modules loaded: %s",
                    ", ".join([s.module_id for s in self.sinks] + [self.remap_module_id]))

    def destroy(self) -> None:
        if self.remap_module_id is not None:
            subprocess.run(["pactl", "unload-module", self.remap_module_id], check=False)
            self.remap_module_id = None
        for sink in reversed(self.sinks):
            sink.remove()
