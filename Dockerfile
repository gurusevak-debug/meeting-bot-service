FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
WORKDIR /app/meet_bot

# 1) System packages: Python, Chrome's runtime libs, the virtual screen (Xvfb),
#    the live-view stack (x11vnc + websockify + noVNC), and audio (PulseAudio).
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip \
    wget ca-certificates gnupg unzip \
    xvfb x11-xkb-utils xfonts-base fonts-liberation libvulkan1 xdg-utils \
    x11vnc novnc websockify \
    pulseaudio pulseaudio-utils libasound2-plugins alsa-utils \
    libnss3 libgbm1 libasound2 \
    && rm -rf /var/lib/apt/lists/*

# 2) Google Chrome (stable). Selenium Manager will fetch the matching chromedriver at runtime.
RUN wget -q -O /tmp/chrome.deb \
      https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get update && apt-get install -y /tmp/chrome.deb \
    && rm -f /tmp/chrome.deb && rm -rf /var/lib/apt/lists/*

# 2.5) Point ALSA at PulseAudio system-wide, so Chrome's ALSA device list includes
#      our PulseAudio virtual microphone instead of finding zero devices.
RUN printf 'pcm.!default {\n  type pulse\n}\nctl.!default {\n  type pulse\n}\n' \
      > /etc/asound.conf

# 2.55) PulseAudio must never exit on its own. The daemon outlives every bot, and bots are
#       started minutes or hours after the container. A daemon that idles out (the upstream
#       default is 20 s) takes the virtual mic, the capture sink, the recording AND - because
#       Chrome's media stack wedges on a dead PulseAudio - the bot's ability to get into the
#       meeting at all. This sets the default for *any* daemon in this image, including one
#       autospawned by a client; `docker-entrypoint.sh` also passes the flags explicitly.
RUN printf 'exit-idle-time = -1\nflat-volumes = no\n' >> /etc/pulse/daemon.conf

# 2.6) Chrome policy: explicitly allow audio capture. Without this, Chrome's WebRTC
#      layer can silently never open a capture stream from our virtual mic even
#      though PulseAudio and the permission auto-accept flag are both already working
#      (confirmed via `pactl list source-outputs` staying empty despite Chrome being
#      connected to PulseAudio). This is a STATIC policy file — no code/flag changes.
RUN mkdir -p /etc/opt/chrome/policies/managed && \
    printf '{\n  "AudioCaptureAllowed": true\n}\n' \
      > /etc/opt/chrome/policies/managed/audio_capture.json

# 3) Python dependencies (copied first so this layer is cached when only code changes).
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt

# 4) The app code and the entrypoint script.
COPY meet_bot /app/meet_bot
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 5) Run as a non-root user (PulseAudio and Chrome behave better; safer too).
#    The recordings folder must exist (owned by app) before the named volume is mounted
#    on it, or Docker creates it root-owned and the bot cannot write WAV files.
RUN useradd -m -u 1000 app && mkdir -p /app/meet_bot/recordings && chown -R app:app /app
USER app

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# Default command: the web server (the join API). Override to run a single CLI bot.
# CMD ["python3", "/app/meet_bot/manage.py", "runserver", "0.0.0.0:8000"]

CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "meet_bot.asgi:application"]

# Make PulseAudio's address available to every process, including
# `docker compose exec` sessions (not just the entrypoint's own shell).
ENV XDG_RUNTIME_DIR=/tmp/pulse-runtime
ENV PULSE_SERVER=unix:/tmp/pulse-runtime/pulse/native