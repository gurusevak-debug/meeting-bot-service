"""The slow, quiet guest join (TASK-003), on a scripted fake Meet page and a fake clock.

FakeMeet plays Meet's screens: it changes screen at set times (the page loading) and when
the bot clicks something (guest, join). FakeHand is the X11 mouse/keyboard: every
move, click, keystroke and idle wait advances the fake clock, so a one-minute join runs in
milliseconds and its timing can be checked exactly.
"""
from __future__ import annotations

import random
from unittest import mock

from django.test import SimpleTestCase

from bots.google_meet import quiet_page as qp
from bots.google_meet import slow_join as sj

NAME = "Guru Bot"


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


POINTS = {"guest": (100, 100), "name": (200, 100), "join": (300, 100), "camera": (400, 100)}


def element(name: str, disabled: bool = False) -> qp.Element:
    attrs = {"name": name}
    if disabled:
        attrs["disabled"] = ""
    return qp.Element(backend_id=list(POINTS).index(name) + 1, tag="BUTTON", attrs=attrs)


class FakeMeet:
    """`timeline`: [(at_seconds, state)] changes made by Meet itself.
    `on_click`: {element name: state or (delay, state)}; a None state = the click is lost.
    """

    def __init__(self, clock: Clock, start: str = qp.LOADING, timeline=(), on_click=None,
                 lost_clicks=None, unclickable=(), join_never_enabled=False):
        self.clock = clock
        self.state = start
        self.timeline = sorted(timeline)
        self.on_click = dict(on_click or {})
        self.lost_clicks = dict(lost_clicks or {})     # name -> how many clicks are lost
        self.unclickable = set(unclickable)
        self.join_never_enabled = join_never_enabled
        self.typed = ""
        self.enters = 0
        self.clicks: list[str] = []
        self.reads = 0
        self.read_errors = 0                            # the next N reads raise

    def _advance(self) -> None:
        while self.timeline and self.timeline[0][0] <= self.clock.now:
            self.state = self.timeline.pop(0)[1]

    def snapshot(self) -> qp.PageView:
        self.reads += 1
        if self.read_errors:
            self.read_errors -= 1
            raise RuntimeError("renderer busy")
        self._advance()
        view = qp.PageView(state=self.state, url="https://meet.google.com/abc-defg-hij")
        if self.state == qp.CHOOSER:
            view.guest_button = element("guest")
        if self.state == qp.NAME_BOX:
            view.name_box = element("name")
            view.join_button = element("join",
                                       disabled=not self.typed or self.join_never_enabled)
            view.camera_off_button = element("camera")
        if self.state == qp.JOIN_READY:
            view.join_button = element("join")
            view.camera_off_button = element("camera")
        return view

    def screen_point(self, el: qp.Element, rng) -> tuple[int, int] | None:
        name = el.attrs["name"]
        return None if name in self.unclickable else POINTS[name]

    def enter(self) -> None:
        """Enter in the name box with a name in it asks to join, like the button."""
        self.enters += 1
        if self.state == qp.NAME_BOX and self.typed:
            self.click("join")

    def click(self, name: str) -> None:
        self.clicks.append(name)
        if self.lost_clicks.get(name, 0) > 0:
            self.lost_clicks[name] -= 1
            return
        change = self.on_click.get(name)
        if change is None:
            return
        delay, state = change if isinstance(change, tuple) else (0.0, change)
        self.timeline.append((self.clock.now + delay, state))
        self.timeline.sort()
        self._advance()


class FakeHand:
    def __init__(self, clock: Clock, meet: FakeMeet) -> None:
        self.clock, self.meet = clock, meet
        self.target: str | None = None
        self.log: list[tuple] = []
        self.idle_seconds = 0.0
        self.gaps: list[tuple] = []

    def move_to(self, x, y) -> None:
        self.clock.sleep(0.5)
        self.target = next(name for name, point in POINTS.items() if point == (x, y))
        self.log.append(("move", self.target, self.clock.now))

    def click(self) -> None:
        self.clock.sleep(0.2)
        self.log.append(("click", self.target, self.clock.now))
        self.meet.click(self.target)

    def type_text(self, text, gap=(0.07, 0.2)) -> None:
        self.gaps.append(gap)
        self.clock.sleep(len(text) * gap[1])
        self.meet.typed += text
        self.log.append(("type", text, self.clock.now))

    def press(self, key) -> None:
        self.clock.sleep(0.1)
        self.log.append(("press", key, self.clock.now))
        if key == "Return":
            self.meet.enter()

    def idle(self, seconds) -> None:
        self.idle_seconds += seconds
        self.clock.sleep(seconds)

    def clicked(self) -> list[str]:
        return [target for kind, target, _ in self.log if kind == "click"]


def happy_meet(clock: Clock, **kwargs) -> FakeMeet:
    """Loads for 20 s, then the guest chooser; the name box; asking -> the waiting room."""
    defaults = dict(start=qp.LOADING, timeline=[(20.0, qp.CHOOSER)],
                    on_click={"guest": (1.5, qp.NAME_BOX), "join": (2.0, qp.WAITING)})
    defaults.update(kwargs)
    return FakeMeet(clock, **defaults)


def run_join(meet: FakeMeet, clock: Clock, pace=sj.SLOW, seed: int = 7, tick=None):
    hand = FakeHand(clock, meet)
    flow = sj.GuestJoin(meet, hand, NAME, pace, rng=random.Random(seed), sleep=clock.sleep,
                        clock=clock, tick=tick)
    return flow.run(), flow, hand


class SlowJoinFlowTests(SimpleTestCase):
    def test_a_slow_join_asks_like_a_person(self):
        clock = Clock()
        meet = happy_meet(clock)
        outcome, flow, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(hand.clicked(), ["guest", "name", "camera", "join"])
        self.assertEqual(meet.typed, NAME)
        self.assertEqual(hand.gaps, [sj.SLOW.key_gap])
        # Nothing is touched while the page loads, and the page is looked at for 5-10 s
        # once it is ready (not 15-35 s: far too long when watched live).
        first_move = next(t for kind, _, t in hand.log if kind == "move")
        self.assertGreaterEqual(first_move, 20.0 + sj.SLOW.settle[0])
        self.assertLess(first_move, 20.0 + sj.SLOW.settle[1] + 5.0)
        # From page open (20 s of loading here) to "Ask to join": unhurried, not slow.
        self.assertGreaterEqual(flow.asked_after, 32.0)
        self.assertLess(flow.asked_after, 70.0)

    def test_the_order_is_guest_name_camera_join(self):
        clock = Clock()
        _, _, hand = run_join(happy_meet(clock), clock)
        kinds = [(kind, target) for kind, target, _ in hand.log if kind in ("click", "type")]
        self.assertEqual(kinds, [("click", "guest"), ("click", "name"), ("type", NAME),
                                 ("click", "camera"), ("click", "join")])

    def test_the_pointer_rests_on_join_before_clicking(self):
        clock = Clock()
        _, _, hand = run_join(happy_meet(clock), clock)
        move = next(t for kind, target, t in hand.log if kind == "move" and target == "join")
        click = next(t for kind, target, t in hand.log if kind == "click" and target == "join")
        self.assertGreaterEqual(click - move, sj.SLOW.hover_join[0])

    def test_fast_pace_asks_sooner_than_slow(self):
        timings = {}
        for pace in (sj.SLOW, sj.FAST):
            clock = Clock()
            outcome, flow, _ = run_join(happy_meet(clock), clock, pace=pace)
            self.assertEqual(outcome, sj.ASKED)
            timings[pace.name] = flow.asked_after
        self.assertLess(timings["fast"], timings["slow"])

    def test_the_page_is_read_every_few_seconds_not_every_second(self):
        clock = Clock()
        meet = happy_meet(clock)
        run_join(meet, clock)
        self.assertLess(meet.reads, clock.now / sj.SLOW.poll[0] + 5)

    def test_heartbeats_keep_coming_during_the_long_waits(self):
        clock, ticks = Clock(), []
        run_join(happy_meet(clock), clock, tick=lambda: ticks.append(clock.now))
        gaps = [b - a for a, b in zip([0.0] + ticks, ticks + [clock.now])]
        self.assertLessEqual(max(gaps), 15.0)

    def test_a_failing_tick_does_not_stop_the_join(self):
        clock = Clock()
        with self.assertLogs("bots.google_meet.slow_join", "ERROR"):
            outcome, _, _ = run_join(happy_meet(clock), clock,
                                     tick=mock.Mock(side_effect=RuntimeError("db down")))
        self.assertEqual(outcome, sj.ASKED)

    def test_page_reads_that_fail_are_retried(self):
        clock = Clock()
        meet = happy_meet(clock)
        meet.read_errors = 3
        self.assertEqual(run_join(meet, clock)[0], sj.ASKED)


class RefusalTests(SimpleTestCase):
    def test_refused_when_the_page_loads(self):
        clock = Clock()
        meet = FakeMeet(clock, timeline=[(5.0, qp.BLOCKED)])
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.REFUSED_ON_LOAD)
        self.assertEqual(hand.clicked(), [])

    def test_sent_off_meet_when_the_page_loads(self):
        clock = Clock()
        meet = FakeMeet(clock, timeline=[(5.0, qp.LEFT)])
        self.assertEqual(run_join(meet, clock)[0], sj.REFUSED_ON_LOAD)

    def test_refused_while_the_bot_looks_at_the_page(self):
        clock = Clock()
        meet = FakeMeet(clock, timeline=[(20.0, qp.CHOOSER), (24.0, qp.BLOCKED)])
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.REFUSED_ON_LOAD)
        self.assertEqual(hand.clicked(), [])

    def test_a_late_refusal_after_asking_is_caught(self):
        """Bot 23 (2026-12-22) was refused 30 s after asking; the old code missed it."""
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (25.0, qp.BLOCKED)})
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.REFUSED_AFTER_ASK)
        # The join button was still there 8 s on, so it was clicked once more.
        self.assertEqual(hand.clicked().count("join"), 2)

    def test_sent_home_after_asking(self):
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (4.0, qp.LEFT)})
        self.assertEqual(run_join(meet, clock)[0], sj.REFUSED_AFTER_ASK)

    def test_a_person_saying_no_is_not_a_refusal(self):
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (4.0, qp.DENIED)})
        self.assertEqual(run_join(meet, clock)[0], sj.DENIED)

    def test_a_request_that_expired_unanswered(self):
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (4.0, qp.UNANSWERED)})
        outcome = run_join(meet, clock)[0]
        self.assertEqual(outcome, sj.UNANSWERED)
        self.assertNotIn(outcome, sj.SUCCESS_OUTCOMES)

    def test_let_straight_in(self):
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (2.0, qp.IN_MEETING)})
        self.assertEqual(run_join(meet, clock)[0], sj.IN_MEETING)

    def test_no_answer_within_the_watch_still_counts_as_asked(self):
        clock = Clock()
        meet = happy_meet(clock, on_click={"guest": (1.5, qp.NAME_BOX),
                                           "join": (0.5, qp.UNKNOWN)})
        outcome, flow, _ = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertGreaterEqual(clock.now - flow.asked_after, sj.SLOW.refusal_watch)


class LostStepTests(SimpleTestCase):
    def test_the_page_never_gets_ready(self):
        clock = Clock()
        meet = FakeMeet(clock)                          # "Getting ready..." forever
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.PAGE_NOT_READY)
        self.assertEqual(hand.clicked(), [])
        self.assertGreaterEqual(clock.now, sj.SLOW.page_ready_timeout)
        self.assertLess(clock.now, sj.SLOW.page_ready_timeout + 10)

    def test_a_guest_button_that_shows_up_late_is_still_clicked(self):
        """Bot 24 (2026-12-22) gave up on the guest button after 5 s and sat on it."""
        clock = Clock()
        meet = happy_meet(clock, timeline=[(70.0, qp.CHOOSER)])
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(hand.clicked()[0], "guest")

    def test_a_lost_guest_click_is_repeated_once(self):
        clock = Clock()
        meet = happy_meet(clock, lost_clicks={"guest": 1})
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(hand.clicked().count("guest"), 2)

    def test_a_guest_button_that_never_works(self):
        clock = Clock()
        meet = happy_meet(clock, lost_clicks={"guest": 99})
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.NO_NAME_BOX)
        self.assertEqual(hand.clicked(), ["guest", "guest"])

    def test_a_lost_join_click_is_repeated_once(self):
        clock = Clock()
        meet = happy_meet(clock, lost_clicks={"join": 1})
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(hand.clicked().count("join"), 2)

    def test_an_unclickable_join_button_asks_with_enter(self):
        clock = Clock()
        meet = happy_meet(clock, unclickable={"join"})
        outcome, flow, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertNotIn("join", hand.clicked())
        self.assertEqual(hand.clicked()[-1], "name")          # back into the name box
        self.assertEqual([k for kind, k, _ in hand.log if kind == "press"], ["Return"])
        self.assertIsNotNone(flow.asked_after)

    def test_a_join_button_that_never_enables_asks_with_enter(self):
        clock = Clock()
        meet = happy_meet(clock, join_never_enabled=True)
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(meet.enters, 1)
        self.assertNotIn("join", hand.clicked())

    def test_no_enter_without_a_typed_name(self):
        """No name box (so nothing typed) and an unclickable join button: give up."""
        clock = Clock()
        meet = happy_meet(clock, timeline=[(10.0, qp.JOIN_READY)], unclickable={"join"})
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.NO_JOIN_BUTTON)
        self.assertFalse([k for kind, k, _ in hand.log if kind == "press"])

    def test_an_unclickable_name_box(self):
        clock = Clock()
        meet = happy_meet(clock, unclickable={"name"})
        self.assertEqual(run_join(meet, clock)[0], sj.NO_NAME_BOX)

    def test_no_name_box_goes_straight_to_join(self):
        clock = Clock()
        meet = happy_meet(clock, timeline=[(10.0, qp.JOIN_READY)])
        outcome, _, hand = run_join(meet, clock)
        self.assertEqual(outcome, sj.ASKED)
        self.assertEqual(hand.clicked(), ["camera", "join"])

    def test_still_there_before_asking(self):
        clock = Clock()
        meet = FakeMeet(clock, timeline=[(10.0, qp.STILL_THERE)])
        self.assertEqual(run_join(meet, clock)[0], sj.PAGE_NOT_READY)


class JoinConfigTests(SimpleTestCase):
    def test_defaults(self):
        config = sj.join_config({})
        self.assertEqual((config.pace, config.attempts, config.retry_pause),
                         (sj.SLOW, 3, 45.0))
        self.assertEqual(sj.join_config_errors({}), [])

    def test_values_are_read(self):
        config = sj.join_config({sj.PACE_ENV: " Fast ", sj.ATTEMPTS_ENV: "5",
                                 sj.RETRY_PAUSE_ENV: "10.5"})
        self.assertEqual((config.pace, config.attempts, config.retry_pause),
                         (sj.FAST, 5, 10.5))

    def test_bad_values_are_reported_and_fall_back(self):
        env = {sj.PACE_ENV: "turbo", sj.ATTEMPTS_ENV: "0", sj.RETRY_PAUSE_ENV: "soon"}
        errors = sj.join_config_errors(env)
        self.assertEqual(len(errors), 3)
        self.assertTrue(any(sj.PACE_ENV in e for e in errors))
        with self.assertLogs("bots.google_meet.slow_join", "WARNING"):
            config = sj.join_config(env)
        self.assertEqual((config.pace, config.attempts, config.retry_pause),
                         (sj.SLOW, 3, 45.0))

    def test_slow_is_slower_than_fast_everywhere_it_matters(self):
        for name in ("settle", "after_guest", "before_typing", "key_gap", "after_name",
                     "hover_join"):
            with self.subTest(name=name):
                self.assertGreater(getattr(sj.SLOW, name)[0], getattr(sj.FAST, name)[0])
