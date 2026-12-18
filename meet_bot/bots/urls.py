from django.urls import path
from rest_framework.routers import DefaultRouter

from . import evidence, transcript_views
from .views import BotViewSet, MeetingViewSet, RecordingViewSet

router = DefaultRouter()
router.register(r"meetings", MeetingViewSet, basename="meetings")
router.register(r"bots", BotViewSet, basename="bots")  # was "bot" (singular) — spec says /api/bots/
router.register(r"recordings", RecordingViewSet, basename="recordings")

app_name = "bots"

# The Transcript_API (post-meeting-llm-transcript Req 18, 22). These are token- or
# staff-session-only; the router's caption endpoints keep their current auth posture.
transcript_urlpatterns = [
    path("occurrences/", transcript_views.occurrences, name="occurrences"),
    path("meetings/<str:object_id>/final-transcript/", transcript_views.final_transcript,
         name="final-transcript"),
    path("meetings/<str:object_id>/best-transcript/", transcript_views.best_transcript,
         name="best-transcript"),
    path("meetings/<str:object_id>/processing/", transcript_views.processing,
         name="processing"),
    path("meetings/<str:object_id>/reprocess/", transcript_views.reprocess,
         name="reprocess"),
    path("meetings/<str:object_id>/translations/", transcript_views.translations,
         name="translations"),
    path("meetings/<str:object_id>/export/", transcript_views.export, name="export"),
    # Per-person proof (Req 24).
    path("meetings/<str:object_id>/people/", evidence.people, name="people"),
    path("meetings/<str:object_id>/people/<int:participant_pk>/turns/",
         evidence.person_turns, name="person-turns"),
    path("meetings/<str:object_id>/evidence/", evidence.evidence, name="evidence"),
    path("turns/<str:turn_object_id>/clip/", evidence.turn_clip, name="turn-clip"),
    path("turns/<str:turn_object_id>/check/", evidence.check_turn, name="turn-check"),
]

urlpatterns = transcript_urlpatterns + router.urls
