"""HTTP Range support for audio playback (design §8; Req 19.8, 21.6).

`<audio>` needs byte ranges to seek. `range_response()` answers one range with 206 and an
unsatisfiable one with 416; a request without a Range header gets the whole file. Only a
single range is supported (multi-range replies would need multipart, which no browser needs
for audio).
"""

from __future__ import annotations

import re
from pathlib import Path

from django.http import FileResponse, HttpResponse, StreamingHttpResponse

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
BLOCK_SIZE = 64 * 1024


UNSUPPORTED = "unsupported"          # not a single byte range: serve the whole file
UNSATISFIABLE = "unsatisfiable"      # a real range, but outside the file: 416


def _parse(header: str, size: int):
    """(start, end) inclusive, or UNSUPPORTED / UNSATISFIABLE.

    Multi-range requests (`bytes=0-9,20-29`) are UNSUPPORTED: HTTP allows a server to
    ignore the header and answer with the whole file, which every audio player handles.
    """
    match = RANGE_RE.match((header or "").strip())
    if match is None:
        return UNSUPPORTED
    start_text, end_text = match.groups()
    if not start_text and not end_text:
        return UNSUPPORTED
    if not start_text:                       # bytes=-500 -> the last 500 bytes
        length = int(end_text)
        if length <= 0:
            return UNSATISFIABLE
        start = max(0, size - length)
        return start, size - 1
    start = int(start_text)
    end = int(end_text) if end_text else size - 1
    end = min(end, size - 1)
    if start > end or start >= size:
        return UNSATISFIABLE
    return start, end


class _Window:
    """Reads one byte window of a file in blocks (no whole file in memory)."""

    def __init__(self, path: Path, start: int, length: int) -> None:
        self.path = path
        self.start = start
        self.length = length

    def __iter__(self):
        remaining = self.length
        with self.path.open("rb") as handle:
            handle.seek(self.start)
            while remaining > 0:
                block = handle.read(min(BLOCK_SIZE, remaining))
                if not block:
                    return
                remaining -= len(block)
                yield block


def range_response(path: Path, range_header: str | None,
                   content_type: str = "audio/wav",
                   filename: str | None = None) -> HttpResponse:
    """A 200, 206 or 416 response for `path`, honouring one byte range."""
    size = path.stat().st_size
    if not range_header:
        response = FileResponse(path.open("rb"), content_type=content_type,
                                filename=filename or path.name)
        response["Accept-Ranges"] = "bytes"
        response["Content-Length"] = str(size)
        return response
    window = _parse(range_header, size)
    if window == UNSUPPORTED:
        return range_response(path, None, content_type, filename)
    if window == UNSATISFIABLE:
        response = HttpResponse(status=416, content_type=content_type)
        response["Content-Range"] = f"bytes */{size}"
        response["Accept-Ranges"] = "bytes"
        return response
    start, end = window
    length = end - start + 1
    response = StreamingHttpResponse(_Window(path, start, length), status=206,
                                     content_type=content_type)
    response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Content-Length"] = str(length)
    response["Accept-Ranges"] = "bytes"
    return response
