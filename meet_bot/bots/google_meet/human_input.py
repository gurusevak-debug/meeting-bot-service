"""
Human-like mouse and keyboard input for the bot's Chrome window.

Why this exists
---------------
Google Meet refuses anonymous guests that it believes are automated ("You can't join
this video call"). Selenium's clicks and typing are synthetic browser events, and
JavaScript clicks are even easier to spot. A real person moves a mouse along a curved,
uneven path, clicks with a short press, and types with irregular gaps.

This module sends input the way a real input device does: through the X server's
XTEST extension on the bot's own virtual display (Xvfb). Chrome receives ordinary
operating-system events, the same as from a physical mouse and keyboard.

Everything here is our own implementation:
  * mouse paths are cubic Bezier curves with random control points, an ease-in-out
    speed profile, small hand tremor, and an occasional overshoot and correction;
  * typing uses per-key random delays with occasional longer pauses.

Requires the `python-xlib` package and an X display (DISPLAY must point at the Xvfb
screen the bot's Chrome runs on). Nothing here touches a real desktop: the adapter
always pins DISPLAY to the bot's private Xvfb before Chrome starts.
"""
from __future__ import annotations

import logging
import math
import os
import random
import time

logger = logging.getLogger(__name__)

# Characters whose X keysym name differs from the character itself.
_KEYSYM_NAMES = {
    " ": "space", "-": "minus", "_": "underscore", ".": "period", ",": "comma",
    "'": "apostrophe", '"': "quotedbl", "!": "exclam", "?": "question", "@": "at",
    "#": "numbersign", "&": "ampersand", "(": "parenleft", ")": "parenright",
    ":": "colon", ";": "semicolon", "/": "slash", "+": "plus", "=": "equal",
    "\n": "Return",
}


def bezier_path(start, end, rng: random.Random | None = None):
    """Return a list of (x, y) integer points from `start` to `end` along a random,
    gently curved path, spaced so that following them looks like a hand movement.

    Pure function (no X needed), so it can be unit-tested."""
    rng = rng or random
    (x0, y0), (x3, y3) = start, end
    dx, dy = x3 - x0, y3 - y0
    dist = math.hypot(dx, dy)
    if dist < 2:
        return [(int(round(x3)), int(round(y3)))]

    # Control points sit roughly a third and two thirds of the way along, pushed
    # sideways by a random amount that grows with distance (a curved, not straight, arc).
    nx, ny = -dy / dist, dx / dist                       # unit normal to the line
    bend = dist * rng.uniform(0.05, 0.25) * rng.choice((-1, 1))
    c1 = (x0 + dx * rng.uniform(0.2, 0.4) + nx * bend * rng.uniform(0.6, 1.2),
          y0 + dy * rng.uniform(0.2, 0.4) + ny * bend * rng.uniform(0.6, 1.2))
    c2 = (x0 + dx * rng.uniform(0.6, 0.8) + nx * bend * rng.uniform(0.3, 0.9),
          y0 + dy * rng.uniform(0.6, 0.8) + ny * bend * rng.uniform(0.3, 0.9))

    steps = max(12, min(90, int(dist / rng.uniform(6, 11))))
    points = []
    for i in range(1, steps + 1):
        t = i / steps
        t = t * t * (3 - 2 * t)                          # ease in and out (smoothstep)
        u = 1 - t
        x = u ** 3 * x0 + 3 * u * u * t * c1[0] + 3 * u * t * t * c2[0] + t ** 3 * x3
        y = u ** 3 * y0 + 3 * u * u * t * c1[1] + 3 * u * t * t * c2[1] + t ** 3 * y3
        if i < steps:                                    # tremor, but land exactly
            x += rng.gauss(0, 0.6)
            y += rng.gauss(0, 0.6)
        point = (int(round(x)), int(round(y)))
        if not points or points[-1] != point:
            points.append(point)
    return points


class HumanInput:
    """Sends human-like XTEST mouse and keyboard events to one X display."""

    def __init__(self, display_name: str | None = None, rng: random.Random | None = None):
        from Xlib import X, XK, display as xdisplay   # imported lazily: optional dependency
        from Xlib.ext import xtest

        self._X, self._XK, self._xtest = X, XK, xtest
        self.rng = rng or random.Random()
        self.display = xdisplay.Display(display_name or os.environ.get("DISPLAY"))
        if not self.display.has_extension("XTEST"):
            raise RuntimeError("X display has no XTEST extension")
        self.root = self.display.screen().root

    def close(self) -> None:
        try:
            self.display.close()
        except Exception:
            pass

    # ---- small helpers -----------------------------------------------------
    def _pause(self, low: float, high: float) -> None:
        time.sleep(self.rng.uniform(low, high))

    def position(self):
        p = self.root.query_pointer()
        return p.root_x, p.root_y

    def _motion(self, x: int, y: int) -> None:
        self._xtest.fake_input(self.display, self._X.MotionNotify, x=x, y=y)
        self.display.sync()

    # ---- mouse ---------------------------------------------------------------
    def move_to(self, x: int, y: int) -> None:
        """Move the pointer to (x, y) along a human-looking path."""
        start = self.position()
        dist = math.hypot(x - start[0], y - start[1])
        # Sometimes overshoot a little past the target and come back, like a person.
        if dist > 150 and self.rng.random() < 0.3:
            over = self.rng.uniform(4, 12)
            ox = int(x + (x - start[0]) / dist * over + self.rng.uniform(-3, 3))
            oy = int(y + (y - start[1]) / dist * over + self.rng.uniform(-3, 3))
            self._follow(bezier_path(start, (ox, oy), self.rng), dist)
            self._pause(0.05, 0.15)
            start = (ox, oy)
        self._follow(bezier_path(start, (x, y), self.rng), dist)

    def _follow(self, points, dist: float) -> None:
        # Total movement time follows Fitts' law in spirit: longer moves take longer,
        # but not proportionally (about 0.25 s to 0.9 s).
        total = min(0.9, 0.18 + 0.12 * math.log2(1 + dist / 20)) * self.rng.uniform(0.85, 1.2)
        per_step = total / max(1, len(points))
        for px, py in points:
            self._motion(px, py)
            time.sleep(max(0.002, per_step * self.rng.uniform(0.6, 1.4)))

    def click(self, button: int = 1) -> None:
        self._pause(0.06, 0.22)                           # settle before pressing
        self._xtest.fake_input(self.display, self._X.ButtonPress, button)
        self.display.sync()
        self._pause(0.05, 0.13)                           # a real press lasts a moment
        self._xtest.fake_input(self.display, self._X.ButtonRelease, button)
        self.display.sync()

    def move_and_click(self, x: int, y: int) -> None:
        self.move_to(x, y)
        self.click()

    # ---- keyboard ------------------------------------------------------------
    def _keycode(self, char_or_name: str):
        """Return (keycode, needs_shift) for a character or an X keysym name."""
        XK = self._XK
        name = _KEYSYM_NAMES.get(char_or_name, char_or_name)
        keysym = XK.string_to_keysym(name)
        if keysym == 0 and len(char_or_name) == 1:
            keysym = ord(char_or_name)                    # Latin-1 keysyms equal their code
        keycode = self.display.keysym_to_keycode(keysym)
        if not keycode:
            raise ValueError(f"No key for {char_or_name!r}")
        needs_shift = self.display.keycode_to_keysym(keycode, 0) != keysym
        return keycode, needs_shift

    def _key(self, keycode: int, down: bool) -> None:
        kind = self._X.KeyPress if down else self._X.KeyRelease
        self._xtest.fake_input(self.display, kind, keycode)
        self.display.sync()

    def press(self, key: str, modifiers=()) -> None:
        """Press one key (a character or keysym name such as 'Return', 'e'),
        holding any modifier keysym names (such as 'Control_L') around it."""
        mods = [self.display.keysym_to_keycode(self._XK.string_to_keysym(m)) for m in modifiers]
        keycode, needs_shift = self._keycode(key)
        if needs_shift:
            mods.append(self.display.keysym_to_keycode(self._XK.string_to_keysym("Shift_L")))
        for m in mods:
            self._key(m, True)
            self._pause(0.03, 0.08)
        self._key(keycode, True)
        self._pause(0.04, 0.11)
        self._key(keycode, False)
        for m in reversed(mods):
            self._pause(0.02, 0.06)
            self._key(m, False)

    def type_text(self, text: str) -> None:
        """Type `text` one key at a time with irregular, human-like gaps."""
        for i, char in enumerate(text):
            self.press(char)
            gap = self.rng.uniform(0.07, 0.2)
            if char == " " or self.rng.random() < 0.08:
                gap += self.rng.uniform(0.1, 0.35)        # small thinking pauses
            if i == 0:
                gap += self.rng.uniform(0.05, 0.2)
            time.sleep(gap)


# JavaScript that returns where an element is on the X screen: the element's box in
# the page, plus where the page's top-left corner is on the screen (Chrome's window
# position plus its toolbar height).
ELEMENT_SCREEN_BOX_JS = """
const el = arguments[0];
const r = el.getBoundingClientRect();
const dpr = window.devicePixelRatio || 1;
const chromeX = (window.outerWidth - window.innerWidth) / 2;
const chromeY = window.outerHeight - window.innerHeight - chromeX;
return {
  left: (window.screenX + chromeX + r.left) * dpr,
  top: (window.screenY + chromeY + r.top) * dpr,
  width: r.width * dpr,
  height: r.height * dpr,
  inView: r.width > 0 && r.height > 0 && r.top >= 0 && r.left >= 0 &&
          r.bottom <= window.innerHeight && r.right <= window.innerWidth,
};
"""


def pick_point_in_box(box: dict, rng: random.Random | None = None):
    """A random point near the middle of an element's box (people rarely click the
    exact centre, and never the very edge)."""
    rng = rng or random
    cx = box["left"] + box["width"] / 2
    cy = box["top"] + box["height"] / 2
    x = cx + rng.gauss(0, box["width"] / 8)
    y = cy + rng.gauss(0, box["height"] / 8)
    x = min(max(x, box["left"] + box["width"] * 0.2), box["left"] + box["width"] * 0.8)
    y = min(max(y, box["top"] + box["height"] * 0.25), box["top"] + box["height"] * 0.75)
    return int(round(x)), int(round(y))
