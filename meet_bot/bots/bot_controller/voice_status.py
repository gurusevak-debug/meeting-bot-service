"""Voice_Status persistence: the LiveKit bridge state in ``Bot.settings['voice']``.

Two threads in one bot process write ``Bot.settings``: the controller (``live``/``talk``)
and the bridge (``voice``, via VoiceStatusWriter). ``merge_bot_setting`` does a locked
read-modify-write of one top-level key so neither clobbers the other. Nothing outside the
bot process writes ``Bot.settings`` (the API only reads it), so a process-local lock is
enough on both SQLite and Postgres.
"""

from __future__ import annotations

import logging
import queue
import threading
import time

from django.db import DatabaseError, close_old_connections, connection
from django.utils import timezone

from bots.models import Bot

logger = logging.getLogger(__name__)

_SETTINGS_LOCK = threading.Lock()

# Bounded retry keeps the worst case (3 attempts, 0.05 + 0.1 s backoff) well under the 2 s
# Voice_Status budget of Req 6.8.
_WRITE_ATTEMPTS = 3
_RETRY_DELAY_SECONDS = 0.05

# Sentinel telling the writer thread to exit once everything queued before it is written.
_STOP = object()


def merge_bot_setting(bot_pk: int, key: str, value: dict) -> dict:
    """Read-modify-write one top-level key of Bot.settings, serialized per process.

    Reads the current JSON from the DB under the lock, so it never clobbers keys written
    by another thread. Returns the merged dict.
    """
    with _SETTINGS_LOCK:
        current = Bot.objects.filter(pk=bot_pk).values_list("settings", flat=True).first() or {}
        merged = {**current, key: value}
        Bot.objects.filter(pk=bot_pk).update(settings=merged, updated_at=timezone.now())
        return merged


class VoiceStatusWriter:
    """Queues bridge state changes and writes them to Bot.settings['voice'] on its own thread.

    publish() is non-blocking, safe from the asyncio thread, and ORM-free
    (avoids SynchronousOnlyOperation). The writer thread calls close_old_connections()
    before each write and logs, without re-raising, any DB failure (Req 6.13).
    """

    def __init__(self, bot_pk: int, bot_object_id: str) -> None:
        self.bot_pk = bot_pk
        self.bot_object_id = bot_object_id
        # Latest published state, set synchronously so the controller can check for a
        # terminal state at shutdown without reading the DB.
        self.last_state: str | None = None
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the writer thread (idempotent)."""
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name=f"voice-status-{self.bot_object_id}", daemon=True
        )
        self._thread.start()

    def publish(self, state: str, last_error: str = "") -> None:
        """Queue a Voice_Status write. No ORM access, never blocks."""
        self.last_state = state
        status = {
            "state": state,
            "last_error": last_error,
            "updated_at": timezone.now().isoformat(),
        }
        self._queue.put(status)

    def close(self, timeout: float = 2.0) -> None:
        """Drain the queue, then stop the writer thread (waits at most ``timeout``)."""
        thread = self._thread
        if thread is None:
            return
        self._thread = None
        self._queue.put(_STOP)
        thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "Voice status writer for bot %s did not finish within %.1fs",
                self.bot_object_id, timeout,
            )

    def _run(self) -> None:
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    return
                self._write(item)
        finally:
            # This thread owns its own DB connection; release it on exit.
            connection.close()

    def _write(self, status: dict) -> None:
        """Write one status, retrying briefly on DB errors (e.g. SQLite table locks).

        Every failed attempt logs a WARNING naming the bot and state (Req 6.13); the
        writer never raises, so the bridge and transcript pipeline are unaffected.
        """
        for attempt in range(1, _WRITE_ATTEMPTS + 1):
            close_old_connections()
            try:
                # Looked up on the module at call time so tests can patch it.
                merge_bot_setting(self.bot_pk, "voice", status)
                return
            except DatabaseError as exc:
                logger.warning(
                    "Could not write voice status %r for bot %s (attempt %d/%d): %s",
                    status["state"], self.bot_object_id, attempt, _WRITE_ATTEMPTS, exc,
                )
                if attempt < _WRITE_ATTEMPTS:
                    time.sleep(_RETRY_DELAY_SECONDS * attempt)
