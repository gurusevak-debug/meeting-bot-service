from django.test import TestCase

from bots.bot_controller.closed_caption_manager import ClosedCaptionManager
from bots.bot_controller.transcript_store import TranscriptStore
from bots.models import Meeting, Participant, Utterance


def make_caption(device_id, caption_id, text, is_final, speaker_name="Alice"):
    return {
        "device_id": device_id,
        "caption_id": caption_id,
        "speaker_name": speaker_name,
        "text": text,
        "is_final": is_final,
    }


class TranscriptStoreTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/store-test")
        self.store = TranscriptStore(self.meeting)

    def test_save_creates_participant_and_utterance(self):
        self.store.save_utterance({
            "device_id": "d1", "full_name": "Alice", "text": "Hello",
            "timestamp_ms": 1000, "duration_ms": 200, "is_final": True,
            "source_uuid": "d1-1",
        })
        self.assertEqual(Participant.objects.filter(meeting=self.meeting).count(), 1)
        self.assertEqual(Utterance.objects.filter(meeting=self.meeting).count(), 1)
        utterance = Utterance.objects.get(source_uuid="d1-1")
        self.assertEqual(utterance.text, "Hello")
        self.assertEqual(utterance.participant.full_name, "Alice")

    def test_saving_same_source_uuid_updates_not_duplicates(self):
        base = {
            "device_id": "d1", "full_name": "Alice", "timestamp_ms": 1000,
            "duration_ms": 200, "is_final": True, "source_uuid": "d1-1",
        }
        self.store.save_utterance({**base, "text": "Hello"})
        self.store.save_utterance({**base, "text": "Hello everyone"})  # same source_uuid
        # Still only ONE row, and it has the newer text.
        self.assertEqual(Utterance.objects.filter(source_uuid="d1-1").count(), 1)
        self.assertEqual(Utterance.objects.get(source_uuid="d1-1").text, "Hello everyone")


class CaptionPipelineIntegrationTests(TestCase):
    """The brain (manager) + the saver (store), wired together like real life."""

    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/pipeline")
        store = TranscriptStore(self.meeting)
        self.manager = ClosedCaptionManager(save_utterance_callback=store.save_utterance)

    def test_captions_become_transcript_rows(self):
        # Alice speaks (grows then finalizes), Bob says one final line.
        self.manager.upsert_caption(make_caption("d1", "1", "Hello", is_final=False))
        self.manager.upsert_caption(make_caption("d1", "1", "Hello everyone", is_final=True))
        self.manager.upsert_caption(make_caption("d2", "1", "Hi there", is_final=True, speaker_name="Bob"))
        self.manager.process()

        self.assertEqual(self.meeting.utterances.count(), 2)
        texts = set(self.meeting.utterances.values_list("text", flat=True))
        self.assertEqual(texts, {"Hello everyone", "Hi there"})