"""
The slow, quiet guest join (TASK-003).

One join attempt, the way a person does it, on a page that has just been opened:

1. wait for Meet's pre-join page to be ready ("Getting ready..." can last 20 s or more);
2. look at it for a moment (5-10 s), the hand resting and drifting a little;
3. click "Continue as guest", type the name at human speed, turn the camera off;
4. rest the pointer on "Ask to join" for a moment, click it (if the button cannot be
   clicked, press Enter in the name box, which asks to join too);
5. watch for up to 30 s: the waiting room means "asked", "You can't join this video call"
   or being sent off meet.google.com means "refused".

The page is only READ through DevTools DOM commands (quiet_page.py) and only OPERATED
through the real X11 mouse and keyboard (human_input.py): no script runs inside the Meet
page from the moment it is opened until the bot has asked to join.

`GuestJoin` takes the page, the input device, the pace, a random generator, a sleep and a
clock, so every path is unit-tested with fakes and a fake clock (test_slow_join.py).
"""
from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace

from bots.google_meet import quiet_page as qp

logger = logging.getLogger(__name__)

# Attempt outcomes.
ASKED = "asked"                          # asked to join (waiting room, or no refusal seen)
IN_MEETING = "in_meeting"                # let straight in
REFUSED_ON_LOAD = "refused_on_load"      # refused before the bot asked
REFUSED_AFTER_ASK = "refused_after_ask"  # refused after "Ask to join"
PAGE_NOT_READY = "page_not_ready"        # the pre-join page never became usable
NO_NAME_BOX = "no_name_box"              # clicked "Continue as guest", no name box came
NO_JOIN_BUTTON = "no_join_button"        # no usable "Ask to join" / "Join now"
DENIED = "denied"                        # a person said no: never retry
UNANSWERED = "unanswered"                # the request expired unanswered: retry
SUCCESS_OUTCOMES = frozenset({ASKED, IN_MEETING})
REFUSED_OUTCOMES = frozenset({REFUSED_ON_LOAD, REFUSED_AFTER_ASK})

Range = tuple[float, float]


@dataclass(frozen=True)
class JoinPace:
    """Every wait of one attempt, in seconds ((low, high) ranges are drawn at random)."""

    name: str
    page_ready_timeout: float = 90.0   # "Getting ready..." took >20 s on the dev server
    poll: Range = (2.0, 3.5)           # between two quiet page reads
    # Looking at the page before the first click. Was 15-35 s: on top of a ~10 s page
    # load that felt far too long when watched live (2026-12-22).
    settle: Range = (5.0, 10.0)
    after_guest: Range = (3.0, 7.0)
    name_box_timeout: float = 30.0
    before_typing: Range = (0.8, 2.0)
    key_gap: Range = (0.12, 0.32)
    after_name: Range = (2.0, 5.0)
    after_camera: Range = (1.5, 3.5)
    join_button_timeout: float = 20.0
    hover_join: Range = (0.6, 1.8)     # pointer resting on "Ask to join" before the click
    refusal_watch: float = 30.0        # bot 23 was refused 30 s after asking (2026-12-22)
    click_again_after: float = 8.0     # the join button still there: the click was lost


SLOW = JoinPace("slow")
# The previous timing (about 20 s from page load to "Ask to join"), kept for comparison runs.
FAST = replace(SLOW, name="fast", settle=(4.0, 8.0), after_guest=(2.0, 3.5),
               before_typing=(0.4, 0.9), key_gap=(0.07, 0.2), after_name=(0.6, 1.4),
               after_camera=(0.8, 1.6), hover_join=(0.2, 0.6))
PACES = {pace.name: pace for pace in (SLOW, FAST)}

# Environment settings (read by the adapter at join time; validated by bots/checks.py).
PACE_ENV = "MEETBOT_JOIN_PACE"
ATTEMPTS_ENV = "MEETBOT_JOIN_ATTEMPTS"
RETRY_PAUSE_ENV = "MEETBOT_JOIN_RETRY_PAUSE_SECONDS"
DEFAULT_ATTEMPTS = 3
ATTEMPTS_RANGE = (1, 10)
DEFAULT_RETRY_PAUSE = 45.0
RETRY_PAUSE_RANGE = (0.0, 600.0)


@dataclass(frozen=True)
class JoinConfig:
    pace: JoinPace = SLOW
    attempts: int = DEFAULT_ATTEMPTS
    retry_pause: float = DEFAULT_RETRY_PAUSE   # +-50 % jitter between attempts


def join_config_errors(environ: Mapping[str, str] | None = None) -> list[str]:
    """Problems with the MEETBOT_JOIN_* settings, as readable sentences (empty = fine)."""
    env = os.environ if environ is None else environ
    errors = []
    pace = (env.get(PACE_ENV) or "").strip().lower()
    if pace and pace not in PACES:
        errors.append(f"{PACE_ENV} must be one of {', '.join(sorted(PACES))}, not {pace!r}")
    for name, cast, (low, high) in ((ATTEMPTS_ENV, int, ATTEMPTS_RANGE),
                                    (RETRY_PAUSE_ENV, float, RETRY_PAUSE_RANGE)):
        raw = (env.get(name) or "").strip()
        if not raw:
            continue
        try:
            value = cast(raw)
        except ValueError:
            errors.append(f"{name} must be a number, not {raw!r}")
            continue
        if not low <= value <= high:
            errors.append(f"{name} must be between {low:g} and {high:g}, not {raw}")
    return errors


def join_config(environ: Mapping[str, str] | None = None) -> JoinConfig:
    """The join settings; a bad value falls back to its default (checks.py reports it)."""
    env = os.environ if environ is None else environ
    for problem in join_config_errors(env):
        logger.warning("%s; using the default", problem)

    def number(name, cast, default, bounds):
        try:
            value = cast((env.get(name) or "").strip())
        except ValueError:
            return default
        return value if bounds[0] <= value <= bounds[1] else default

    pace = PACES.get((env.get(PACE_ENV) or "").strip().lower(), SLOW)
    return JoinConfig(pace=pace,
                      attempts=number(ATTEMPTS_ENV, int, DEFAULT_ATTEMPTS, ATTEMPTS_RANGE),
                      retry_pause=number(RETRY_PAUSE_ENV, float, DEFAULT_RETRY_PAUSE,
                                         RETRY_PAUSE_RANGE))


class GuestJoin:
    """One slow, quiet join attempt on a freshly opened meeting page.

    page:  `snapshot() -> PageView` and `screen_point(element, rng) -> (x, y) | None`
           (quiet_page.QuietPage);
    human: `move_to(x, y)`, `click()`, `press(key)`, `type_text(text, gap)`, `idle(seconds)`
           (human_input.HumanInput).
    """

    # Heartbeat at least this often during long waits.
    TICK_SECONDS = 5.0

    def __init__(self, page, human, display_name: str, pace: JoinPace = SLOW,
                 rng: random.Random | None = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 tick: Callable[[], None] | None = None) -> None:
        self.page = page
        self.human = human
        self.display_name = display_name
        self.pace = pace
        self.rng = rng or random.Random()
        self._sleep = sleep
        self._clock = clock
        self._tick = tick
        self.started_at = clock()
        self.asked_after: float | None = None   # seconds from page open to "Ask to join"

    # ---- small helpers ----------------------------------------------------------------
    def _call_tick(self) -> None:
        if self._tick is not None:
            try:
                self._tick()
            except Exception:
                logger.exception("tick callback failed during the join")

    def _pause(self, bounds: Range) -> None:
        self._sleep(self.rng.uniform(*bounds))
        self._call_tick()

    def _idle(self, seconds: float) -> None:
        """Wait like a person (hand resting / drifting), heart-beating every few seconds."""
        left = seconds
        while left > 0:
            chunk = min(left, self.TICK_SECONDS)
            self.human.idle(chunk)
            left -= chunk
            self._call_tick()

    def _read(self) -> qp.PageView | None:
        try:
            return self.page.snapshot()
        except Exception as exc:              # mid-navigation, renderer busy: read again
            logger.debug("Quiet page read failed: %s", type(exc).__name__)
            return None

    def _wait_for(self, done: Callable[[qp.PageView], bool], timeout: float,
                  ) -> qp.PageView | None:
        """Read the page every few seconds until done(view); the last view or None."""
        deadline = self._clock() + timeout
        while True:
            view = self._read()
            if view is not None and done(view):
                return view
            if self._clock() >= deadline:
                return None
            self._idle(self.rng.uniform(*self.pace.poll))

    def _click(self, element, what: str) -> bool:
        try:
            point = self.page.screen_point(element, self.rng)
        except Exception as exc:
            logger.info("Could not place the pointer on %s: %s", what, type(exc).__name__)
            return False
        if point is None:
            logger.info("%s is not clickable right now (covered or gone)", what)
            return False
        self.human.move_to(*point)
        self.human.click()
        logger.info("Clicked %s (human input)", what)
        return True

    # ---- the attempt ------------------------------------------------------------------
    def run(self) -> str:
        """Run one attempt on the page that is already open; returns an outcome above."""
        terminal = {qp.DENIED, qp.UNANSWERED, qp.BLOCKED, qp.LEFT, qp.WAITING,
                    qp.IN_MEETING, qp.STILL_THERE}
        ready = {qp.CHOOSER, qp.NAME_BOX, qp.JOIN_READY} | terminal
        view = self._wait_for(lambda v: v.state in ready, self.pace.page_ready_timeout)
        early = self._early_outcome(view)
        if early:
            return early
        logger.info("Pre-join page ready (%s) after %.0f s", view.state,
                    self._clock() - self.started_at)

        # A person reads the page before doing anything.
        self._idle(self.rng.uniform(*self.pace.settle))
        view = self._wait_for(lambda v: v.state in ready, self.pace.page_ready_timeout)
        early = self._early_outcome(view)
        if early:
            return early

        if view.state == qp.CHOOSER:
            view = self._continue_as_guest(view, terminal | {qp.NAME_BOX, qp.JOIN_READY})
            if view is None:
                return NO_NAME_BOX
            early = self._early_outcome(view)
            if early:
                return early

        typed = False
        if view.state == qp.NAME_BOX:
            if not self._click(view.name_box, "the name box"):
                return NO_NAME_BOX
            self._pause(self.pace.before_typing)
            self.human.type_text(self.display_name, gap=self.pace.key_gap)
            typed = True
            logger.info("Typed display name (human input): %s", self.display_name)
            self._pause(self.pace.after_name)
            view = self._read() or view

        if view.camera_off_button is not None:
            if self._click(view.camera_off_button, "'Turn off camera'"):
                self._pause(self.pace.after_camera)

        view = self._wait_for(lambda v: v.state in terminal or v.join_enabled,
                              self.pace.join_button_timeout)
        if view is None and not typed:
            return NO_JOIN_BUTTON
        if view is not None:
            early = self._early_outcome(view)
            if early:
                return early
        return self._ask_and_watch(view, typed)

    def _continue_as_guest(self, view: qp.PageView, after: set[str]) -> qp.PageView | None:
        """Click "Continue as guest" (a second time if the first click was lost) and wait
        for the next screen; None when the name box never comes."""
        for label in ("'Continue as guest'", "'Continue as guest' again"):
            self._click(view.guest_button, label)
            self._pause(self.pace.after_guest)
            nxt = self._wait_for(lambda v: v.state in after, self.pace.name_box_timeout / 2)
            if nxt is not None:
                return nxt
            view = self._read()
            if view is None or view.state != qp.CHOOSER:
                return None
        return None

    def _early_outcome(self, view: qp.PageView | None) -> str | None:
        """The outcome when the page is already decided before the bot asked."""
        if view is None:
            return PAGE_NOT_READY
        if view.state == qp.DENIED:
            return DENIED
        if view.state == qp.UNANSWERED:
            return UNANSWERED
        if view.state in (qp.BLOCKED, qp.LEFT):
            logger.warning("Google refused the guest before it asked to join (%s)",
                           view.state)
            return REFUSED_ON_LOAD
        if view.state == qp.STILL_THERE:
            return PAGE_NOT_READY
        if view.state == qp.WAITING:
            return ASKED
        if view.state == qp.IN_MEETING:
            return IN_MEETING
        return None

    def _join_point(self, view: qp.PageView | None) -> tuple[int, int] | None:
        if view is None or not view.join_enabled:
            return None
        try:
            return self.page.screen_point(view.join_button, self.rng)
        except Exception as exc:
            logger.info("Could not place the pointer on the join button: %s",
                        type(exc).__name__)
            return None

    def _enter_in_name_box(self) -> bool:
        """Ask to join with Enter in the name box (Meet submits the name form on Enter)."""
        view = self._read()
        if view is None or view.name_box is None:
            return False
        if not self._click(view.name_box, "the name box (to press Enter)"):
            return False
        self._pause(self.pace.hover_join)
        self.human.press("Return")
        logger.info("Pressed Enter in the name box to ask to join")
        return True

    def _ask_and_watch(self, view: qp.PageView | None, typed: bool = False) -> str:
        """Rest on "Ask to join", click it, then watch for the answer.

        When the button never becomes clickable (covered by a toast, or never enabled) but
        the name was typed, Enter in the name box asks to join instead.
        """
        point = self._join_point(view)
        if point is not None:
            self.human.move_to(*point)
            self._pause(self.pace.hover_join)
            self.human.click()
            how = "Clicked the join button"
        elif typed and self._enter_in_name_box():
            how = "Pressed Enter in the name box"
        else:
            logger.info("No clickable join button")
            return NO_JOIN_BUTTON
        self.asked_after = self._clock() - self.started_at
        logger.info("%s (human input) %.0f s after the page opened", how, self.asked_after)

        asked_at = self._clock()
        clicked_again = False
        while self._clock() - asked_at < self.pace.refusal_watch:
            self._idle(self.rng.uniform(*self.pace.poll))
            view = self._read()
            if view is None:
                continue
            if view.state == qp.DENIED:
                logger.warning("The request to join was turned down in the meeting")
                return DENIED
            if view.state == qp.UNANSWERED:
                return UNANSWERED
            if view.state in (qp.BLOCKED, qp.LEFT):
                logger.warning("Google refused the guest %.0f s after it asked to join",
                               self._clock() - asked_at)
                return REFUSED_AFTER_ASK
            if view.state == qp.WAITING:
                logger.info("In the waiting room: asked to join")
                return ASKED
            if view.state == qp.IN_MEETING:
                return IN_MEETING
            if (not clicked_again and view.join_enabled
                    and self._clock() - asked_at >= self.pace.click_again_after):
                clicked_again = True      # the first click did not register
                self._click(view.join_button, "the join button again")
        logger.info("No answer %.0f s after asking; the admission wait keeps watching",
                    self.pace.refusal_watch)
        return ASKED
