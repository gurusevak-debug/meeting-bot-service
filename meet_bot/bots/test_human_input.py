"""human_input.py's pure helpers (TASK-003): mouse timing like a real hand."""
from __future__ import annotations

import math
import random

from django.test import SimpleTestCase

from bots.google_meet import human_input as hi


class MotionTimingTests(SimpleTestCase):
    def test_a_move_takes_a_human_time(self):
        rng = random.Random(3)
        for dist in (5, 50, 300, 1200):
            with self.subTest(dist=dist):
                seconds = hi.movement_seconds(dist, rng)
                self.assertGreater(seconds, 0.15)
                self.assertLess(seconds, 1.1)

    def test_longer_moves_take_longer(self):
        rng = random.Random(0)
        short = sum(hi.movement_seconds(30, rng) for _ in range(200))
        rng = random.Random(0)
        long = sum(hi.movement_seconds(900, rng) for _ in range(200))
        self.assertGreater(long, short)

    def test_events_come_at_mouse_report_rate(self):
        rng = random.Random(5)
        for dist in (10, 400):
            steps, step = hi.motion_schedule(dist, rng)
            self.assertGreaterEqual(steps, 4)
            self.assertTrue(hi.MOUSE_EVENT_SECONDS[0] <= step <= hi.MOUSE_EVENT_SECONDS[1])
            self.assertLess(steps * step, 1.2)

    def test_a_path_with_fixed_steps_ends_on_the_target(self):
        points = hi.bezier_path((10, 10), (500, 300), random.Random(1), steps=40)
        self.assertEqual(points[-1], (500, 300))
        self.assertLessEqual(len(points), 40)
        self.assertGreater(len(points), 20)


class WanderTests(SimpleTestCase):
    def test_an_idle_hand_drifts_a_little_and_stays_on_the_page(self):
        rng = random.Random(9)
        for start in ((640, 400), (5, 5), (1279, 719)):
            for _ in range(100):
                x, y = hi.wander_target(start, (1280, 720), rng)
                self.assertTrue(40 <= x <= 1240, x)
                self.assertTrue(120 <= y <= 680, y)                # below Chrome's toolbar
        x, y = hi.wander_target((640, 400), (1280, 720), random.Random(2))
        self.assertLessEqual(math.hypot(x - 640, y - 400), 150.5)
