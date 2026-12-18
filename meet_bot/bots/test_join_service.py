"""Join_Service outcomes (post-meeting-llm-transcript task 1.3; Req 1.2-1.7, 1.11, 2.1, 17.2).

Runs `bots.services.join.join_meeting` against the real ORM: created / joined / reopened /
stale-end, title copy, option merge and rollback on rejection.
"""

from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from bots.models import Bot, Meeting, MeetingAuditLog
from bots.services import occurrences
from bots.services.join import JoinRequest, SpeakingBotConflict, join_meeting

URL = "https://meet.google.com/abc-defg-hij"
KEY = "abc-defg-hij"


def join(url: str = URL, **kwargs):
    return join_meeting(JoinRequest(meeting_url=url, **kwargs))


def ago(seconds: int):
    return timezone.now() - timedelta(seconds=seconds)


@override_settings(TRANSCRIPT_STALE_MEETING_SECONDS=300, MEETING_REJOIN_GRACE_SECONDS=300,
                   DISPLAY_TIME_ZONE="UTC", TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi", "fr"],
                   TRANSCRIPT_ENABLED=True)
class JoinMeetingTests(TestCase):
    def end_occurrence(self, meeting: Meeting, reason: str, ended_ago: int = 60) -> None:
        meeting.bots.update(state=Bot.State.FAILED, end_reason=reason)
        Meeting.objects.filter(pk=meeting.pk).update(state=Meeting.State.ENDED,
                                                     ended_at=ago(ended_ago))

    def expected_next_index(self, previous: Meeting, current: Meeting) -> int:
        # Guard against the test running across midnight in the display zone.
        return previous.occurrence_index + 1 \
            if previous.occurrence_date == current.occurrence_date else 1

    # ---- created / joined -----------------------------------------------------------
    def test_first_join_creates_occurrence_1_with_a_transcriber(self):
        result = join(name="First")
        meeting = result.meeting
        self.assertEqual(result.outcome, "created")
        self.assertEqual((meeting.meeting_key, meeting.state), (KEY, Meeting.State.ACTIVE))
        self.assertEqual(meeting.occurrence_index, 1)
        self.assertEqual(meeting.occurrence_date, timezone.now().date())
        self.assertEqual(result.bot.role, Bot.Role.TRANSCRIBER)
        self.assertIsNotNone(result.bot.last_heartbeat)

    def test_url_variants_join_the_same_occurrence_as_listeners(self):
        first = join()
        for url in (URL.upper(), URL + "/?authuser=2", "meet.google.com/abc-defg-hij#x"):
            with self.subTest(url=url):
                result = join(url)
                self.assertEqual(result.outcome, "joined")
                self.assertEqual(result.meeting.pk, first.meeting.pk)
                self.assertEqual(result.bot.role, Bot.Role.LISTENER)
        self.assertEqual(Meeting.objects.count(), 1)

    def test_dead_transcriber_lets_the_next_bot_transcribe(self):
        first = join()
        Bot.objects.filter(pk=first.bot.pk).update(last_heartbeat=ago(90))
        result = join()
        self.assertEqual(result.outcome, "joined")   # 90 s < stale time: same occurrence
        self.assertEqual(result.bot.role, Bot.Role.TRANSCRIBER)

    # ---- stale end (Req 1.4) --------------------------------------------------------
    def test_stale_occurrence_is_ended_and_a_new_one_created(self):
        old = join().meeting
        dead = old.bots.get()
        Bot.objects.filter(pk=dead.pk).update(state=Bot.State.JOINED, last_heartbeat=ago(400))
        done = Bot.objects.create(meeting=old, role=Bot.Role.LISTENER, state=Bot.State.ENDED,
                                  end_reason=Bot.EndReason.MEETING_ENDED,
                                  last_heartbeat=ago(1000))
        with mock.patch.object(occurrences, "_enqueue_finish_check") as enqueue:
            result = join()
        old.refresh_from_db()
        dead.refresh_from_db()
        done.refresh_from_db()
        self.assertEqual(old.state, Meeting.State.ENDED)
        self.assertAlmostEqual(old.ended_at.timestamp(), ago(400).timestamp(), delta=5)
        self.assertEqual((dead.state, dead.end_reason),
                         (Bot.State.FAILED, Bot.EndReason.LOST_HEARTBEAT))
        self.assertEqual((done.state, done.end_reason),
                         (Bot.State.ENDED, Bot.EndReason.MEETING_ENDED))
        enqueue.assert_called_once_with(old)
        self.assertEqual(result.outcome, "created")
        self.assertNotEqual(result.meeting.pk, old.pk)
        self.assertEqual(result.meeting.occurrence_index,
                         self.expected_next_index(old, result.meeting))
        self.assertEqual(Meeting.objects.filter(meeting_key=KEY, state="active").count(), 1)

    # ---- reopen (Req 1.6, 1.7) ------------------------------------------------------
    def test_abnormal_recent_end_is_reopened_with_audit_log(self):
        old = join(title="Standup").meeting
        self.end_occurrence(old, Bot.EndReason.CONNECTION_LOST)
        result = join()
        old.refresh_from_db()
        self.assertEqual(result.outcome, "reopened")
        self.assertEqual(result.meeting.pk, old.pk)
        self.assertEqual((old.state, old.ended_at, old.reopen_count),
                         (Meeting.State.ACTIVE, None, 1))
        self.assertEqual((old.occurrence_date, old.occurrence_index),
                         (result.meeting.occurrence_date, 1))
        self.assertEqual(result.bot.role, Bot.Role.TRANSCRIBER)
        log = MeetingAuditLog.objects.get(meeting=old)
        self.assertEqual(log.action, "reopened")
        self.assertEqual(log.detail["reopen_count"], 1)

    def test_normal_or_old_end_is_not_reopened_and_title_is_copied(self):
        cases = [(Bot.EndReason.MEETING_ENDED, 60), (Bot.EndReason.ALONE, 60),
                 (Bot.EndReason.ERROR, 301)]
        for n, (reason, ended_ago) in enumerate(cases):
            with self.subTest(reason=reason, ended_ago=ended_ago):
                url = f"https://meet.google.com/abc-defg-h{'xyz'[n]}j"
                old = join(url, title="Daily").meeting
                self.end_occurrence(old, reason, ended_ago)
                result = join(url)
                self.assertEqual(result.outcome, "created")
                self.assertEqual(result.meeting.title, "Daily")
                self.assertEqual(result.meeting.occurrence_index,
                                 self.expected_next_index(old, result.meeting))
                old.refresh_from_db()
                self.assertEqual(old.reopen_count, 0)

    def test_request_title_wins_over_copied_title(self):
        old = join(title="Daily").meeting
        self.end_occurrence(old, Bot.EndReason.MEETING_ENDED)
        self.assertEqual(join(title="Retro").meeting.title, "Retro")

    # ---- options (Req 17.2) ---------------------------------------------------------
    def test_options_merge_into_the_active_occurrence(self):
        with allow_callback_urls():
            join(post_process=False, translate_to=("hi",),
                 callback_url="https://a.example/x")
            result = join(title="Named later", post_process=True,
                          translate_to=("fr", "hi"), language_hints=("en",),
                          callback_url="https://b.example/x")
        meeting = Meeting.objects.get(pk=result.meeting.pk)
        self.assertTrue(meeting.post_process)
        self.assertEqual(meeting.title, "Named later")
        self.assertEqual(meeting.options, {
            "translate_to": ["hi", "fr"], "language_hints": ["en"],
            "callback_urls": ["https://a.example/x", "https://b.example/x"]})

    def test_explicit_post_process_false_on_create(self):
        self.assertFalse(join(post_process=False).meeting.post_process)
        with override_settings(TRANSCRIPT_ENABLED=False):
            self.assertFalse(join("https://meet.google.com/zzz-yyyy-xxx").meeting.post_process)

    def test_unknown_language_is_rejected_before_anything_is_written(self):
        with self.assertRaises(ValidationError) as ctx:
            join(language_hints=("en", "xx"))
        self.assertIn("xx", str(ctx.exception.message_dict["language_hints"]))
        self.assertEqual((Meeting.objects.count(), Bot.objects.count()), (0, 0))

    def test_option_cap_rolls_back_a_create(self):
        callbacks = tuple(f"https://h{i}.example/x" for i in range(5))
        first = join()
        Meeting.objects.filter(pk=first.meeting.pk).update(options={"callback_urls": callbacks})
        with allow_callback_urls(), self.assertRaises(ValidationError):
            join(callback_url="https://h9.example/x")
        self.assertEqual(Bot.objects.count(), 1)
        # A new occurrence is rolled back as well.
        self.end_occurrence(first.meeting, Bot.EndReason.MEETING_ENDED)
        with mock.patch.object(occurrences, "MAX_OPTION_ENTRIES", 0), \
                self.assertRaises(ValidationError):
            join(translate_to=("en",))
        self.assertEqual(Meeting.objects.count(), 1)
        self.assertEqual(Bot.objects.count(), 1)

    # ---- speaking claim (Req 2.8, livekit-only-voice Req 3) -------------------------
    def test_speaking_conflict_rolls_back_a_create(self):
        """A conflict found after the occurrence was created must undo the create."""
        real_create = occurrences.create
        holder: dict = {}

        def create_with_racing_speaker(*args, **kwargs):
            meeting = real_create(*args, **kwargs)
            holder["bot"] = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                               state=Bot.State.JOINED, can_speak=True,
                                               last_heartbeat=timezone.now())
            return meeting

        with mock.patch.object(occurrences, "create", side_effect=create_with_racing_speaker), \
                self.assertRaises(SpeakingBotConflict) as ctx:
            join(can_speak=True)
        self.assertEqual(ctx.exception.existing_object_id, holder["bot"].object_id)
        self.assertEqual((Meeting.objects.count(), Bot.objects.count()), (0, 0))

    def test_speaking_conflict_rolls_back_a_stale_end(self):
        old = join(can_speak=True).meeting
        Bot.objects.filter(meeting=old).update(last_heartbeat=ago(400))
        racing = {}

        def create_with_racing_speaker(*args, **kwargs):
            meeting = Meeting.objects.create(
                meeting_url=URL, meeting_key=KEY, occurrence_date=timezone.now().date(),
                occurrence_index=99)
            racing["bot"] = Bot.objects.create(meeting=meeting, role=Bot.Role.TRANSCRIBER,
                                               state=Bot.State.JOINED, can_speak=True,
                                               last_heartbeat=timezone.now())
            return meeting

        with mock.patch.object(occurrences, "create", side_effect=create_with_racing_speaker), \
                self.assertRaises(SpeakingBotConflict):
            join(can_speak=True)
        old.refresh_from_db()
        self.assertEqual(old.state, Meeting.State.ACTIVE)
        self.assertEqual(old.bots.get().end_reason, "")
        self.assertEqual(Meeting.objects.count(), 1)

# ---- webhook callback URLs in tests (task 7.4) -----------------------------------------
# A join with a callback_url now needs WEBHOOK_SIGNING_SECRET and a host that resolves to a
# public address (Req 23.4, 23.6). `allow_callback_urls()` gives both, offline.
WEBHOOK_TEST_SECRET = "whsec-test"
WEBHOOK_TEST_ADDRESS = "93.184.216.34"


def allow_callback_urls():
    """Context manager: a signing secret plus DNS that answers with a public address."""
    import contextlib
    import socket
    from unittest import mock

    from django.test import override_settings

    from bots.transcription import webhooks

    @contextlib.contextmanager
    def _allow():
        with override_settings(WEBHOOK_SIGNING_SECRET=WEBHOOK_TEST_SECRET,
                               WEBHOOK_ALLOWED_HOSTS=[]), \
             mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: [
                                   (socket.AF_INET, socket.SOCK_STREAM,
                                    socket.IPPROTO_TCP, "",
                                    (WEBHOOK_TEST_ADDRESS, port))]):
            yield

    return _allow()
