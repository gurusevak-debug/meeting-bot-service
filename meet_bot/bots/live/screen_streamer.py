import logging
import os
import shutil
import socket
import subprocess

logger = logging.getLogger(__name__)

# Folder that holds noVNC's web files (vnc.html). Change if step 7.1 showed a different path.
NOVNC_WEB_DIR = "/usr/share/novnc"


def find_free_ports(count: int = 1) -> list[int]:
    """
    Return `count` distinct free TCP ports on localhost.

    We open sockets on port 0 (the OS picks a free port), remember the numbers, and keep
    all sockets open until we've chosen them all so the OS won't hand out the same port
    twice. There's still a tiny race window before we actually bind them, which is fine for
    a prototype. This lets many bots run at once without picking clashing ports.
    """
    sockets = []
    ports = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            sockets.append(s)
    finally:
        for s in sockets:
            s.close()
    return ports


class ScreenStreamer:
    """
    Streams one bot's virtual screen (Xvfb) to a web browser.

    Pipeline: Xvfb :N  ->  x11vnc (VNC server on vnc_port)  ->  websockify (websocket + web page)
    Browser opens http://host:ws_port/vnc.html and watches live.

    SECURITY: binds to localhost only and uses NO password. Prototype-only tooling —
    do NOT expose these ports publicly without adding authentication.
    """

    def __init__(self, display_number: int, vnc_port: int, ws_port: int,
                 host: str = "127.0.0.1", novnc_web_dir: str = NOVNC_WEB_DIR) -> None:
        self.display_number = display_number      # which Xvfb screen to share (e.g. 3)
        self.vnc_port = vnc_port                   # TCP port x11vnc serves VNC on
        self.ws_port = ws_port                     # port the browser connects to
        self.host = host
        self.novnc_web_dir = novnc_web_dir
        self._x11vnc: subprocess.Popen | None = None       # handle to the x11vnc process
        self._websockify: subprocess.Popen | None = None   # handle to the websockify process

    @property
    def viewer_url(self) -> str:
        """The URL you open in a browser to watch the bot's screen."""
        return (f"http://{self.host}:{self.ws_port}/vnc.html"
                f"?host={self.host}&port={self.ws_port}&autoconnect=true")

    def start(self) -> None:
        """Launch x11vnc and websockify as background processes."""
        self._require_tools()

        # x11vnc refuses to run if it thinks the session is Wayland ("Wayland display
        # server detected ... Exiting."). Our Xvfb screen is plain X11, so we hand x11vnc
        # a cleaned environment: force DISPLAY to our Xvfb screen and drop Wayland hints.
        x11vnc_env = {**os.environ, "DISPLAY": f":{self.display_number}"}
        for var in ("WAYLAND_DISPLAY", "XDG_SESSION_TYPE"):
            x11vnc_env.pop(var, None)

        # 1) x11vnc: share the Xvfb screen as a VNC server, localhost-only, no password.
        self._x11vnc = subprocess.Popen([
            "x11vnc",
            "-display", f":{self.display_number}",  # the screen to capture
            "-rfbport", str(self.vnc_port),         # serve VNC on this TCP port
            "-localhost",                           # only accept local connections (safety)
            "-nopw",                                # prototype: no password (documented risk)
            "-forever",                             # keep running after a viewer disconnects
            "-shared",                              # allow more than one viewer at a time
            "-quiet",
        ], env=x11vnc_env)
        logger.info("x11vnc started (display :%s, port %s)", self.display_number, self.vnc_port)

        # 2) websockify: bridge VNC -> websocket AND serve the noVNC web page (vnc.html).
        self._websockify = subprocess.Popen([
            "websockify",
            "--web", self.novnc_web_dir,             # serve vnc.html from here
            f"{self.host}:{self.ws_port}",           # listen here for the browser
            f"localhost:{self.vnc_port}",            # forward to x11vnc here
        ])
        logger.info("websockify started (%s:%s -> localhost:%s)",
                    self.host, self.ws_port, self.vnc_port)

    def stop(self) -> None:
        """Politely stop both processes (kill them if they don't stop quickly)."""
        for name, proc in (("websockify", self._websockify), ("x11vnc", self._x11vnc)):
            if proc and proc.poll() is None:   # poll() is None means "still running"
                proc.terminate()               # ask it to stop (SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()                # force stop if it ignored terminate
                logger.info("%s stopped", name)
        self._websockify = None
        self._x11vnc = None

    def _require_tools(self) -> None:
        """Fail with a clear message if the tools from step 7.1 are missing."""
        for tool in ("x11vnc", "websockify"):
            if shutil.which(tool) is None:
                raise RuntimeError(
                    f"'{tool}' is not installed. Run: sudo apt install -y x11vnc novnc websockify"
                )