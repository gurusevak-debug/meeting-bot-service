"""Put the Django project dir on sys.path so the smoke scripts can import the Django-free
shared modules in bots/livekit_bridge/ (levels, pulse, tokens) without starting Django.

Looked up in order: $MEETBOT_DJANGO_DIR, <repo>/meet_bot (running from a checkout),
/app/meet_bot (inside the bot's Docker image).
"""

import os
import sys
from pathlib import Path

_CANDIDATES = [os.getenv("MEETBOT_DJANGO_DIR", ""),
               str(Path(__file__).resolve().parents[2] / "meet_bot"),
               "/app/meet_bot"]

for _candidate in _CANDIDATES:
    if _candidate and (Path(_candidate) / "bots" / "livekit_bridge").is_dir():
        if _candidate not in sys.path:
            sys.path.insert(0, _candidate)
        break
else:
    raise SystemExit("Cannot find meet_bot/bots/livekit_bridge. Run from a repo checkout, inside "
                     "the bot image (/app/meet_bot), or set MEETBOT_DJANGO_DIR.")
