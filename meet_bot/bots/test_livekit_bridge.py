"""Tests for bots/livekit_bridge: tokens, config, and LiveKitBridge with a fake LiveKit SDK,
a counting fake token source and fake subprocesses (no network, no PulseAudio).

Bridge timing is shrunk through BridgeConfig fields (backoff_base_seconds, stable_seconds,
agent_join_warn_seconds, stats_interval_seconds), so nothing waits for real-world delays.
"""

import asyncio
import itertools
import json
import threading
import time
import types
from unittest import mock

import jwt
from django.test import SimpleTestCase, override_settings
from livekit import rtc as real_rtc

from bots.livekit_bridge import bridge as bridge_module
from bots.livekit_bridge.bridge import FRAME_BYTES, LiveKitBridge
from bots.livekit_bridge.config import BridgeConfig
from bots.livekit_bridge.token_source import LiveKitCredentials, TokenError
from bots.livekit_bridge.tokens import livekit_host, mint_token

SECRET = "s" * 40   # long enough that PyJWT doesn't warn
BOT_ID = "bot_X"
CAPTURE_MONITOR = f"meet_out_{BOT_ID}.monitor"
PLAYBACK_SINK = f"vmic_{BOT_ID}"
SOURCE_URL = "wss://lk.from-source.test"   # differs from BridgeConfig.url on purpose
LOGGER = "bots.livekit_bridge"


def _claims(token: str) -> dict:
    return jwt.decode(token, options={"verify_signature": False})


def _wait_until(predicate, timeout=5.0, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


class TokenTests(SimpleTestCase):
    def test_token_has_room_identity_grants_and_one_hour_ttl(self):
        claims = _claims(mint_token(api_key="k", api_secret=SECRET, room="meet-bot_1",
                                    identity="meetbot-bot_1"))
        self.assertEqual(claims["sub"], "meetbot-bot_1")
        self.assertEqual(claims["iss"], "k")
        video = claims["video"]
        self.assertEqual(video["room"], "meet-bot_1")
        for grant in ("roomJoin", "canPublish", "canSubscribe", "canPublishData",
                      "canUpdateOwnMetadata"):
            self.assertTrue(video[grant], grant)
        self.assertEqual(claims["exp"] - claims["nbf"], 3600)

    def test_no_metadata_without_voice_integration_id(self):
        claims = _claims(mint_token(api_key="k", api_secret=SECRET, room="r", identity="i"))
        self.assertFalse(claims.get("metadata"))

    def test_metadata_carries_voice_integration_id(self):
        claims = _claims(mint_token(api_key="k", api_secret=SECRET, room="r", identity="i",
                                    voice_integration_id="42"))
        self.assertEqual(json.loads(claims["metadata"]), {"voice_integration_id": "42"})

    def test_reserved_identity_is_rejected(self):
        with self.assertRaises(ValueError):
            mint_token(api_key="k", api_secret=SECRET, room="r", identity="human_agent")

    def test_livekit_host_hides_credentials_and_path(self):
        self.assertEqual(livekit_host("wss://user:pw@lk.example.com:7880/x?y=1"), "lk.example.com:7880")


class ConfigTests(SimpleTestCase):
    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.test", LIVEKIT_API_KEY="k",
                       LIVEKIT_API_SECRET=SECRET, VOICE_INTEGRATION_ID=" 7 ",
                       LIVEKIT_EXCLUDED_TRACKS="hold-music, thinking-filler,,",
                       LIVEKIT_PLAYBACK_LATENCY_MS=80, LIVEKIT_SET_CALL_ACTIVE=True)
    def test_from_settings_parses_values(self):
        cfg = BridgeConfig.from_settings()
        self.assertEqual(cfg.problems(), [])
        self.assertEqual(cfg.excluded_tracks, frozenset({"hold-music", "thinking-filler"}))
        self.assertEqual(cfg.voice_integration_id, "7")
        self.assertEqual(cfg.playback_latency_ms, 80)
        self.assertTrue(cfg.set_call_active)

    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="lk.test", LIVEKIT_API_KEY="",
                       LIVEKIT_API_SECRET="")
    def test_problems_list_every_missing_or_invalid_setting(self):
        problems = " | ".join(p.setting for p in BridgeConfig.from_settings().problems())
        for expected in ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"):
            self.assertIn(expected, problems)

    def test_repr_never_contains_secrets(self):
        cfg = BridgeConfig(token_mode="self", url="wss://x", api_key="KEY123", api_secret=SECRET)
        self.assertNotIn("KEY123", repr(cfg))
        self.assertNotIn(SECRET, repr(cfg))


# ---- fakes for the token source, the LiveKit SDK and subprocesses ------------------------

class CountingTokenSource:
    """Counts fetch() calls. `script` holds one entry per call: an Exception to raise, or None
    for success. When the script runs out, every call succeeds (or raises `always_raise`)."""

    def __init__(self, *, room=f"meet-{BOT_ID}", identity=f"meetbot-{BOT_ID}", script=(),
                 always_raise: Exception | None = None):
        self.room = room
        self.identity = identity
        self.script = list(script)
        self.always_raise = always_raise
        self.calls = 0
        self.issued: list[str] = []

    async def fetch(self) -> LiveKitCredentials:
        self.calls += 1
        error = self.script.pop(0) if self.script else self.always_raise
        if error is not None:
            raise error
        token = f"tok-{self.calls}-" + "t" * 24
        self.issued.append(token)
        return LiveKitCredentials(url=SOURCE_URL, token=token, room=self.room,
                                  identity=self.identity)


class StateRecorder:
    """on_state callback; records (state, last_error) from the bridge thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self.events: list[tuple[str, str]] = []

    def __call__(self, state, error=""):
        with self._lock:
            self.events.append((state, error))

    @property
    def states(self) -> list[str]:
        with self._lock:
            return [s for s, _ in self.events]

    def count(self, state) -> int:
        return self.states.count(state)


class FakeRoom:
    instances: list["FakeRoom"] = []
    connect_attempts = 0
    connect_script: list = []          # per attempt: Exception to raise or None
    connect_error: Exception | None = None
    set_attributes_error: Exception | None = None

    def __init__(self):
        self.handlers: dict[str, list] = {}
        self.text_handlers = {}
        self.remote_participants = {}
        self.connected_with = None
        self.disconnected = False
        self.published = []
        set_attrs = mock.AsyncMock(side_effect=FakeRoom.set_attributes_error)
        self.local_participant = types.SimpleNamespace(
            publish_track=self._publish, set_attributes=set_attrs)
        FakeRoom.instances.append(self)

    def on(self, event, callback):
        self.handlers.setdefault(event, []).append(callback)

    def emit(self, event, *args):
        for callback in self.handlers.get(event, []):
            callback(*args)

    def register_text_stream_handler(self, topic, handler):
        self.text_handlers[topic] = handler

    async def connect(self, url, token):
        FakeRoom.connect_attempts += 1
        error = FakeRoom.connect_script.pop(0) if FakeRoom.connect_script else FakeRoom.connect_error
        if error is not None:
            raise error
        self.connected_with = (url, token)

    async def _publish(self, track, options):
        self.published.append(track)
        return types.SimpleNamespace(sid=f"TR_local_{len(FakeRoom.instances)}")

    async def disconnect(self):
        self.disconnected = True


class FakeAudioSource:
    instances: list["FakeAudioSource"] = []

    def __init__(self, sample_rate, num_channels):
        self.sample_rate = sample_rate
        self.num_channels = num_channels
        self.frames = []
        FakeAudioSource.instances.append(self)

    async def capture_frame(self, frame):
        self.frames.append(bytes(frame.data))

    async def aclose(self):
        pass


class FakeRemoteTrack:
    """A subscribed remote audio track. More frames can be pushed while it is playing."""

    def __init__(self, frames=()):
        self.kind = real_rtc.TrackKind.KIND_AUDIO
        self.frames = list(frames)
        self.streams: list["FakeAudioStream"] = []


class FakeAudioStream:
    """Yields the track's frames as they arrive, until closed (like a live track)."""

    def __init__(self, track, sample_rate=48000, num_channels=1):
        self.queue: asyncio.Queue = asyncio.Queue()
        for frame in track.frames:
            self.queue.put_nowait(frame)
        self.closed = False
        track.streams.append(self)

    def __aiter__(self):
        return self

    async def __anext__(self):
        data = await self.queue.get()
        if data is None:
            raise StopAsyncIteration
        return types.SimpleNamespace(frame=types.SimpleNamespace(data=data))

    async def aclose(self):
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(None)


def _create_audio_track(name, source):
    return types.SimpleNamespace(name=name, source=source)


def fake_rtc():
    return types.SimpleNamespace(
        Room=FakeRoom, AudioSource=FakeAudioSource, AudioStream=FakeAudioStream,
        LocalAudioTrack=types.SimpleNamespace(create_audio_track=_create_audio_track),
        AudioFrame=real_rtc.AudioFrame, TrackPublishOptions=real_rtc.TrackPublishOptions,
        TrackSource=real_rtc.TrackSource, TrackKind=real_rtc.TrackKind,
        ParticipantKind=real_rtc.ParticipantKind,
    )


class FakeStdin:
    def __init__(self):
        self.data = bytearray()
        self.closed = False

    def write(self, data):
        if self.closed:
            raise BrokenPipeError("pacat stdin closed")
        self.data.extend(data)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    def is_closing(self):
        return self.closed


class FakeProc:
    """Stands in for asyncio.subprocess.Process. parec gets canned stdout, then stays open."""

    _pids = itertools.count(1000)

    def __init__(self, cmd, stdout_data=b""):
        self.cmd = list(cmd)
        self.pid = next(self._pids)
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stdout.feed_data(stdout_data)
        self.stderr = asyncio.StreamReader()
        self.stdin = FakeStdin()
        self._done = asyncio.Event()

    async def wait(self):
        await self._done.wait()
        return self.returncode

    def terminate(self):
        self._exit(-15)

    def kill(self):
        self._exit(-9)

    def _exit(self, rc):
        if self.returncode is None:
            self.returncode = rc
            self.stdin.closed = True
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self._done.set()


TONE_FRAME = (b"\x10\x27" * (FRAME_BYTES // 2))   # constant 10000: clearly audible

AGENT = types.SimpleNamespace(identity="agent-AJ_1", attributes={},
                              kind=real_rtc.ParticipantKind.PARTICIPANT_KIND_AGENT)
HUMAN = types.SimpleNamespace(identity="someone-else", attributes={},
                              kind=real_rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD)


def _publication(name, sid):
    return types.SimpleNamespace(name=name, sid=sid)


class BridgeTestBase(SimpleTestCase):
    def setUp(self):
        FakeRoom.instances = []
        FakeRoom.connect_attempts = 0
        FakeRoom.connect_script = []
        FakeRoom.connect_error = None
        FakeRoom.set_attributes_error = None
        FakeAudioSource.instances = []
        self.procs: list[FakeProc] = []
        self.lock = threading.Lock()

        async def fake_exec(*cmd, **kwargs):
            data = TONE_FRAME * 5 if cmd[0] == "parec" else b""
            proc = FakeProc(cmd, data)
            with self.lock:
                self.procs.append(proc)
            return proc

        patches = [
            mock.patch.object(bridge_module, "rtc", fake_rtc()),
            mock.patch("bots.livekit_bridge.pulse.asyncio.create_subprocess_exec", fake_exec),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def self_config(self, **overrides) -> BridgeConfig:
        fields = dict(backoff_base_seconds=0.001, stats_interval_seconds=3600.0,
                      agent_join_warn_seconds=3600.0)
        fields.update(overrides)
        return BridgeConfig(token_mode="self", url="wss://lk.test", api_key="k",
                            api_secret=SECRET, **fields)

    def make_bridge(self, config: BridgeConfig | None = None, *, token_source=None,
                    on_state=None, **overrides) -> LiveKitBridge:
        self.tokens = token_source or CountingTokenSource()
        self.recorder = StateRecorder()
        bridge = LiveKitBridge(config or self.self_config(**overrides), bot_object_id=BOT_ID,
                               capture_monitor=CAPTURE_MONITOR, playback_sink=PLAYBACK_SINK,
                               token_source=self.tokens,
                               on_state=self.recorder if on_state is None else on_state)
        self.addCleanup(bridge.stop, 2)
        return bridge

    def procs_named(self, name):
        with self.lock:
            return [p for p in self.procs if p.cmd[0] == name]

    def emit(self, bridge, room, event, *args):
        bridge._loop.call_soon_threadsafe(room.emit, event, *args)

    def push(self, bridge, track, data):
        for stream in list(track.streams):
            bridge._loop.call_soon_threadsafe(stream.queue.put_nowait, data)

    def wait_published(self, n=1):
        _wait_until(lambda: len(FakeRoom.instances) >= n and FakeRoom.instances[n - 1].published,
                    what=f"session {n} published")
        return FakeRoom.instances[n - 1]

    def wait_state_count(self, state, n, timeout=5.0):
        _wait_until(lambda: self.recorder.count(state) >= n, timeout=timeout,
                    what=f"{n}x {state!r} (got {self.recorder.states})")


def _messages(logs, level=None):
    return [r.getMessage() for r in logs.records if level is None or r.levelname == level]


# ---- audio paths ---------------------------------------------------------------------------

class BridgeAudioTests(BridgeTestBase):
    def test_connects_with_fetched_credentials_and_publishes_one_capture_track(self):
        bridge = self.make_bridge()
        bridge.start()
        _wait_until(lambda: FakeAudioSource.instances and
                    len(FakeAudioSource.instances[0].frames) == 5,
                    what="5 captured frames published")
        room = FakeRoom.instances[0]
        self.assertEqual(self.tokens.calls, 1)
        self.assertEqual(room.connected_with, (SOURCE_URL, self.tokens.issued[0]))
        self.assertEqual([t.name for t in room.published], ["meet-audio"])
        source = FakeAudioSource.instances[0]
        self.assertEqual((source.sample_rate, source.num_channels), (48000, 1))
        parec = self.procs_named("parec")[0]
        self.assertIn(f"--device={CAPTURE_MONITOR}", parec.cmd)
        self.assertIn("--format=s16le", parec.cmd)
        self.assertIn("--rate=48000", parec.cmd)
        self.assertIn("--channels=1", parec.cmd)
        self.assertEqual(source.frames[0], TONE_FRAME)

        bridge.stop()
        self.assertFalse(bridge.is_alive)
        self.assertTrue(room.disconnected)
        self.assertTrue(all(p.returncode is not None for p in self.procs))

    def test_one_meet_audio_track_per_session_and_capture_only_from_meet_out(self):
        bridge = self.make_bridge()
        bridge.start()
        first = self.wait_published(1)
        self.emit(bridge, first, "disconnected", "SERVER_SHUTDOWN")
        second = self.wait_published(2)
        bridge.stop()
        for room in (first, second):
            self.assertEqual([t.name for t in room.published], ["meet-audio"])
        self.assertTrue(first.disconnected)
        self.assertEqual(self.tokens.calls, 2)                      # fresh credentials per attempt
        self.assertEqual(second.connected_with[1], self.tokens.issued[1])
        for parec in self.procs_named("parec"):
            self.assertIn(f"--device={CAPTURE_MONITOR}", parec.cmd)
        for proc in self.procs:
            if proc.cmd[0] == "parec":
                self.assertFalse(any(PLAYBACK_SINK in arg for arg in proc.cmd), proc.cmd)

    def test_plays_tracks_concurrently_and_skips_excluded_and_own(self):
        tokens = CountingTokenSource(room="web-1a2b", identity="user-77")
        bridge = self.make_bridge(token_source=tokens, playback_latency_ms=120)
        own = types.SimpleNamespace(identity="user-77", attributes={},
                                    kind=real_rtc.ParticipantKind.PARTICIPANT_KIND_STANDARD)
        bridge.start()
        room = self.wait_published()
        self.emit(bridge, room, "participant_connected", AGENT)
        self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME] * 3),
                  _publication("hold-music", "TR_h"), AGENT)
        self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME] * 3),
                  _publication("my-own-echo", "TR_own"), own)
        self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME] * 3),
                  _publication("roomio_audio", "TR_r"), AGENT)
        self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME] * 2),
                  _publication("human-mic", "TR_m"), HUMAN)
        _wait_until(lambda: len(self.procs_named("pacat")) == 2 and
                    len(self.procs_named("pacat")[0].stdin.data) == 3 * FRAME_BYTES and
                    len(self.procs_named("pacat")[1].stdin.data) == 2 * FRAME_BYTES,
                    what="both non-excluded tracks written to their own pacat")

        pacats = self.procs_named("pacat")
        self.assertTrue(all(p.returncode is None for p in pacats))  # playing at the same time
        for pacat in pacats:
            self.assertIn(f"--device={PLAYBACK_SINK}", pacat.cmd)
            self.assertIn("--latency-msec=120", pacat.cmd)
        bridge.stop()
        self.assertEqual(bridge.stats.agent_identity, "agent-AJ_1")
        self.assertEqual(bridge.stats.skipped_tracks, {"hold-music"})

    @override_settings(TOKEN_MODE="self", LIVEKIT_URL="wss://lk.test", LIVEKIT_API_KEY="k",
                       LIVEKIT_API_SECRET=SECRET,
                       LIVEKIT_EXCLUDED_TRACKS="  hold-music ,Thinking-Filler  ")
    def test_excluded_names_are_trimmed_case_sensitive_and_logged_once(self):
        cfg = BridgeConfig.from_settings()
        bridge = self.make_bridge(cfg)
        bridge.start()
        room = self.wait_published()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME]),
                      _publication("hold-music", "TR_h"), AGENT)
            self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME]),
                      _publication("Thinking-Filler", "TR_T"), AGENT)
            self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME]),
                      _publication("thinking-filler", "TR_t"), AGENT)   # case differs: played
            _wait_until(lambda: self.procs_named("pacat") and
                        len(self.procs_named("pacat")[0].stdin.data) == FRAME_BYTES,
                        what="non-matching track played")
        self.assertEqual(len(self.procs_named("pacat")), 1)
        messages = _messages(logs)
        self.assertEqual(sum("'hold-music'" in m or " hold-music" in m for m in messages), 1,
                         messages)
        self.assertEqual(sum("Thinking-Filler" in m for m in messages), 1, messages)
        bridge.stop()

    def test_unsubscribe_stops_that_tracks_pacat_and_keeps_others_playing(self):
        bridge = self.make_bridge()
        bridge.start()
        room = self.wait_published()
        track_a, track_b = FakeRemoteTrack([TONE_FRAME]), FakeRemoteTrack([TONE_FRAME])
        pub_a = _publication("roomio_audio", "TR_a")
        self.emit(bridge, room, "track_subscribed", track_a, pub_a, AGENT)
        self.emit(bridge, room, "track_subscribed", track_b, _publication("other", "TR_b"), HUMAN)
        _wait_until(lambda: len(self.procs_named("pacat")) == 2 and
                    all(len(p.stdin.data) == FRAME_BYTES for p in self.procs_named("pacat")),
                    what="both tracks playing")
        pacat_a, pacat_b = self.procs_named("pacat")

        started = time.monotonic()
        self.emit(bridge, room, "track_unsubscribed", track_a, pub_a, AGENT)
        _wait_until(lambda: pacat_a.returncode is not None, timeout=2.0,
                    what="unsubscribed track's pacat stopped")
        self.assertLess(time.monotonic() - started, 2.0)

        self.push(bridge, track_a, TONE_FRAME)
        self.push(bridge, track_b, TONE_FRAME)
        _wait_until(lambda: len(pacat_b.stdin.data) == 2 * FRAME_BYTES,
                    what="remaining track keeps playing")
        self.assertIsNone(pacat_b.returncode)
        self.assertEqual(len(pacat_a.stdin.data), FRAME_BYTES)
        self.assertEqual(len(self.procs_named("pacat")), 2)        # no pacat restarted for A
        bridge.stop()

    def test_transcription_is_logged_at_info(self):
        bridge = self.make_bridge()
        with self.assertLogs("bots.livekit_bridge.bridge", level="INFO") as logs:
            bridge.start()
            room = self.wait_published()
            reader = types.SimpleNamespace(
                read_all=mock.AsyncMock(return_value="hello there"),
                info=types.SimpleNamespace(attributes={"lk.transcription_final": "true"}))
            bridge._loop.call_soon_threadsafe(room.text_handlers["lk.transcription"],
                                              reader, "agent-AJ_1")
            _wait_until(lambda: any("hello there" in m for m in logs.output), what="log line")
            bridge.stop()
        self.assertTrue(any("lk.transcription from=agent-AJ_1 final=true" in m for m in logs.output))

    def test_logs_never_contain_secret_or_token(self):
        bridge = self.make_bridge()
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            bridge.start()
            self.wait_published()
            bridge.stop()
        text = "\n".join(logs.output)
        self.assertNotIn(SECRET, text)
        self.assertNotIn(self.tokens.issued[0], text)
        for _, error in self.recorder.events:
            self.assertNotIn(self.tokens.issued[0], error)


# ---- on_state lifecycle ------------------------------------------------------------------

class BridgeStateTests(BridgeTestBase):
    def test_connecting_then_connected_then_stopped(self):
        bridge = self.make_bridge()
        bridge.start()
        self.wait_state_count("connected", 1)
        self.assertEqual(self.recorder.states, ["connecting", "connected"])
        bridge.stop()
        self.assertFalse(bridge.is_alive)
        self.assertEqual(self.recorder.states, ["connecting", "connected", "stopped"])
        self.assertEqual(self.recorder.events[0][1], "")              # no error yet

    def test_disconnect_emits_reconnecting_then_connecting(self):
        bridge = self.make_bridge()
        bridge.start()
        room = self.wait_published()
        self.wait_state_count("connected", 1)
        self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")
        self.wait_state_count("connected", 2)
        self.assertEqual(self.recorder.states,
                         ["connecting", "connected", "reconnecting", "connecting", "connected"])
        bridge.stop()
        self.assertEqual(self.recorder.states[-1], "stopped")

    def test_six_consecutive_failures_give_up_once_with_one_error_line(self):
        FakeRoom.connect_error = ConnectionError("no server")
        bridge = self.make_bridge()
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            bridge.start()
            _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
        self.assertEqual(FakeRoom.connect_attempts, 6)               # 1 attempt + 5 retries
        self.assertEqual(self.tokens.calls, 6)
        states = self.recorder.states
        self.assertEqual(states.count("connecting"), 6)
        self.assertEqual(states.count("reconnecting"), 5)
        self.assertEqual(states.count("gave_up"), 1)
        self.assertNotIn("connected", states)
        after = states[states.index("gave_up") + 1:]
        self.assertTrue(set(after) <= {"stopped"}, states)
        give_up_lines = [m for m in _messages(logs, "ERROR")
                         if "giving up" in m.lower() or "gave up" in m.lower()]
        self.assertEqual(len(give_up_lines), 1, _messages(logs))
        self.assertIn(BOT_ID, give_up_lines[0])
        self.assertIn("5", give_up_lines[0])                          # the attempt count

    def test_crash_in_asyncio_run_emits_stopped_with_exception_type(self):
        class Boom(RuntimeError):
            pass

        def boom(_self):
            raise Boom("kaboom")

        with mock.patch.object(LiveKitBridge, "_main", boom):
            bridge = self.make_bridge()
            with self.assertLogs(LOGGER, level="ERROR") as logs:
                bridge.start()
                _wait_until(lambda: not bridge.is_alive, what="crashed thread exit")
        self.assertEqual(self.recorder.events[-1], ("stopped", "crashed: Boom"))
        self.assertTrue(any(BOT_ID in m for m in _messages(logs, "ERROR")))

    def test_failing_on_state_callback_is_logged_and_bridge_keeps_working(self):
        calls = []

        def broken(state, error=""):
            calls.append(state)
            raise RuntimeError("callback broke")

        bridge = self.make_bridge(on_state=broken)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            bridge.start()
            room = self.wait_published()
            self.emit(bridge, room, "track_subscribed", FakeRemoteTrack([TONE_FRAME]),
                      _publication("roomio_audio", "TR_r"), AGENT)
            _wait_until(lambda: self.procs_named("pacat") and
                        len(self.procs_named("pacat")[0].stdin.data) == FRAME_BYTES,
                        what="agent audio still played")
            bridge.stop()
        self.assertFalse(bridge.is_alive)
        self.assertEqual(calls, ["connecting", "connected", "stopped"])
        self.assertEqual(FakeRoom.connect_attempts, 1)               # no reconnect caused
        self.assertTrue(any("callback broke" in r.getMessage() or r.exc_info
                            for r in logs.records if r.levelno >= 30))


# ---- token errors, backoff and reset ------------------------------------------------------

class BridgeReconnectTests(BridgeTestBase):
    def test_token_error_counts_as_failed_attempt_with_kind_in_last_error(self):
        tokens = CountingTokenSource(script=[TokenError("http_status", 503)])
        bridge = self.make_bridge(token_source=tokens)
        bridge.start()
        self.wait_state_count("connected", 1)
        self.assertEqual(self.recorder.states,
                         ["connecting", "reconnecting", "connecting", "connected"])
        reconnect_error = self.recorder.events[1][1]
        self.assertIn("http_status", reconnect_error)
        self.assertIn("503", reconnect_error)
        self.assertEqual(tokens.calls, 2)
        self.assertEqual(FakeRoom.connect_attempts, 1)               # no connect without creds
        bridge.stop()

    def test_token_errors_alone_exhaust_the_budget(self):
        tokens = CountingTokenSource(always_raise=TokenError("timeout"))
        bridge = self.make_bridge(token_source=tokens)
        bridge.start()
        _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
        self.assertEqual(tokens.calls, 6)
        self.assertEqual(FakeRoom.connect_attempts, 0)
        self.assertEqual(self.recorder.count("gave_up"), 1)
        last_reconnect = [e for s, e in self.recorder.events if s == "reconnecting"][-1]
        self.assertIn("timeout", last_reconnect)

    def test_stop_abandons_pending_backoff_wait(self):
        FakeRoom.connect_error = ConnectionError("no server")
        bridge = self.make_bridge(backoff_base_seconds=30.0)
        bridge.start()
        self.wait_state_count("reconnecting", 1)
        started = time.monotonic()
        bridge.stop(5)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(bridge.is_alive)
        self.assertEqual(FakeRoom.connect_attempts, 1)
        self.assertEqual(self.recorder.states[-1], "stopped")
        self.assertNotIn("gave_up", self.recorder.states)

    def _five_failures_then_connect(self, stable_seconds):
        FakeRoom.connect_script = [ConnectionError("down")] * 5 + [None]
        bridge = self.make_bridge(stable_seconds=stable_seconds)
        bridge.start()
        return bridge, self.wait_published(6)                        # 6th room connected

    def test_stable_session_resets_failure_count(self):
        bridge, room = self._five_failures_then_connect(stable_seconds=0.2)
        time.sleep(0.4)                                              # longer than stable_seconds
        FakeRoom.connect_script = [ConnectionError("down")] * 4 + [None]
        self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")
        self.wait_state_count("connected", 2)
        self.assertNotIn("gave_up", self.recorder.states)
        bridge.stop()

    def test_short_session_does_not_reset_failure_count(self):
        bridge, room = self._five_failures_then_connect(stable_seconds=60.0)
        self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")
        _wait_until(lambda: not bridge.is_alive, what="bridge to give up")
        self.assertEqual(self.recorder.count("gave_up"), 1)
        self.assertEqual(self.recorder.count("connected"), 1)

    def test_stop_before_start_is_safe(self):
        self.make_bridge().stop()


# ---- agent watchdog and set_call_active ---------------------------------------------------

class BridgeAgentAndAttributeTests(BridgeTestBase):
    def _agent_warnings(self, logs, room):
        return [m for m in _messages(logs, "WARNING") if room in m and "agent" in m.lower()]

    def test_no_agent_warns_once_per_session_naming_the_room(self):
        tokens = CountingTokenSource(room="web-1a2b", identity="user-77")
        bridge = self.make_bridge(token_source=tokens, agent_join_warn_seconds=0.05)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            bridge.start()
            room = self.wait_published()
            _wait_until(lambda: len(self._agent_warnings(logs, "web-1a2b")) == 1,
                        what="no-agent warning")
            time.sleep(0.2)
            self.assertEqual(len(self._agent_warnings(logs, "web-1a2b")), 1)
            self.assertFalse(room.disconnected)                      # stays connected
            self.emit(bridge, room, "disconnected", "SERVER_SHUTDOWN")
            self.wait_published(2)
            _wait_until(lambda: len(self._agent_warnings(logs, "web-1a2b")) == 2,
                        what="no-agent warning for second session")
            time.sleep(0.2)
            bridge.stop()
        self.assertEqual(len(self._agent_warnings(logs, "web-1a2b")), 2)

    def test_self_mode_sets_call_status_once_per_session(self):
        bridge = self.make_bridge(set_call_active=True)
        bridge.start()
        first = self.wait_published(1)
        _wait_until(lambda: first.local_participant.set_attributes.await_count == 1,
                    what="set_attributes in session 1")
        self.emit(bridge, first, "disconnected", "SERVER_SHUTDOWN")
        second = self.wait_published(2)
        _wait_until(lambda: second.local_participant.set_attributes.await_count == 1,
                    what="set_attributes in session 2")
        bridge.stop()
        for room in (first, second):
            room.local_participant.set_attributes.assert_awaited_once_with(
                {"sip.callStatus": "active"})

    def test_self_mode_set_call_status_failure_warns_once_and_is_not_counted(self):
        FakeRoom.set_attributes_error = RuntimeError("permission denied")
        bridge = self.make_bridge(set_call_active=True)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            bridge.start()
            room = self.wait_published()
            _wait_until(lambda: room.local_participant.set_attributes.await_count == 1,
                        what="set_attributes attempt")
            time.sleep(0.1)
            bridge.stop()
        failures = [m for m in _messages(logs, "WARNING") if "attribute" in m.lower()]
        self.assertEqual(len(failures), 1, _messages(logs))
        self.assertEqual(FakeRoom.connect_attempts, 1)
        self.assertNotIn("reconnecting", self.recorder.states)

    def test_cygnus_mode_never_sets_call_status_and_warns_once_per_bridge(self):
        cfg = BridgeConfig(token_mode="cygnus", url="", api_key="", api_secret="",
                           cygnus_api_url="https://cygnus.test", cygnus_api_key="ck",
                           voice_integration_id="7", set_call_active=True,
                           backoff_base_seconds=0.001, stats_interval_seconds=3600.0,
                           agent_join_warn_seconds=3600.0)
        tokens = CountingTokenSource(room="web-1a2b", identity="user-77")
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            bridge = self.make_bridge(cfg, token_source=tokens)
            bridge.start()
            first = self.wait_published(1)
            self.emit(bridge, first, "disconnected", "SERVER_SHUTDOWN")
            second = self.wait_published(2)
            time.sleep(0.1)
            bridge.stop()
        for room in (first, second):
            room.local_participant.set_attributes.assert_not_awaited()
        warnings = [m for m in _messages(logs, "WARNING") if "attribute" in m.lower()]
        self.assertEqual(len(warnings), 1, _messages(logs))
