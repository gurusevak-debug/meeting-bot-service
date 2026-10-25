from rest_framework import serializers

from .models import Bot, Meeting, Recording, Utterance

VOICE_STATUS_KEYS = ("state", "last_error", "updated_at")
SYSTEM_PROMPT_NOT_SUPPORTED = "Not supported: the prompt is configured in the Cygnus workflow."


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
        ]

    def get_voice(self, bot: Bot) -> dict:
        """Voice_Status for speaking bots. Copies only known keys so nothing else leaks."""
        if not bot.can_speak:
            return {}
        voice = (bot.settings or {}).get("voice") or {}
        return {key: voice[key] for key in VOICE_STATUS_KEYS if key in voice}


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

    def validate(self, attrs: dict) -> dict:
        # Key presence, any value (incl. null/""): older clients may still send it (Req 8.3).
        if "system_prompt" in self.initial_data:
            raise serializers.ValidationError({"system_prompt": SYSTEM_PROMPT_NOT_SUPPORTED})
        return attrs

    def validate_meeting_url(self, value):
        if "meet.google.com" not in value:
            raise serializers.ValidationError("Only Google Meet URLs are supported.")
        return value
