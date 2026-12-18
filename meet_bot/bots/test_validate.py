"""Response validation, language mapping and keyword cleaning (spec task 6.3; Req 9.3-9.5, 10).

Pure: `SpeechResponse` objects in, `UnitResultDraft` out. Property 9 (Unit_Result round
trip, Req 10.11) lives at the bottom.

**Property 9: Unit_Result round trip** - serialising a valid Unit_Result to JSON and parsing
it back gives an equal result.
**Validates: Requirement 10.11**
"""

from __future__ import annotations

import json
import logging
import random

from django.test import SimpleTestCase

from bots.transcription.providers.base import SpeechResponse
from bots.transcription.validate import (
    EMPTY,
    FAILED,
    MAX_KEYWORD_CHARS,
    MAX_KEYWORDS,
    MAX_TEXT_CHARS,
    MIXED,
    OK,
    SUSPECT,
    UNDETERMINED,
    UnitResultDraft,
    check,
    clean_keywords,
    clean_text,
    language_of,
    repeated_phrase,
)


def response(text, languages=("en",)) -> SpeechResponse:
    return SpeechResponse(text=text, languages=tuple(languages), raw={})


class ResponseShapeTests(SimpleTestCase):
    """Req 10.1: only JSON with a string `text` is accepted."""

    def test_a_string_text_is_accepted(self):
        draft = check(response("Hello everyone"), clip_seconds=3.0)
        self.assertEqual((draft.status, draft.text, draft.language), (OK, "Hello everyone",
                                                                     "en"))

    def test_a_missing_text_fails(self):
        for value in (None, 42, {"text": "x"}, ["x"]):
            with self.subTest(value=value):
                draft = check(response(value), clip_seconds=3.0)
                self.assertEqual(draft.status, FAILED)
                self.assertEqual(draft.reason, "no_text")

    def test_empty_text_is_empty_not_failed(self):
        for value in ("", "   ", "\n\n", "\x00\x01"):
            with self.subTest(value=repr(value)):
                self.assertEqual(check(response(value), 3.0).status, EMPTY)


class CleanTextTests(SimpleTestCase):
    """Req 10.2: NFC, no control characters, collapsed whitespace, 10 000 characters."""

    def test_text_is_normalised_to_nfc(self):
        self.assertEqual(clean_text("e\u0301t\u00e9"), "\u00e9t\u00e9")

    def test_control_characters_are_removed_but_newlines_stay(self):
        self.assertEqual(clean_text("a\x07b\nc\td"), "ab\nc d")

    def test_carriage_returns_become_newlines(self):
        self.assertEqual(clean_text("a\r\nb"), "a\nb")

    def test_runs_of_spaces_collapse(self):
        self.assertEqual(clean_text("a      b"), "a b")

    def test_text_is_capped(self):
        self.assertEqual(len(clean_text("x " * 20_000)), MAX_TEXT_CHARS)

    def test_surrounding_whitespace_is_stripped(self):
        self.assertEqual(clean_text("  hello  "), "hello")


class LanguageTests(SimpleTestCase):
    """Req 10.4: one code, several codes, none, or invalid."""

    def test_one_valid_code(self):
        self.assertEqual(language_of(["hi"]), "hi")
        self.assertEqual(language_of(["EN"]), "en")

    def test_several_codes_are_mixed(self):
        self.assertEqual(language_of(["hi", "en"]), MIXED)

    def test_the_same_code_twice_is_not_mixed(self):
        self.assertEqual(language_of(["en", "en"]), "en")

    def test_no_codes_or_invalid_codes_are_undetermined(self):
        for codes in ([], None, ["english"], ["e"], [""], [None], ["x1"]):
            with self.subTest(codes=codes):
                self.assertEqual(language_of(codes), UNDETERMINED)

    def test_an_invalid_code_next_to_a_valid_one_is_ignored(self):
        self.assertEqual(language_of(["english", "hi"]), "hi")


class SuspectRuleTests(SimpleTestCase):
    """Req 10.5: each rule flags on its own, and the reason names it."""

    def test_too_many_words_per_second(self):
        draft = check(response("word " * 40), clip_seconds=2.0)
        self.assertEqual(draft.status, SUSPECT)
        self.assertIn("words_per_second", draft.problems)

    def test_a_normal_speaking_rate_is_fine(self):
        draft = check(response("this is a normal sentence spoken at a normal pace"),
                      clip_seconds=5.0)
        self.assertEqual(draft.status, OK)

    def test_a_repeated_phrase(self):
        text = "thank you very much " * 5
        self.assertTrue(repeated_phrase(text))
        draft = check(response(text), clip_seconds=120.0)
        self.assertEqual(draft.status, SUSPECT)
        self.assertIn("repeated_phrase", draft.problems)

    def test_a_phrase_repeated_three_times_is_not_suspect(self):
        self.assertFalse(repeated_phrase("thank you very much " * 3))

    def test_an_echo_of_the_prompt(self):
        prompt = "Part of a recorded meeting standup. Speaker: Asha."
        draft = check(response(prompt), clip_seconds=60.0, prompt=prompt)
        self.assertIn("echoes_prompt", draft.problems)

    def test_an_echo_of_the_previous_text(self):
        draft = check(response("same words again"), clip_seconds=60.0,
                      previous_text="Same words again!")
        self.assertIn("echoes_previous_text", draft.problems)

    def test_an_echo_of_the_keywords(self):
        draft = check(response("Asha Bikram Chen"), clip_seconds=60.0,
                      keywords=("Asha", "Bikram", "Chen"))
        self.assertIn("echoes_keywords", draft.problems)

    def test_the_words_per_second_limit_is_configurable(self):
        # 20 different words (a repeated word would trip the repeated-phrase rule instead).
        text = " ".join(f"word{index}" for index in range(20))
        self.assertEqual(check(response(text), 2.0, max_words_per_second=20).status, OK)
        self.assertEqual(check(response(text), 2.0, max_words_per_second=4).status, SUSPECT)

    def test_a_short_clip_counts_as_one_second(self):
        draft = check(response("one two three four five six seven"), clip_seconds=0.2)
        self.assertEqual(draft.status, SUSPECT)


class KeywordTests(SimpleTestCase):
    """Req 9.3, 9.4: clean, cap and drop unusable keywords."""

    def test_names_pass_through(self):
        self.assertEqual(clean_keywords(["Asha", " Bikram "]), ("Asha", "Bikram"))

    def test_duplicates_are_dropped(self):
        self.assertEqual(clean_keywords(["Asha", "asha"]), ("Asha",))

    def test_keywords_with_angle_brackets_or_line_breaks_are_dropped(self):
        bad = ["a<b", "a>b", "a\nb", "a\rb"]
        with self.assertLogs("bots.test_validate", logging.WARNING):
            kept = clean_keywords(["good"] + bad, logger=logging.getLogger(__name__))
        self.assertEqual(kept, ("good",))

    def test_long_keywords_are_dropped(self):
        self.assertEqual(clean_keywords(["x" * (MAX_KEYWORD_CHARS + 1), "ok"]), ("ok",))
        self.assertEqual(clean_keywords(["x" * MAX_KEYWORD_CHARS]),
                         ("x" * MAX_KEYWORD_CHARS,))

    def test_at_most_fifty_keywords_are_kept(self):
        self.assertEqual(len(clean_keywords([f"name{i}" for i in range(80)])), MAX_KEYWORDS)

    def test_non_strings_and_blanks_are_dropped(self):
        self.assertEqual(clean_keywords([None, 7, "", "  ", "ok"]), ("ok",))


class UnitResultRoundTripPropertyTests(SimpleTestCase):
    """Property 9: a Unit_Result survives JSON and back (Req 10.11)."""

    SEEDS = range(50)
    TEXTS = ["Hello everyone", "नमस्ते सब लोग", "mixed हिन्दी and English",
             "line one\nline two", "   padded   ", "", "emoji \U0001f600 ok",
             "quote \"x\" and 'y'", "tab\tinside"]

    def test_property_9_round_trip(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                draft = check(response(rng.choice(self.TEXTS),
                                       rng.choice([("en",), ("hi",), ("hi", "en"), (),
                                                   ("bogus",)])),
                              clip_seconds=rng.choice([0.5, 3.0, 30.0, 120.0]),
                              prompt=rng.choice(["", "Part of a meeting"]),
                              previous_text=rng.choice(["", "Hello everyone"]),
                              keywords=rng.choice([(), ("Asha",)]))
                again = UnitResultDraft.from_dict(json.loads(json.dumps(draft.as_dict())))
                self.assertEqual(again, draft)
                self.assertIn(again.status, (OK, EMPTY, SUSPECT, FAILED))
