# task.md — P20: Fallback STT provider (Deepgram / Whisper) — optional, off the critical path

Expands **P20** in `ALL_TASKS.md`. When Google Meet's own captions can't be turned on, transcribe
the meeting's audio ourselves (Deepgram or OpenAI Whisper) and write the results into the SAME
`Utterance` table, so everything downstream (P13–P19) is unchanged. Follow steps top-to-bottom.
Legend: `[ ]` todo, `[~]` doing, `[x]` verified done. Run from repo root with
`venv/bin/python meet_bot/manage.py ...`.

## READ THIS FIRST — how P20 differs from P17–P19 (honesty about scope)
- Phases **A–G** (config, `Utterance.Source`, `TranscriptStore`, the pluggable STT provider
  abstraction, the Deepgram + Whisper backends, and the segment→`Utterance` save helper) are
  fully unit-testable with mocks and mirror the P13/P14/P19 provider pattern exactly. Do these
  first — they are the reusable, low-risk core, and you can ship them alone.
- Phase **H** (capturing the meeting's audio and running the STT loop) is a genuine
  **audio-plumbing spike**, not a copy-paste. The bot today launches Chrome with `--mute-audio`
  (`meet_bot/bots/google_meet/google_meet_adapter.py`), so there is currently NO meeting audio
  being played anywhere to capture. Phase H must un-mute Chrome and route its output to a
  DEDICATED PulseAudio sink (separate from the talk-in mic sink, or the bot echoes the meeting
  back into itself), then capture that sink's monitor. The exact routing needs live tuning on the
  real container — treat Phase H as experimental and expect to iterate; the steps give the real
  hooks + a procedure, not a guarantee.

## Scope guardrails
- IN scope: STT as a FALLBACK transcript source used only when captions fail; a pluggable
  provider (Deepgram `/v1/listen`, OpenAI Whisper `/v1/audio/transcriptions`); writing rows into
  `Utterance` with `source` = the provider; config; tests.
- OUT of scope: replacing captions as the PRIMARY source (captions stay primary; STT is
  fallback-only); real-time/streaming STT websockets (we use simple chunked batch STT — note
  streaming as a future optimization); speaker diarization beyond "if the provider gives us a
  speaker label, use it, else `None`"; the AI voice loop (P13–P19, untouched — they just read
  `Utterance`).

## What already exists (quoted from files opened now)
- `meet_bot/bots/models.py` — `Utterance.Source` has only:
  ```python
  class Source(models.TextChoices):
      CLOSED_CAPTION = "closed_caption", "Closed Caption"
      # Future: DEEPGRAM, WHISPER (see REQUIREMENT.md §9)
  source = models.CharField(max_length=20, choices=Source.choices, default=Source.CLOSED_CAPTION)
  ```
- `meet_bot/bots/bot_controller/transcript_store.py` — `save_utterance(payload)` HARDCODES
  `"source": Utterance.Source.CLOSED_CAPTION` and upserts on `payload["source_uuid"]`; it reads
  `payload["device_id"]`, `payload.get("full_name")`, `text`, `timestamp_ms`, `duration_ms`,
  `is_final`.
- `meet_bot/bots/google_meet/google_meet_adapter.py` — Chrome options include
  `options.add_argument("--mute-audio")` (line ~78); `enable_captions(...)` RETURNS a bool
  (`True` if captions turned on, `False` if it gave up).
- `meet_bot/bots/bot_controller/bot_controller.py` — `_transcribe()` calls
  `adapter.enable_captions()` (currently ignoring the return) and then loops reading captions.
- Config: env vars via `django-environ` in `settings.py`. `OPENAI_API_KEY` and
  `DEEPGRAM_API_KEY` ALREADY EXIST (added in P19) — STT reuses them. `httpx==0.28.1` is pinned.
- Provider-pattern reference to copy: `meet_bot/bots/tts/` (`base.py` ABC, backends, `__init__.py`
  registry+factory) — build `meet_bot/bots/stt/` the same way.

## Design (decided — implement as-is)
- `STTProvider` ABC with `transcribe(self, wav_bytes: bytes) -> list[dict]`, each dict a segment
  `{"speaker": str | None, "text": str, "start_ms": int, "duration_ms": int}` (times RELATIVE to
  the chunk). Backends use `httpx` (consistent with P19) and reuse the P19 keys.
- Chunked batch STT (record an N-second WAV, POST it, get text) — simplest, beginner-followable;
  streaming is a future optimization.
- `get_stt_provider()` selects by `STT_PROVIDER` from a registry (same shape as
  `get_tts_provider()`).
- STT runs ONLY as a fallback: `_transcribe()` calls `enable_captions()`; if it returns `False`
  AND `STT_PROVIDER` is configured, run the STT loop instead of the caption loop.
- Rows are stored via `TranscriptStore.save_utterance` with `source` set to the provider and a
  UNIQUE `source_uuid` per segment (STT chunks are one-shot, so there's no re-read/overlap issue
  like P6.6 captions had).

---

## Phase A — Config

- [x] A1. Document env vars (`OPENAI_API_KEY`/`DEEPGRAM_API_KEY` already exist from P19 — reuse):
  file: `.env.example`
```
# ---- Fallback STT (P20) ----
# Which STT backend transcribes audio when Meet captions can't be enabled. Empty = no STT.
STT_PROVIDER=deepgram
DEEPGRAM_STT_MODEL=nova-2
WHISPER_MODEL=whisper-1
# Seconds of audio per STT chunk.
STT_CHUNK_SECONDS=8
```
  Verify: `grep -n "STT_PROVIDER\|DEEPGRAM_STT_MODEL\|WHISPER_MODEL\|STT_CHUNK_SECONDS" .env.example`

- [x] A2. Read them in Django:
  file: `meet_bot/meet_bot/settings.py`
```python
# ---- Fallback STT (P20) ----
STT_PROVIDER = env("STT_PROVIDER", default="")           # empty = STT disabled
DEEPGRAM_STT_MODEL = env("DEEPGRAM_STT_MODEL", default="nova-2")
WHISPER_MODEL = env("WHISPER_MODEL", default="whisper-1")
STT_CHUNK_SECONDS = env.int("STT_CHUNK_SECONDS", default=8)
```
  Verify: `venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(repr(settings.STT_PROVIDER), settings.DEEPGRAM_STT_MODEL, settings.WHISPER_MODEL, settings.STT_CHUNK_SECONDS)"`

## Phase B — `Utterance.Source` values + migration (test-first)

- [x] B1. Write the failing test:
  file: `meet_bot/bots/test_stt.py` (new)
```python
from django.test import TestCase
from bots.models import Utterance


class UtteranceSourceTests(TestCase):
    def test_deepgram_and_whisper_sources_exist(self):
        self.assertEqual(Utterance.Source.DEEPGRAM, "deepgram")
        self.assertEqual(Utterance.Source.WHISPER, "whisper")
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.UtteranceSourceTests`

- [x] B2. Add the enum values, then migrate:
  file: `meet_bot/bots/models.py` (replace the `Source` inner class of `Utterance`)
```python
    class Source(models.TextChoices):
        CLOSED_CAPTION = "closed_caption", "Closed Caption"
        DEEPGRAM = "deepgram", "Deepgram STT"
        WHISPER = "whisper", "OpenAI Whisper STT"
```
  Commands: `venv/bin/python meet_bot/manage.py makemigrations bots` then
  `venv/bin/python meet_bot/manage.py migrate`
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_stt.UtteranceSourceTests`

## Phase C — `TranscriptStore` honors a passed-in source (test-first)

- [x] C1. Write the failing test (STT rows carry their provider source; the caption path still
  defaults to CLOSED_CAPTION):
  file: `meet_bot/bots/test_stt.py` (add a class)
```python
from bots.models import Meeting, Utterance
from bots.bot_controller.transcript_store import TranscriptStore


class TranscriptStoreSourceTests(TestCase):
    def setUp(self):
        self.store = TranscriptStore(Meeting.objects.create(meeting_url="https://meet.google.com/s"))

    def _payload(self, **over):
        p = {"device_id": "spk", "full_name": None, "text": "hi", "timestamp_ms": 1000,
             "duration_ms": 500, "is_final": True, "source_uuid": "u-1"}
        p.update(over); return p

    def test_defaults_to_closed_caption_when_source_omitted(self):
        u = self.store.save_utterance(self._payload())
        self.assertEqual(u.source, Utterance.Source.CLOSED_CAPTION)

    def test_uses_passed_in_source(self):
        u = self.store.save_utterance(self._payload(source_uuid="u-2",
                                                    source=Utterance.Source.DEEPGRAM))
        self.assertEqual(u.source, Utterance.Source.DEEPGRAM)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.TranscriptStoreSourceTests`

- [x] C2. Make `save_utterance` read the source (default CLOSED_CAPTION — caption path unchanged):
  file: `meet_bot/bots/bot_controller/transcript_store.py` (in the `update_or_create` defaults)
```python
                "source": payload.get("source", Utterance.Source.CLOSED_CAPTION),
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_stt.TranscriptStoreSourceTests`

## Phase D — STT provider abstraction + factory (test-first, FAKE providers)

- [x] D1. Write the failing tests:
  file: `meet_bot/bots/test_stt.py` (add a class)
```python
from django.test import SimpleTestCase, override_settings
from bots.stt.base import STTProvider
from bots.stt import get_stt_provider


class _FakeSTT(STTProvider):
    def transcribe(self, wav_bytes): return [{"speaker": None, "text": "hello",
                                              "start_ms": 0, "duration_ms": 500}]


class STTFactoryTests(SimpleTestCase):
    @override_settings(STT_PROVIDER="deepgram")
    def test_returns_deepgram_when_configured(self):
        from bots.stt.deepgram import DeepgramSTTProvider
        self.assertIsInstance(get_stt_provider(), DeepgramSTTProvider)

    @override_settings(STT_PROVIDER="")
    def test_empty_provider_raises(self):
        with self.assertRaises(ValueError):
            get_stt_provider()
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.STTFactoryTests`

- [x] D2. Create the package + base + factory:
  file: `meet_bot/bots/stt/__init__.py`
```python
from django.conf import settings
from bots.stt.base import STTProvider
from bots.stt.deepgram import DeepgramSTTProvider
from bots.stt.whisper import WhisperSTTProvider

_PROVIDERS: dict[str, type[STTProvider]] = {
    "deepgram": DeepgramSTTProvider,
    "whisper": WhisperSTTProvider,
}


def get_stt_provider() -> STTProvider:
    name = settings.STT_PROVIDER
    try:
        return _PROVIDERS[name]()
    except KeyError:
        raise ValueError(f"Unknown/empty STT_PROVIDER: {name!r}. Known: {sorted(_PROVIDERS)}")
```
  file: `meet_bot/bots/stt/base.py`
```python
from abc import ABC, abstractmethod


class STTProvider(ABC):
    """Transcribe a chunk of WAV audio into transcript segments.

    Returns a list of {"speaker": str|None, "text": str, "start_ms": int, "duration_ms": int},
    with times RELATIVE to the start of this chunk. May return [] for silence.
    """

    @abstractmethod
    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        ...
```
  (`deepgram.py`/`whisper.py` come next; D2's factory imports them, so create the two files in
  Phase E/F before re-running — or create empty stub classes now and fill them in E/F.)
  Verify (must PASS after E2 + F2): `venv/bin/python meet_bot/manage.py test bots.test_stt.STTFactoryTests`

## Phase E — `DeepgramSTTProvider` (test-first, mocked HTTP)

- [x] E1. Write the failing test (mock `httpx.post`; parse a Deepgram-shaped response into
  segments):
  file: `meet_bot/bots/test_stt.py` (add a class)
```python
from unittest import mock
from bots.stt.deepgram import DeepgramSTTProvider


class DeepgramSTTTests(SimpleTestCase):
    def test_parses_transcript_from_response(self):
        fake_json = {"results": {"channels": [{"alternatives": [{"transcript": "hello world"}]}]}}
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value=fake_json))
        with mock.patch("bots.stt.deepgram.httpx.post", return_value=resp):
            segs = DeepgramSTTProvider().transcribe(b"RIFF....wav")
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["text"], "hello world")

    def test_empty_transcript_returns_no_segments(self):
        fake_json = {"results": {"channels": [{"alternatives": [{"transcript": ""}]}]}}
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value=fake_json))
        with mock.patch("bots.stt.deepgram.httpx.post", return_value=resp):
            self.assertEqual(DeepgramSTTProvider().transcribe(b"x"), [])
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.DeepgramSTTTests`

- [x] E2. Implement it (send WAV bytes to `/v1/listen`; confirm exact params against Deepgram
  docs on the first live call):
  file: `meet_bot/bots/stt/deepgram.py`
```python
import httpx
from django.conf import settings
from bots.stt.base import STTProvider


class DeepgramSTTProvider(STTProvider):
    def __init__(self) -> None:
        self._key = settings.DEEPGRAM_API_KEY
        self._model = settings.DEEPGRAM_STT_MODEL

    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        url = f"https://api.deepgram.com/v1/listen?model={self._model}&punctuate=true"
        resp = httpx.post(
            url,
            headers={"Authorization": f"Token {self._key}", "Content-Type": "audio/wav"},
            content=wav_bytes,
            timeout=30,
        )
        resp.raise_for_status()
        alt = resp.json()["results"]["channels"][0]["alternatives"][0]
        text = (alt.get("transcript") or "").strip()
        if not text:
            return []
        return [{"speaker": None, "text": text, "start_ms": 0, "duration_ms": 0}]
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_stt.DeepgramSTTTests`

## Phase F — `WhisperSTTProvider` (OpenAI, test-first, mocked HTTP)

- [x] F1. Write the failing test:
  file: `meet_bot/bots/test_stt.py` (add a class)
```python
from bots.stt.whisper import WhisperSTTProvider


class WhisperSTTTests(SimpleTestCase):
    def test_parses_text_from_response(self):
        resp = mock.Mock(status_code=200, json=mock.Mock(return_value={"text": "good morning"}))
        with mock.patch("bots.stt.whisper.httpx.post", return_value=resp):
            segs = WhisperSTTProvider().transcribe(b"RIFF....wav")
        self.assertEqual(segs, [{"speaker": None, "text": "good morning", "start_ms": 0, "duration_ms": 0}])
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.WhisperSTTTests`

- [x] F2. Implement it (OpenAI `/v1/audio/transcriptions`, multipart file upload):
  file: `meet_bot/bots/stt/whisper.py`
```python
import httpx
from django.conf import settings
from bots.stt.base import STTProvider


class WhisperSTTProvider(STTProvider):
    URL = "https://api.openai.com/v1/audio/transcriptions"

    def __init__(self) -> None:
        self._key = settings.OPENAI_API_KEY
        self._model = settings.WHISPER_MODEL

    def transcribe(self, wav_bytes: bytes) -> list[dict]:
        resp = httpx.post(
            self.URL,
            headers={"Authorization": f"Bearer {self._key}"},
            files={"file": ("audio.wav", wav_bytes, "audio/wav")},
            data={"model": self._model},
            timeout=60,
        )
        resp.raise_for_status()
        text = (resp.json().get("text") or "").strip()
        if not text:
            return []
        return [{"speaker": None, "text": text, "start_ms": 0, "duration_ms": 0}]
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_stt.WhisperSTTTests`
  Also re-run D1 now that both backends exist:
  `venv/bin/python meet_bot/manage.py test bots.test_stt.STTFactoryTests`

## Phase G — Save STT segments into `Utterance` (test-first)

- [x] G1. Write the failing test: segments become `Utterance` rows with the right source, absolute
  timestamps, and unique `source_uuid`s (no duplicates on repeat):
  file: `meet_bot/bots/test_stt.py` (add a class)
```python
from bots.stt.save import save_stt_segments
from bots.models import Utterance, Meeting


class SaveSttSegmentsTests(TestCase):
    def test_segments_become_utterances(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/g")
        segs = [{"speaker": None, "text": "hello", "start_ms": 0, "duration_ms": 500}]
        save_stt_segments(m, segs, provider="deepgram", chunk_start_ms=10_000)
        u = Utterance.objects.get(meeting=m)
        self.assertEqual(u.text, "hello")
        self.assertEqual(u.source, Utterance.Source.DEEPGRAM)
        self.assertEqual(u.timestamp_ms, 10_000)         # chunk_start_ms + seg start_ms
        # calling again for the SAME chunk must not create duplicates:
        save_stt_segments(m, segs, provider="deepgram", chunk_start_ms=10_000)
        self.assertEqual(Utterance.objects.filter(meeting=m).count(), 1)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_stt.SaveSttSegmentsTests`

- [x] G2. Implement the save helper (maps provider name → `Utterance.Source`, builds a stable
  unique `source_uuid`, reuses `TranscriptStore`):
  file: `meet_bot/bots/stt/save.py`
```python
from bots.bot_controller.transcript_store import TranscriptStore
from bots.models import Meeting, Utterance

_SOURCE = {"deepgram": Utterance.Source.DEEPGRAM, "whisper": Utterance.Source.WHISPER}


def save_stt_segments(meeting: Meeting, segments: list[dict], *, provider: str,
                      chunk_start_ms: int) -> None:
    store = TranscriptStore(meeting)
    source = _SOURCE.get(provider, Utterance.Source.CLOSED_CAPTION)
    for i, seg in enumerate(segments):
        if not (seg.get("text") or "").strip():
            continue
        store.save_utterance({
            "device_id": seg.get("speaker") or "stt",
            "full_name": seg.get("speaker"),
            "text": seg["text"],
            "timestamp_ms": chunk_start_ms + seg.get("start_ms", 0),
            "duration_ms": seg.get("duration_ms", 0),
            "is_final": True,
            "source": source,
            # stable + unique per (chunk, segment): re-running the same chunk upserts, never dupes
            "source_uuid": f"stt-{provider}-{chunk_start_ms}-{i}",
        })
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_stt.SaveSttSegmentsTests`

## Phase H — Capture meeting audio + run the STT loop when captions fail  ⚠️ EXPERIMENTAL SPIKE

Everything above is unit-tested and done. This phase touches real PulseAudio + Chrome audio and
CANNOT be fully unit-tested — expect to iterate on the container. Do it as a spike.

- [~] H1. Un-mute Chrome and route its output to a DEDICATED capture sink, ONLY when STT is
  configured (leave the default muted path untouched otherwise, so P13–P19 behavior is
  unchanged). In `meet_bot/bots/google_meet/google_meet_adapter.py`, make the `--mute-audio`
  argument conditional and point Chrome at a capture sink via the `PULSE_SINK` env var. Sketch
  (adapt to how `start()` builds options / launches Chrome):
```python
    # P20: when STT fallback is enabled we NEED the meeting audio, so don't mute, and send
    # Chrome's playback to a dedicated sink (NOT the talk-in mic sink, or we'd echo).
    from django.conf import settings
    if not settings.STT_PROVIDER:
        options.add_argument("--mute-audio")
    else:
        os.environ["PULSE_SINK"] = f"meeting_audio_{self.display_name}"  # created in H2
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_google_meet_adapter` still passes
  (the mocked adapter tests don't launch real Chrome).

- [ ] H2. Create the dedicated capture sink before Chrome starts (a second `module-null-sink`,
  separate from the talk-in `vmic_*` sink). Add a small helper in
  `meet_bot/bots/live/` (or reuse `AudioInjector`'s pattern) that runs:
  `pactl load-module module-null-sink sink_name=meeting_audio_<name> sink_properties=device.description=meeting_audio`
  and unloads it on cleanup. Its `.monitor` (`meeting_audio_<name>.monitor`) is what we record.
  Verify (live, in container, while STT enabled + a bot running):
  `docker compose exec app pactl list sinks short | grep meeting_audio` shows the sink.

- [ ] H3. Add a chunked capture→transcribe→save loop, used ONLY as the captions fallback. In
  `meet_bot/bots/bot_controller/bot_controller.py` `_transcribe()`, capture the `enable_captions()`
  return and branch:
```python
        captions_on = adapter.enable_captions()
        if not captions_on and settings.STT_PROVIDER:
            self._run_stt_loop(adapter, deadline)      # new method, below
            return
        # ... existing caption-reading loop unchanged ...
```
  New method sketch (record N-second WAV chunks off the capture sink's monitor with `parec`, wrap
  to WAV, transcribe, save):
```python
    def _run_stt_loop(self, adapter, deadline) -> None:
        import time, subprocess
        from django.conf import settings
        from bots.stt import get_stt_provider
        from bots.stt.save import save_stt_segments
        provider_name = settings.STT_PROVIDER
        provider = get_stt_provider()
        monitor = f"meeting_audio_{self.bot.name}.monitor"
        secs = settings.STT_CHUNK_SECONDS
        while adapter.is_in_meeting() and time.time() < deadline:
            self._heartbeat()
            chunk_start_ms = int(time.time() * 1000)
            # Record `secs` seconds of the meeting audio as a WAV (adjust flags for your PA setup):
            wav = subprocess.run(
                ["parec", f"--device={monitor}", "--format=s16le", "--rate=16000",
                 "--channels=1", "--file-format=wav", f"--latency-msec=100"],
                capture_output=True, timeout=secs + 5,
            ).stdout   # NOTE: parec streams; in practice use `timeout {secs} parec ... > chunk.wav`
            try:
                segments = provider.transcribe(wav)
                save_stt_segments(self.meeting, segments,
                                  provider=provider_name, chunk_start_ms=chunk_start_ms)
            except Exception:
                logger.exception("STT chunk failed; skipping")
```
  ⚠️ The `parec` invocation above is a STARTING POINT — `parec` streams continuously, so you'll
  likely capture with `timeout {secs}s parec --device={monitor} --file-format=wav > /tmp/chunk.wav`
  (a shell) and read the file, or use `ffmpeg -f pulse -i {monitor} -t {secs} -f wav pipe:1`.
  Get ONE chunk recording cleanly (H4) before wiring the loop.
  Verify (unit-level): a test that patches `get_stt_provider`, `save_stt_segments`, and the audio
  capture, then asserts `_run_stt_loop` calls transcribe→save per chunk. (Mock the subprocess;
  don't record real audio in tests.)

- [ ] H4. LIVE spike — prove ONE chunk works before trusting the loop. With STT enabled and a bot
  in a real meeting where someone is talking, record 8s of the capture sink and transcribe it by
  hand inside the container:
  `docker compose exec app sh -c 'timeout 8 parec --device=meeting_audio_<name>.monitor --file-format=wav > /tmp/chunk.wav; ls -l /tmp/chunk.wav'`
  then feed it to the provider:
  `docker compose exec app python3 meet_bot/manage.py shell -c "from bots.stt import get_stt_provider; print(get_stt_provider().transcribe(open('/tmp/chunk.wav','rb').read()))"`
  Verify: it prints the spoken words. If `/tmp/chunk.wav` is silent/empty, the audio ISN'T
  reaching the capture sink — fix H1/H2 (Chrome still muted, wrong `PULSE_SINK`, or sink not
  created) BEFORE touching the loop. This is the make-or-break check for the whole phase.

## Phase I — Full offline verification

- [ ] I1. Whole suite + system check green (confirms Phases A–G and the H unit tests; no real API
  or audio device touched):
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase J — LIVE milestone: captions off → the bot still transcribes

- [ ] J1. Set real keys + `STT_PROVIDER=deepgram` (or `whisper`) in `.env`; rebuild if Docker:
  `docker compose up -d --build app`.
- [ ] J2. Join a meeting where Meet captions are unavailable/blocked (so `enable_captions()`
  returns `False`), admit the bot, and speak a few sentences.
  Verify: `GET /api/meetings/<id>/transcript/` fills with your words, and the rows carry the STT
  source — `docker compose exec app sh -c "sqlite3 meet_bot/db.sqlite3 \"SELECT source, substr(text,1,40) FROM bots_utterance ORDER BY id DESC LIMIT 10;\""` shows `deepgram`/`whisper` rows (or check Postgres if that's your DB). No duplication (P6.6 unaffected — STT `source_uuid`s are unique per chunk).
- [ ] J3. When I1 is green and J2 shows STT-sourced rows, P20's acceptance is met — leave the
  `[x]` mark to your normal workflow.md close-out.

---

## One deviation / honest caveat you should know about
- Phases A–G are the solid, tested, reusable core and can be merged on their own. Phase H is an
  **audio-capture spike**: the exact `parec`/`ffmpeg` capture command and the Chrome→sink routing
  (`--mute-audio` removal + `PULSE_SINK`) need live tuning on the container — H4 is the gate that
  proves audio actually reaches the capture sink before you trust the loop. I did not pretend
  this is a mechanical copy-paste; treat it as experimental.
- We use **chunked batch STT** (record → POST → text), not streaming websockets — simpler and
  good enough for a fallback; real-time streaming STT is a future optimization.
- Deepgram `/v1/listen` and OpenAI `/v1/audio/transcriptions` request shapes are from their docs
  and are only truly exercised at J2 — the mocked tests prove our PARSING, not the live endpoints;
  confirm exact params/response keys against the providers' current docs if a live call errors.
