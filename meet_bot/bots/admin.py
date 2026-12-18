from django.contrib import admin

from .models import Bot, Job, Meeting, Participant, Recording, Utterance


@admin.register(Meeting)
class MeetingAdmin(admin.ModelAdmin):
    list_display = ("object_id", "meeting_url", "state", "created_at", "ended_at")
    list_filter = ("state",)
    search_fields = ("object_id", "meeting_url")


@admin.register(Bot)
class BotAdmin(admin.ModelAdmin):
    list_display = ("object_id", "name", "role", "state", "meeting", "created_at")
    list_filter = ("role", "state")
    search_fields = ("object_id", "name")


@admin.register(Participant)
class ParticipantAdmin(admin.ModelAdmin):
    list_display = ("uuid", "full_name", "is_host", "is_bot", "meeting")
    list_filter = ("is_host", "is_bot")
    search_fields = ("uuid", "full_name")


@admin.register(Utterance)
class UtteranceAdmin(admin.ModelAdmin):
    list_display = ("participant", "short_text", "timestamp_ms", "is_final", "source", "meeting")
    list_filter = ("source", "is_final")
    search_fields = ("text", "source_uuid")

    @admin.display(description="text")
    def short_text(self, obj) -> str:
        return obj.text[:60]


@admin.register(Recording)
class RecordingAdmin(admin.ModelAdmin):
    list_display = ("object_id", "meeting_key", "state", "duration_ms", "size_bytes",
                    "started_at", "meeting", "bot")
    list_filter = ("state",)
    search_fields = ("object_id", "meeting_key", "file_path", "meeting__meeting_url")


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    """Read-only view of the post-processing queue; only the JobQueue changes jobs."""

    list_display = ("id", "kind", "status", "meeting", "ref", "attempts", "run_after",
                    "worker_id", "finished_at")
    list_filter = ("kind", "status")
    search_fields = ("ref", "meeting__object_id", "worker_id")

    def has_add_permission(self, request) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False
