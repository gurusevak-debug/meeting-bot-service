import logging

from django.db import transaction
from django.db.models import Q

from bots.models import Bot, Meeting, Participant, Utterance

logger = logging.getLogger(__name__)


def flag_bot_participant(meeting: Meeting, display_name: str) -> Participant:
    """Mark the speaking bot's own caption speaker as is_bot so readers can tell it apart.

    Idempotent: flags every participant in the meeting whose full_name OR uuid equals the
    bot's display name (Meet may attribute its captions either way); creates one row only
    when none exists yet. Relies on Meet captioning the bot under its display name.
    """
    with transaction.atomic():
        matches = Participant.objects.filter(meeting=meeting).filter(
            Q(full_name=display_name) | Q(uuid=display_name))
        if matches.exists():
            matches.update(is_bot=True)
            return matches.order_by("pk").first()
        participant, _ = Participant.objects.get_or_create(
            meeting=meeting, uuid=display_name,
            defaults={"full_name": display_name, "is_bot": True})
        return participant


class TranscriptStore:
    """
    Saves caption payloads into the database for ONE meeting.

    Pass `store.save_utterance` as the `save_utterance_callback` when you build a
    ClosedCaptionManager, so finished captions land in the database.
    """

    def __init__(self, meeting: Meeting) -> None:
        self.meeting = meeting

    def save_utterance(self, payload: dict) -> Utterance:
        # 1) Find (or create) the participant this caption belongs to, inside THIS meeting.
        participant = self._get_or_create_participant(payload)

        # 2) If we learned the speaker's name later, keep it up to date.
        new_name = payload.get("full_name")
        if new_name and participant.full_name != new_name:
            participant.full_name = new_name
            participant.save(update_fields=["full_name"])

        # 3) Create the utterance, or update it if we already saved this source_uuid.
        utterance, _ = Utterance.objects.update_or_create(
            source_uuid=payload["source_uuid"],
            defaults={
                "meeting": self.meeting,
                "participant": participant,
                "text": payload["text"],
                "timestamp_ms": payload["timestamp_ms"],
                "duration_ms": payload["duration_ms"],
                "is_final": payload["is_final"],
                "source": payload.get("source", Utterance.Source.CLOSED_CAPTION),
            },
        )
        return utterance

    def _get_or_create_participant(self, payload: dict) -> Participant:
        """Existing participant for this device, or a new one flagged if it's a speaking bot.

        A speaking LISTENER bot lives in another process, so this transcriber only knows it
        by name in the DB (Req 2.9). The Bot lookup runs once per NEW participant, never
        per utterance.
        """
        existing = Participant.objects.filter(
            meeting=self.meeting, uuid=payload["device_id"]).first()
        if existing is not None:
            return existing
        full_name = payload.get("full_name")
        is_bot = bool(full_name) and Bot.objects.filter(
            meeting=self.meeting, can_speak=True, name=full_name).exists()
        participant, _ = Participant.objects.get_or_create(
            meeting=self.meeting,
            uuid=payload["device_id"],
            defaults={"full_name": full_name, "is_bot": is_bot},
        )
        return participant