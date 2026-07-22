# Task Tracker — P6.5-fix: real screen rendering + ngrok for HTTPS

Small follow-up to P6.5, same structure: **What** / **Why** / **Do this** / **You should see**,
with **Timeline** per step. Two independent fixes — do them in either order, but Fix A first is
recommended since it doesn't depend on networking changes.

---

## Fix A — Make the canvas actually show the screen (not just "frame N")

**Timeline: 3 min – 5 min (reading)**

### Why the canvas was black

This is exactly what the code comment in P6.5.4 warned about: the bytes arriving over
`live_ws_url` are the **VNC/RFB protocol** — a binary format for describing screen updates
(handshakes, rectangles, pixel encodings) — not plain image pixels. Our placeholder JS just
counted messages and drew text; it never attempted to decode them. To see the actual screen we
need noVNC's real client code (`RFB` class), which knows how to speak that protocol. Good news:
`/usr/share/novnc/core/rfb.js` is already installed on this machine (from Task 7) — we just
need to serve it and use it.

### [x] A.1 — Serve noVNC's JS files as Django static files
**Timeline: 4 min – 6 min**

**Do this:** in `meet_bot/meet_bot/settings.py`, find:
```python
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'   # collectstatic gathers everything here
```
Add ONE line right after it:
```python
STATICFILES_DIRS = [
    ("novnc", "/usr/share/novnc"),   # exposes noVNC's JS at /static/novnc/...
]
```
Re-run collectstatic:
```bash
venv/bin/python meet_bot/manage.py collectstatic --noinput
```
**You should see:** the output mentions many more files copied than before (noVNC's JS/CSS).
Confirm one file exists:
```bash
ls meet_bot/staticfiles/novnc/core/rfb.js
```

---

### [x] A.1.5 — Fix a real bug: the gateway must connect to websockify's `/websockify` path
**Timeline: 3 min – 6 min**

**Why (this is the actual cause of "connects then goes silent"):** `websockify` (used by
`ScreenStreamer` for the live pipeline) only speaks websocket on the path `/websockify` — not
the bare root. Confirmed directly: connecting without a path silently relays exactly ONE
message and then stalls; connecting with `/websockify` streams continuously. Our gateway's
internal connection (`consumers.py`) was missing this path — this is the concrete bug behind
the disconnect you saw, both on `ws://localhost` and through ngrok.

**Do this:** in `meet_bot/bots/consumers.py`, find:
```python
        await self.accept()
        # Open the SECOND, internal connection to the bot's own server.
        self._upstream = await ws_connect(f"ws://127.0.0.1:{internal_port}")
        self._relay_task = self._start_relay_from_upstream()
```
Replace with:
```python
        await self.accept()
        # Open the SECOND, internal connection to the bot's own server.
        #
        # IMPORTANT: websockify (the "live" pipeline) only speaks websocket on the path
        # "/websockify" — connecting to the bare root silently proxies exactly one message
        # and then stalls. AudioInjector's plain server (the "talk" pipeline) doesn't care
        # about the path, so using "/websockify" unconditionally here is safe for both.
        self._upstream = await ws_connect(f"ws://127.0.0.1:{internal_port}/websockify")
        self._relay_task = self._start_relay_from_upstream()
```

**You should see:** `manage.py check` and `manage.py test bots` still pass.

**Second half of the story — why it STILL looked stuck even with this fix alone:** the RFB/VNC
protocol is a real back-and-forth handshake (server sends its version → client MUST reply →
server sends security options → client MUST pick one → ...). Until the BROWSER side is running
real noVNC (which replies automatically), nothing after the first handshake byte will arrive —
that's exactly what A.2 (which you already have `[x]`) fixes on the browser side. Both halves
are needed together: this path fix (server-to-server), and real noVNC replying (browser-side).

---

### [x] A.2 — Replace the placeholder canvas code with real noVNC
**Timeline: 10 min – 18 min**

**Why:** swap the "frame counter" JS for noVNC's actual `RFB` client, pointed at our gateway.

**Do this:** in `meet_bot/bots/templates/bots/session.html`, find this whole block:
```html
    // ---- Live screen: connect and show that data is arriving. ----
    // NOTE: this draws a placeholder frame indicator, not a real decoded VNC image.
    // Decoding the noVNC/RFB protocol into pixels needs the noVNC JS library — a clean
    // follow-up once this basic page is working end-to-end (see task.md's stretch note).
    const liveLog = document.getElementById("live-log");
    const canvas = document.getElementById("screen");
    const ctx = canvas.getContext("2d");
    let frameCount = 0;

    function connectLive() {
      const ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://")
                                + location.host + LIVE_WS_URL);
      ws.binaryType = "arraybuffer";
      ws.onopen = () => { liveLog.textContent = "Live connection open — receiving data..."; };
      ws.onmessage = () => {
        frameCount += 1;
        ctx.fillStyle = "#222";
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.fillStyle = "#0f0";
        ctx.fillText("Receiving live data (frame " + frameCount + ")", 20, 30);
      };
      ws.onerror = () => { liveLog.textContent = "Live connection error."; };
      ws.onclose = () => { liveLog.textContent = "Live connection closed."; };
    }
    connectLive();
```
Replace it with:
```html
    // ---- Live screen: real noVNC client, decoding the actual VNC/RFB protocol. ----
    const liveLog = document.getElementById("live-log");

    function connectLive() {
      const url = (location.protocol === "https:" ? "wss://" : "ws://")
                  + location.host + LIVE_WS_URL;
      // RFB replaces our <canvas> with its own canvas inside #screen-container.
      const rfb = new RFB(document.getElementById("screen-container"), url);
      rfb.addEventListener("connect", () => { liveLog.textContent = "Connected — showing live screen."; });
      rfb.addEventListener("disconnect", () => { liveLog.textContent = "Live connection closed."; });
      rfb.addEventListener("credentialsrequired", () => { liveLog.textContent = "Server asked for a VNC password (unexpected — check x11vnc -nopw is still set)."; });
      rfb.scaleViewport = true;
    }
    connectLive();
```
Now update the HTML above the script — find:
```html
  <h3>Live screen</h3>
  <canvas id="screen" width="640" height="360" style="border:1px solid #999; background:#000;"></canvas>
  <p id="live-log" style="color:#555;"></p>
```
Replace with:
```html
  <h3>Live screen</h3>
  <div id="screen-container" style="width:640px; height:360px; border:1px solid #999; background:#000;"></div>
  <p id="live-log" style="color:#555;"></p>
```
Finally, add the noVNC module import — find the opening `<script>` tag:
```html
  <script>
```
Replace it with (imports the real RFB class as a JS module, BEFORE our own code runs):
```html
  <script type="module">
    import RFB from "/static/novnc/core/rfb.js";
```
And make sure the closing of the file still has a matching `</script>` — no other changes
needed there, since we only changed the OPENING tag to `type="module"` (required because
noVNC's files use `import`/`export`).

**You should see:** file saved (verified live in A.3).

---

### [~] A.3 — Try it live
**Timeline: 8 min – 12 min**

**Do this:** rebuild/restart same as before (`docker compose up --build`, or Daphne directly if
testing locally), start a bot, open its `session_url`, admit the bot.

**You should see:** the actual Google Meet screen rendered inside the page — not a black box,
not "frame N" text — a real, live, scaled screenshot-like view that updates as the meeting
does. This is the same picture you'd have seen through Task 7's original `viewer_url`, now
reachable through the P6 gateway on one domain.

---

## Fix B — Use ngrok instead of the self-signed certificate

**Timeline: 3 min – 5 min (reading)**

### Why this is a legitimate shortcut (with one caveat)

Your reasoning is sound: browsers refuse microphone access (`getUserMedia`) on `https://`
pages with an UNTRUSTED certificate warning still pending, and ngrok gives you a REAL,
browser-trusted HTTPS URL instantly, no cert-clicking-through needed. **ngrok v3 (which you
have — confirmed `3.39.9`) does support websockets over its HTTPS tunnels**, so this works for
both the JSON API and the `wss://` live/talk gateway — not just plain HTTP.

**The one caveat:** ngrok replaces Traefik for this test, not works alongside it. Traefik and
ngrok would both try to terminate TLS on their own domain/cert; running them together adds
complexity for no benefit while testing locally. So for this fix, point ngrok **directly at
Daphne** (port 8000), running OUTSIDE Docker Compose — simplest path to a real HTTPS URL.
(Traefik/Compose remain exactly as built for when you deploy to a real server later; this is a
parallel, local-testing-only path via ngrok.)

### [x] B.1 — Allow ngrok's domain through Django's host/CSRF checks
**Timeline: 3 min – 5 min**

**Why:** ngrok gives you a random subdomain like `abcd1234.ngrok-free.app` each time (unless
you have a paid reserved domain) — Django's `ALLOWED_HOSTS`/`CSRF_TRUSTED_ORIGINS` need to
allow it, or every request gets rejected with a 400 "DisallowedHost" error.

**Do this:** open your `.env` and update (or add) these two lines:
```
ALLOWED_HOSTS=localhost,127.0.0.1,.ngrok-free.app
CSRF_TRUSTED_ORIGINS=https://localhost,https://*.ngrok-free.app
```
(The leading `.` in `ALLOWED_HOSTS` and the `*.` in `CSRF_TRUSTED_ORIGINS` both mean "any
subdomain" — since ngrok's free tier gives you a NEW random subdomain each run.)

**You should see:** file saved. (No restart needed yet — Daphne reads `.env` at startup, so
this takes effect the next time you start it, in B.3.)

---

### [~] B.2 — Run Daphne directly on your host (not through Compose/Traefik)
**Timeline: 3 min – 5 min**

**Why:** ngrok needs ONE plain-HTTP port on your machine to forward to — Daphne on 8000 is the
simplest, most direct target.

**Do this:** make sure Postgres is reachable (either `docker compose up -d db` if you're using
that, or leave `DATABASE_URL` unset in `.env` to fall back to local SQLite for this quick test).
Then:
```bash
cd meet_bot
../venv/bin/daphne -b 127.0.0.1 -p 8000 meet_bot.asgi:application
```
**You should see:** Daphne's startup lines, same as in P6.6. Leave this running in this
terminal.

---

### [ ] B.3 — Start ngrok pointed at port 8000
**Timeline: 3 min – 5 min**

**Do this** (in a NEW terminal):
```bash
ngrok http 8000
```
**You should see:** a screen showing a `Forwarding` line like:
```
Forwarding    https://abcd1234.ngrok-free.app -> http://localhost:8000
```
That `https://abcd1234.ngrok-free.app` URL is now a REAL, trusted HTTPS address for your local
app — no certificate warnings, no `-k`/`verify=False` needed anywhere. Keep this terminal open
too (closing it stops the tunnel).

---

### [ ] B.4 — Use the ngrok URL everywhere instead of `https://localhost`
**Timeline: 5 min – 10 min**

**Do this:** repeat your `join` call, but against the ngrok URL:
```bash
curl -X POST https://abcd1234.ngrok-free.app/api/bots/join/ \
  -H "Authorization: Token YOUR_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"meeting_url":"https://meet.google.com/your-code","name":"Ngrok Bot","max_seconds":300}' \
  | python3 -m json.tool
```
Notice: no `-k` flag needed now (real cert). Open the returned `session_url` — but replace its
LEADING PART with the ngrok domain, since the API returns a relative-looking path built from
whatever host Django thinks it's on; e.g. if it returns
`/api/bots/bot_xxx/session/?token=...`, open:
```
https://abcd1234.ngrok-free.app/api/bots/bot_xxx/session/?token=...
```

**You should see:** the page loads with a padlock (trusted HTTPS, courtesy of ngrok), the live
screen renders (thanks to Fix A), and clicking **Start talking** — this time the browser should
grant microphone access WITHOUT any "not secure" blocking, because ngrok's certificate is fully
trusted.

---

## Completion checklist
- [ ] noVNC JS served via `STATICFILES_DIRS` + `collectstatic`.
- [ ] `session.html` uses the real `RFB` client instead of the placeholder canvas.
- [ ] Live screen renders an actual image, not a black box with frame text.
- [ ] `.env` allows ngrok's domain in `ALLOWED_HOSTS`/`CSRF_TRUSTED_ORIGINS`.
- [ ] Daphne running locally + `ngrok http 8000` gives a trusted HTTPS URL.
- [ ] Talk button gets microphone permission through the ngrok URL with no security warning.

Once both are checked, P6.5 is genuinely, fully done — real rendering AND a trusted-HTTPS path
for local testing. The Traefik/self-signed-cert setup from P5 remains the right approach for an
actual deployed server (ngrok is a *local testing convenience*, not a deployment strategy) —
when you deploy for real, you'll use a real domain + Let's Encrypt through the SAME Traefik
config already built, exactly as P5's guide noted.

---

### If you get stuck
- `Failed to load module script` in the browser console → the noVNC JS files aren't being
  served; confirm `STATICFILES_DIRS` was added and `collectstatic` re-run, and that you rebuilt
  the Docker image if testing there.
- `credentialsrequired` event fires → x11vnc is unexpectedly asking for a password; confirm
  `ScreenStreamer` still passes `-nopw` (Task 7 code, unchanged by this task).
- ngrok says "ERR_NGROK_...": free-tier session/rate limits — restart `ngrok http 8000` to get
  a fresh URL, or check `ngrok config check` for account setup issues.
- `DisallowedHost` error still appears → double check the EXACT ngrok domain suffix matches
  what's in `ALLOWED_HOSTS` (free-tier uses `.ngrok-free.app`; a paid/custom domain would differ
  — adjust the `.env` pattern to match what `ngrok http` actually printed).

---

## Fix C — WebSocket connects then instantly disconnects (`WSCONNECT` → `WSDISCONNECT`)

**Timeline: 5 min – 10 min (reading + verifying)**

### What it means
If the app log shows `WSCONNECTING` → `WSCONNECT` → `WSDISCONNECT` with nothing useful, and the
browser says the socket dropped right after connecting, it means: the gateway ACCEPTED your
browser, then tried to open its internal connection to the bot's own live/talk server and
**that failed** — the bot's internal websockify/audio server wasn't reachable at that moment.

### The code fix (already applied)
`consumers.py` now connects to the bot's internal server BEFORE accepting the browser, and if
that fails it closes cleanly with **code 4502** and logs a clear one-liner like:
```
Bot bot_xxx: could not reach its internal 'live' server on port NNNNN (...). The bot may
have ended, not been admitted yet, or failed to start.
```
So instead of a mysterious drop, you'll now see EXACTLY what's wrong in the app terminal.

### [ ] C.1 — Verify WHY the bot's internal server was unreachable
**Timeline: 5 min – 10 min**

Almost always it's a **lifecycle/timing** issue, not code. Check, in order:

1. **Is the bot still running?** Its live/talk servers only exist while the bot process is
   alive. Check its state:
   ```bash
   curl -sk https://YOUR-NGROK/api/bots/<object_id>/ | python3 -m json.tool
   ```
   If `state` is `ended` or `failed`, the bot is gone — its ports are dead (that's the 4502).
   Start a fresh bot and open its session URL **while it's still running** (before
   `max_seconds` elapses).

2. **Did you admit it, and is it actually IN the meeting?** The screen/audio servers start
   right after the bot clicks "join", but the bot must be admitted for there to be anything
   meaningful to watch. Check the bot's own log:
   ```bash
   cat /tmp/meetbot_<object_id>.log
   ```
   Look for lines like `x11vnc started ...` / `websockify started ...` (live) and
   `Audio-in websocket listening ...` (talk). If those are missing, the streamer never
   started — read the log for the earlier error (Chrome/Xvfb/join failure).

3. **Open the session page SOON after joining.** A common trip-up: the bot's `max_seconds`
   expired (default 300 = 5 min) before you opened the page, so it already left and cleaned up.
   Use a bigger `--max-seconds` while testing, and open the session URL promptly.

**You should see:** once you open the session URL of a bot whose log shows the streamer running
and whose `state` is `joined`, the live screen renders (no 4502, no instant disconnect).

### If it STILL 4502s with a bot that's confirmed running
- Confirm Daphne and the bot process are on the SAME machine (the gateway dials
  `127.0.0.1:<port>` — that only works if the bot runs on the same host, which it does when you
  started it via the API on this machine). In a multi-machine future (Phase D / P7), the
  gateway would need the bot's real host, not `127.0.0.1` — noted for later.
- Grep the bot log for the exact `ws_port` and check something is listening:
  `curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:<ws_port>/` (anything other than a
  connection error means the port is alive).
- Totally stuck? Hand this file to a small model: "Do subtask A.X / B.X exactly as written," or
  paste me the error.
