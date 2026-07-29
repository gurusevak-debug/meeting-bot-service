from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet.google_meet_adapter import (
    GoogleMeetAdapter,
    TURN_OFF_CAPTIONS_SELECTOR,
    TURN_ON_CAPTIONS_SELECTOR,
    CAPTION_REGION_SELECTOR,
    CAPTION_SPEAKER_SELECTOR,
    CAPTION_TEXT_SELECTOR
)


class EnableCaptionsTests(SimpleTestCase):
    # No database needed — we only test the adapter's decision logic.

    def _adapter(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        adapter.driver = object()  # not None, so the "call start() first" guard passes
        return adapter

    def test_returns_true_if_captions_already_on(self):
        adapter = self._adapter()
        # Pretend the 'Turn off captions' button is already present.
        adapter._find = lambda css: "OFF_BUTTON" if css == TURN_OFF_CAPTIONS_SELECTOR else None
        self.assertTrue(adapter.enable_captions(timeout=5))

    def test_clicks_button_then_confirms(self):
        adapter = self._adapter()
        fake_button = mock.Mock()

        def fake_find(css):
            if css == TURN_OFF_CAPTIONS_SELECTOR:
                return None            # not on yet...
            if css == TURN_ON_CAPTIONS_SELECTOR:
                return fake_button     # ...but the ON button is there
            return None

        adapter._find = fake_find
        adapter._wait_for = mock.Mock(return_value="OFF_BUTTON")  # confirm it turned on

        self.assertTrue(adapter.enable_captions(timeout=5))
        fake_button.click.assert_called_once()

    def test_returns_false_when_button_never_appears(self):
        adapter = self._adapter()
        adapter._find = lambda css: None  # nothing is ever found
        # Patch sleep so the loop doesn't actually wait.
        with mock.patch("bots.google_meet.google_meet_adapter.time.sleep"):
            self.assertFalse(adapter.enable_captions(timeout=0.05))


class ClickJoinButtonTests(SimpleTestCase):
    def test_clicks_the_button_with_matching_text(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")

        wrong = mock.Mock()
        wrong.text = "Cancel"
        join = mock.Mock()
        join.text = "Join now"

        fake_driver = mock.Mock()
        fake_driver.find_elements.return_value = [wrong, join]
        adapter.driver = fake_driver

        result = adapter._click_button_with_text(("Join now", "Ask to join"), timeout=5)
        self.assertTrue(result)
        join.click.assert_called_once()
        wrong.click.assert_not_called()


class ReadCaptionsTests(SimpleTestCase):
    def test_returns_empty_list_when_no_caption_region(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        adapter.driver = object()
        adapter._find = lambda css: None
        self.assertEqual(adapter.read_captions(), [])

    def test_returns_one_dict_per_caption_row(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        adapter.driver = object()

        def make_row(speaker_text, caption_text):
            speaker_el = mock.Mock()
            speaker_el.text = speaker_text
            text_el = mock.Mock()
            text_el.text = caption_text

            def row_find_elements(by, css):
                if css == CAPTION_SPEAKER_SELECTOR:
                    return [speaker_el]
                if css == CAPTION_TEXT_SELECTOR:
                    return [text_el]
                return []

            row = mock.Mock()
            row.find_elements.side_effect = row_find_elements
            return row

        row1 = make_row("Alice", "Hello")
        row2 = make_row("Bob", "Hi")

        region = mock.Mock()
        region.find_elements.return_value = [row1, row2]

        adapter._find = lambda css: region if css == CAPTION_REGION_SELECTOR else None

        self.assertEqual(
            adapter.read_captions(),
            [
                {"speaker_id": "Alice", "speaker_name": "Alice", "text": "Hello"},
                {"speaker_id": "Bob", "speaker_name": "Bob", "text": "Hi"},
            ],
        )

    def test_keeps_only_latest_row_per_speaker(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        adapter.driver = object()

        def make_row(speaker_text, caption_text):
            speaker_el = mock.Mock()
            speaker_el.text = speaker_text
            text_el = mock.Mock()
            text_el.text = caption_text

            def row_find_elements(by, css):
                if css == CAPTION_SPEAKER_SELECTOR:
                    return [speaker_el]
                if css == CAPTION_TEXT_SELECTOR:
                    return [text_el]
                return []

            row = mock.Mock()
            row.find_elements.side_effect = row_find_elements
            return row

        older = make_row("Guru Sevak", "What's up?")
        newer = make_row("Guru Sevak", "Hello!")

        region = mock.Mock()
        region.find_elements.return_value = [older, newer]
        adapter._find = lambda css: region if css == CAPTION_REGION_SELECTOR else None

        self.assertEqual(
            adapter.read_captions(),
            [{"speaker_id": "Guru Sevak", "speaker_name": "Guru Sevak", "text": "Hello!"}],
        )