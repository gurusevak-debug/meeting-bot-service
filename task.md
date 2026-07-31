# task.md — P19: TTS provider fallback chain (resilient speaking; Gemini → OpenAI → Deepgram)

Expands **P19** in `ALL_TASKS.md`. Make the bot's voice survive one provider failing (e.g.
Gemini's daily quota) by transparently falling through to another provider — with ZERO changes
to `ai_responder.py`. Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing, `[x]` verified
done. Run from repo root with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails (read once)
- IN scope: `TTSTransientError`/`TTSFatalError` + a shared status→error mapper in
  `bots/tts/base.py`; `FallbackTTSProvider`; `OpenAITTSProvider` + `DeepgramTTSProvider`;
  registering them and branching `get_tts_provider()`; config; one log line per hop / per
  speaker; tests.
- OUT of scope: the fallback **STT** provider (that's the separate task P20, an entirely
  different file tree); changing `TTS_PROVIDER`'s default away from `gemini`; ANY change to
  `ai_responder.py` (the whole point is it needs none); voice-quality tuning across providers
  beyond "returns a WAV `play_wav_into_meeting` can play".

## What already exists (quoted from files opened now)
- `meet_bot/bots/tts/base.py` — `TTSProvider(ABC)` with `synthesize(self, text: str) -> bytes`,
  plus `pcm_to_wav(pcm, *, rate=24000, channels=1, sample_width=2) -> bytes`.
- `meet_bot/bots/tts/gemini.py` — `GeminiTTSProvider` uses the **`google-genai` SDK**
  (`from google import genai`) and returns `pcm_to_wav(...)`. (Its own SDK is NOT reusable for
  OpenAI/Deepgram — hence the HTTP-client decision below.)
- `meet_bot/bots/tts/__init__.py` — exactly:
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
- `meet_bot/bots/bot_controller/ai_responder.py` — BOTH speak paths funnel through one
  `get_tts_provider().synthesize(reply)` call, each already wrapped so a raised exception is
  swallowed (logs, stays silent, thread survives):
  - `run_once`: `... wav = get_tts_provider().synthesize(reply); play_wav_into_meeting(...)`
    inside `try: ... except Exception: logger.exception("AI turn failed ...")`.
  - `_open_if_configured` (P18 opening): the same `synthesize`→`play` inside
    `try: ... except Exception: logger.exception("AI opening failed ...")`.
  → Confirmed: a raise from `synthesize()` is handled gracefully, so P19 needs no edits here.
- `meet_bot/bots/test_tts_provider.py` — `TTSProviderSelectionTests` asserts
  `get_tts_provider()` is a `GeminiTTSProvider` when `TTS_PROVIDER="gemini"` and raises on an
  unknown name. These MUST stay green (our branching returns the single primary when no
  fallbacks are configured).
- `meet_bot/bots/tts/playback.py` — `play_wav_into_meeting` shells `paplay`, which auto-detects
  the WAV header, so different providers' sample rates are fine.
- `requirements.txt` — `httpx` is not pinned (it's present transitively via `google-genai`).

## Design (already decided — implement as-is)
- **Error classification uses shared exception types** (provider-agnostic): backends raise
  `TTSTransientError` (worth trying the next provider) or `TTSFatalError` (bad request every
  provider rejects). `FallbackTTSProvider` re-raises `TTSFatalError` immediately, and treats
  ANY other exception (`TTSTransientError` *and* truly-unexpected errors) as transient → try the
  next provider. Rationale for "unexpected = transient": maximize the chance the bot can still
  speak; and if ALL providers fail, `FallbackTTSProvider` still raises, so nothing is permanently
  hidden. We do NOT modify `gemini.py`; its raw SDK errors are "unexpected" → treated transient
  (exactly what we want for a quota-blocked Gemini), and the fatal short-circuit is enforced by
  the classifying OpenAI/Deepgram backends.
- **HTTP client = `httpx` (plain HTTP) for both new backends.** Gemini uses its own SDK (not
  reusable), so there's nothing to "match"; one consistent plain-HTTP approach is simplest and
  lets us map status codes → error types directly.
- **Both new backends return WAV directly** (OpenAI `response_format="wav"`, Deepgram
  `container=wav`), so `pcm_to_wav` is NOT needed for them (Gemini keeps using it, unchanged).
- Config is additive: `TTS_PROVIDER` (default `gemini`) stays the primary; new
  `TTS_FALLBACK_PROVIDERS` (comma-separated, default empty) adds fallbacks. Empty → behave
  exactly as today.

---

## Phase A — Config + dependency

- [x] A1. Document new env vars:
  file: `.env.example`
```
# ---- TTS fallback chain (P19) ----
# Comma-separated providers tried AFTER the primary TTS_PROVIDER, in order. Empty = no fallback.
TTS_FALLBACK_PROVIDERS=openai,deepgram
OPENAI_API_KEY=
OPENAI_TTS_MODEL=gpt-4o-mini-tts
OPENAI_TTS_VOICE=alloy
DEEPGRAM_API_KEY=
DEEPGRAM_TTS_MODEL=aura-2-thalia-en
```
  Verify: `grep -n "TTS_FALLBACK_PROVIDERS\|OPENAI_\|DEEPGRAM_" .env.example`

- [x] A2. Read them in Django (next to the existing TTS settings):
  file: `meet_bot/meet_bot/settings.py`
```python
# ---- TTS fallback chain (P19) ----
TTS_FALLBACK_PROVIDERS = env.list("TTS_FALLBACK_PROVIDERS", default=[])
OPENAI_API_KEY = env("OPENAI_API_KEY", default="")
OPENAI_TTS_MODEL = env("OPENAI_TTS_MODEL", default="gpt-4o-mini-tts")
OPENAI_TTS_VOICE = env("OPENAI_TTS_VOICE", default="alloy")
DEEPGRAM_API_KEY = env("DEEPGRAM_API_KEY", default="")
DEEPGRAM_TTS_MODEL = env("DEEPGRAM_TTS_MODEL", default="aura-2-thalia-en")
```
  Verify: `venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(settings.TTS_FALLBACK_PROVIDERS, settings.OPENAI_TTS_MODEL, settings.DEEPGRAM_TTS_MODEL)"`

- [x] A3. Pin `httpx` (already installed transitively; pin the exact installed version):
  `venv/bin/pip show httpx | grep Version`  → add that version to `requirements.txt`, e.g.
  file: `requirements.txt`
```
httpx==<paste-the-version-pip-show-printed>
```
  Verify: `venv/bin/python -c "import httpx; print('ok', httpx.__version__)"`

## Phase B — Shared error types + `FallbackTTSProvider` (test-first, FAKE providers)

- [x] B1. Write the failing tests for the fallback logic + classification, using FAKE providers
  (no real backend yet):
  file: `meet_bot/bots/test_tts_fallback.py` (new)
```python
from django.test import SimpleTestCase
from bots.tts.base import TTSProvider, TTSTransientError, TTSFatalError
from bots.tts.fallback import FallbackTTSProvider


class _Ok(TTSProvider):
    def __init__(self, tag): self.tag = tag
    def synthesize(self, text): return b"WAV:" + self.tag.encode()

class _Transient(TTSProvider):
    def synthesize(self, text): raise TTSTransientError("429")

class _Fatal(TTSProvider):
    def synthesize(self, text): raise TTSFatalError("400 bad input")

class _Boom(TTSProvider):
    def synthesize(self, text): raise RuntimeError("unexpected")


class FallbackCoreTests(SimpleTestCase):
    def test_first_success_short_circuits(self):
        second = _Ok("b")
        fb = FallbackTTSProvider([("a", _Ok("a")), ("b", second)])
        self.assertEqual(fb.synthesize("hi"), b"WAV:a")   # second never needed

    def test_transient_falls_through_to_next(self):
        fb = FallbackTTSProvider([("a", _Transient()), ("b", _Ok("b"))])
        self.assertEqual(fb.synthesize("hi"), b"WAV:b")

    def test_unexpected_error_is_treated_as_transient(self):
        fb = FallbackTTSProvider([("a", _Boom()), ("b", _Ok("b"))])
        self.assertEqual(fb.synthesize("hi"), b"WAV:b")

    def test_fatal_raises_immediately_without_trying_next(self):
        second = _Ok("b")
        fb = FallbackTTSProvider([("a", _Fatal()), ("b", second)])
        with self.assertRaises(TTSFatalError):
            fb.synthesize("hi")

    def test_all_transient_raises(self):
        fb = FallbackTTSProvider([("a", _Transient()), ("b", _Transient())])
        with self.assertRaises(Exception):
            fb.synthesize("hi")
```
  Verify (must FAIL — modules don't exist): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.FallbackCoreTests`

- [x] B2. Add the shared error types + a status mapper:
  file: `meet_bot/bots/tts/base.py` (append below the existing `TTSProvider` class)
```python
class TTSTransientError(Exception):
    """Provider failed in a way worth trying the NEXT provider (429/5xx/timeout/auth)."""


class TTSFatalError(Exception):
    """The request itself is bad (400/413/422) — every provider rejects it. Don't fall through."""


def raise_tts_http_error(provider: str, status: int, detail: str = "") -> None:
    """Map an HTTP status from a TTS backend to transient vs fatal."""
    if status in (400, 413, 422):
        raise TTSFatalError(f"{provider} bad request {status}: {detail[:200]}")
    raise TTSTransientError(f"{provider} error {status}: {detail[:200]}")
```
- [x] B3. Implement `FallbackTTSProvider`:
  file: `meet_bot/bots/tts/fallback.py` (new)
```python
import logging
from bots.tts.base import TTSProvider, TTSFatalError

logger = logging.getLogger(__name__)


class FallbackTTSProvider(TTSProvider):
    """Try each (name, provider) in order; first success wins; raise if all fail."""

    def __init__(self, providers: list[tuple[str, TTSProvider]]) -> None:
        self._providers = providers

    def synthesize(self, text: str) -> bytes:
        last_error: Exception | None = None
        for name, provider in self._providers:
            try:
                wav = provider.synthesize(text)
                logger.info("TTS: spoke via %s", name)
                return wav
            except TTSFatalError:
                raise                                   # every provider would reject identically
            except Exception as exc:                    # transient OR unexpected -> try next
                logger.warning("TTS: %s failed (%s) -> trying next", name, exc)
                last_error = exc
        raise last_error if last_error else RuntimeError("No TTS providers configured")
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.FallbackCoreTests`

## Phase C — `OpenAITTSProvider` (test-first, mocked HTTP)

- [x] C1. Write the failing tests (mock `httpx.post`; assert WAV on 200, correct error type per
  status):
  file: `meet_bot/bots/test_tts_fallback.py` (add a class)
```python
from unittest import mock
from bots.tts.openai import OpenAITTSProvider


class OpenAIBackendTests(SimpleTestCase):
    def _resp(self, status, content=b"", text=""):
        return mock.Mock(status_code=status, content=content, text=text)

    def test_returns_wav_on_200(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(200, b"RIFFwav")):
            self.assertEqual(OpenAITTSProvider().synthesize("hi"), b"RIFFwav")

    def test_429_is_transient(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(429, text="quota")):
            with self.assertRaises(TTSTransientError):
                OpenAITTSProvider().synthesize("hi")

    def test_400_is_fatal(self):
        with mock.patch("bots.tts.openai.httpx.post", return_value=self._resp(400, text="bad")):
            with self.assertRaises(TTSFatalError):
                OpenAITTSProvider().synthesize("hi")
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.OpenAIBackendTests`

- [x] C2. Implement it:
  file: `meet_bot/bots/tts/openai.py` (new)
```python
import httpx
from django.conf import settings
from bots.tts.base import TTSProvider, TTSTransientError, raise_tts_http_error


class OpenAITTSProvider(TTSProvider):
    URL = "https://api.openai.com/v1/audio/speech"

    def __init__(self) -> None:
        self._key = settings.OPENAI_API_KEY
        self._model = settings.OPENAI_TTS_MODEL
        self._voice = settings.OPENAI_TTS_VOICE

    def synthesize(self, text: str) -> bytes:
        try:
            resp = httpx.post(
                self.URL,
                headers={"Authorization": f"Bearer {self._key}"},
                json={"model": self._model, "voice": self._voice,
                      "input": text, "response_format": "wav"},
                timeout=30,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TTSTransientError(f"openai network error: {exc}")
        if resp.status_code == 200:
            return resp.content
        raise_tts_http_error("openai", resp.status_code, resp.text)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.OpenAIBackendTests`

## Phase D — `DeepgramTTSProvider` (test-first, mocked HTTP)

- [x] D1. Write the failing tests (same shape as OpenAI):
  file: `meet_bot/bots/test_tts_fallback.py` (add a class)
```python
from bots.tts.deepgram import DeepgramTTSProvider


class DeepgramBackendTests(SimpleTestCase):
    def _resp(self, status, content=b"", text=""):
        return mock.Mock(status_code=status, content=content, text=text)

    def test_returns_wav_on_200(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(200, b"RIFFwav")):
            self.assertEqual(DeepgramTTSProvider().synthesize("hi"), b"RIFFwav")

    def test_500_is_transient(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(503, text="down")):
            with self.assertRaises(TTSTransientError):
                DeepgramTTSProvider().synthesize("hi")

    def test_422_is_fatal(self):
        with mock.patch("bots.tts.deepgram.httpx.post", return_value=self._resp(422, text="bad")):
            with self.assertRaises(TTSFatalError):
                DeepgramTTSProvider().synthesize("hi")
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.DeepgramBackendTests`

- [x] D2. Implement it (WAV output via `container=wav`; confirm exact params against Deepgram
  Aura docs if it 4xxs on a real call):
  file: `meet_bot/bots/tts/deepgram.py` (new)
```python
import httpx
from django.conf import settings
from bots.tts.base import TTSProvider, TTSTransientError, raise_tts_http_error


class DeepgramTTSProvider(TTSProvider):
    def __init__(self) -> None:
        self._key = settings.DEEPGRAM_API_KEY
        self._model = settings.DEEPGRAM_TTS_MODEL

    def synthesize(self, text: str) -> bytes:
        url = (
            "https://api.deepgram.com/v1/speak"
            f"?model={self._model}&encoding=linear16&container=wav&sample_rate=24000"
        )
        try:
            resp = httpx.post(
                url,
                headers={"Authorization": f"Token {self._key}"},
                json={"text": text},
                timeout=30,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TTSTransientError(f"deepgram network error: {exc}")
        if resp.status_code == 200:
            return resp.content
        raise_tts_http_error("deepgram", resp.status_code, resp.text)
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.DeepgramBackendTests`

## Phase E — Register + branch `get_tts_provider()` (test-first)

- [x] E1. Write the failing tests: no fallback → single primary (P14 behavior preserved); with
  fallback → a `FallbackTTSProvider` whose chain is in the right order:
  file: `meet_bot/bots/test_tts_fallback.py` (add a class)
```python
from django.test import override_settings
from bots.tts import get_tts_provider
from bots.tts.gemini import GeminiTTSProvider
from bots.tts.fallback import FallbackTTSProvider


class GetProviderBranchingTests(SimpleTestCase):
    @override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=[])
    def test_no_fallback_returns_single_primary(self):
        self.assertIsInstance(get_tts_provider(), GeminiTTSProvider)

    @override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=["openai", "deepgram"])
    def test_fallback_returns_chain_in_order(self):
        provider = get_tts_provider()
        self.assertIsInstance(provider, FallbackTTSProvider)
        self.assertEqual([name for name, _ in provider._providers], ["gemini", "openai", "deepgram"])
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.GetProviderBranchingTests`

- [x] E2. Register the backends and branch the factory:
  file: `meet_bot/bots/tts/__init__.py` (replace the whole file)
```python
from django.conf import settings
from bots.tts.base import TTSProvider
from bots.tts.gemini import GeminiTTSProvider
from bots.tts.openai import OpenAITTSProvider
from bots.tts.deepgram import DeepgramTTSProvider
from bots.tts.fallback import FallbackTTSProvider

_PROVIDERS: dict[str, type[TTSProvider]] = {
    "gemini": GeminiTTSProvider,
    "openai": OpenAITTSProvider,
    "deepgram": DeepgramTTSProvider,
}


def _make(name: str) -> TTSProvider:
    try:
        return _PROVIDERS[name]()
    except KeyError:
        raise ValueError(f"Unknown TTS provider: {name!r}. Known: {sorted(_PROVIDERS)}")


def get_tts_provider() -> TTSProvider:
    primary_name = settings.TTS_PROVIDER
    primary = _make(primary_name)
    fallback_names = settings.TTS_FALLBACK_PROVIDERS
    if not fallback_names:
        return primary                     # unchanged single-provider behavior (P14)
    chain = [(primary_name, primary)] + [(n, _make(n)) for n in fallback_names]
    return FallbackTTSProvider(chain)
```
  Verify (must PASS, and P14's tests too):
  `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.GetProviderBranchingTests bots.test_tts_provider`

## Phase F — Observability log lines (test-first)

- [x] F1. Write the failing test: on a transient-then-success run, the "trying next" and "spoke
  via" lines fire with the right content:
  file: `meet_bot/bots/test_tts_fallback.py` (add a class)
```python
class FallbackLoggingTests(SimpleTestCase):
    def test_logs_hop_and_winner(self):
        fb = FallbackTTSProvider([("gemini", _Transient()), ("openai", _Ok("openai"))])
        with self.assertLogs("bots.tts.fallback", level="INFO") as cm:
            fb.synthesize("hi")
        joined = "\n".join(cm.output)
        self.assertIn("gemini failed", joined)
        self.assertIn("trying next", joined)
        self.assertIn("spoke via openai", joined)
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.FallbackLoggingTests`
  (This should already PASS from Phase B3's logging — if it fails, adjust the log strings in
  `fallback.py` to match, then re-run. It's here to lock the observability behavior in.)

## Phase G — End-to-end through the REAL shared call site (test-first)

This is the test that proves "zero changes needed in `ai_responder.py`": we mock the UNDERLYING
HTTP (Gemini's SDK client + OpenAI's `httpx.post`), NOT `get_tts_provider` itself, and confirm
both `run_once` and `_open_if_configured` still speak when Gemini fails and OpenAI succeeds.

- [x] G1. Write the failing tests:
  file: `meet_bot/bots/test_tts_fallback.py` (add a class)
```python
from django.test import TestCase, override_settings
from bots.models import Meeting
from bots.bot_controller.ai_responder import AIResponder

AR = "bots.bot_controller.ai_responder."
_OPENAI_OK = mock.Mock(status_code=200, content=b"RIFFopenai", text="")


@override_settings(TTS_PROVIDER="gemini", TTS_FALLBACK_PROVIDERS=["openai"])
class EndToEndFallbackTests(TestCase):
    def test_run_once_speaks_via_fallback(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e2e1")
        with mock.patch("bots.tts.gemini.genai.Client", side_effect=RuntimeError("429 quota")), \
             mock.patch("bots.tts.openai.httpx.post", return_value=_OPENAI_OK), \
             mock.patch(AR + "play_wav_into_meeting") as play, \
             mock.patch(AR + "get_response_provider") as get_ai, \
             mock.patch(AR + "turn_boundary_reached", return_value=True), \
             mock.patch(AR + "claim_turn", return_value=True), \
             mock.patch(AR + "build_context", return_value=[{"speaker": "A", "text": "hi"}]):
            get_ai.return_value.generate_reply.return_value = "hello"
            AIResponder(meeting=m, bot_identity="A", bot_display_name="A",
                        audio_injector=mock.Mock()).run_once()
            play.assert_called_once()
            self.assertEqual(play.call_args.args[1], b"RIFFopenai")   # OpenAI's WAV was played

    def test_opening_speaks_via_fallback(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/e2e2")
        with mock.patch("bots.tts.gemini.genai.Client", side_effect=RuntimeError("429 quota")), \
             mock.patch("bots.tts.openai.httpx.post", return_value=_OPENAI_OK), \
             mock.patch(AR + "play_wav_into_meeting") as play, \
             mock.patch(AR + "get_response_provider") as get_ai:
            get_ai.return_value.generate_reply.return_value = "Welcome, everyone."
            AIResponder(meeting=m, bot_identity="A", bot_display_name="A",
                        audio_injector=mock.Mock(),
                        system_prompt="Open the meeting.")._open_if_configured()
            play.assert_called_once()
            self.assertEqual(play.call_args.args[1], b"RIFFopenai")
```
  Both mock the UNDERLYING calls (Gemini's SDK `Client` raises; OpenAI's `httpx.post` returns
  200-WAV) — NOT `get_tts_provider` — so this proves the real chain works through the unchanged
  `ai_responder.py`.
  Verify (must FAIL before E2 wires the chain; must PASS after):
  `venv/bin/python meet_bot/manage.py test bots.test_tts_fallback.EndToEndFallbackTests`

- [x] G2. No implementation step here — this passes once E2 is done (there are NO changes to
  `ai_responder.py`; that's the point). If it fails, the bug is in the fallback wiring, not in
  `ai_responder.py`.

## Phase H — Full offline verification

- [x] H1. Whole suite + system check green (confirms P14 selection tests and all P16/P18 tests
  still pass — nothing in `ai_responder.py` changed):
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase I — LIVE milestone (uses the REAL, currently-exhausted Gemini quota as the proof)

- [x] I1. Put real keys + order in `.env`: `OPENAI_API_KEY=...`, `DEEPGRAM_API_KEY=...`,
  `TTS_FALLBACK_PROVIDERS=openai,deepgram`. Rebuild if Docker: `docker compose up -d --build app`.
- [x] I2. Create a `can_speak=true` bot with NO `system_prompt`, admit it, speak to it:
  `curl -X POST https://localhost/api/bots/join/ -k -H "Authorization: Token YOUR_TOKEN" -H "Content-Type: application/json" -d '{"meeting_url":"https://meet.google.com/your-code","name":"Resilient Bot","can_speak":true,"max_seconds":300}'`
  Verify (BY EAR): it replies even though Gemini is quota-blocked. Confirm the fallback in the
  bot log: `docker compose exec app sh -c 'grep -i "TTS:" /tmp/meetbot_<object_id>.log'` shows
  `gemini failed (... ) -> trying next` then `spoke via openai` (or deepgram).
- [x] I3. Create a `can_speak=true` bot WITH a `system_prompt`, admit it, do NOT speak first:
  Verify (BY EAR): it opens the meeting unprompted despite the Gemini quota — proving P18's
  proactive-opening path also benefits (it uses the same `synthesize()` call site).
- [x] I4. Because I2/I3 now work, they ALSO satisfy P18's own Phase I (I2/I3) that were left
  unchecked purely because of this Gemini-quota block. Go mark those `[x]` in P18's closeout /
  `ALL_TASKS.md` — don't leave P18 dangling.
- [x] I5. When H1 is green and I2/I3 behave, P19's acceptance is met — leave the `[x]` mark to
  your normal workflow.md close-out.

---

## One deviation you should know about
The `pcm_to_wav` step the backlog mentioned "if a provider yields raw PCM" is intentionally NOT
built: both new backends are configured to return WAV directly (OpenAI `response_format="wav"`,
Deepgram `container=wav`), so there is no raw-PCM path to wrap — adding one would be dead code.
Gemini still uses `pcm_to_wav` internally, unchanged. Also, we deliberately do NOT reclassify
Gemini's raw SDK errors into `TTSTransientError`/`TTSFatalError` (we don't touch `gemini.py`):
`FallbackTTSProvider` treats them as transient (fall through), which is the desired behavior for
a quota-blocked Gemini, and the fatal short-circuit is still enforced by the OpenAI/Deepgram
backends that DO classify their errors.
