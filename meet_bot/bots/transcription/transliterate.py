"""Devanagari -> Roman (Hinglish) transliteration of finished lines (design §5.6; Req 10.8-10.10).

Only lines that actually contain Devanagari are sent, in batches of 100, to the Text_Provider
with a JSON schema and temperature 0. The returned id set must equal the sent id set; if not,
the batch is retried once and then the originals are kept, with `script_normalized=false`.

The original text is always kept in `text_original`, so a reader can see what the speech
model actually returned. With no text model configured the whole step is skipped (Req 16.7).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .client import LLMClient
from .providers.base import ProviderError
from .transcribe import render_prompt
from .validate import DEVANAGARI, clean_text

logger = logging.getLogger(__name__)

BATCH_LINES = 100
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["lines"],
    "properties": {
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "text"],
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
            },
        }
    },
}


@dataclass(frozen=True)
class TextItem:
    """One piece of text to normalise; `id` only has to be unique within the run."""

    id: int
    text: str
    text_original: str = ""


@dataclass(frozen=True)
class TransliterateResult:
    items: tuple[TextItem, ...]
    script_normalized: bool
    batches: int = 0
    failed_batches: int = 0


def needs_roman(text: str) -> bool:
    return bool(DEVANAGARI.search(text or ""))


def apply(items: Sequence[TextItem], provider, client: LLMClient, model: str,
          batch_lines: int = BATCH_LINES) -> TransliterateResult:
    """Rewrite Devanagari items in Roman script; the rest are returned untouched."""
    if not model:
        logger.info("No text model configured: the Hindi script is left as it is")
        return TransliterateResult(tuple(items), script_normalized=False)
    todo = [item for item in items if needs_roman(item.text)]
    if not todo:
        return TransliterateResult(tuple(items), script_normalized=True)
    system = render_prompt("transliterate.txt")
    replacements: dict[int, str] = {}
    batches = failed = 0
    for start in range(0, len(todo), batch_lines):
        batch = todo[start:start + batch_lines]
        batches += 1
        done = _batch(batch, provider, client, model, system)
        if done is None:
            failed += 1
            continue
        replacements.update(done)
    out = []
    for item in items:
        new_text = replacements.get(item.id)
        if new_text is None:
            out.append(item)
            continue
        out.append(replace(item, text=new_text,
                           text_original=item.text_original or item.text))
    return TransliterateResult(tuple(out), script_normalized=failed == 0, batches=batches,
                               failed_batches=failed)


def _batch(batch: Sequence[TextItem], provider, client: LLMClient, model: str,
           system: str) -> dict[int, str] | None:
    """One batch, with one retry. None means "keep the originals for these lines"."""
    user = json.dumps({"lines": [{"id": item.id, "text": item.text} for item in batch]},
                      ensure_ascii=False)
    wanted = {item.id for item in batch}
    for attempt in (1, 2):
        try:
            response = client.call(
                lambda timeout: provider.complete_json(
                    model=model, system=system, user=user, schema=SCHEMA,
                    timeout_s=timeout),
                kind="text", model=model)
        except ProviderError as exc:
            logger.warning("Transliteration batch of %d lines failed on attempt %d (%s)",
                           len(batch), attempt, exc)
            continue
        mapping = _mapping(response.data)
        if mapping is not None and set(mapping) == wanted:
            return mapping
        logger.warning("Transliteration batch of %d lines came back with a different id "
                       "set on attempt %d", len(batch), attempt)
    return None


def _mapping(data) -> dict[int, str] | None:
    if not isinstance(data, dict):
        return None
    lines = data.get("lines")
    if not isinstance(lines, list):
        return None
    mapping: dict[int, str] = {}
    for item in lines:
        if not isinstance(item, dict):
            return None
        try:
            line_id = int(item["id"])
        except (KeyError, TypeError, ValueError):
            return None
        text = item.get("text")
        if not isinstance(text, str):
            return None
        mapping[line_id] = clean_text(text)
    return mapping
