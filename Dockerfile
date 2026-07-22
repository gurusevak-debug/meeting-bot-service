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
    pulseaudio pulseaudio-utils \
    libnss3 libgbm1 libasound2 \
    && rm -rf /var/lib/apt/lists/*

# 2) Google Chrome (stable). Selenium Manager will fetch the matching chromedriver at runtime.
RUN wget -q -O /tmp/chrome.deb \
      https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb \
    && apt-get update && apt-get install -y /tmp/chrome.deb \
    && rm -f /tmp/chrome.deb && rm -rf /var/lib/apt/lists/*

# 3) Python dependencies (copied first so this layer is cached when only code changes).
COPY requirements.txt /app/requirements.txt
RUN pip3 install --no-cache-dir -r /app/requirements.txt

# 4) The app code and the entrypoint script.
COPY meet_bot /app/meet_bot
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# 5) Run as a non-root user (PulseAudio and Chrome behave better; safer too).
RUN useradd -m -u 1000 app && chown -R app:app /app
USER app

EXPOSE 8000
ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
# Default command: the web server (the join API). Override to run a single CLI bot.
# CMD ["python3", "/app/meet_bot/manage.py", "runserver", "0.0.0.0:8000"]

CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "meet_bot.asgi:application"]
