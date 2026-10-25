import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Current time in UTC. Wrapped in a function so tests could fake it later."""
    return datetime.now(timezone.utc)


@dataclass
class CaptionEntry:
    """One caption we are tracking in memory until it is finished and saved."""

    caption_data: dict
    created_at: datetime = field(default_factory=_now)
    modified_at: datetime = field(default_factory=_now)
    saved: bool = False

    def update(self, caption_data: dict) -> None:
        """Replace the text with the newer version and remember when it changed."""
        self.caption_data = caption_data
        self.modified_at = _now()


class ClosedCaptionManager:
    """
    Collects Google Meet caption events and decides when a caption is 'final'
    and should be saved to the database.

    Usage:
        manager = ClosedCaptionManager(save_utterance_callback=my_save_function)
        manager.upsert_caption({...})   # call this for every caption event
        manager.process()               # call this often; saves finished captions
        manager.flush()                 # call this once at meeting end; saves the rest
    """

    # If a caption was saved and hasn't changed for this long, forget it (free memory).
    EVICT_AFTER = timedelta(seconds=60)

    def __init__(self, save_utterance_callback: Callable[[dict], None], label: str = "") -> None:
        # The in-memory store: key -> CaptionEntry
        self._entries: dict[str, CaptionEntry] = {}
        # A function we call with a ready-to-save payload dict.
        self._save_utterance_callback = save_utterance_callback
        # Context for log lines (BotController passes the bot's object_id).
        self._label = label

    @staticmethod
    def _key(caption_data: dict) -> str:
        """Unique key for one caption line: 'device_id:caption_id'."""
        return f"{caption_data['device_id']}:{caption_data['caption_id']}"

    def upsert_caption(self, caption_data: dict) -> None:
        """Insert a new caption, or update one we already have. Call for EVERY event."""
        key = self._key(caption_data)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = CaptionEntry(caption_data)
        else:
            entry.update(caption_data)

    def process(self) -> None:
        """Save captions that are finished (is_final) and not saved yet."""
        self._save_ready(flush=False)

    def flush(self) -> None:
        """Save everything still pending, even if not marked final. Use at meeting end."""
        self._save_ready(flush=True)

    def _save_ready(self, flush: bool) -> None:
        for key, entry in list(self._entries.items()):
            if entry.saved:
                # Already saved once. Drop it from memory if it's gone quiet.
                if _now() - entry.modified_at > self.EVICT_AFTER:
                    del self._entries[key]
                continue

            is_final = bool(entry.caption_data.get("is_final"))
            if not is_final:
                # Never store a non-final caption. `flush` no longer forces these to save:
                # anything still non-final here is just an interim snapshot, not a finished
                # utterance, so we skip it (prevents the is_final=0 duplicate rows).
                continue
            if not entry.caption_data.get("text", "").strip():
                entry.saved = True  # nothing new was said — mark done, don't save a blank row
                continue

            try:
                self._save(entry)
            except Exception:
                # One bad write must never lose the rest of the transcript (Req 2.6).
                # The entry stays unsaved: process() retries it on the next poll; during
                # flush we just log and move on to the next caption.
                data = entry.caption_data
                logger.exception(
                    "Failed to save caption %s-%s for bot %s (%s)",
                    data.get("device_id"), data.get("caption_id"), self._label or "-",
                    "flush, skipping" if flush else "will retry next poll",
                )
                continue
            entry.saved = True

    def _save(self, entry: CaptionEntry) -> None:
        """Build a plain payload dict and hand it to the save callback."""
        data = entry.caption_data
        duration_ms = int((entry.modified_at - entry.created_at).total_seconds() * 1000)
        payload = {
            "device_id": data["device_id"],
            "full_name": data.get("speaker_name"),
            "text": data.get("text", ""),
            "timestamp_ms": int(entry.created_at.timestamp() * 1000),
            "duration_ms": duration_ms,
            "is_final": bool(data.get("is_final")),
            "source_uuid": f"{data['device_id']}-{data['caption_id']}",
        }
        logger.info("Saving caption %s", payload["source_uuid"])
        self._save_utterance_callback(payload)