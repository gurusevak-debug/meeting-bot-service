from bots.models import Meeting


def build_context(meeting: Meeting, limit: int = 20) -> list[dict]:
    """Return the meeting's most recent utterances (oldest-first) as plain dicts."""
    rows = (
        meeting.utterances.select_related("participant")
        .order_by("-timestamp_ms")[:limit]
    )
    rows = list(reversed(rows))
    return [
        {"speaker": (u.participant.full_name or u.participant.uuid), "text": u.text}
        for u in rows
    ]