"""Transliteration and line assembly (spec tasks 6.6, 6.7, 6.8; Req 10.8-10.10, 12, 13.9).

**Property 10: No loss, no mixing** - every `ok`/`suspect` text appears in exactly one line,
and no line mixes two participants.
**Validates: Requirement 12.9**

**Property 11: Stored line order** - lines come out ordered by start_ms with `start_ms <=
end_ms`, inside the recording span, and numbered 1..N without gaps.
**Validates: Requirement 13.11**

Pure: a scripted fake text provider, no network and no database.
"""

from __future__ import annotations

import json
import random

from django.test import SimpleTestCase

from bots.transcription.assemble import (
    ATTRIBUTION_TURN,
    ATTRIBUTION_UNKNOWN,
    MERGE_GAP_MS,
    UNKNOWN_SPEAKER,
    ResultRow,
    assemble,
    languages_by_time,
    lines,
)
from bots.transcription.client import LLMClient, Usage
from bots.transcription.providers.base import ProviderError
from bots.transcription.providers.fake import FakeTextProvider
from bots.transcription.transliterate import TextItem, apply, needs_roman
from bots.transcription.turns import TurnDraft
from bots.transcription.units import Unit

HINDI = "नमस्ते सब लोग"
ASHA, BIKRAM = 1, 2


def client() -> LLMClient:
    return LLMClient(timeout_s=5, max_concurrency=2, usage=Usage(), sleep=lambda _s: None,
                     rng=random.Random(3))


def unit(key, start_ms, end_ms, turn_id=None, part=0, label="Asha",
         participant_id=ASHA, recording_id=1, silent=False) -> Unit:
    return Unit(key=key, recording_id=recording_id, turn_id=turn_id, part=part,
                start_ms=start_ms, end_ms=end_ms, send_start_ms=max(0, start_ms - 200),
                send_end_ms=end_ms + 200, participant_id=participant_id, label=label,
                is_bot=False, silent=silent)


def turn(key_participant=ASHA, start_ms=0, end_ms=1000, label="Asha", is_bot=False,
         overlapping=False, sources=("caption",), recording_id=1) -> TurnDraft:
    return TurnDraft(participant_id=key_participant, label=label, recording_id=recording_id,
                     start_ms=start_ms, end_ms=end_ms, sources=frozenset(sources),
                     confidence=0.75, start_kind="snapped", end_kind="snapped",
                     event_ids=(), ambiguous_name=False, is_bot=is_bot,
                     overlapping=overlapping)


def row(text, status="ok", language="en") -> ResultRow:
    return ResultRow(key="k", status=status, text=text, language=language)


class TransliterateTests(SimpleTestCase):
    """Req 10.8-10.10: only Devanagari lines are sent, in batches, with an id check."""

    def items(self, *texts) -> list[TextItem]:
        return [TextItem(id=index + 1, text=text) for index, text in enumerate(texts)]

    def test_only_devanagari_lines_are_sent(self):
        provider = FakeTextProvider(handler=lambda user: {"lines": [
            {"id": item["id"], "text": "namaste sab log"}
            for item in json.loads(user)["lines"]]})
        result = apply(self.items("hello", HINDI, "bye"), provider, client(), "gpt-text")
        self.assertTrue(result.script_normalized)
        self.assertEqual([item.text for item in result.items],
                         ["hello", "namaste sab log", "bye"])
        sent = json.loads(provider.calls[0]["user"])["lines"]
        self.assertEqual([line["id"] for line in sent], [2])

    def test_the_original_text_is_kept(self):
        provider = FakeTextProvider([{"lines": [{"id": 1, "text": "namaste"}]}])
        result = apply(self.items(HINDI), provider, client(), "gpt-text")
        self.assertEqual(result.items[0].text, "namaste")
        self.assertEqual(result.items[0].text_original, HINDI)

    def test_batches_of_one_hundred(self):
        provider = FakeTextProvider(handler=lambda user: {"lines": [
            {"id": item["id"], "text": "x"} for item in json.loads(user)["lines"]]})
        result = apply(self.items(*[HINDI] * 250), provider, client(), "gpt-text")
        self.assertEqual(result.batches, 3)
        self.assertEqual(len(provider.calls), 3)
        self.assertTrue(result.script_normalized)

    def test_a_wrong_id_set_is_retried_once_then_the_originals_are_kept(self):
        provider = FakeTextProvider([{"lines": [{"id": 99, "text": "wrong"}]},
                                     {"lines": [{"id": 98, "text": "wrong again"}]}])
        result = apply(self.items(HINDI), provider, client(), "gpt-text")
        self.assertEqual(len(provider.calls), 2)
        self.assertEqual(result.items[0].text, HINDI)
        self.assertFalse(result.script_normalized)

    def test_a_retry_that_succeeds_is_used(self):
        provider = FakeTextProvider([{"lines": [{"id": 7, "text": "wrong"}]},
                                     {"lines": [{"id": 1, "text": "namaste"}]}])
        result = apply(self.items(HINDI), provider, client(), "gpt-text")
        self.assertEqual(result.items[0].text, "namaste")
        self.assertTrue(result.script_normalized)

    def test_a_provider_error_keeps_the_originals(self):
        provider = FakeTextProvider([ProviderError("500", status=500),
                                     ProviderError("500", status=500)])
        result = apply(self.items(HINDI), provider, client(), "gpt-text")
        self.assertEqual(result.items[0].text, HINDI)
        self.assertFalse(result.script_normalized)

    def test_no_text_model_skips_the_step(self):
        provider = FakeTextProvider([{"lines": []}])
        result = apply(self.items(HINDI), provider, client(), "")
        self.assertEqual(provider.calls, [])
        self.assertEqual(result.items[0].text, HINDI)
        self.assertFalse(result.script_normalized)

    def test_nothing_to_do_is_already_normalised(self):
        provider = FakeTextProvider()
        result = apply(self.items("plain english"), provider, client(), "gpt-text")
        self.assertTrue(result.script_normalized)
        self.assertEqual(provider.calls, [])

    def test_needs_roman_only_for_devanagari(self):
        self.assertTrue(needs_roman(HINDI))
        self.assertFalse(needs_roman("hello"))
        self.assertFalse(needs_roman(""))


class AssembleTests(SimpleTestCase):
    """Req 12.1-12.8."""

    def test_one_line_per_result_with_unpadded_times(self):
        turns = [turn(start_ms=1000, end_ms=3000)]
        units = [unit("k1", 1000, 3000, turn_id=turns[0].key)]
        drafts = lines({"k1": row("Hello everyone")}, units, turns)
        self.assertEqual(len(drafts), 1)
        line = drafts[0]
        self.assertEqual((line.start_ms, line.end_ms), (1000, 3000))
        self.assertEqual((line.speaker_name, line.participant_id, line.attribution),
                         ("Asha", ASHA, ATTRIBUTION_TURN))
        self.assertEqual(line.seq, 1)

    def test_empty_failed_and_silent_results_make_no_line(self):
        turns = [turn()]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key)]
        for status in ("empty", "failed", "silent"):
            with self.subTest(status=status):
                self.assertEqual(lines({"k1": row("", status=status)}, units, turns), ())

    def test_an_unattributed_unit_is_an_unknown_speaker(self):
        units = [unit("k1", 0, 1000, turn_id=None, participant_id=None, label="")]
        line = lines({"k1": row("something")}, units, [])[0]
        self.assertEqual((line.speaker_name, line.participant_id, line.attribution),
                         (UNKNOWN_SPEAKER, None, ATTRIBUTION_UNKNOWN))

    def test_turn_flags_are_copied_onto_the_line(self):
        turns = [turn(is_bot=True, overlapping=True, label="Meet Bot")]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key, label="Meet Bot")]
        line = lines({"k1": row("I am a bot")}, units, turns)[0]
        self.assertTrue(line.is_bot)
        self.assertTrue(line.overlapping)
        self.assertEqual(line.speaker_name, "Meet Bot")

    def test_a_suspect_result_flags_its_line(self):
        turns = [turn()]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key)]
        self.assertTrue(lines({"k1": row("x", status="suspect")}, units, turns)[0].suspect)

    def test_near_lines_of_one_person_merge(self):
        turns = [turn(start_ms=0, end_ms=1000), turn(start_ms=1200, end_ms=2000)]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 1200, 2000, turn_id=turns[1].key)]
        drafts = lines({"k1": row("first part"), "k2": row("second part")}, units, turns)
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0].text, "first part second part")
        self.assertEqual((drafts[0].start_ms, drafts[0].end_ms), (0, 2000))
        self.assertEqual(len(drafts[0].turn_keys), 2)

    def test_a_long_gap_keeps_two_lines(self):
        turns = [turn(start_ms=0, end_ms=1000), turn(start_ms=1000 + MERGE_GAP_MS + 10,
                                                     end_ms=9000)]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 1000 + MERGE_GAP_MS + 10, 9000, turn_id=turns[1].key)]
        self.assertEqual(len(lines({"k1": row("a"), "k2": row("b")}, units, turns)), 2)

    def test_lines_of_two_people_never_merge(self):
        turns = [turn(ASHA, 0, 1000), turn(BIKRAM, 1100, 2000, label="Bikram")]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 1100, 2000, turn_id=turns[1].key, participant_id=BIKRAM,
                      label="Bikram")]
        drafts = lines({"k1": row("asha speaks"), "k2": row("bikram speaks")}, units, turns)
        self.assertEqual([line.speaker_name for line in drafts], ["Asha", "Bikram"])

    def test_overlapping_lines_never_merge(self):
        turns = [turn(start_ms=0, end_ms=1000, overlapping=True),
                 turn(start_ms=1100, end_ms=2000, overlapping=True)]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 1100, 2000, turn_id=turns[1].key)]
        self.assertEqual(len(lines({"k1": row("a"), "k2": row("b")}, units, turns)), 2)

    def test_a_merge_longer_than_sixty_seconds_is_refused(self):
        turns = [turn(start_ms=0, end_ms=59_000), turn(start_ms=59_500, end_ms=70_000)]
        units = [unit("k1", 0, 59_000, turn_id=turns[0].key),
                 unit("k2", 59_500, 70_000, turn_id=turns[1].key)]
        self.assertEqual(len(lines({"k1": row("a"), "k2": row("b")}, units, turns)), 2)

    def test_merging_two_languages_gives_mixed(self):
        turns = [turn(start_ms=0, end_ms=1000), turn(start_ms=1100, end_ms=2000)]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 1100, 2000, turn_id=turns[1].key)]
        drafts = lines({"k1": row("hello", language="en"),
                        "k2": row("namaste", language="hi")}, units, turns)
        self.assertEqual(drafts[0].language, "mixed")

    def test_lines_are_ordered_and_numbered(self):
        turns = [turn(BIKRAM, 5000, 6000, label="Bikram"), turn(ASHA, 0, 1000)]
        units = [unit("k1", 5000, 6000, turn_id=turns[0].key, participant_id=BIKRAM,
                      label="Bikram"),
                 unit("k2", 0, 1000, turn_id=turns[1].key)]
        drafts = lines({"k1": row("later"), "k2": row("earlier")}, units, turns)
        self.assertEqual([line.seq for line in drafts], [1, 2])
        self.assertEqual([line.text for line in drafts], ["earlier", "later"])

    def test_languages_are_ordered_by_spoken_time(self):
        turns = [turn(ASHA, 0, 1000), turn(BIKRAM, 4000, 9000, label="Bikram")]
        units = [unit("k1", 0, 1000, turn_id=turns[0].key),
                 unit("k2", 4000, 9000, turn_id=turns[1].key, participant_id=BIKRAM,
                      label="Bikram")]
        drafts = lines({"k1": row("hello", language="en"),
                        "k2": row("namaste", language="hi")}, units, turns)
        self.assertEqual(languages_by_time(drafts), ("hi", "en"))

    def test_stats_and_failed_ranges(self):
        turns = [turn(ASHA, 0, 2000)]
        units = [unit("k1", 0, 2000, turn_id=turns[0].key),
                 unit("k2", 5000, 6000, turn_id=None, participant_id=None, label="")]
        result = assemble({"k1": row("hello"), "k2": row("", status="failed")}, units, turns)
        self.assertEqual(result.stats["lines"], 1)
        self.assertEqual(result.stats["spoken_ms"], 2000)
        self.assertEqual(result.stats["attribution_share"], {"turn": 1.0})
        self.assertEqual(result.stats["source_share"], {"caption": 1.0})
        self.assertEqual([r["start_ms"] for r in result.failed_ranges], [5000])


class AssemblePropertyTests(SimpleTestCase):
    """Properties 10 and 11 (Req 12.9, 13.11)."""

    SEEDS = range(40)

    def build(self, seed: int):
        rng = random.Random(seed)
        people = [(ASHA, "Asha"), (BIKRAM, "Bikram")]
        turns, units, results = [], [], {}
        cursor = 0
        for index in range(rng.randint(0, 18)):
            participant_id, label = rng.choice(people)
            start = cursor + rng.randrange(0, 3000, 100)
            end = start + rng.randrange(300, 20_000, 100)
            overlapping = rng.random() < 0.2
            draft = turn(participant_id, start, end, label=label, overlapping=overlapping,
                         sources=rng.choice([("caption",), ("tile",),
                                             ("caption", "tile")]))
            turns.append(draft)
            parts = rng.randint(1, 3)
            span = max(1, (end - start) // parts)
            for part in range(parts):
                part_start = start + part * span
                part_end = end if part == parts - 1 else part_start + span
                key = f"k{index}-{part}"
                units.append(unit(key, part_start, part_end, turn_id=draft.key, part=part,
                                  label=label, participant_id=participant_id))
                status = rng.choices(["ok", "suspect", "empty", "failed", "silent"],
                                     weights=[60, 10, 10, 10, 10])[0]
                text = "" if status in ("empty", "silent") else f"text {index} {part}"
                results[key] = ResultRow(key=key, status=status, text=text,
                                         language=rng.choice(["en", "hi", "und"]))
            cursor = end
        if rng.random() < 0.5:
            key = "unattributed"
            units.append(unit(key, cursor + 1000, cursor + 4000, turn_id=None,
                              participant_id=None, label=""))
            results[key] = ResultRow(key=key, status="ok", text="someone else",
                                     language="en")
        return turns, units, results

    def test_property_10_no_loss_and_no_mixing(self):
        total_texts = 0
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                turns, units, results = self.build(seed)
                drafts = lines(results, units, turns)
                expected = [results[u.key].text for u in units
                            if results.get(u.key) and results[u.key].status in
                            ("ok", "suspect") and results[u.key].text]
                total_texts += len(expected)
                joined = " ".join(line.text for line in drafts)
                for text in expected:
                    self.assertEqual(joined.count(text), 1, (seed, text, joined))
                # No line may carry text from two different participants.
                by_key = {t.key: t for t in turns}
                for line in drafts:
                    owners = {by_key[key].participant_id for key in line.turn_keys
                              if key in by_key}
                    self.assertLessEqual(len(owners), 1, line)
                    if owners:
                        self.assertEqual(owners.pop(), line.participant_id)
        self.assertGreater(total_texts, 100)

    def test_property_11_stored_line_order(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                turns, units, results = self.build(seed)
                drafts = lines(results, units, turns)
                self.assertEqual([line.seq for line in drafts],
                                 list(range(1, len(drafts) + 1)))
                starts = [line.start_ms for line in drafts]
                self.assertEqual(starts, sorted(starts))
                span_low = min((u.start_ms for u in units), default=0)
                span_high = max((u.end_ms for u in units), default=0)
                for line in drafts:
                    self.assertLessEqual(line.start_ms, line.end_ms)
                    self.assertGreaterEqual(line.start_ms, span_low)
                    self.assertLessEqual(line.end_ms, span_high)
                # Determinism.
                self.assertEqual(lines(results, units, turns), drafts)
