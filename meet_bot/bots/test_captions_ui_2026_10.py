"""Captions in the 2026-10 Meet UI (regression fixed 2026-10-29).

Evidence this is modelled on: a saved in-call page and a screenshot from a real meeting.
The toolbar no longer holds a captions switch. Its complete control inventory is

    Leave call · Chat with everyone · Captions and translation · Meeting tools ·
    Meeting details · More options for <name> · Turn on microphone · Turn on camera ...

`Captions and translation` is a `<button aria-haspopup="dialog" aria-expanded="false">`
that opens a dialog holding **"Turn on captions"** and "Translate speech" as buttons with
*visible text and no aria-label*. The old code looked for
`button[aria-label="Turn on captions"]`, found nothing, and saved no captions at all.

The fake page below mirrors that structure: selector lookups plus a dialog whose buttons
are matched by their text.
"""

from __future__ import annotations

import logging
from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet.google_meet_adapter import (
    CAPTION_REGION_SELECTOR,
    CAPTION_ROW_SELECTOR,
    CAPTIONS_MENU_SELECTOR,
    IN_MEETING_SELECTORS,
    GoogleMeetAdapter,
)

ADAPTER = "bots.google_meet.google_meet_adapter."

# Exactly what the saved page has on the toolbar.
REAL_TOOLBAR_LABELS = ("Leave call", "Chat with everyone", "Captions and translation",
                       "Meeting tools", "Meeting details", "More options for guru test",
                       "Turn on microphone", "Turn on camera", "Share screen",
                       "Send a reaction", "Raise hand (ctrl + alt + h)", "More options",
                       "Backgrounds and effects", "Audio settings", "Video settings")


class FakeButton:
    def __init__(self, page, text="", key=""):
        self.page = page
        self.text = text
        self.key = key

    def click(self):
        self.page.clicks.append(self.text or self.key)
        self.page.on_click(self.text or self.key)

    def send_keys(self, value):
        self.page.keys.append(value)
        if value == "\ue00c":                     # Escape
            self.page.dialog_open = False


class FakeMeetPage:
    """The 2026-10 in-call page: a toolbar, a captions dialog, and a caption region."""

    def __init__(self, labels=REAL_TOOLBAR_LABELS, captions_on=False,
                 dialog_items=("Turn on captions", "Translate speech")):
        self.labels = list(labels)
        self.captions_on = captions_on
        self.dialog_open = False
        self.dialog_items = list(dialog_items)
        self.clicks: list[str] = []
        self.keys: list[str] = []

    # ---- what the adapter asks of the DOM -------------------------------------------
    def find(self, selector: str):
        if selector == CAPTION_REGION_SELECTOR:
            return FakeButton(self, key="region") if self.captions_on else None
        if "aria-label*=" in selector:
            for label in self.labels:
                if f'"{label.lower()}" i]' in selector.lower():
                    return FakeButton(self, key=label)
            # substring match, like a real CSS *= selector
            for label in self.labels:
                for part in selector.lower().split('aria-label*="')[1:]:
                    needle = part.split('"')[0]
                    if needle and needle in label.lower():
                        return FakeButton(self, key=label)
            return None
        if "aria-label=" in selector:
            needle = selector.split('aria-label="')[1].split('"')[0]
            return FakeButton(self, key=needle) if needle in self.labels else None
        return None

    def find_elements(self, by, selector: str):
        if selector == CAPTION_ROW_SELECTOR:
            return [FakeButton(self, key="row")] if self.captions_on else []
        if "dialog" in selector:
            return [FakeButton(self, key="dialog")] if self.dialog_open else []
        if "button" in selector and self.dialog_open:
            return [FakeButton(self, text=text) for text in self.dialog_items]
        return []

    def on_click(self, what: str):
        if what == "Captions and translation":
            self.dialog_open = True
        elif what.startswith("Turn on captions"):
            self.captions_on = True
            self.dialog_items = ["Turn off captions", "Translate speech"]


def adapter_for(page: FakeMeetPage) -> GoogleMeetAdapter:
    adapter = GoogleMeetAdapter("https://meet.google.com/chs-xwaw-ooq", "Meet Bot",
                                use_virtual_display=False)
    driver = mock.Mock()
    adapter.driver = driver
    adapter._find = page.find

    def find_elements(by, selector):
        return page.find_elements(by, selector)

    driver.find_elements.side_effect = find_elements
    driver.find_element.return_value = FakeButton(page, key="body")

    def dialog_buttons():
        if not page.dialog_open:
            return []
        return [FakeButton(page, text=text) for text in page.dialog_items]

    adapter._dialog_buttons = dialog_buttons
    return adapter


class RealToolbarTests(SimpleTestCase):
    """The page from the real meeting must be recognised as "in the call"."""

    def test_the_bot_knows_it_is_in_the_meeting(self):
        adapter = adapter_for(FakeMeetPage())
        self.assertTrue(adapter.is_in_meeting())

    def test_leave_call_alone_is_enough(self):
        adapter = adapter_for(FakeMeetPage(labels=["Leave call"]))
        self.assertTrue(adapter.is_in_meeting())

    def test_the_captions_button_alone_is_enough(self):
        adapter = adapter_for(FakeMeetPage(labels=["Captions and translation"]))
        self.assertTrue(adapter.is_in_meeting())

    def test_the_new_captions_button_is_one_of_the_markers(self):
        joined = " ".join(IN_MEETING_SELECTORS).lower()
        self.assertIn("captions and translation", joined)


class CaptionsDialogTests(SimpleTestCase):
    def test_captions_are_enabled_through_the_dialog(self):
        page = FakeMeetPage()
        adapter = adapter_for(page)
        with self.assertLogs(ADAPTER.rstrip("."), logging.INFO) as logs:
            self.assertTrue(adapter.enable_captions(timeout=5, poll_seconds=0.05))
        self.assertEqual(page.clicks[:2], ["Captions and translation", "Turn on captions"])
        self.assertTrue(page.captions_on)
        messages = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("captions dialog", messages)

    def test_the_dialog_is_closed_again_so_it_cannot_cover_the_captions(self):
        page = FakeMeetPage()
        adapter = adapter_for(page)
        adapter.enable_captions(timeout=5, poll_seconds=0.05)
        self.assertIn("\ue00c", page.keys)          # Escape
        self.assertFalse(page.dialog_open)

    def test_captions_already_on_needs_no_clicks(self):
        page = FakeMeetPage(captions_on=True)
        adapter = adapter_for(page)
        self.assertTrue(adapter.enable_captions(timeout=2))
        self.assertEqual(page.clicks, [])

    def test_a_dialog_offering_only_turn_off_means_they_are_on(self):
        page = FakeMeetPage(dialog_items=("Turn off captions", "Translate speech"))
        page.captions_on = False
        adapter = adapter_for(page)
        # The switch says "off" is available, so captions are already running; the region
        # appears a moment later.
        original = page.on_click

        def on_click(what):
            original(what)
            if what == "Captions and translation":
                page.captions_on = True

        page.on_click = on_click
        self.assertTrue(adapter.enable_captions(timeout=5, poll_seconds=0.05))

    def test_an_unknown_dialog_is_logged_with_its_buttons(self):
        page = FakeMeetPage(dialog_items=("Something else", "Translate speech"))
        adapter = adapter_for(page)
        with self.assertLogs(ADAPTER.rstrip("."), logging.WARNING) as logs:
            self.assertFalse(adapter.enable_captions(timeout=1, poll_seconds=0.05))
        messages = " ".join(record.getMessage() for record in logs.records)
        self.assertIn("Something else", messages)   # names what it DID find

    def test_without_the_menu_the_shortcut_is_still_tried(self):
        page = FakeMeetPage(labels=["Leave call"])     # no captions button at all
        adapter = adapter_for(page)
        body = FakeButton(page, key="body")

        def send_keys(value):
            page.keys.append(value)
            if value == "c":
                page.captions_on = True

        body.send_keys = send_keys
        adapter.driver.find_element.return_value = body
        self.assertTrue(adapter.enable_captions(timeout=5, poll_seconds=0.05))
        self.assertIn("c", page.keys)

    def test_a_caption_row_also_proves_captions_are_on(self):
        page = FakeMeetPage(captions_on=True)
        adapter = adapter_for(page)
        page.find = lambda selector: None            # no region, only rows
        adapter._find = page.find
        self.assertTrue(adapter._captions_are_on())


class CameraToastTests(SimpleTestCase):
    """The "Camera not found" toast must not stop captions (2026-10-29).

    A container has no camera, so Meet shows

        ⚠ Camera not found - Make sure your camera is plugged in        [×]

    directly over the captions dialog. The click on "Turn on captions" is then intercepted
    and captions never start - it needed a human to close the toast by hand.
    """

    class InterceptedError(Exception):
        """Stands in for Selenium's ElementClickInterceptedException."""

    def adapter_with_toast(self, intercept_times=1):
        page = FakeMeetPage()
        adapter = adapter_for(page)
        state = {"left": intercept_times, "toast": True, "js_clicks": [], "closed": 0}

        class Blocked(FakeButton):
            def click(self_inner):
                if state["left"] > 0 and state["toast"]:
                    state["left"] -= 1
                    raise CameraToastTests.InterceptedError("element click intercepted")
                super().click()

        def dialog_buttons():
            if not page.dialog_open:
                return []
            return [Blocked(page, text=text) for text in page.dialog_items]

        adapter._dialog_buttons = dialog_buttons

        def find(selector):
            found = page.find(selector)
            if found is not None and "Captions and translation" in selector:
                return Blocked(page, key="Captions and translation")
            return found

        adapter._find = find

        def execute_script(script, *args):
            if "arguments[0].click" in script:
                element = args[0]
                name = getattr(element, "text", "") or getattr(element, "key", "")
                state["js_clicks"].append(name)
                if name == "toast-close":        # dismiss_overlays closes it this way
                    element.click()
                    return None
                element.page.clicks.append(name)
                element.page.on_click(name)
                return None
            if "alert" in script:
                return ["Camera not found Make sure your camera is plugged in"]
            return None

        adapter.driver.execute_script.side_effect = execute_script

        close = FakeButton(page, key="toast-close")

        def close_click():
            state["closed"] += 1
            state["toast"] = False

        close.click = close_click

        def find_elements(by, selector):
            if "alert" in selector or "Dismiss" in selector or "close" in selector.lower():
                return [close] if state["toast"] else []
            return page.find_elements(by, selector)

        adapter.driver.find_elements.side_effect = find_elements
        close.is_displayed = lambda: state["toast"]
        return adapter, page, state

    def test_an_intercepted_click_still_turns_captions_on(self):
        adapter, page, state = self.adapter_with_toast()
        with self.assertLogs(ADAPTER.rstrip("."), logging.INFO):
            self.assertTrue(adapter.enable_captions(timeout=6, poll_seconds=0.05))
        self.assertTrue(page.captions_on)

    def test_the_toast_is_closed_rather_than_worked_around_blindly(self):
        adapter, page, state = self.adapter_with_toast()
        adapter.enable_captions(timeout=6, poll_seconds=0.05)
        self.assertGreater(state["closed"], 0, "the toast's close button was never used")

    def test_a_toast_that_cannot_be_closed_is_clicked_through(self):
        """Even if the × does not work, JavaScript clicks ignore what is on top."""
        adapter, page, state = self.adapter_with_toast(intercept_times=99)
        self.assertTrue(adapter.enable_captions(timeout=6, poll_seconds=0.05))
        self.assertTrue(state["js_clicks"], "no JavaScript click fallback happened")
        self.assertTrue(page.captions_on)

    def test_dismiss_overlays_reports_what_it_closed(self):
        adapter, page, state = self.adapter_with_toast()
        with self.assertLogs(ADAPTER.rstrip("."), logging.INFO) as logs:
            closed = adapter.dismiss_overlays()
        self.assertEqual(closed, 1)
        self.assertIn("Dismissed 1 overlay", " ".join(r.getMessage() for r in logs.records))

    def test_hidden_overlays_are_left_alone(self):
        adapter, page, state = self.adapter_with_toast()
        state["toast"] = False
        self.assertEqual(adapter.dismiss_overlays(), 0)
