"""Tests for the transcript worker (Req 6.4, 6.8, 6.9, 6.10, 16.4, 16.5; design §4, §13).

The worker runs in a background thread with short intervals; handlers are plain functions
that block on `threading.Event`s, so nothing sleeps for long and nothing touches the network.
These are TransactionTestCases because handler and heartbeat threads need committed rows.
The test thread only reads the DB after the worker has stopped, or writes while holding
`GatedQueue.gate` (SQLite shared-cache table locks fail at once instead of waiting).
"""

from __future__ import annotations

import signal
import threading
import time
from datetime import timedelta
from typing import Any

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from bots.models import Job
from bots.transcription import jobs
from bots.transcription.config import TranscriptSettings
from bots.transcription.jobs import JobQueue, PermanentJobError, RetryableJobError
from bots.transcription.worker import EXIT_CONFIG, EXIT_MIGRATIONS, EXIT_OK, TranscriptWorker

VALID = dict(TRANSCRIPT_ENABLED=True, TRANSCRIPT_LLM_API_KEY="sk-test-sentinel-4f2a",
             TRANSCRIPT_WORKER_CONCURRENCY=1, TRANSCRIPT_JOB_STALE_SECONDS=600,
             TRANSCRIPT_RECOVERY_INTERVAL_SECONDS=60,
             TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS=600)

KIND = Job.Kind.FINISH_CHECK       # any real kind; the registry is swapped per test
OTHER_KIND = Job.Kind.FINGERPRINT


def no_migrations() -> list:
    return []


def no_sweep(now: Any) -> None:
    return None


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class RegistryMixin:
    """Each test gets an empty handler registry and the real one back afterwards."""

    def setUp(self) -> None:
        super().setUp()
        self._saved_handlers = dict(jobs._HANDLERS)
        jobs._HANDLERS.clear()

    def tearDown(self) -> None:
        jobs._HANDLERS.clear()
        jobs._HANDLERS.update(self._saved_handlers)
        super().tearDown()


# ---- settings (Req 16.4, 16.5) ---------------------------------------------------------
class TranscriptSettingsTests(SimpleTestCase):
    def names(self, **overrides: Any) -> list[str]:
        with override_settings(**{**VALID, **overrides}):
            return [p.setting for p in TranscriptSettings.from_settings().problems()]

    def test_valid_settings_have_no_problems(self) -> None:
        self.assertEqual(self.names(), [])

    def test_missing_api_key_is_a_problem_only_while_enabled(self) -> None:
        self.assertEqual(self.names(TRANSCRIPT_LLM_API_KEY=""), ["TRANSCRIPT_LLM_API_KEY"])
        self.assertEqual(self.names(TRANSCRIPT_LLM_API_KEY="  "), ["TRANSCRIPT_LLM_API_KEY"])
        self.assertEqual(self.names(TRANSCRIPT_ENABLED=False, TRANSCRIPT_LLM_API_KEY=""), [])

    def test_out_of_range_and_wrong_type_settings_are_named(self) -> None:
        self.assertEqual(self.names(TRANSCRIPT_WORKER_CONCURRENCY=0),
                         ["TRANSCRIPT_WORKER_CONCURRENCY"])
        self.assertEqual(self.names(TRANSCRIPT_RECOVERY_INTERVAL_SECONDS="soon"),
                         ["TRANSCRIPT_RECOVERY_INTERVAL_SECONDS"])
        self.assertEqual(self.names(TRANSCRIPT_JOB_STALE_SECONDS=5),
                         ["TRANSCRIPT_JOB_STALE_SECONDS"])

    def test_problem_text_never_contains_values(self) -> None:
        with override_settings(**{**VALID, "TRANSCRIPT_WORKER_CONCURRENCY": "sentinel-9x"}):
            text = " ".join(str(p) for p in TranscriptSettings.from_settings().problems())
        self.assertIn("TRANSCRIPT_WORKER_CONCURRENCY", text)
        self.assertNotIn("sentinel-9x", text)
        self.assertNotIn(VALID["TRANSCRIPT_LLM_API_KEY"],
                         repr(TranscriptSettings.from_settings()))

    @override_settings(TRANSCRIPT_LLM_API_KEY="")
    def test_missing_api_key_does_not_fail_manage_py_check(self) -> None:
        call_command("check")  # raises SystemCheckError on errors


class WorkerSettingsExitTests(TransactionTestCase):
    @override_settings(**{**VALID, "TRANSCRIPT_LLM_API_KEY": "",
                          "TRANSCRIPT_WORKER_CONCURRENCY": 0})
    def test_bad_settings_exit_2_naming_each_setting_and_leave_jobs_queued(self) -> None:
        job = JobQueue().enqueue(KIND)
        with self.assertLogs("bots.transcription.worker", "ERROR") as logs, \
                self.assertRaises(CommandError) as raised:
            call_command("run_transcript_worker")
        self.assertEqual(raised.exception.returncode, EXIT_CONFIG)
        output = "\n".join(logs.output)
        self.assertIn("TRANSCRIPT_LLM_API_KEY", output)
        self.assertIn("TRANSCRIPT_WORKER_CONCURRENCY", output)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts), (Job.Status.QUEUED, 0))


# ---- migration wait (design §13) -------------------------------------------------------
class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@override_settings(**{**VALID, "TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS": 30})
class MigrationWaitTests(RegistryMixin, SimpleTestCase):
    def worker(self, check, clock: FakeClock) -> TranscriptWorker:
        worker = TranscriptWorker(TranscriptSettings.from_settings(), migration_check=check,
                                  sweep=lambda now: worker.request_stop(), clock=clock,
                                  sleep=clock.sleep, handler_modules=(), poll_seconds=0.01)
        return worker

    def test_unapplied_migrations_wait_then_exit_3_after_timeout(self) -> None:
        clock = FakeClock()
        calls: list[float] = []

        def pending() -> list:
            calls.append(clock.now)
            return [("bots", "9999_future")]

        with self.assertLogs("bots.transcription.worker", "ERROR"):
            self.assertEqual(self.worker(pending, clock).run(), EXIT_MIGRATIONS)
        self.assertGreater(len(calls), 1)            # it waited and re-checked
        self.assertGreaterEqual(clock.now, 30)
        self.assertLess(clock.now, 30 + 10)
        self.assertTrue(all(s <= 5 for s in clock.sleeps))

    def test_waits_until_migrations_are_applied(self) -> None:
        clock = FakeClock()
        answers = [[("bots", "x")], [("bots", "x")], []]
        worker = self.worker(lambda: answers.pop(0) if answers else [], clock)
        self.assertEqual(worker.run(), EXIT_OK)    # the first sweep stops it
        self.assertEqual(answers, [])
        self.assertEqual(clock.sleeps, [5, 5])


# ---- running jobs ----------------------------------------------------------------------
@override_settings(**VALID)
class WorkerRunTestBase(RegistryMixin, TransactionTestCase):
    def start_worker(self, concurrency: int = 1, **kwargs: Any) -> TranscriptWorker:
        with override_settings(TRANSCRIPT_WORKER_CONCURRENCY=concurrency):
            config = TranscriptSettings.from_settings()
        kwargs.setdefault("sweep", no_sweep)
        worker = TranscriptWorker(config, migration_check=no_migrations, handler_modules=(),
                                  poll_seconds=0.02, heartbeat_seconds=0.05,
                                  shutdown_grace_seconds=0.5, **kwargs)
        self.exit_codes: list[int] = []
        self.thread = threading.Thread(target=lambda: self.exit_codes.append(worker.run()))
        self.thread.start()
        self.addCleanup(self.stop, worker)
        return worker

    def stop(self, worker: TranscriptWorker, timeout: float = 5.0) -> float:
        started = time.monotonic()
        worker.request_stop()
        self.thread.join(timeout)
        self.assertFalse(self.thread.is_alive(), "worker did not stop")
        return time.monotonic() - started

    def job(self, job: Job) -> Job:
        job.refresh_from_db()
        return job


class ConcurrencyTests(WorkerRunTestBase):
    def test_runs_at_most_concurrency_jobs_at_once(self) -> None:
        queue = JobQueue()
        created = [queue.enqueue(KIND, ref=str(i)) for i in range(3)]
        release = threading.Event()
        lock = threading.Lock()
        state = {"running": 0, "max": 0, "started": 0}

        def handler(job: Job, ctx: jobs.JobContext) -> None:
            with lock:
                state["running"] += 1
                state["started"] += 1
                state["max"] = max(state["max"], state["running"])
            release.wait(5)
            with lock:
                state["running"] -= 1

        jobs.register(KIND, handler)
        worker = self.start_worker(concurrency=2)
        self.assertTrue(wait_for(lambda: state["started"] == 2))
        time.sleep(0.2)                                # plenty of poll cycles
        self.assertEqual(state["started"], 2)
        release.set()
        self.assertTrue(wait_for(lambda: worker.finished_count == 3))
        self.stop(worker)
        self.assertEqual(state["max"], 2)
        self.assertEqual({self.job(j).status for j in created}, {Job.Status.DONE})
        self.assertEqual(self.exit_codes, [EXIT_OK])

    def test_only_registered_kinds_are_claimed(self) -> None:
        queue = JobQueue()
        waiting = queue.enqueue(OTHER_KIND)
        done = queue.enqueue(KIND)
        jobs.register(KIND, lambda job, ctx: None)
        worker = self.start_worker()
        self.assertTrue(wait_for(lambda: worker.finished_count == 1))
        self.stop(worker)
        self.assertEqual(self.job(done).status, Job.Status.DONE)
        self.assertEqual(self.job(waiting).status, Job.Status.QUEUED)


class HeartbeatTests(WorkerRunTestBase):
    def test_heartbeat_thread_stamps_running_jobs(self) -> None:
        job = JobQueue().enqueue(KIND)
        started, release = threading.Event(), threading.Event()

        def handler(job: Job, ctx: jobs.JobContext) -> None:
            started.set()
            release.wait(5)

        jobs.register(KIND, handler)
        worker = self.start_worker()
        self.assertTrue(started.wait(5))
        time.sleep(0.3)                                # several 0.05 s heartbeats
        release.set()
        self.assertTrue(wait_for(lambda: worker.finished_count == 1))
        self.stop(worker)
        job = self.job(job)
        self.assertGreater(job.heartbeat_at, job.started_at)

    def test_default_heartbeat_is_at_least_every_30_seconds(self) -> None:
        worker = TranscriptWorker(TranscriptSettings.from_settings())
        self.assertLessEqual(worker.heartbeat_seconds, 30)


class GatedQueue(JobQueue):
    """A real JobQueue whose worker-side polling DB calls wait on `gate`.

    The in-memory test DB uses SQLite shared cache, where a table lock fails at once with
    "database table is locked" instead of waiting for the busy timeout (a file DB waits).
    Holding `gate` lets the test thread write while the worker is running, deterministically.
    """

    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Lock()

    def claim(self, worker_id: str, kinds: Any) -> Job | None:
        with self.gate:
            return super().claim(worker_id, kinds)

    def heartbeat(self, job_ids: Any) -> None:
        with self.gate:
            super().heartbeat(job_ids)


class ShutdownTests(WorkerRunTestBase):
    def test_sigterm_stops_claiming_and_requeues_running_job_without_attempt(self) -> None:
        queue = GatedQueue()
        stuck = queue.enqueue(KIND, ref="stuck")
        started, never = threading.Event(), threading.Event()
        calls: list[int] = []

        def handler(job: Job, ctx: jobs.JobContext) -> None:
            calls.append(job.pk)
            started.set()
            never.wait(10)                             # ignores the cancel event

        jobs.register(KIND, handler)
        worker = self.start_worker(concurrency=2, queue=queue)
        self.assertTrue(started.wait(5))
        with queue.gate:                               # no worker DB call during this write
            later = queue.enqueue(KIND, ref="later", run_after=timezone.now() + timedelta(
                seconds=0.2))
            worker.handle_signal(signal.SIGTERM, None)
        time.sleep(0.3)                                # `later` is due now
        elapsed = self.stop(worker)
        never.set()
        self.assertLess(elapsed, 10)
        self.assertEqual(calls, [stuck.pk])            # no claims after the signal
        stuck = self.job(stuck)
        self.assertEqual((stuck.status, stuck.attempts), (Job.Status.QUEUED, 0))
        self.assertEqual(self.job(later).status, Job.Status.QUEUED)
        self.assertEqual(self.exit_codes, [EXIT_OK])

    def test_cooperative_handler_sees_cancel_and_is_requeued_without_attempt(self) -> None:
        job = JobQueue().enqueue(KIND)
        started = threading.Event()
        seen: list[bool] = []

        def handler(job: Job, ctx: jobs.JobContext) -> None:
            started.set()
            ctx.cancel_event.wait(5)
            seen.append(ctx.cancelled())
            raise jobs.JobCancelled()

        jobs.register(KIND, handler)
        worker = self.start_worker()
        self.assertTrue(started.wait(5))
        worker.handle_signal(signal.SIGINT, None)
        self.stop(worker)
        self.assertEqual(seen, [True])
        job = self.job(job)
        self.assertEqual((job.status, job.attempts, job.last_error),
                         (Job.Status.QUEUED, 0, ""))


class HandlerOutcomeTests(WorkerRunTestBase):
    def run_one(self, handler) -> Job:
        job = JobQueue().enqueue(KIND)
        jobs.register(KIND, handler)
        worker = self.start_worker()
        self.assertTrue(wait_for(lambda: worker.finished_count == 1))
        self.stop(worker)
        return self.job(job)

    def test_return_value_is_stored_as_result(self) -> None:
        job = self.run_one(lambda job, ctx: {"ok": 1})
        self.assertEqual((job.status, job.result), (Job.Status.DONE, {"ok": 1}))

    def test_retryable_exception_requeues_with_backoff_and_counts_attempt(self) -> None:
        def handler(job: Job, ctx: jobs.JobContext) -> None:
            raise RetryableJobError("provider timed out")

        job = self.run_one(handler)
        self.assertEqual((job.status, job.attempts), (Job.Status.QUEUED, 1))
        self.assertGreater(job.run_after, timezone.now() + timedelta(seconds=20))
        self.assertIn("provider timed out", job.last_error)

    def test_unknown_exception_is_retryable(self) -> None:
        def handler(job: Job, ctx: jobs.JobContext) -> None:
            raise RuntimeError("boom")

        job = self.run_one(handler)
        self.assertEqual((job.status, job.attempts), (Job.Status.QUEUED, 1))

    def test_permanent_exception_fails_the_job(self) -> None:
        def handler(job: Job, ctx: jobs.JobContext) -> None:
            raise PermanentJobError("no audio")

        job = self.run_one(handler)
        self.assertEqual((job.status, job.attempts), (Job.Status.FAILED, 1))
        self.assertIn("no audio", job.last_error)

    def test_handler_requeue_is_not_also_succeeded_or_failed(self) -> None:
        def handler(job: Job, ctx: jobs.JobContext) -> None:
            ctx.progress(phase="waiting")
            ctx.requeue(60, count_attempt=False)

        job = self.run_one(handler)
        self.assertEqual((job.status, job.attempts), (Job.Status.QUEUED, 0))
        self.assertGreater(job.run_after, timezone.now() + timedelta(seconds=50))
        self.assertEqual(job.progress, {"phase": "waiting"})


class SweepHookTests(WorkerRunTestBase):
    @override_settings(TRANSCRIPT_RECOVERY_INTERVAL_SECONDS=60)
    def test_sweep_runs_at_start_and_every_interval_and_survives_errors(self) -> None:
        clock = FakeClock()
        calls: list[float] = []

        def sweep(now: Any) -> None:
            calls.append(clock.now)
            raise RuntimeError("sweep step broke")    # must not kill the worker

        with self.assertLogs("bots.transcription.worker", "ERROR"):
            worker = self.start_worker(sweep=sweep, clock=clock)
            self.assertTrue(wait_for(lambda: len(calls) == 1))
            time.sleep(0.1)
            self.assertEqual(len(calls), 1)            # interval not reached yet
            clock.now += 61
            self.assertTrue(wait_for(lambda: len(calls) == 2))
            self.stop(worker)
        self.assertEqual(self.exit_codes, [EXIT_OK])

    def test_default_sweep_releases_stale_jobs(self) -> None:
        from bots.transcription.worker import default_sweep

        job = JobQueue().enqueue(KIND)
        Job.objects.filter(pk=job.pk).update(
            status=Job.Status.RUNNING, heartbeat_at=timezone.now() - timedelta(hours=1))
        default_sweep(timezone.now())
        self.assertEqual(self.job(job).status, Job.Status.QUEUED)
