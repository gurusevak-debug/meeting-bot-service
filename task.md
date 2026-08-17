c# task.md — Add Cygnus workflow as an AI response provider

Add a new AI response backend, **Cygnus**, alongside the existing Gemini one. Cygnus keeps the
conversation history on its own server (keyed by a session id) and runs its own workflow (tools,
knowledge base, user info), so we send it ONLY the latest message — not the whole transcript —
and it streams back the reply. Selecting it is a one-line config change (`AI_RESPONSE_PROVIDER=cygnus`).

Follow steps top-to-bottom. Legend: `[ ]` todo, `[~]` doing, `[x]` verified done. Run from the
repo root (`/home/auriga/working_area/meet-bot`) with `venv/bin/python meet_bot/manage.py ...`.

## Scope guardrails
- IN scope: a `CygnusResponseProvider` behind the existing P13 `AIResponseProvider` abstraction;
  the small change to pass a per-meeting `session_id` down to the provider; config; tests.
- OUT of scope: TTS/turn-taking/orchestration (P14–P19, untouched — Cygnus is just another AI
  reply source reached through the same `generate_reply(...)` call); ripping out the P18
  `system_prompt` feature (with Cygnus it's simply unused on normal turns — see the note in
  Design); a token auto-refresh/login flow (flagged as a follow-up).

## Security first (do this before anything)
- The Bearer token + cookie shared for this task are SECRETS. Put real values ONLY in `.env`
  (git-ignored). `.env.example` gets placeholders. Never commit them.
- Rotate the token that was pasted into chat — treat it as compromised.
- The token is a JWT that EXPIRES. When it does, Cygnus returns 401, `generate_reply` raises, and
  `AIResponder`'s existing `try/except` swallows it → the bot silently stops replying. Phase F
  adds a log line so this is visible; a real token-refresh flow is a future task.

## What already exists (quoted from the real files)
- `meet_bot/bots/ai/base.py`:
  ```python
  class AIResponseProvider(ABC):
      @abstractmethod
      def _stream_reply(self, context: list[dict]) -> Iterable[str]: ...
      def generate_reply(self, context: list[dict]) -> str:
          return "".join(chunk for chunk in self._stream_reply(context))
  ```
- `meet_bot/bots/ai/__init__.py` — a registry `_PROVIDER = {"gemini": GeminiResponseProvider}`
  and `get_response_provider()` that reads `settings.AI_RESPONSE_PROVIDER` (default `"gemini"`).
- `meet_bot/bots/ai/gemini.py` — `GeminiResponseProvider._stream_reply(self, context)` (no
  session param yet).
- `meet_bot/bots/ai/context.py` — `build_context(meeting)` returns `[{"speaker","text"}, ...]`
  OLDEST-first, so **the LAST item is the most recent utterance** — that's the "latest message"
  we send to Cygnus.
- `meet_bot/bots/bot_controller/ai_responder.py` — calls `get_response_provider().generate_reply(context)`
  in TWO places: `run_once` (line ~54) and `_open_if_configured` (line ~102). `self.meeting`
  is available there (its `object_id`, e.g. `mtg_ABC...`, is a stable per-meeting id).
- `httpx==0.28.1` is already pinned (used by the P19 TTS backends) — Cygnus reuses it.

## Design (decided — implement as-is)
- Cygnus needs a stable, unique session id per conversation. We use `meeting.object_id`. To pass
  it without breaking other providers, add an OPTIONAL `session_id=None` argument to
  `_stream_reply`/`generate_reply`. Gemini ignores it; Cygnus uses it. Backward-compatible.
- `CygnusResponseProvider._stream_reply` sends ONLY `context[-1]["text"]` (the latest message),
  POSTs with streaming, and yields each `text_response` value from the NDJSON stream. Because it
  ignores earlier context, the P18 `system_prompt` (prepended at index 0) is naturally NOT sent
  on normal turns — Cygnus's own workflow drives behavior, which is exactly what you want. (On
  the proactive-opening path, `context` is just `[{"speaker":"system","text":prompt}]`, so the
  prompt IS sent as the opening message — fine; leave `system_prompt` empty when using Cygnus if
  you'd rather it greet purely from its workflow.)

---

## Phase A — Config

- [x] A1. Add placeholders to `.env.example` (NO real secrets here):
  file: `.env.example`
```
# ---- Cygnus workflow AI provider ----
# Set AI_RESPONSE_PROVIDER=cygnus to use it instead of gemini.
CYGNUS_BASE_URL=https://api.cygnusalpha.one
CYGNUS_WORKFLOW=guru-sevak-workflow
CYGNUS_MOBILE_NUMBER=919887221100
CYGNUS_AUTH_TOKEN=
CYGNUS_COOKIE=
```
  Verify: `grep -n "CYGNUS_" .env.example`

- [x] A2. Put the REAL token/cookie in `.env` only (git-ignored), and select the provider there:
  file: `.env`
```
AI_RESPONSE_PROVIDER=cygnus
CYGNUS_AUTH_TOKEN=<paste-the-real-Bearer-token-here>
CYGNUS_COOKIE=<paste-the-real-Cookie-header-here-or-leave-blank>
```
  Verify: `grep -n "AI_RESPONSE_PROVIDER\|CYGNUS_AUTH_TOKEN" .env` (do NOT print the token in
  shared logs).

- [x] A3. Read the settings in Django (next to `AI_RESPONSE_PROVIDER`):
  file: `meet_bot/meet_bot/settings.py`
```python
# ---- Cygnus workflow AI provider ----
CYGNUS_BASE_URL = env("CYGNUS_BASE_URL", default="https://api.cygnusalpha.one")
CYGNUS_WORKFLOW = env("CYGNUS_WORKFLOW", default="guru-sevak-workflow")
CYGNUS_MOBILE_NUMBER = env("CYGNUS_MOBILE_NUMBER", default="")
CYGNUS_AUTH_TOKEN = env("CYGNUS_AUTH_TOKEN", default="")
CYGNUS_COOKIE = env("CYGNUS_COOKIE", default="")
```
  Verify: `venv/bin/python meet_bot/manage.py shell -c "from django.conf import settings; print(settings.CYGNUS_BASE_URL, settings.CYGNUS_WORKFLOW, repr(settings.CYGNUS_MOBILE_NUMBER))"`

## Phase B — Pass a `session_id` through the AI abstraction (test-first)

- [x] B1. Write the failing test that `generate_reply` forwards `session_id` to `_stream_reply`:
  file: `meet_bot/bots/test_cygnus.py` (new)
```python
from django.test import SimpleTestCase
from bots.ai.base import AIResponseProvider


class _Echo(AIResponseProvider):
    def _stream_reply(self, context, session_id=None):
        yield f"session={session_id}"


class SessionIdPlumbingTests(SimpleTestCase):
    def test_generate_reply_forwards_session_id(self):
        self.assertEqual(_Echo().generate_reply([], session_id="mtg_42"), "session=mtg_42")
```
  Verify (must FAIL — base doesn't accept `session_id` yet):
  `venv/bin/python meet_bot/manage.py test bots.test_cygnus.SessionIdPlumbingTests`

- [x] B2. Add the optional `session_id` to the base abstraction:
  file: `meet_bot/bots/ai/base.py` (replace the two method signatures)
```python
    @abstractmethod
    def _stream_reply(self, context: list[dict], session_id: str | None = None) -> Iterable[str]:
        ...

    def generate_reply(self, context: list[dict], session_id: str | None = None) -> str:
        return "".join(chunk for chunk in self._stream_reply(context, session_id=session_id))
```
- [x] B3. Update the existing Gemini backend to accept (and ignore) it:
  file: `meet_bot/bots/ai/gemini.py` (change the `_stream_reply` signature line only)
```python
    def _stream_reply(self, context: list[dict], session_id: str | None = None) -> Iterable[str]:
```
- [x] B4. Update the two call sites to pass the meeting's id as the session:
  file: `meet_bot/bots/bot_controller/ai_responder.py` (both `generate_reply(context)` calls —
  in `run_once` and `_open_if_configured`)
```python
            reply = get_response_provider().generate_reply(context, session_id=self.meeting.object_id)
```
- [x] B5. If the existing AI tests define a fake provider with `_stream_reply(self, context)`,
  add `session_id=None` to it so it matches the new signature:
  file: `meet_bot/bots/test_ai_provider.py` (the `_FakeProvider._stream_reply` line)
```python
    def _stream_reply(self, context, session_id=None):
```
  Verify (must PASS — B1 test + all existing AI tests):
  `venv/bin/python meet_bot/manage.py test bots.test_cygnus.SessionIdPlumbingTests bots.test_ai_provider`

## Phase C — The Cygnus provider (test-first, mocked streaming)

- [x] C1. Write the failing tests. They (1) parse `text_response` out of the NDJSON stream and
  (2) prove ONLY the latest message + the session id are sent:
  file: `meet_bot/bots/test_cygnus.py` (add a class)
```python
from unittest import mock
from django.test import override_settings
from bots.ai.cygnus import CygnusResponseProvider


class _FakeStream:
    """Stands in for httpx's streaming response context manager."""
    def __init__(self, lines): self._lines = lines
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def raise_for_status(self): pass
    def iter_lines(self): return iter(self._lines)


SAMPLE = [
    '{"node_start": {"name": "__start__"}}',
    '',
    '{"node_start": {"name": "guru-sevak-helper-1782454873"}}',
    '{"text_response": "Hello! How can I help you today?"}',
    '{"node_end": {"name": "guru-sevak-helper-1782454873"}}',
    '',
    '{"node_end": {"name": "__end__"}}',
]


@override_settings(CYGNUS_MOBILE_NUMBER="919887221100", CYGNUS_AUTH_TOKEN="tok", CYGNUS_COOKIE="")
class CygnusProviderTests(SimpleTestCase):
    def test_extracts_text_response_from_stream(self):
        with mock.patch("bots.ai.cygnus.httpx.stream", return_value=_FakeStream(SAMPLE)):
            reply = CygnusResponseProvider().generate_reply(
                [{"speaker": "Alice", "text": "old"}, {"speaker": "Bob", "text": "Hi there"}],
                session_id="mtg_1",
            )
        self.assertEqual(reply, "Hello! How can I help you today?")

    def test_sends_only_latest_message_and_session(self):
        with mock.patch("bots.ai.cygnus.httpx.stream", return_value=_FakeStream(SAMPLE)) as m:
            CygnusResponseProvider().generate_reply(
                [{"speaker": "Alice", "text": "old"}, {"speaker": "Bob", "text": "Hi there"}],
                session_id="mtg_1",
            )
        sent = m.call_args.kwargs["json"]
        self.assertEqual(sent["message"]["text"], "Hi there")   # ONLY the latest, not "old"
        self.assertEqual(sent["session_id"], "mtg_1")
        self.assertEqual(sent["client_session_id"], "mtg_1")
```
  Verify (must FAIL — module doesn't exist): `venv/bin/python meet_bot/manage.py test bots.test_cygnus.CygnusProviderTests`

- [x] C2. Implement the provider:
  file: `meet_bot/bots/ai/cygnus.py` (new)
```python
import json
import logging
import httpx
from django.conf import settings
from bots.ai.base import AIResponseProvider

logger = logging.getLogger(__name__)


class CygnusResponseProvider(AIResponseProvider):
    """AI replies from a Cygnus workflow. Cygnus keeps history server-side per session_id,
    so we send only the LATEST message and stream back the reply's text_response chunks."""

    def _stream_reply(self, context: list[dict], session_id: str | None = None):
        message_text = context[-1]["text"] if context else ""
        session = session_id or "meet-bot"
        url = (f"{settings.CYGNUS_BASE_URL.rstrip('/')}"
               f"/api/v1/api-controller/invoke-service/{settings.CYGNUS_WORKFLOW}/")
        payload = {
            "mobile_number": settings.CYGNUS_MOBILE_NUMBER,
            "session_id": session,
            "client_session_id": session,
            "message": {
                "text": message_text,
                "media": [],
                "media_url": [],
                "metadata": {"language": "en", "timezone": "Asia/Calcutta"},
            },
        }
        headers = {
            "Authorization": f"Bearer {settings.CYGNUS_AUTH_TOKEN}",
            "Content-Type": "application/json",
        }
        if settings.CYGNUS_COOKIE:
            headers["Cookie"] = settings.CYGNUS_COOKIE

        with httpx.stream("POST", url, headers=headers, json=payload, timeout=60) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():        # Cygnus streams one JSON object per line
                line = (line or "").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue                       # ignore any non-JSON keepalive lines
                if "text_response" in obj:
                    yield obj["text_response"]
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_cygnus.CygnusProviderTests`

## Phase D — Register + select Cygnus (test-first)

- [x] D1. Write the failing test:
  file: `meet_bot/bots/test_cygnus.py` (add a class)
```python
from bots.ai import get_response_provider
from bots.ai.cygnus import CygnusResponseProvider


class ProviderSelectionTests(SimpleTestCase):
    @override_settings(AI_RESPONSE_PROVIDER="cygnus")
    def test_returns_cygnus_when_configured(self):
        self.assertIsInstance(get_response_provider(), CygnusResponseProvider)
```
  Verify (must FAIL): `venv/bin/python meet_bot/manage.py test bots.test_cygnus.ProviderSelectionTests`

- [x] D2. Register it in the AI factory:
  file: `meet_bot/bots/ai/__init__.py`
```python
from django.conf import settings
from bots.ai.base import AIResponseProvider
from bots.ai.gemini import GeminiResponseProvider
from bots.ai.cygnus import CygnusResponseProvider


_PROVIDER: dict[str, type[AIResponseProvider]] = {
    "gemini": GeminiResponseProvider,
    "cygnus": CygnusResponseProvider,
}


def get_response_provider() -> AIResponseProvider:
    name = settings.AI_RESPONSE_PROVIDER
    try:
        provider_cls = _PROVIDER[name]
    except KeyError:
        raise ValueError(f"Unknown AI Response PROVIDER: {name!r}.")
    return provider_cls()
```
  Verify (must PASS): `venv/bin/python meet_bot/manage.py test bots.test_cygnus.ProviderSelectionTests`

## Phase E — Full offline verification

- [x] E1. Whole suite + system check green (no real Cygnus call is made — all mocked):
  Verify: `venv/bin/python meet_bot/manage.py test bots && venv/bin/python meet_bot/manage.py check`

## Phase F — (Optional but recommended) make an auth/expiry failure visible

Because a raised error from `generate_reply` is swallowed silently by `AIResponder`, add one
log line so an expired/invalid Cygnus token is diagnosable instead of a mystery mute.
- [~] F1. In `bots/ai/cygnus.py`, wrap the request so a non-2xx logs clearly, then re-raise
  (so `AIResponder` still stays silent for that turn, but you can see WHY in the bot log):
```python
        with httpx.stream("POST", url, headers=headers, json=payload, timeout=60) as resp:
            if resp.status_code >= 400:
                resp.read()
                logger.warning("Cygnus %s for session %s (token expired/invalid?): %s",
                               resp.status_code, session, resp.text[:200])
                resp.raise_for_status()
            for line in resp.iter_lines():
                ...
```
  Verify: `venv/bin/python meet_bot/manage.py test bots.test_cygnus` (still green; the sample
  stream returns 200 so this branch isn't hit in tests).

## Phase G — LIVE milestone

- [ ] G1. With `AI_RESPONSE_PROVIDER=cygnus` and a real, unexpired `CYGNUS_AUTH_TOKEN` in `.env`,
  first prove the provider works from a shell (no meeting needed):
  `venv/bin/python meet_bot/manage.py shell -c "from bots.ai import get_response_provider; print(get_response_provider().generate_reply([{'speaker':'You','text':'Hello there'}], session_id='session-guru'))"`
  Verify: it prints a real Cygnus reply (e.g. a greeting). If it errors 401, the token is expired
  — get a fresh one. If it hangs, check `CYGNUS_BASE_URL`/network.
- [ ] G2. Rebuild if Docker (`docker compose up -d --build app`), start a `can_speak=true` bot,
  admit it, and speak.
  Verify (BY EAR): the bot replies using Cygnus (its workflow answers). Because Cygnus keeps
  history by `session_id` (= the meeting's `object_id`), follow-up questions have context WITHOUT
  us resending the transcript. Check the bot log for no `AI turn failed` errors.
- [ ] G3. When E1 is green and G1/G2 work, the Cygnus provider is done. Switch back to Gemini any
  time with `AI_RESPONSE_PROVIDER=gemini` — no code change.

---

## Notes / honest caveats
- **Token expiry is the most likely real-world failure.** The env token is a JWT that expires;
  when it does you get 401 → (Phase F makes it visible) → bot silently stops replying until you
  refresh the token. A proper token-refresh/login flow against the Cygnus SSO is a sensible
  follow-up task; this task just reads a static token from env.
- **`system_prompt` (P18) with Cygnus:** on normal turns Cygnus only receives the latest message,
  so a configured `system_prompt` is effectively ignored (Cygnus's own workflow governs behavior)
  — which matches "replace the system prompt." If you want Cygnus to open the meeting proactively,
  either set a short `system_prompt` (it's sent as the first message) or rely on a human speaking
  first; deeper opening behavior is P18's concern, not this task.
- **Streaming shape assumption:** the parser treats each non-empty line as one JSON object and
  keeps every `text_response` value (joined in order). That matches the sample you provided; if
  Cygnus ever splits a reply across multiple `text_response` chunks, they'll be concatenated
  correctly. Confirm against the live stream at G1.
- **`metadata`** was trimmed to `language`/`timezone` (the `device_type`/`browser`/`location`
  fields in your example aren't meaningful for a meeting bot). Add them back in `cygnus.py` if
  the workflow actually requires them.
