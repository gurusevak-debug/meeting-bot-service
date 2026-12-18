"""Dashboard pages, the join form, polling partials and audio ranges (spec tasks 8.1-8.4).

Covers Req 19 (auth, counts, status order, query budget, series, meeting tabs, partials,
CSRF, escaping), Req 20 (join form), Req 21 (progress, live-to-final, newer version) and
Req 19.8 / 21.6 (Range requests for seeking).
"""

from __future__ import annotations

import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from bots.dashboard import queries
from bots.models import (
    Bot,
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    Recording,
    TranscriptLine,
    Translation,
    Utterance,
)
from bots.services.join import JoinRequest, SpeakingBotConflict, join_meeting
from bots.transcription.jobs import JobQueue

URL = "https://meet.google.com/das-hboar-abc"


# Fast hashing: these suites create users in every setUp, and the hash is not what
# they test.
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class DashboardTestBase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.staff = User.objects.create_user("boss", password="pw", is_staff=True)
        self.plain = User.objects.create_user("plain", password="pw")
        self.client = Client()
        self.client.force_login(self.staff)
        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Meet Bot",
                                             title="Daily standup")).bot
        self.meeting = self.bot.meeting
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")

    # ---- fixtures ---------------------------------------------------------------------
    def end_meeting(self) -> None:
        now = timezone.now()
        Bot.objects.filter(pk=self.bot.pk).update(
            state=Bot.State.ENDED, end_reason=Bot.EndReason.MEETING_ENDED,
            last_heartbeat=now - timedelta(minutes=10))
        Meeting.objects.filter(pk=self.meeting.pk).update(
            state=Meeting.State.ENDED, started_at=now - timedelta(minutes=30),
            ended_at=now - timedelta(minutes=5))
        self.meeting.refresh_from_db()
        self.bot.refresh_from_db()

    def make_version(self, status=FinalTranscript.Status.COMPLETED, version=1,
                     current=True, text="hello everyone", suspect=False):
        final = FinalTranscript.objects.create(
            meeting=self.meeting, version=version, status=status, provider="fake",
            model="m1", languages=["en"], completed_at=timezone.now(),
            stats={"attribution_share": {"turn": 1.0}, "source_share": {"caption": 1.0}})
        TranscriptLine.objects.create(
            final_transcript=final, seq=1, start_ms=1000, end_ms=4000,
            participant=self.asha, speaker_name="Asha", text=text, language="en",
            suspect=suspect)
        if current:
            Meeting.objects.filter(pk=self.meeting.pk).update(current_transcript=final)
            self.meeting.refresh_from_db()
        return final

    def meeting_url(self, **params) -> str:
        path = reverse("dashboard:meeting", args=[self.meeting.object_id])
        if not params:
            return path
        query = "&".join(f"{key}={value}" for key, value in params.items())
        return f"{path}?{query}"


class AuthTests(DashboardTestBase):
    """Req 19.1."""

    def test_anonymous_is_redirected_to_the_login_page(self):
        client = Client()
        response = client.get(reverse("dashboard:home"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("dashboard:login"), response["Location"])

    def test_a_non_staff_user_is_redirected_too(self):
        client = Client()
        client.force_login(self.plain)
        response = client.get(reverse("dashboard:home"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("dashboard:login"), response["Location"])

    def test_staff_sees_the_home_page(self):
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)

    def test_the_root_url_redirects_to_the_dashboard(self):
        response = Client().get("/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("dashboard:home"))

    def test_logout_is_post_only(self):
        self.assertEqual(self.client.get(reverse("dashboard:logout")).status_code, 405)
        response = self.client.post(reverse("dashboard:logout"))
        self.assertEqual(response.status_code, 302)

    def test_every_post_needs_a_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        for name in ("dashboard:reprocess", "dashboard:translate"):
            with self.subTest(name=name):
                response = client.post(reverse(name, args=[self.meeting.object_id]), {})
                self.assertEqual(response.status_code, 403)

    def test_an_unknown_meeting_is_404(self):
        self.assertEqual(self.client.get(
            reverse("dashboard:meeting", args=["mtg_nope"])).status_code, 404)


class HomePageTests(DashboardTestBase):
    """Req 19.2, 19.3."""

    def test_counts_and_the_table(self):
        self.end_meeting()
        self.make_version()
        response = self.client.get(reverse("dashboard:home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Daily standup", body)
        self.assertIn("Completed", body)
        self.assertEqual(response.context["counts"]["attempted"], 1)
        self.assertEqual(response.context["counts"]["completed"], 1)

    def test_a_running_occurrence_is_counted_and_listed(self):
        response = self.client.get(reverse("dashboard:home"))
        self.assertEqual(response.context["counts"]["running"], 1)
        self.assertEqual(len(response.context["running"]), 1)
        self.assertIn("Running", response.content.decode())

    def test_ranges_filter_by_display_timezone_day(self):
        self.end_meeting()
        today = self.client.get(reverse("dashboard:home") + "?range=today")
        self.assertEqual(today.context["counts"]["attempted"], 1)
        Meeting.objects.filter(pk=self.meeting.pk).update(
            created_at=timezone.now() - timedelta(days=10))
        today = self.client.get(reverse("dashboard:home") + "?range=today")
        self.assertEqual(today.context["counts"]["attempted"], 0)
        month = self.client.get(reverse("dashboard:home") + "?range=30d")
        self.assertEqual(month.context["counts"]["attempted"], 1)
        every = self.client.get(reverse("dashboard:home") + "?range=all")
        self.assertEqual(every.context["counts"]["attempted"], 1)

    def test_an_unknown_range_falls_back_to_the_default(self):
        response = self.client.get(reverse("dashboard:home") + "?range=nonsense")
        self.assertEqual(response.context["window"].key, queries.DEFAULT_RANGE)

    def test_the_occurrence_table_is_one_query_budget(self):
        self.end_meeting()
        self.make_version()
        for index in range(4):
            other = join_meeting(JoinRequest(
                meeting_url=f"https://meet.google.com/bud-get{index:02d}-abc",
                name="Bot")).bot.meeting
            Meeting.objects.filter(pk=other.pk).update(state=Meeting.State.ENDED)
        window = queries.range_for("all")
        with self.assertNumQueries(5):
            # 1 occurrences + 4 aggregate queries, regardless of how many rows there are.
            queries.occurrence_rows(window)


class StatusOrderTests(DashboardTestBase):
    """Req 19.4: the derivation order, one fixture per status."""

    def status(self) -> str:
        meeting = queries.occurrence_queryset().get(pk=self.meeting.pk)
        return queries.overall_status(meeting)

    def test_running_wins_over_everything(self):
        self.make_version()
        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        self.assertEqual(self.status(), queries.STATUS_RUNNING)

    def test_processing_when_a_job_is_active(self):
        self.end_meeting()
        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        self.assertEqual(self.status(), queries.STATUS_PROCESSING)

    def test_the_current_versions_status(self):
        self.end_meeting()
        for status in (FinalTranscript.Status.COMPLETED, FinalTranscript.Status.PARTIAL,
                       FinalTranscript.Status.FAILED, FinalTranscript.Status.SKIPPED):
            with self.subTest(status=status):
                FinalTranscript.objects.all().delete()
                self.make_version(status=status)
                self.assertEqual(self.status(), status)

    def test_never_admitted(self):
        self.end_meeting()
        Bot.objects.filter(pk=self.bot.pk).update(
            end_reason=Bot.EndReason.NEVER_ADMITTED)
        self.assertEqual(self.status(), queries.STATUS_NEVER_ADMITTED)

    def test_captions_only(self):
        self.end_meeting()
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption", timestamp_ms=1, duration_ms=1,
                                 source_uuid="u1")
        self.assertEqual(self.status(), queries.STATUS_CAPTIONS_ONLY)

    def test_no_data(self):
        self.end_meeting()
        self.assertEqual(self.status(), queries.STATUS_NO_DATA)


class SeriesPageTests(DashboardTestBase):
    """Req 19.5."""

    def test_every_occurrence_of_one_code_is_listed(self):
        self.end_meeting()
        second = join_meeting(JoinRequest(meeting_url=URL + "?authuser=0",
                                           name="Bot 2")).bot.meeting
        response = self.client.get(reverse("dashboard:series",
                                            args=[self.meeting.meeting_key]))
        self.assertEqual(response.status_code, 200)
        ids = [row["meeting"].object_id for row in response.context["rows"]]
        self.assertEqual(ids, [second.object_id, self.meeting.object_id])

    def test_the_date_filter_narrows_the_list(self):
        self.end_meeting()
        tomorrow = (self.meeting.occurrence_date + timedelta(days=1)).isoformat()
        response = self.client.get(
            reverse("dashboard:series", args=[self.meeting.meeting_key])
            + f"?from={tomorrow}")
        self.assertEqual(response.context["rows"], [])


class MeetingPageTests(DashboardTestBase):
    """Req 19.7-19.10, 21.2-21.6."""

    def test_the_transcript_tab_shows_lines_and_flags(self):
        self.end_meeting()
        self.make_version(suspect=True)
        body = self.client.get(self.meeting_url()).content.decode()
        self.assertIn("hello everyone", body)
        self.assertIn("suspect", body)
        self.assertIn("00:00:01", body)

    def test_transcript_text_is_escaped(self):
        self.end_meeting()
        self.make_version(text="<script>alert(1)</script>")
        body = self.client.get(self.meeting_url()).content.decode()
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)

    def test_the_captions_tab_shows_the_caption_rows(self):
        Utterance.objects.create(meeting=self.meeting, participant=self.asha,
                                 text="caption line", timestamp_ms=2000, duration_ms=500,
                                 source_uuid="u1")
        body = self.client.get(self.meeting_url(tab="captions")).content.decode()
        self.assertIn("caption line", body)
        self.assertIn("live captions (draft)", body)

    def test_a_translation_can_be_selected(self):
        self.end_meeting()
        version = self.make_version()
        translation = Translation.objects.create(
            final_transcript=version, language="hi",
            status=Translation.Status.COMPLETED, completed_at=timezone.now())
        from bots.models import TranslationLine

        TranslationLine.objects.create(
            translation=translation,
            line=TranscriptLine.objects.get(final_transcript=version),
            text="सब लोग नमस्ते")
        body = self.client.get(self.meeting_url(lang="hi")).content.decode()
        self.assertIn("सब लोग नमस्ते", body)

    def test_previous_and_next_occurrence_links(self):
        self.end_meeting()
        second = join_meeting(JoinRequest(meeting_url=URL, name="Bot 2")).bot.meeting
        response = self.client.get(reverse("dashboard:meeting",
                                            args=[second.object_id]))
        self.assertEqual(response.context["previous"].pk, self.meeting.pk)
        self.assertIsNone(response.context["following"])

    def test_a_live_bot_links_to_its_session_page_with_a_signed_token(self):
        """The link must carry a token, or the page it opens refuses to load."""
        from bots.signing import verify_access_token

        response = self.client.get(self.meeting_url())
        body = response.content.decode()
        self.assertIn(f"/api/bots/{self.bot.object_id}/session/?token=", body)
        links = response.context["session_links"]
        self.assertEqual(len(links), 1)
        token = links[0]["session_url"].split("token=")[1]
        self.assertTrue(verify_access_token(token, self.bot.object_id))
        for key in ("session_url", "live_url", "talk_url"):
            self.assertIn("token=", links[0][key])
        self.assertIn("Watch the screen and talk", body)

    def test_the_session_token_is_tied_to_that_one_bot(self):
        from bots.signing import verify_access_token

        other = join_meeting(JoinRequest(meeting_url="https://meet.google.com/oth-erbot-xyz",
                                          name="Other")).bot
        links = self.client.get(self.meeting_url()).context["session_links"]
        token = links[0]["session_url"].split("token=")[1]
        self.assertFalse(verify_access_token(token, other.object_id))

    def test_an_ended_bot_gets_no_session_link(self):
        self.end_meeting()
        response = self.client.get(self.meeting_url())
        self.assertEqual(response.context["session_links"], [])
        self.assertNotIn("Watch the screen and talk", response.content.decode())

    def test_the_session_link_actually_opens_the_live_view(self):
        """End to end: the link the page shows is accepted by the API it points at."""
        links = self.client.get(self.meeting_url()).context["session_links"]
        response = self.client.get(links[0]["session_url"])
        self.assertEqual(response.status_code, 200)

    def test_the_processing_tab_shows_jobs_and_stats(self):
        self.end_meeting()
        self.make_version()
        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        body = self.client.get(self.meeting_url(tab="processing")).content.decode()
        self.assertIn("transcribe_meeting", body)
        self.assertIn("Reprocess", body)
        self.assertIn("cost estimate", body)

    def test_a_newer_version_is_announced_not_swapped(self):
        self.end_meeting()
        first = self.make_version(version=1, current=False)
        self.make_version(version=2)
        response = self.client.get(self.meeting_url(version=first.version))
        self.assertTrue(response.context["newer_available"])
        self.assertIn("newer transcript version", response.content.decode())

    def test_an_audio_player_is_offered_for_a_usable_recording(self):
        self.end_meeting()
        Recording.objects.create(meeting=self.meeting, bot=self.bot,
                                 meeting_key=self.meeting.meeting_key,
                                 file_path="a.wav", state=Recording.State.COMPLETED,
                                 sample_rate=16000, channels=1,
                                 started_at=timezone.now(), duration_ms=5000,
                                 size_bytes=100)
        body = self.client.get(self.meeting_url()).content.decode()
        self.assertIn("<audio", body)
        self.assertIn("/audio/", body)

    def test_the_people_tab_links_to_a_person_page(self):
        body = self.client.get(self.meeting_url(tab="people")).content.decode()
        self.assertIn(reverse("dashboard:person",
                              args=[self.meeting.object_id, self.asha.pk]), body)

    def test_the_person_page_lists_that_persons_lines(self):
        self.end_meeting()
        self.make_version()
        response = self.client.get(reverse("dashboard:person",
                                            args=[self.meeting.object_id, self.asha.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn("hello everyone", response.content.decode())


class PartialTests(DashboardTestBase):
    """Req 19.6, 21.3, 21.4: the fragments the page polls."""

    def test_counts_and_running_partials_render(self):
        for name in ("dashboard:partial-counts", "dashboard:partial-running"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)

    def test_the_meeting_state_partial_carries_data_state(self):
        response = self.client.get(reverse("dashboard:partial-meeting-state",
                                            args=[self.meeting.object_id]))
        self.assertIn('data-state="live"', response.content.decode())
        self.end_meeting()
        self.make_version()
        response = self.client.get(reverse("dashboard:partial-meeting-state",
                                            args=[self.meeting.object_id]))
        self.assertIn('data-state="final"', response.content.decode())

    def test_the_progress_partial_shows_the_phase_and_a_bar(self):
        self.end_meeting()
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        JobQueue().progress(job, phase="transcribing", units_total=4, units_done=1)
        Job.objects.filter(pk=job.pk).update(status=Job.Status.RUNNING,
                                             started_at=timezone.now()
                                             - timedelta(seconds=30))
        body = self.client.get(reverse("dashboard:partial-progress",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertIn("transcribing", body)
        self.assertIn("<progress", body)
        self.assertIn("unit 1 of 4", body)

    def test_a_queued_job_nobody_claimed_says_the_worker_is_not_running(self):
        """The bug behind "processing for ever": no worker, and the page never said so."""
        self.end_meeting()
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        Job.objects.filter(pk=job.pk).update(
            run_after=timezone.now() - timedelta(minutes=10))
        body = self.client.get(reverse("dashboard:partial-progress",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertIn("no worker has picked it up", body)
        self.assertIn("TRANSCRIPT_LLM_API_KEY", body)

    def test_a_job_that_is_merely_due_is_not_called_stale(self):
        self.end_meeting()
        JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        body = self.client.get(reverse("dashboard:partial-progress",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertNotIn("no worker has picked it up", body)

    def test_a_running_job_is_not_called_stale(self):
        self.end_meeting()
        job = JobQueue().enqueue(Job.Kind.TRANSCRIBE_MEETING, meeting=self.meeting)
        Job.objects.filter(pk=job.pk).update(
            status=Job.Status.RUNNING, started_at=timezone.now(),
            heartbeat_at=timezone.now(),
            run_after=timezone.now() - timedelta(minutes=10))
        body = self.client.get(reverse("dashboard:partial-progress",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertNotIn("no worker has picked it up", body)

    def test_a_failed_job_shows_the_reason_and_reprocess_hint(self):
        self.end_meeting()
        self.make_version(status=FinalTranscript.Status.FAILED)
        body = self.client.get(reverse("dashboard:partial-progress",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertIn("Reprocess", body)

    def test_the_transcript_partial_renders_the_lines(self):
        self.end_meeting()
        self.make_version()
        body = self.client.get(reverse("dashboard:partial-transcript",
                                        args=[self.meeting.object_id])).content.decode()
        self.assertIn("hello everyone", body)

    def test_partials_need_staff_too(self):
        client = Client()
        response = client.get(reverse("dashboard:partial-counts"))
        self.assertEqual(response.status_code, 302)


class ActionTests(DashboardTestBase):
    def test_reprocess_queues_a_job_and_reports_it(self):
        self.end_meeting()
        response = self.client.post(
            reverse("dashboard:reprocess", args=[self.meeting.object_id]),
            {"reuse_unit_results": "1"}, follow=True)
        self.assertEqual(response.status_code, 200)
        job = Job.objects.get(kind=Job.Kind.TRANSCRIBE_MEETING)
        self.assertTrue(job.payload["reuse_unit_results"])
        self.assertIn(f"Transcript job {job.pk} queued", response.content.decode())

    def test_reprocess_refuses_while_recording(self):
        Recording.objects.create(meeting=self.meeting, bot=self.bot,
                                 meeting_key=self.meeting.meeting_key, file_path="a.wav",
                                 state=Recording.State.RECORDING, sample_rate=16000,
                                 channels=1, started_at=timezone.now())
        Bot.objects.filter(pk=self.bot.pk).update(role=Bot.Role.TRANSCRIBER,
                                                  state=Bot.State.JOINED,
                                                  last_heartbeat=timezone.now())
        response = self.client.post(
            reverse("dashboard:reprocess", args=[self.meeting.object_id]), {}, follow=True)
        self.assertIn("still being recorded", response.content.decode())
        self.assertFalse(Job.objects.filter(kind=Job.Kind.TRANSCRIBE_MEETING).exists())

    @override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"],
                       TRANSCRIPT_TEXT_MODEL="gpt-text")
    def test_translate_queues_a_job(self):
        self.end_meeting()
        self.make_version()
        response = self.client.post(
            reverse("dashboard:translate", args=[self.meeting.object_id]),
            {"language": "hi"}, follow=True)
        self.assertTrue(Job.objects.filter(kind=Job.Kind.TRANSLATE).exists())
        self.assertIn("Translation job", response.content.decode())

    @override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"],
                       TRANSCRIPT_TEXT_MODEL="")
    def test_translate_without_a_text_model_says_so(self):
        self.end_meeting()
        self.make_version()
        response = self.client.post(
            reverse("dashboard:translate", args=[self.meeting.object_id]),
            {"language": "hi"}, follow=True)
        self.assertIn("TRANSCRIPT_TEXT_MODEL", response.content.decode())
        self.assertFalse(Job.objects.filter(kind=Job.Kind.TRANSLATE).exists())


class JoinFormTests(DashboardTestBase):
    """Req 20."""

    def post_join(self, **fields):
        data = {"meeting_url": "https://meet.google.com/new-defg-hij",
                "title": "Retro", "name": "Meet Bot", "max_minutes": 30}
        data.update(fields)
        return self.client.post(reverse("dashboard:join"), data, follow=True)

    def test_the_form_calls_the_join_service_and_redirects(self):
        with mock.patch("bots.views.spawn_bot_process") as spawn:
            response = self.post_join()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(spawn.called)
        meeting = Meeting.objects.get(meeting_key="new-defg-hij")
        self.assertEqual(meeting.title, "Retro")
        body = response.content.decode()
        self.assertIn("is joining as the transcriber", body)
        self.assertIn(meeting.object_id, body)

    def test_a_listener_is_named_as_an_idle_listener(self):
        join_meeting(JoinRequest(meeting_url="https://meet.google.com/new-defg-hij",
                                  name="First"))
        with mock.patch("bots.views.spawn_bot_process"):
            response = self.post_join()
        self.assertIn("idle listener", response.content.decode())

    def test_only_google_meet_urls_are_accepted(self):
        response = self.client.post(reverse("dashboard:join"),
                                     {"meeting_url": "https://zoom.us/j/123",
                                      "max_minutes": 30})
        self.assertEqual(response.status_code, 200)
        self.assertIn("must start with https://meet.google.com/",
                      response.content.decode())
        self.assertFalse(Meeting.objects.filter(meeting_key="123").exists())

    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="", LIVEKIT_API_KEY="",
                       LIVEKIT_API_SECRET="")
    def test_a_speaking_bot_is_refused_when_voice_is_not_configured(self):
        """Same order as the join API: no row is created when voice cannot work."""
        with mock.patch("bots.views.spawn_bot_process") as spawn:
            response = self.post_join(can_speak="1")
        body = response.content.decode()
        self.assertIn("Voice is not configured", body)
        self.assertIn("LIVEKIT_API_KEY", body)
        spawn.assert_not_called()
        self.assertFalse(Meeting.objects.filter(meeting_key="new-defg-hij").exists())

    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.test",
                       LIVEKIT_API_KEY="key", LIVEKIT_API_SECRET="secret")
    def test_a_speaking_bot_starts_when_voice_is_configured(self):
        with mock.patch("bots.views.spawn_bot_process") as spawn:
            response = self.post_join(can_speak="1")
        self.assertTrue(spawn.called)
        self.assertTrue(Meeting.objects.filter(meeting_key="new-defg-hij").exists())
        self.assertIn("is joining as", response.content.decode())

    def test_a_speaking_conflict_is_shown_as_a_message(self):
        with mock.patch("bots.dashboard.views.join_meeting",
                        side_effect=SpeakingBotConflict("bot_other")):
            response = self.post_join(can_speak="1")
        self.assertIn("already has a speaking bot", response.content.decode())

    @override_settings(TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"])
    def test_an_invalid_language_is_shown_on_the_field(self):
        response = self.post_join(translate_to="xx")
        self.assertIn("Unsupported language code", response.content.decode())
        self.assertFalse(Meeting.objects.filter(meeting_key="new-defg-hij").exists())


class AudioRangeTests(DashboardTestBase):
    """Req 19.8, 21.6: single byte ranges for seeking, 416 for nonsense."""

    def setUp(self):
        super().setUp()
        self.root = Path(tempfile.mkdtemp(prefix="meetbot-dash-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(RECORDINGS_DIR=self.root)
        override.enable()
        self.addCleanup(override.disable)
        relative = "das-hboar-abc/rec.wav"
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        self.payload = bytes(range(256)) * 4            # 1024 bytes
        path.write_bytes(self.payload)
        self.recording = Recording.objects.create(
            meeting=self.meeting, bot=self.bot, meeting_key=self.meeting.meeting_key,
            file_path=relative, state=Recording.State.COMPLETED, sample_rate=16000,
            channels=1, started_at=timezone.now(), duration_ms=1000,
            size_bytes=len(self.payload))
        self.path = f"/api/recordings/{self.recording.object_id}/audio/"

    def test_a_whole_file_is_served_with_accept_ranges(self):
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Accept-Ranges"], "bytes")
        self.assertEqual(b"".join(response.streaming_content), self.payload)

    def test_a_byte_range_gives_206_and_that_slice(self):
        response = self.client.get(self.path, HTTP_RANGE="bytes=10-19")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], f"bytes 10-19/{len(self.payload)}")
        self.assertEqual(b"".join(response.streaming_content), self.payload[10:20])

    def test_an_open_ended_range_runs_to_the_end(self):
        response = self.client.get(self.path, HTTP_RANGE="bytes=1000-")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b"".join(response.streaming_content), self.payload[1000:])

    def test_a_suffix_range_is_supported(self):
        response = self.client.get(self.path, HTTP_RANGE="bytes=-24")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b"".join(response.streaming_content), self.payload[-24:])

    def test_an_unsatisfiable_range_is_416(self):
        response = self.client.get(self.path, HTTP_RANGE="bytes=5000-6000")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response["Content-Range"], f"bytes */{len(self.payload)}")

    def test_a_multi_range_request_is_served_whole(self):
        # One range only: a multi-range header is ignored and the whole file is sent.
        response = self.client.get(self.path, HTTP_RANGE="bytes=0-9,20-29")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), self.payload)

    def test_a_nonsense_range_header_is_ignored(self):
        response = self.client.get(self.path, HTTP_RANGE="pages=1-2")
        self.assertEqual(response.status_code, 200)

    def test_anonymous_cannot_play_the_audio(self):
        self.assertIn(Client().get(self.path).status_code, (401, 403))

    def test_a_non_staff_session_cannot_play_the_audio(self):
        client = Client()
        client.force_login(self.plain)
        self.assertEqual(client.get(self.path).status_code, 403)
