"""Job_Queue tests (post-meeting-llm-transcript Req 6.1-6.3, 6.5-6.7; task 2.1).

Written test-first: task 2.2 adds the code. The API these tests expect:

`bots.models.Job` (Req 6.1, design "Data Models"):
    kind          CharField, choices `Job.Kind`: finish_check, fingerprint,
                  transcribe_meeting, translate, check_turn, webhook
    meeting       FK(Meeting, CASCADE, null=True)
    ref           CharField(64, blank=True, default="")
    status        CharField, choices `Job.Status`: queued, running, done, failed
    attempts      int, default 0;  max_attempts int, default 3
    run_after     DateTimeField;  heartbeat_at DateTimeField(null=True)
    worker_id     CharField(64, blank=True)
    progress / payload / result   JSONField
    last_error    TextField(blank=True)
    created_at, started_at (null), finished_at (null)
    constraint `one_active_job`: unique (kind, meeting, ref) while queued/running

`bots.transcription.jobs.JobQueue(rng: random.Random | None = None)` with the
design §4 methods: enqueue, claim, heartbeat, progress, succeed, fail, requeue,
release_stale. Contract details pinned here:
    - "now" comes from `django.utils.timezone.now()` (call it through the module,
      `timezone.now()`, so tests can patch it); `release_stale(now)` takes it.
    - jitter uses the injected `rng` (`rng.uniform(0.75, 1.25)`), default
      `random.Random()`.
    - `attempts` counts finished unsuccessful runs: `claim`, `heartbeat` and
      `release_stale` never change it; `fail` adds 1; `requeue` adds 1 only with
      `count_attempt=True`.
    - `fail(job, exc, retryable)`: after adding the attempt, retryable and
      attempts < max_attempts → `queued` with
      run_after = now + backoff_seconds(attempts, rng); otherwise `failed` with
      `finished_at`. Both store `last_error`.
    - `last_error` = redact(str(exc), secrets)[:1000]: redaction happens before
      truncation, so a secret across the cut can't leak a prefix. Secrets are the
      non-empty values of TRANSCRIPT_LLM_API_KEY, WEBHOOK_SIGNING_SECRET,
      LIVEKIT_API_SECRET and CYGNUS_API_KEY.
    - `release_stale(now)` returns running jobs whose heartbeat_at is older than
      `now - TRANSCRIPT_JOB_STALE_SECONDS` to `queued`, returns how many.
    - `progress(job, **fields)` merges fields into `job.progress`;
      `succeed(job, result)` → `done` with `result` and `finished_at`.
`bots.transcription.jobs.backoff_seconds(attempt, rng) -> float`:
    min(600, 30 * 2 ** (attempt - 1)) * rng.uniform(0.75, 1.25).
`bots.transcription.redact.redact(text, secrets) -> str`: every non-empty secret
    value is replaced; the rest of the text is kept.

Offline, stdlib only; grids use seeded `random.Random` with `subTest`.
"""

from __future__ import annotations

import datetime as dt
import random
from unittest import mock

from django.test import TestCase, override_settings

from bots.models import Job, Meeting
from bots.transcription.jobs import JobQueue, backoff_seconds
from bots.transcription.redact import redact

T0 = dt.datetime(2025, 1, 6, 10, 0, 0, tzinfo=dt.timezone.utc)
SENTINELS = {
    "TRANSCRIPT_LLM_API_KEY": "sk-SENTINEL-llm-key-0123456789abcdef",
    "WEBHOOK_SIGNING_SECRET": "whsec-SENTINEL-signing-fedcba9876543210",
}


def at(seconds: float = 0) -> mock._patch:
    """Freeze `timezone.now()` at T0 + seconds."""
    return mock.patch("django.utils.timezone.now",
                      return_value=T0 + dt.timedelta(seconds=seconds))


class JobQueueTestBase(TestCase):
    def setUp(self) -> None:
        self.queue = JobQueue(rng=random.Random(0))
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/abc-defg-hij")
        self.other_meeting = Meeting.objects.create(
            meeting_url="https://meet.google.com/xyz-abcd-efg")

    def enqueue(self, kind: str = "transcribe_meeting", seconds: float = 0, **kwargs) -> Job:
        kwargs.setdefault("meeting", self.meeting)
        with at(seconds):
            return self.queue.enqueue(kind, **kwargs)

    def claim(self, seconds: float = 0, worker: str = "w1",
              kinds: tuple[str, ...] = ("transcribe_meeting",)) -> Job | None:
        with at(seconds):
            return self.queue.claim(worker, list(kinds))


class EnqueueDedupTests(JobQueueTestBase):
    def test_enqueue_creates_queued_job_with_defaults(self) -> None:
        job = self.enqueue(ref="r1", payload={"a": 1})
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual((job.kind, job.meeting_id, job.ref), ("transcribe_meeting",
                                                              self.meeting.id, "r1"))
        self.assertEqual((job.attempts, job.max_attempts), (0, 3))
        self.assertEqual(job.run_after, T0)
        self.assertEqual(job.payload, {"a": 1})
        self.assertIsNone(job.started_at)
        self.assertIsNone(job.finished_at)

    def test_kinds_and_statuses_exist(self) -> None:
        self.assertEqual(set(Job.Kind.values), {"finish_check", "fingerprint",
                                                "transcribe_meeting", "translate",
                                                "check_turn", "webhook"})
        self.assertEqual(set(Job.Status.values), {"queued", "running", "done", "failed"})

    def test_same_key_while_queued_returns_existing(self) -> None:
        first = self.enqueue(ref="r1")
        second = self.enqueue(ref="r1", seconds=5)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Job.objects.count(), 1)

    def test_same_key_while_running_returns_existing(self) -> None:
        first = self.enqueue()
        self.assertEqual(self.claim().pk, first.pk)
        second = self.enqueue(seconds=5)
        self.assertEqual(second.pk, first.pk)
        self.assertEqual(Job.objects.count(), 1)

    def test_different_kind_meeting_or_ref_are_separate(self) -> None:
        base = self.enqueue(ref="r1")
        others = [self.enqueue(kind="fingerprint", ref="r1"),
                  self.enqueue(ref="r1", meeting=self.other_meeting),
                  self.enqueue(ref="r2")]
        self.assertEqual(len({base.pk, *(j.pk for j in others)}), 4)

    def test_new_row_after_done(self) -> None:
        first = self.enqueue()
        self.queue.succeed(self.claim(), result={"ok": True})
        first.refresh_from_db()
        self.assertEqual(first.status, Job.Status.DONE)
        self.assertEqual(first.result, {"ok": True})
        self.assertIsNotNone(first.finished_at)
        second = self.enqueue(seconds=10)
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(second.status, Job.Status.QUEUED)

    def test_new_row_after_failed(self) -> None:
        first = self.enqueue()
        self.queue.fail(self.claim(), ValueError("bad"), retryable=False)
        second = self.enqueue(seconds=10)
        self.assertNotEqual(second.pk, first.pk)
        self.assertEqual(Job.objects.filter(status=Job.Status.FAILED).count(), 1)

    def test_global_jobs_without_meeting_are_deduped(self) -> None:
        # NULL meeting rows are not covered by the unique index; enqueue dedups explicitly.
        first = self.enqueue(kind="fingerprint", meeting=None, ref="rec_1")
        second = self.enqueue(kind="fingerprint", meeting=None, ref="rec_1", seconds=1)
        third = self.enqueue(kind="fingerprint", meeting=None, ref="rec_2")
        self.assertEqual(first.pk, second.pk)
        self.assertNotEqual(first.pk, third.pk)
        self.assertEqual(Job.objects.filter(meeting__isnull=True).count(), 2)


class ClaimTests(JobQueueTestBase):
    def test_claim_marks_running_with_worker_and_timestamps(self) -> None:
        job = self.enqueue()
        claimed = self.claim(seconds=3, worker="worker-a")
        self.assertEqual(claimed.pk, job.pk)
        claimed.refresh_from_db()
        self.assertEqual(claimed.status, Job.Status.RUNNING)
        self.assertEqual(claimed.worker_id, "worker-a")
        self.assertEqual(claimed.started_at, T0 + dt.timedelta(seconds=3))
        self.assertEqual(claimed.heartbeat_at, T0 + dt.timedelta(seconds=3))
        self.assertEqual(claimed.attempts, 0)

    def test_claim_waits_for_run_after(self) -> None:
        job = self.enqueue(run_after=T0 + dt.timedelta(seconds=60))
        self.assertIsNone(self.claim(seconds=59))
        self.assertEqual(self.claim(seconds=60).pk, job.pk)

    def test_claim_order_is_run_after_then_id(self) -> None:
        late = self.enqueue(ref="late", run_after=T0 + dt.timedelta(seconds=20))
        tie_a = self.enqueue(ref="tie_a", run_after=T0 + dt.timedelta(seconds=10))
        tie_b = self.enqueue(ref="tie_b", run_after=T0 + dt.timedelta(seconds=10))
        early = self.enqueue(ref="early", run_after=T0 + dt.timedelta(seconds=5))
        order = [self.claim(seconds=100).pk for _ in range(4)]
        self.assertEqual(order, [early.pk, tie_a.pk, tie_b.pk, late.pk])
        self.assertIsNone(self.claim(seconds=100))

    def test_claim_only_requested_kinds(self) -> None:
        self.enqueue(kind="webhook")
        self.assertIsNone(self.claim(kinds=("transcribe_meeting",)))
        self.assertEqual(self.claim(kinds=("webhook",)).kind, "webhook")

    def test_two_claims_on_one_job_have_one_winner(self) -> None:
        job = self.enqueue()
        results = [self.claim(worker="w1"), self.claim(worker="w2")]
        winners = [r for r in results if r is not None]
        self.assertEqual(len(winners), 1)
        job.refresh_from_db()
        self.assertEqual(job.worker_id, "w1")

    def test_claim_loses_when_row_changed_after_selection(self) -> None:
        # Simulates a second worker winning between selecting ids and the conditional
        # UPDATE: the loser's UPDATE ... WHERE status='queued' matches no row.
        job = self.enqueue()
        Job.objects.filter(pk=job.pk).update(status=Job.Status.RUNNING, worker_id="w2")
        self.assertIsNone(self.claim(worker="w1"))
        job.refresh_from_db()
        self.assertEqual(job.worker_id, "w2")


@override_settings(TRANSCRIPT_JOB_STALE_SECONDS=600)
class HeartbeatAndStaleTests(JobQueueTestBase):
    def test_heartbeat_stamps_running_jobs(self) -> None:
        job = self.enqueue()
        self.claim()
        with at(200):
            self.queue.heartbeat([job.pk])
        job.refresh_from_db()
        self.assertEqual(job.heartbeat_at, T0 + dt.timedelta(seconds=200))
        self.assertEqual(job.attempts, 0)

    def test_release_stale_requeues_and_keeps_attempts(self) -> None:
        job = self.enqueue()
        Job.objects.filter(pk=job.pk).update(attempts=1)
        self.claim()
        self.assertEqual(self.queue.release_stale(T0 + dt.timedelta(seconds=600)), 0)
        self.assertEqual(self.queue.release_stale(T0 + dt.timedelta(seconds=601)), 1)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.attempts, 1)
        self.assertEqual(self.claim(seconds=602).pk, job.pk)

    def test_heartbeat_keeps_job_from_going_stale(self) -> None:
        job = self.enqueue()
        self.claim()
        with at(500):
            self.queue.heartbeat([job.pk])
        self.assertEqual(self.queue.release_stale(T0 + dt.timedelta(seconds=900)), 0)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.RUNNING)


class BackoffTests(JobQueueTestBase):
    def test_backoff_seconds_grid_within_jitter(self) -> None:
        rng = random.Random(1234)
        for attempt in range(1, 12):
            base = min(600, 30 * 2 ** (attempt - 1))
            for _ in range(50):
                with self.subTest(attempt=attempt):
                    value = backoff_seconds(attempt, rng)
                    self.assertGreaterEqual(value, base * 0.75)
                    self.assertLessEqual(value, base * 1.25)

    def test_backoff_uses_injected_rng(self) -> None:
        self.assertEqual(backoff_seconds(3, random.Random(7)),
                         backoff_seconds(3, random.Random(7)))

    def test_retryable_fail_requeues_with_backoff(self) -> None:
        job = self.enqueue(max_attempts=10)
        now = 0
        for attempt in range(1, 10):
            claimed = self.claim(seconds=now)
            self.assertEqual(claimed.pk, job.pk)
            with at(now):
                self.queue.fail(claimed, RuntimeError("timeout"), retryable=True)
            job.refresh_from_db()
            base = min(600, 30 * 2 ** (attempt - 1))
            delay = (job.run_after - (T0 + dt.timedelta(seconds=now))).total_seconds()
            with self.subTest(attempt=attempt):
                self.assertEqual(job.status, Job.Status.QUEUED)
                self.assertEqual(job.attempts, attempt)
                self.assertGreaterEqual(delay, base * 0.75)
                self.assertLessEqual(delay, base * 1.25)
                self.assertIn("timeout", job.last_error)
            now += int(delay) + 1  # whole seconds, safely past run_after

    def test_retryable_fail_at_max_attempts_is_failed(self) -> None:
        job = self.enqueue(max_attempts=2)
        for seconds in (0, 1000):
            claimed = self.claim(seconds=seconds)
            with at(seconds):
                self.queue.fail(claimed, RuntimeError("timeout"), retryable=True)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(job.attempts, 2)
        self.assertIsNotNone(job.finished_at)


@override_settings(**SENTINELS)
class FailAndRedactTests(JobQueueTestBase):
    def test_non_retryable_fail_is_failed_at_once(self) -> None:
        job = self.enqueue()
        with at(5):
            self.queue.fail(self.claim(), ValueError("bad input"), retryable=False)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.FAILED)
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.finished_at, T0 + dt.timedelta(seconds=5))
        self.assertIn("bad input", job.last_error)
        self.assertIsNone(self.claim(seconds=10_000))

    def test_last_error_truncated_and_redacted(self) -> None:
        rng = random.Random(42)
        secrets = list(SENTINELS.values())
        for case in range(10):
            # Secrets anywhere, including across the 1000-character cut.
            parts = []
            for _ in range(rng.randint(3, 8)):
                parts.append("x" * rng.randint(0, 400))
                parts.append(rng.choice(secrets))
            cut_secret = rng.choice(secrets)
            text = "".join(parts)
            pad = max(0, 990 - len(text))
            text = text + "y" * pad
            text = text[:990] + cut_secret + "z" * 3000
            job = self.enqueue(ref=f"case{case}")
            claimed = self.claim()
            with at(1):
                self.queue.fail(claimed, RuntimeError(text), retryable=False)
            job.refresh_from_db()
            with self.subTest(case=case):
                self.assertLessEqual(len(job.last_error), 1000)
                self.assertGreater(len(job.last_error), 0)
                for secret in secrets:
                    self.assertNotIn(secret, job.last_error)
                    self.assertNotIn(secret[:12], job.last_error)

    def test_redact_replaces_every_secret_and_keeps_text(self) -> None:
        secret = SENTINELS["TRANSCRIPT_LLM_API_KEY"]
        out = redact(f"auth {secret} failed; again {secret}", [secret, ""])
        self.assertNotIn(secret, out)
        self.assertIn("auth", out)
        self.assertIn("failed; again", out)
        self.assertEqual(redact("plain text", []), "plain text")


class RequeueAndProgressTests(JobQueueTestBase):
    def test_requeue_without_counting_attempt(self) -> None:
        job = self.enqueue()
        claimed = self.claim()
        with at(10):
            self.queue.requeue(claimed, delay_s=0, count_attempt=False)
        job.refresh_from_db()
        self.assertEqual(job.status, Job.Status.QUEUED)
        self.assertEqual(job.attempts, 0)
        self.assertEqual(job.run_after, T0 + dt.timedelta(seconds=10))
        self.assertEqual(self.claim(seconds=10).pk, job.pk)

    def test_requeue_with_delay_and_counted_attempt(self) -> None:
        job = self.enqueue()
        with at(10):
            self.queue.requeue(self.claim(), delay_s=45, count_attempt=True)
        job.refresh_from_db()
        self.assertEqual(job.attempts, 1)
        self.assertEqual(job.run_after, T0 + dt.timedelta(seconds=55))
        self.assertIsNone(self.claim(seconds=54))

    def test_progress_merges_fields(self) -> None:
        job = self.enqueue()
        claimed = self.claim()
        self.queue.progress(claimed, stage="units", done=1)
        self.queue.progress(claimed, done=2)
        job.refresh_from_db()
        self.assertEqual(job.progress, {"stage": "units", "done": 2})
