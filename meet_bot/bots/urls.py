from rest_framework.routers import DefaultRouter

from .views import BotViewSet, MeetingViewSet, RecordingViewSet

router = DefaultRouter()
router.register(r"meetings", MeetingViewSet, basename="meetings")
router.register(r"bots", BotViewSet, basename="bots")  # was "bot" (singular) — spec says /api/bots/
router.register(r"recordings", RecordingViewSet, basename="recordings")

app_name = "bots"
urlpatterns = router.urls
