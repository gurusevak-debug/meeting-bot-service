from rest_framework import serializers

from django.conf import settings

from .models import Bot, Meeting, Recording, Utterance
from .services.occurrences import MAX_OPTION_ENTRIES, invalid_languages

VOICE_STATUS_KEYS = ("state", "last_error", "updated_at")
SYSTEM_PROMPT_NOT_SUPPORTED = "Not supported: the prompt is configured in the Cygnus workflow."


def _validate_language_codes(codes: list[str]) -> list[str]:
    """Normalize to lower case, drop duplicates, reject codes not allowed (Req 15.4)."""
    normalized = list(dict.fromkeys(code.strip().lower() for code in codes))
    bad = invalid_languages(normalized, settings.TRANSCRIPT_ALLOWED_LANGUAGES)
    if bad:
        raise serializers.ValidationError(f"Unsupported language code(s): {', '.join(bad)}.")
    return normalized


class MeetingSerializer(serializers.ModelSerializer):
    """Public shape of a Meeting. Explicit fields only — never expose the numeric id."""

    class Meta:
        model = Meeting
        fields = [
            "object_id",
            "meeting_url",
            "state",
            "created_at",
            "updated_at",
            "ended_at",
        ]


class BotSerializer(serializers.ModelSerializer):
    """Public shape of a Bot. `meeting` is the meeting's public object_id, not its PK."""

    meeting = serializers.CharField(source="meeting.object_id", read_only=True)
    voice = serializers.SerializerMethodField()
    join = serializers.SerializerMethodField()

    class Meta:
        model = Bot
        fields = [
            "object_id",
            "meeting",
            "name",
            "role",
            "state",
            "created_at",
            "updated_at",
            "can_speak",
            "voice",
            "join",
        ]

    def get_voice(self, bot: Bot) -> dict:
        """Voice_Status for speaking bots. Copies only known keys so nothing else leaks."""
        if not bot.can_speak:
            return {}
        voice = (bot.settings or {}).get("voice") or {}
        return {key: voice[key] for key in VOICE_STATUS_KEYS if key in voice}

    def get_join(self, bot: Bot) -> dict:
        """How the guest join went (TASK-003): outcome, pace and one entry per attempt.

        outcome: asked | admitted | refused_by_google | denied; an attempt's outcome:
        asked, in_meeting, refused_on_load, refused_after_ask, denied, unanswered,
        page_not_ready,
        no_name_box, no_join_button or error ("then" says what happened later while it
        waited).
        Only known keys are copied.
        """
        join = (bot.settings or {}).get("join") or {}
        if not isinstance(join, dict):
            return {}
        attempt_keys = ("attempt", "outcome", "pace", "started_at", "seconds",
                        "asked_after_seconds", "then")
        attempts = [{k: a[k] for k in attempt_keys if k in a}
                    for a in join.get("attempts") or [] if isinstance(a, dict)]
        return {"outcome": join.get("outcome"), "pace": join.get("pace"),
                "attempts": attempts} if join else {}


class RecordingSerializer(serializers.ModelSerializer):
    """Public shape of a meeting audio Recording. `file_path` is relative to RECORDINGS_DIR."""

    meeting = serializers.CharField(source="meeting.object_id", read_only=True)
    meeting_url = serializers.CharField(source="meeting.meeting_url", read_only=True)
    bot = serializers.CharField(source="bot.object_id", read_only=True, allow_null=True,
                                default=None)
    audio_url = serializers.SerializerMethodField()

    class Meta:
        model = Recording
        fields = [
            "object_id",
            "meeting",
            "meeting_url",
            "meeting_key",
            "bot",
            "state",
            "file_path",
            "sample_rate",
            "channels",
            "started_at",
            "ended_at",
            "duration_ms",
            "size_bytes",
            "audio_url",
        ]

    def get_audio_url(self, recording: Recording) -> str:
        return f"/api/recordings/{recording.object_id}/audio/"


class TranscriptLineSerializer(serializers.Serializer):
    """
    One line of a meeting transcript.

    Not a 1:1 ModelSerializer on Utterance: we deliberately expose only the fields a
    transcript reader needs (see REQUIREMENT.md §8 Task 3), never the internal `id`.
    """

    speaker = serializers.CharField()
    text = serializers.CharField()
    timestamp_ms = serializers.IntegerField()
    duration_ms = serializers.IntegerField()
    is_final = serializers.BooleanField()


class JoinRequestSerializer(serializers.Serializer):
    """Validates the POST body for starting a bot."""

    meeting_url = serializers.CharField(max_length=2048)
    name = serializers.CharField(max_length=255, required=False, default="Meet Bot")
    max_seconds = serializers.IntegerField(
        required=False, default=3600, min_value=10, max_value=86400
    )
    can_speak = serializers.BooleanField(required=False, default=False)
    # Occurrence options (post-meeting-llm-transcript Req 17.1). Merged into the occurrence
    # by the Join_Service; see bots/services/join.py.
    title = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    post_process = serializers.BooleanField(required=False, allow_null=True, default=None)
    translate_to = serializers.ListField(child=serializers.CharField(max_length=8),
                                         required=False, default=list,
                                         max_length=MAX_OPTION_ENTRIES)
    language_hints = serializers.ListField(child=serializers.CharField(max_length=8),
                                           required=False, default=list,
                                           max_length=MAX_OPTION_ENTRIES)
    # Accepted and stored only; the outbound URL guard comes with webhooks (task 7.4).
    callback_url = serializers.URLField(max_length=2048, required=False, allow_blank=True,
                                        default="")

    def validate_translate_to(self, value: list[str]) -> list[str]:
        return _validate_language_codes(value)

    def validate_language_hints(self, value: list[str]) -> list[str]:
        return _validate_language_codes(value)

    def validate(self, attrs: dict) -> dict:
        # Key presence, any value (incl. null/""): older clients may still send it (Req 8.3).
        if "system_prompt" in self.initial_data:
            raise serializers.ValidationError({"system_prompt": SYSTEM_PROMPT_NOT_SUPPORTED})
        return attrs

    def validate_meeting_url(self, value):
        if "meet.google.com" not in value:
            raise serializers.ValidationError("Only Google Meet URLs are supported.")
        return value
