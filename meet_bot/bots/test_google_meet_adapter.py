from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet.activity_js import CONNECTION_LOST_PHRASES, MEETING_ENDED_PHRASES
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
        """Confirmation is now "the page shows captions are on", not a stubbed wait."""
        adapter = self._adapter()
        state = {"on": False}
        fake_button = mock.Mock()
        fake_button.click.side_effect = lambda: state.update(on=True)

        def fake_find(css):
            if css == TURN_OFF_CAPTIONS_SELECTOR:
                return "OFF_BUTTON" if state["on"] else None
            if css == TURN_ON_CAPTIONS_SELECTOR:
                return None if state["on"] else fake_button
            return None

        adapter._find = fake_find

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


class CaptionNameTests(SimpleTestCase):
    """Meet's 2026-12 caption rows: nameless follow-on rows, and "You" for the bot itself."""

    @staticmethod
    def _row(speaker_text, caption_text):
        def row_find_elements(by, css):
            if css == CAPTION_SPEAKER_SELECTOR:
                return [mock.Mock(text=speaker_text)] if speaker_text else []
            if css == CAPTION_TEXT_SELECTOR:
                return [mock.Mock(text=caption_text)]
            return []

        row = mock.Mock()
        row.find_elements.side_effect = row_find_elements
        return row

    def _read(self, rows):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Guru Bot")
        adapter.driver = object()
        region = mock.Mock()
        region.find_elements.return_value = rows
        adapter._find = lambda css: region if css == CAPTION_REGION_SELECTOR else None
        return adapter.read_captions()

    def test_a_nameless_row_belongs_to_the_named_row_above_it(self):
        rows = [self._row("Guru Sevak", "Hello"), self._row("", "and one more thing")]
        self.assertEqual(self._read(rows), [{"speaker_id": "Guru Sevak",
                                             "speaker_name": "Guru Sevak",
                                             "text": "and one more thing"}])

    def test_you_is_the_bot_itself(self):
        rows = [self._row("You", "How can I help?")]
        self.assertEqual(self._read(rows), [{"speaker_id": "Guru Bot",
                                             "speaker_name": "Guru Bot",
                                             "text": "How can I help?"}])

    def test_a_nameless_first_row_is_still_unknown(self):
        self.assertEqual(self._read([self._row("", "mm")])[0]["speaker_id"], "unknown")


# ---- English UI and exit page classification (spec task 1.5; Req 5.1) ----------------------
#
# Expected API (implemented in task 1.6, design §2.3):
#   start() adds "--lang=en-US" and the "intl.accept_languages" pref, so the exit phrases
#       in activity_js.py (English) can be matched.
#   exit_kind() -> "meeting_ended" | "connection_lost"
#       Lowercases document.body.innerText, normalises U+2019 to "'", and matches
#       MEETING_ENDED_PHRASES first; CONNECTION_LOST_PHRASES, no match, no driver or an
#       unreadable page all give "connection_lost".

ADAPTER = "bots.google_meet.google_meet_adapter."


class ChromeLanguageTests(SimpleTestCase):
    def _start_and_capture_options(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot", use_virtual_display=False)
        with mock.patch(ADAPTER + "webdriver.Chrome") as chrome:
            adapter.start()
        return chrome.call_args.kwargs["options"]

    def test_chrome_is_started_with_english_ui(self):
        options = self._start_and_capture_options()
        self.assertIn("--lang=en-US", options.arguments)

    def test_accept_languages_pref_is_english(self):
        options = self._start_and_capture_options()
        prefs = options.experimental_options.get("prefs", {})
        self.assertTrue(str(prefs.get("intl.accept_languages", "")).startswith("en-US"))


class FakePageDriver:
    """Serves one fixture page text via execute_script or the <body> element's text."""

    def __init__(self, text: str) -> None:
        self.text = text

    def execute_script(self, script, *args):
        return self.text

    def find_element(self, by, value):
        return mock.Mock(text=self.text)

    def find_elements(self, by, value):
        return [mock.Mock(text=self.text)]


def _exit_page(body: str) -> str:
    # A realistic exit page: Meet's chrome around the message.
    return f"Google Meet\n{body}\nRejoin\nReturn to home screen\nSubmit feedback"


class ExitKindTests(SimpleTestCase):
    def _kind(self, text: str) -> str:
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        adapter.driver = FakePageDriver(text)
        return adapter.exit_kind()

    def test_meeting_ended_phrases(self):
        for phrase in MEETING_ENDED_PHRASES:
            # Meet capitalises the first letter; matching must be case-insensitive.
            for body in (phrase, phrase.capitalize(), phrase.upper()):
                with self.subTest(body=body):
                    self.assertEqual(self._kind(_exit_page(body)), "meeting_ended")

    def test_curly_apostrophe_is_normalised(self):
        self.assertEqual(self._kind(_exit_page("You\u2019ve been removed from the call")),
                         "meeting_ended")

    def test_network_phrases_are_connection_lost(self):
        for phrase in CONNECTION_LOST_PHRASES:
            with self.subTest(phrase=phrase):
                self.assertEqual(self._kind(_exit_page(phrase.capitalize())), "connection_lost")
        self.assertEqual(self._kind(_exit_page("You can\u2019t connect right now")),
                         "connection_lost")

    def test_unknown_or_empty_page_is_connection_lost(self):
        for text in ("Something went wrong", "", "Le meeting est terminé"):
            with self.subTest(text=text):
                self.assertEqual(self._kind(text), "connection_lost")

    def test_no_driver_is_connection_lost(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Bot")
        self.assertEqual(adapter.exit_kind(), "connection_lost")


# ---- read_people (spec task 1.7; Req 1.5, 1.9) ---------------------------------------------
#
# Selectors are UNVERIFIED (docs/livekit-integration/meet-dom-notes.md), so the fake driver
# only knows the constants from activity_js.py and the tests check the tolerant logic:
# panel (button or Ctrl+Alt+P) -> read items -> strip "(You)" -> close; else tile labels;
# else None.

from bots.google_meet import activity_js  # noqa: E402
from bots.google_meet.google_meet_adapter import PeopleReading  # noqa: E402


class FakeElement:
    def __init__(self, aria_label: str | None = None, text: str = "", on_click=None) -> None:
        self._aria_label = aria_label
        self.text = text
        self._on_click = on_click
        self.clicks = 0
        self.sent_keys: list[str] = []

    def get_attribute(self, name: str):
        return self._aria_label if name == "aria-label" else None

    def click(self) -> None:
        self.clicks += 1
        if self._on_click is not None:
            self._on_click()

    def send_keys(self, *keys) -> None:
        self.sent_keys.append("".join(keys))
        if self._on_click is not None:
            self._on_click()


class FakeMeetDriver:
    """A Meet page with an optional People button, a People panel and tile menu buttons.

    The panel's list items exist only while the panel is open. Clicking the button or
    sending the shortcut to <body> toggles the panel.
    """

    def __init__(self, panel_items=(), has_button=True, shortcut_works=True, tiles=()) -> None:
        self.panel_open = False
        self.panel_items = [FakeElement(aria_label=label, text=text)
                            for label, text in panel_items]
        self.button = FakeElement("Show everyone", on_click=self._toggle) if has_button else None
        self.body = FakeElement(on_click=self._toggle if shortcut_works else None)
        self.tiles = [FakeElement(aria_label=f"{activity_js.MORE_OPTIONS_LABEL_PREFIX}{n}")
                      for n in tiles]
        self.toggles = 0

    def _toggle(self) -> None:
        self.toggles += 1
        self.panel_open = not self.panel_open

    def find_elements(self, by, css):
        if css == activity_js.PEOPLE_BUTTON_SELECTOR:
            return [self.button] if self.button else []
        if css == activity_js.PARTICIPANT_ITEMS_SELECTOR:
            return list(self.panel_items) if self.panel_open else []
        if css == activity_js.MORE_OPTIONS_BUTTON_SELECTOR:
            return list(self.tiles)
        return []

    def find_element(self, by, value):
        return self.body


class ReadPeopleTests(SimpleTestCase):
    def setUp(self):
        patcher = mock.patch(ADAPTER + "time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _adapter(self, driver) -> GoogleMeetAdapter:
        adapter = GoogleMeetAdapter("https://meet.google.com/x", "Meet Bot")
        adapter.driver = driver
        return adapter

    def test_no_driver_is_unknown(self):
        self.assertIsNone(GoogleMeetAdapter("https://meet.google.com/x", "Bot").read_people())

    def test_reads_the_panel_via_the_button_and_closes_it(self):
        driver = FakeMeetDriver(panel_items=[("Meet Bot (You)", ""), ("Alice", ""),
                                             (None, "Bob\nMeeting host")])
        reading = self._adapter(driver).read_people()
        self.assertEqual(reading, PeopleReading(names=("Alice", "Bob"), source="panel"))
        self.assertEqual(driver.button.clicks, 2)     # opened, then closed
        self.assertFalse(driver.panel_open)

    def test_bot_own_name_is_left_out(self):
        driver = FakeMeetDriver(panel_items=[("meet bot", ""), ("Alice", "")])
        self.assertEqual(self._adapter(driver).read_people().names, ("Alice",))

    def test_you_suffix_is_stripped_case_insensitively(self):
        # The "(You)" entry is this bot, whatever name Meet shows for it.
        driver = FakeMeetDriver(panel_items=[("Guest 42 (you)", ""), ("Alice", "")])
        self.assertEqual(self._adapter(driver).read_people().names, ("Alice",))

    def test_alone_in_the_panel_is_an_empty_reading(self):
        driver = FakeMeetDriver(panel_items=[("Meet Bot (You)", "")])
        self.assertEqual(self._adapter(driver).read_people(),
                         PeopleReading(names=(), source="panel"))

    def test_falls_back_to_the_shortcut_without_a_button(self):
        driver = FakeMeetDriver(panel_items=[("Meet Bot (You)", ""), ("Alice", "")],
                                has_button=False)
        reading = self._adapter(driver).read_people()
        self.assertEqual(reading, PeopleReading(names=("Alice",), source="panel"))
        self.assertEqual(len(driver.body.sent_keys), 2)  # open + close
        self.assertFalse(driver.panel_open)

    def test_leaves_an_already_open_panel_open(self):
        driver = FakeMeetDriver(panel_items=[("Meet Bot (You)", ""), ("Alice", "")])
        driver.panel_open = True
        reading = self._adapter(driver).read_people()
        self.assertEqual(reading.names, ("Alice",))
        self.assertEqual(driver.toggles, 0)
        self.assertTrue(driver.panel_open)

    def test_falls_back_to_tiles_when_the_panel_does_not_open(self):
        driver = FakeMeetDriver(has_button=False, shortcut_works=False,
                                tiles=("Meet Bot", "Alice", "Alice", "Bob"))
        reading = self._adapter(driver).read_people()
        self.assertEqual(reading, PeopleReading(names=("Alice", "Bob"), source="tiles"))

    def test_unreadable_page_is_unknown(self):
        driver = FakeMeetDriver(has_button=False, shortcut_works=False)
        self.assertIsNone(self._adapter(driver).read_people())

    def test_driver_errors_are_unknown(self):
        driver = mock.Mock()
        driver.find_elements.side_effect = RuntimeError("chrome went away")
        driver.find_element.side_effect = RuntimeError("chrome went away")
        self.assertIsNone(self._adapter(driver).read_people())
