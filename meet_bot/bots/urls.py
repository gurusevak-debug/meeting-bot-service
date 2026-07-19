from rest_framework.routers import DefaultRouter

from .views import BotViewSet, MeetingViewSet

router = DefaultRouter()
router.register(r"meetings", MeetingViewSet, basename="meetings")
router.register(r"bots", BotViewSet, basename="bots")  # was "bot" (singular) — spec says /api/bots/

app_name = "bots"
urlpatterns = router.urls
