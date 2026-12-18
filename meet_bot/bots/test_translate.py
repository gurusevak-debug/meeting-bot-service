"""Translations (spec tasks 7.3, 7.6; Req 15).

**Property 13: Translation alignment** - a completed Translation has exactly one line per
line of the version it translates, with the speaker and timing of the original.
**Validates: Requirement 15.9**

The Text_Provider is a scripted fake, so nothing reaches the network.
"""

from __future__ import annotations

import json
import random
import threading

from django.test import TestCase, override_settings
from django.utils import timezone

from bots.models import (
    FinalTranscript,
    Job,
    Meeting,
    Participant,
    TranscriptLine,
    Translation,
    TranslationLine,
)
from bots.services.join import JoinRequest, join_meeting
from bots.transcription import pipeline, translate as translate_mod
from bots.transcription.jobs import JobContext, JobQueue, PermanentJobError
from bots.transcription.providers.base import ProviderError
from bots.transcription.providers.fake import FakeTextProvider

URL = "https://meet.google.com/tra-nslate-abc"
SETTINGS = dict(TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"], TRANSCRIPT_TEXT_MODEL="gpt-text",
                TRANSCRIPT_LLM_API_KEY="sk-test", TRANSCRIPT_TRANSLATION_BATCH_LINES=200)


def echo_handler(prefix: str = "T:"):
    """A fake that answers every line with a prefixed copy, keeping the ids."""
    def handler(user: str) -> dict:
        payload = json.loads(user)
        return {"lines": [{"id": line["id"], "text": f"{prefix}{line['text']}"}
                          for line in payload["lines"]]}
    return handler


@override_settings(**SETTINGS)
class TranslateTestBase(TestCase):
    def setUp(self):
        self.text = FakeTextProvider(handler=echo_handler())
        pipeline.set_provider_factories(text=lambda: self.text)
        self.addCleanup(pipeline.set_provider_factories, None, None)
        self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Bot")).bot
        self.meeting = self.bot.meeting
        self.asha = Participant.objects.create(meeting=self.meeting, uuid="Asha",
                                               full_name="Asha")
        self.version = FinalTranscript.objects.create(
            meeting=self.meeting, version=1, status=FinalTranscript.Status.COMPLETED,
            languages=["en"], completed_at=timezone.now())
        Meeting.objects.filter(pk=self.meeting.pk).update(current_transcript=self.version)
        self.meeting.refresh_from_db()

    def add_line(self, seq: int, text: str, language: str = "en") -> TranscriptLine:
        return TranscriptLine.objects.create(
            final_transcript=self.version, seq=seq, start_ms=seq * 1000,
            end_ms=seq * 1000 + 900, participant=self.asha, speaker_name="Asha",
            text=text, language=language)

    def run_job(self, language: str = "hi") -> dict:
        job = translate_mod.enqueue(self.version, language)
        return translate_mod.handle_translate(job, JobContext(job, JobQueue(),
                                                               threading.Event()))


class TranslateJobTests(TranslateTestBase):
    def test_every_line_is_translated_and_stored(self):
        self.add_line(1, "hello")
        self.add_line(2, "how are you")
        result = self.run_job()
        translation = Translation.objects.get(final_transcript=self.version, language="hi")
        self.assertEqual(translation.status, Translation.Status.COMPLETED)
        self.assertEqual(result["lines"], 2)
        self.assertEqual(
            sorted(TranslationLine.objects.filter(translation=translation)
                   .values_list("text", flat=True)),
            ["T:hello", "T:how are you"])

    def test_lines_already_in_the_target_language_are_copied(self):
        self.add_line(1, "नमस्ते", language="hi")
        self.add_line(2, "hello", language="en")
        self.run_job("hi")
        sent = json.loads(self.text.calls[0]["user"])["lines"]
        self.assertEqual([line["text"] for line in sent], ["hello"])
        texts = dict(TranslationLine.objects.values_list("line__seq", "text"))
        self.assertEqual(texts[1], "नमस्ते")      # copied, no model call
        self.assertEqual(texts[2], "T:hello")

    def test_the_speaker_and_timing_come_from_the_original_line(self):
        line = self.add_line(1, "hello")
        self.run_job()
        stored = TranslationLine.objects.get()
        self.assertEqual(stored.line_id, line.pk)
        self.assertEqual((stored.line.start_ms, stored.line.end_ms, stored.line.speaker_name),
                         (1000, 1900, "Asha"))

    def test_batches_respect_the_setting(self):
        for seq in range(1, 6):
            self.add_line(seq, f"line {seq}")
        with override_settings(TRANSCRIPT_TRANSLATION_BATCH_LINES=2):
            self.run_job()
        self.assertEqual(len(self.text.calls), 3)
        self.assertEqual(TranslationLine.objects.count(), 5)

    def test_a_wrong_id_set_is_retried_once_then_the_translation_fails(self):
        self.add_line(1, "hello")
        self.text.handler = None
        self.text.script = [{"lines": [{"id": 999, "text": "wrong"}]},
                            {"lines": [{"id": 998, "text": "wrong again"}]}]
        result = self.run_job()
        self.assertEqual(result["reason"], translate_mod.BATCH_FAILED)
        translation = Translation.objects.get()
        self.assertEqual(translation.status, Translation.Status.FAILED)
        # Req 15.6: a partial translation is never stored.
        self.assertEqual(TranslationLine.objects.count(), 0)

    def test_a_provider_error_fails_the_translation(self):
        self.add_line(1, "hello")
        self.text.handler = None
        self.text.script = [ProviderError("500", status=500),
                            ProviderError("500", status=500)]
        result = self.run_job()
        self.assertEqual(result["reason"], translate_mod.BATCH_FAILED)
        self.assertEqual(TranslationLine.objects.count(), 0)

    def test_a_missing_text_model_fails_the_job_with_a_named_reason(self):
        self.add_line(1, "hello")
        with override_settings(TRANSCRIPT_TEXT_MODEL=""):
            result = self.run_job()
        self.assertEqual(result["reason"], translate_mod.TEXT_MODEL_MISSING)
        self.assertEqual(Translation.objects.get().status, Translation.Status.FAILED)

    def test_an_existing_completed_translation_is_not_redone(self):
        self.add_line(1, "hello")
        self.run_job()
        calls = len(self.text.calls)
        Job.objects.filter(kind=Job.Kind.TRANSLATE).update(status=Job.Status.DONE)
        result = self.run_job()
        self.assertEqual(result["skipped"], "already_translated")
        self.assertEqual(len(self.text.calls), calls)

    def test_a_disallowed_language_is_a_permanent_failure(self):
        self.add_line(1, "hello")
        job = JobQueue().enqueue(Job.Kind.TRANSLATE, meeting=self.meeting,
                                 ref=f"{self.version.object_id}:xx",
                                 payload={"final_transcript": self.version.object_id,
                                          "language": "xx"})
        with self.assertRaises(PermanentJobError):
            translate_mod.handle_translate(job, JobContext(job, JobQueue(),
                                                            threading.Event()))

    def test_a_version_without_lines_fails(self):
        result = self.run_job()
        self.assertEqual(result["reason"], translate_mod.NO_LINES)


class AutoEnqueueTests(TranslateTestBase):
    def test_the_occurrences_translate_to_is_queued(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(
            options={"translate_to": ["hi"], "language_hints": [], "callback_urls": []})
        self.meeting.refresh_from_db()
        self.version.meeting = self.meeting
        queued = translate_mod.enqueue_for_version(self.version)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].payload["language"], "hi")

    @override_settings(TRANSCRIPT_DEFAULT_TRANSLATIONS=["en"])
    def test_the_configured_defaults_are_queued(self):
        queued = translate_mod.enqueue_for_version(self.version)
        self.assertEqual([job.payload["language"] for job in queued], ["en"])

    @override_settings(TRANSCRIPT_DEFAULT_TRANSLATIONS=["xx"])
    def test_a_disallowed_default_is_ignored(self):
        self.assertEqual(translate_mod.enqueue_for_version(self.version), [])

    @override_settings(TRANSCRIPT_DEFAULT_TRANSLATIONS=["hi"])
    def test_a_processing_version_queues_nothing(self):
        FinalTranscript.objects.filter(pk=self.version.pk).update(
            status=FinalTranscript.Status.PROCESSING)
        self.version.refresh_from_db()
        self.assertEqual(translate_mod.enqueue_for_version(self.version), [])

    @override_settings(TRANSCRIPT_DEFAULT_TRANSLATIONS=["hi"])
    def test_an_existing_translation_is_not_queued_again(self):
        Translation.objects.create(final_transcript=self.version, language="hi",
                                    status=Translation.Status.COMPLETED,
                                    completed_at=timezone.now())
        self.assertEqual(translate_mod.enqueue_for_version(self.version), [])


class TranslationAlignmentPropertyTests(TranslateTestBase):
    """Property 13: the line ids of a completed Translation match the version's."""

    SEEDS = range(12)

    def test_property_13_translation_alignment(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                TranslationLine.objects.all().delete()
                Translation.objects.all().delete()
                TranscriptLine.objects.filter(final_transcript=self.version).delete()
                Job.objects.filter(kind=Job.Kind.TRANSLATE).update(
                    status=Job.Status.DONE)
                self.text.calls.clear()
                count = rng.randint(1, 12)
                for seq in range(1, count + 1):
                    self.add_line(seq, f"line {seq} of {count}",
                                  language=rng.choice(["en", "hi", "und"]))
                with override_settings(
                        TRANSCRIPT_TRANSLATION_BATCH_LINES=rng.choice([1, 3, 200])):
                    self.run_job("hi")
                translation = Translation.objects.get(final_transcript=self.version,
                                                      language="hi")
                self.assertEqual(translation.status, Translation.Status.COMPLETED)
                line_ids = set(TranscriptLine.objects.filter(
                    final_transcript=self.version).values_list("pk", flat=True))
                translated_ids = set(TranslationLine.objects.filter(
                    translation=translation).values_list("line_id", flat=True))
                self.assertEqual(translated_ids, line_ids)
                for stored in TranslationLine.objects.filter(translation=translation):
                    self.assertEqual(stored.line.speaker_name, "Asha")
                    self.assertTrue(stored.text)
