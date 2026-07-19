---
name: django-prototype-foundation
description: Conventions for building the meet-bot Django project — settings, the bots app layout, the Meeting/Bot/Participant/Utterance models, migrations, admin, and the read-only DRF JSON API. Use when implementing Tasks 1-3 (project setup, data models, read API) or touching models/serializers/views/settings.
---

# Django Prototype Foundation

Detailed playbook for Tasks 1-3 in `REQUIREMENT.md`. Keep everything minimal and legible;
this is a prototype whose value is being easy to understand.

## Task 1 — Project setup

- Build from scratch: create the `meet_bot` Django project and the `bots` app (the repo
  starts with only `.kiro/` and `REQUIREMENT.md`). See `task.md` for the exact subtasks.
- Add `rest_framework` and `bots` to `INSTALLED_APPS`.
- Keep SQLite. Leave `DEBUG=True` and the dev `SECRET_KEY` (prototype only — note it).
- Pin new deps in the top-level `requirements.txt`, exact versions:
  `djangorestframework`, `selenium`, `websockets`, `pyvirtualdisplay`.
- Root `meet_bot/meet_bot/urls.py` includes `path("api/", include("bots.urls"))`.
- Verify: `python manage.py check` and a fresh `migrate` succeed; `/admin/` loads.

## Task 2 — Models

Transcript is meeting-scoped. All models in `bots/models.py`. Give `Meeting` and `Bot`
a generated public `object_id` (prefix + random suffix) so external references never leak PKs.

```python
class Meeting(models.Model):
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

class Bot(models.Model):
    OBJECT_ID_PREFIX = "bot_"
    class Role(models.TextChoices):
        TRANSCRIBER = "transcriber", "Transcriber"
        LISTENER = "listener", "Listener"
    class State(models.TextChoices):
        READY = "ready"; JOINING = "joining"; JOINED = "joined"
        ENDED = "ended"; FAILED = "failed"
    object_id = models.CharField(max_length=32, unique=True, editable=False)
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="bots")
    name = models.CharField(max_length=255, default="Meet Bot")
    role = models.CharField(max_length=16, choices=Role.choices)
    state = models.CharField(max_length=16, choices=State.choices, default=State.READY)
    settings = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

class Participant(models.Model):
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="participants")
    uuid = models.CharField(max_length=255)          # platform/device id from the DOM
    full_name = models.CharField(max_length=255, null=True, blank=True)
    is_host = models.BooleanField(default=False)
    is_bot = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["meeting", "uuid"],
                                               name="unique_participant_per_meeting")]

class Utterance(models.Model):
    class Source(models.TextChoices):
        CLOSED_CAPTION = "closed_caption", "Closed Caption"
        # future: DEEPGRAM, WHISPER
    meeting = models.ForeignKey(Meeting, on_delete=models.CASCADE, related_name="utterances")
    participant = models.ForeignKey(Participant, on_delete=models.PROTECT, related_name="utterances")
    text = models.TextField()
    timestamp_ms = models.BigIntegerField()          # utterance start, epoch ms
    duration_ms = models.IntegerField(default=0)
    is_final = models.BooleanField(default=True)
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.CLOSED_CAPTION)
    source_uuid = models.CharField(max_length=255, unique=True)  # dedup/upsert key
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
```

- Generate `object_id` in `save()` using `secrets.choice(string.ascii_letters + string.digits)`.
- Enforce "one active TRANSCRIBER per meeting" via a helper/manager method (checked at
  election time). A partial unique constraint is optional; a service-level check is fine
  for the prototype — cover it with a test either way.
- Register all four models in `bots/admin.py` with useful `list_display`/`list_filter`.
- Tests: object_id generation & uniqueness, FK relations, the participant uniqueness
  constraint, and the single-transcriber invariant.

## Task 3 — Read-only DRF API (meeting-centric)

- `bots/serializers.py`: explicit fields (never `"__all__"`). A `TranscriptSerializer`
  outputs each utterance with `speaker` (participant full_name or a fallback),
  `text`, `timestamp_ms`, `duration_ms`, `is_final`.
- `bots/views.py`: read-only views/viewsets. Endpoints:
  - `GET /api/meetings/`, `GET /api/meetings/<object_id>/`
  - `GET /api/meetings/<object_id>/transcript/`
  - `GET /api/bots/`, `GET /api/bots/<object_id>/`
  - `GET /api/bots/<object_id>/transcript/` → resolves to the bot's meeting transcript
- Lookups by `object_id` (`lookup_field = "object_id"`), never PK.
- Transcript ordered by `timestamp_ms`. Use `select_related("participant")`.
- Tests: two bots on one meeting return the identical shared transcript; ordering and
  speaker attribution correct; unknown object_id → 404.
