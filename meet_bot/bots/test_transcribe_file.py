"""`manage.py transcribe_file` on a fixture WAV (spec task 5.8; Req 27.5).

The fixture is built in the test (two tone bursts over quiet noise), so the expected turns
are known. No network, no database rows, no model call.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase

from bots.test_audio_vad import build, write_wav


class TranscribeFileTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="meetbot-cli-"))
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        # quiet 1 s | speech 2 s | quiet 2 s | speech 1.5 s | quiet 1 s
        self.wav = write_wav(self.directory / "meeting.wav",
                             build([("quiet", 1000), ("tone", 2000), ("quiet", 2000),
                                    ("tone", 1500), ("quiet", 1000)]))

    def run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("transcribe_file", str(self.wav), *args, stdout=out)
        return out.getvalue()

    def payload(self, *args: str) -> dict:
        return json.loads(self.run_command("--json", *args))

    def write_json(self, name: str, data: dict) -> str:
        path = self.directory / name
        path.write_text(json.dumps(data))
        return str(path)

    def test_regions_and_units_without_any_speaker_input(self):
        payload = self.payload()
        self.assertEqual(payload["speaker_source"], "none")
        self.assertFalse(payload["speaker_timeline_available"])
        self.assertEqual(len(payload["speech_regions"]), 2, payload["speech_regions"])
        self.assertEqual(payload["turns"], [])
        # Both bursts are longer than 1 s, so both become unattributed regions and units.
        self.assertEqual(len(payload["unattributed"]), 2)
        self.assertEqual(len(payload["units"]), 2)
        self.assertTrue(all(unit["label"] == "" for unit in payload["units"]))

    def test_events_produce_attributed_turns(self):
        events = self.write_json("events.json", {
            "participants": {"1": {"label": "Asha"}, "2": "Bikram"},
            "events": [
                {"id": 1, "kind": "caption_start", "at_ms": 1400, "participant": 1,
                 "block": "b1"},
                {"id": 2, "kind": "caption_end", "at_ms": 2900, "participant": 1,
                 "block": "b1"},
                {"id": 3, "kind": "caption_start", "at_ms": 5300, "participant": 2,
                 "block": "b2"},
                {"id": 4, "kind": "caption_end", "at_ms": 6300, "participant": 2,
                 "block": "b2"},
            ]})
        payload = self.payload("--events", events)
        self.assertEqual(payload["speaker_source"], "events")
        self.assertTrue(payload["speaker_timeline_available"])
        self.assertEqual([turn["label"] for turn in payload["turns"]], ["Asha", "Bikram"])
        first = payload["turns"][0]
        # The caption lagged the speech by 400 ms; the start snapped back onto the onset.
        self.assertAlmostEqual(first["start_ms"], 1000, delta=40)
        self.assertEqual(first["start_kind"], "snapped")
        self.assertEqual([unit["label"] for unit in payload["units"]], ["Asha", "Bikram"])
        self.assertEqual(payload["unattributed"], [])

    def test_legacy_captions_are_accepted(self):
        captions = self.write_json("captions.json", {
            "participants": {"1": "Asha"},
            "captions": [{"id": 1, "participant": 1, "timestamp_ms": 1400,
                          "duration_ms": 1500}]})
        payload = self.payload("--captions", captions)
        self.assertEqual(payload["speaker_source"], "legacy_captions")
        self.assertEqual([turn["label"] for turn in payload["turns"]], ["Asha"])

    def test_fake_prints_one_line_per_unit(self):
        payload = self.payload("--fake")
        self.assertTrue(all("text" in unit for unit in payload["units"]))
        self.assertIn("[fake]", payload["units"][0]["text"])

    def test_the_human_readable_output_names_every_section(self):
        text = self.run_command()
        for heading in ("Speech_Regions", "Raw_Spans", "Speaker_Turns", "Unattributed",
                        "Units"):
            self.assertIn(heading, text)

    def test_a_missing_file_is_an_error(self):
        with self.assertRaises(CommandError):
            call_command("transcribe_file", str(self.directory / "nope.wav"),
                         stdout=StringIO())

    def test_an_unreadable_file_is_an_error(self):
        path = self.directory / "broken.wav"
        path.write_bytes(b"not a wav")
        with self.assertRaises(CommandError):
            call_command("transcribe_file", str(path), stdout=StringIO())

    def test_broken_json_is_an_error(self):
        path = self.directory / "bad.json"
        path.write_text("{not json")
        with self.assertRaises(CommandError):
            self.run_command("--events", str(path))

    def test_silent_units_are_marked(self):
        quiet_wav = write_wav(self.directory / "quiet.wav", build([("quiet", 2000)]))
        out = StringIO()
        call_command("transcribe_file", str(quiet_wav), "--json", stdout=out)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["speech_regions"], [])
        self.assertEqual(payload["units"], [])
