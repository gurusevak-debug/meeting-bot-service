from django.test import SimpleTestCase

from bots.bot_controller.caption_tracker import CaptionTracker


class FakeClock:
    """A pretend clock so tests can control time instead of really waiting."""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class CaptionTrackerTests(SimpleTestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.tracker = CaptionTracker(stable_seconds=3.0, time_func=self.clock)

    def test_growing_text_stays_non_final_same_caption(self):
        e1 = self.tracker.observe("Hello")
        e2 = self.tracker.observe("Hello everyone")
        self.assertFalse(e1[0]["is_final"])
        self.assertFalse(e2[0]["is_final"])
        self.assertEqual(e1[0]["caption_id"], e2[0]["caption_id"])
        self.assertEqual(e2[0]["text"], "Hello everyone")

    def test_stable_text_becomes_final(self):
        self.tracker.observe("Hello everyone")
        self.assertEqual(self.tracker.observe("Hello everyone"), [])  # not stable long enough
        self.clock.advance(3.0)
        events = self.tracker.observe("Hello everyone")
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["is_final"])

    def test_new_sentence_gets_new_caption_id(self):
        first = self.tracker.observe("Hello")
        self.clock.advance(3.0)
        self.tracker.observe("Hello")            # finalize the first caption
        second = self.tracker.observe("How are you")
        self.assertNotEqual(first[0]["caption_id"], second[0]["caption_id"])

    def test_flush_finalizes_current(self):
        self.tracker.observe("Half a sentence")
        events = self.tracker.flush()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["is_final"])
        self.assertEqual(events[0]["text"], "Half a sentence")

    def test_empty_text_is_ignored(self):
        self.assertEqual(self.tracker.observe(""), [])
        self.assertEqual(self.tracker.observe("   "), [])