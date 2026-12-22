"""
Read Google Meet's page WITHOUT running any script inside it (TASK-003).

Why this exists
---------------
Google Meet decides whether a guest is a robot from what happens on the pre-join page before
"Ask to join" ("System info will be sent to confirm you're not a bot"). Selenium's element
commands (find, is_displayed, .text, execute_script) all run code INSIDE the page: one search
for the "Continue as guest" button cost 31 of them (measured on the dev server, 2026-12-22).
A person clicking through the live view causes none, and a person could join in the same
browser where the bot was refused.

This module reads the page the way DevTools' Elements panel does, through Chrome DevTools
Protocol DOM commands, which never execute JavaScript in the page:

* ``DOM.getDocument``        the element tree, attributes and text;
* ``DOM.getBoxModel``        where an element is drawn (fails for ``display: none``);
* ``DOM.getNodeForLocation`` which element is really under a point (hit test: an element
                             covered by a dialog is not "shown");
* ``Page.getLayoutMetrics`` / ``Browser.getWindowForTarget``  page -> X screen coordinates.

`parse_document()` and `classify()` are pure (no browser), so they are unit-tested with
small DOM trees in the shape ``DOM.getDocument`` returns.
"""
from __future__ import annotations

import logging
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Meet's texts (English UI: Chrome runs with --lang=en-US). The adapter re-exports these.
# ---------------------------------------------------------------------------
# Visible text on the button that joins the meeting.
JOIN_BUTTON_TEXTS = ("Join now", "Ask to join")
# The guest option Meet may show before the name box.
GUEST_BUTTON_TEXTS = ("Continue as guest", "Join as a guest", "Join as guest")
# Google's refusal screen for a guest it believes is automated.
BLOCKED_TEXTS = ("You can't join this video call", "You can’t join this video call")
# The refusal screen counts down "Returning to home screen" before it leaves the meeting.
SENT_HOME_TEXTS = ("Returning to home screen",)
# A PERSON said no (Meet varies "in"/"on" and "has"). Not Google's refusal: never ask again.
DENIED_TEXTS = ("denied your request to join", "You left the meeting")
# Nobody answered the request (Meet expires it after ~10 minutes): asking again is fine.
UNANSWERED_TEXTS = ("responded to your request to join",)
# After ~10 minutes on one screen Meet asks this, then sends the guest home.
STILL_THERE_TEXTS = ("Are you still there?",)
# Meet's waiting room (2026-12) already shows the in-call toolbar ("Leave call"), so only
# its text tells it apart from a real call (seen 2026-12-20).
WAITING_ROOM_TEXTS: tuple[str, ...] = (
    "Please wait until a meeting host brings you into the call",
    "Asking to be let in",
    "You'll join the call when someone lets you in",
    "You’ll join the call when someone lets you in",
    "Waiting for the host",
)
# Shown while the pre-join page loads; more than 20 s on the dev server.
LOADING_TEXTS = ("Getting ready",)
# aria-label words of controls that exist only inside a call (or its waiting room, which
# is why the waiting-room text is checked first).
IN_MEETING_LABELS = ("leave call", "leave meeting", "end call", "captions and translation",
                     "turn on captions", "turn off captions", "meeting details",
                     "meeting tools")
NAME_INPUT_WORDS = ("your name",)
CAMERA_OFF_LABELS = ("turn off camera",)
MEET_HOST = "meet.google.com"

# Page states, most decisive first.
LEFT = "left"                # no longer on meet.google.com (Google sent the guest home)
DENIED = "denied"            # someone in the call said no
UNANSWERED = "unanswered"    # the request expired: nobody let the bot in or said no
BLOCKED = "blocked"          # "You can't join this video call" / "Returning to home screen"
STILL_THERE = "still_there"  # "Are you still there?"
WAITING = "waiting"          # asked to join, waiting for the host
NAME_BOX = "name_box"        # the guest name box is shown
CHOOSER = "chooser"          # "Continue as guest" / "Sign in with Google"
JOIN_READY = "join_ready"    # "Ask to join" / "Join now" shown, no name box
IN_MEETING = "in_meeting"
LOADING = "loading"          # "Getting ready...", or not loaded yet
UNKNOWN = "unknown"

# Elements whose text is never page text (script source holds Meet's strings too).
_SKIP_TAGS = frozenset({"SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE", "IFRAME"})


def norm(text: str | None) -> str:
    """Lower-case, straight apostrophes, single spaces: how every text here is compared."""
    return " ".join((text or "").replace("’", "'").lower().split())


@dataclass(eq=False)
class Element:
    """One element of the page: enough to find buttons, inputs and phrases."""

    backend_id: int
    tag: str
    attrs: dict[str, str]
    parent: Element | None = None
    children: list[Element] = field(default_factory=list)
    text: str = ""          # normalised text of the element and everything inside it

    @property
    def label(self) -> str:
        return norm(self.attrs.get("aria-label"))

    def is_button(self) -> bool:
        return self.tag == "BUTTON" or self.attrs.get("role") == "button"

    def is_enabled(self) -> bool:
        return "disabled" not in self.attrs and self.attrs.get("aria-disabled") != "true"

    def contains(self, other: Element) -> bool:
        node: Element | None = other
        while node is not None:
            if node is self:
                return True
            node = node.parent
        return False


@dataclass
class Document:
    url: str
    elements: list[Element]
    by_backend_id: dict[int, Element]
    root_text: str = ""

    def containing(self, phrase: str) -> list[Element]:
        """The innermost elements whose text contains `phrase` (normalised)."""
        wanted = norm(phrase)
        if not wanted or wanted not in self.root_text:
            return []
        return [e for e in self.elements
                if wanted in e.text and not any(wanted in c.text for c in e.children)]


def parse_document(root: dict) -> Document:
    """Turn ``DOM.getDocument(depth=-1)``'s result (its "root") into a Document."""
    elements: list[Element] = []
    by_id: dict[int, Element] = {}

    def visit(node: dict, parent: Element | None) -> str:
        node_type = node.get("nodeType")
        if node_type == 3:                                   # text node
            return node.get("nodeValue") or ""
        if node_type not in (1, 9, 11):                      # element, document, fragment
            return ""
        element = None
        if node_type == 1:
            tag = (node.get("nodeName") or "").upper()
            raw = node.get("attributes") or []
            attrs = dict(zip(raw[0::2], raw[1::2]))
            element = Element(int(node.get("backendNodeId", 0)), tag, attrs, parent)
            elements.append(element)
            by_id[element.backend_id] = element
            if parent is not None:
                parent.children.append(element)
            if tag in _SKIP_TAGS:
                return ""
        holder = element if element is not None else parent
        text = "".join(visit(child, holder) for child in node.get("children") or [])
        if element is not None:
            element.text = norm(text)
        return text

    root_text = norm(visit(root, None))
    return Document(url=root.get("documentURL") or root.get("baseURL") or "",
                    elements=elements, by_backend_id=by_id, root_text=root_text)


@dataclass
class PageView:
    """What the page shows right now, and the elements the join flow may click."""

    state: str
    url: str = ""
    guest_button: Element | None = None
    name_box: Element | None = None
    join_button: Element | None = None
    camera_off_button: Element | None = None
    excerpt: str = ""

    @property
    def join_enabled(self) -> bool:
        return self.join_button is not None and self.join_button.is_enabled()

    def summary(self) -> dict:
        return {"state": self.state, "url": self.url[:120], "text": self.excerpt[:160],
                "text_len": len(self.excerpt)}


def _first(elements: Iterable[Element], shown: Callable[[Element], bool]) -> Element | None:
    for element in elements:
        if shown(element):
            return element
    return None


def _buttons_matching(doc: Document, texts: tuple[str, ...]) -> list[Element]:
    wanted = tuple(norm(t) for t in texts)
    return [e for e in doc.elements
            if e.is_button() and any(w in e.text or w in e.label for w in wanted)]


def _buttons_labelled(doc: Document, labels: tuple[str, ...]) -> list[Element]:
    return [e for e in doc.elements if e.is_button() and any(w in e.label for w in labels)]


def _name_inputs(doc: Document) -> list[Element]:
    return [e for e in doc.elements if e.tag == "INPUT"
            and any(w in norm(e.attrs.get("aria-label")) or w in norm(e.attrs.get("placeholder"))
                    for w in NAME_INPUT_WORDS)]


def classify(doc: Document, shown: Callable[[Element], bool],
             drawn: Callable[[Element], bool] | None = None) -> PageView:
    """Decide which Meet screen `doc` is.

    `shown(e)`: e is drawn AND is what a click at its centre would hit (not covered).
    `drawn(e)`: e has a box at all (enough for a phrase of text). Defaults to `shown`.
    """
    drawn = drawn or shown
    url = doc.url or ""
    view = PageView(state=UNKNOWN, url=url, excerpt=doc.root_text[:300])
    parsed = urlparse(url)
    if parsed.scheme in ("http", "https") and (parsed.hostname or "") != MEET_HOST:
        view.state = LEFT
        return view

    def phrase_drawn(phrases: tuple[str, ...]) -> bool:
        return any(drawn(e) for p in phrases for e in doc.containing(p))

    if phrase_drawn(DENIED_TEXTS):     # first: a denial can count down to home too
        view.state = DENIED
        return view
    if phrase_drawn(UNANSWERED_TEXTS):
        view.state = UNANSWERED
        return view
    if phrase_drawn(BLOCKED_TEXTS) or phrase_drawn(SENT_HOME_TEXTS):
        view.state = BLOCKED
        return view
    if phrase_drawn(STILL_THERE_TEXTS):
        view.state = STILL_THERE
        return view
    if phrase_drawn(WAITING_ROOM_TEXTS):
        view.state = WAITING
        return view

    view.name_box = _first(_name_inputs(doc), shown)
    view.guest_button = _first(_buttons_matching(doc, GUEST_BUTTON_TEXTS), shown)
    view.join_button = _first(_buttons_matching(doc, JOIN_BUTTON_TEXTS), shown)
    view.camera_off_button = _first(_buttons_labelled(doc, CAMERA_OFF_LABELS), shown)
    if view.name_box is not None:
        view.state = NAME_BOX
    elif view.guest_button is not None:
        view.state = CHOOSER
    elif view.join_button is not None:
        view.state = JOIN_READY
    elif _first(_buttons_labelled(doc, IN_MEETING_LABELS), drawn) is not None:
        view.state = IN_MEETING
    elif phrase_drawn(LOADING_TEXTS) or parsed.scheme not in ("http", "https") \
            or not doc.root_text:
        view.state = LOADING
    return view


@dataclass(frozen=True)
class Box:
    """An element's border box in CSS pixels of the page's viewport."""

    x: float
    y: float
    width: float
    height: float

    def point(self, rng: random.Random) -> tuple[float, float]:
        """A random point near the middle (people rarely hit the exact centre or an edge)."""
        x = rng.gauss(self.x + self.width / 2, self.width / 8)
        y = rng.gauss(self.y + self.height / 2, self.height / 8)
        x = min(max(x, self.x + self.width * 0.25), self.x + self.width * 0.75)
        y = min(max(y, self.y + self.height * 0.3), self.y + self.height * 0.7)
        return x, y


def box_from_quad(quad: list[float]) -> Box | None:
    """CDP quads are 8 numbers (4 corners, clockwise from top-left)."""
    if not quad or len(quad) < 8:
        return None
    xs, ys = quad[0::2], quad[1::2]
    box = Box(min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))
    return box if box.width > 0 and box.height > 0 else None


class QuietPage:
    """Reads one Chrome tab through DevTools DOM commands (see the module docstring)."""

    def __init__(self, driver) -> None:
        self.driver = driver
        self.last_document: Document | None = None
        self._boxes: dict[int, Box | None] = {}

    def _cdp(self, command: str, params: dict | None = None) -> dict:
        return self.driver.execute_cdp_cmd(command, params or {})

    # ---- reading --------------------------------------------------------------------
    def snapshot(self) -> PageView:
        """Read the page once and classify it. Raises if Chrome cannot be reached."""
        root = self._cdp("DOM.getDocument", {"depth": -1, "pierce": False})["root"]
        doc = parse_document(root)
        self.last_document = doc
        self._boxes = {}
        return classify(doc, shown=self._shown, drawn=self._drawn)

    def box(self, element: Element) -> Box | None:
        if element.backend_id not in self._boxes:
            try:
                model = self._cdp("DOM.getBoxModel", {"backendNodeId": element.backend_id})
                self._boxes[element.backend_id] = box_from_quad(model["model"]["border"])
            except Exception:                 # display:none, detached, ... -> not drawn
                self._boxes[element.backend_id] = None
        return self._boxes[element.backend_id]

    def _drawn(self, element: Element) -> bool:
        return self.box(element) is not None

    def _shown(self, element: Element) -> bool:
        box = self.box(element)
        if box is None:
            return False
        return self.hits(element, box.x + box.width / 2, box.y + box.height / 2)

    def hits(self, element: Element, x: float, y: float) -> bool:
        """True when a click at page point (x, y) would land on `element` (or inside it).

        The hit test skips elements with ``pointer-events: none``, as a real click does.
        After "Continue as guest" Meet lays a transparent page-wide layer
        (``div.jwoaCc``) over everything; clicks go through it. Hit-testing it as well
        (``ignorePointerEventsNone: true``) made the name box, the camera button and
        "Ask to join" all look covered, and every join stopped at the name box (dev
        server, 2026-12-22).
        """
        try:
            hit = self._cdp("DOM.getNodeForLocation",
                            {"x": int(x), "y": int(y), "ignorePointerEventsNone": False})
        except Exception:
            return False
        doc = self.last_document
        target = doc.by_backend_id.get(int(hit.get("backendNodeId") or 0)) if doc else None
        return target is not None and element.contains(target)

    # ---- page -> X screen -----------------------------------------------------------
    def screen_offset(self) -> tuple[float, float, float]:
        """(x, y, scale): add to a page point, times scale, to get the X screen point.

        No window manager runs on the bot's Xvfb, so the window has no border: the page
        starts at the window's left edge, below Chrome's toolbar.
        """
        bounds = self._cdp("Browser.getWindowForTarget", {})["bounds"]
        metrics = self._cdp("Page.getLayoutMetrics", {})
        viewport = metrics.get("cssLayoutViewport") or metrics.get("layoutViewport") or {}
        css = metrics.get("cssContentSize") or {}
        device = metrics.get("contentSize") or {}
        scale = (device.get("width") / css["width"]) if css.get("width") and device.get("width") else 1.0
        toolbar = max(0.0, float(bounds.get("height", 0)) - float(viewport.get("clientHeight", 0)) * scale)
        return float(bounds.get("left", 0)), float(bounds.get("top", 0)) + toolbar, scale

    def screen_point(self, element: Element, rng: random.Random) -> tuple[int, int] | None:
        """A human-looking click point on `element`, in X screen pixels, or None.

        The point is hit-tested first, so a click never lands on whatever covers the element.
        """
        box = self.box(element)
        if box is None:
            return None
        candidates = [box.point(rng) for _ in range(3)]
        candidates.append((box.x + box.width / 2, box.y + box.height / 2))
        for x, y in candidates:
            if self.hits(element, x, y):
                left, top, scale = self.screen_offset()
                return int(round(left + x * scale)), int(round(top + y * scale))
        return None
