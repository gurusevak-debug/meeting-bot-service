from rest_framework import serializers

from .models import Bot, Meeting, Utterance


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
        ]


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

    system_prompt = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=2000
    )

    def validate(self, data):
        if data.get("system_prompt") and not data.get("can_speak"):
            raise serializers.ValidationError(
                "system_prompt is only allowed when can_speak is true."
            )
        return data

    def validate_meeting_url(self, value):
        if "meet.google.com" not in value:
            raise serializers.ValidationError("Only Google Meet URLs are supported.")
        return value
    