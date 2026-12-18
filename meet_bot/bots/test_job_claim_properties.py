"""Property 15: Exclusive job claim (post-meeting-llm-transcript; task 2.3).

**Validates: Requirements 6.2, 6.3**

Two workers never both hold one job, and enqueueing the key of a queued/running job
returns that job.

Two parts:

1. `SimulatedInterleavingPropertyTests` (always runs, single thread, test DB). Seeded
   random schedules of enqueue / claim / fail / succeed / requeue / heartbeat /
   release_stale across 2-4 simulated workers. Contention is injected *inside* the race
   windows of the real code:
     - claim: between selecting the due ids and the conditional `UPDATE ... WHERE
       status='queued'`, another worker gets to claim (or the clock jumps and stale jobs
       are released), so the first worker's UPDATE often matches no row and it must move
       on to the next id;
     - enqueue (real meetings only): between the "is there an active job?" lookup and the
       INSERT, another worker enqueues the same key, so the `one_active_job` IntegrityError
       path must return the winner's row.
   The default run therefore exercises the lost-update paths, deterministically.

2. `ThreadedClaimPropertyTests`: real threads, one DB connection each. Skipped on SQLite,
   whose in-memory test DB serializes writers (shared cache, table locks) instead of
   racing them; runs on PostgreSQL (`DATABASE_URL=postgres://...`).

Known limitation (documented, not tested under concurrency): jobs with `meeting=None`
are not covered by the partial unique index (NULLs are distinct), so `enqueue` dedups
them with a lookup-then-insert. Two truly concurrent enqueues of the same global key can
both insert. The simulation only checks sequential dedup for those keys and never
injects a race into their enqueue.

Stdlib only: `random.Random(seed)` + `subTest`, no hypothesis.
"""

from __future__ import annotations

import datetime as dt
import random
import threading
import unittest
from collections.abc import Callable
from contextlib import contextmanager
from typing import Any, Iterator
from unittest import mock

from django.db import connection, connections
from django.db.models.query import QuerySet
from django.test import TestCase, TransactionTestCase, override_settings

from bots.models import Job, Meeting
from bots.transcription.jobs import JobQueue
from bots.transcription.jobs import logger as jobs_logger

T0 = dt.datetime(2025, 1, 6, 10, 0, 0, tzinfo=dt.timezone.utc)
STALE_SECONDS = 120
KINDS = ("transcribe_meeting", "fingerprint")
REFS = ("", "r1", "r2")
SEEDS = range(25)
STEPS = 50


class Clock:
    """Mutable "now" behind `timezone.now()`."""

    def __init__(self) -> None:
        self.now = T0

    def advance(self, seconds: float) -> None:
        self.now += dt.timedelta(seconds=seconds)


Key = tuple[str, int | None, str]


class Simulation:
    """One seeded schedule against the real JobQueue, with a model of who holds what."""

    def __init__(self, case: TestCase, seed: int, meetings: list[Meeting | None]) -> None:
        self.case = case
        self.rng = random.Random(seed)
        self.queue = JobQueue(rng=random.Random(seed + 10_000))
        self.clock = Clock()
        self.meetings = meetings
        self.workers = [f"w{i}" for i in range(self.rng.randint(2, 4))]
        self.held: dict[str, dict[int, Job]] = {w: {} for w in self.workers}
        self.attempts_seen: dict[int, int] = {}
        self.wins: list[tuple[str, int]] = []  # (worker_id, pk) of every UPDATE that won
        self.injecting = False
        self.claim_races = 0
        self.lost_updates = 0
        self.enqueue_races = 0

    # ---- model helpers -------------------------------------------------------------
    def holder_of(self, pk: int) -> str | None:
        owners = [w for w, jobs in self.held.items() if pk in jobs]
        self.case.assertLessEqual(len(owners), 1, f"job {pk} held by {owners}")
        return owners[0] if owners else None

    def drop(self, pk: int) -> None:
        for jobs in self.held.values():
            jobs.pop(pk, None)

    def random_key(self) -> tuple[str, Meeting | None, str]:
        return (self.rng.choice(KINDS), self.rng.choice(self.meetings), self.rng.choice(REFS))

    # ---- actions ---------------------------------------------------------------------
    def do_enqueue(self, kind: str, meeting: Meeting | None, ref: str) -> None:
        active = list(Job.objects.filter(kind=kind, meeting=meeting, ref=ref,
                                         status__in=Job.ACTIVE_STATUSES))
        job = self.queue.enqueue(kind, meeting=meeting, ref=ref,
                                 max_attempts=self.rng.randint(1, 4))
        after = list(Job.objects.filter(kind=kind, meeting=meeting, ref=ref,
                                        status__in=Job.ACTIVE_STATUSES))
        self.case.assertEqual(len(after), 1, f"active jobs for {(kind, meeting, ref)}")
        self.case.assertEqual(job.pk, after[0].pk)
        if active:  # Req 6.2: the existing active job is returned, nothing new
            self.case.assertEqual(job.pk, active[0].pk)

    def do_claim(self, worker: str) -> None:
        started = self.clock.now  # an injected release may move the clock mid-claim
        job = self.queue.claim(worker, list(KINDS))
        if job is None:
            return
        # The job was free in the model, and this worker's own conditional UPDATE won it.
        self.case.assertIsNone(self.holder_of(job.pk), f"{worker} claimed a held job")
        winners = [w for w, pk in self.wins if pk == job.pk]
        self.case.assertTrue(winners and winners[-1] == worker,
                             f"{worker} returned job {job.pk} won by {winners[-1:]}")
        db = Job.objects.get(pk=job.pk)
        self.case.assertEqual((db.status, db.worker_id), (Job.Status.RUNNING, worker))
        self.case.assertEqual(db.started_at, started)
        self.held[worker][job.pk] = job

    def do_finish(self, worker: str) -> None:
        if not self.held[worker]:
            return
        pk = self.rng.choice(sorted(self.held[worker]))
        job = self.held[worker].pop(pk)
        choice = self.rng.random()
        if choice < 0.35:
            self.queue.succeed(job, result={"ok": True})
        elif choice < 0.8:
            self.queue.fail(job, RuntimeError("boom"), retryable=self.rng.random() < 0.7)
        else:
            self.queue.requeue(job, delay_s=self.rng.choice((0, 5, 60)),
                               count_attempt=self.rng.random() < 0.5)

    def do_heartbeat(self, worker: str) -> None:
        self.queue.heartbeat(list(self.held[worker]))

    def do_release(self) -> None:
        now = self.clock.now
        cutoff = now - dt.timedelta(seconds=STALE_SECONDS)
        running = list(Job.objects.filter(status=Job.Status.RUNNING))
        stale = {j.pk: j.attempts for j in running
                 if j.heartbeat_at is None or j.heartbeat_at < cutoff}
        released = self.queue.release_stale(now)
        self.case.assertEqual(released, len(stale))
        for pk, attempts in stale.items():
            db = Job.objects.get(pk=pk)
            # Req 6.5: back to queued, attempts kept.
            self.case.assertEqual((db.status, db.attempts), (Job.Status.QUEUED, attempts))
            self.drop(pk)  # the stale worker is presumed dead

    # ---- injected races ------------------------------------------------------------
    def interfere_with_claim(self, claimer: str) -> None:
        """Runs between claim's id selection and its conditional UPDATE."""
        self.claim_races += 1
        if self.rng.random() < 0.8:
            other = self.rng.choice([w for w in self.workers if w != claimer])
            self.do_claim(other)
        else:
            self.clock.advance(STALE_SECONDS + 1)
            self.do_release()

    def interfere_with_enqueue(self, key: Key, meeting: Meeting | None) -> None:
        """Runs between enqueue's active-job lookup and its INSERT (real meetings only)."""
        self.enqueue_races += 1
        kind, _, ref = key
        Job.objects.create(kind=kind, meeting=meeting, ref=ref, status=Job.Status.QUEUED,
                           run_after=self.clock.now)

    @contextmanager
    def patched(self) -> Iterator[None]:
        sim = self
        real_update = QuerySet.update
        real_active = JobQueue._active

        def update(qs: QuerySet, **kwargs: Any) -> int:
            is_claim = qs.model is Job and kwargs.get("status") == Job.Status.RUNNING
            if not is_claim:
                return real_update(qs, **kwargs)
            worker = kwargs["worker_id"]
            if not sim.injecting and sim.rng.random() < 0.6:
                sim.injecting = True
                try:
                    sim.interfere_with_claim(worker)
                finally:
                    sim.injecting = False
            candidates = list(qs.values_list("pk", flat=True))
            won = real_update(qs, **kwargs)
            if won == 1:
                sim.wins.append((worker, candidates[0]))
            else:
                sim.lost_updates += 1
            return won

        def active(kind: str, meeting: Meeting | None, ref: str) -> Job | None:
            found = real_active(kind, meeting, ref)
            if (found is None and meeting is not None and not sim.injecting
                    and sim.rng.random() < 0.5):
                sim.injecting = True
                try:
                    sim.interfere_with_enqueue((kind, meeting.pk, ref), meeting)
                finally:
                    sim.injecting = False
            return found

        with mock.patch("django.utils.timezone.now", side_effect=lambda: sim.clock.now), \
                mock.patch.object(jobs_logger, "disabled", True), \
                mock.patch.object(QuerySet, "update", update), \
                mock.patch.object(JobQueue, "_active", staticmethod(active)):
            yield

    # ---- invariants ----------------------------------------------------------------
    def check_invariants(self) -> None:
        jobs = list(Job.objects.all())
        running = {j.pk: j for j in jobs if j.status == Job.Status.RUNNING}
        held = {pk: w for w, js in self.held.items() for pk in js}
        # The model and the DB agree on who holds every running job, one holder each.
        self.case.assertEqual(set(held), set(running))
        for pk, worker in held.items():
            self.case.assertEqual(running[pk].worker_id, worker)
        active_keys: dict[Key, int] = {}
        for j in jobs:
            self.case.assertGreaterEqual(j.attempts, self.attempts_seen.get(j.pk, 0),
                                         f"attempts of job {j.pk} decreased")
            self.attempts_seen[j.pk] = j.attempts
            if j.status in Job.ACTIVE_STATUSES:
                key = (j.kind, j.meeting_id, j.ref)
                self.case.assertNotIn(key, active_keys, f"two active jobs for {key}")
                active_keys[key] = j.pk

    def step(self) -> None:
        self.clock.advance(self.rng.choice((0, 1, 5, 30, 61)))
        roll = self.rng.random()
        worker = self.rng.choice(self.workers)
        if roll < 0.3:
            self.do_enqueue(*self.random_key())
        elif roll < 0.65:
            self.do_claim(worker)
        elif roll < 0.85:
            self.do_finish(worker)
        elif roll < 0.93:
            self.do_heartbeat(worker)
        else:
            self.do_release()

    def run(self, steps: int) -> None:
        with self.patched():
            for _ in range(steps):
                self.step()
                self.check_invariants()


@override_settings(TRANSCRIPT_JOB_STALE_SECONDS=STALE_SECONDS)
class SimulatedInterleavingPropertyTests(TestCase):
    """**Validates: Requirements 6.2, 6.3**"""

    def setUp(self) -> None:
        self.meetings: list[Meeting | None] = [
            Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij"),
            Meeting.objects.create(meeting_url="https://meet.google.com/xyz-abcd-efg"),
            None,
        ]

    def test_exclusive_claim_and_dedup_under_seeded_interleavings(self) -> None:
        totals = {"claim_races": 0, "lost_updates": 0, "enqueue_races": 0, "wins": 0}
        for seed in SEEDS:
            with self.subTest(seed=seed):
                Job.objects.all().delete()
                sim = Simulation(self, seed, self.meetings)
                sim.run(STEPS)
                totals["claim_races"] += sim.claim_races
                totals["lost_updates"] += sim.lost_updates
                totals["enqueue_races"] += sim.enqueue_races
                totals["wins"] += len(sim.wins)
        # The schedules really exercised contention, not just sequential calls.
        for name, value in totals.items():
            self.assertGreater(value, 20, f"too little contention: {totals}")


@unittest.skipIf(connection.vendor == "sqlite",
                 "SQLite in-memory test DB serializes writers; run on PostgreSQL")
class ThreadedClaimPropertyTests(TransactionTestCase):
    """Real threads, one connection each. **Validates: Requirements 6.2, 6.3**"""

    def _run_threads(self, count: int, target: Callable[[int], None]) -> None:
        barrier = threading.Barrier(count)
        errors: list[BaseException] = []
        lock = threading.Lock()

        def run(i: int) -> None:
            try:
                barrier.wait()
                target(i)
            except BaseException as exc:  # surfaced in the main thread below
                with lock:
                    errors.append(exc)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])

    def test_concurrent_workers_claim_each_job_once(self) -> None:
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij")
        for seed in range(5):
            rng = random.Random(seed)
            workers = rng.randint(2, 4)
            Job.objects.all().delete()
            queue = JobQueue(rng=random.Random(seed))
            pks = {queue.enqueue(rng.choice(KINDS), meeting=meeting, ref=f"r{i}").pk
                   for i in range(rng.randint(10, 30))}
            claims: list[tuple[int, int]] = []
            lock = threading.Lock()

            def work(i: int) -> None:
                q = JobQueue(rng=random.Random(seed * 10 + i))
                while (job := q.claim(f"w{i}", list(KINDS))) is not None:
                    with lock:
                        claims.append((i, job.pk))
                    q.succeed(job)

            with self.subTest(seed=seed, workers=workers):
                self._run_threads(workers, work)
                claimed = [pk for _, pk in claims]
                self.assertEqual(sorted(claimed), sorted(pks))  # each exactly once
                self.assertEqual(Job.objects.filter(status=Job.Status.DONE).count(), len(pks))

    def test_concurrent_enqueue_of_one_key_returns_one_job(self) -> None:
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij")
        for workers in range(2, 5):
            Job.objects.all().delete()
            got: list[int] = []
            lock = threading.Lock()

            def enqueue(_: int) -> None:
                job = JobQueue().enqueue("transcribe_meeting", meeting=meeting, ref="r1")
                with lock:
                    got.append(job.pk)

            with self.subTest(workers=workers):
                self._run_threads(workers, enqueue)
                self.assertEqual(len(set(got)), 1)
                self.assertEqual(Job.objects.count(), 1)
