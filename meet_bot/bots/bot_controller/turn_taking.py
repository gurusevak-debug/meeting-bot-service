import time
from django.conf import settings
from bots.models import Meeting, Utterance, Participant


def _last_human_utterance(meeting: Meeting) -> Utterance | None:
    """Most recent utterance NOT produced by a bot (is_bot=False)."""
    return (
        meeting.utterances.filter(participant__is_bot=False)
        .order_by("-timestamp_ms")
        .first()
    )


def turn_boundary_reached(meeting: Meeting, now_ms: int | None = None) -> bool:
    """True if TURN_SILENCE_SECONDS has passed since the last HUMAN utterance ended."""
    last = _last_human_utterance(meeting)
    if last is None:
        return False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    ended_ms = last.timestamp_ms + (last.duration_ms or 0)
    return (now_ms - ended_ms) >= settings.TURN_SILENCE_SECONDS * 1000


def claim_turn(meeting: Meeting, bot_identity: str) -> bool:
    """Atomically claim the right to respond to the CURRENT turn. True only for the winner.

    The current turn is identified by the last human utterance's timestamp_ms. The claim is a
    single `UPDATE meeting SET active_responder_turn=marker WHERE active_responder_turn != marker`
    — the database, not Python, decides the single winner, so this is safe under concurrent
    calls from many bot processes.
    """
    last = _last_human_utterance(meeting)
    if last is None:
        return False                      # no human turn to respond to yet
    turn_marker = last.timestamp_ms
    claimed = (
        Meeting.objects.filter(pk=meeting.pk)
        .exclude(active_responder_turn=turn_marker)
        .update(active_responder_turn=turn_marker, active_responder=bot_identity)
    )
    return claimed == 1


def mark_bot_participant(meeting: Meeting, display_name: str) -> int:
    """Flag the Participant(s) whose name matches the bot's display name as is_bot=True.

    Google Meet attributes the bot's own captions to a participant named exactly `display_name`
    (the bot's `Bot.name`). Marking it lets turn_boundary_reached ignore the bot's own speech.
    NOTE: relies on Meet showing the bot under that exact name; if Meet renames it, adjust here.
    """
    return Participant.objects.filter(
        meeting=meeting, full_name=display_name, is_bot=False
    ).update(is_bot=True)
