"""Translations of a stored Final_Transcript (design §7; Req 15).

A `translate` job takes one version and one target language, sends the lines to the
Text_Provider in batches with their ids, and stores the result **only if every batch came
back complete** (Req 15.6): a half-translated transcript is worse than none.

Lines already in the target language are copied without a model call (Req 15.7). Speaker and
timing always come from the original line, so only the text changes (Req 15.8).

Transcript text is untrusted input: it may contain instruction-like words. The JSON schema
plus the id check bound what a prompt injection can do to "wrong text in this Translation".
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from bots.models import FinalTranscript, Job, Translation, TranslationLine, TranscriptLine

from . import jobs
from .client import AuthFailed, LLMClient, Usage
from .jobs import JobContext, PermanentJobError
from .providers.base import ProviderError
from .transcribe import render_prompt
from .transliterate import SCHEMA
from .validate import clean_text

logger = logging.getLogger(__name__)

DEFAULT_BATCH_LINES = 200
TEXT_MODEL_MISSING = "text_model_not_configured"
BATCH_FAILED = "batch_failed"
NO_LINES = "no_lines"


def batch_size() -> int:
    return max(1, int(getattr(settings, "TRANSCRIPT_TRANSLATION_BATCH_LINES",
                              DEFAULT_BATCH_LINES)))


def allowed_language(code: str) -> bool:
    return code in set(getattr(settings, "TRANSCRIPT_ALLOWED_LANGUAGES", ()) or ())


def text_model() -> str:
    return str(getattr(settings, "TRANSCRIPT_TEXT_MODEL", "") or "")


def job_ref(final_transcript: FinalTranscript, language: str) -> str:
    return f"{final_transcript.object_id}:{language}"


def parse_ref(ref: str) -> tuple[str, str]:
    object_id, _, language = (ref or "").partition(":")
    return object_id, language


def existing_completed(final_transcript: FinalTranscript,
                       language: str) -> Translation | None:
    return Translation.objects.filter(final_transcript=final_transcript, language=language,
                                      status=Translation.Status.COMPLETED).first()


def enqueue(final_transcript: FinalTranscript, language: str) -> Job:
    """One `translate` job per (version, language); the queue dedups the active ones."""
    return jobs.JobQueue().enqueue(Job.Kind.TRANSLATE, meeting=final_transcript.meeting,
                                   ref=job_ref(final_transcript, language),
                                   payload={"final_transcript": final_transcript.object_id,
                                            "language": language})


def enqueue_for_version(final_transcript: FinalTranscript) -> list[Job]:
    """Req 15.2: the occurrence's `translate_to` plus the configured defaults."""
    if final_transcript.status not in (FinalTranscript.Status.COMPLETED,
                                       FinalTranscript.Status.PARTIAL):
        return []
    wanted = list((final_transcript.meeting.options or {}).get("translate_to") or ())
    wanted += list(getattr(settings, "TRANSCRIPT_DEFAULT_TRANSLATIONS", ()) or ())
    queued = []
    for language in dict.fromkeys(code for code in wanted if allowed_language(code)):
        if existing_completed(final_transcript, language) is not None:
            continue
        queued.append(enqueue(final_transcript, language))
    return queued


# ---- the job ---------------------------------------------------------------------------
def handle_translate(job: Job, ctx: JobContext) -> dict:
    object_id, language = parse_ref(job.ref)
    object_id = (job.payload or {}).get("final_transcript", object_id)
    language = (job.payload or {}).get("language", language)
    version = FinalTranscript.objects.filter(object_id=object_id).first()
    if version is None:
        raise PermanentJobError(f"no final transcript {object_id!r}")
    if not language or not allowed_language(language):
        raise PermanentJobError(f"language {language!r} is not allowed")
    existing = existing_completed(version, language)
    if existing is not None:
        return {"translation": existing.pk, "skipped": "already_translated"}
    lines = list(TranscriptLine.objects.filter(final_transcript=version).order_by("seq"))
    if not lines:
        _store_failed(version, language, NO_LINES)
        return {"status": Translation.Status.FAILED, "reason": NO_LINES}
    model = text_model()
    if not model:
        _notify(_store_failed(version, language, TEXT_MODEL_MISSING))
        logger.error("Translation to %s needs TRANSCRIPT_TEXT_MODEL", language)
        return {"status": Translation.Status.FAILED, "reason": TEXT_MODEL_MISSING}
    from .pipeline import text_provider

    usage = Usage(text_price_in_per_mtok=float(
        getattr(settings, "TRANSCRIPT_TEXT_PRICE_IN_PER_MTOK", 0.0)),
        text_price_out_per_mtok=float(
            getattr(settings, "TRANSCRIPT_TEXT_PRICE_OUT_PER_MTOK", 0.0)))
    client = LLMClient(timeout_s=float(settings.TRANSCRIPT_LLM_TIMEOUT_SECONDS),
                       max_concurrency=int(settings.TRANSCRIPT_LLM_MAX_CONCURRENCY),
                       usage=usage)
    texts, reason = translate_lines(lines, language, text_provider(), client, model, ctx)
    if reason:
        _notify(_store_failed(version, language, reason))
        return {"status": Translation.Status.FAILED, "reason": reason}
    translation = _store(version, language, model, texts)
    _notify(translation)
    return {"translation": translation.pk, "status": translation.status,
            "lines": len(texts)}


def _notify(translation: Translation) -> None:
    """Req 23.1: a finished translation is a webhook event too. Never raises."""
    from . import webhooks as webhooks_mod

    try:
        webhooks_mod.enqueue_for_translation(translation)
    except Exception:
        logger.exception("Translation %s: the webhook job could not be queued",
                         translation.pk)


def translate_lines(lines: Sequence[TranscriptLine], language: str, provider,
                    client: LLMClient, model: str,
                    ctx: JobContext | None = None) -> tuple[dict[int, str], str]:
    """Every line's text in `language`, or ({}, reason) when any batch failed."""
    todo = [line for line in lines if (line.language or "") != language]
    texts = {line.pk: line.text for line in lines if (line.language or "") == language}
    system = render_prompt("translate.txt", language=language)
    for start in range(0, len(todo), batch_size()):
        if ctx is not None and ctx.cancelled():
            return {}, "cancelled"
        batch = todo[start:start + batch_size()]
        done = _batch(batch, provider, client, model, system)
        if done is None:
            return {}, BATCH_FAILED
        texts.update(done)
    return texts, ""


def _batch(batch: Sequence[TranscriptLine], provider, client: LLMClient, model: str,
           system: str) -> dict[int, str] | None:
    """One batch with one retry; None means the whole Translation fails (Req 15.6)."""
    user = json.dumps({"lines": [{"id": line.pk, "text": line.text} for line in batch]},
                      ensure_ascii=False)
    wanted = {line.pk for line in batch}
    for attempt in (1, 2):
        try:
            response = client.call(
                lambda timeout: provider.complete_json(model=model, system=system,
                                                        user=user, schema=SCHEMA,
                                                        timeout_s=timeout),
                kind="text", model=model)
        except (ProviderError, AuthFailed) as exc:
            logger.warning("Translation batch of %d lines failed on attempt %d (%s)",
                           len(batch), attempt, type(exc).__name__)
            continue
        mapping = _mapping(response.data)
        if mapping is not None and set(mapping) == wanted:
            return mapping
        logger.warning("Translation batch of %d lines came back with a different id set "
                       "on attempt %d", len(batch), attempt)
    return None


def _mapping(data) -> dict[int, str] | None:
    if not isinstance(data, dict) or not isinstance(data.get("lines"), list):
        return None
    mapping: dict[int, str] = {}
    for item in data["lines"]:
        if not isinstance(item, dict) or not isinstance(item.get("text"), str):
            return None
        try:
            mapping[int(item["id"])] = clean_text(item["text"])
        except (KeyError, TypeError, ValueError):
            return None
    return mapping


def _store(version: FinalTranscript, language: str, model: str,
           texts: dict[int, str]) -> Translation:
    """One transaction: the Translation and all its lines, or nothing (Req 15.6)."""
    with transaction.atomic():
        translation, _created = Translation.objects.update_or_create(
            final_transcript=version, language=language,
            defaults={"status": Translation.Status.COMPLETED, "reason": "", "model": model,
                      "completed_at": timezone.now()})
        TranslationLine.objects.filter(translation=translation).delete()
        TranslationLine.objects.bulk_create([
            TranslationLine(translation=translation, line_id=line_id, text=text)
            for line_id, text in texts.items()])
    logger.info("Translation %s of %s stored (%d lines)", language,
                version.object_id, len(texts))
    return translation


def _store_failed(version: FinalTranscript, language: str, reason: str) -> Translation:
    with transaction.atomic():
        translation, _created = Translation.objects.update_or_create(
            final_transcript=version, language=language,
            defaults={"status": Translation.Status.FAILED, "reason": reason,
                      "completed_at": timezone.now()})
        TranslationLine.objects.filter(translation=translation).delete()
    return translation


jobs.register(Job.Kind.TRANSLATE, handle_translate)
