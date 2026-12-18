"""Transcript downloads (spec tasks 7.5, 7.6; Req 22).

**Property 14: Export round trip** - parsing the JSON download gives back the same lines,
and the SRT download has one cue per line with non-decreasing times.
**Validates: Requirements 22.4, 22.5**

Pure: `exports.render` takes a header and lines, so no database or HTTP is needed here (the
endpoint itself is covered by `test_transcript_api.py`).
"""

from __future__ import annotations

import json
import random
import re

from django.test import SimpleTestCase

from bots.transcription.exports import (
    CAPTIONS_DRAFT,
    JSON,
    MD,
    SRT,
    TXT,
    ExportHeader,
    ExportLine,
    escape_md,
    file_name,
    render,
    timestamp,
)

HEADER = ExportHeader(title="Daily standup", meeting_key="abc-defg-hij",
                      meeting="mtg_1", occurrence_date="2026-10-28", occurrence_index=2,
                      started_at_display="2026-10-28 10:00", duration_ms=1_800_000,
                      participants=("Asha", "Bikram"), status="completed", version=3,
                      source="final", language="", clock_origin="2026-10-28T04:30:00+00:00",
                      time_zone="Asia/Kolkata")
LINES = [
    ExportLine(seq=1, start_ms=1000, end_ms=4000, speaker="Asha", text="hello everyone",
               language="en", participant=1),
    ExportLine(seq=2, start_ms=5000, end_ms=9000, speaker="Bikram",
               text="namaste sab log", language="hi", participant=2, suspect=True),
]


class TimestampTests(SimpleTestCase):
    def test_plain_and_srt_forms(self):
        self.assertEqual(timestamp(0), "00:00:00")
        self.assertEqual(timestamp(3_661_500), "01:01:01")
        self.assertEqual(timestamp(3_661_500, srt=True), "01:01:01,500")
        self.assertEqual(timestamp(-5), "00:00:00")


class FileNameTests(SimpleTestCase):
    """Req 22.4: the Meet code, date and index, and only safe characters."""

    def test_the_name_has_the_occurrence_in_it(self):
        self.assertEqual(file_name(HEADER, TXT), "abc-defg-hij_2026-10-28_2_v3.txt")

    def test_a_translation_language_is_included(self):
        header = ExportHeader(**{**HEADER.__dict__, "language": "hi"})
        self.assertEqual(file_name(header, SRT), "abc-defg-hij_2026-10-28_2_v3_hi.srt")

    def test_a_captions_export_is_marked_as_a_draft(self):
        header = ExportHeader(**{**HEADER.__dict__, "source": "captions", "version": None})
        self.assertIn(CAPTIONS_DRAFT, file_name(header, TXT))

    def test_unsafe_characters_are_replaced(self):
        header = ExportHeader(**{**HEADER.__dict__, "meeting_key": "a b/c:d*e"})
        name = file_name(header, JSON)
        self.assertIsNone(re.search(r"[^A-Za-z0-9._-]", name), name)


class TxtAndMdTests(SimpleTestCase):
    def test_txt_has_the_header_and_one_line_each(self):
        body = render(HEADER, LINES, TXT)
        self.assertIn("Title: Daily standup", body)
        self.assertIn("Meet code: abc-defg-hij", body)
        self.assertIn("Occurrence: 2026-10-28 #2", body)
        self.assertIn("Start: 2026-10-28 10:00 (Asia/Kolkata)", body)
        self.assertIn("Duration: 00:30:00", body)
        self.assertIn("Participants: Asha, Bikram", body)
        self.assertIn("Status: completed", body)
        self.assertIn("Version: 3", body)
        self.assertIn("[00:00:01] Asha: hello everyone", body)
        self.assertIn("[00:00:05] Bikram: namaste sab log", body)

    def test_a_captions_export_says_draft(self):
        header = ExportHeader(**{**HEADER.__dict__, "source": "captions",
                                 "status": "captions", "version": None})
        self.assertIn("Status: captions (draft)", render(header, LINES, TXT))

    def test_md_escapes_formatting_characters(self):
        lines = [ExportLine(seq=1, start_ms=0, end_ms=1000, speaker="A*s_ha",
                            text="see [this] <b>bold</b> *now*")]
        body = render(HEADER, lines, MD)
        self.assertIn(r"A\*s\_ha", body)
        self.assertIn(r"see \[this\] \<b\>bold\<\/b\>".replace(r"\/", "/"), body)
        self.assertNotIn("<b>", body)

    def test_escape_md_is_reversible_by_eye(self):
        self.assertEqual(escape_md("a*b_c[d]e<f>g`h"),
                         r"a\*b\_c\[d\]e\<f\>g\`h")


class SrtTests(SimpleTestCase):
    def test_one_cue_per_line(self):
        body = render(HEADER, LINES, SRT)
        self.assertIn("1\n00:00:01,000 --> 00:00:04,000\nAsha: hello everyone", body)
        self.assertIn("2\n00:00:05,000 --> 00:00:09,000\nBikram: namaste sab log", body)

    def test_a_zero_length_line_still_has_a_positive_cue(self):
        lines = [ExportLine(seq=1, start_ms=1000, end_ms=1000, speaker="A", text="hi")]
        body = render(HEADER, lines, SRT)
        self.assertIn("00:00:01,000 --> 00:00:01,001", body)


class JsonTests(SimpleTestCase):
    def test_the_json_export_holds_the_header_and_the_lines(self):
        payload = json.loads(render(HEADER, LINES, JSON))
        self.assertEqual(payload["header"]["title"], "Daily standup")
        self.assertEqual(payload["header"]["version"], 3)
        self.assertEqual(payload["header"]["time_zone"], "Asia/Kolkata")
        self.assertEqual([line["text"] for line in payload["lines"]],
                         ["hello everyone", "namaste sab log"])
        self.assertTrue(payload["lines"][1]["suspect"])

    def test_an_unknown_format_is_an_error(self):
        with self.assertRaises(ValueError):
            render(HEADER, LINES, "pdf")


class ExportRoundTripPropertyTests(SimpleTestCase):
    """Property 14: JSON round trip and well-formed SRT for random line sets."""

    SEEDS = range(40)
    SPEAKERS = ["Asha", "Bikram", "Unknown speaker", "Chen *star*", "名前"]
    TEXTS = ["hello", "नमस्ते सब लोग", "a <script>alert(1)</script> b", "multi\nline",
             "quote \"x\"", "emoji \U0001f600"]

    def random_lines(self, rng: random.Random) -> list[ExportLine]:
        lines, cursor = [], 0
        for seq in range(1, rng.randint(1, 25) + 1):
            cursor += rng.randrange(0, 5000, 100)
            end = cursor + rng.randrange(0, 9000, 100)
            lines.append(ExportLine(seq=seq, start_ms=cursor, end_ms=end,
                                     speaker=rng.choice(self.SPEAKERS),
                                     text=rng.choice(self.TEXTS),
                                     language=rng.choice(["en", "hi", "mixed", ""]),
                                     suspect=rng.random() < 0.3,
                                     overlapping=rng.random() < 0.2))
            cursor = end
        return lines

    def test_property_14_json_round_trip_and_srt_shape(self):
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                lines = self.random_lines(rng)
                header = ExportHeader(**{**HEADER.__dict__,
                                         "source": rng.choice(["final", "captions"]),
                                         "language": rng.choice(["", "hi"])})
                payload = json.loads(render(header, lines, JSON))
                self.assertEqual(payload["lines"], [line.as_dict() for line in lines])
                srt = render(header, lines, SRT)
                cues = [block for block in srt.strip().split("\n\n") if block.strip()]
                self.assertEqual(len(cues), len(lines))
                times = []
                for index, cue in enumerate(cues, start=1):
                    rows = cue.split("\n")
                    self.assertEqual(rows[0], str(index))
                    match = re.fullmatch(r"(\d{2}:\d{2}:\d{2},\d{3}) --> "
                                         r"(\d{2}:\d{2}:\d{2},\d{3})", rows[1])
                    self.assertIsNotNone(match, rows[1])
                    times.append(match.groups())
                for (start, end) in times:
                    self.assertLess(start, end)
                starts = [start for start, _end in times]
                self.assertEqual(starts, sorted(starts))
                name = file_name(header, rng.choice([TXT, MD, SRT, JSON]))
                self.assertIsNone(re.search(r"[^A-Za-z0-9._-]", name), name)
