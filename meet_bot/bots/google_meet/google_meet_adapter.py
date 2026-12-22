import logging
import os
import random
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
from selenium.webdriver.chrome.service import Service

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

from bots.google_meet import quiet_page, slow_join
from bots.google_meet.chromedriver_patch import driver_without_marker, patch_enabled
# Meet's texts live in quiet_page.py (shared with the quiet reader); re-exported here.
from bots.google_meet.quiet_page import (  # noqa: F401
    BLOCKED_TEXTS,
    GUEST_BUTTON_TEXTS,
    JOIN_BUTTON_TEXTS,
    WAITING_ROOM_TEXTS,
)

logger = logging.getLogger(__name__)

# Chrome's time zone (TASK-003): e.g. Asia/Kolkata so it matches where the server's IP is.
# Empty = the process's own time zone. Only Chrome gets it; the logs keep theirs.
CHROME_TIMEZONE_ENV = "MEETBOT_CHROME_TIMEZONE"


class _HumanInputUnavailable(Exception):
    """Human-like X11 input cannot be used here (no python-xlib, X display or XTEST)."""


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
# Meet's guest name box: older UI labels it "Your name"; the 2026-12 "Enter your name to
# join" dialog only has a placeholder.
NAME_INPUT_SELECTOR = ('input[aria-label="Your name"], input[aria-label*="your name" i], '
                       'input[placeholder*="your name" i]')
# Pre-join camera toggle (shown only while the camera is ON).
TURN_OFF_CAMERA_SELECTOR = 'button[aria-label*="Turn off camera" i], [role="button"][aria-label*="Turn off camera" i]'
TURN_ON_CAPTIONS_SELECTOR = 'button[aria-label="Turn on captions"]'
TURN_OFF_CAPTIONS_SELECTOR = 'button[aria-label="Turn off captions"]'
# The area where caption text appears. This is the selector MOST likely to need tuning.
CAPTION_REGION_SELECTOR = 'div[role="region"][aria-label="Captions"]'
# JOIN_BUTTON_TEXTS, GUEST_BUTTON_TEXTS, BLOCKED_TEXTS, WAITING_ROOM_TEXTS: quiet_page.py.
# How the pre-join screen is operated:
#   humanized (default): the slow, quiet guest join (slow_join.py): real X11 mouse and
#                        keyboard on the bot's own Xvfb, the page read only through DevTools
#                        DOM commands; needs python-xlib + Xvfb.
#   keyboard: Selenium key events only (the old behaviour; no Xvfb needed).
UI_MODE_ENV = "MEETBOT_UI_MODE"
# Meet shows this button ONLY when the mic is currently muted. (May need tuning, like captions.)
TURN_ON_MIC_SELECTOR = 'button[aria-label*="Turn on microphone"]'

CAPTION_ROW_SELECTOR = ".nMcdL"
CAPTION_SPEAKER_SELECTOR = ".NWpY1d"
CAPTION_TEXT_SELECTOR = ".ygicle"
# What Meet's captions call the browser's own user, i.e. the bot itself.
SELF_CAPTION_LABELS = frozenset({"you"})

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
# Meet's waiting room (2026-12) already shows the in-call toolbar: "Leave call", the mic and
# camera buttons, "Chat with everyone". So none of IN_MEETING_SELECTORS can tell it from a
# real call, and a bot still waiting to be admitted looked admitted: it then tried to turn
# captions on (there is no captions button yet), gave up after 60 s and transcribed with
# no speaker names. Only the text on the page tells the two apart (seen 2026-12-20):
# WAITING_ROOM_TEXTS (quiet_page.py).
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

def _starts_a_line(text: str, wanted: tuple[str, ...]) -> bool:
    """True when a line of `text` starts with one of `wanted` (case-insensitive).

    Meet's dialog buttons put the icon's ligature name on a line of its own before the
    label ("closed_caption_off\nTurn on captions", seen 2026-12-20), so the label is not
    always at the start of the button's text.
    """
    lines = [line.strip().lower() for line in text.splitlines()]
    return any(line.startswith(option.lower()) for line in lines for option in wanted)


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
        # The slow, quiet join (TASK-003): one record per attempt, a keep-alive callback
        # the controller sets for the long waits, the settings read at the first join.
        self.join_attempts: list[dict] = []
        self._tick: Callable[[], None] | None = None
        self._join_config: slow_join.JoinConfig | None = None
        self._rng = random.Random()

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
        self._launch_chrome()

    def _launch_chrome(self) -> None:
        """Start Chrome (and chromedriver) on the current DISPLAY with a fresh profile.

        Guest only for now (2026-12-22): MEETBOT_CHROME_PROFILE_DIR stays empty, so every
        start, and so every join attempt, gets a new temporary profile.
        """
        options = Options()
        # IMPORTANT: no --headless. Google Meet blocks headless Chrome.
        options.page_load_strategy = "eager"   # don't wait for full 'load' event, only DOM-ready

        # Signed-in mode: reuse a Chrome profile in which the bot's Google account is
        # already logged in (see `manage.py meetbot_login`). Google blocks anonymous
        # automated guests ("You can't join this video call"); signed-in ones are let
        # through. One profile can be used by ONE running bot at a time.
        profile_dir = os.environ.get("MEETBOT_CHROME_PROFILE_DIR", "").strip()
        if profile_dir:
            options.add_argument(f"--user-data-dir={os.path.expanduser(profile_dir)}")
            options.add_argument("--profile-directory=Default")
            logger.info("Signed-in mode: using Chrome profile %s", profile_dir)

        options.add_argument("--no-sandbox")            # needed inside containers
        options.add_argument("--disable-dev-shm-usage") # avoid Chrome crashes in containers
        options.add_argument("--use-fake-ui-for-media-stream")  # auto-accept mic/cam popups
        options.add_argument("--disable-blink-features=AutomationControlled")  # look less like a bot
        options.add_argument("--window-size=1280,720")
        options.add_argument("--window-position=0,0")  # human_input maps page -> screen
        # The "Chrome is being controlled by automated test software" infobar steals a strip
        # of the window and pushes Meet's toolbar down; drop it so the layout matches what a
        # normal browser shows (and the live view is easier to read).
        options.add_argument("--disable-infobars")
        # chromedriver also adds --password-store=basic / --use-mock-keychain by default;
        # with them Chrome cannot decrypt a profile signed in from normal Chrome (system
        # keyring), so a signed-in-mode bot would start signed OUT. Drop them too.
        options.add_experimental_option(
            "excludeSwitches", ["enable-automation", "password-store", "use-mock-keychain"])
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
        # Software WebGL on the virtual display (Xvfb has no GPU; a browser without
        # WebGL is unusual).
        options.add_argument("--use-gl=angle")
        options.add_argument("--use-angle=swiftshader")
        options.add_argument("--enable-unsafe-swiftshader")
        # Optional chromedriver override (env CHROMEDRIVER_PATH); default = Selenium Manager.
        # Either way the driver's automation marker is removed first (TASK-003).
        driver_path = os.environ.get("CHROMEDRIVER_PATH", "").strip() or None
        if patch_enabled():
            driver_path = driver_without_marker(driver_path, options)
        self.driver = webdriver.Chrome(
            service=Service(executable_path=driver_path, env=self._chrome_environment()),
            options=options)
        self.driver.set_page_load_timeout(30)  # fail fast & clean instead of hanging on a stuck load
        logger.info("Chrome started")

    @staticmethod
    def _chrome_environment() -> dict[str, str] | None:
        """The environment for chromedriver (and so Chrome): ours, plus TZ if one is set."""
        zone = os.environ.get(CHROME_TIMEZONE_ENV, "").strip()
        if not zone:
            return None
        logger.info("Chrome time zone: %s", zone)
        return {**os.environ, "TZ": zone}

    def _restart_browser(self) -> None:
        """Quit Chrome and start a new one (fresh profile: no cookies from a refusal).

        The Xvfb screen, and so the live view and the audio devices, stay as they are.
        """
        if self.driver is not None:
            try:
                self.driver.quit()
            except Exception as exc:
                logger.warning("Error quitting Chrome before a new join attempt: %s", exc)
            self.driver = None
        self._launch_chrome()

    def set_tick(self, tick: Callable[[], None] | None) -> None:
        """A keep-alive (heartbeat) callback for the long waits of the slow join."""
        self._tick = tick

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
    def join(self, timeout: int = 30) -> bool | None:
        """Open the meeting and ask to join as a guest.

        Humanized mode (the default) runs the slow, quiet join (slow_join.py) with up to
        MEETBOT_JOIN_ATTEMPTS attempts, each after the first in a fresh browser. Returns
        True once the bot has asked to join (or is in), False when no attempt got through
        (Google refused it, or the page never became usable). Keyboard mode returns None:
        it cannot tell.
        """
        if self.driver is None:
            raise RuntimeError("Call start() before join()")
        if self._ui_mode() == "humanized":
            try:
                return self._join_attempts()
            except _HumanInputUnavailable as exc:
                logger.warning("Humanized join unavailable (%s); using keyboard mode", exc)
        self._open_meeting()
        self._join_with_keyboard(timeout)
        return None

    def _open_meeting(self) -> None:
        try:
            self.driver.get(self.meeting_url)
        except TimeoutException:
            # With page_load_strategy="eager", DOM is very likely usable even if this fires -
            # some background request just didn't finish. Log and continue rather than fail.
            logger.warning("Page load timed out after %ss; continuing since DOM should be ready", 30)

    def _join_with_keyboard(self, timeout: int) -> None:
        """The old keyboard-only join (MEETBOT_UI_MODE=keyboard, or no Xvfb)."""
        time.sleep(10)
        # Keyboard only from here on: mouse/JavaScript clicks on Meet's pre-join screen
        # get the guest refused ("You can't join this video call"); typing the name
        # and pressing ENTER, like a person, does not.
        # Meet (2026-12) can show a "Continue as guest" / "Sign in" choice before the
        # name box. Without it the name box never appears and nobody sees a request.
        if self._press_enter_on_button(GUEST_BUTTON_TEXTS, 5):
            logger.info("Pressed ENTER on 'Continue as guest'")
            time.sleep(3)
        # Type the display name if the guest name box shows up.
        name_box = self._wait_for(NAME_INPUT_SELECTOR, timeout)
        if name_box is not None:
            name_box.clear()
            time.sleep(2)
            name_box.send_keys(self.display_name)
            time.sleep(1)
            # Camera off with Meet's own shortcut (ctrl+e) while focus is in the name
            # box, so a laptop's real webcam is not shown on the bot's tile.
            if self._find(TURN_OFF_CAMERA_SELECTOR) is not None:
                name_box.send_keys(Keys.CONTROL, "e")
                time.sleep(1)
                logger.info("Turned the camera off (ctrl+e) before joining")
            time.sleep(1)
            name_box.send_keys(Keys.ENTER)
            logger.info("Typed display name and pressed ENTER: %s", self.display_name)
        else:
            logger.info("No name box found (signed in?); pressing ENTER on the join button instead")
            # Signed in: no name box, so turn the camera off with Meet's shortcut here.
            if self._find(TURN_OFF_CAMERA_SELECTOR) is not None:
                try:
                    self.driver.find_element(By.TAG_NAME, "body").send_keys(Keys.CONTROL, "e")
                    time.sleep(1)
                    logger.info("Turned the camera off (ctrl+e) before joining")
                except Exception as exc:
                    logger.info("Could not turn the camera off: %s", exc)
            if self._press_enter_on_button(JOIN_BUTTON_TEXTS, 10):
                logger.info("Pressed ENTER on a join button")
            else:
                logger.info("No join button visible")
        time.sleep(3)

    def _ui_mode(self) -> str:
        mode = os.environ.get(UI_MODE_ENV, "humanized").strip().lower() or "humanized"
        if mode == "humanized" and not self.use_virtual_display:
            # Never drive the real desktop's mouse and keyboard.
            return "keyboard"
        return mode

    # ---- the slow, quiet join (TASK-003) ------------------------------------------------
    def _config(self) -> slow_join.JoinConfig:
        if self._join_config is None:
            self._join_config = slow_join.join_config()
        return self._join_config

    def _join_attempts(self) -> bool:
        """Run join attempts until one gets through or none is left (see join())."""
        config = self._config()
        while len(self.join_attempts) < config.attempts:
            number = len(self.join_attempts) + 1
            if self.join_attempts:
                # A pause like a person trying again, then a new browser: a fresh profile
                # carries no cookies from the refusal.
                pause = config.retry_pause * self._rng.uniform(0.5, 1.5)
                logger.warning("Join attempt %d/%d in %.0f s, in a fresh browser", number,
                               config.attempts, pause)
                self._sleep_with_tick(pause)
                self._restart_browser()
            outcome = self._one_attempt(number, config)
            if outcome in slow_join.SUCCESS_OUTCOMES:
                return True
            if outcome == slow_join.DENIED:     # a person said no: never ask again
                return False
        logger.warning("No join attempt got through (%d tried)", len(self.join_attempts))
        return False

    def _one_attempt(self, number: int, config: slow_join.JoinConfig) -> str:
        human = self._human_input()          # before opening the page: keyboard fallback
        began = time.time()
        flow = None
        try:
            self._open_meeting()
            flow = slow_join.GuestJoin(quiet_page.QuietPage(self.driver), human,
                                       self.display_name, config.pace, rng=self._rng,
                                       tick=self._tick)
            outcome = flow.run()
        except Exception:
            logger.exception("Join attempt %d failed", number)
            outcome = "error"
        finally:
            human.close()
        asked_after = flow.asked_after if flow is not None else None
        self.join_attempts.append({
            "attempt": number,
            "outcome": outcome,
            "pace": config.pace.name,
            "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(began)),
            "seconds": round(time.time() - began),
            "asked_after_seconds": round(asked_after) if asked_after is not None else None,
        })
        logger.info("Join attempt %d/%d: %s", number, config.attempts, outcome)
        return outcome

    def _human_input(self):
        """The X11 mouse/keyboard of the bot's own screen (raises _HumanInputUnavailable)."""
        try:
            from bots.google_meet.human_input import HumanInput
            return HumanInput(os.environ.get("DISPLAY"), rng=self._rng)
        except Exception as exc:  # python-xlib missing, no X display, no XTEST
            raise _HumanInputUnavailable(exc) from exc

    def _sleep_with_tick(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            time.sleep(min(left, 5.0))
            if self._tick is not None:
                try:
                    self._tick()
                except Exception:
                    logger.exception("tick callback failed between join attempts")

    def retry_join(self, reason: str = "refused") -> bool:
        """Ask again after the bot lost its place while waiting to be admitted.

        `reason` is what the admission wait saw (refused, still_there, pre_join); it is
        added to the last attempt's record. Returns True when a new attempt got through,
        False when none is left (or this is not the humanized join).
        """
        if self.join_attempts:
            self.join_attempts[-1]["then"] = reason
        if self.driver is None or self._ui_mode() != "humanized":
            return False
        if len(self.join_attempts) >= self._config().attempts:
            logger.warning("No join attempt left after the bot was %s while waiting", reason)
            return False
        try:
            return self._join_attempts()
        except _HumanInputUnavailable as exc:
            logger.warning("Cannot try again: %s", exc)
            return False

    def join_summary(self) -> dict:
        """What the join did, for Bot.settings["join"] and the bot API."""
        return {"pace": self._config().pace.name if self._join_config else None,
                "attempts": [dict(a) for a in self.join_attempts]}

    # The admission wait reads the page quietly too (no script in the page until admitted).
    LOBBY_STATES = {
        quiet_page.IN_MEETING: "in_meeting",
        quiet_page.WAITING: "waiting",
        quiet_page.DENIED: "denied",
        quiet_page.UNANSWERED: "unanswered",
        quiet_page.BLOCKED: "refused",
        quiet_page.LEFT: "refused",
        quiet_page.STILL_THERE: "still_there",
        quiet_page.CHOOSER: "pre_join",
        quiet_page.NAME_BOX: "pre_join",
        quiet_page.JOIN_READY: "pre_join",
    }

    def lobby_state(self) -> str:
        """in_meeting | waiting | denied | unanswered | refused | still_there | pre_join |
        unknown,
        read quietly (DevTools DOM commands only)."""
        if self.driver is None:
            return "unknown"
        try:
            view = quiet_page.QuietPage(self.driver).snapshot()
        except Exception as exc:
            logger.debug("Quiet lobby read failed: %s", type(exc).__name__)
            return "unknown"
        return self.LOBBY_STATES.get(view.state, "unknown")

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
            if not text or not _starts_a_line(text, wanted):
                continue
            if self._safe_click(button, f"dialog item {text!r}"):
                logger.info("Clicked %r in the captions dialog", text)
                return True
        return False

    def _dialog_has_text(self, wanted: tuple[str, ...]) -> bool:
        return any(_starts_a_line(text, wanted) for text in self._dialog_button_texts())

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

        #
        # Two more things Meet does (seen 2026-12-20):
        # - A speaker's follow-on row carries no name; the name is only on the first row of
        #   their run. Such a row belongs to the nearest named row above it, not to
        #   "unknown".
        # - The bot's own speech is captioned as "You", never under its display name.

        by_speaker: dict[str, dict] = {}
        last_name: str | None = None

        for row in row_elements:
            speaker_name = self._first_text(row, CAPTION_SPEAKER_SELECTOR) or None
            if speaker_name:
                last_name = speaker_name
            else:
                speaker_name = last_name
            text = self._first_text(row, CAPTION_TEXT_SELECTOR)
            if not text:
                continue
            if speaker_name and speaker_name.strip().casefold() in SELF_CAPTION_LABELS:
                speaker_name = self.display_name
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
        waiting = self._waiting_room_text()
        if waiting is not None:
            self._log_signal("waiting_room", waiting)
            return False
        marker = self._find_any(IN_MEETING_SELECTORS)
        self._log_signal("in_meeting" if marker else "nothing", marker or "-")
        return marker is not None

    def _waiting_room_text(self) -> str | None:
        """The waiting-room message on the page, or None (also None if the page is unreadable)."""
        try:
            text = (self.driver.find_element(By.TAG_NAME, "body").text or "").lower()
        except Exception:
            return None
        for phrase in WAITING_ROOM_TEXTS:
            if phrase.lower() in text:
                return phrase
        return None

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
        "the bot did nothing and we do not know why" into a one-line selector fix. Read
        through DevTools DOM commands (no script in the page): it runs in the lobby too.
        """
        if self.driver is None:
            return None
        try:
            page = quiet_page.QuietPage(self.driver)
            view = page.snapshot()
            doc = page.last_document
            seen = [{"tag": e.tag.lower(), "role": e.attrs.get("role", ""),
                     "label": e.attrs.get("aria-label", ""), "text": e.text[:40],
                     "drawn": page.box(e) is not None}
                    for e in doc.elements
                    if e.is_button() or e.tag == "INPUT" or e.attrs.get("role") == "region"
                    or "data-participant-id" in e.attrs][:400]
            title = next((e.text for e in doc.elements if e.tag == "TITLE"), "")
            data = {"url": doc.url, "title": title, "page": view.state,
                    "text": doc.root_text[:1000], "elements": seen}
            Path(path).write_text(json.dumps(data, indent=1, ensure_ascii=False))
        except Exception as exc:
            logger.warning("The DOM dump could not be written (%s)", type(exc).__name__)
            return None
        logger.info("Wrote a DOM dump to %s (%d elements)", path, len(seen))
        return path

    def page_state(self) -> dict:
        """A tiny snapshot of what Chrome shows: for diagnosing a lobby that never ends.

        A blank page here (no title, no text) means Chrome itself is wedged, not that the
        host has not admitted us yet - the two look identical from `is_in_meeting()`.
        Read quietly (DevTools DOM commands), because it runs while waiting to be admitted.
        """
        if self.driver is None:
            return {"driver": False}
        state: dict = {"driver": True}
        try:
            page = quiet_page.QuietPage(self.driver)
            view = page.snapshot()
            doc = page.last_document
            title = next((e.text for e in doc.elements if e.tag == "TITLE"), "")
            state.update(url=view.url[:120], title=title[:80], page=view.state,
                         text_len=len(doc.root_text), text=doc.root_text[:160],
                         name_input=view.name_box is not None,
                         join_button=view.join_button is not None)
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


    def _press_enter_on_button(self, texts, timeout: int) -> bool:
        """Find a visible button whose text CONTAINS one of `texts` and press ENTER on
        it (a keyboard event, not a mouse/JavaScript click)."""
        wanted = tuple(t.lower() for t in texts)
        deadline = time.time() + timeout
        while time.time() < deadline:
            for button in self.driver.find_elements(By.CSS_SELECTOR, 'button, [role="button"]'):
                try:
                    label = (button.text or "").strip()
                    if button.is_displayed() and any(w in label.lower() for w in wanted):
                        button.send_keys(Keys.ENTER)
                        return True
                except Exception:
                    continue  # stale node or not focusable; try the next one
            time.sleep(1)
        return False

    def _click_button_containing(self, texts, timeout: int) -> bool:
        """Like _click_button_with_text, but matches when the button's visible text
        CONTAINS one of `texts` (case-insensitive), so icon ligatures such as
        "arrow_forward" next to the label do not stop the match."""
        wanted = tuple(t.lower() for t in texts)
        deadline = time.time() + timeout
        while time.time() < deadline:
            for button in self.driver.find_elements(By.CSS_SELECTOR, 'button, [role="button"]'):
                try:
                    label = (button.text or "").strip()
                    shown = button.is_displayed()
                except Exception:
                    continue  # stale node
                if shown and any(w in label.lower() for w in wanted):
                    if self._safe_click(button, f"button {label!r}"):
                        return True
            time.sleep(1)
        return False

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