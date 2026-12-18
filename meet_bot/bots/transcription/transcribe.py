"""Unit_Transcriber: send the clips, validate and store Unit_Results (design §5.4; Req 9-11).

Order of work (Req 9.7):

- units are grouped by Recording and run in time order inside a group, because each prompt
  carries the tail of the previous unit's text;
- groups run in parallel up to the client's concurrency limit;
- with `TRANSCRIPT_PROMPT_CONTEXT_CHARS = 0` there is no context, so every unit is
  independent and they all run in parallel.

Before each unit the transcriber checks, in order: the cancel event, the cost cap
(Req 11.9), and whether a stored Unit_Result can be reused (Req 14.3). Each result is
stored as soon as it arrives, so a crash loses at most the units in flight (Req 9.8).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from string import Template

from django.db import close_old_connections, transaction

from bots.models import UnitResult

from . import audio, validate
from .client import AuthFailed, LLMClient
from .providers.base import ProviderError, SpeechRequest
from .units import Unit

logger = logging.getLogger(__name__)

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
# Bumped whenever a prompt template changes, so old Unit_Results are not reused with a new
# prompt (part of the Unit_Result key).
PROMPT_VERSION = "p1"
UNKNOWN_SPEAKER = "unknown speaker"


def render_prompt(name: str, **values: str) -> str:
    """Render one prompt template from `transcription/prompts/`."""
    template = Template((PROMPT_DIR / name).read_text(encoding="utf-8"))
    return template.safe_substitute(**values).strip()


def transcribe_prompt(title: str, speaker: str, previous: str) -> str:
    """The speech prompt: context only, never an instruction to invent (Req 9.2, 9.6)."""
    return render_prompt(
        "transcribe.txt",
        title_part=f' "{title}"' if title else "",
        speaker=speaker or UNKNOWN_SPEAKER,
        previous_part=f" Previous words: {previous}" if previous else "",
    )


@dataclass
class TranscribeOptions:
    model: str
    keywords: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    title: str = ""
    context_chars: int = 500
    max_words_per_second: float = validate.DEFAULT_MAX_WORDS_PER_SECOND
    max_audio_seconds: float = 240 * 60
    max_cost: float = 0.0
    reuse_unit_results: bool = False
    prompt_version: str = PROMPT_VERSION


@dataclass
class TranscribeOutcome:
    """What the whole run produced; `reason` is set when a cap stopped it early."""

    results: dict[str, UnitResult] = field(default_factory=dict)
    skipped_units: list[Unit] = field(default_factory=list)
    reason: str = ""
    reused: int = 0
    calls: int = 0

    @property
    def stopped_early(self) -> bool:
        return bool(self.reason)


class CostCapReached(Exception):
    """Raised inside a group so the remaining units of that group are not sent."""


class UnitTranscriber:
    """Turns planned units into stored Unit_Results."""

    def __init__(self, provider, client: LLMClient, options: TranscribeOptions,
                 recording_paths: dict[int, Path], hashed_bytes: dict[int, int] | None = None,
                 meeting_label: str = "", cancel: threading.Event | None = None,
                 progress: Callable[[int, int], None] | None = None) -> None:
        self.provider = provider
        self.client = client
        self.options = options
        self.recording_paths = recording_paths
        self.hashed_bytes = hashed_bytes or {}
        self.meeting_label = meeting_label
        self.cancel = cancel or threading.Event()
        self.progress = progress
        self._lock = threading.Lock()
        # Unit_Results are written from the group threads (Req 9.8: store at once). One
        # writer at a time keeps SQLite happy and costs nothing: the write is tiny next to
        # a model call.
        self._db_lock = threading.Lock()
        self._done = 0

    # ---- the run ----------------------------------------------------------------------
    def run(self, units: Sequence[Unit]) -> TranscribeOutcome:
        outcome = TranscribeOutcome()
        sendable, skipped, reason = self._within_audio_cap(units)
        outcome.skipped_units.extend(skipped)
        outcome.reason = reason
        groups = self._groups(sendable)
        if not groups:
            return outcome
        if self.options.context_chars <= 0:
            # No context: every unit is independent, so one flat parallel run.
            self._run_many([unit for group in groups for unit in group], outcome)
            return outcome
        if len(groups) == 1:
            # One Recording (the normal case): stay on this thread, so the job uses one
            # database connection and the units keep their order.
            self._run_group(groups[0], outcome)
            return outcome
        with ThreadPoolExecutor(max_workers=max(1, len(groups))) as pool:
            futures = [pool.submit(self._run_group, group, outcome) for group in groups]
            for future in futures:
                future.result()
        return outcome

    def _groups(self, units: Sequence[Unit]) -> list[list[Unit]]:
        by_recording: dict[int, list[Unit]] = {}
        for unit in units:
            by_recording.setdefault(unit.recording_id, []).append(unit)
        return [sorted(group, key=lambda u: (u.start_ms, u.part))
                for _recording_id, group in sorted(by_recording.items())]

    def _run_group(self, group: list[Unit], outcome: TranscribeOutcome) -> None:
        previous_text = ""
        for unit in group:
            try:
                result = self._one(unit, previous_text, outcome)
            except CostCapReached:
                return
            if result is not None and result.text:
                previous_text = result.text

    def _run_many(self, units: list[Unit], outcome: TranscribeOutcome) -> None:
        if len(units) <= 1:
            for unit in units:
                self._one_quiet(unit, outcome)
            return
        workers = max(1, min(len(units), 8))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._one_quiet, unit, outcome) for unit in units]
            for future in futures:
                future.result()

    def _one_quiet(self, unit: Unit, outcome: TranscribeOutcome) -> None:
        try:
            self._one(unit, "", outcome)
        except CostCapReached:
            return

    # ---- one unit ---------------------------------------------------------------------
    def _one(self, unit: Unit, previous_text: str,
             outcome: TranscribeOutcome) -> UnitResult | None:
        if self.cancel.is_set():
            raise CostCapReached("cancelled")
        if unit.silent:
            return self._store(unit, validate.UnitResultDraft(status=validate.SILENT),
                               outcome, audio_seconds=0.0)
        existing = self._reusable(unit)
        if existing is not None:
            with self._lock:
                outcome.results[unit.key] = existing
                outcome.reused += 1
            self._tick()
            return existing
        self._check_cost_cap(outcome)
        return self._transcribe(unit, previous_text, outcome)

    def _reusable(self, unit: Unit) -> UnitResult | None:
        """A stored result for the same clip, model and prompt version (Req 14.3)."""
        if not self.options.reuse_unit_results:
            return None
        close_old_connections()
        return UnitResult.objects.filter(
            key=unit.key, model=self.options.model,
            prompt_version=self.options.prompt_version,
            status__in=UnitResult.REUSABLE_STATUSES).order_by("-created_at").first()

    def _check_cost_cap(self, outcome: TranscribeOutcome) -> None:
        cap = float(self.options.max_cost or 0)
        if cap <= 0:
            return
        if self.client.usage.cost >= cap:
            with self._lock:
                if not outcome.reason:
                    outcome.reason = "cost_limit_exceeded"
            logger.warning("Meeting %s: the estimated cost reached the cap; no further "
                           "units are sent", self.meeting_label or "-")
            raise CostCapReached(outcome.reason)

    def _transcribe(self, unit: Unit, previous_text: str,
                    outcome: TranscribeOutcome) -> UnitResult | None:
        clip = self._clip(unit)
        if clip is None:
            return self._store(unit, validate.UnitResultDraft(
                status=validate.FAILED, reason="clip_unreadable"), outcome, 0.0)
        seconds = unit.send_duration_ms / 1000
        context = (previous_text[-self.options.context_chars:]
                   if self.options.context_chars > 0 else "")
        prompt = transcribe_prompt(self.options.title, unit.label, context)
        draft = self._attempt(unit, clip, seconds, prompt, self.options.keywords,
                              context, outcome)
        if draft is not None and draft.suspect:
            # Req 10.5: one retry without the prompt and keywords, then keep it.
            logger.info("Unit %s looked invented (%s); retrying without context",
                        unit.key[:8], draft.reason)
            retried = self._attempt(unit, clip, seconds, "", (), "", outcome)
            if retried is not None:
                draft = retried
        if draft is None:
            return None
        return self._store(unit, draft, outcome, seconds)

    def _attempt(self, unit: Unit, clip: bytes, seconds: float, prompt: str,
                 keywords: tuple[str, ...], previous_text: str,
                 outcome: TranscribeOutcome) -> validate.UnitResultDraft | None:
        request = SpeechRequest(audio=clip, filename=f"{unit.key}.wav",
                                model=self.options.model, prompt=prompt, keywords=keywords,
                                languages=self.options.languages, clip_seconds=seconds)
        try:
            response = self.client.call(
                lambda timeout: self.provider.transcribe(request, timeout),
                kind="speech", model=self.options.model, meeting=self.meeting_label,
                unit_id=unit.key[:8], audio_seconds=seconds)
        except AuthFailed:
            raise
        except ProviderError as exc:
            with self._lock:
                outcome.calls += 1
            return validate.UnitResultDraft(status=validate.FAILED,
                                            reason=f"provider_error:{exc.status or 'none'}")
        except Exception as exc:        # a bug in a provider must not kill the job
            logger.exception("Unit %s: unexpected provider failure", unit.key[:8])
            return validate.UnitResultDraft(status=validate.FAILED,
                                            reason=f"error:{type(exc).__name__}")
        with self._lock:
            outcome.calls += 1
        return validate.check(response, seconds, prompt=prompt,
                              previous_text=previous_text, keywords=keywords,
                              max_words_per_second=self.options.max_words_per_second)

    def _clip(self, unit: Unit) -> bytes | None:
        path = self.recording_paths.get(unit.recording_id)
        if path is None:
            return None
        try:
            return audio.clip(path, unit.send_start_ms, unit.send_end_ms,
                              self.hashed_bytes.get(unit.recording_id))
        except (audio.UnreadableAudio, OSError) as exc:
            logger.warning("Unit %s: the clip could not be cut (%s)", unit.key[:8], exc)
            return None

    def _store(self, unit: Unit, draft: validate.UnitResultDraft,
               outcome: TranscribeOutcome, audio_seconds: float) -> UnitResult:
        """Store one Unit_Result at once (Req 9.8); the same key is never stored twice."""
        with self._db_lock:
            close_old_connections()
            result = self._write_result(unit, draft, audio_seconds)
        with self._lock:
            outcome.results[unit.key] = result
        self._tick()
        return result

    def _write_result(self, unit: Unit, draft: validate.UnitResultDraft,
                      audio_seconds: float) -> UnitResult:
        with transaction.atomic():
            # A fresh answer replaces an older one for the same clip, model and prompt
            # version (the unique key): the reuse path returns before ever getting here,
            # so a rerun without `reuse_unit_results` really does store the new text.
            result, _created = UnitResult.objects.update_or_create(
                key=unit.key, model=self.options.model,
                prompt_version=self.options.prompt_version,
                defaults={"recording_id": unit.recording_id,
                          "send_start_ms": unit.send_start_ms,
                          "send_end_ms": unit.send_end_ms, "status": draft.status,
                          "text": draft.text, "language": draft.language,
                          "reason": draft.reason, "audio_seconds": audio_seconds})
        return result

    def _tick(self) -> None:
        """Report progress. Under the same write lock as the results: the progress update
        is a database write too, and two groups must not write at once."""
        with self._lock:
            self._done += 1
            done = self._done
        if self.progress is None:
            return
        with self._db_lock:
            try:
                self.progress(done, 0)
            except Exception:
                logger.warning("Progress for unit %d could not be written", done)

    # ---- caps -------------------------------------------------------------------------
    def _within_audio_cap(self, units: Sequence[Unit]) -> tuple[list[Unit], list[Unit], str]:
        """Req 11.8: transcribe in time order up to the audio cap, then stop."""
        cap = float(self.options.max_audio_seconds or 0)
        ordered = sorted(units, key=lambda u: (u.start_ms, u.recording_id, u.part))
        if cap <= 0:
            return list(ordered), [], ""
        kept: list[Unit] = []
        skipped: list[Unit] = []
        total = 0.0
        for unit in ordered:
            if unit.silent:
                kept.append(unit)
                continue
            seconds = unit.send_duration_ms / 1000
            if total + seconds > cap:
                skipped.append(unit)
                continue
            total += seconds
            kept.append(unit)
        reason = "audio_limit_exceeded" if skipped else ""
        if skipped:
            logger.warning("Meeting %s: %d units are past the audio cap of %.0f s",
                           self.meeting_label or "-", len(skipped), cap)
        return kept, skipped, reason
