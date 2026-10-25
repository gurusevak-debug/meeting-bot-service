"""PulseAudio helpers shared by the LiveKit bridge and scripts/livekit_smoketest (no Django).

- pactl() / log_pactl(): run pactl and log `pactl list short <kind>` snapshots.
- NullSink: one module-null-sink (same module args as bots/live/audio_inject.py). Its
  "<name>.monitor" source is what parec captures.
- ManagedProcesses: asyncio child processes with every stderr line and exit code logged.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import subprocess

logger = logging.getLogger(__name__)


def require_tool(tool: str) -> None:
    if shutil.which(tool) is None:
        raise RuntimeError(f"'{tool}' is not installed (need PulseAudio tools: pulseaudio-utils).")


def pactl(*args: str) -> str:
    return subprocess.run(["pactl", *args], capture_output=True, text=True, check=True).stdout.strip()


def log_pactl(title: str, *kinds: str, log: logging.Logger | None = None) -> None:
    """Log `pactl list short <kind>` for each kind (sinks, sources, modules, sink-inputs, ...)."""
    for kind in kinds:
        try:
            out = pactl("list", "short", kind) or "(none)"
        except (subprocess.CalledProcessError, OSError) as exc:
            out = f"(pactl failed: {exc})"
        (log or logger).info("pactl list short %s [%s]:\n%s", kind, title, out)


async def log_pactl_async(title: str, *kinds: str, log: logging.Logger | None = None) -> None:
    """Same as log_pactl, off the event loop so audio pumping isn't paused."""
    await asyncio.to_thread(log_pactl, title, *kinds, log=log)


class NullSink:
    """A PulseAudio null sink. Create before the producer (e.g. Chrome) starts; always remove."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.monitor = f"{name}.monitor"
        self.module_id: str | None = None

    def create(self) -> None:
        require_tool("pactl")
        self.module_id = pactl("load-module", "module-null-sink", f"sink_name={self.name}",
                               f"sink_properties=device.description={self.name}")
        logger.info("Null sink %s created (module %s)", self.name, self.module_id)

    def remove(self) -> None:
        """Unload the module. Safe to call more than once; never raises."""
        if self.module_id is None:
            return
        try:
            result = subprocess.run(["pactl", "unload-module", self.module_id],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                logger.warning("unload-module %s (%s) failed: %s",
                               self.module_id, self.name, result.stderr.strip())
            else:
                logger.info("Null sink %s removed (module %s)", self.name, self.module_id)
        except OSError as exc:
            logger.warning("unload-module %s (%s) failed: %s", self.module_id, self.name, exc)
        self.module_id = None


class ManagedProcesses:
    """Starts child processes, logs every stderr line and every exit code, stops them all."""

    def __init__(self, log: logging.Logger | None = None) -> None:
        self.procs: list[tuple[str, asyncio.subprocess.Process]] = []
        self._watchers: set[asyncio.Task] = set()
        self._stopping = False
        self._stopped_pids: set[int] = set()   # stopped individually via stop_one()
        self._log = log or logger

    @property
    def stopping(self) -> bool:
        """True once stop_all() began, so EOFs/exit codes after that are expected."""
        return self._stopping

    async def start(self, label: str, *cmd: str, stdin: bool = False,
                    stdout: bool = False) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE if stdin else None,
            stdout=asyncio.subprocess.PIPE if stdout else None,
            stderr=asyncio.subprocess.PIPE)
        self.procs.append((label, proc))
        self._log.info("started %s (pid %s): %s", label, proc.pid, " ".join(cmd))
        for coro in (self._log_stderr(label, proc), self._log_exit(label, proc)):
            task = asyncio.create_task(coro)
            self._watchers.add(task)
            task.add_done_callback(self._watchers.discard)
        return proc

    async def _log_stderr(self, label: str, proc: asyncio.subprocess.Process) -> None:
        if proc.stderr is None:
            return
        async for line in proc.stderr:
            self._log.warning("%s stderr: %s", label, line.decode(errors="replace").rstrip())

    async def _log_exit(self, label: str, proc: asyncio.subprocess.Process) -> None:
        rc = await proc.wait()
        if self._stopping or proc.pid in self._stopped_pids:
            self._log.info("%s (pid %s) exited rc=%s (stopped by us)", label, proc.pid, rc)
        elif rc == 0:
            self._log.info("%s (pid %s) exited rc=0", label, proc.pid)
        else:
            self._log.warning("%s (pid %s) exited UNEXPECTEDLY rc=%s", label, proc.pid, rc)

    async def stop_one(self, proc: asyncio.subprocess.Process) -> None:
        """Stop one child (e.g. the pacat of an unsubscribed track); its exit is expected."""
        label = next((lbl for lbl, p in self.procs if p is proc), "process")
        self._stopped_pids.add(proc.pid)
        await self._terminate(label, proc)
        self.procs = [(lbl, p) for lbl, p in self.procs if p is not proc]

    async def stop_all(self) -> None:
        self._stopping = True
        for label, proc in reversed(self.procs):
            await self._terminate(label, proc)
        # Let the watchers print the last stderr lines and exit codes.
        if self._watchers:
            await asyncio.wait(self._watchers, timeout=2)
        self.procs.clear()

    async def _terminate(self, label: str, proc: asyncio.subprocess.Process) -> None:
        """Close stdin, SIGTERM, and SIGKILL after 3 s if it ignores that."""
        if proc.returncode is not None:
            return
        if proc.stdin and not proc.stdin.is_closing():
            proc.stdin.close()
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=3)
        except asyncio.TimeoutError:
            self._log.warning("%s (pid %s) ignored SIGTERM; killing", label, proc.pid)
            proc.kill()
            await proc.wait()
