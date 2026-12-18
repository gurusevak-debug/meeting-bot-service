"""Writes live speaker activity and attendance to the database (design §3.2; Req 3).

The pure decisions live in `activity_tracker.py`; this module is the Django side:

- the controller's loop calls `observe_*` (never blocking on the DB: updates go into a
  bounded in-memory queue);
- a daemon thread drains that queue every 2 s and writes `SpeakerEvent` rows with
  `bulk_create`, opens/closes `ParticipantPresence` rows and merges signal flags into
  `Meeting.flags` (Req 3.12);
- `close()` flushes, closes still-open presences as estimated and joins the thread.

Nothing here may break caption saving or recording: every public method swallows and logs
its errors (Req 3.12), and the controller wraps the calls as well.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timezone as dt_timezone

from django.db import close_old_connections, transaction

from bots.models import Bot, Meeting, Participant, ParticipantPresence, SpeakerEvent

from .activity_tracker import (
    ActivityEvent,
    ActivityTracker,
    DuplicateName,
    PresenceClose,
    PresenceOpen,
    SignalUnavailable,
    Update,
    fold,
)

logger = logging.getLogger(__name__)

# Dropping the oldest updates is better than growing without bound or blocking the loop.
QUEUE_LIMIT = 10_000
# How often the writer thread drains the queue (Req 3.12).
FLUSH_SECONDS = 2.0
# How long close() waits for the writer thread to finish its last flush.
JOIN_TIMEOUT_SECONDS = 5.0
# A batch that could not be written (a locked table, a dropped connection) is retried this
# many times before it is given up on. Evidence is worth a retry; the transcript never waits
# for it either way.
WRITE_RETRIES = 2
RETRY_SLEEP_SECONDS = 0.2


def now_ms() -> int:
    """Epoch milliseconds from the bot host's clock, like `Recording.started_at` (Req 3.13)."""
    return int(time.time() * 1000)


def _as_datetime(at_ms: int) -> datetime:
    return datetime.fromtimestamp(at_ms / 1000, tz=dt_timezone.utc)


class ActivityRecorder:
    """Captures Speaker_Events and Participant_Presence for one transcriber bot."""

    def __init__(self, meeting: Meeting, bot: Bot, tile_signal: bool = True,
                 started_at_ms: int | None = None, flush_seconds: float = FLUSH_SECONDS,
                 clock=now_ms) -> None:
        self.meeting = meeting
        self.bot = bot
        self._clock = clock
        self.tracker = ActivityTracker(bot_name=bot.name, tile_signal=tile_signal,
                                       started_at_ms=started_at_ms
                                       if started_at_ms is not None else clock())
        self._queue: deque[Update] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()      # set by close() only, so flushes stay batched
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._flush_seconds = float(flush_seconds)
        self._dropped = 0
        self._warned_full = False
        self._participants: dict[str, int] = {}     # folded name -> Participant pk
        self._open_presences: dict[str, int] = {}   # folded name -> ParticipantPresence pk
        self._flags_written: set[str] = set()
        self._duplicate_names: list[str] = []

    # ---- lifecycle ---------------------------------------------------------------------
    def start(self) -> None:
        """Start the writer thread. Never raises."""
        if self._thread is not None:
            return
        try:
            self._thread = threading.Thread(target=self._run, name=f"activity-{self.bot.object_id}",
                                            daemon=True)
            self._thread.start()
        except Exception:
            logger.exception("Bot %s: the activity writer thread could not be started; "
                             "captions and recording are unaffected", self.bot.object_id)
            self._thread = None

    def close(self) -> None:
        """Flush, close open presences as estimated (Req 3.9), stop the thread. Never raises."""
        try:
            self._enqueue(self.tracker.close(self._clock()))
        except Exception:
            logger.exception("Bot %s: closing the activity tracker failed", self.bot.object_id)
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(JOIN_TIMEOUT_SECONDS)
            if thread.is_alive():
                logger.warning("Bot %s: the activity writer did not finish within %.0f s; "
                               "some events may be missing", self.bot.object_id,
                               JOIN_TIMEOUT_SECONDS)
                return
        else:
            self._drain()          # no thread (never started, or it crashed): write inline
        if self._dropped:
            logger.warning("Bot %s: %d activity updates were dropped (queue full)",
                           self.bot.object_id, self._dropped)

    def abandon(self) -> None:
        """Stop the writer thread without writing anything more. Never raises.

        The last resort when `close()` itself failed: a capture thread that keeps writing
        after the bot has cleaned up would be a bug of its own (Req 3.12).
        """
        self._stop.set()
        self._wake.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(JOIN_TIMEOUT_SECONDS)

    # ---- the three signals -------------------------------------------------------------
    def observe_captions(self, rows: list[dict]) -> None:
        """Feed the caption rows the controller just read. Never raises."""
        self._observe(lambda at_ms: self.tracker.observe_captions(rows, at_ms), "captions")

    def observe_tiles(self, snapshot) -> None:
        """Feed one speaking-tile snapshot (`None` = unreadable). Never raises."""
        self._observe(lambda at_ms: self.tracker.observe_tiles(snapshot, at_ms), "tiles")

    def observe_people(self, reading, admission: bool = False) -> None:
        """Feed one people reading (`None` = unreadable). Never raises."""
        self._observe(lambda at_ms: self.tracker.observe_people(reading, at_ms,
                                                                admission=admission),
                      "people")

    def _observe(self, call, label: str) -> None:
        try:
            at_ms = self._clock()
            updates = list(call(at_ms))
            updates.extend(self.tracker.check_signals(at_ms))
            self._enqueue(updates)
        except Exception:
            logger.exception("Bot %s: activity capture of %s failed; captions and recording "
                             "are unaffected", self.bot.object_id, label)

    # ---- queue -------------------------------------------------------------------------
    def _enqueue(self, updates) -> None:
        if not updates:
            return
        with self._lock:
            for update in updates:
                if len(self._queue) >= QUEUE_LIMIT:
                    self._queue.popleft()          # drop the oldest (Req 3.12)
                    self._dropped += 1
                    if not self._warned_full:
                        self._warned_full = True
                        logger.warning("Bot %s: the activity queue is full (%d); dropping the "
                                       "oldest updates", self.bot.object_id, QUEUE_LIMIT)
                self._queue.append(update)

    def _take(self) -> list[Update]:
        with self._lock:
            batch, self._queue = list(self._queue), deque()
        return batch

    # ---- writer thread -----------------------------------------------------------------
    def _run(self) -> None:
        """Drain the queue every FLUSH_SECONDS until close(); then drain once more."""
        try:
            while not self._stop.is_set():
                self._wake.wait(self._flush_seconds)
                self._wake.clear()
                self._drain()
            self._drain()
        except Exception:
            logger.exception("Bot %s: the activity writer thread stopped early",
                             self.bot.object_id)
        finally:
            close_old_connections()

    def _drain(self) -> None:
        """Write one batch, retrying a few times; a batch that keeps failing is given up on.

        `_write` runs in one transaction, so a failure leaves no half-written batch in the
        database; the in-memory caches are rolled back here to match.
        """
        batch = self._take()
        if not batch:
            return
        for attempt in range(1, WRITE_RETRIES + 2):
            snapshot = self._cache_snapshot()
            try:
                close_old_connections()
                self._write(batch)
                return
            except Exception as exc:
                self._restore_cache(snapshot)
                if attempt > WRITE_RETRIES:
                    logger.exception("Bot %s: writing %d activity updates failed; they are "
                                     "lost (captions and recording are unaffected)",
                                     self.bot.object_id, len(batch))
                    return
                logger.warning("Bot %s: writing %d activity updates failed (%s); retrying",
                               self.bot.object_id, len(batch), type(exc).__name__)
                time.sleep(RETRY_SLEEP_SECONDS * attempt)

    def _cache_snapshot(self) -> tuple:
        return (dict(self._participants), dict(self._open_presences),
                set(self._flags_written), list(self._duplicate_names))

    def _restore_cache(self, snapshot: tuple) -> None:
        (self._participants, self._open_presences, self._flags_written,
         self._duplicate_names) = (dict(snapshot[0]), dict(snapshot[1]), set(snapshot[2]),
                                   list(snapshot[3]))

    def _write(self, batch: list[Update]) -> None:
        events = [u for u in batch if isinstance(u, ActivityEvent)]
        rows = [self._event_row(event) for event in events]
        with transaction.atomic():
            if rows:
                SpeakerEvent.objects.bulk_create(rows)
            for update in batch:
                if isinstance(update, PresenceOpen):
                    self._open_presence(update)
                elif isinstance(update, PresenceClose):
                    self._close_presence(update)
                elif isinstance(update, DuplicateName):
                    self._add_duplicate_name(update)
                elif isinstance(update, SignalUnavailable):
                    self._flag_signal(update)

    def _event_row(self, event: ActivityEvent) -> SpeakerEvent:
        return SpeakerEvent(meeting=self.meeting, bot=self.bot, kind=event.kind,
                            at_ms=event.at_ms, name_seen=event.name_seen[:255],
                            block_key=event.block_key, participant_id=self._participant_id(
                                event.name_seen))

    # ---- rows --------------------------------------------------------------------------
    def _participant_id(self, name_seen: str) -> int | None:
        """The Participant row captions use for this display name (Req 3.4), cached.

        Keyed by `uuid=name`, exactly like `TranscriptStore` keys caption speakers whose
        device id is their name, so events and utterances share one participant. Another
        bot of this occurrence is flagged `is_bot` (Req 3.10).
        """
        folded = fold(name_seen)
        if not folded:
            return None
        cached = self._participants.get(folded)
        if cached is not None:
            return cached
        name = name_seen.strip()[:255]
        is_bot = Bot.objects.filter(meeting_id=self.meeting.pk, name=name).exists()
        participant, _ = Participant.objects.get_or_create(
            meeting=self.meeting, uuid=name,
            defaults={"full_name": name, "is_bot": is_bot})
        self._participants[folded] = participant.pk
        return participant.pk

    def _open_presence(self, update: PresenceOpen) -> None:
        folded = fold(update.name_seen)
        if folded in self._open_presences:
            return
        participant_id = self._participant_id(update.name_seen)
        if participant_id is None:
            return
        presence = ParticipantPresence.objects.create(
            meeting=self.meeting, participant_id=participant_id, bot=self.bot,
            joined_at=_as_datetime(update.at_ms), joined_before_bot=update.joined_before_bot,
            source=update.source)
        self._open_presences[folded] = presence.pk

    def _close_presence(self, update: PresenceClose) -> None:
        presence_id = self._open_presences.pop(fold(update.name_seen), None)
        if presence_id is None:
            return
        ParticipantPresence.objects.filter(pk=presence_id, left_at__isnull=True).update(
            left_at=_as_datetime(update.at_ms), left_at_estimated=update.estimated)

    # ---- Meeting.flags -----------------------------------------------------------------
    def _add_duplicate_name(self, update: DuplicateName) -> None:
        """Req 3.5: list every display name that was shown twice at once."""
        if update.name_seen in self._duplicate_names:
            return
        self._duplicate_names.append(update.name_seen)
        logger.warning("Meeting %s: the display name %r was listed twice; speaker "
                       "attribution for it is ambiguous", self.meeting.object_id,
                       update.name_seen)
        self._merge_flag("duplicate_names", list(self._duplicate_names))

    def _flag_signal(self, update: SignalUnavailable) -> None:
        """Req 3.11: log and store `<signal>_unavailable` once; keep the other signals."""
        name = f"{update.signal}_unavailable"
        if name in self._flags_written:
            return
        self._flags_written.add(name)
        logger.warning("Meeting %s: %s (no %s signal in the first 60 s); the other signals "
                       "keep being recorded", self.meeting.object_id, name, update.signal)
        self._merge_flag(name, True)

    def _merge_flag(self, name: str, value) -> None:
        """Merge one key into Meeting.flags under a row lock (other writers keep theirs)."""
        with transaction.atomic():
            meeting = Meeting.objects.select_for_update().get(pk=self.meeting.pk)
            meeting.flags = {**(meeting.flags or {}), name: value}
            meeting.save(update_fields=["flags", "updated_at"])
        self.meeting.flags = meeting.flags
