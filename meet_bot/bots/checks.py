"""Django system checks for the bots app's settings (`manage.py check`).

Each new setting gets a range check here in the task that first uses it (Req 16.6). A missing
API key is deliberately NOT an error: bots, the join API and the Dashboard keep working
without it (Req 16.5); only the transcript worker refuses to start.
"""

from __future__ import annotations

import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.checks import Error, register

DAY_SECONDS = 24 * 60 * 60

# (setting name, minimum, maximum). Integers only.
INT_RANGES: tuple[tuple[str, int, int], ...] = (
    ("LEAVE_WHEN_ALONE_SECONDS", 0, DAY_SECONDS),          # 0 disables leave-when-alone
    ("LEAVE_WHEN_ALONE_INITIAL_SECONDS", 0, DAY_SECONDS),
    # Below ~30 s a bot still joining (Chrome start, lobby) could look dead to the next join.
    ("TRANSCRIPT_STALE_MEETING_SECONDS", 30, DAY_SECONDS),
    ("MEETING_REJOIN_GRACE_SECONDS", 0, DAY_SECONDS),      # 0 disables reopening
    # Workers heartbeat every 15 s; below 60 s a busy worker's jobs could be stolen.
    ("TRANSCRIPT_JOB_STALE_SECONDS", 60, DAY_SECONDS),
    ("TRANSCRIPT_WORKER_CONCURRENCY", 1, 32),              # jobs per worker process
    ("TRANSCRIPT_RECOVERY_INTERVAL_SECONDS", 5, 60 * 60),  # sweeper period
    # Must not be shorter than the 60 s bot heartbeat timeout, or live bots get recovered.
    ("RECORDING_RECOVERY_GRACE_SECONDS", 60, DAY_SECONDS),
    ("TRANSCRIPT_START_DELAY_SECONDS", 0, 60 * 60),
    ("RECORDING_MIN_FREE_MB", 0, 1024 * 1024),             # 0 disables the low-disk guard
    # How long a starting worker waits for `migrate` (run by the app container); 0 = no wait.
    ("TRANSCRIPT_WORKER_MIGRATION_TIMEOUT_SECONDS", 0, DAY_SECONDS),
    # VAD, turns and units (P23.5). The windows are in milliseconds.
    ("TRANSCRIPT_VAD_HANGOVER_MS", 0, 5000),
    ("TRANSCRIPT_VAD_MIN_SPEECH_MS", 0, 5000),
    ("TRANSCRIPT_VAD_MERGE_GAP_MS", 0, 5000),
    ("TRANSCRIPT_TURN_LOOKBACK_MS", 0, 5000),
    ("TRANSCRIPT_TURN_LOOKAHEAD_MS", 0, 5000),
    ("TRANSCRIPT_TURN_SPLIT_SILENCE_MS", 500, 60_000),
    ("TRANSCRIPT_TURN_MERGE_GAP_MS", 0, 60_000),
    ("TRANSCRIPT_UNIT_PAD_MS", 0, 2000),
    ("TRANSCRIPT_UNIT_MIN_MS", 0, 5000),
    ("TRANSCRIPT_UNIT_MAX_SECONDS", 30, 600),
    ("TRANSCRIPT_UNIT_MERGE_WINDOW_MS", 0, 10_000),
    # At most OpenAI's 25 MiB request limit; 1 MiB is the smallest value that holds a clip.
    ("TRANSCRIPT_MAX_UPLOAD_BYTES", 1024 * 1024, 25 * 1024 * 1024),
    # Model calls (P23.6).
    ("TRANSCRIPT_LLM_TIMEOUT_SECONDS", 10, 600),
    ("TRANSCRIPT_LLM_MAX_CONCURRENCY", 1, 32),
    ("TRANSCRIPT_PROMPT_CONTEXT_CHARS", 0, 4000),
    ("TRANSCRIPT_MAX_AUDIO_MINUTES", 1, 1440),
    ("TRANSCRIPT_TRANSLATION_BATCH_LINES", 1, 1000),
    ("TURN_CHECK_MAX_PER_HOUR", 1, 10_000),
    ("AUDIO_RETENTION_DAYS", 0, 3650),            # 0 = keep audio for ever
)

# (setting name, minimum, maximum). Floats (ints are accepted too).
FLOAT_RANGES: tuple[tuple[str, float, float], ...] = (
    # Faster than 0.2 s costs real CPU in the bot process; slower than 1 s misses short
    # speaking turns (Req 3.2).
    ("ACTIVITY_TICK_SECONDS", 0.2, 1.0),
    # Levels are dBFS, so 0 is full scale and -120 is digital silence.
    ("TRANSCRIPT_SILENCE_DBFS", -120.0, 0.0),
    ("TRANSCRIPT_VAD_ABS_MIN_DBFS", -120.0, 0.0),
    ("TRANSCRIPT_VAD_MARGIN_DB", 0.0, 60.0),
    ("TRANSCRIPT_MAX_WORDS_PER_SECOND", 0.0, 50.0),
    ("TRANSCRIPT_AUDIO_PRICE_PER_MINUTE", 0.0, 1000.0),
    ("TRANSCRIPT_TEXT_PRICE_IN_PER_MTOK", 0.0, 10_000.0),
    ("TRANSCRIPT_TEXT_PRICE_OUT_PER_MTOK", 0.0, 10_000.0),
    ("TRANSCRIPT_MAX_COST_PER_MEETING", 0.0, 1_000_000.0),
)


@register()
def check_takeover_seconds(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """The takeover wait must not be shorter than the bot heartbeat timeout (Req 2.4).

    A claim only succeeds once the old transcriber looks dead anyway, so a smaller value
    would just be misleading about how fast a takeover can happen.
    """
    from bots.models import Bot   # apps are ready when checks run

    if not hasattr(settings, "TRANSCRIBER_TAKEOVER_SECONDS"):
        return []
    error = _range_error("TRANSCRIBER_TAKEOVER_SECONDS", settings.TRANSCRIBER_TAKEOVER_SECONDS,
                         Bot.HEARTBEAT_TIMEOUT_SECONDS, DAY_SECONDS)
    return [error] if error is not None else []

_ISO_639_1 = re.compile(r"[a-z]{2}")


def _range_error(name: str, value: Any, low: int, high: int) -> Error | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return Error(f"{name} must be an integer, got {type(value).__name__}.",
                     hint=f"Set {name} to a whole number between {low} and {high}.",
                     id="bots.E001")
    if not low <= value <= high:
        return Error(f"{name}={value} is out of range.",
                     hint=f"Set {name} between {low} and {high}.", id="bots.E002")
    return None


def _float_range_error(name: str, value: Any, low: float, high: float) -> Error | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return Error(f"{name} must be a number, got {type(value).__name__}.",
                     hint=f"Set {name} to a number between {low} and {high}.",
                     id="bots.E001")
    if not low <= float(value) <= high:
        return Error(f"{name}={value} is out of range.",
                     hint=f"Set {name} between {low} and {high}.", id="bots.E002")
    return None


@register()
def check_setting_ranges(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """Fail `manage.py check` early instead of misbehaving inside a running bot."""
    errors: list[Error] = []
    for name, low, high in INT_RANGES:
        if not hasattr(settings, name):
            continue
        error = _range_error(name, getattr(settings, name), low, high)
        if error is not None:
            errors.append(error)
    for name, low_f, high_f in FLOAT_RANGES:
        if not hasattr(settings, name):
            continue
        error = _float_range_error(name, getattr(settings, name), low_f, high_f)
        if error is not None:
            errors.append(error)
    return errors


@register()
def check_hindi_script(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """Only the two documented values exist; a typo would silently keep Devanagari."""
    value = getattr(settings, "TRANSCRIPT_HINDI_SCRIPT", "roman")
    if value in ("roman", "devanagari"):
        return []
    return [Error(f"TRANSCRIPT_HINDI_SCRIPT={value!r} is not supported.",
                  hint="Set TRANSCRIPT_HINDI_SCRIPT to 'roman' or 'devanagari'.",
                  id="bots.E006")]


@register()
def check_unit_clip_fits_the_upload_limit(app_configs: Any = None,
                                          **kwargs: Any) -> list[Error]:
    """A unit clip must fit in one request (Req 8.5; design §5.1).

    16-bit mono PCM: sample rate x seconds x 2 bytes, plus the 44-byte header. Checked here
    so a bad pair of settings fails at startup instead of mid-transcription.
    """
    rate = getattr(settings, "RECORDING_SAMPLE_RATE", None)
    seconds = getattr(settings, "TRANSCRIPT_UNIT_MAX_SECONDS", None)
    limit = getattr(settings, "TRANSCRIPT_MAX_UPLOAD_BYTES", None)
    if not all(isinstance(value, int) and not isinstance(value, bool) and value > 0
               for value in (rate, seconds, limit)):
        return []        # the range checks above report the bad value
    needed = rate * seconds * 2 + 44
    if needed <= limit:
        return []
    return [Error(
        "A TRANSCRIPT_UNIT_MAX_SECONDS clip would not fit in TRANSCRIPT_MAX_UPLOAD_BYTES.",
        hint=(f"{rate} Hz x {seconds} s x 2 bytes needs {needed} bytes; lower "
              f"TRANSCRIPT_UNIT_MAX_SECONDS or raise TRANSCRIPT_MAX_UPLOAD_BYTES."),
        id="bots.E005")]


@register()
def check_display_time_zone(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """Occurrence dates are computed in this zone, so a typo must stop startup (Req 16.6)."""
    value = getattr(settings, "DISPLAY_TIME_ZONE", "UTC")
    hint = "Set DISPLAY_TIME_ZONE to an IANA zone name such as UTC or Asia/Kolkata."
    if not isinstance(value, str) or not value.strip():
        return [Error("DISPLAY_TIME_ZONE is empty.", hint=hint, id="bots.E003")]
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        # ValueError covers malformed keys such as absolute paths or "../x".
        return [Error(f"DISPLAY_TIME_ZONE={value!r} is not a valid IANA time zone.",
                      hint=hint, id="bots.E003")]
    return []


@register()
def check_allowed_languages(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """`translate_to` / `language_hints` are validated against this list at join time."""
    value = getattr(settings, "TRANSCRIPT_ALLOWED_LANGUAGES", None)
    hint = ("Set TRANSCRIPT_ALLOWED_LANGUAGES to comma-separated 2-letter lowercase "
            "ISO 639-1 codes with no spaces, e.g. en,hi,es.")
    if not isinstance(value, (list, tuple)) or not value:
        return [Error("TRANSCRIPT_ALLOWED_LANGUAGES must be a non-empty list.",
                      hint=hint, id="bots.E004")]
    bad = [code for code in value
           if not isinstance(code, str) or not _ISO_639_1.fullmatch(code)]
    if bad:
        return [Error(f"TRANSCRIPT_ALLOWED_LANGUAGES has invalid codes: {bad!r}.",
                      hint=hint, id="bots.E004")]
    return []


@register()
def check_join_settings(app_configs: Any = None, **kwargs: Any) -> list[Error]:
    """The slow guest join's environment settings (TASK-003).

    The bot process reads MEETBOT_JOIN_PACE, MEETBOT_JOIN_ATTEMPTS,
    MEETBOT_JOIN_RETRY_PAUSE_SECONDS and MEETBOT_CHROME_TIMEZONE from its environment; a bad
    value would silently fall back to the default there, so it is reported here.
    """
    import os

    from bots.google_meet.slow_join import join_config_errors

    errors = [Error(problem, hint="Fix the value in .env.", id="bots.E007")
              for problem in join_config_errors()]
    zone = os.environ.get("MEETBOT_CHROME_TIMEZONE", "").strip()
    if zone:
        try:
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            errors.append(Error(f"MEETBOT_CHROME_TIMEZONE={zone!r} is not a time zone.",
                                hint="Use an IANA name such as Asia/Kolkata, or leave it empty.",
                                id="bots.E008"))
    return errors
