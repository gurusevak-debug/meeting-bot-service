from django.test import TestCase

from bots.bot_controller.closed_caption_manager import ClosedCaptionManager
from bots.bot_controller.transcript_store import TranscriptStore
from bots.models import Meeting, Participant, Utterance

from bots.bot_controller.caption_tracker import CaptionTracker

def make_caption(device_id, caption_id, text, is_final, speaker_name="Alice"):
    return {
        "device_id": device_id,
        "caption_id": caption_id,
        "speaker_name": speaker_name,
        "text": text,
        "is_final": is_final,
    }

class FakeClock:
    """A pretend clock so tests can control time instead of really waiting."""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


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


class MultiSpeakerNoOverlapTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/multi-speaker")
        store = TranscriptStore(self.meeting)
        self.manager = ClosedCaptionManager(save_utterance_callback=store.save_utterance)
        self.clock = FakeClock()
        self.tracker = CaptionTracker(stable_seconds=3.0, time_func=self.clock)

    def _feed(self, events):
        for event in events:
            self.manager.upsert_caption(event)

    def test_two_speakers_do_not_overlap_in_one_utterance(self):
        # Step 1: User1 speaks alone and finalizes.
        row1 = [{"speaker_id": "User1", "speaker_name": "User1", "text": "Hello"}]
        self._feed(self.tracker.observe(row1))
        self.clock.advance(3.0)
        self._feed(self.tracker.observe(row1))  # finalizes User1's line
        self.manager.process()

        # Step 2: 5s later, User1's old line is still on screen AND User2 starts talking.
        self.clock.advance(5.0)
        rows = [
            {"speaker_id": "User1", "speaker_name": "User1", "text": "Hello"},
            {"speaker_id": "User2", "speaker_name": "User2", "text": "Hi"},
        ]
        self._feed(self.tracker.observe(rows))
        self.clock.advance(3.0)
        self._feed(self.tracker.observe(rows))
        self.manager.process()

        utterances = list(self.meeting.utterances.order_by("id"))
        texts = [u.text for u in utterances]

        self.assertEqual(len(utterances), 2)
        self.assertEqual(texts, ["Hello", "Hi"])
        self.assertEqual({u.participant.full_name for u in utterances}, {"User1", "User2"})
        for text in texts:
            self.assertFalse("Hello" in text and "Hi" in text)
