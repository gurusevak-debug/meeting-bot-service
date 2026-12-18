import logging
import shutil
import subprocess
import threading

from websockets.sync.server import serve

from bots.livekit_bridge.pulse import ensure_server

logger = logging.getLogger(__name__)


def _require(tool: str) -> None:
    """Fail clearly if a needed PulseAudio tool is missing."""
    if shutil.which(tool) is None:
        raise RuntimeError(f"'{tool}' is not installed (need PulseAudio tools).")


class AudioInjector:
    """
    Lets a user talk INTO the meeting from their browser microphone.

    browser mic --(PCM over websocket)--> this server --> pacat --> null sink
    Chrome reads a REMAPPED (non-".monitor") clone of the sink's monitor as its mic
    --> participants hear you.

    Why the remap: Chromium on Linux deliberately refuses to list or open PulseAudio
    sources named "*.monitor" as microphones (this is intentional upstream behavior,
    not a bug in our setup — see https://bugs.chromium.org/p/chromium/issues/detail?id=931749).
    A plain null-sink's only source IS named "<sink>.monitor", so Chrome's own
    `navigator.mediaDevices.enumerateDevices()` returns an empty audioinput list and
    `getUserMedia({audio:true})` fails with `NotFoundError`, even though PulseAudio
    itself is completely healthy. `module-remap-source` clones the monitor into a
    second source with a normal (non-monitor) name, which Chrome then enumerates and
    can open normally. Confirmed live: after loading this module, a previously-empty
    `enumerateDevices()` audioinput list showed our clone, and `getUserMedia` succeeded.

    SECURITY: the websocket binds to localhost with no auth (prototype). Do not expose it.
    """

    def __init__(self, sink_name: str, ws_port: int, host: str = "127.0.0.1",
                 rate: int = 16000, channels: int = 1) -> None:
        self.sink_name = sink_name                 # our virtual mic (a null sink)
        self.monitor = f"{sink_name}.monitor"      # the sink's raw monitor (Chrome won't use this)
        self.mic_source = f"{sink_name}_mic"       # non-monitor clone -- THIS is what Chrome uses
        self.ws_port = ws_port                     # browser connects here
        self.host = host
        self.rate = rate                           # audio sample rate (Hz)
        self.channels = channels
        self._module_id: str | None = None         # null-sink module id (to unload later)
        self._remap_module_id: str | None = None   # remap-source module id (to unload later)
        self._pacat: subprocess.Popen | None = None
        self._server = None
        self._thread: threading.Thread | None = None

    # ---- 1) the virtual mic: must exist BEFORE Chrome starts -------------
    def create_mic(self) -> None:
        _require("pactl")
        # The daemon must be up before any module is loaded: without it the mic, the
        # capture sink and the recording all fail, and Chrome's media stack wedges.
        ensure_server()
        result = subprocess.run(
            ["pactl", "load-module", "module-null-sink",
             f"sink_name={self.sink_name}",
             f"sink_properties=device.description={self.sink_name}"],
            capture_output=True, text=True, check=True,
        )
        self._module_id = result.stdout.strip()   # e.g. "42"; needed to remove it later
        logger.info("Virtual mic created: %s (module %s)", self.sink_name, self._module_id)

        # Clone the monitor into a non-monitor-named source so Chrome will list/open it
        # (see the class docstring for why this is required, not optional).
        remap_result = subprocess.run(
            ["pactl", "load-module", "module-remap-source",
             f"master={self.monitor}",
             f"source_name={self.mic_source}",
             "source_properties=device.description=Virtual_Microphone"],
            capture_output=True, text=True, check=True,
        )
        self._remap_module_id = remap_result.stdout.strip()
        logger.info("Chrome-visible mic source ready: %s (module %s)",
                    self.mic_source, self._remap_module_id)

    # ---- 2) the audio server: start AFTER the bot has joined ------------
    def start_server(self) -> None:
        _require("pacat")
        # Long-lived pacat: plays whatever we write to its stdin INTO our sink.
        self._pacat = subprocess.Popen(
            ["pacat", "--playback", f"--device={self.sink_name}",
             "--format=s16le", f"--rate={self.rate}", f"--channels={self.channels}",
             "--latency-msec=100"],
            stdin=subprocess.PIPE,
        )
        # Websocket server on a background thread; each audio chunk -> pacat stdin.
        self._server = serve(self._handle_connection, self.host, self.ws_port)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        logger.info("Audio-in websocket listening on %s:%s", self.host, self.ws_port)

    def _handle_connection(self, connection) -> None:
        """For each binary audio chunk from the browser, write it into pacat's stdin."""
        for message in connection:
            if isinstance(message, (bytes, bytearray)) and self._pacat and self._pacat.stdin:
                try:
                    self._pacat.stdin.write(message)
                    self._pacat.stdin.flush()
                except (BrokenPipeError, ValueError):
                    break  # pacat went away; stop this connection

    def stop(self) -> None:
        """Stop the server and pacat, then unload the virtual mic modules.

        Each step is guarded so a failure never skips the module unloads (Req 5.10, 5.12).
        Safe to call more than once.
        """
        if self._server is not None:
            server, self._server = self._server, None
            try:
                server.shutdown()
            except Exception:
                logger.exception("Audio-in websocket for %s did not shut down cleanly",
                                 self.sink_name)
        if self._pacat is not None:
            pacat, self._pacat = self._pacat, None
            try:
                self._stop_pacat(pacat)
            except OSError as exc:
                logger.warning("Stopping pacat for %s failed: %s", self.sink_name, exc)
        # Remap source first: it reads from the null sink's monitor.
        if self._remap_module_id is not None:
            module_id, self._remap_module_id = self._remap_module_id, None
            self._unload(module_id, self.mic_source)
        if self._module_id is not None:
            module_id, self._module_id = self._module_id, None
            self._unload(module_id, self.sink_name)
        logger.info("Audio injector stopped and virtual mic removed")

    @staticmethod
    def _stop_pacat(pacat: subprocess.Popen) -> None:
        if pacat.stdin:
            try:
                pacat.stdin.close()
            except (OSError, ValueError):
                pass   # pipe already broken / closed: pacat is going away anyway
        pacat.terminate()
        try:
            pacat.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pacat.kill()

    @staticmethod
    def _unload(module_id: str, name: str) -> None:
        """Unload one PulseAudio module; never raises, WARNING (id + name) on failure."""
        try:
            result = subprocess.run(["pactl", "unload-module", module_id],
                                    capture_output=True, text=True)
        except OSError as exc:
            logger.warning("unload-module %s (%s) failed: %s", module_id, name, exc)
            return
        if result.returncode != 0:
            logger.warning("unload-module %s (%s) failed: %s", module_id, name,
                           (result.stderr or "").strip())