import logging
import secrets
import string
from datetime import datetime, timedelta

from django.conf import settings as django_settings
from django.db import models
from django.utils import timezone

from bots.recordings import meeting_storage_key

logger = logging.getLogger(__name__)


def generate_object_id(prefix: str, length: int = 16) -> str:
    """Return a public id like 'mtg_A1b2...'. Keeps internal DB primary keys private."""
    suffix = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(length))
    return f"{prefix}{suffix}"


class Meeting(models.Model):
    """One occurrence of a Google Meet URL (a sitting of the meeting). Owns the transcript.

    All URL variants of one Meet code share `meeting_key`; at most one occurrence per key is
    ACTIVE, and occurrences are numbered 1..N per (key, Display_Time_Zone date).
    `occurrence_date`/`occurrence_index` are nullable so rows created outside the join
    service (tests, legacy paths) never collide in `unique_occurrence_index` (NULLs are
    distinct); the join service sets them.
    """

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
    # ---- occurrence fields (post-meeting-llm-transcript Req 1) ----
    meeting_key = models.CharField(max_length=128, db_index=True, blank=True, default="")
    occurrence_date = models.DateField(null=True, blank=True)  # Display_Time_Zone date
    occurrence_index = models.PositiveIntegerField(null=True, blank=True)
    title = models.CharField(max_length=200, blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)  # first admission
    reopen_count = models.PositiveSmallIntegerField(default=0)
    post_process = models.BooleanField(default=True)
    options = models.JSONField(default=dict, blank=True)  # translate_to, language_hints, callback_urls
    flags = models.JSONField(default=dict, blank=True)    # *_unavailable, merged_on_migration, ...
    evidence_hold = models.BooleanField(default=True)
    # The version shown by default (Req 13.7, 13.8); set by the pipeline in a later task.
    current_transcript = models.ForeignKey("FinalTranscript", null=True, blank=True,
                                           on_delete=models.SET_NULL, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["meeting_key"], condition=models.Q(state="active"),
                name="one_active_occurrence_per_key",
            ),
            models.UniqueConstraint(
                fields=["meeting_key", "occurrence_date", "occurrence_index"],
                name="unique_occurrence_index",
            ),
        ]
        indexes = [models.Index(fields=["meeting_key", "-created_at"],
                                name="bots_meeting_key_created")]

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        if not self.meeting_key and self.meeting_url:
            # Keeps the one-ACTIVE-per-key constraint keyed correctly for every creation path.
            self.meeting_key = meeting_storage_key(self.meeting_url)
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "meeting_key"}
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

    def has_admitted_transcriber(self) -> bool:
        """True only if a live transcriber is actually INSIDE the meeting.

        A transcriber still waiting in the lobby (or turned away there) keeps its heartbeat
        going, so it is live, but it transcribes nothing. Listeners that are inside use this
        to take the role from it, so the first bot admitted always transcribes.
        """
        return self.live_bots().filter(role=Bot.Role.TRANSCRIBER,
                                       admitted_at__isnull=False).exists()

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

    class EndReason(models.TextChoices):
        """Why a bot left (Req 5.1). Blank = still running, or a legacy bot."""

        NEVER_ADMITTED = "never_admitted", "Never admitted"
        MEETING_ENDED = "meeting_ended", "Meeting ended"
        CONNECTION_LOST = "connection_lost", "Connection lost"
        ALONE = "alone", "Alone in the meeting"
        MAX_DURATION = "max_duration", "Max duration reached"
        STOPPED = "stopped", "Stopped"
        ERROR = "error", "Error"
        LOST_HEARTBEAT = "lost_heartbeat", "Lost heartbeat"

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
    end_reason = models.CharField(max_length=24, choices=EndReason.choices, blank=True,
                                  default="")
    promoted_at = models.DateTimeField(null=True, blank=True)  # listener -> transcriber
    admitted_at = models.DateTimeField(null=True, blank=True)  # first seen inside the meeting
    demoted_at = models.DateTimeField(null=True, blank=True)   # transcriber -> listener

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

    class Integrity(models.TextChoices):
        UNKNOWN = "unknown", "Unknown"
        OK = "ok", "OK"
        FAILED = "failed", "Failed"

    class Usable(models.TextChoices):
        UNKNOWN = "unknown", "Unknown"
        YES = "yes", "Yes"
        NO = "no", "No"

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
    host = models.CharField(max_length=255, blank=True, default="")  # machine holding the file
    # 1 = recorded before the occurrence/timing rework (P23); 2 = current timing rules.
    timing_version = models.PositiveSmallIntegerField(default=2)
    includes_bot_audio = models.BooleanField(default=False)  # RecordMix (bot voice mixed in)
    # ---- Audio_Fingerprint (Req 4.5-4.7), computed once by the worker ----
    # `sha256` covers the first `hashed_bytes` bytes of PCM data after the WAV `data` chunk
    # header (not the RIFF header, which a recorder rewrites when it closes the file).
    sha256 = models.CharField(max_length=64, blank=True, default="")
    hashed_bytes = models.BigIntegerField(null=True, blank=True)
    fingerprinted_at = models.DateTimeField(null=True, blank=True)
    integrity = models.CharField(max_length=16, choices=Integrity.choices,
                                 default=Integrity.UNKNOWN)
    usable = models.CharField(max_length=16, choices=Usable.choices, default=Usable.UNKNOWN)
    unusable_reason = models.CharField(max_length=64, blank=True, default="")
    audio_deleted_at = models.DateTimeField(null=True, blank=True)  # retention (Req 26)

    class Meta:
        ordering = ["started_at", "id"]

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def mark_finished(self, duration_ms: int, size_bytes: int,
                      ended_at: datetime | None = None) -> bool:
        """Close the row once the file is final; no audio at all counts as FAILED.

        A conditional `UPDATE ... WHERE state='recording'` (Req 5.11), so the bot and
        Recording_Recovery can never both close it. Returns False (and warns) when the row
        was already closed; this instance is then left unchanged.
        """
        fields = {
            "state": self.State.COMPLETED if duration_ms > 0 else self.State.FAILED,
            "duration_ms": duration_ms,
            "size_bytes": size_bytes,
            "ended_at": ended_at or timezone.now(),
            "updated_at": timezone.now(),
        }
        changed = Recording.objects.filter(pk=self.pk, state=self.State.RECORDING) \
            .update(**fields)
        if changed == 0:
            logger.warning("Recording %s was already closed (recovered?); left unchanged",
                           self.object_id)
            return False
        for name, value in fields.items():
            setattr(self, name, value)
        return True

    def __str__(self) -> str:
        return f"{self.object_id} ({self.file_path})"


class FinalTranscript(models.Model):
    """One version of an occurrence's post-meeting transcript (Req 13.1).

    Versions are numbered 1..N per meeting and never rewritten once finished; the
    occurrence's `current_transcript` points at the one shown by default. `recording_ids`
    (sorted `Recording.pk`s) is what finish_check compares to decide on a new version.
    """

    OBJECT_ID_PREFIX = "ftr_"

    class Status(models.TextChoices):
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    class SpeakerSource(models.TextChoices):
        EVENTS = "events", "Speaker events"
        LEGACY_CAPTIONS = "legacy_captions", "Legacy captions"
        NONE = "none", "None"

    object_id = models.CharField(max_length=32, unique=True, editable=False)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE,
                                related_name="final_transcripts")
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=16, choices=Status.choices)
    reason = models.CharField(max_length=64, blank=True, default="")
    provider = models.CharField(max_length=32, blank=True, default="")
    model = models.CharField(max_length=64, blank=True, default="")
    prompt_version = models.CharField(max_length=32, blank=True, default="")
    settings_snapshot = models.JSONField(default=dict, blank=True)   # no secrets
    recording_ids = models.JSONField(default=list, blank=True)
    clock_origin = models.DateTimeField(null=True, blank=True)       # Meeting_Clock origin
    languages = models.JSONField(default=list, blank=True)           # by total spoken time
    speaker_source = models.CharField(max_length=16, choices=SpeakerSource.choices,
                                      default=SpeakerSource.NONE)
    speaker_timeline_available = models.BooleanField(default=False)
    script_normalized = models.BooleanField(default=False)
    timing_legacy = models.BooleanField(default=False)
    failed_ranges = models.JSONField(default=list, blank=True)
    stats = models.JSONField(default=dict, blank=True)
    audio_seconds_sent = models.FloatField(default=0)
    text_input_tokens = models.PositiveIntegerField(default=0)
    text_output_tokens = models.PositiveIntegerField(default=0)
    cost_estimate = models.DecimalField(max_digits=10, decimal_places=4, default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["meeting", "version"]
        constraints = [models.UniqueConstraint(fields=["meeting", "version"],
                                               name="unique_ft_version")]

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.object_id} v{self.version} ({self.status})"


class MeetingAuditLog(models.Model):
    """Append-only record of notable changes to an occurrence (reopen, reprocess, deletes)."""

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="audit_logs")
    user = models.ForeignKey(django_settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                             null=True, blank=True, related_name="+")
    action = models.CharField(max_length=64)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        return f"{self.action} on {self.meeting_id}"


class Job(models.Model):
    """One post-processing job in the DB-backed queue (post-meeting-llm-transcript Req 6).

    Only `bots.transcription.jobs.JobQueue` changes these rows. At most one job per
    (kind, meeting, ref) is queued or running (`one_active_job`); rows with
    `meeting=None` are not covered by that index (NULLs are distinct), so the queue
    dedups those itself.
    """

    class Kind(models.TextChoices):
        FINISH_CHECK = "finish_check", "Finish check"
        FINGERPRINT = "fingerprint", "Fingerprint"
        TRANSCRIBE_MEETING = "transcribe_meeting", "Transcribe meeting"
        TRANSLATE = "translate", "Translate"
        CHECK_TURN = "check_turn", "Check turn"
        WEBHOOK = "webhook", "Webhook"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        FAILED = "failed", "Failed"

    ACTIVE_STATUSES = ("queued", "running")

    kind = models.CharField(max_length=32, choices=Kind.choices)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, null=True, blank=True,
                                related_name="jobs")
    ref = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED)
    # Finished unsuccessful runs; claims and stale releases don't count.
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=3)
    run_after = models.DateTimeField()
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    worker_id = models.CharField(max_length=64, blank=True, default="")
    progress = models.JSONField(default=dict, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    last_error = models.TextField(blank=True, default="")  # redacted, ≤1000 chars
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["run_after", "id"]
        constraints = [
            models.UniqueConstraint(fields=["kind", "meeting", "ref"],
                                    condition=models.Q(status__in=["queued", "running"]),
                                    name="one_active_job"),
        ]
        indexes = [models.Index(fields=["status", "run_after"], name="job_status_run_after")]

    def __str__(self) -> str:
        return f"{self.kind}#{self.pk} ({self.status})"


class SpeakerEvent(models.Model):
    """Append-only evidence of who was speaking when, captured live (Req 3.1-3.4).

    Written by `bot_controller/activity_recorder.py` from Meet's caption rows and speaking
    tiles. `at_ms` is epoch milliseconds from the bot host's clock - the same clock as
    `Recording.started_at` (Req 3.13) - so the post-meeting pipeline can line events up
    with the audio. Never updated after insert.
    """

    class Kind(models.TextChoices):
        CAPTION_START = "caption_start", "Caption start"
        CAPTION_UPDATE = "caption_update", "Caption update"
        CAPTION_END = "caption_end", "Caption end"
        TILE_SPEAKING_ON = "tile_speaking_on", "Tile speaking on"
        TILE_SPEAKING_OFF = "tile_speaking_off", "Tile speaking off"

    CAPTION_KINDS = ("caption_start", "caption_update", "caption_end")
    TILE_KINDS = ("tile_speaking_on", "tile_speaking_off")

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE,
                                related_name="speaker_events")
    participant = models.ForeignKey(Participant, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name="speaker_events")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    at_ms = models.BigIntegerField()                      # epoch ms on the bot host
    name_seen = models.CharField(max_length=255)          # display name at that moment
    block_key = models.CharField(max_length=64, blank=True, default="")   # caption block
    bot = models.ForeignKey(Bot, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name="speaker_events")               # which transcriber
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at_ms", "id"]
        indexes = [models.Index(fields=["meeting", "at_ms"], name="speaker_event_meeting_at")]

    def __str__(self) -> str:
        return f"{self.kind} {self.name_seen} @{self.at_ms}"


class ParticipantPresence(models.Model):
    """One stretch of time a person was in the occurrence (Req 3.6-3.10).

    A person who leaves and comes back gets a second row. `left_at_estimated` means the
    bot stopped watching (it left or was demoted) while the person was still there, so the
    end time is the bot's, not theirs.
    """

    class Source(models.TextChoices):
        PANEL = "panel", "People panel"
        TILES = "tiles", "Video tiles"
        CAPTION = "caption", "Captions only"

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="presences")
    participant = models.ForeignKey(Participant, on_delete=models.CASCADE,
                                    related_name="presences")
    joined_at = models.DateTimeField()
    left_at = models.DateTimeField(null=True, blank=True)
    joined_before_bot = models.BooleanField(default=False)   # already there when we arrived
    left_at_estimated = models.BooleanField(default=False)   # closed because the bot left
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.PANEL)
    bot = models.ForeignKey(Bot, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name="presences")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["joined_at", "id"]
        indexes = [models.Index(fields=["meeting", "joined_at"], name="presence_meeting_join")]

    def __str__(self) -> str:
        return f"{self.participant_id} in {self.meeting_id} from {self.joined_at}"


class UnitResult(models.Model):
    """One transcribed clip, reusable across Final_Transcript versions (Req 9.8, 14.3).

    Keyed by (clip window, model, prompt version): a reprocess with the same settings reuses
    these instead of paying for the audio again. Never updated once written.
    """

    class Status(models.TextChoices):
        OK = "ok", "OK"
        EMPTY = "empty", "Empty"
        SUSPECT = "suspect", "Suspect"
        FAILED = "failed", "Failed"
        SILENT = "silent", "Silent"

    USABLE_STATUSES = ("ok", "suspect")
    REUSABLE_STATUSES = ("ok", "empty", "suspect", "silent")

    key = models.CharField(max_length=40, db_index=True)       # units.unit_key()
    recording = models.ForeignKey(Recording, on_delete=models.CASCADE,
                                  related_name="unit_results")
    send_start_ms = models.IntegerField()
    send_end_ms = models.IntegerField()
    model = models.CharField(max_length=64)
    prompt_version = models.CharField(max_length=32)
    status = models.CharField(max_length=16, choices=Status.choices)
    text = models.TextField(blank=True, default="")
    text_original = models.TextField(blank=True, default="")   # before transliteration
    language = models.CharField(max_length=8, blank=True, default="")
    reason = models.CharField(max_length=128, blank=True, default="")
    audio_seconds = models.FloatField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["key", "model", "prompt_version"],
                                               name="unique_unit_result")]

    def __str__(self) -> str:
        return f"{self.key[:8]} {self.status}"


class SpeakerTurn(models.Model):
    """One stored Speaker_Turn of one Final_Transcript version (Req 7, 13.1). Immutable."""

    OBJECT_ID_PREFIX = "trn_"

    object_id = models.CharField(max_length=32, unique=True, editable=False)
    final_transcript = models.ForeignKey(FinalTranscript, on_delete=models.CASCADE,
                                        related_name="speaker_turns")
    participant = models.ForeignKey(Participant, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name="speaker_turns")
    label = models.CharField(max_length=255, blank=True, default="")
    # PROTECT: audio rows may not vanish under a stored transcript (design, Data Models).
    recording = models.ForeignKey(Recording, on_delete=models.PROTECT,
                                 related_name="speaker_turns")
    turn_key = models.CharField(max_length=64, blank=True, default="")  # turns.TurnDraft.key
    start_ms = models.IntegerField()                 # Meeting_Clock
    end_ms = models.IntegerField()
    sources = models.JSONField(default=list, blank=True)       # caption / tile
    confidence = models.FloatField(default=0)
    start_kind = models.CharField(max_length=16, default="raw")
    end_kind = models.CharField(max_length=16, default="raw")
    event_ids = models.JSONField(default=list, blank=True)
    ambiguous_name = models.BooleanField(default=False)
    is_bot = models.BooleanField(default=False)
    overlapping = models.BooleanField(default=False)

    class Meta:
        ordering = ["final_transcript", "start_ms", "id"]

    def save(self, *args, **kwargs) -> None:
        if not self.object_id:
            self.object_id = generate_object_id(self.OBJECT_ID_PREFIX)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.label or self.participant_id} {self.start_ms}-{self.end_ms}"


class TranscriptLine(models.Model):
    """One line of a stored Final_Transcript (Req 12). Ordered by `seq`, never rewritten."""

    class Attribution(models.TextChoices):
        TURN = "turn", "Speaker turn"
        UNKNOWN = "unknown", "Unknown speaker"

    UNKNOWN_SPEAKER = "Unknown speaker"

    final_transcript = models.ForeignKey(FinalTranscript, on_delete=models.CASCADE,
                                        related_name="lines")
    seq = models.PositiveIntegerField()
    start_ms = models.IntegerField()                 # Meeting_Clock, unpadded
    end_ms = models.IntegerField()
    participant = models.ForeignKey(Participant, on_delete=models.SET_NULL, null=True,
                                    blank=True, related_name="transcript_lines")
    speaker_name = models.CharField(max_length=255, blank=True, default="")  # snapshot
    is_bot = models.BooleanField(default=False)
    text = models.TextField()
    text_original = models.TextField(blank=True, default="")   # before transliteration
    language = models.CharField(max_length=8, blank=True, default="")
    attribution = models.CharField(max_length=16, choices=Attribution.choices,
                                   default=Attribution.TURN)
    speaker_turn = models.ForeignKey(SpeakerTurn, on_delete=models.SET_NULL, null=True,
                                     blank=True, related_name="lines")
    turn_ids = models.JSONField(default=list, blank=True)      # every turn merged in
    overlapping = models.BooleanField(default=False)
    suspect = models.BooleanField(default=False)

    class Meta:
        ordering = ["final_transcript", "seq"]
        constraints = [models.UniqueConstraint(fields=["final_transcript", "seq"],
                                               name="unique_line_seq")]

    def __str__(self) -> str:
        return f"{self.speaker_name}: {self.text[:40]}"


class Translation(models.Model):
    """One language of one Final_Transcript version (Req 15). Only stored when complete."""

    class Status(models.TextChoices):
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    final_transcript = models.ForeignKey(FinalTranscript, on_delete=models.CASCADE,
                                        related_name="translations")
    language = models.CharField(max_length=8)
    status = models.CharField(max_length=16, choices=Status.choices,
                              default=Status.PROCESSING)
    reason = models.CharField(max_length=64, blank=True, default="")
    model = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["final_transcript", "language"],
                                               name="unique_translation_language")]

    def __str__(self) -> str:
        return f"{self.language} of {self.final_transcript_id} ({self.status})"


class TranslationLine(models.Model):
    """The translated text of one Transcript_Line; speaker and timing come from the line."""

    translation = models.ForeignKey(Translation, on_delete=models.CASCADE,
                                    related_name="lines")
    line = models.ForeignKey(TranscriptLine, on_delete=models.CASCADE,
                             related_name="translations")
    text = models.TextField()

    class Meta:
        ordering = ["translation", "line__seq"]
        constraints = [models.UniqueConstraint(fields=["translation", "line"],
                                               name="unique_translation_line")]

    def __str__(self) -> str:
        return f"{self.translation_id}: {self.text[:40]}"


class WebhookDelivery(models.Model):
    """One attempt to deliver one webhook event (Req 23.5). Append-only."""

    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE,
                                related_name="webhook_deliveries")
    job = models.ForeignKey(Job, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name="webhook_deliveries")
    url = models.CharField(max_length=2048)
    event = models.CharField(max_length=64)
    delivery_id = models.CharField(max_length=64)
    attempt = models.PositiveIntegerField(default=1)
    status_code = models.IntegerField(null=True, blank=True)
    error = models.CharField(max_length=500, blank=True, default="")   # redacted
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        return f"{self.event} -> {self.status_code or self.error}"


class TurnCheck(models.Model):
    """An independent re-transcription of one Speaker_Turn's audio (Req 24.5-24.8).

    Evidence: the clip is sent with no prompt and no keywords, so the text is what the model
    hears without any of our context. Never edited; one per (turn, model).
    """

    speaker_turn = models.ForeignKey(SpeakerTurn, on_delete=models.CASCADE,
                                     related_name="checks")
    model = models.CharField(max_length=64)
    text = models.TextField(blank=True, default="")
    language = models.CharField(max_length=8, blank=True, default="")
    similarity = models.FloatField(default=0)        # 0..1 against the stored lines
    differs = models.BooleanField(default=False)     # similarity below the threshold
    reason = models.CharField(max_length=128, blank=True, default="")
    requested_by = models.ForeignKey(django_settings.AUTH_USER_MODEL,
                                     on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["speaker_turn", "model"],
                                               name="unique_turn_check")]

    def __str__(self) -> str:
        return f"check of {self.speaker_turn_id} ({self.similarity:.2f})"
