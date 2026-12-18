"""Sanity tests for the Meet DOM constants in `bots/google_meet/activity_js.py` (task 0.1)."""

from django.test import SimpleTestCase

from bots.google_meet import activity_js


class ActivityJsConstantsTests(SimpleTestCase):
    def test_selector_constants_are_non_empty_strings(self) -> None:
        for name in (
            "TILE_SELECTOR",
            "TILE_ID_ATTRIBUTE",
            "SPEAKING_ATTRIBUTE",
            "SPEAKING_ATTRIBUTE_VALUE",
            "SPEAKING_TILE_SELECTOR",
            "MORE_OPTIONS_LABEL_PREFIX",
            "MORE_OPTIONS_BUTTON_SELECTOR",
            "PEOPLE_BUTTON_SELECTOR",
            "PARTICIPANTS_LIST_SELECTOR",
            "PARTICIPANT_LISTITEM_SELECTOR",
            "PARTICIPANT_ITEMS_SELECTOR",
        ):
            with self.subTest(name=name):
                value = getattr(activity_js, name)
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip())

    def test_derived_selectors_use_their_parts(self) -> None:
        self.assertIn(activity_js.SPEAKING_ATTRIBUTE, activity_js.SPEAKING_TILE_SELECTOR)
        self.assertIn(activity_js.MORE_OPTIONS_LABEL_PREFIX, activity_js.MORE_OPTIONS_BUTTON_SELECTOR)
        self.assertTrue(
            activity_js.PARTICIPANT_ITEMS_SELECTOR.startswith(activity_js.PARTICIPANTS_LIST_SELECTOR)
        )

    def test_the_dom_facts_are_verified_and_the_tile_signal_is_off(self) -> None:
        """The 2026-10-29 spike found no per-tile speaking marker in the live DOM, so the
        default is off; before that spike this asserted the opposite."""
        self.assertEqual(activity_js.DOM_FACTS_VERIFIED_ON, "2026-10-29")
        self.assertIs(activity_js.MEET_TILE_SIGNAL_DEFAULT, False)

    def test_phrase_lists_are_lowercase_non_empty_tuples(self) -> None:
        for name in ("MEETING_ENDED_PHRASES", "CONNECTION_LOST_PHRASES"):
            phrases = getattr(activity_js, name)
            with self.subTest(name=name):
                self.assertIsInstance(phrases, tuple)
                self.assertTrue(phrases)
                for phrase in phrases:
                    self.assertIsInstance(phrase, str)
                    self.assertTrue(phrase.strip())
                    self.assertEqual(phrase, phrase.lower())

    def test_no_phrase_in_both_lists(self) -> None:
        overlap = set(activity_js.MEETING_ENDED_PHRASES) & set(activity_js.CONNECTION_LOST_PHRASES)
        self.assertEqual(overlap, set())
