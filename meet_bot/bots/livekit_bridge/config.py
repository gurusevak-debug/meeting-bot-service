"""Bridge configuration from Django settings, plus startup validation.

Nothing here raises on bad config: callers get a list of problems, log them, and run the
bot transcript-only (captions are still saved).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse

from django.conf import settings

from .tokens import RESERVED_IDENTITY, url_problem

DEFAULT_EXCLUDED_TRACKS = ("hold-music", "thinking-filler")
TOKEN_MODE_SELF = "self"
TOKEN_MODE_CYGNUS = "cygnus"
TOKEN_MODES = (TOKEN_MODE_SELF, TOKEN_MODE_CYGNUS)


def room_name(bot_object_id: str) -> str:
    return f"meet-{bot_object_id}"


def participant_identity(bot_object_id: str) -> str:
    return f"meetbot-{bot_object_id}"


def capture_sink_name(bot_object_id: str) -> str:
    """Per-bot null sink Chrome plays the meeting into (object id, never the display name)."""
    return f"meet_out_{bot_object_id}"


@dataclass(frozen=True)
class ConfigProblem:
    """One bad voice setting. `reason` never contains the setting's value."""

    setting: str          # e.g. "LIVEKIT_API_SECRET"
    reason: str           # e.g. "is empty"

    def __str__(self) -> str:
        return f"{self.setting} {self.reason}"


@dataclass(frozen=True)
class BridgeConfig:
    token_mode: str
    url: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)      # never logged: grants full project control
    cygnus_api_url: str = ""
    cygnus_api_key: str = field(default="", repr=False)   # never logged
    voice_integration_id: str = ""
    excluded_tracks: frozenset[str] = frozenset(DEFAULT_EXCLUDED_TRACKS)
    playback_latency_ms: int = 100
    set_call_active: bool = False
    # Fixed tuning (not env): reconnect policy and logging cadence.
    max_reconnects: int = 5
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    stable_seconds: float = 60.0            # connected this long -> reconnect budget resets
    stats_interval_seconds: float = 10.0
    agent_join_warn_seconds: float = 30.0

    @classmethod
    def from_settings(cls) -> "BridgeConfig":
        raw_tracks = getattr(settings, "LIVEKIT_EXCLUDED_TRACKS", DEFAULT_EXCLUDED_TRACKS)
        if isinstance(raw_tracks, str):
            raw_tracks = raw_tracks.split(",")
        return cls(
            token_mode=str(getattr(settings, "TOKEN_MODE", "self") or "").strip().lower(),
            url=str(getattr(settings, "LIVEKIT_URL", "") or "").strip(),
            api_key=str(getattr(settings, "LIVEKIT_API_KEY", "") or ""),
            api_secret=str(getattr(settings, "LIVEKIT_API_SECRET", "") or ""),
            cygnus_api_url=str(getattr(settings, "CYGNUS_API_URL", "") or "").strip(),
            cygnus_api_key=str(getattr(settings, "CYGNUS_API_KEY", "") or ""),
            voice_integration_id=str(getattr(settings, "VOICE_INTEGRATION_ID", "") or "").strip(),
            excluded_tracks=frozenset(t.strip() for t in raw_tracks if t and t.strip()),
            playback_latency_ms=int(getattr(settings, "LIVEKIT_PLAYBACK_LATENCY_MS", 100)),
            set_call_active=bool(getattr(settings, "LIVEKIT_SET_CALL_ACTIVE", False)),
        )

    def problems(self) -> list[ConfigProblem]:
        """Every reason the bridge cannot run (empty list = OK). Reasons never hold values."""
        if self.token_mode not in TOKEN_MODES:
            # Nothing else is meaningful until the mode is known.
            return [ConfigProblem("TOKEN_MODE", "must be 'self' or 'cygnus'")]
        found: list[ConfigProblem] = []
        if self.token_mode == TOKEN_MODE_SELF:
            if not self.url:
                found.append(ConfigProblem("LIVEKIT_URL", "is empty"))
            elif url_problem(self.url):
                found.append(ConfigProblem(
                    "LIVEKIT_URL", "must look like wss://host (ws://, wss://, http:// or https://)"))
            _require(found, "LIVEKIT_API_KEY", self.api_key)
            _require(found, "LIVEKIT_API_SECRET", self.api_secret)
        else:
            if not self.cygnus_api_url:
                found.append(ConfigProblem("CYGNUS_API_URL", "is empty"))
            elif not _is_http_url(self.cygnus_api_url):
                found.append(ConfigProblem("CYGNUS_API_URL",
                                           "must look like https://host (http:// or https://)"))
            _require(found, "CYGNUS_API_KEY", self.cygnus_api_key)
            _require(found, "VOICE_INTEGRATION_ID", self.voice_integration_id)
        if self.playback_latency_ms <= 0:
            found.append(ConfigProblem("LIVEKIT_PLAYBACK_LATENCY_MS", "must be greater than 0"))
        return found

    def secret_values(self) -> tuple[str, ...]:
        """Non-empty secrets to redact from any text that leaves the bridge."""
        return tuple(v for v in (self.api_secret, self.cygnus_api_key) if v)


def _require(found: list[ConfigProblem], setting: str, value: str) -> None:
    if not value.strip():
        found.append(ConfigProblem(setting, "is empty"))


def _is_http_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def voice_config_problems() -> list[ConfigProblem]:
    """The single voice-config check used by the join view and launch_bot (Req 4)."""
    return BridgeConfig.from_settings().problems()


def reconnect_delay(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """Backoff before reconnect `attempt` (1-based): base, 2*base, 4*base, ... capped at `cap`."""
    return min(base * 2 ** (max(attempt, 1) - 1), cap)


__all__ = ["TOKEN_MODES", "BridgeConfig", "ConfigProblem", "RESERVED_IDENTITY",
           "capture_sink_name", "participant_identity", "reconnect_delay", "room_name",
           "voice_config_problems"]
