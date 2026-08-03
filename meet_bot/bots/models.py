import secrets
import string
from datetime import timedelta

from django.db import models
from django.utils import timezone


def generate_object_id(prefix: str, length: int = 16) -> str:
    """Return a public id like 'mtg_A1b2...'. Keeps internal DB primary keys private."""
    suffix = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(length))
    return f"{prefix}{suffix}"


class Meeting(models.Model):
    """A single meeting session for one Google Meet URL. Owns the shared transcript."""

    OBJECT_ID_PREFIX = "mtg_"

    class State(models.TextChoices):
        ACTIVE = "active", "Active"
        ENDED = "ended", "Ended"

    object_id = models.CharField(max_length=32, unique=True, editable=False)
    meeting_url = models.CharField(max_length=2048)
    state = models.CharField(max_length=16, choices=State.choices, default=State.ACTIVE)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    # Per-turn responder election (P15). The "turn marker" is the timestamp_ms of the last
    # human utterance that has been claimed; `active_responder` is the bot object_id that won.
    active_responder_turn = models.BigIntegerField(default=0)
    active_responder = models.CharField(max_length=32, blank=True, default="")

    opening_done = models.BooleanField(default=False)

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def has_active_transcriber(self) -> bool:
        """
        True only if a transcriber bot is CURRENTLY ALIVE for this meeting.

        "Alive" means: role is transcriber, it hasn't ended/failed, AND it sent a heartbeat
        recently. The heartbeat check is what stops a killed/ghost transcriber from blocking
        a new bot from becoming the transcriber. See Bot.HEARTBEAT_TIMEOUT_SECONDS.
        """
        cutoff = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS)
        return self.bots.filter(
            role=Bot.Role.TRANSCRIBER,
            state__in=[Bot.State.READY, Bot.State.JOINING, Bot.State.JOINED],
            last_heartbeat__gte=cutoff,
        ).exists()

    def __str__(self) -> str:
        return f"{self.object_id} ({self.meeting_url})"


class Bot(models.Model):
    """One bot instance that joins a meeting. Exactly one active TRANSCRIBER per meeting."""

    OBJECT_ID_PREFIX = "bot_"

    # If a running bot hasn't updated its heartbeat within this many seconds, it is treated
    # as dead (its process was killed/crashed). Used by Meeting.has_active_transcriber.
    HEARTBEAT_TIMEOUT_SECONDS = 60

    class Role(models.TextChoices):
        TRANSCRIBER = "transcriber", "Transcriber"
        LISTENER = "listener", "Listener"

    class State(models.TextChoices):
        READY = "ready", "Ready"
        JOINING = "joining", "Joining"
        JOINED = "joined", "Joined"
        ENDED = "ended", "Ended"
        FAILED = "failed", "Failed"

    object_id = models.CharField(max_length=32, unique=True, editable=False)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="bots")
    name = models.CharField(max_length=255, default="Meet Bot")
    role = models.CharField(max_length=16, choices=Role.choices)
    state = models.CharField(max_length=16, choices=State.choices, default=State.READY)
    settings = models.JSONField(default=dict, blank=True)
    last_heartbeat = models.DateTimeField(null=True, blank=True)  # "I'm still running" timestamp
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    can_speak = models.BooleanField(default=False)
    system_prompt = models.TextField(blank=True, default="")

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.name} [{self.role}] in {self.meeting.object_id}"


class Participant(models.Model):
    """A person (or bot) seen in the meeting. Unique per (meeting, uuid)."""

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="participants")
    uuid = models.CharField(max_length=255)  # platform/device id from the Meet DOM
    full_name = models.CharField(max_length=255, null=True, blank=True)
    is_host = models.BooleanField(default=False)
    is_bot = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["meeting", "uuid"], name="unique_participant_per_meeting"
            )
        ]

    def __str__(self) -> str:
        return self.full_name or self.uuid


class Utterance(models.Model):
    """One finalized caption line, attributed to a participant, scoped to the meeting."""

    class Source(models.TextChoices):
        CLOSED_CAPTION = "closed_caption", "Closed Caption"
        DEEPGRAM = "deepgram", "Deepgram STT"
        WHISPER = "whisper", "OpenAI Whisper STT"
        # Future: DEEPGRAM, WHISPER (see REQUIREMENT.md §9)

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="utterances")
    participant = models.ForeignKey(
        Participant, on_delete=models.PROTECT, related_name="utterances"
    )
    text = models.TextField()
    timestamp_ms = models.BigIntegerField()  # utterance start, epoch milliseconds
    duration_ms = models.IntegerField(default=0)
    is_final = models.BooleanField(default=True)
    source = models.CharField(
        max_length=20, choices=Source.choices, default=Source.CLOSED_CAPTION
    )
    source_uuid = models.CharField(max_length=255, unique=True)  # dedup/upsert key
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["timestamp_ms"]

    def __str__(self) -> str:
        return f"{self.participant}: {self.text[:40]}"
