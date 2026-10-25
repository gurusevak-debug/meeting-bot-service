"""Where meeting recordings live on disk, and how a meeting URL maps to that place.

Layout (relative to settings.RECORDINGS_DIR):
    <meeting_key>/<meeting object_id>/<UTC start>_<bot object_id>.wav

`meeting_key` is the Meet code (e.g. "abc-defg-hij"), so every session of the same meeting
URL, and every URL variant (`?authuser=0`, trailing slash, upper case), lands in one folder.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings

MEET_CODE_RE = re.compile(r"\b([a-z]{3}-[a-z]{4}-[a-z]{3})\b")
_UNSAFE_CHARS_RE = re.compile(r"[^a-z0-9]+")
FALLBACK_SLUG_MAX = 60
RECORDING_EXTENSION = ".wav"


def meeting_storage_key(meeting_url: str) -> str:
    """Folder-safe key for a meeting URL: the Meet code, else a readable slug plus a hash."""
    parsed = urlparse(meeting_url.strip().lower())
    match = MEET_CODE_RE.search(parsed.path)
    if match:
        return match.group(1)
    # Not a standard meet.google.com/xxx-yyyy-zzz link (e.g. /lookup/...): stay unique and
    # stable by hashing the URL without its query string.
    base = f"{parsed.netloc}{parsed.path}".rstrip("/")
    slug = _UNSAFE_CHARS_RE.sub("-", base).strip("-")[:FALLBACK_SLUG_MAX] or "meeting"
    digest = hashlib.sha256(base.encode()).hexdigest()[:10]
    return f"{slug}-{digest}"


def recording_relative_path(meeting_key: str, meeting_object_id: str, bot_object_id: str,
                            started_at: datetime) -> str:
    """Path of one recording, relative to RECORDINGS_DIR (stored on the Recording row)."""
    stamp = started_at.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{meeting_key}/{meeting_object_id}/{stamp}_{bot_object_id}{RECORDING_EXTENSION}"


def recordings_root() -> Path:
    return Path(settings.RECORDINGS_DIR).resolve()


def resolve_recording_path(relative_path: str) -> Path:
    """Absolute path for a stored relative path; refuses anything outside RECORDINGS_DIR."""
    root = recordings_root()
    if Path(relative_path).is_absolute():
        raise ValueError("recording paths must be relative to RECORDINGS_DIR")
    path = (root / relative_path).resolve()
    if not path.is_relative_to(root):
        raise ValueError("recording path escapes RECORDINGS_DIR")
    return path
