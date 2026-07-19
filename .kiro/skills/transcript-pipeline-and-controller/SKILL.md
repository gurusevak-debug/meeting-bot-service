---
name: transcript-pipeline-and-controller
description: How to build the closed-caption manager, the meeting-level persistence callback, the BotController orchestration, and the launch_bot command with role election (one transcriber per meeting, rest listeners). Use when implementing Tasks 4 and 6, or debugging why captions are or aren't being stored.
---

# Transcript Pipeline & Bot Controller

Playbook for Tasks 4 and 6. Reference (READ-ONLY):
- `/home/auriga/side_projects/attendee/attendee/bots/bot_controller/closed_caption_manager.py`
- `/home/auriga/side_projects/attendee/attendee/bots/bot_controller/grouped_closed_caption_manager.py`
- `/home/auriga/side_projects/attendee/attendee/bots/management/commands/launch_bot.py`
- `/home/auriga/side_projects/attendee/attendee/bots/tasks/run_bot_task.py` (BotController entry)

## Task 4 — ClosedCaptionManager (pure Python, no Selenium, no Django-browser deps)

Port a trimmed version of the reference caption manager into
`bots/bot_controller/closed_caption_manager.py`.

Core behavior to preserve:
- Keep an in-memory dict of caption entries keyed `f"{deviceId}:{captionId}"`.
- `upsert_caption(caption_data)` inserts or updates an entry, tracking `created_at` /
  `modified_at`.
- Only persist **final** captions (`isFinal`), or on `flush_captions()` at shutdown.
  Debounce: don't write a caption that is still actively changing.
- On persist, call `save_utterance_callback(payload)` with:
  `timestamp_ms` (from created_at), `duration_ms` (modified-created), `text`,
  `source_uuid` = stable `f"{deviceId}-{captionId}"`, and the resolved participant.
- Evict entries not modified for ~60s to bound memory.

Grouping (optional, nicer transcripts): the reference `GroupedClosedCaptionManager` merges
consecutive captions from the same speaker within ~1s into one utterance. Port it if time
allows; the plain manager is acceptable for the prototype.

Persistence callback (Django side) — meeting-scoped upsert, idempotent by `source_uuid`:
```python
def save_utterance(self, payload):
    participant, _ = Participant.objects.get_or_create(
        meeting=self.meeting, uuid=payload["device_id"],
        defaults={"full_name": payload.get("full_name")},
    )
    Utterance.objects.update_or_create(
        source_uuid=payload["source_uuid"],
        defaults={
            "meeting": self.meeting, "participant": participant,
            "text": payload["text"], "timestamp_ms": payload["timestamp_ms"],
            "duration_ms": payload["duration_ms"], "is_final": True,
            "source": Utterance.Source.CLOSED_CAPTION,
        },
    )
```

Tests (offline): feed synthetic caption dicts — partial then final, two speakers,
duplicate `source_uuid` (must update, not duplicate), flush behavior — and assert the
resulting `Utterance`/`Participant` rows on the correct meeting.

## Task 6 — BotController + launch_bot with role election

`bots/bot_controller/bot_controller.py`:
- Given a `bot_id`, load the `Bot` + `Meeting`.
- Instantiate `GoogleMeetBotAdapter` with callbacks:
  - `upsert_caption_callback` → `ClosedCaptionManager.upsert_caption`
  - `get_participant_callback` → resolve deviceId→name from adapter participant map
  - `on_meeting_end_callback` → flush captions, mark states ENDED, set `Meeting.ended_at`.
- Only a `TRANSCRIBER` bot calls `enable_closed_captions()` and runs the caption pump.
  A `LISTENER` joins and idles (still gets live-view/audio in Tasks 7-8).
- Manage `Bot.state` transitions: READY → JOINING → JOINED → ENDED/FAILED. Use a small
  helper so transitions are logged and consistent.
- Periodically run `process_captions()` and always `flush_captions()` on exit
  (finally block), so no final captions are lost.

Role election (in the `launch_bot` command, wrapped in `transaction.atomic()`):
```python
meeting, _ = Meeting.objects.get_or_create(
    meeting_url=url, state=Meeting.State.ACTIVE,
    defaults={},
)
has_active_transcriber = meeting.bots.filter(
    role=Bot.Role.TRANSCRIBER,
    state__in=[Bot.State.READY, Bot.State.JOINING, Bot.State.JOINED],
).exists()
role = Bot.Role.LISTENER if has_active_transcriber else Bot.Role.TRANSCRIBER
bot = Bot.objects.create(meeting=meeting, name=name, role=role)
```
`launch_bot` args: `--url` (required), `--name`. After creating the bot, run the controller
synchronously (`BotController(bot.id).run()`).

Edge behavior to document (not necessarily solve now): if the transcriber leaves while
listeners remain, the session's transcript ends. Transcriber **re-election** is a listed
future extension.

Tests: launch two bots on one URL → assert exactly one TRANSCRIBER and one LISTENER; feed
the transcriber caption events through a **fake adapter** and assert both bots' API
transcript endpoints return the same stored utterances.
