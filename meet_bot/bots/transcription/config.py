"""Transcript worker settings and their validation (Req 16; design §11).

`TranscriptSettings.from_settings()` takes a frozen snapshot of the Django settings the worker
uses; `problems()` lists every reason the worker must not start. Problems name the setting and
never include its value (Req 16.2). A missing API key is deliberately not a `manage.py check`
error (Req 16.5): bots and the API keep working; only the worker refuses to start (Req 16.4).

Add new worker settings here (field + `from_settings` + a range in `bots/checks.py`) as later
tasks need them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

from bots.checks import INT_RANGES

from .turns import TurnConfig
from .units import UnitConfig
from .vad import VadConfig


@dataclass(frozen=True)
class ConfigProblem:
    """One bad setting. Same shape as the voice `ConfigProblem`; `reason` holds no value."""

    setting: str
    reason: str

    def __str__(self) -> str:
        return f"{self.setting} {self.reason}"


# Integer settings the worker validates itself, so a bad value stops the worker even when
# `manage.py check` was skipped. Ranges come from bots/checks.py (one source of truth).
WORKER_INT_SETTINGS: tuple[str, ...] = (
    "TRANSCRIPT_WORKER_CONCURRENCY",
    "TRANSCRIPT_JOB_STALE_SECONDS",
    "TRANSCRIPT_RECOVERY_INTERVAL_SECONDS",
    "TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS",
    "TRANSCRIPT_LLM_TIMEOUT_SECONDS",
    "TRANSCRIPT_LLM_MAX_CONCURRENCY",
    "TRANSCRIPT_UNIT_MAX_SECONDS",
    "TRANSCRIPT_MAX_AUDIO_MINUTES",
)
_RANGES = {name: (low, high) for name, low, high in INT_RANGES}


@dataclass(frozen=True)
class TranscriptSettings:
    enabled: bool
    llm_api_key: str = field(repr=False)
    # Raw values: `problems()` reports wrong types instead of crashing here.
    worker_concurrency: Any = 1
    job_stale_seconds: Any = 600
    recovery_interval_seconds: Any = 60
    migration_timeout_seconds: Any = 600
    llm_timeout_seconds: Any = 120
    llm_max_concurrency: Any = 4
    unit_max_seconds: Any = 120
    max_audio_minutes: Any = 240
    provider: str = "openai"
    model: str = "gpt-transcribe"
    text_model: str = ""
    hindi_script: str = "roman"

    @classmethod
    def from_settings(cls) -> TranscriptSettings:
        return cls(
            enabled=bool(getattr(settings, "TRANSCRIPT_ENABLED", True)),
            llm_api_key=str(getattr(settings, "TRANSCRIPT_LLM_API_KEY", "") or ""),
            worker_concurrency=getattr(settings, "TRANSCRIPT_WORKER_CONCURRENCY", 1),
            job_stale_seconds=getattr(settings, "TRANSCRIPT_JOB_STALE_SECONDS", 600),
            recovery_interval_seconds=getattr(
                settings, "TRANSCRIPT_RECOVERY_INTERVAL_SECONDS", 60),
            migration_timeout_seconds=getattr(
                settings, "TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS", 600),
            llm_timeout_seconds=getattr(settings, "TRANSCRIPT_LLM_TIMEOUT_SECONDS", 120),
            llm_max_concurrency=getattr(settings, "TRANSCRIPT_LLM_MAX_CONCURRENCY", 4),
            unit_max_seconds=getattr(settings, "TRANSCRIPT_UNIT_MAX_SECONDS", 120),
            max_audio_minutes=getattr(settings, "TRANSCRIPT_MAX_AUDIO_MINUTES", 240),
            provider=str(getattr(settings, "TRANSCRIPT_LLM_PROVIDER", "openai") or ""),
            model=str(getattr(settings, "TRANSCRIPT_LLM_MODEL", "") or ""),
            text_model=str(getattr(settings, "TRANSCRIPT_TEXT_MODEL", "") or ""),
            hindi_script=str(getattr(settings, "TRANSCRIPT_HINDI_SCRIPT", "roman") or ""),
        )

    def _int_values(self) -> dict[str, Any]:
        return {
            "TRANSCRIPT_WORKER_CONCURRENCY": self.worker_concurrency,
            "TRANSCRIPT_JOB_STALE_SECONDS": self.job_stale_seconds,
            "TRANSCRIPT_RECOVERY_INTERVAL_SECONDS": self.recovery_interval_seconds,
            "TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS": self.migration_timeout_seconds,
            "TRANSCRIPT_LLM_TIMEOUT_SECONDS": self.llm_timeout_seconds,
            "TRANSCRIPT_LLM_MAX_CONCURRENCY": self.llm_max_concurrency,
            "TRANSCRIPT_UNIT_MAX_SECONDS": self.unit_max_seconds,
            "TRANSCRIPT_MAX_AUDIO_MINUTES": self.max_audio_minutes,
        }

    def problems(self) -> list[ConfigProblem]:
        """Every reason the worker cannot start (empty list = OK)."""
        found: list[ConfigProblem] = []
        if self.enabled and not self.llm_api_key.strip():
            found.append(ConfigProblem(
                "TRANSCRIPT_LLM_API_KEY", "is empty (required while TRANSCRIPT_ENABLED is true)"))
        for name, value in self._int_values().items():
            problem = _int_problem(name, value)
            if problem is not None:
                found.append(problem)
        if self.enabled and not self.model.strip():
            found.append(ConfigProblem("TRANSCRIPT_LLM_MODEL", "is empty"))
        if self.enabled and self.provider.strip() not in ("openai", "fake"):
            found.append(ConfigProblem("TRANSCRIPT_LLM_PROVIDER",
                                       "must be 'openai' or 'fake'"))
        if self.hindi_script not in ("roman", "devanagari"):
            found.append(ConfigProblem("TRANSCRIPT_HINDI_SCRIPT",
                                       "must be 'roman' or 'devanagari'"))
        return found


def _int_problem(name: str, value: Any) -> ConfigProblem | None:
    low, high = _RANGES[name]
    if isinstance(value, bool) or not isinstance(value, int):
        return ConfigProblem(name, f"must be a whole number between {low} and {high}")
    if not low <= value <= high:
        return ConfigProblem(name, f"is out of range (allowed {low}..{high})")
    return None


# ---- pipeline configs from settings (the modules themselves stay Django-free) ----------
def vad_config() -> VadConfig:
    """Energy VAD tuning (Req 7.4)."""
    return VadConfig(
        margin_db=float(getattr(settings, "TRANSCRIPT_VAD_MARGIN_DB", 10.0)),
        abs_min_dbfs=float(getattr(settings, "TRANSCRIPT_VAD_ABS_MIN_DBFS", -55.0)),
        hangover_ms=int(getattr(settings, "TRANSCRIPT_VAD_HANGOVER_MS", 300)),
        min_speech_ms=int(getattr(settings, "TRANSCRIPT_VAD_MIN_SPEECH_MS", 150)),
        merge_gap_ms=int(getattr(settings, "TRANSCRIPT_VAD_MERGE_GAP_MS", 200)),
    )


def turn_config() -> TurnConfig:
    """Snapping and split/merge windows for the Turn_Builder (Req 7.5-7.8)."""
    return TurnConfig(
        lookback_ms=int(getattr(settings, "TRANSCRIPT_TURN_LOOKBACK_MS", 3000)),
        lookahead_ms=int(getattr(settings, "TRANSCRIPT_TURN_LOOKAHEAD_MS", 2000)),
        split_silence_ms=int(getattr(settings, "TRANSCRIPT_TURN_SPLIT_SILENCE_MS", 2000)),
        merge_gap_ms=int(getattr(settings, "TRANSCRIPT_TURN_MERGE_GAP_MS", 1000)),
    )


def unit_config() -> UnitConfig:
    """Clip planning limits for the Unit_Planner (Req 8.2-8.7)."""
    return UnitConfig(
        pad_ms=int(getattr(settings, "TRANSCRIPT_UNIT_PAD_MS", 200)),
        min_ms=int(getattr(settings, "TRANSCRIPT_UNIT_MIN_MS", 700)),
        max_seconds=int(getattr(settings, "TRANSCRIPT_UNIT_MAX_SECONDS", 120)),
        merge_window_ms=int(getattr(settings, "TRANSCRIPT_UNIT_MERGE_WINDOW_MS", 3000)),
        silence_dbfs=float(getattr(settings, "TRANSCRIPT_SILENCE_DBFS", -50.0)),
        include_bot_speech=bool(getattr(settings, "TRANSCRIPT_INCLUDE_BOT_SPEECH", True)),
        max_upload_bytes=int(getattr(settings, "TRANSCRIPT_MAX_UPLOAD_BYTES",
                                     24 * 1024 * 1024)),
    )
