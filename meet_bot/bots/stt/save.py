from bots.bot_controller.transcript_store import TranscriptStore
from bots.models import Meeting, Utterance

_SOURCE = {"deepgram": Utterance.Source.DEEPGRAM, "whisper": Utterance.Source.WHISPER}


def save_stt_segments(meeting: Meeting, segments: list[dict], *, provider: str,
                      chunk_start_ms: int) -> None:
    store = TranscriptStore(meeting)
    source = _SOURCE.get(provider, Utterance.Source.CLOSED_CAPTION)
    for i, seg in enumerate(segments):
        if not (seg.get("text") or "").strip():
            continue
        store.save_utterance({
            "device_id": seg.get("speaker") or "stt",
            "full_name": seg.get("speaker"),
            "text": seg["text"],
            "timestamp_ms": chunk_start_ms + seg.get("start_ms", 0),
            "duration_ms": seg.get("duration_ms", 0),
            "is_final": True,
            "source": source,
            # stable + unique per (chunk, segment): re-running the same chunk upserts, never dupes
            "source_uuid": f"stt-{provider}-{chunk_start_ms}-{i}",
        })