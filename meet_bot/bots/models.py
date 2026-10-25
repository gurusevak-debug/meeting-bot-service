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

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def live_bots(self) -> "models.QuerySet[Bot]":
        """
        Bots in this meeting that are CURRENTLY ALIVE.

        "Alive" means: not ended/failed AND a heartbeat within Bot.HEARTBEAT_TIMEOUT_SECONDS.
        The heartbeat check is what stops a killed/ghost bot from blocking a new one.
        """
        cutoff = timezone.now() - timedelta(seconds=Bot.HEARTBEAT_TIMEOUT_SECONDS)
        return self.bots.filter(
            state__in=[Bot.State.READY, Bot.State.JOINING, Bot.State.JOINED],
            last_heartbeat__gte=cutoff,
        )

    def has_active_transcriber(self) -> bool:
        """True only if a live transcriber bot exists for this meeting."""
        return self.live_bots().filter(role=Bot.Role.TRANSCRIBER).exists()

    def live_speaking_bot(self) -> "Bot | None":
        """The live `can_speak` bot holding this meeting's speaking claim, if any (Req 3)."""
        return self.live_bots().filter(can_speak=True).order_by("created_at", "id").first()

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


class Recording(models.Model):
    """One audio recording of a meeting, made by its transcriber bot (P22).

    A meeting can have several: a new transcriber (after the old one died) starts a new file.
    `file_path` is relative to settings.RECORDINGS_DIR (see bots/recordings.py), and
    `meeting_key` (the Meet code) lets every session of one meeting URL be found together.
    """

    OBJECT_ID_PREFIX = "rec_"

    class State(models.TextChoices):
        RECORDING = "recording", "Recording"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    object_id = models.CharField(max_length=32, unique=True, editable=False)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="recordings")
    bot = models.ForeignKey(Bot, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name="recordings")
    meeting_key = models.CharField(max_length=128, db_index=True)
    file_path = models.CharField(max_length=1024)
    state = models.CharField(max_length=16, choices=State.choices, default=State.RECORDING)
    sample_rate = models.IntegerField()
    channels = models.IntegerField(default=1)
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.BigIntegerField(default=0)
    size_bytes = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["started_at", "id"]

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def mark_finished(self, duration_ms: int, size_bytes: int) -> None:
        """Close the row once the file is final. No audio at all counts as FAILED."""
        self.state = self.State.COMPLETED if duration_ms > 0 else self.State.FAILED
        self.duration_ms = duration_ms
        self.size_bytes = size_bytes
        self.ended_at = timezone.now()
        self.save(update_fields=["state", "duration_ms", "size_bytes", "ended_at", "updated_at"])

    def __str__(self) -> str:
        return f"{self.object_id} ({self.file_path})"
