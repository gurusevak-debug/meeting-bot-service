"""Response validation, language mapping and keyword cleaning (design §5.5; Req 9.3-9.5, 10).

Pure and Django-free, so the rules can be tested without a provider. The order of the checks
is the order of Req 10.1-10.6:

1. the response must carry a string `text`;
2. NFC-normalise, drop control characters, collapse whitespace, cap the length;
3. empty text -> `empty`;
4. language from the response's `languages`: one valid code, else `mixed` or `und`;
5. "suspect" rules (too many words per second, a repeated phrase, an echo of the prompt,
   the previous text or the keywords) - the caller retries once without context, and a
   result that is still suspect is stored as `suspect`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

MAX_TEXT_CHARS = 10_000
MAX_KEYWORDS = 50
MAX_KEYWORD_CHARS = 100
DEFAULT_MAX_WORDS_PER_SECOND = 6.0
# A phrase of this many words repeated this many times in a row is a hallucination loop.
REPEAT_MIN_WORDS = 3
REPEAT_MIN_TIMES = 4

OK = "ok"
EMPTY = "empty"
SUSPECT = "suspect"
FAILED = "failed"
SILENT = "silent"

UNDETERMINED = "und"
MIXED = "mixed"

_ISO_639_1 = re.compile(r"^[a-z]{2}$")
_WHITESPACE = re.compile(r"[ \t\u00a0]+")
_BLANK_LINES = re.compile(r"\n{3,}")
DEVANAGARI = re.compile(r"[\u0900-\u097F]")


@dataclass(frozen=True)
class UnitResultDraft:
    """What one unit's response became, before it is stored."""

    status: str
    text: str = ""
    language: str = UNDETERMINED
    reason: str = ""
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def suspect(self) -> bool:
        return self.status == SUSPECT

    def as_dict(self) -> dict:
        """JSON-ready form; `from_dict` turns it back (Req 10.11)."""
        return {"status": self.status, "text": self.text, "language": self.language,
                "reason": self.reason, "problems": list(self.problems)}

    @classmethod
    def from_dict(cls, data: dict) -> UnitResultDraft:
        return cls(status=str(data.get("status", FAILED)), text=str(data.get("text", "")),
                   language=str(data.get("language", UNDETERMINED)),
                   reason=str(data.get("reason", "")),
                   problems=tuple(str(p) for p in data.get("problems", ())))


def clean_text(text: str) -> str:
    """Req 10.2: NFC, no control characters except newline and tab, collapsed, capped."""
    normalised = unicodedata.normalize("NFC", text or "")
    kept = "".join(char for char in normalised
                   if char in "\n\t" or unicodedata.category(char) != "Cc")
    kept = _WHITESPACE.sub(" ", kept.replace("\r", "\n"))
    kept = _BLANK_LINES.sub("\n\n", kept)
    kept = "\n".join(line.strip() for line in kept.split("\n")).strip()
    return kept[:MAX_TEXT_CHARS]


def language_of(codes: tuple[str, ...] | list[str] | None) -> str:
    """Req 10.4: one valid code -> that code; several -> `mixed`; none/invalid -> `und`."""
    valid = [code.lower() for code in (codes or ())
             if isinstance(code, str) and _ISO_639_1.match(code.strip().lower())]
    unique = list(dict.fromkeys(valid))
    if len(unique) == 1:
        return unique[0]
    if len(unique) > 1:
        return MIXED
    return UNDETERMINED


def clean_keywords(keywords, logger=None) -> tuple[str, ...]:
    """Req 9.3, 9.4: drop anything multi-line or with `<`/`>`; cap count and length.

    One invalid keyword makes the provider reject the whole request, so a bad keyword is
    dropped (and logged) rather than sent.
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in keywords or ():
        if not isinstance(raw, str):
            continue
        keyword = raw.strip()
        if not keyword:
            continue
        if any(char in keyword for char in "<>\r\n") or len(keyword) > MAX_KEYWORD_CHARS:
            if logger is not None:
                logger.warning("Dropping an unusable keyword (%d characters, invalid "
                               "characters: %s)", len(keyword),
                               any(char in keyword for char in "<>\r\n"))
            continue
        folded = keyword.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        out.append(keyword)
        if len(out) >= MAX_KEYWORDS:
            break
    return tuple(out)


def _words(text: str) -> list[str]:
    return [word for word in re.split(r"\W+", text.casefold()) if word]


def repeated_phrase(text: str) -> bool:
    """A phrase of >= 3 words repeated >= 4 times in a row (Req 10.5)."""
    words = _words(text)
    for size in range(REPEAT_MIN_WORDS, max(REPEAT_MIN_WORDS, len(words) // REPEAT_MIN_TIMES) + 1):
        for start in range(0, len(words) - size * REPEAT_MIN_TIMES + 1):
            phrase = words[start:start + size]
            times = 1
            cursor = start + size
            while words[cursor:cursor + size] == phrase:
                times += 1
                cursor += size
            if times >= REPEAT_MIN_TIMES:
                return True
    return False


def _same_text(left: str, right: str) -> bool:
    return bool(left) and _words(left) == _words(right)


def suspect_problems(text: str, clip_seconds: float, *, prompt: str = "",
                     previous_text: str = "", keywords: tuple[str, ...] = (),
                     max_words_per_second: float = DEFAULT_MAX_WORDS_PER_SECOND
                     ) -> tuple[str, ...]:
    """Every reason this text looks invented (Req 10.5). Empty tuple = looks fine."""
    problems: list[str] = []
    words = _words(text)
    seconds = max(1.0, float(clip_seconds or 0))
    if max_words_per_second > 0 and len(words) / seconds > max_words_per_second:
        problems.append("words_per_second")
    if repeated_phrase(text):
        problems.append("repeated_phrase")
    if _same_text(text, prompt):
        problems.append("echoes_prompt")
    if _same_text(text, previous_text):
        problems.append("echoes_previous_text")
    if keywords and _same_text(text, " ".join(keywords)):
        problems.append("echoes_keywords")
    return tuple(problems)


def check(response, clip_seconds: float, *, prompt: str = "", previous_text: str = "",
          keywords: tuple[str, ...] = (),
          max_words_per_second: float = DEFAULT_MAX_WORDS_PER_SECOND) -> UnitResultDraft:
    """Turn one SpeechResponse into a Unit_Result draft (Req 10.1-10.6).

    A draft with status `suspect` is the caller's signal to retry once without the prompt
    and keywords; if the retry is suspect too, it is stored as it is.
    """
    text = getattr(response, "text", None)
    if not isinstance(text, str):
        return UnitResultDraft(status=FAILED, reason="no_text",
                               problems=("response_without_text",))
    cleaned = clean_text(text)
    language = language_of(getattr(response, "languages", ()))
    if not cleaned:
        return UnitResultDraft(status=EMPTY, text="", language=language)
    problems = suspect_problems(cleaned, clip_seconds, prompt=prompt,
                                previous_text=previous_text, keywords=keywords,
                                max_words_per_second=max_words_per_second)
    if problems:
        return UnitResultDraft(status=SUSPECT, text=cleaned, language=language,
                               reason=",".join(problems), problems=problems)
    return UnitResultDraft(status=OK, text=cleaned, language=language)
