"""PulseAudio helpers shared by the LiveKit bridge and scripts/livekit_smoketest (no Django).

- pactl() / log_pactl(): run pactl and log `pactl list short <kind>` snapshots.
- NullSink: one module-null-sink (same module args as bots/live/audio_inject.py). Its
  "<name>.monitor" source is what parec captures.
- ManagedProcesses: asyncio child processes with every stderr line and exit code logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def require_tool(tool: str) -> None:
    if shutil.which(tool) is None:
        raise RuntimeError(f"'{tool}' is not installed (need PulseAudio tools: pulseaudio-utils).")


# How long to wait for a daemon we just started to accept connections.
SERVER_START_TIMEOUT_SECONDS = 8.0
SERVER_POLL_SECONDS = 0.25
# `--exit-idle-time=-1` so it never idles out, `--disallow-exit` so a client cannot end it.
# Both matter in a container: the daemon outlives every bot, and the bots come and go.
DAEMON_ARGS = ("--daemonize=yes", "--exit-idle-time=-1", "--disallow-exit=yes")


def server_ready() -> bool:
    """True when a PulseAudio daemon answers (`pactl info`)."""
    if shutil.which("pactl") is None:
        return False
    try:
        return subprocess.run(["pactl", "info"], capture_output=True,
                              text=True).returncode == 0
    except OSError:
        return False


def runtime_dir() -> Path:
    """Where PulseAudio keeps its socket and pid file for this user."""
    base = os.environ.get("PULSE_RUNTIME_PATH")
    if base:
        return Path(base)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "pulse"
    return Path(f"/run/user/{os.getuid()}/pulse")


def _pid_is_alive(pid: int) -> bool:
    """A zombie counts as dead: it cannot serve audio, but it still owns its pid."""
    try:
        status = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    fields = status.rpartition(")")[2].split()
    return bool(fields) and fields[0] != "Z"


def clear_stale_state() -> list[str]:
    """Remove a dead daemon's pid file and socket; returns what was removed.

    This is the trap that turned one dead daemon into a permanently broken container: when
    PulseAudio dies its pid file stays behind, and because the container's PID 1 does not
    reap children the dead process lingers as a zombie - so the pid still "exists" and
    every `pulseaudio` start refuses with "Daemon startup failed". Only ever called when no
    daemon answers `pactl info`.
    """
    removed: list[str] = []
    directory = runtime_dir()
    pid_file = directory / "pid"
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        pid = None
    if pid is not None and _pid_is_alive(pid):
        logger.warning("PulseAudio pid %s is alive but not answering; leaving its state "
                       "alone", pid)
        return removed
    for name in ("pid", "native"):
        path = directory / name
        try:
            if path.exists():
                path.unlink()
                removed.append(str(path))
        except OSError as exc:
            logger.warning("Stale PulseAudio file %s could not be removed: %s", path, exc)
    if removed:
        logger.warning("Removed stale PulseAudio state: %s", ", ".join(removed))
    return removed


def ensure_server(timeout_s: float = SERVER_START_TIMEOUT_SECONDS) -> bool:
    """Make sure a PulseAudio daemon is running; start one if it is not. Never raises.

    Every sink this module and `live/audio_inject.py` create needs a live daemon. In a
    container the daemon is started by `docker-entrypoint.sh`, but it can die (a crash, an
    OOM kill, a stray `pulseaudio --kill`), and then every later bot would silently lose its
    microphone, its capture sink and its recording - and Chrome's media stack wedges on a
    dead PulseAudio, so the bot never even gets into the meeting. Starting it here makes one
    bot run independent of how (or whether) the daemon was started.
    """
    if server_ready():
        return True
    if shutil.which("pulseaudio") is None:
        logger.error("PulseAudio is not running and the `pulseaudio` daemon is not "
                     "installed; audio (mic, recording, voice) is unavailable")
        return False
    logger.warning("PulseAudio is not running; starting a daemon")
    try:
        # Graceful first (clears its own state), then remove whatever a crash left behind.
        subprocess.run(["pulseaudio", "--kill"], capture_output=True, text=True)
        clear_stale_state()
        result = subprocess.run(["pulseaudio", *DAEMON_ARGS], capture_output=True,
                                text=True)
    except OSError as exc:
        logger.error("PulseAudio could not be started: %s", exc)
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if server_ready():
            logger.info("PulseAudio is running again")
            return True
        time.sleep(SERVER_POLL_SECONDS)
    logger.error("PulseAudio did not come up within %.0fs (exit %s): %s", timeout_s,
                 result.returncode, (result.stderr or "").strip()[:200])
    return False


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
        ensure_server()          # a dead daemon would fail every sink (and wedge Chrome)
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
