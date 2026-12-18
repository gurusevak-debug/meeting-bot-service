"""Dashboard URLs (design §9). Everything is under /dashboard/."""

from __future__ import annotations

from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

app_name = "dashboard"

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", auth_views.LoginView.as_view(
        template_name="dashboard/login.html", redirect_authenticated_user=True),
        name="login"),
    # POST only (Req 19.1): a GET must not log anybody out.
    path("logout/", auth_views.LogoutView.as_view(next_page="dashboard:login"),
         name="logout"),
    path("join/", views.join_page, name="join"),
    path("series/<str:meeting_key>/", views.series, name="series"),
    path("meetings/<str:object_id>/", views.meeting_page, name="meeting"),
    path("meetings/<str:object_id>/people/<int:participant_pk>/", views.person_page,
         name="person"),
    path("meetings/<str:object_id>/reprocess/", views.reprocess_action, name="reprocess"),
    path("meetings/<str:object_id>/translate/", views.translate_action, name="translate"),
    path("meetings/<str:object_id>/check-turn/", views.check_turn_action,
         name="check-turn"),
    path("meetings/<str:object_id>/evidence-hold/", views.evidence_hold_action,
         name="evidence-hold"),
    path("partials/counts/", views.partial_counts, name="partial-counts"),
    path("partials/running/", views.partial_running, name="partial-running"),
    path("partials/meeting-state/<str:object_id>/", views.partial_meeting_state,
         name="partial-meeting-state"),
    path("partials/progress/<str:object_id>/", views.partial_progress,
         name="partial-progress"),
    path("partials/captions/<str:object_id>/", views.partial_captions,
         name="partial-captions"),
    path("partials/transcript/<str:object_id>/", views.partial_transcript,
         name="partial-transcript"),
]
