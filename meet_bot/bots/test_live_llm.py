"""Optional live check against the real provider (spec task 6.13; Req 27.4).

Skipped unless `TRANSCRIPT_LIVE_LLM_TESTS=1` and a real `TRANSCRIPT_LLM_API_KEY` are set:

    TRANSCRIPT_LIVE_LLM_TESTS=1 TRANSCRIPT_LLM_API_KEY=sk-... \\
      venv/bin/python meet_bot/manage.py test bots.test_live_llm

It sends one ~2 s generated clip (a spoken-word file is not in the repo, so the assertion is
deliberately weak: the call must succeed and the response must have the documented shape).
This costs real money, which is why it never runs by default.
"""

from __future__ import annotations

import os
import unittest

from django.conf import settings
from django.test import SimpleTestCase

from bots.test_audio_vad import build, write_wav
from bots.transcription.providers.base import SpeechRequest

LIVE = os.environ.get("TRANSCRIPT_LIVE_LLM_TESTS") == "1"
REASON = "set TRANSCRIPT_LIVE_LLM_TESTS=1 and TRANSCRIPT_LLM_API_KEY to run the live check"


@unittest.skipUnless(LIVE and getattr(settings, "TRANSCRIPT_LLM_API_KEY", ""), REASON)
class LiveSpeechProviderTests(SimpleTestCase):
    def test_one_real_call_returns_the_documented_shape(self):
        import tempfile
        from pathlib import Path

        from bots.transcription.providers.openai_provider import OpenAISpeechProvider

        directory = Path(tempfile.mkdtemp(prefix="meetbot-live-"))
        self.addCleanup(lambda: [p.unlink() for p in directory.glob("*")])
        self.addCleanup(directory.rmdir)
        path = write_wav(directory / "live.wav",
                         build([("quiet", 200), ("tone", 1600), ("quiet", 200)]))
        provider = OpenAISpeechProvider(settings.TRANSCRIPT_LLM_API_KEY,
                                        float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS))
        request = SpeechRequest(audio=path.read_bytes(), filename="live.wav",
                                model=settings.TRANSCRIPT_LLM_MODEL,
                                prompt="Part of a recorded meeting.",
                                keywords=("Meet Bot",), languages=("en",),
                                clip_seconds=2.0)
        response = provider.transcribe(request, timeout_s=60.0)
        self.assertIsInstance(response.raw, dict)
        self.assertTrue(response.text is None or isinstance(response.text, str))
        for code in response.languages:
            self.assertIsInstance(code, str)
