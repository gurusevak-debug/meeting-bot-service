"""DB-backed job queue for post-meeting processing (Req 6; design §4). No Celery.

Claims are portable between SQLite and Postgres without `SKIP LOCKED`: select a few due
ids, then flip each with a conditional `UPDATE ... WHERE id=%s AND status='queued'`; the
first update that matches one row wins, so two workers never run the same job.

"Now" is always `timezone.now()` (called through the module so tests can patch it).
"""

from __future__ import annotations

import logging
import random
import threading
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from bots.models import Job, Meeting
from bots.transcription.redact import configured_secrets, redact

logger = logging.getLogger(__name__)

CLAIM_BATCH = 10
LAST_ERROR_MAX_CHARS = 1000
BACKOFF_BASE_SECONDS = 30
BACKOFF_CAP_SECONDS = 600


# ---- handler contract ------------------------------------------------------------------
class RetryableJobError(Exception):
    """A transient failure: retried with backoff until `max_attempts` (Req 6.6)."""


class PermanentJobError(Exception):
    """A failure retrying cannot fix (bad input, missing meeting): the job fails (Req 6.7)."""


class JobCancelled(Exception):
    """Raised by a handler that saw `ctx.cancelled()`; the worker requeues without an attempt."""


def is_retryable(exc: BaseException) -> bool:
    """Unknown exceptions are retryable: a transient bug gets 3 tries, then `failed`."""
    return not isinstance(exc, (PermanentJobError, ObjectDoesNotExist))


class JobContext:
    """What a handler gets besides the job: progress, requeue and the shutdown signal.

    `requeue()` only records the request; the worker applies it when the handler returns, and
    then neither succeeds nor fails the job.
    """

    def __init__(self, job: Job, queue: JobQueue, cancel_event: threading.Event) -> None:
        self.job = job
        self.queue = queue
        self.cancel_event = cancel_event
        self.requeue_request: tuple[float, bool] | None = None

    def progress(self, **fields: Any) -> None:
        self.queue.progress(self.job, **fields)

    def requeue(self, delay_s: float, count_attempt: bool = False) -> None:
        self.requeue_request = (float(delay_s), bool(count_attempt))

    def cancelled(self) -> bool:
        """True once the worker is shutting down; long handlers check this between steps."""
        return self.cancel_event.is_set()


JobHandler = Callable[[Job, JobContext], Any]
_HANDLERS: dict[str, JobHandler] = {}


# ---- handler registry ------------------------------------------------------------------
def register(kind: str, fn: JobHandler) -> None:
    """Register the handler for a job kind. The worker only claims registered kinds, so
    jobs of a kind with no handler yet (e.g. `transcribe_meeting` early on) just wait."""
    if kind not in Job.Kind.values:
        raise ValueError(f"Unknown job kind {kind!r}")
    _HANDLERS[kind] = fn


def unregister(kind: str) -> None:
    """Remove a handler (tests)."""
    _HANDLERS.pop(kind, None)


def handler_for(kind: str) -> JobHandler | None:
    return _HANDLERS.get(kind)


def registered_kinds() -> list[str]:
    return sorted(_HANDLERS)


# ---- pure helpers ----------------------------------------------------------------------
def backoff_seconds(attempt: int, rng: random.Random) -> float:
    """Retry delay after `attempt` failed runs: 30·2^(n-1) s, capped at 600 s, ±25% jitter."""
    base = min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * 2 ** (max(attempt, 1) - 1))
    return base * rng.uniform(0.75, 1.25)


def error_text(exc: BaseException) -> str:
    """Redact first, then truncate, so a secret across the cut can't leak a prefix."""
    return redact(str(exc), configured_secrets())[:LAST_ERROR_MAX_CHARS]


# ---- queue -----------------------------------------------------------------------------
class JobQueue:
    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng if rng is not None else random.Random()

    def enqueue(self, kind: str, meeting: Meeting | None = None, ref: str = "",
                run_after: datetime | None = None, payload: dict | None = None,
                max_attempts: int = 3) -> Job:
        """Queue a job, or return the queued/running one with the same (kind, meeting, ref)."""
        existing = self._active(kind, meeting, ref)
        if existing is not None:
            return existing
        try:
            # Savepoint: an IntegrityError must not poison a surrounding transaction.
            with transaction.atomic():
                return Job.objects.create(
                    kind=kind, meeting=meeting, ref=ref, status=Job.Status.QUEUED,
                    run_after=run_after or timezone.now(), payload=payload or {},
                    max_attempts=max_attempts)
        except IntegrityError:
            # Lost a race on `one_active_job`: the winner's row is the job.
            existing = self._active(kind, meeting, ref)
            if existing is None:
                raise
            return existing

    @staticmethod
    def _active(kind: str, meeting: Meeting | None, ref: str) -> Job | None:
        # Also the explicit dedup for meeting=None, which the unique index can't cover.
        return (Job.objects.filter(kind=kind, meeting=meeting, ref=ref,
                                   status__in=Job.ACTIVE_STATUSES)
                .order_by("id").first())

    def claim(self, worker_id: str, kinds: Iterable[str]) -> Job | None:
        """Claim the next due job of one of `kinds`, or None."""
        kinds = list(kinds)
        if not kinds:
            return None
        now = timezone.now()
        due_ids = list(Job.objects.filter(status=Job.Status.QUEUED, run_after__lte=now,
                                          kind__in=kinds)
                       .order_by("run_after", "id").values_list("id", flat=True)[:CLAIM_BATCH])
        for job_id in due_ids:
            won = Job.objects.filter(pk=job_id, status=Job.Status.QUEUED).update(
                status=Job.Status.RUNNING, worker_id=worker_id[:64], started_at=now,
                heartbeat_at=now)
            if won == 1:
                return Job.objects.get(pk=job_id)
        return None

    def heartbeat(self, job_ids: Iterable[int]) -> None:
        Job.objects.filter(pk__in=list(job_ids), status=Job.Status.RUNNING).update(
            heartbeat_at=timezone.now())

    def progress(self, job: Job, **fields: Any) -> None:
        job.progress = {**(job.progress or {}), **fields}
        Job.objects.filter(pk=job.pk).update(progress=job.progress)

    def succeed(self, job: Job, result: dict | None = None) -> None:
        self._set(job, status=Job.Status.DONE, result=result or {},
                  finished_at=timezone.now())

    def fail(self, job: Job, exc: BaseException, retryable: bool) -> None:
        """Count the attempt; retry with backoff if allowed, otherwise mark failed."""
        now = timezone.now()
        attempts = job.attempts + 1
        fields: dict[str, Any] = {"attempts": attempts, "last_error": error_text(exc)}
        if retryable and attempts < job.max_attempts:
            fields.update(status=Job.Status.QUEUED,
                          run_after=now + timedelta(seconds=backoff_seconds(attempts, self.rng)))
        else:
            fields.update(status=Job.Status.FAILED, finished_at=now)
        self._set(job, **fields)
        logger.warning("Job %s %s (attempt %d/%d): %s", job.pk, fields["status"], attempts,
                       job.max_attempts, fields["last_error"][:200])

    def requeue(self, job: Job, delay_s: float, count_attempt: bool) -> None:
        """Put a job back (shutdown, waiting on a recording, ...)."""
        self._set(job, status=Job.Status.QUEUED,
                  run_after=timezone.now() + timedelta(seconds=delay_s),
                  attempts=job.attempts + (1 if count_attempt else 0))

    def release_stale(self, now: datetime) -> int:
        """Return running jobs whose worker stopped heartbeating to the queue (Req 6.5)."""
        cutoff = now - timedelta(seconds=settings.TRANSCRIPT_JOB_STALE_SECONDS)
        released = (Job.objects.filter(status=Job.Status.RUNNING)
                    .filter(Q(heartbeat_at__lt=cutoff) | Q(heartbeat_at__isnull=True))
                    .update(status=Job.Status.QUEUED, run_after=now))
        if released:
            logger.warning("Released %d stale running job(s)", released)
        return released

    @staticmethod
    def _set(job: Job, **fields: Any) -> None:
        for name, value in fields.items():
            setattr(job, name, value)
        Job.objects.filter(pk=job.pk).update(**fields)
