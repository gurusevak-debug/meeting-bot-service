import logging
import shutil
import subprocess
import threading

from websockets.sync.server import serve

logger = logging.getLogger(__name__)


def _require(tool: str) -> None:
    """Fail clearly if a needed PulseAudio tool is missing."""
    if shutil.which(tool) is None:
        raise RuntimeError(f"'{tool}' is not installed (need PulseAudio tools).")


class AudioInjector:
    """
    Lets a user talk INTO the meeting from their browser microphone.

    browser mic --(PCM over websocket)--> this server --> pacat --> null sink
    Chrome reads the sink's .monitor as its mic --> participants hear you.

    SECURITY: the websocket binds to localhost with no auth (prototype). Do not expose it.
    """

    def __init__(self, sink_name: str, ws_port: int, host: str = "127.0.0.1",
                 rate: int = 16000, channels: int = 1) -> None:
        self.sink_name = sink_name                 # our virtual mic (a null sink)
        self.monitor = f"{sink_name}.monitor"      # what Chrome will use as its microphone
        self.ws_port = ws_port                     # browser connects here
        self.host = host
        self.rate = rate                           # audio sample rate (Hz)
        self.channels = channels
        self._module_id: str | None = None         # PulseAudio module id (to unload later)
        self._pacat: subprocess.Popen | None = None
        self._server = None
        self._thread: threading.Thread | None = None

    # ---- 1) the virtual mic: must exist BEFORE Chrome starts -------------
    def create_mic(self) -> None:
        _require("pactl")
        result = subprocess.run(
            ["pactl", "load-module", "module-null-sink",
             f"sink_name={self.sink_name}",
             f"sink_properties=device.description={self.sink_name}"],
            capture_output=True, text=True, check=True,
        )
        self._module_id = result.stdout.strip()   # e.g. "42"; needed to remove it later
        logger.info("Virtual mic created: %s (module %s)", self.sink_name, self._module_id)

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
        """Stop the server, stop pacat, and remove the virtual mic. Safe to call once."""
        if self._server is not None:
            self._server.shutdown()
            self._server = None
        if self._pacat is not None:
            try:
                if self._pacat.stdin:
                    self._pacat.stdin.close()
            except Exception:
                pass
            self._pacat.terminate()
            try:
                self._pacat.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._pacat.kill()
            self._pacat = None
        if self._module_id is not None:
            subprocess.run(["pactl", "unload-module", self._module_id])
            self._module_id = None
        logger.info("Audio injector stopped and virtual mic removed")