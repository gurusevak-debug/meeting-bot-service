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
        e1 = self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello"}])
        e2 = self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello everyone"}])
        self.assertFalse(e1[0]["is_final"])
        self.assertFalse(e2[0]["is_final"])
        self.assertEqual(e1[0]["caption_id"], e2[0]["caption_id"])
        self.assertEqual(e2[0]["text"], "Hello everyone")

    def test_stable_text_becomes_final(self):
        self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello everyone"}])
        self.assertEqual(
            self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello everyone"}]), []
        )  # not stable long enough
        self.clock.advance(3.0)
        events = self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello everyone"}])
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["is_final"])

    def test_new_sentence_gets_new_caption_id(self):
        first = self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello"}])
        self.clock.advance(3.0)
        self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Hello"}])  # finalize
        second = self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "How are you"}])
        self.assertNotEqual(first[0]["caption_id"], second[0]["caption_id"])

    def test_flush_finalizes_current(self):
        self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "Half a sentence"}])
        events = self.tracker.flush()
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0]["is_final"])
        self.assertEqual(events[0]["text"], "Half a sentence")

    def test_empty_text_is_ignored(self):
        self.assertEqual(self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": ""}]), [])
        self.assertEqual(self.tracker.observe([{"speaker_id": "s1", "speaker_name": "s1", "text": "   "}]), [])
    
    def test_two_speakers_tracked_independently(self):
        rows = [
            {"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello"},
            {"speaker_id": "s2", "speaker_name": "Bob", "text": "Hi"},
        ]
        events = self.tracker.observe(rows)
        self.assertEqual(len(events), 2)
        self.assertEqual({e["device_id"] for e in events}, {"s1", "s2"})
        self.assertTrue(all(e["is_final"] is False for e in events))

    def test_two_speakers_finalize_same_cycle(self):
        rows = [
            {"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello"},
            {"speaker_id": "s2", "speaker_name": "Bob", "text": "Hi"},
        ]
        self.tracker.observe(rows)
        self.clock.advance(3.0)
        events = self.tracker.observe(rows)  # both stable at once
        self.assertEqual(len(events), 2)
        self.assertTrue(all(e["is_final"] for e in events))
        self.assertEqual({e["device_id"] for e in events}, {"s1", "s2"})

    def test_speaker_row_vanishes_is_finalized(self):
        rows = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello"}]
        self.tracker.observe(rows)
        events = self.tracker.observe([])  # row disappeared from the screen
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["device_id"], "s1")
        self.assertTrue(events[0]["is_final"])

    def test_same_speaker_second_utterance_new_caption_id(self):
        row_hello = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello"}]
        self.tracker.observe(row_hello)
        self.clock.advance(3.0)
        first_events = self.tracker.observe(row_hello)  # finalizes "Hello"

        row_bye = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "Bye"}]
        second_events = self.tracker.observe(row_bye)

        self.assertNotEqual(first_events[0]["caption_id"], second_events[0]["caption_id"])

    def test_blank_rows_are_ignored(self):
        rows = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "   "}]
        self.assertEqual(self.tracker.observe(rows), [])

    def test_within_speaker_append_is_deduped(self):
        row_hello = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello"}]
        self.tracker.observe(row_hello)
        self.clock.advance(3.0)
        first_events = self.tracker.observe(row_hello)  # finalize -> "Hello"
        self.assertEqual(first_events[0]["text"], "Hello")

        row_appended = [{"speaker_id": "s1", "speaker_name": "Alice", "text": "Hello Bye"}]
        self.tracker.observe(row_appended)
        self.clock.advance(3.0)
        second_events = self.tracker.observe(row_appended)  # finalize -> dedupe prefix

        self.assertEqual(second_events[0]["text"], "Bye")
    
    def test_finished_caption_still_on_screen_makes_no_new_lines(self):
        row = [{"speaker_id": "You", "speaker_name": "You", "text": "Test book."}]
        self.tracker.observe(row)          # line appears
        self.clock.advance(3.0)
        finals = self.tracker.observe(row) # unchanged 3s -> finalize once
        self.assertEqual(len(finals), 1)
        self.assertTrue(finals[0]["is_final"])
        first_caption_id = finals[0]["caption_id"]
        # Meet keeps showing the SAME finished caption for many more polls:
        extra = []
        for _ in range(10):
            self.clock.advance(1.0)
            extra += self.tracker.observe(row)
        self.assertEqual(extra, [])        # <-- no new events at all
        # and if the same person says something NEW, it's a new caption id:
        self.clock.advance(1.0)
        nxt = self.tracker.observe([{"speaker_id": "You", "speaker_name": "You", "text": "Bye."}])
        self.assertEqual(len(nxt), 1)
        self.assertNotEqual(nxt[0]["caption_id"], first_caption_id)