import logging
import time

logger = logging.getLogger(__name__)


class CaptionTracker:
    """
    Turns the raw caption text on screen into caption 'events' for the ClosedCaptionManager.

    Our adapter's read_captions() returns the caption text currently visible, as one block
    that Google Meet keeps changing while people talk. This tracker decides when a caption
    is 'finished':

      * text keeps changing            -> caption is still live (is_final=False)
      * text unchanged for stable_seconds -> caption is finished (is_final=True)
      * flush()                         -> force-finish the current caption (at meeting end)

    Simple on purpose: it treats the caption area as ONE evolving line and does not separate
    speakers. Proper per-speaker splitting is a future refinement (REQUIREMENT.md §9).
    """

    def __init__(self, stable_seconds: float = 3.0, time_func=time.monotonic) -> None:
        self._stable_seconds = stable_seconds
        self._now = time_func
        self._caption_id = 0
        self._text = ""
        self._last_change = 0.0
        self._finalized = True  # nothing live yet

    def observe(self, text: str) -> list[dict]:
        """Feed the latest on-screen caption text. Returns events for the manager."""
        text = (text or "").strip()
        if not text:
            return []

        now = self._now()

        if text != self._text:
            # Text changed. If the previous caption was already finished (or this is the
            # first caption), begin a brand-new caption line with a new id.
            if self._finalized:
                self._caption_id += 1
                self._finalized = False
            self._text = text
            self._last_change = now
            return [self._event(is_final=False)]

        # Text is unchanged. If it has been stable long enough, finish it.
        if not self._finalized and (now - self._last_change) >= self._stable_seconds:
            self._finalized = True
            return [self._event(is_final=True)]

        return []

    def flush(self) -> list[dict]:
        """Force the current (still-live) caption to be finished. Use at meeting end."""
        if not self._finalized and self._text:
            self._finalized = True
            return [self._event(is_final=True)]
        return []

    def _event(self, is_final: bool) -> dict:
        return {
            "device_id": "meet",            # one caption stream (no per-speaker split yet)
            "caption_id": str(self._caption_id),
            "speaker_name": None,
            "text": self._text,
            "is_final": is_final,
        }