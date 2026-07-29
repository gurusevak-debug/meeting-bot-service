# task.md — P14: TTS provider abstraction + playback into the meeting

Expands **P14** in `ALL_TASKS.md`. Turn ONE reply string into audio and make it audible in the
meeting, reusing the existing talk-in audio route. Mirrors the P13 `bots/ai/` structure exactly.
Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.
Run everything from the repo root with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: a `TTSProvider` abstraction, one Gemini TTS backend (text → WAV bytes), env-based
  provider selection, and ONE small function that plays WAV bytes into the meeting through the
  EXISTING talk-in sink. Plus mocked tests.
- OUT of scope (separate tasks — do NOT touch here): generating the reply text (P13, already
  done — this task just consumes a plain string), WHEN to speak / turn-taking (P15), wiring
  synth+playback into the live loop / conversation state (P16 orchestration), multi-bot
  arbitration, filler/backchannel. This task only answers: "given one reply string, make it
  audible in the meeting."

## What already exists that we REUSE (do not reimplement)
- `meet_bot/bots/live/audio_inject.py` → class `AudioInjector`. It creates a PulseAudio
  null-sink named `self.sink_name` (e.g. `vmic_<bot_object_id>`) and, for manual talk-in, runs
  `pacat --playback --device=<sink_name> ...` to play audio INTO that sink. Chrome captures that
  sink (via its monitor/remap source), so **audio played into `sink_name` is what the meeting
  hears.** At runtime the live `AudioInjector` is held on the controller as
  `BotController._audio` (see `bots/bot_controller/bot_controller.py`, `_start_virtual_mic`).
- P14's playback = play our WAV into that SAME `sink_name`. We do NOT modify `AudioInjector`.
- `bots/ai/` (P13): `base.py` (ABC), `gemini.py` (backend), `__init__.py` (registry +
  `get_response_provider`). P14 mirrors this shape under `meet_bot/bots/tts/`.

## Design (already decided — implement as-is)
- `TTSProvider` ABC with ONE method `synthesize(text: str) -> bytes` returning complete WAV
  bytes. No stream/collector layer (caller already has the full text).
- First backend: Gemini TTS via the SAME `google-genai` SDK + `GEMINI_API_KEY` from P13 — NO
  new dependency. Model from new env `GEMINI_TTS_MODEL` (default `gemini-3.1-flash-tts-preview`,
  a preview model — only hardcode it in that one default). Voice from env `GEMINI_TTS_VOICE`
  (default `Kore`).
- GOTCHA: Gemini TTS returns RAW PCM (16-bit, mono, 24 kHz), not a playable file. The backend
  MUST wrap that PCM in a WAV header (stdlib `wave`) before returning, or audio is silent/garbled.
- Provider selection via env `TTS_PROVIDER` (default `"gemini"`), same registry+factory shape as
  `bots/ai/__init__.py`.

New package (mirrors `bots/ai/`): `meet_bot/bots/tts/`.

---

## Phase A — Config (no new dependency)

- [x] A1. Document the new settings:
  file: `.env.example`
```
# ---- TTS (P14) ----
# Which TTS backend turns reply text into speech. Only "gemini" exists for now.
TTS_PROVIDER=gemini
# Gemini TTS model (PREVIEW — may change; do not hardcode elsewhere).
GEMINI_TTS_MODEL=gemini-3.1-flash-tts-preview
# Prebuilt Gemini voice name.
GEMINI_TTS_VOICE=Kore
# (GEMINI_API_KEY is already defined in the P13 section above and is reused here.)
```
  Verify: `grep -n "TTS_PROVIDER\|GEMINI_TTS_" .env.example`

- [~] A2. Read them in Django, next to the P13 AI settings:
  file: `meet_bot/meet_bot/settings.py`
```python
# ---- TTS provider (P14) ----
TTS_PROVIDER = env("TTS_PROVIDER", default="gemini")
GEMINI_TTS_MODEL = env("GEMINI_TTS_MODEL", default="gemini-3.1-flash-tts-preview")
GEMINI_TTS_VOICE = env("GEMINI_TTS_VOICE", default="Kore")
```
  Verify: `venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(settings.TTS_PROVIDER, settings.GEMINI_TTS_MODEL, settings.GEMINI_TTS_VOICE)"`
  → prints `gemini gemini-3.1-flash-tts-preview Kore`

- [ ] A3. Confirm the SDK is already installed from P13 (NO new dependency to add):
  Verify: `venv/bin/python -c "from google import genai; print('ok')"` → prints `ok`

## Phase B — Base class + WAV helper (test-first)

- [ ] B1. Write the failing test for the PCM→WAV wrapping helper (pure stdlib, no API):
  file: `meet_bot/bots/test_tts_provider.py` (new)
```python
import io
import wave
from django.test import SimpleTestCase
from bots.tts.base import pcm_to_wav


class PcmToWavTests(SimpleTestCase):
    def test_wraps_raw_pcm_in_valid_wav_header(self):
        pcm = b"\x00\x01" * 100          # fake 16-bit samples
        wav = pcm_to_wav(pcm, rate=24000, channels=1, sample_width=2)
        self.assertEqual(wav[:4], b"RIFF")            # it's a WAV container now
        with wave.open(io.BytesIO(wav), "rb") as wf:
            self.assertEqual(wf.getframerate(), 24000)
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.readframes(wf.getnframes()), pcm)
```
  Verify (must FAIL — module doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.PcmToWavTests`

- [ ] B2. Create the package + base class + helper to make B1 pass:
  files: `meet_bot/bots/tts/__init__.py` (leave empty for now) and `meet_bot/bots/tts/base.py`
```python
# meet_bot/bots/tts/base.py
import io
import wave
from abc import ABC, abstractmethod


def pcm_to_wav(pcm: bytes, *, rate: int = 24000, channels: int = 1,
               sample_width: int = 2) -> bytes:
    """Wrap raw PCM (what Gemini TTS returns) in a real WAV header so it's playable."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(rate)
        wf.writeframes(pcm)
    return buf.getvalue()


class TTSProvider(ABC):
    """Turns one reply string into complete WAV audio bytes."""

    @abstractmethod
    def synthesize(self, text: str) -> bytes:
        ...
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.PcmToWavTests`

## Phase C — Gemini TTS backend (test-first, mocked — no real API)

- [ ] C1. Write the failing test that the backend calls the SDK, then wraps the returned PCM in
  WAV — with the SDK client fully MOCKED (no key, no network):
  file: `meet_bot/bots/test_tts_provider.py` (add a class)
```python
from unittest import mock
from django.test import SimpleTestCase
from bots.tts.gemini import GeminiTTSProvider


class GeminiTTSBackendTests(SimpleTestCase):
    def test_returns_wav_wrapping_the_pcm_from_the_api(self):
        raw_pcm = b"\x10\x20" * 50
        # Build the nested response shape the SDK returns: response.candidates[0]
        # .content.parts[0].inline_data.data == raw PCM bytes.
        part = mock.Mock(); part.inline_data.data = raw_pcm
        response = mock.Mock()
        response.candidates = [mock.Mock(content=mock.Mock(parts=[part]))]
        fake_client = mock.Mock()
        fake_client.models.generate_content.return_value = response
        with mock.patch("bots.tts.gemini.genai.Client", return_value=fake_client):
            wav = GeminiTTSProvider().synthesize("Hello")
        self.assertEqual(wav[:4], b"RIFF")   # PCM was wrapped into WAV
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.GeminiTTSBackendTests`

- [ ] C2. Implement the backend. It reads config, calls the SDK, extracts raw PCM, and wraps it
  with `pcm_to_wav`. Shape below — confirm exact SDK call/field names against the installed
  `google-genai` docs (TTS is preview and may differ); the WAV-wrapping is the fixed part:
  file: `meet_bot/bots/tts/gemini.py`
```python
from django.conf import settings
from google import genai
from google.genai import types
from bots.tts.base import TTSProvider, pcm_to_wav


class GeminiTTSProvider(TTSProvider):
    def __init__(self) -> None:
        self._model = settings.GEMINI_TTS_MODEL
        self._voice = settings.GEMINI_TTS_VOICE
        self._api_key = settings.GEMINI_API_KEY   # used only at call time

    def synthesize(self, text: str) -> bytes:
        client = genai.Client(api_key=self._api_key)
        response = client.models.generate_content(
            model=self._model,
            contents=text,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(
                            voice_name=self._voice
                        )
                    )
                ),
            ),
        )
        pcm = response.candidates[0].content.parts[0].inline_data.data
        # Gemini TTS returns raw 16-bit mono 24kHz PCM -> must become WAV.
        return pcm_to_wav(pcm, rate=24000, channels=1, sample_width=2)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.GeminiTTSBackendTests`

## Phase D — Provider selection / factory (test-first)

- [ ] D1. Write the failing selection test (mirrors P13's `get_response_provider`):
  file: `meet_bot/bots/test_tts_provider.py` (add a class)
```python
from django.test import SimpleTestCase, override_settings
from bots.tts import get_tts_provider
from bots.tts.gemini import GeminiTTSProvider


class TTSProviderSelectionTests(SimpleTestCase):
    @override_settings(TTS_PROVIDER="gemini")
    def test_returns_gemini_when_configured(self):
        self.assertIsInstance(get_tts_provider(), GeminiTTSProvider)

    @override_settings(TTS_PROVIDER="nope")
    def test_unknown_provider_raises(self):
        with self.assertRaises(ValueError):
            get_tts_provider()
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.TTSProviderSelectionTests`

- [ ] D2. Implement the registry + factory (read selection at CALL time so `override_settings`
  works; registry is the only thing a future backend edits):
  file: `meet_bot/bots/tts/__init__.py`
```python
from django.conf import settings
from bots.tts.base import TTSProvider
from bots.tts.gemini import GeminiTTSProvider

_PROVIDERS: dict[str, type[TTSProvider]] = {
    "gemini": GeminiTTSProvider,   # add "openai" / "cygnus" here later
}


def get_tts_provider() -> TTSProvider:
    name = settings.TTS_PROVIDER
    try:
        provider_cls = _PROVIDERS[name]
    except KeyError:
        raise ValueError(f"Unknown TTS_PROVIDER: {name!r}. Known: {sorted(_PROVIDERS)}")
    return provider_cls()
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.TTSProviderSelectionTests`

## Phase E — Playback into the meeting via the EXISTING sink (test-first, mocked)

- [ ] E1. Write the failing test that the playback function feeds WAV bytes to `paplay` on the
  AudioInjector's existing sink — with `subprocess` MOCKED (no real audio device):
  file: `meet_bot/bots/test_tts_provider.py` (add a class)
```python
from unittest import mock
from django.test import SimpleTestCase
from bots.live.audio_inject import AudioInjector
from bots.tts.playback import play_wav_into_meeting


class PlaybackTests(SimpleTestCase):
    def test_plays_wav_into_the_injectors_sink(self):
        injector = AudioInjector(sink_name="vmic_test", ws_port=7000)  # object only; no PulseAudio
        wav = b"RIFF....fake wav...."
        with mock.patch("bots.tts.playback.subprocess.run") as run:
            play_wav_into_meeting(injector, wav)
        args, kwargs = run.call_args
        self.assertIn("paplay", args[0])
        self.assertIn("--device=vmic_test", args[0])   # the SAME talk-in sink
        self.assertEqual(kwargs.get("input"), wav)     # WAV bytes fed via stdin
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.PlaybackTests`

- [ ] E2. Implement the one small playback function. It reuses the injector's existing sink;
  `paplay` reads the WAV header itself, so the 24 kHz rate is handled correctly without touching
  the talk-in `pacat` (which is 16 kHz). It does NOT modify `AudioInjector`:
  file: `meet_bot/bots/tts/playback.py`
```python
import subprocess
from bots.live.audio_inject import AudioInjector


def play_wav_into_meeting(audio_injector: AudioInjector, wav_bytes: bytes) -> None:
    """Play WAV bytes into the meeting via the bot's EXISTING talk-in sink.

    Reuses the null-sink AudioInjector already created (self.sink_name) — the same sink
    manual talk-in plays into and Chrome captures. `paplay` auto-detects the WAV format.
    """
    subprocess.run(
        ["paplay", f"--device={audio_injector.sink_name}"],
        input=wav_bytes,
        check=True,
    )
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_provider.PlaybackTests`

## Phase F — Full offline verification (all mocked, CI-safe)

- [ ] F1. Run the whole suite + system check; everything green, no real API and no audio device
  touched:
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase G — LIVE check #1: does the SYNTHESIS sound right? (by ear, no meeting yet)

This isolates the FIRST failure point (Gemini TTS synthesis) with zero meeting/routing involved.

- [ ] G1. Put a real key in `.env` (`GEMINI_API_KEY=...`), synthesize a sentence, save it, play
  it locally, and confirm BY EAR it sounds like correct speech.
  In `venv/bin/python meet_bot/manage.py shell`:
```python
from bots.tts import get_tts_provider
wav = get_tts_provider().synthesize("Hello, this is a test of the meeting bot voice.")
open("/tmp/tts_test.wav", "wb").write(wav)
print("bytes:", len(wav), "starts with:", wav[:4])
```
  Then exit the shell and play it (use whichever is available — `aplay` is installed via
  alsa-utils, `paplay` via pulseaudio-utils):
  `aplay /tmp/tts_test.wav`   (or `paplay /tmp/tts_test.wav`)
  Verify: you HEAR the sentence clearly. If it's silent/garbled, the bug is in synthesis or the
  WAV wrapping (Phase C / B) — fix there before touching the meeting. Keep `/tmp/tts_test.wav`
  for Phase H.

## Phase H — LIVE check #2: is that audio audible IN the meeting? (routing only)

This isolates the SECOND, separate failure point (routing/playback into the meeting). It uses
the SAME known-good `/tmp/tts_test.wav` from Phase G, so synthesis is NOT a variable here.
**If Phase G sounded fine but this step is silent to participants, the bug is in the
routing/playback (the sink/`paplay` path), NOT in synthesis — look there first.**

- [ ] H1. Start a real bot in a test meeting (via `POST /api/bots/join/`, as usual) and admit
  it. Find that bot's talk-in sink name (it is `vmic_<bot_object_id>`):
  `docker compose exec app pactl list sinks short`   (look for the `vmic_...` sink)
- [ ] H2. Play the known-good WAV into that sink — this is exactly what `play_wav_into_meeting`
  does internally, so it verifies the P14 playback route end-to-end:
  `docker compose exec app sh -c 'paplay --device=vmic_<bot_object_id> /tmp/tts_test.wav'`
  (If `/tmp/tts_test.wav` was created outside the container, copy it in first, or re-run G1's
  synth inside the container.)
  Verify: other participants in the meeting HEAR the sentence. If yes, P14's two deliverables
  (text→WAV synthesis, and WAV→meeting playback via the existing sink) both work.

- [ ] H3. Note for later (NOT this task): actually calling `play_wav_into_meeting(controller._audio,
  synthesize(reply))` from the live response loop is orchestration — that belongs to **P16**,
  not P14. Leave P14 close-out/marking to your normal workflow.md step once G1 and H2 pass.
