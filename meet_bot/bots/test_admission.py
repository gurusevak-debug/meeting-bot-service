"""Admission and caption detection must not hinge on one aria-label (2026-10-29 regression).

What happened: `is_in_meeting()` returned True only for
`button[aria-label="Turn on captions"]` (or its "off" twin). In a real meeting that label
did not match, so a bot that had been admitted reported `never_admitted` for its whole run
- and with it went the captions, the recording, the attendance capture and the voice
bridge, because every one of those starts only after admission.

These tests drive the adapter against a fake DOM: a dict of selector -> element. They pin
that several independent in-call markers are accepted, that a lobby marker outweighs them,
that captions fall back to the keyboard shortcut, and that a stuck run leaves a DOM dump.
"""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet.google_meet_adapter import (
    CAPTION_REGION_SELECTOR,
    CAPTIONS_OFF_SELECTOR,
    CAPTIONS_ON_SELECTOR,
    CAPTIONS_SHORTCUT,
    IN_MEETING_SELECTORS,
    JOIN_BUTTON_TEXTS,
    LOBBY_SELECTORS,
    NAME_INPUT_SELECTOR,
    TILE_SELECTOR,
    TURN_OFF_CAPTIONS_SELECTOR,
    TURN_ON_CAPTIONS_SELECTOR,
    GoogleMeetAdapter,
)

ADAPTER = "bots.google_meet.google_meet_adapter."
LEAVE_CALL = IN_MEETING_SELECTORS[0]
PEOPLE_BUTTONS = IN_MEETING_SELECTORS[3]


class FakePage:
    """A page as a set of selectors that match. `clicks` records what was clicked."""

    def __init__(self, present=(), on_click=None):
        self.present = set(present)
        self.clicks: list[str] = []
        self.keys: list[str] = []
        self.on_click = on_click or {}

    def element(self, selector: str):
        page = self

        class Element:
            def click(self_inner):
                page.clicks.append(selector)
                for add in page.on_click.get(selector, ()):
                    page.present.add(add)

            def send_keys(self_inner, value):
                page.keys.append(value)

            def clear(self_inner):
                pass

        return Element()


def adapter_for(page: FakePage) -> GoogleMeetAdapter:
    adapter = GoogleMeetAdapter("https://meet.google.com/abc-defg-hij", "Meet Bot",
                                use_virtual_display=False)
    adapter.driver = mock.Mock()

    def find(selector: str):
        return page.element(selector) if selector in page.present else None

    adapter._find = find                      # the only DOM door the logic uses
    adapter.driver.find_element.return_value = page.element("body")
    # A bare Mock would answer every find_elements() with a truthy Mock, which the
    # caption check reads as "rows are on screen". An empty page answers nothing.
    adapter.driver.find_elements.return_value = []
    return adapter


class AdmissionSignalTests(SimpleTestCase):
    """Any in-call control counts; a lobby control outweighs all of them."""

    def test_the_original_captions_button_still_counts(self):
        adapter = adapter_for(FakePage([TURN_ON_CAPTIONS_SELECTOR]))
        self.assertTrue(adapter.is_in_meeting())

    def test_every_in_call_marker_on_its_own_is_enough(self):
        for selector in (LEAVE_CALL, CAPTIONS_OFF_SELECTOR, CAPTIONS_ON_SELECTOR,
                         PEOPLE_BUTTONS, CAPTION_REGION_SELECTOR, TILE_SELECTOR):
            with self.subTest(selector=selector[:40]):
                adapter = adapter_for(FakePage([selector]))
                self.assertTrue(adapter.is_in_meeting(), selector)

    def test_an_empty_page_is_not_in_the_meeting(self):
        self.assertFalse(adapter_for(FakePage()).is_in_meeting())

    def test_the_name_box_means_we_are_still_in_the_lobby(self):
        page = FakePage([NAME_INPUT_SELECTOR, TILE_SELECTOR])   # self-preview tile
        self.assertFalse(adapter_for(page).is_in_meeting())

    def test_a_join_button_means_we_are_still_in_the_lobby(self):
        page = FakePage([LOBBY_SELECTORS[1], TILE_SELECTOR])
        self.assertFalse(adapter_for(page).is_in_meeting())

    def test_the_waiting_room_is_not_the_meeting(self):
        # Meet's 2026-12 waiting room already shows "Leave call" and "Chat with everyone";
        # only its message tells it apart. Seen in a real meeting on 2026-12-20.
        adapter = adapter_for(FakePage([LEAVE_CALL, PEOPLE_BUTTONS]))
        adapter.driver.find_element.return_value = mock.Mock(
            text="Please wait until a meeting host brings you into the call\nGuru Bot")
        self.assertFalse(adapter.is_in_meeting())

    def test_the_call_toolbar_counts_once_the_waiting_message_is_gone(self):
        adapter = adapter_for(FakePage([LEAVE_CALL]))
        adapter.driver.find_element.return_value = mock.Mock(text="Guru Bot\nYou\nLeave call")
        self.assertTrue(adapter.is_in_meeting())

    def test_no_driver_is_not_in_the_meeting(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", use_virtual_display=False)
        self.assertFalse(adapter.is_in_meeting())

    def test_a_stale_dom_error_does_not_end_the_run(self):
        adapter = adapter_for(FakePage([LEAVE_CALL]))
        calls = {"n": 0}

        def find(selector):
            calls["n"] += 1
            raise RuntimeError("stale element")

        adapter._find = find
        self.assertFalse(adapter.is_in_meeting())
        self.assertGreater(calls["n"], 0)

    def test_the_decision_is_logged_once_per_change(self):
        adapter = adapter_for(FakePage([LEAVE_CALL]))
        with self.assertLogs(ADAPTER.rstrip("."), logging.INFO) as logs:
            adapter.is_in_meeting()
            adapter.is_in_meeting()
            adapter.is_in_meeting()
        self.assertEqual(len(logs.records), 1, [r.getMessage() for r in logs.records])
        self.assertIn("in_meeting", logs.records[0].getMessage())


class CaptionEnableTests(SimpleTestCase):
    def test_already_on_is_detected_by_the_off_button(self):
        adapter = adapter_for(FakePage([TURN_OFF_CAPTIONS_SELECTOR]))
        self.assertTrue(adapter.enable_captions(timeout=1))

    def test_the_caption_region_also_means_captions_are_on(self):
        adapter = adapter_for(FakePage([CAPTION_REGION_SELECTOR]))
        self.assertTrue(adapter.enable_captions(timeout=1))

    def test_the_exact_button_is_clicked_when_present(self):
        page = FakePage([TURN_ON_CAPTIONS_SELECTOR],
                        on_click={TURN_ON_CAPTIONS_SELECTOR: [TURN_OFF_CAPTIONS_SELECTOR]})
        adapter = adapter_for(page)
        self.assertTrue(adapter.enable_captions(timeout=2))
        self.assertEqual(page.clicks, [TURN_ON_CAPTIONS_SELECTOR])
        self.assertEqual(page.keys, [])

    def test_a_renamed_button_is_still_clicked(self):
        """The whole point: a label we did not hard-code must still work."""
        page = FakePage([CAPTIONS_ON_SELECTOR],
                        on_click={CAPTIONS_ON_SELECTOR: [CAPTION_REGION_SELECTOR]})
        adapter = adapter_for(page)
        self.assertTrue(adapter.enable_captions(timeout=2))
        self.assertEqual(page.clicks, [CAPTIONS_ON_SELECTOR])

    def test_no_button_at_all_falls_back_to_the_shortcut(self):
        page = FakePage()

        adapter = adapter_for(page)
        body = page.element("body")

        def send_keys(value):
            page.keys.append(value)
            page.present.add(CAPTION_REGION_SELECTOR)      # captions appear

        body.send_keys = send_keys
        adapter.driver.find_element.return_value = body
        self.assertTrue(adapter.enable_captions(timeout=3, poll_seconds=0.01))
        self.assertEqual(page.keys, [CAPTIONS_SHORTCUT])

    def test_a_total_failure_is_reported_not_raised(self):
        adapter = adapter_for(FakePage())
        with self.assertLogs(ADAPTER.rstrip("."), logging.ERROR):
            self.assertFalse(adapter.enable_captions(timeout=1, poll_seconds=0.01))

    def test_the_tick_callback_keeps_the_heartbeat_alive(self):
        """The heartbeat must not go stale while we retry (Req 5.1)."""
        adapter = adapter_for(FakePage())
        ticks = {"n": 0}

        def tick():
            ticks["n"] += 1

        adapter.enable_captions(timeout=3, poll_seconds=0.01, tick=tick)
        self.assertGreater(ticks["n"], 1)

    def test_the_confirm_wait_never_outlives_the_callers_timeout(self):
        """A 5 s confirmation inside a 1 s budget used to eat the whole retry loop."""
        adapter = adapter_for(FakePage())
        started = __import__("time").monotonic()
        self.assertFalse(adapter.enable_captions(timeout=1, poll_seconds=0.01))
        self.assertLess(__import__("time").monotonic() - started, 3.0)


class DomDumpTests(SimpleTestCase):
    """The evidence that turns a mystery into a one-line selector fix."""

    def test_the_dump_holds_the_pages_controls(self):
        """Read through DevTools DOM commands only: it runs in the lobby (TASK-003)."""
        from bots.test_quiet_page import FakeCdpDriver, in_call_screen

        adapter = adapter_for(FakePage())
        adapter.driver = FakeCdpDriver(in_call_screen())      # no execute_script at all
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "dom.json")
            with self.assertLogs(ADAPTER.rstrip("."), logging.INFO):
                self.assertEqual(adapter.dump_dom(path), path)
            data = json.loads(Path(path).read_text())
        leave = next(e for e in data["elements"] if e["label"] == "Leave call")
        self.assertTrue(leave["drawn"])
        self.assertEqual(data["title"], "meet")
        self.assertEqual(data["page"], "in_meeting")

    def test_a_failing_dump_is_reported_not_raised(self):
        adapter = adapter_for(FakePage())
        adapter.driver.execute_cdp_cmd.side_effect = RuntimeError("renderer gone")
        with self.assertLogs(ADAPTER.rstrip("."), logging.WARNING):
            self.assertIsNone(adapter.dump_dom("/tmp/does-not-matter.json"))

    def test_no_driver_writes_nothing(self):
        adapter = GoogleMeetAdapter("https://meet.google.com/x", use_virtual_display=False)
        self.assertIsNone(adapter.dump_dom("/tmp/nope.json"))


class SelectorShapeTests(SimpleTestCase):
    """The tolerant selectors must stay case-insensitive and cover both element kinds."""

    def test_captions_selectors_match_buttons_and_roles_case_insensitively(self):
        for selector in (CAPTIONS_ON_SELECTOR, CAPTIONS_OFF_SELECTOR):
            with self.subTest(selector=selector[:30]):
                self.assertIn('button[aria-label*=', selector)
                self.assertIn('[role="button"][aria-label*=', selector)
                self.assertIn(" i]", selector)

    def test_the_lobby_list_covers_the_name_box_and_the_join_buttons(self):
        self.assertIn(NAME_INPUT_SELECTOR, LOBBY_SELECTORS)
        joined = " ".join(LOBBY_SELECTORS)
        for text in JOIN_BUTTON_TEXTS:
            self.assertIn(text, joined)
