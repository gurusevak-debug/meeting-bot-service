import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from pyvirtualdisplay import Display
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from selenium.common.exceptions import TimeoutException

import json
from pathlib import Path

from bots.google_meet.activity_js import (
    ACTIVITY_SNAPSHOT_JS,
    CONNECTION_LOST_PHRASES,
    MEETING_ENDED_PHRASES,
    MORE_OPTIONS_BUTTON_SELECTOR,
    MORE_OPTIONS_LABEL_PREFIX,
    PARTICIPANT_ITEMS_SELECTOR,
    PEOPLE_BUTTON_SELECTOR,
    PEOPLE_PANEL_SHORTCUT,
    SELF_NAME_SUFFIX,
    SPEAKING_ATTRIBUTE_PRESENT_SELECTOR,
    SPEAKING_TILE_SELECTOR,
    TILE_SELECTOR,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ActivitySnapshot:
    """One read of Meet's speaking-tile markers (design §3.1).

    `tile_signal_found` says whether the marker attribute exists in the DOM at all, so a
    meeting that never produces one can be flagged `tile_unavailable` (Req 3.11).
    """

    speaking: tuple[str, ...]
    tile_signal_found: bool


@dataclass(frozen=True)
class PeopleReading:
    """One read of who is in the call (design §3.1). The bot itself is never in `names`."""

    names: tuple[str, ...]
    source: Literal["panel", "tiles"]


# The People panel renders a moment after it is opened; wait this long at most. Kept short
# because a transcriber reads people inside its caption loop.
PEOPLE_PANEL_WAIT_SECONDS = 2.0
PEOPLE_PANEL_POLL_SECONDS = 0.25
_SHORTCUT_KEYS = {"ctrl": Keys.CONTROL, "alt": Keys.ALT, "shift": Keys.SHIFT}

# How long to wait for captions to appear after clicking/pressing (never past the
# caller's own timeout).
CAPTIONS_CONFIRM_SECONDS = 5.0
# Values returned by exit_kind(); the controller maps them to Bot.EndReason.
EXIT_MEETING_ENDED = "meeting_ended"
EXIT_CONNECTION_LOST = "connection_lost"
# Force an English Meet UI so the exit phrases in activity_js.py can be matched.
CHROME_LANGUAGE = "en-US"
ACCEPT_LANGUAGES = "en-US,en"


def classify_exit_text(text: str | None) -> str:
    """Map an exit page's text to meeting_ended / connection_lost (design §2.3).

    Meeting-ended phrases win; network phrases, no match or no text all give
    connection_lost on purpose (a wrong reopen is cheap, a lost occurrence isn't).
    """
    normalised = (text or "").replace("\u2019", "'").lower()
    if any(phrase in normalised for phrase in MEETING_ENDED_PHRASES):
        return EXIT_MEETING_ENDED
    if any(phrase in normalised for phrase in CONNECTION_LOST_PHRASES):
        logger.info("Exit page shows a network/connection error")
    return EXIT_CONNECTION_LOST


def _call_tick(tick: Callable[[], None] | None) -> None:
    """Run the caller's keep-alive callback (heartbeat); its errors never stop the wait."""
    if tick is None:
        return
    try:
        tick()
    except Exception:
        logger.exception("tick callback failed during a long wait")

# ---------------------------------------------------------------------------
# SELECTORS — the strings that point at things on the Google Meet page.
# If joining or captions stop working, THIS is the first place to fix.
# (Subtask 5.6 shows how to find the correct selector.)
# ---------------------------------------------------------------------------
NAME_INPUT_SELECTOR = 'input[aria-label="Your name"]'
TURN_ON_CAPTIONS_SELECTOR = 'button[aria-label="Turn on captions"]'
TURN_OFF_CAPTIONS_SELECTOR = 'button[aria-label="Turn off captions"]'
# The area where caption text appears. This is the selector MOST likely to need tuning.
CAPTION_REGION_SELECTOR = 'div[role="region"][aria-label="Captions"]'
# Visible text on the button that joins the meeting. We try each one.
JOIN_BUTTON_TEXTS = ("Join now", "Ask to join")
# Meet shows this button ONLY when the mic is currently muted. (May need tuning, like captions.)
TURN_ON_MIC_SELECTOR = 'button[aria-label*="Turn on microphone"]'

CAPTION_ROW_SELECTOR = ".nMcdL"
CAPTION_SPEAKER_SELECTOR = ".NWpY1d"
CAPTION_TEXT_SELECTOR = ".ygicle"

# ---------------------------------------------------------------------------
# Tolerant variants of the above (2026-10-29). Admission and caption toggling used to
# depend on ONE exact aria-label, `button[aria-label="Turn on captions"]`. When Meet
# renders a different label, `is_in_meeting()` stays False for ever: the bot is reported
# "never admitted" even though it is in the call, and with it go the captions, the
# recording, the attendance capture and the voice bridge. These lists match on an
# aria-label *substring*, case-insensitively, and on both `button` and `[role="button"]`,
# so a renamed or restyled control no longer takes the whole bot down.
# ---------------------------------------------------------------------------
def _by_label(*words: str) -> str:
    """CSS matching any element whose aria-label contains one of `words` (case-insensitive)."""
    return ", ".join(f'{tag}[aria-label*="{word}" i]'
                     for word in words
                     for tag in ("button", '[role="button"]'))


# "Turn on captions", "Turn on captions (c)", "Captions on" ... all contain "on captions".
CAPTIONS_ON_SELECTOR = _by_label("Turn on captions", "on captions")
CAPTIONS_OFF_SELECTOR = _by_label("Turn off captions", "off captions")
# Controls that exist ONLY inside a call, so any one of them means we are in (Req 5.1).
IN_MEETING_SELECTORS: tuple[str, ...] = (
    _by_label("Leave call", "Leave meeting", "End call"),
    _by_label("Captions and translation"),      # the 2026-10 captions button
    _by_label("Meeting tools", "Meeting details"),
    TURN_OFF_CAPTIONS_SELECTOR,          # the exact labels we used to rely on...
    TURN_ON_CAPTIONS_SELECTOR,
    CAPTIONS_OFF_SELECTOR,               # ...and anything close enough to them
    CAPTIONS_ON_SELECTOR,
    _by_label("Show everyone", "Chat with everyone", "People"),
    CAPTION_REGION_SELECTOR,
    TILE_SELECTOR,
)
# Controls that exist only BEFORE being admitted. Seeing one of these outweighs the
# markers above, so a self-preview tile on the pre-join screen cannot look like a call.
LOBBY_SELECTORS: tuple[str, ...] = (
    NAME_INPUT_SELECTOR,
    _by_label("Ask to join", "Join now"),
)
# Meet's keyboard shortcut for captions: the fallback when no button can be found.
CAPTIONS_SHORTCUT = "c"

# ---------------------------------------------------------------------------
# Meet's captions UI as of 2026-10 (confirmed from a saved in-call page).
# The toolbar no longer has a "Turn on captions" button. It has
#     <button aria-label="Captions and translation" aria-haspopup="dialog" ...>
# which opens a small dialog holding "Turn on captions" and "Translate speech" as
# buttons with VISIBLE TEXT (no aria-label), so they can only be found by their text.
# ---------------------------------------------------------------------------
CAPTIONS_MENU_SELECTOR = _by_label("Captions and translation", "Captions and translate",
                                   "captions and translation")
CAPTIONS_ON_TEXTS: tuple[str, ...] = ("Turn on captions", "Turn on captions (c)",
                                      "Captions on", "Turn on subtitles")
CAPTIONS_OFF_TEXTS: tuple[str, ...] = ("Turn off captions", "Turn off captions (c)",
                                       "Captions off", "Turn off subtitles")
# The dialog the button above opens.
OPEN_DIALOG_SELECTOR = '[role="dialog"], [aria-expanded="true"][aria-haspopup="dialog"]'
# Close buttons of Meet's toasts/snackbars. In a container there is no camera, so Meet
# shows "Camera not found" right where the captions dialog opens; its × must be clicked
# (verified from a real meeting on 2026-10-29).
OVERLAY_CLOSE_SELECTOR = ", ".join((
    '[role="alert"] button[aria-label*="close" i]',
    '[role="alert"] button[aria-label*="dismiss" i]',
    '[role="status"] button[aria-label*="close" i]',
    '[role="status"] button[aria-label*="dismiss" i]',
    'button[aria-label*="Close notification" i]',
    'button[aria-label*="Dismiss" i]',
))

class GoogleMeetAdapter:
    """
    Drives a real Chrome browser to join a Google Meet as a guest and read captions.

    Typical use:
        adapter = GoogleMeetAdapter("https://meet.google.com/abc-defg-hij", "My Bot")
        adapter.start()
        adapter.join()
        adapter.enable_captions()
        print(adapter.read_captions())
        adapter.leave()
    """

    def __init__(self, meeting_url: str, display_name: str = "Meet Bot",
                 use_virtual_display: bool = True) -> None:
        self.meeting_url = meeting_url
        self.display_name = display_name
        self.use_virtual_display = use_virtual_display
        self._display: Display | None = None
        self.driver: webdriver.Chrome | None = None
        # Speaking bots: name of an EXISTING PulseAudio sink Chrome must play the meeting
        # into (BotController creates it before start()). None = today's behavior.
        self.output_sink: str | None = None
        # (kind, selector) of the last meeting-state decision, so it is logged on change
        # only instead of once per poll.
        self._last_signal: tuple[str, str] | None = None
        self._warned_no_caption_rows = False

    # ---- lifecycle: start / leave ---------------------------------------
    def start(self) -> None:
        """Start the fake screen (Xvfb) and launch real Chrome on it."""
        if self.use_virtual_display:
            # visible=False means "use Xvfb, an invisible in-memory screen".
            self._display = Display(visible=False, size=(1280, 720))
            self._display.start()
            # Force Chrome onto the Xvfb X11 screen. On a Wayland desktop, Chrome would
            # otherwise see WAYLAND_DISPLAY and draw on the REAL screen (visible to you, and
            # multiple bots would fight over that one screen). We pin DISPLAY to our Xvfb and
            # remove the Wayland hints so each bot is fully isolated (and invisible / headless).
            os.environ["DISPLAY"] = f":{self._display.display}"
            os.environ.pop("WAYLAND_DISPLAY", None)
            os.environ.pop("XDG_SESSION_TYPE", None)
            logger.info("Virtual display (Xvfb) started on :%s", self._display.display)

        options = Options()
        # IMPORTANT: no --headless. Google Meet blocks headless Chrome.
        options.page_load_strategy = "eager"   # don't wait for full 'load' event, only DOM-ready

        options.add_argument("--no-sandbox")            # needed inside containers
        options.add_argument("--disable-dev-shm-usage") # avoid Chrome crashes in containers
        options.add_argument("--use-fake-ui-for-media-stream")  # auto-accept mic/cam popups
        options.add_argument("--disable-blink-features=AutomationControlled")  # look less like a bot
        options.add_argument("--window-size=1280,720")
        # The "Chrome is being controlled by automated test software" infobar steals a strip
        # of the window and pushes Meet's toolbar down; drop it so the layout matches what a
        # normal browser shows (and the live view is easier to read).
        options.add_argument("--disable-infobars")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_argument("--disable-notifications")
        # NOTE: deliberately NOT --use-fake-device-for-media-stream. It would silence Meet's
        # "Camera not found" toast (there is no camera in a container), but it also replaces
        # the AUDIO input with a fake beep, which would break the virtual microphone the
        # voice bridge and talk-in depend on. The toast is handled by dismiss_overlays()
        # plus a JavaScript click fallback instead (2026-10-29).
        # English UI so exit_kind() can match its (English) phrases.
        options.add_argument(f"--lang={CHROME_LANGUAGE}")
        options.add_experimental_option("prefs", {"intl.accept_languages": ACCEPT_LANGUAGES})

        if self.output_sink:
            # LiveKit voice: Chrome's speaker output IS the meeting audio we send to the agent,
            # so it must not be muted. PULSE_SINK is read by Chrome when it launches.
            os.environ["PULSE_SINK"] = self.output_sink
            logger.info("Chrome audio output -> PulseAudio sink %s (not muted)", self.output_sink)
        else:
            # Transcript-only bot: nobody needs the meeting audio.
            options.add_argument("--mute-audio")

        # Selenium Manager (built into Selenium 4.6+) downloads the matching chromedriver.
        self.driver = webdriver.Chrome(options=options)
        self.driver.set_page_load_timeout(30)  # fail fast & clean instead of hanging on a stuck load
        logger.info("Chrome started")

    def leave(self) -> None:
        """Close Chrome and stop the fake screen. Safe to call more than once."""
        if self.driver:
            try:
                self.driver.quit()
            except Exception as exc:
                logger.warning("Error quitting Chrome: %s", exc)
            self.driver = None
        if self._display:
            self._display.stop()
            self._display = None
        logger.info("Adapter cleaned up")

    # ---- joining ---------------------------------------------------------
    def join(self, timeout: int = 30) -> None:
        """Open the meeting, type the bot's name, and click a Join button."""
        if self.driver is None:
            raise RuntimeError("Call start() before join()")

        try:
            self.driver.get(self.meeting_url)
        except TimeoutException:
            # With page_load_strategy="eager", DOM is very likely usable even if this fires -
            # some background request just didn't finish. Log and continue rather than fail.
            logger.warning("Page load timed out after %ss; continuing since DOM should be ready", 30)


        time.sleep(10)
        # Type the display name if the guest name box shows up.
        name_box = self._wait_for(NAME_INPUT_SELECTOR, timeout)
        if name_box is not None:
            name_box.clear()
            time.sleep(2)
            name_box.send_keys(self.display_name)
            time.sleep(2)
            name_box.send_keys(Keys.ENTER)
            logger.info("Typed display name: %s", self.display_name)
        else:
            logger.info("No name box found; continuing anyway")

        logger.info("Clicked a join button")

    # ---- captions --------------------------------------------------------
    def enable_captions(self, timeout: int = 60, poll_seconds: float = 1.0,
                        tick: Callable[[], None] | None = None) -> bool:
        """
        Click 'Turn on captions', retrying until it works or we run out of time.

        Why retry: the captions button usually appears a few seconds AFTER joining,
        and can briefly disappear. Returns True if captions are on, else False.
        `tick` is called on every retry so the caller can keep its heartbeat fresh.
        """
        if self.driver is None:
            raise RuntimeError("Call start() before enable_captions()")

        deadline = time.time() + timeout
        shortcut_tried = False
        while time.time() < deadline:
            _call_tick(tick)
            if self._captions_are_on():
                logger.info("Captions are on")
                return True
            # Never wait for confirmation longer than the caller's own deadline.
            confirm = max(0.5, min(CAPTIONS_CONFIRM_SECONDS, deadline - time.time()))
            # Three ways, newest UI first: the captions dialog, a direct button, the
            # keyboard shortcut. Each is verified before it is believed.
            if self._enable_captions_via_menu(confirm, tick):
                logger.info("Captions enabled from the captions dialog")
                return True
            if self._click_captions_button() and self._wait_for_captions(confirm, tick):
                logger.info("Captions enabled with the button")
                return True
            if not shortcut_tried:
                shortcut_tried = True
                if self._press_captions_shortcut() and self._wait_for_captions(confirm,
                                                                               tick):
                    logger.info("Captions enabled with the keyboard shortcut")
                    return True
            time.sleep(poll_seconds)

        logger.error("Could not enable captions within %s seconds", timeout)
        return False

    # ---- the 2026-10 captions dialog -------------------------------------------------
    def _enable_captions_via_menu(self, confirm: float,
                                  tick: Callable[[], None] | None = None) -> bool:
        """Open "Captions and translation" and click "Turn on captions" inside it.

        Meet's toolbar button only opens a dialog now; the switch itself is a button with
        visible text and no aria-label, so it has to be found by that text. The dialog is
        closed again afterwards, so it cannot cover the caption area we read from.
        """
        menu = self._find(CAPTIONS_MENU_SELECTOR)
        if menu is None:
            return False
        # Clear the "Camera not found" toast first: it opens over this very dialog.
        self.dismiss_overlays()
        if not self._safe_click(menu, "captions menu button"):
            return False
        logger.info("Opened the captions dialog")
        clicked = self._click_text_in_dialog(CAPTIONS_ON_TEXTS)
        if not clicked:
            # Already on? The dialog would be offering "Turn off captions" instead.
            if self._dialog_has_text(CAPTIONS_OFF_TEXTS):
                logger.info("The captions dialog says captions are already on")
                self._close_dialog()
                return self._wait_for_captions(confirm, tick)
            logger.warning("No captions switch in the dialog; its buttons are: %s; "
                           "visible toasts: %s", self._dialog_button_texts(),
                           self.blocking_toast_texts())
            self._close_dialog()
            return False
        enabled = self._wait_for_captions(confirm, tick)
        self._close_dialog()
        return enabled or self._captions_are_on()

    def _dialog_buttons(self) -> list:
        """Every clickable thing inside an open dialog (or the whole page as a fallback)."""
        try:
            dialogs = self.driver.find_elements(By.CSS_SELECTOR, OPEN_DIALOG_SELECTOR)
            buttons = []
            for dialog in dialogs:
                buttons.extend(dialog.find_elements(
                    By.CSS_SELECTOR, 'button, [role="button"], [role="menuitem"]'))
            if buttons:
                return buttons
            return self.driver.find_elements(By.CSS_SELECTOR,
                                             'button, [role="button"], [role="menuitem"]')
        except Exception as exc:
            logger.debug("Dialog buttons could not be listed: %s", type(exc).__name__)
            return []

    def _dialog_button_texts(self) -> list[str]:
        texts = []
        for button in self._dialog_buttons():
            try:
                text = (button.text or "").strip()
            except Exception:
                continue
            if text:
                texts.append(text[:40])
        return texts[:12]

    def _click_text_in_dialog(self, wanted: tuple[str, ...]) -> bool:
        """Click the first dialog button whose visible text starts with one of `wanted`."""
        for button in self._dialog_buttons():
            try:
                text = (button.text or "").strip()
            except Exception:
                continue
            if not text or not any(text.lower().startswith(option.lower())
                                   for option in wanted):
                continue
            if self._safe_click(button, f"dialog item {text!r}"):
                logger.info("Clicked %r in the captions dialog", text)
                return True
        return False

    def _dialog_has_text(self, wanted: tuple[str, ...]) -> bool:
        texts = [text.lower() for text in self._dialog_button_texts()]
        return any(text.startswith(option.lower()) for text in texts for option in wanted)

    def _close_dialog(self) -> None:
        """Press Escape so the dialog stops covering the caption area. Never raises."""
        try:
            self.driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
        except Exception as exc:
            logger.debug("The dialog could not be closed: %s", type(exc).__name__)

    def _captions_are_on(self) -> bool:
        """Captions are on when the caption region (or a caption row) is on screen.

        The old proof was the "Turn off captions" button, which the 2026-10 UI does not
        have any more, so the region and the rows themselves are the primary signal.
        """
        if self._find_any((CAPTION_REGION_SELECTOR, TURN_OFF_CAPTIONS_SELECTOR,
                           CAPTIONS_OFF_SELECTOR)):
            return True
        try:
            return bool(self.driver.find_elements(By.CSS_SELECTOR, CAPTION_ROW_SELECTOR))
        except Exception:
            return False

    def _wait_for_captions(self, timeout: float,
                           tick: Callable[[], None] | None = None) -> bool:
        """Wait for captions to appear, heart-beating while we wait (Req 5.1).

        Without the tick the caller's heartbeat could go stale for the whole wait, which is
        exactly how a bot gets mistaken for dead by the next join.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            _call_tick(tick)
            if self._captions_are_on():
                return True
            time.sleep(0.5)
        return False

    def _click_captions_button(self) -> bool:
        """Click whatever "turn on captions" control exists; True if something was clicked."""
        for selector in (TURN_ON_CAPTIONS_SELECTOR, CAPTIONS_ON_SELECTOR):
            button = self._find(selector)
            if button is None:
                continue
            if self._safe_click(button, "captions button"):
                logger.info("Clicked the captions button (%s)", selector)
                return True
        return False

    def _press_captions_shortcut(self) -> bool:
        """Press Meet's captions shortcut on the page body. True if the key was sent."""
        try:
            body = self.driver.find_element(By.TAG_NAME, "body")
            body.send_keys(CAPTIONS_SHORTCUT)
            logger.info("Pressed the captions shortcut %r", CAPTIONS_SHORTCUT)
            return True
        except Exception as exc:
            logger.warning("The captions shortcut could not be sent: %s",
                           type(exc).__name__)
            return False

    def read_captions(self) -> list[dict]:
        """
        Read the caption rows currently on screen, one dict per speaker.

        Returns a list of {"speaker_id": ..., "speaker_name": ..., "text": ...} dicts
        (possibly empty). Rows with no caption text are skipped.
        """
        if self.driver is None:
            raise RuntimeError("Call start() before read_captions()")

        region = self._caption_region()
        try:
            if region is not None:
                row_elements = region.find_elements(By.CSS_SELECTOR, CAPTION_ROW_SELECTOR)
            else:
                # No region matched any label: the rows carry their own classes, so look
                # for them anywhere on the page rather than giving up (2026-10 UI change).
                row_elements = self.driver.find_elements(By.CSS_SELECTOR,
                                                         CAPTION_ROW_SELECTOR)
        except Exception as exc:
            logger.debug("Caption row lookup failed (likely a stale/removed DOM node): %s", exc)
            return []
        if not row_elements:
            self._warn_no_caption_rows(region)
        
        # Meet leaves a finished utterance's row on screen even after a new one from the
        # same speaker starts, so the same speaker can have more than one row visible at
        # once. Only the LAST (bottom-most = newest) row for a name can still be live —
        # any earlier row with that name already finished before this new one appeared.
        # Keep only the most recent row per speaker (last write wins).

        by_speaker: dict[str, dict] = {}

        for row in row_elements:
            text = self._first_text(row, CAPTION_TEXT_SELECTOR)
            if not text:
                continue
            speaker_name = self._first_text(row, CAPTION_SPEAKER_SELECTOR) or None
            speaker_id = speaker_name or "unknown"
            by_speaker[speaker_id] = {
                "speaker_id": speaker_id,
                "speaker_name": speaker_name,
                "text": text,
            }

        return list(by_speaker.values())

    # ---- clicking things that Meet likes to cover ------------------------------------
    def _safe_click(self, element, what: str = "element") -> bool:
        """Click `element` even when something is on top of it.

        Meet pops up toasts such as "Camera not found - Make sure your camera is plugged
        in" (there is no camera in a container), and the toast lands exactly over the
        captions dialog. A normal Selenium click then fails with "element click
        intercepted" and captions never turn on. So: dismiss what we can, and finally click
        through JavaScript, which does not care what is painted on top (2026-10-29).
        """
        try:
            element.click()
            return True
        except Exception as exc:
            logger.info("Direct click on the %s failed (%s); clearing overlays",
                        what, type(exc).__name__)
        self.dismiss_overlays()
        try:
            element.click()
            return True
        except Exception:
            pass
        try:
            self.driver.execute_script("arguments[0].click();", element)
            logger.info("Clicked the %s through JavaScript (something was covering it)",
                        what)
            return True
        except Exception as exc:
            logger.warning("The %s could not be clicked at all: %s", what,
                           type(exc).__name__)
            return False

    def dismiss_overlays(self) -> int:
        """Close Meet's toasts/snackbars ("Camera not found", ...). Returns how many.

        Only close buttons are clicked - never Escape, which would also close the captions
        dialog we may have just opened.
        """
        if self.driver is None:
            return 0
        closed = 0
        try:
            candidates = self.driver.find_elements(By.CSS_SELECTOR, OVERLAY_CLOSE_SELECTOR)
        except Exception as exc:
            logger.debug("Overlay lookup failed: %s", type(exc).__name__)
            return 0
        for candidate in candidates:
            try:
                if not candidate.is_displayed():
                    continue
                self.driver.execute_script("arguments[0].click();", candidate)
                closed += 1
            except Exception:
                continue
        if closed:
            logger.info("Dismissed %d overlay(s) covering the page", closed)
        return closed

    def blocking_toast_texts(self) -> list[str]:
        """Visible toast texts, for the log when something still blocks a click."""
        if self.driver is None:
            return []
        try:
            return [text.strip()[:60] for text in self.driver.execute_script(
                """
                const out = [];
                document.querySelectorAll('[role="alert"],[role="status"],[data-is-toast]')
                  .forEach((el) => { const t = (el.innerText || '').trim();
                                     if (t) out.push(t); });
                return out.slice(0, 8);
                """) or []]
        except Exception:
            return []

    def _caption_region(self):
        """The caption area, by its exact label or any region mentioning captions."""
        region = self._find(CAPTION_REGION_SELECTOR)
        if region is not None:
            return region
        for selector in ('[role="region"][aria-label*="caption" i]',
                         '[role="region"][aria-label*="subtitle" i]',
                         '[aria-label*="caption" i][role="log"]'):
            found = self._find(selector)
            if found is not None:
                return found
        return None

    def _warn_no_caption_rows(self, region) -> None:
        """Say once that captions are on but nothing can be read, and leave evidence.

        This is the failure mode that looks identical to "nobody spoke": captions enabled,
        rows never found because their class names moved.
        """
        if self._warned_no_caption_rows:
            return
        self._warned_no_caption_rows = True
        logger.warning("Captions are on but no caption row matched %s (region %s). "
                       "The row selectors in activity_js/google_meet_adapter may need "
                       "updating.", CAPTION_ROW_SELECTOR,
                       "found" if region is not None else "not found")
        try:
            html = (region.get_attribute("outerHTML") if region is not None
                    else self.driver.execute_script(
                        "return document.body ? document.body.innerHTML.slice(0, 20000) : '';"))
            path = Path("/tmp") / f"meetbot_caption_region_{int(time.time())}.html"
            path.write_text(html or "")
            logger.warning("Wrote the caption area's HTML to %s", path)
        except Exception as exc:
            logger.debug("The caption area could not be saved: %s", type(exc).__name__)

    # ---- small private helpers ------------------------------------------
    def is_in_meeting(self) -> bool:
        """True while the bot is inside the call, judged on several independent markers.

        Any in-call control (leave call, the captions buttons, the people/chat buttons, the
        caption region, participant tiles) means we are in; a lobby control (the name box,
        an "Ask to join" button) outweighs them, so the pre-join screen's self-preview can
        never be mistaken for a call. Relying on one exact aria-label is what made a bot
        that WAS admitted report `never_admitted` (2026-10-29).
        """
        if self.driver is None:
            return False
        lobby = self._find_any(LOBBY_SELECTORS)
        if lobby is not None:
            self._log_signal("lobby", lobby)
            return False
        marker = self._find_any(IN_MEETING_SELECTORS)
        self._log_signal("in_meeting" if marker else "nothing", marker or "-")
        return marker is not None

    def _find_any(self, selectors) -> str | None:
        """The first selector of `selectors` that matches something, or None."""
        for selector in selectors:
            try:
                if self._find(selector) is not None:
                    return selector
            except Exception as exc:          # a stale DOM must not end the run
                logger.debug("Selector %s could not be evaluated: %s", selector,
                             type(exc).__name__)
        return None

    def _log_signal(self, kind: str, selector: str) -> None:
        """Log which marker decided the answer, but only when it changes."""
        if (kind, selector) == self._last_signal:
            return
        self._last_signal = (kind, selector)
        logger.info("Meeting state: %s (matched %s)", kind, selector)

    def dump_dom(self, path: str) -> str | None:
        """Write what Chrome actually shows to `path` (JSON). Never raises.

        The inventory of every aria-label, role and button text on the page is what turns
        "the bot did nothing and we do not know why" into a one-line selector fix.
        """
        if self.driver is None:
            return None
        script = """
        const seen = [];
        document.querySelectorAll('button,[role="button"],input,[role="region"],[data-participant-id]')
          .forEach((el) => {
            seen.push({tag: el.tagName.toLowerCase(),
                       role: el.getAttribute('role') || '',
                       label: el.getAttribute('aria-label') || '',
                       text: (el.innerText || '').trim().slice(0, 40)});
          });
        return {url: location.href, title: document.title,
                text: (document.body ? document.body.innerText : '').slice(0, 1000),
                elements: seen.slice(0, 400)};
        """
        try:
            data = self.driver.execute_script(script)
            Path(path).write_text(json.dumps(data, indent=1, ensure_ascii=False))
        except Exception as exc:
            logger.warning("The DOM dump could not be written (%s)", type(exc).__name__)
            return None
        logger.info("Wrote a DOM dump to %s (%d elements)", path,
                    len(data.get("elements") or []))
        return path

    
    def page_state(self) -> dict:
        """A tiny snapshot of what Chrome shows: for diagnosing a lobby that never ends.

        A blank page here (no title, no text) means Chrome itself is wedged, not that the
        host has not admitted us yet - the two look identical from `is_in_meeting()`.
        """
        if self.driver is None:
            return {"driver": False}
        state: dict = {"driver": True}
        try:
            state["url"] = (self.driver.current_url or "")[:120]
            state["title"] = (self.driver.title or "")[:80]
            text = self.driver.execute_script(
                "return document.body ? document.body.innerText.slice(0, 300) : '';")
            state["text_len"] = len(text or "")
            state["text"] = " ".join((text or "").split())[:160]
            state["captions_button"] = bool(self._find(TURN_ON_CAPTIONS_SELECTOR)
                                            or self._find(TURN_OFF_CAPTIONS_SELECTOR))
            state["name_input"] = bool(self._find(NAME_INPUT_SELECTOR))
            state["in_meeting_marker"] = self._find_any(IN_MEETING_SELECTORS) or ""
            state["lobby_marker"] = self._find_any(LOBBY_SELECTORS) or ""
        except Exception as exc:        # a wedged renderer raises here; that is the finding
            state["error"] = type(exc).__name__
        return state

    def exit_kind(self) -> str:
        """Classify the page shown after leaving the meeting (design §2.3).

        Returns "meeting_ended" or "connection_lost"; no driver or an unreadable page is
        "connection_lost".
        """
        if self.driver is None:
            return EXIT_CONNECTION_LOST
        try:
            text = self.driver.execute_script(
                "return document.body ? document.body.innerText : '';")
        except Exception as exc:
            logger.warning("Could not read the exit page text: %s", exc)
            return EXIT_CONNECTION_LOST
        return classify_exit_text(text if isinstance(text, str) else "")

    # ---- live speaker activity (Req 3.1-3.3) -------------------------------------------
    def read_activity(self) -> ActivitySnapshot | None:
        """Who is speaking right now, in ONE execute_script round trip (design §3.1).

        Returns None when the page cannot be read at all; the tracker treats that as "no
        information" rather than silence. The selectors are UNVERIFIED (see activity_js.py),
        so an empty snapshot is normal until the DOM spike confirms them.
        """
        if self.driver is None:
            return None
        try:
            result = self.driver.execute_script(
                ACTIVITY_SNAPSHOT_JS, TILE_SELECTOR, SPEAKING_TILE_SELECTOR,
                SPEAKING_ATTRIBUTE_PRESENT_SELECTOR, MORE_OPTIONS_LABEL_PREFIX)
        except Exception as exc:
            logger.debug("Speaker tile snapshot failed: %s", type(exc).__name__)
            return None
        if not isinstance(result, dict):
            return None
        raw = result.get("speaking") or []
        names = tuple(str(name).strip() for name in raw
                      if isinstance(name, (str, int, float)) and str(name).strip())
        return ActivitySnapshot(names, bool(result.get("tile_signal_found")))

    # ---- people (leave-when-alone; later presence) -------------------------------------
    # The selectors in activity_js.py are UNVERIFIED (docs/livekit-integration/
    # meet-dom-notes.md), so every step is tolerant: anything odd gives None ("unknown"),
    # which never makes the bot leave (Req 1.9).
    def read_people(self) -> PeopleReading | None:
        """Read who is in the call: the People panel, else the tile labels, else None."""
        if self.driver is None:
            return None
        try:
            names = self._read_people_panel()
            if names is not None:
                return PeopleReading(names=names, source="panel")
            names = self._read_tile_names()
            if names is not None:
                return PeopleReading(names=names, source="tiles")
        except Exception as exc:
            logger.warning("Could not read the participant list: %s", type(exc).__name__)
        return None

    def _read_people_panel(self) -> tuple[str, ...] | None:
        """Open the panel if needed (button, else Ctrl+Alt+P), read it, close what we opened."""
        items = self.driver.find_elements(By.CSS_SELECTOR, PARTICIPANT_ITEMS_SELECTOR)
        if items:
            return self._panel_names(items)
        opener = self._open_people_panel()
        if opener is None:
            return None
        try:
            deadline = time.time() + PEOPLE_PANEL_WAIT_SECONDS
            while True:
                items = self.driver.find_elements(By.CSS_SELECTOR, PARTICIPANT_ITEMS_SELECTOR)
                if items or time.time() >= deadline:
                    break
                time.sleep(PEOPLE_PANEL_POLL_SECONDS)
            # The bot itself is always listed, so an empty list means "not readable".
            return self._panel_names(items) if items else None
        finally:
            self._toggle_people_panel(opener)

    def _open_people_panel(self) -> str | None:
        """Toggle the panel open; returns how ("button" / "shortcut"), or None if impossible."""
        for how in ("button", "shortcut"):
            try:
                if self._toggle_people_panel(how):
                    return how
            except Exception as exc:
                logger.debug("Opening the People panel via %s failed: %s", how, exc)
        return None

    def _toggle_people_panel(self, how: str) -> bool:
        """Click the People button or press the shortcut once. False if there is no button."""
        if how == "button":
            button = self._find(PEOPLE_BUTTON_SELECTOR)
            if button is None:
                return False
            button.click()
            return True
        keys = "".join(_SHORTCUT_KEYS.get(key, key) for key in PEOPLE_PANEL_SHORTCUT)
        # Modifiers in one send_keys call stay pressed until the call ends: a chord.
        self.driver.find_element(By.TAG_NAME, "body").send_keys(keys)
        return True

    def _panel_names(self, items) -> tuple[str, ...]:
        """Names from panel list items, minus this bot. Duplicates are kept (Req 3.5)."""
        names: list[str] = []
        own = self.display_name.strip().casefold()
        for item in items:
            label = (item.get_attribute("aria-label") or "").strip()
            if not label:
                label = next((line.strip() for line in (item.text or "").splitlines()
                              if line.strip()), "")
            if not label:
                continue
            if label.casefold().endswith(SELF_NAME_SUFFIX):
                continue   # "(You)" marks this bot's own entry
            if label.casefold() == own:
                continue
            names.append(label)
        return tuple(names)

    def _read_tile_names(self) -> tuple[str, ...] | None:
        """Names from the tiles' "More options for <name>" buttons; None when none are found."""
        buttons = self.driver.find_elements(By.CSS_SELECTOR, MORE_OPTIONS_BUTTON_SELECTOR)
        prefix = MORE_OPTIONS_LABEL_PREFIX.casefold()
        own = self.display_name.strip().casefold()
        names: dict[str, None] = {}   # one person can have two tiles (e.g. presenting)
        found = False
        for button in buttons:
            label = (button.get_attribute("aria-label") or "").strip()
            if not label.casefold().startswith(prefix):
                continue
            found = True
            name = label[len(prefix):].strip()
            if name and name.casefold() != own:
                names[name] = None
        return tuple(names) if found else None

    def ensure_unmuted(self, timeout: int = 15, poll_seconds: float = 1.0,
                       tick: Callable[[], None] | None = None) -> None:
        """
        Best-effort: if the mic is muted, click to unmute so participants can hear us.

        Retries over a window because the toolbar/mic button can appear a moment after
        admission, and Meet may briefly show popups (e.g. 'Camera unavailable') right after
        joining. Uses a CONTAINS match because Meet's label includes a keyboard shortcut,
        e.g. 'Turn on microphone (ctrl + d)'. `tick` is called on every retry.
        """
        if self.driver is None:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            _call_tick(tick)
            # If a 'Turn off microphone' button exists, the mic is already ON -> done.
            if self._find('button[aria-label*="Turn off microphone"]'):
                logger.info("Microphone already on")
                return
            button = self._find(TURN_ON_MIC_SELECTOR)   # present only when muted
            if button is not None:
                try:
                    self._safe_click(button, "unmute button")
                    logger.info("Unmuted microphone")
                    return
                except Exception as exc:
                    logger.warning("Unmute click failed, will retry: %s", exc)
            time.sleep(poll_seconds)
        logger.warning("Could not confirm the mic was unmuted within %ss "
                       "(mic button not found — the aria-label may have changed)", timeout)
    
    def get_display_number(self) -> int | None:
        """Return the Xvfb screen number (e.g. 3), or None if not using a virtual display"""
        if self._display is None:
            return None
        return self._display.display
    
    def _find(self, css: str):
        """Return the first element matching a selector, or None. Never raises."""
        elements = self.driver.find_elements(By.CSS_SELECTOR, css)
        return elements[0] if elements else None

    def _wait_for(self, css: str, timeout: int):
        """Wait up to `timeout` seconds for an element to appear; return it or None."""
        try:
            return WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, css))
            )
        except Exception:
            return None
    
    def _first_text(self, element, css: str) -> str:
        try:
            """Return the stripped text of the first child matching css, or "" if none match."""
            matches = element.find_elements(By.CSS_SELECTOR, css)
            return matches[0].text.strip() if matches else ""
        except Exception as exc:
            logger.debug("Caption text lookup failed (likely a stale/removed DOM node): %s", exc)
            return ""


    def _click_button_with_text(self, texts, timeout: int) -> bool:
        """Keep looking for a <button> whose visible text is one of `texts`, then click it."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            for button in self.driver.find_elements(By.TAG_NAME, "button"):
                label = (button.text or "").strip()
                if label in texts:
                    if self._safe_click(button, f"button {label!r}"):
                        return True
            time.sleep(1)
        return False