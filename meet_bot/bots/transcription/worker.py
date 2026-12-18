"""Transcript_Worker: runs DB-queued post-processing jobs (Req 6.4, 6.8, 6.9; design §4, §13).

One process = one `TranscriptWorker.run()`:

1. validate `TranscriptSettings` → exit code 2 on problems, jobs stay `queued` (Req 16.4);
2. wait for unapplied migrations (the app container runs `migrate`) → exit code 3 after
   `TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS`, so Compose restarts it (§13);
3. loop: sweep at start and every `TRANSCRIPT_RECOVERY_INTERVAL_SECONDS`, reap finished
   handlers, claim while running < `TRANSCRIPT_WORKER_CONCURRENCY` (Req 6.8);
4. a heartbeat thread stamps running jobs every 15 s (Req 6.4 asks for ≤30 s);
5. SIGTERM/SIGINT: stop claiming, set the cancel event, wait up to 7 s, then requeue what is
   still running without counting an attempt and exit (Req 6.9, "within 10 s").

Handlers run in daemon threads, so an abandoned handler (a provider call in flight at
shutdown) can't keep the process alive; the worker never records its outcome. Every job
status change happens on the main loop thread, from the handler's recorded outcome.
"""

from __future__ import annotations

import importlib
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from bots.models import Job
from bots.transcription.config import TranscriptSettings
from bots.transcription.jobs import (JobCancelled, JobContext, JobQueue, PermanentJobError,
                                     handler_for, is_retryable, registered_kinds)

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG = 2
EXIT_MIGRATIONS = 3

HEARTBEAT_SECONDS = 15.0
POLL_SECONDS = 1.0
SHUTDOWN_GRACE_SECONDS = 7.0       # + ≤1 s poll + ≤1 s heartbeat join stays under 10 s
MIGRATION_POLL_SECONDS = 5.0

# Importing these registers their job handlers. Missing modules (built in later tasks) are
# skipped, so their kinds simply stay queued.
DEFAULT_HANDLER_MODULES: tuple[str, ...] = ("bots.transcription.sweeper",
                                            "bots.transcription.pipeline",
                                            "bots.transcription.translate",
                                            "bots.transcription.webhooks",
                                            "bots.transcription.turn_check")
SWEEPER_MODULE = "bots.transcription.sweeper"


# ---- defaults for the injectable hooks -------------------------------------------------
def pending_migrations() -> list:
    """Unapplied migrations; an unreachable DB counts as pending (Compose start order)."""
    try:
        executor = MigrationExecutor(connections[DEFAULT_DB_ALIAS])
        return executor.migration_plan(executor.loader.graph.leaf_nodes())
    except DatabaseError as exc:
        logger.warning("Database not ready for the migration check: %s", type(exc).__name__)
        return [("database", "unavailable")]


def _import_optional(module: str) -> Any | None:
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise          # the module exists but one of its imports is broken
        return None


def default_sweep(now: datetime) -> None:
    """Release stale jobs, then run `bots.transcription.sweeper.sweep(now)` if it exists.
    Each step has its own try/except so one broken step can't skip the others."""
    try:
        JobQueue().release_stale(now)
    except Exception:
        logger.exception("Sweep step release_stale failed")
    try:
        module = _import_optional(SWEEPER_MODULE)
    except Exception:
        logger.exception("Could not import %s", SWEEPER_MODULE)
        return
    sweep = getattr(module, "sweep", None) if module is not None else None
    if callable(sweep):
        try:
            sweep(now)
        except Exception:
            logger.exception("Sweeper failed")


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


# ---- worker ----------------------------------------------------------------------------
@dataclass
class _Running:
    job: Job
    ctx: JobContext
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: Exception | None = None


class TranscriptWorker:
    def __init__(self, config: TranscriptSettings, *, queue: JobQueue | None = None,
                 worker_id: str | None = None,
                 sweep: Callable[[datetime], None] | None = None,
                 migration_check: Callable[[], list] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] | None = None,
                 handler_modules: Iterable[str] = DEFAULT_HANDLER_MODULES,
                 poll_seconds: float = POLL_SECONDS,
                 heartbeat_seconds: float = HEARTBEAT_SECONDS,
                 shutdown_grace_seconds: float = SHUTDOWN_GRACE_SECONDS) -> None:
        self.config = config
        self.queue = queue or JobQueue()
        self.worker_id = worker_id or default_worker_id()
        self.sweep = sweep or default_sweep
        self.migration_check = migration_check or pending_migrations
        self.clock = clock                    # monotonic: migration deadline, sweep interval
        self._stop = threading.Event()
        self.sleep = sleep or self._stop.wait  # a stop request cuts the migration wait short
        self.handler_modules = tuple(handler_modules)
        self.poll_seconds = poll_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.shutdown_grace_seconds = shutdown_grace_seconds
        self.finished_count = 0               # jobs whose outcome was recorded (tests, logs)
        self._wake = threading.Event()        # a handler finished, or stop was requested
        self._cancel = threading.Event()      # handlers see it as ctx.cancelled()
        self._heartbeat_stop = threading.Event()
        self._running: dict[int, _Running] = {}
        self._lock = threading.Lock()         # guards _running against the heartbeat thread
        self._next_sweep: float | None = None
        self._stop_signal: int | None = None

    # ---- control -------------------------------------------------------------------
    def request_stop(self) -> None:
        """Stop claiming and shut down (also used by tests instead of a real signal)."""
        self._stop.set()
        self._wake.set()

    def handle_signal(self, signum: int, frame: Any) -> None:
        """SIGTERM/SIGINT handler. Only sets events: logging here could deadlock."""
        self._stop_signal = signum
        self.request_stop()

    # ---- main ----------------------------------------------------------------------
    def run(self) -> int:
        problems = self.config.problems()
        if problems:
            for problem in problems:
                logger.error("Transcript worker cannot start: %s", problem)
            return EXIT_CONFIG
        ready = self._wait_for_migrations()
        if ready is None:
            return EXIT_OK                     # stopped while waiting
        if not ready:
            return EXIT_MIGRATIONS
        self._load_handlers()
        logger.info("Transcript worker %s started (concurrency %s, kinds %s)", self.worker_id,
                    self.config.worker_concurrency, ", ".join(registered_kinds()) or "none")
        heartbeat = threading.Thread(target=self._heartbeat_loop, daemon=True,
                                     name="transcript-worker-heartbeat")
        heartbeat.start()
        try:
            while not self._stop.is_set():
                self._maybe_sweep()
                self._reap()
                self._claim()
                self._wake.wait(self.poll_seconds)
                self._wake.clear()
        finally:
            logger.info("Transcript worker %s stopping (signal %s)", self.worker_id,
                        self._stop_signal)
            self._shutdown()
            self._heartbeat_stop.set()
            heartbeat.join(1.0)
        return EXIT_OK

    def _wait_for_migrations(self) -> bool | None:
        """True when none are pending, False on timeout, None if stopped while waiting."""
        deadline = self.clock() + self.config.migration_timeout_seconds
        logged = False
        while True:
            pending = self.migration_check()
            if not pending:
                return True
            if self.clock() >= deadline:
                logger.error("Gave up after %ss waiting for %d unapplied migration(s)",
                             self.config.migration_timeout_seconds, len(pending))
                return False
            if not logged:
                logger.info("Waiting for %d unapplied migration(s)", len(pending))
                logged = True
            self.sleep(MIGRATION_POLL_SECONDS)
            if self._stop.is_set():
                return None

    def _load_handlers(self) -> None:
        for module in self.handler_modules:
            if _import_optional(module) is None:
                logger.info("Handler module %s not available yet; its jobs will wait", module)

    def _maybe_sweep(self) -> None:
        now = self.clock()
        if self._next_sweep is not None and now < self._next_sweep:
            return
        self._next_sweep = now + self.config.recovery_interval_seconds
        try:
            self.sweep(timezone.now())
        except Exception:
            logger.exception("Sweep failed")

    # ---- claiming and running ------------------------------------------------------
    def _claim(self) -> None:
        kinds = registered_kinds()
        while not self._stop.is_set() and len(self._running) < self.config.worker_concurrency:
            try:
                job = self.queue.claim(self.worker_id, kinds)
            except DatabaseError:
                logger.exception("Claim failed; retrying on the next poll")
                return
            if job is None:
                return
            self._start(job)

    def _start(self, job: Job) -> None:
        entry = _Running(job=job, ctx=JobContext(job, self.queue, self._cancel))
        with self._lock:
            self._running[job.pk] = entry
        logger.info("Job %s (%s) claimed by %s", job.pk, job.kind, self.worker_id)
        threading.Thread(target=self._execute, args=(entry,), daemon=True,
                         name=f"transcript-job-{job.pk}").start()

    def _execute(self, entry: _Running) -> None:
        """Handler thread: run the handler and record the outcome; never touch the status."""
        try:
            handler = handler_for(entry.job.kind)
            if handler is None:
                raise PermanentJobError(f"no handler registered for {entry.job.kind}")
            entry.result = handler(entry.job, entry.ctx)
        except Exception as exc:  # recorded and mapped to retry/fail on the main thread
            entry.error = exc
        finally:
            connection.close()   # this thread's own DB connection
            entry.done.set()
            self._wake.set()

    def _reap(self) -> None:
        for entry in list(self._running.values()):
            if not entry.done.is_set():
                continue
            try:
                self._finish(entry)
            except DatabaseError:
                logger.exception("Could not record the outcome of job %s; retrying",
                                 entry.job.pk)
                continue
            self._forget(entry)

    def _finish(self, entry: _Running) -> None:
        """Map a handler outcome to exactly one queue transition."""
        job, ctx = entry.job, entry.ctx
        if ctx.requeue_request is not None:
            delay, count_attempt = ctx.requeue_request
            self.queue.requeue(job, delay, count_attempt=count_attempt)
            logger.info("Job %s requeued by its handler (in %ss)", job.pk, delay)
        elif entry.error is None:
            self.queue.succeed(job, entry.result if isinstance(entry.result, dict) else None)
            logger.info("Job %s (%s) done", job.pk, job.kind)
        elif isinstance(entry.error, JobCancelled) or self._cancel.is_set():
            # Shutdown, not the job's fault: no attempt counted (Req 6.9).
            self.queue.requeue(job, 0, count_attempt=False)
        else:
            # `fail` logs the redacted error text; only the type is added here.
            logger.warning("Job %s (%s) raised %s", job.pk, job.kind,
                           type(entry.error).__name__)
            self.queue.fail(job, entry.error, retryable=is_retryable(entry.error))

    def _forget(self, entry: _Running) -> None:
        with self._lock:
            self._running.pop(entry.job.pk, None)
        self.finished_count += 1

    def _running_ids(self) -> list[int]:
        with self._lock:
            return list(self._running)

    def _heartbeat_loop(self) -> None:
        try:
            while not self._heartbeat_stop.wait(self.heartbeat_seconds):
                ids = self._running_ids()
                if not ids:
                    continue
                try:
                    self.queue.heartbeat(ids)
                except DatabaseError:
                    logger.warning("Heartbeat for jobs %s failed; retrying", ids,
                                   exc_info=True)
        finally:
            connection.close()

    # ---- shutdown ------------------------------------------------------------------
    def _shutdown(self) -> None:
        """Cancel, give handlers a short grace, then requeue the rest without an attempt."""
        self._cancel.set()
        deadline = time.monotonic() + self.shutdown_grace_seconds
        for entry in list(self._running.values()):
            entry.done.wait(max(0.0, deadline - time.monotonic()))
        for entry in list(self._running.values()):
            try:
                if entry.done.is_set():
                    self._finish(entry)
                else:
                    self.queue.requeue(entry.job, 0, count_attempt=False)
                    logger.warning("Job %s still running at shutdown; requeued and abandoned",
                                   entry.job.pk)
            except DatabaseError:
                # Its heartbeat stops now, so release_stale returns it to the queue later.
                logger.exception("Could not requeue job %s at shutdown", entry.job.pk)
            self._forget(entry)
