"""Transcript downloads: TXT, Markdown, SRT, JSON (design §8; Req 22). Pure.

Every export starts with the same header block (title, Meet code, occurrence, status,
version, participants) so a downloaded file can be identified on its own. A caption-only
export is labelled "captions (draft)" in both the header and the file name (Req 22.3).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

TXT = "txt"
MD = "md"
SRT = "srt"
JSON = "json"
FORMATS = (TXT, MD, SRT, JSON)

CAPTIONS_DRAFT = "captions-draft"
UNSAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
MD_ESCAPE = re.compile(r"([*_\[\]<>`])")

CONTENT_TYPES = {
    TXT: "text/plain; charset=utf-8",
    MD: "text/markdown; charset=utf-8",
    SRT: "application/x-subrip; charset=utf-8",
    JSON: "application/json",
}


@dataclass(frozen=True)
class ExportLine:
    """One line in the export, in the API line shape."""

    seq: int
    start_ms: int
    end_ms: int
    speaker: str
    text: str
    language: str = ""
    participant: str | None = None
    is_bot: bool = False
    attribution: str = "turn"
    turn: str | None = None
    overlapping: bool = False
    suspect: bool = False

    def as_dict(self) -> dict:
        return {"seq": self.seq, "start_ms": self.start_ms, "end_ms": self.end_ms,
                "speaker": self.speaker, "participant": self.participant,
                "is_bot": self.is_bot, "text": self.text, "language": self.language,
                "attribution": self.attribution, "turn": self.turn,
                "overlapping": self.overlapping, "suspect": self.suspect}


@dataclass(frozen=True)
class ExportHeader:
    """Req 22.2: what every download says about the meeting it came from."""

    title: str
    meeting_key: str
    meeting: str
    occurrence_date: str
    occurrence_index: int
    started_at_display: str
    duration_ms: int
    participants: tuple[str, ...] = ()
    status: str = ""
    version: int | None = None
    source: str = "final"               # final | captions
    language: str = ""                  # a translation's language, else empty
    clock_origin: str = ""
    time_zone: str = "UTC"
    extra: dict = field(default_factory=dict)

    @property
    def draft(self) -> bool:
        return self.source != "final"

    @property
    def status_label(self) -> str:
        return "captions (draft)" if self.draft else (self.status or "unknown")

    def as_dict(self) -> dict:
        return {"title": self.title, "meeting": self.meeting,
                "meeting_key": self.meeting_key,
                "occurrence_date": self.occurrence_date,
                "occurrence_index": self.occurrence_index,
                "started_at": self.started_at_display, "duration_ms": self.duration_ms,
                "participants": list(self.participants), "status": self.status_label,
                "version": self.version, "source": self.source,
                "language": self.language, "clock_origin": self.clock_origin,
                "time_zone": self.time_zone, **self.extra}


def file_name(header: ExportHeader, fmt: str) -> str:
    """`{meetcode}_{date}_{index}_{v}_{lang}.{ext}`, sanitised (Req 22.4)."""
    parts = [header.meeting_key or "meeting", header.occurrence_date or "undated",
             str(header.occurrence_index or 1)]
    if header.version:
        parts.append(f"v{header.version}")
    if header.language:
        parts.append(header.language)
    if header.draft:
        parts.append(CAPTIONS_DRAFT)
    stem = "_".join(part for part in parts if part)
    return UNSAFE_NAME.sub("_", f"{stem}.{fmt}")


def timestamp(ms: int, srt: bool = False) -> str:
    total = max(0, int(ms))
    hours, rest = divmod(total, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, milliseconds = divmod(rest, 1000)
    if srt:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{milliseconds:03d}"
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def render(header: ExportHeader, lines: list[ExportLine], fmt: str) -> str:
    if fmt == TXT:
        return _txt(header, lines)
    if fmt == MD:
        return _md(header, lines)
    if fmt == SRT:
        return _srt(lines)
    if fmt == JSON:
        return _json(header, lines)
    raise ValueError(f"unsupported export format {fmt!r}")


def _header_rows(header: ExportHeader) -> list[tuple[str, str]]:
    return [
        ("Title", header.title or "(untitled)"),
        ("Meet code", header.meeting_key),
        ("Occurrence", f"{header.occurrence_date} #{header.occurrence_index}"),
        ("Start", f"{header.started_at_display} ({header.time_zone})"),
        ("Duration", timestamp(header.duration_ms)),
        ("Participants", ", ".join(header.participants) or "(none recorded)"),
        ("Status", header.status_label),
        ("Version", str(header.version) if header.version else "-"),
        ("Language", header.language or "as spoken"),
    ]


def _txt(header: ExportHeader, lines: list[ExportLine]) -> str:
    out = [f"{name}: {value}" for name, value in _header_rows(header)]
    out.append("")
    for line in lines:
        out.append(f"[{timestamp(line.start_ms)}] {line.speaker}: {line.text}")
    return "\n".join(out) + "\n"


def _md(header: ExportHeader, lines: list[ExportLine]) -> str:
    out = [f"# {escape_md(header.title or 'Meeting transcript')}", ""]
    out += [f"- **{name}:** {escape_md(value)}" for name, value in _header_rows(header)]
    out.append("")
    for line in lines:
        out.append(f"`[{timestamp(line.start_ms)}]` **{escape_md(line.speaker)}:** "
                   f"{escape_md(line.text)}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def escape_md(text: str) -> str:
    """Escape the characters that would otherwise format (or inject HTML into) Markdown."""
    return MD_ESCAPE.sub(r"\\\1", text or "")


def _srt(lines: list[ExportLine]) -> str:
    out = []
    for index, line in enumerate(lines, start=1):
        end = max(line.end_ms, line.start_ms + 1)
        out.append(str(index))
        out.append(f"{timestamp(line.start_ms, srt=True)} --> {timestamp(end, srt=True)}")
        out.append(f"{line.speaker}: {line.text}" if line.speaker else line.text)
        out.append("")
    return "\n".join(out)


def _json(header: ExportHeader, lines: list[ExportLine]) -> str:
    return json.dumps({"header": header.as_dict(),
                       "lines": [line.as_dict() for line in lines]},
                      indent=2, ensure_ascii=False) + "\n"
