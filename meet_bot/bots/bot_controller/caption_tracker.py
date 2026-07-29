# caption_tracker.py
import logging
import time
from dataclasses import dataclass
from typing import Optional

logger = logging.getLogger(__name__)


@dataclass
class _SpeakerState:
    caption_id: int
    text: str
    last_change: float
    finalized: bool
    last_final_text: str
    name: Optional[str]


class CaptionTracker:
    """
    Turns the raw caption rows on screen into caption 'events' for the ClosedCaptionManager.

    Our adapter's read_captions() returns one row per on-screen caption (one per speaker
    currently displaying a caption), and Google Meet keeps rewriting each row's text while
    that person talks. This tracker decides, independently for each speaker, when a caption
    is 'finished':

      * a speaker's row text keeps changing                  -> still live (is_final=False)
      * a speaker's row text is unchanged for stable_seconds  -> finished (is_final=True)
      * a speaker's row disappears from the screen            -> whatever they had is finished
      * flush()                                               -> force-finish every live
                                                                  caption (at meeting end)

    Speakers are tracked independently by speaker_id, so two people talking at the same time
    never get merged into one caption line.
    """

    def __init__(self, stable_seconds: float = 3.0, time_func=time.monotonic) -> None:
        self._stable_seconds = stable_seconds
        self._now = time_func
        self._speakers: dict[str, _SpeakerState] = {}

    def observe(self, rows: list[dict]) -> list[dict]:
        """Feed the latest on-screen caption rows. Returns events for the manager."""
        now = self._now()
        events: list[dict] = []
        present_ids: set[str] = set()

        for row in rows:
            text = (row.get("text") or "").strip()
            if not text:
                continue

            sid = row["speaker_id"]
            name = row.get("speaker_name")
            present_ids.add(sid)

            state = self._speakers.get(sid)

            # First time we've seen this speaker: start their first line.
            if state is None:
                state = _SpeakerState(
                    caption_id=1, text=text, last_change=now,
                    finalized=False, last_final_text="", name=name,
                )
                self._speakers[sid] = state
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Their previous line already finished.
            if state.finalized:
                # Google Meet leaves a finished caption on screen. If it's the SAME text we
                # already finalized, it is NOT a new utterance -> ignore it. (This is the line
                # that used to mint a fresh caption_id every poll and flood the table.)
                if text == state.last_final_text:
                    continue
                # Genuinely new words from this speaker -> start a new line.
                state.caption_id += 1
                state.text = text
                state.last_change = now
                state.finalized = False
                state.name = name
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Line is still live and the text grew/changed -> keep it live.
            if text != state.text:
                state.text = text
                state.last_change = now
                state.name = name
                events.append(self._event(sid, state, is_final=False, text=text))
                continue

            # Text hasn't changed for long enough -> finish it.
            if (now - state.last_change) >= self._stable_seconds:
                event = self._finalize(sid, state)
                if event is not None:
                    events.append(event)

        # Any tracked speaker who wasn't on screen this round is done talking.
        for sid, state in self._speakers.items():
            if sid in present_ids or state.finalized:
                continue
            event = self._finalize(sid, state)
            if event is not None:
                events.append(event)

        return events
    
    def flush(self) -> list[dict]:
        """Force every still-live caption to finish. Use at meeting end."""
        events: list[dict] = []
        for sid, state in self._speakers.items():
            if state.finalized:
                continue
            event = self._finalize(sid, state)
            if event is not None:
                events.append(event)
        return events

    def _finalize(self, sid: str, state: "_SpeakerState") -> Optional[dict]:
        """Mark a speaker's current line finished, applying prefix-dedup, build its event."""
        state.finalized = True
        out = state.text
        if state.last_final_text and state.text.startswith(state.last_final_text):
            out = state.text[len(state.last_final_text):].strip()
        state.last_final_text = state.text

        if not out:
            # Nothing new was actually said (e.g. Meet re-displayed an already-finalized
            # line verbatim) - don't emit an empty utterance downstream.
            return None

        return self._event(sid, state, is_final=True, text=out)

    def _event(self, sid: str, state: "_SpeakerState", is_final: bool, text: str) -> dict:
        return {
            "device_id": sid,
            "caption_id": str(state.caption_id),
            "speaker_name": state.name,
            "text": text,
            "is_final": is_final,
        }