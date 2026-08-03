import logging

from bots.models import Meeting, Participant, Utterance

logger = logging.getLogger(__name__)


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
        participant, _created = Participant.objects.get_or_create(
            meeting=self.meeting,
            uuid=payload["device_id"],
            defaults={"full_name": payload.get("full_name")},
        )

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