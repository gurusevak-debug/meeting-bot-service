"""The quiet page reader (TASK-003): Meet's screens read through DevTools DOM commands only.

The fake driver below answers the five DevTools commands QuietPage uses and has NO
execute_script / find_element, so any test here that ran a script in the page (the thing
the slow join must never do before it is admitted) fails with AttributeError.
"""
from __future__ import annotations

import itertools
import random

from django.test import SimpleTestCase

from bots.google_meet import quiet_page as qp

MEET_URL = "https://meet.google.com/abc-defg-hij"
_ids = itertools.count(1)


# ---- a tiny DOM builder: nodes shaped like DOM.getDocument(depth=-1)'s result ---------
def text(value: str) -> dict:
    return {"nodeType": 3, "nodeName": "#text", "nodeValue": value, "backendNodeId": next(_ids)}


def el(tag: str, *children, box=None, click_through: bool = False, **attrs) -> dict:
    """An element; `box` = (x, y, width, height) in page pixels, None = not drawn.
    `click_through`: CSS ``pointer-events: none`` (a real click goes through it)."""
    raw = []
    for name, value in attrs.items():
        raw += [name.replace("_", "-"), value]
    node = {"nodeType": 1, "nodeName": tag.upper(), "attributes": raw,
            "backendNodeId": next(_ids),
            "children": [text(c) if isinstance(c, str) else c for c in children]}
    if box is not None:
        node["_box"] = box
    if click_through:
        node["_click_through"] = True
    return node


def page(*body, url: str = MEET_URL) -> dict:
    return {"nodeType": 9, "nodeName": "#document", "documentURL": url,
            "backendNodeId": next(_ids),
            "children": [el("html", el("head", el("title", "Meet"),
                                       el("script", "var Ask_to_join = 1;")),
                                el("body", *body, box=(0, 0, 1280, 633)))]}


def button(label_text: str = "", box=(500, 300, 160, 40), **attrs) -> dict:
    return el("button", el("span", label_text), box=box, **attrs)


# The screens the bot meets (texts as seen on the dev server, 2026-12-22).
def loading_screen() -> dict:
    return page(el("div", "Getting ready...", box=(500, 200, 200, 30)))


def chooser_screen(guest_box=(980, 303, 140, 40)) -> dict:
    return page(el("h1", "What's your name?", box=(900, 200, 300, 40)),
                button("Continue as guest", box=guest_box),
                el("div", "Or sign in to join", box=(900, 360, 200, 20)),
                button("Sign in with Google", box=(900, 390, 200, 40)))


def name_screen(join_disabled: bool = True) -> dict:
    join = {"disabled": ""} if join_disabled else {}
    # Meet's disabled buttons also have pointer-events: none.
    return page(el("input", box=(900, 260, 300, 50), type="text", aria_label="Your name"),
                button("Ask to join", box=(950, 340, 160, 40), click_through=join_disabled,
                       **join),
                el("div", role="button", aria_label="Turn off camera", box=(400, 500, 50, 50)))


def waiting_screen() -> dict:
    return page(el("div", "Asking to be let in…", box=(500, 300, 300, 30)),
                button(box=(600, 600, 50, 50), aria_label="Leave call"))


def blocked_screen() -> dict:
    return page(el("h1", "You can’t join this video call", box=(400, 250, 500, 40)),
                el("div", "Returning to home screen", box=(400, 320, 300, 20)))


def in_call_screen() -> dict:
    return page(button(box=(600, 600, 50, 50), aria_label="Leave call"),
                button(box=(700, 600, 50, 50), aria_label="Turn on captions"))


class FakeCdpDriver:
    """Answers DOM.getDocument / DOM.getBoxModel / DOM.getNodeForLocation /
    Browser.getWindowForTarget / Page.getLayoutMetrics. Nothing else exists."""

    def __init__(self, root: dict, toolbar: int = 87) -> None:
        self.commands: list[str] = []
        self.toolbar = toolbar
        self.show(root)

    def show(self, root: dict) -> None:
        self.root = root
        # (backend id, box, pointer-events: none), in document order: later = on top
        self.boxes: list[tuple[int, tuple, bool]] = []
        self.hit_params: list[dict] = []

        def walk(node):
            if "_box" in node:
                self.boxes.append((node["backendNodeId"], node["_box"],
                                   bool(node.get("_click_through"))))
            for child in node.get("children") or []:
                walk(child)
        walk(root)

    def execute_cdp_cmd(self, command: str, params: dict) -> dict:
        self.commands.append(command)
        if command == "DOM.getDocument":
            return {"root": self.root}
        if command == "DOM.getBoxModel":
            for backend_id, (x, y, w, h), _ in self.boxes:
                if backend_id == params["backendNodeId"]:
                    return {"model": {"border": [x, y, x + w, y, x + w, y + h, x, y + h]}}
            raise RuntimeError("Could not compute box model.")
        if command == "DOM.getNodeForLocation":
            # Like Chrome: pointer-events: none elements are skipped unless
            # ignorePointerEventsNone asks to hit-test them too.
            self.hit_params.append(dict(params))
            hit = [bid for bid, (x, y, w, h), through in self.boxes
                   if x <= params["x"] < x + w and y <= params["y"] < y + h
                   and (not through or params.get("ignorePointerEventsNone"))]
            if not hit:
                raise RuntimeError("No node found at given location")
            return {"backendNodeId": hit[-1]}
        if command == "Browser.getWindowForTarget":
            return {"windowId": 1, "bounds": {"left": 0, "top": 0, "width": 1280,
                                              "height": 633 + self.toolbar}}
        if command == "Page.getLayoutMetrics":
            return {"cssLayoutViewport": {"clientWidth": 1280, "clientHeight": 633},
                    "cssContentSize": {"width": 1280, "height": 633},
                    "contentSize": {"width": 1280, "height": 633}}
        raise AssertionError(f"unexpected DevTools command {command}")


def read(root: dict) -> qp.PageView:
    return qp.QuietPage(FakeCdpDriver(root)).snapshot()


class ParseDocumentTests(SimpleTestCase):
    def test_text_attributes_and_tree_are_kept(self):
        doc = qp.parse_document(chooser_screen())
        guest = next(e for e in doc.elements if e.text == "continue as guest" and e.is_button())
        self.assertEqual(guest.tag, "BUTTON")
        self.assertIs(doc.by_backend_id[guest.backend_id], guest)
        self.assertIn("continue as guest", doc.root_text)
        self.assertTrue(guest.parent.contains(guest.children[0]))

    def test_script_text_is_not_page_text(self):
        doc = qp.parse_document(chooser_screen())
        self.assertNotIn("ask_to_join", doc.root_text)

    def test_containing_returns_the_innermost_element(self):
        doc = qp.parse_document(chooser_screen())
        found = doc.containing("Continue as guest")
        self.assertEqual([e.tag for e in found], ["SPAN"])

    def test_curly_apostrophes_match_straight_ones(self):
        self.assertEqual(qp.norm("You can’t  join"), "you can't join")


class ClassifyTests(SimpleTestCase):
    def test_each_meet_screen(self):
        cases = [
            (loading_screen(), qp.LOADING),
            (chooser_screen(), qp.CHOOSER),
            (name_screen(), qp.NAME_BOX),
            (waiting_screen(), qp.WAITING),
            (blocked_screen(), qp.BLOCKED),
            (in_call_screen(), qp.IN_MEETING),
            (page(el("div", "Are you still there?", box=(1, 1, 200, 20))), qp.STILL_THERE),
            (page(el("div", "Someone in the call denied your request to join",
                     box=(1, 1, 300, 20)),
                  el("div", "Returning to home screen", box=(1, 40, 300, 20))), qp.DENIED),
            (page(el("div", "No one has responded to your request to join the call",
                     box=(1, 1, 300, 20))), qp.UNANSWERED),
            (page(el("div", "You left the meeting", box=(1, 1, 300, 20))), qp.DENIED),
            (page(button("Ask to join", box=(950, 340, 160, 40))), qp.JOIN_READY),
            (page(el("div", "Sign in", box=(1, 1, 100, 20)),
                  url="https://workspace.google.com/products/meet/"), qp.LEFT),
            (page(url="about:blank"), qp.LOADING),
        ]
        for root, state in cases:
            with self.subTest(state=state):
                self.assertEqual(read(root).state, state)

    def test_the_chooser_offers_the_guest_button(self):
        view = read(chooser_screen())
        self.assertEqual(view.guest_button.text, "continue as guest")
        self.assertIsNone(view.join_button)

    def test_the_name_screen_offers_the_name_box_camera_and_join(self):
        view = read(name_screen())
        self.assertEqual(view.name_box.tag, "INPUT")
        self.assertIsNotNone(view.camera_off_button)
        self.assertFalse(view.join_enabled)           # disabled until a name is typed
        self.assertTrue(read(name_screen(join_disabled=False)).join_enabled)

    def test_a_layer_that_clicks_go_through_hides_nothing(self):
        """After "Continue as guest" Meet lays a page-wide layer with pointer-events: none
        over everything (div.jwoaCc, dev server 2026-12-22). A real click goes through it,
        so the name box, the camera button and "Ask to join" are all still offered."""
        root = name_screen(join_disabled=False)
        root["children"][0]["children"][1]["children"].append(
            el("div", box=(0, 0, 1280, 633), click_through=True, jsname="PqclOd"))
        view = read(root)
        self.assertEqual(view.state, qp.NAME_BOX)
        self.assertEqual(view.name_box.tag, "INPUT")
        self.assertIsNotNone(view.camera_off_button)
        self.assertTrue(view.join_enabled)

    def test_a_real_overlay_still_covers(self):
        root = name_screen(join_disabled=False)
        root["children"][0]["children"][1]["children"].append(
            el("div", "Getting ready...", box=(0, 0, 1280, 633)))       # takes clicks
        view = read(root)
        self.assertIsNone(view.name_box)
        self.assertIsNone(view.join_button)

    def test_a_hidden_guest_button_is_not_offered(self):
        root = page(el("button", el("span", "Continue as guest")),       # no box
                    el("div", "Getting ready...", box=(1, 1, 200, 20)))
        view = read(root)
        self.assertIsNone(view.guest_button)
        self.assertEqual(view.state, qp.LOADING)

    def test_a_covered_button_is_not_offered(self):
        root = page(button("Continue as guest", box=(980, 303, 140, 40)),
                    el("div", "Getting ready...", box=(0, 0, 1280, 633)))   # overlay on top
        self.assertIsNone(read(root).guest_button)

    def test_hidden_refusal_text_is_not_a_refusal(self):
        root = chooser_screen()
        root["children"][0]["children"][1]["children"].append(
            el("div", "You can't join this video call"))                  # never drawn
        self.assertEqual(read(root).state, qp.CHOOSER)

    def test_the_waiting_room_is_not_the_call(self):
        """It already has "Leave call"; only its text tells it apart (2026-12-20)."""
        self.assertEqual(read(waiting_screen()).state, qp.WAITING)


class QuietPageTests(SimpleTestCase):
    def test_only_devtools_dom_commands_are_used(self):
        driver = FakeCdpDriver(chooser_screen())
        page_ = qp.QuietPage(driver)
        view = page_.snapshot()
        page_.screen_point(view.guest_button, random.Random(1))
        self.assertTrue(set(driver.commands) <= {
            "DOM.getDocument", "DOM.getBoxModel", "DOM.getNodeForLocation",
            "Browser.getWindowForTarget", "Page.getLayoutMetrics"})

    def test_the_click_point_lands_on_the_button_below_the_toolbar(self):
        driver = FakeCdpDriver(chooser_screen(guest_box=(980, 303, 140, 40)), toolbar=87)
        page_ = qp.QuietPage(driver)
        view = page_.snapshot()
        for seed in range(30):
            x, y = page_.screen_point(view.guest_button, random.Random(seed))
            self.assertTrue(980 + 140 * 0.25 - 1 <= x <= 980 + 140 * 0.75 + 1, x)
            self.assertTrue(303 + 87 + 40 * 0.3 - 1 <= y <= 303 + 87 + 40 * 0.7 + 1, y)

    def test_the_click_points_vary(self):
        page_ = qp.QuietPage(FakeCdpDriver(chooser_screen()))
        view = page_.snapshot()
        points = {page_.screen_point(view.guest_button, random.Random(s)) for s in range(10)}
        self.assertGreater(len(points), 3)

    def test_no_point_for_a_covered_or_vanished_element(self):
        driver = FakeCdpDriver(chooser_screen())
        page_ = qp.QuietPage(driver)
        view = page_.snapshot()
        driver.show(page(el("div", "overlay", box=(0, 0, 1280, 633))))   # page changed
        page_._boxes = {}
        self.assertIsNone(page_.screen_point(view.guest_button, random.Random(1)))

    def test_the_click_point_goes_through_a_click_through_layer(self):
        root = name_screen()
        root["children"][0]["children"][1]["children"].append(
            el("div", box=(0, 0, 1280, 633), click_through=True))
        driver = FakeCdpDriver(root)
        page_ = qp.QuietPage(driver)
        view = page_.snapshot()
        self.assertIsNotNone(page_.screen_point(view.name_box, random.Random(3)))
        # Every hit test asks Chrome to skip pointer-events: none, as a real click does.
        self.assertTrue(driver.hit_params)
        self.assertFalse(any(p.get("ignorePointerEventsNone") for p in driver.hit_params))

    def test_degenerate_boxes_are_not_drawn(self):
        self.assertIsNone(qp.box_from_quad([1, 1, 1, 1, 1, 1, 1, 1]))
        self.assertIsNone(qp.box_from_quad([]))
        self.assertEqual(qp.box_from_quad([0, 0, 10, 0, 10, 5, 0, 5]), qp.Box(0, 0, 10, 5))
