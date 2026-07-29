from django.test import SimpleTestCase

from bots.bot_controller.closed_caption_manager import ClosedCaptionManager

def make_caption(device_id, caption_id, text, is_final, speaker_name="Alice"):
    from django.test import SimpleTestCase

from bots.bot_controller.closed_caption_manager import ClosedCaptionManager


def make_caption(device_id, caption_id, text, is_final, speaker_name="Alice"):
    """Small helper to build a caption event dict for tests."""
    return {
        "device_id": device_id,
        "caption_id": caption_id,
        "speaker_name": speaker_name,
        "text": text,
        "is_final": is_final,
    }


class ClosedCaptionManagerTests(SimpleTestCase):
    # SimpleTestCase = no database, which is fine because the brain never touches the DB.

    def setUp(self):
        self.saved = []  # our fake database: every saved payload lands here
        self.manager = ClosedCaptionManager(save_utterance_callback=self.saved.append)

    def test_partial_caption_is_not_saved(self):
        self.manager.upsert_caption(make_caption("d1", "1", "Hello", is_final=False))
        self.manager.process()
        self.assertEqual(self.saved, [])  # not final yet -> nothing saved

    def test_final_caption_is_saved_once(self):
        self.manager.upsert_caption(make_caption("d1", "1", "Hello", is_final=False))
        self.manager.upsert_caption(make_caption("d1", "1", "Hello everyone", is_final=True))
        self.manager.process()
        self.assertEqual(len(self.saved), 1)
        self.assertEqual(self.saved[0]["text"], "Hello everyone")
        self.assertEqual(self.saved[0]["source_uuid"], "d1-1")

        # Processing again must NOT save it a second time.
        self.manager.process()
        self.assertEqual(len(self.saved), 1)

    # def test_flush_saves_unfinished_caption(self):
    #     # A caption that never got marked final should still be saved when we flush
    #     # (this happens if the meeting ends mid-sentence).
    #     self.manager.upsert_caption(make_caption("d1", "1", "Half a sen", is_final=False))
    #     self.manager.process()
    #     self.assertEqual(self.saved, [])  # process() ignores unfinished captions
    #     self.manager.flush()
    #     self.assertEqual(len(self.saved), 1)
    #     self.assertEqual(self.saved[0]["text"], "Half a sen")

    def test_two_speakers_make_two_saves(self):
        self.manager.upsert_caption(make_caption("d1", "1", "Hi", is_final=True, speaker_name="Alice"))
        self.manager.upsert_caption(make_caption("d2", "1", "Hello", is_final=True, speaker_name="Bob"))
        self.manager.process()
        self.assertEqual(len(self.saved), 2)
        source_uuids = {p["source_uuid"] for p in self.saved}
        self.assertEqual(source_uuids, {"d1-1", "d2-1"})

class FlushOnlyPersistsFinalTests(SimpleTestCase):
    def test_flush_does_not_save_nonfinal_captions(self):
        from bots.bot_controller.closed_caption_manager import ClosedCaptionManager
        saved = []
        mgr = ClosedCaptionManager(save_utterance_callback=saved.append)
        mgr.upsert_caption({
            "device_id": "You", "caption_id": "7", "speaker_name": "You",
            "text": "half a sentence", "is_final": False,
        })
        mgr.flush()
        self.assertEqual(saved, [])  # nothing non-final should be written