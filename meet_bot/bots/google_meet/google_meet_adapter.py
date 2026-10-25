import logging
import os
import time

from pyvirtualdisplay import Display
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from selenium.common.exceptions import TimeoutException

logger = logging.getLogger(__name__)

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
    def enable_captions(self, timeout: int = 60, poll_seconds: float = 1.0) -> bool:
        """
        Click 'Turn on captions', retrying until it works or we run out of time.

        Why retry: the captions button usually appears a few seconds AFTER joining,
        and can briefly disappear. Returns True if captions are on, else False.
        """
        if self.driver is None:
            raise RuntimeError("Call start() before enable_captions()")

        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._find(TURN_OFF_CAPTIONS_SELECTOR):
                logger.info("Captions are already on")
                return True

            button = self._find(TURN_ON_CAPTIONS_SELECTOR)
            if button is not None:
                try:
                    button.click()
                except Exception as exc:
                    logger.warning("Clicking captions button failed: %s", exc)
                # Confirm it worked by waiting for the 'Turn off captions' button.
                if self._wait_for(TURN_OFF_CAPTIONS_SELECTOR, 5) is not None:
                    logger.info("Captions enabled")
                    return True

            time.sleep(poll_seconds)

        logger.error("Could not enable captions within %s seconds", timeout)
        return False

    def read_captions(self) -> list[dict]:
        """
        Read the caption rows currently on screen, one dict per speaker.

        Returns a list of {"speaker_id": ..., "speaker_name": ..., "text": ...} dicts
        (possibly empty). Rows with no caption text are skipped.
        """
        if self.driver is None:
            raise RuntimeError("Call start() before read_captions()")

        region = self._find(CAPTION_REGION_SELECTOR)
        if region is None:
            return []
        
        try:
            row_elements = region.find_elements(By.CSS_SELECTOR, CAPTION_ROW_SELECTOR)
        except Exception as exc:
            logger.debug("Caption row lookup failed (likely a stale/removed DOM node): %s", exc)
            return []
        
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

    # ---- small private helpers ------------------------------------------
    def is_in_meeting(self) -> bool:
        """Best-effort: we're still in the meeting if the caption controls are present."""
        if self.driver is None:
            return False
        return bool(
            self._find(TURN_ON_CAPTIONS_SELECTOR) or self._find(TURN_OFF_CAPTIONS_SELECTOR)
        )
    
    def ensure_unmuted(self, timeout: int = 15, poll_seconds: float = 1.0) -> None:
        """
        Best-effort: if the mic is muted, click to unmute so participants can hear us.

        Retries over a window because the toolbar/mic button can appear a moment after
        admission, and Meet may briefly show popups (e.g. 'Camera unavailable') right after
        joining. Uses a CONTAINS match because Meet's label includes a keyboard shortcut,
        e.g. 'Turn on microphone (ctrl + d)'.
        """
        if self.driver is None:
            return
        deadline = time.time() + timeout
        while time.time() < deadline:
            # If a 'Turn off microphone' button exists, the mic is already ON -> done.
            if self._find('button[aria-label*="Turn off microphone"]'):
                logger.info("Microphone already on")
                return
            button = self._find(TURN_ON_MIC_SELECTOR)   # present only when muted
            if button is not None:
                try:
                    button.click()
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
                    try:
                        button.click()
                        return True
                    except Exception:
                        pass  # button not clickable yet; keep trying
            time.sleep(1)
        return False