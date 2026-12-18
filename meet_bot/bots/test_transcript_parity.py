"""Bot participant flagging and caption-flush robustness (Req 2.6, 2.7, 2.8, 2.9).

`flag_bot_participant` is looked up lazily so this module imports cleanly before it exists;
the tests then fail on behavior, not at import time.
"""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase, TestCase

from bots.bot_controller import transcript_store
from bots.bot_controller.bot_controller import BotController, elect_and_create_bot
from bots.bot_controller.closed_caption_manager import ClosedCaptionManager
from bots.bot_controller.transcript_store import TranscriptStore
from bots.models import Bot, Meeting, Participant, Utterance
from bots.test_bot_controller import skip_exit_recheck_pause


def flag_bot_participant(meeting: Meeting, display_name: str) -> Participant:
    func = getattr(transcript_store, "flag_bot_participant", None)
    if func is None:
        raise AssertionError("transcript_store.flag_bot_participant is not implemented")
    return func(meeting, display_name)


def caption(device_id: str, caption_id: str, text: str, speaker: str = "Alice") -> dict:
    return {"device_id": device_id, "caption_id": caption_id, "speaker_name": speaker,
            "text": text, "is_final": True}


class FailingCallback:
    """Save callback that raises for the given source_uuids (`times` times each)."""

    def __init__(self, failing: set[str], times: int = 1_000_000) -> None:
        self.failing = {uuid: times for uuid in failing}
        self.saved: list[dict] = []

    def __call__(self, payload: dict) -> None:
        uuid = payload["source_uuid"]
        if self.failing.get(uuid, 0) > 0:
            self.failing[uuid] -= 1
            raise RuntimeError(f"db write failed for {uuid}")
        self.saved.append(payload)


# ---- flag_bot_participant (Req 2.7, 2.8) -------------------------------------------------
class FlagBotParticipantTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/flag")
        self.other = Meeting.objects.create(meeting_url="https://meet.google.com/other")

    def test_creates_one_bot_participant_when_none_exists(self):
        participant = flag_bot_participant(self.meeting, "Talker")
        rows = list(Participant.objects.filter(meeting=self.meeting))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].uuid, rows[0].full_name, rows[0].is_bot),
                         ("Talker", "Talker", True))
        self.assertEqual(participant.pk, rows[0].pk)

    def test_flags_existing_row_matched_by_full_name_without_creating_another(self):
        existing = Participant.objects.create(meeting=self.meeting, uuid="dev-42",
                                              full_name="Talker")
        flag_bot_participant(self.meeting, "Talker")
        self.assertEqual(Participant.objects.filter(meeting=self.meeting).count(), 1)
        existing.refresh_from_db()
        self.assertTrue(existing.is_bot)

    def test_flags_existing_row_matched_by_uuid_without_creating_another(self):
        existing = Participant.objects.create(meeting=self.meeting, uuid="Talker",
                                              full_name=None)
        flag_bot_participant(self.meeting, "Talker")
        self.assertEqual(Participant.objects.filter(meeting=self.meeting).count(), 1)
        existing.refresh_from_db()
        self.assertTrue(existing.is_bot)

    def test_flags_every_row_with_the_display_name(self):
        a = Participant.objects.create(meeting=self.meeting, uuid="dev-1", full_name="Talker")
        b = Participant.objects.create(meeting=self.meeting, uuid="dev-2", full_name="Talker")
        flag_bot_participant(self.meeting, "Talker")
        self.assertEqual(Participant.objects.filter(meeting=self.meeting).count(), 2)
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertTrue(a.is_bot and b.is_bot)

    def test_repeat_calls_leave_row_count_unchanged(self):
        Participant.objects.create(meeting=self.meeting, uuid="dev-7", full_name="Alice")
        flag_bot_participant(self.meeting, "Talker")
        count = Participant.objects.filter(meeting=self.meeting).count()
        for _ in range(3):
            flag_bot_participant(self.meeting, "Talker")
        self.assertEqual(Participant.objects.filter(meeting=self.meeting).count(), count)

    def test_other_people_and_other_meetings_are_untouched(self):
        alice = Participant.objects.create(meeting=self.meeting, uuid="dev-7", full_name="Alice")
        elsewhere = Participant.objects.create(meeting=self.other, uuid="dev-1",
                                               full_name="Talker")
        flag_bot_participant(self.meeting, "Talker")
        alice.refresh_from_db()
        elsewhere.refresh_from_db()
        self.assertFalse(alice.is_bot)
        self.assertFalse(elsewhere.is_bot)


# ---- save_utterance flags a speaking bot's captions (Req 2.9) ----------------------------
class SaveUtteranceBotFlagTests(TestCase):
    def setUp(self):
        self.meeting = Meeting.objects.create(meeting_url="https://meet.google.com/store")
        self.store = TranscriptStore(self.meeting)

    def payload(self, device_id: str, full_name: str, source_uuid: str) -> dict:
        return {"device_id": device_id, "full_name": full_name, "text": "hi",
                "timestamp_ms": 1, "duration_ms": 0, "is_final": True,
                "source_uuid": source_uuid}

    def participant_for(self, device_id: str, meeting: Meeting | None = None) -> Participant:
        return Participant.objects.get(meeting=meeting or self.meeting, uuid=device_id)

    def test_new_participant_named_like_a_speaking_bot_is_flagged(self):
        # LISTENER speaking bot: the transcriber process has no in-memory name for it.
        Bot.objects.create(meeting=self.meeting, name="Talker", role=Bot.Role.LISTENER,
                           can_speak=True)
        self.store.save_utterance(self.payload("dev-9", "Talker", "dev-9-1"))
        self.assertTrue(self.participant_for("dev-9").is_bot)

    def test_non_speaking_bot_name_is_not_flagged(self):
        Bot.objects.create(meeting=self.meeting, name="Quiet", role=Bot.Role.LISTENER,
                           can_speak=False)
        self.store.save_utterance(self.payload("dev-3", "Quiet", "dev-3-1"))
        self.assertFalse(self.participant_for("dev-3").is_bot)

    def test_speaking_bot_in_another_meeting_is_not_flagged(self):
        other = Meeting.objects.create(meeting_url="https://meet.google.com/elsewhere")
        Bot.objects.create(meeting=other, name="Talker", role=Bot.Role.LISTENER,
                           can_speak=True)
        self.store.save_utterance(self.payload("dev-9", "Talker", "dev-9-1"))
        self.assertFalse(self.participant_for("dev-9").is_bot)

    def test_human_speaker_is_not_flagged(self):
        Bot.objects.create(meeting=self.meeting, name="Talker", role=Bot.Role.LISTENER,
                           can_speak=True)
        self.store.save_utterance(self.payload("dev-1", "Alice", "dev-1-1"))
        self.assertFalse(self.participant_for("dev-1").is_bot)


# ---- ClosedCaptionManager: one failing save (Req 2.6) -------------------------------------
class ManagerSaveFailureTests(SimpleTestCase):
    def test_flush_logs_failing_source_uuid_and_saves_the_rest(self):
        callback = FailingCallback({"d2-1"})
        manager = ClosedCaptionManager(callback)
        for device in ("d1", "d2", "d3"):
            manager.upsert_caption(caption(device, "1", f"text from {device}"))

        with self.assertLogs("bots", level="ERROR") as logs:
            manager.flush()                       # must not raise

        self.assertEqual([p["source_uuid"] for p in callback.saved], ["d1-1", "d3-1"])
        errors = [r.getMessage() for r in logs.records if r.levelname == "ERROR"]
        self.assertTrue(any("d2-1" in m for m in errors), errors)

    def test_process_retries_failed_entry_on_next_poll(self):
        callback = FailingCallback({"d1-1"}, times=1)
        manager = ClosedCaptionManager(callback)
        manager.upsert_caption(caption("d1", "1", "hello"))
        manager.upsert_caption(caption("d2", "1", "hi"))

        with self.assertLogs("bots", level="ERROR"):
            manager.process()                     # must not raise
        self.assertEqual([p["source_uuid"] for p in callback.saved], ["d2-1"])

        manager.process()                         # next poll: retried and saved
        self.assertEqual([p["source_uuid"] for p in callback.saved], ["d2-1", "d1-1"])
        manager.process()                         # saved exactly once
        self.assertEqual(len(callback.saved), 2)


class ManagerFlushKeepsSavedRowsTests(TestCase):
    def test_already_saved_rows_unchanged_after_a_failing_flush(self):
        meeting = Meeting.objects.create(meeting_url="https://meet.google.com/keep")
        store = TranscriptStore(meeting)
        real_save = store.save_utterance

        def save(payload):
            if payload["source_uuid"] == "d2-1":
                raise RuntimeError("db write failed")
            return real_save(payload)

        manager = ClosedCaptionManager(save)
        manager.upsert_caption(caption("d1", "1", "first"))
        manager.process()
        before = Utterance.objects.get(source_uuid="d1-1")

        manager.upsert_caption(caption("d2", "1", "second", speaker="Bob"))
        manager.upsert_caption(caption("d3", "1", "third", speaker="Carol"))
        with self.assertLogs("bots", level="ERROR"):
            manager.flush()

        after = Utterance.objects.get(source_uuid="d1-1")
        self.assertEqual((after.text, after.updated_at, after.participant_id),
                         (before.text, before.updated_at, before.participant_id))
        self.assertEqual(set(Utterance.objects.values_list("source_uuid", flat=True)),
                         {"d1-1", "d3-1"})


# ---- Through BotController ---------------------------------------------------------------
class RowsAdapter:
    """Fake adapter: in the meeting for `in_meeting_polls` checks; plays scripted row lists."""

    def __init__(self, rows_script: list[list[dict]], in_meeting_polls: int) -> None:
        self._rows = list(rows_script)
        self._polls = in_meeting_polls
        self._calls = 0
        self.left = False

    def start(self):
        pass

    def join(self, timeout=30):
        pass

    def enable_captions(self, timeout=60, tick=None):
        return True

    def exit_kind(self):
        return "meeting_ended"

    def is_in_meeting(self):
        self._calls += 1
        return self._calls <= self._polls

    def get_display_number(self):
        return None

    def read_captions(self):
        return self._rows.pop(0) if self._rows else []

    def ensure_unmuted(self, tick=None):
        pass

    def leave(self):
        self.left = True


def row(speaker_id: str, text: str) -> dict:
    return {"speaker_id": speaker_id, "speaker_name": speaker_id.title(), "text": text}


class ControllerFlushFailureTests(TestCase):
    def setUp(self):
        skip_exit_recheck_pause(self)

    def test_final_flush_survives_one_failing_save(self):
        bot = elect_and_create_bot("https://meet.google.com/flushfail", "Recorder")
        # poll 1: A speaks; poll 2: A's row disappears -> A-1 saved during process().
        # poll 3: A and B speak; then the meeting ends -> final flush of A-2 and B-1.
        adapter = RowsAdapter([[row("a", "Earlier")], [],
                               [row("a", "Later"), row("b", "Hi there")]],
                              in_meeting_polls=4)
        real_save = TranscriptStore.save_utterance

        def save(store, payload):
            if payload["source_uuid"] == "a-2":
                raise RuntimeError("db write failed")
            return real_save(store, payload)

        with mock.patch.object(TranscriptStore, "save_utterance", save), \
                self.assertLogs("bots", level="ERROR") as logs:
            controller = BotController(bot.id, adapter_factory=lambda: adapter,
                                       poll_seconds=0.0, max_seconds=5, enable_media=False)
            controller.run()

        bot.refresh_from_db()
        self.assertEqual(bot.state, Bot.State.ENDED)
        self.assertTrue(adapter.left)
        self.assertEqual(set(bot.meeting.utterances.values_list("source_uuid", flat=True)),
                         {"a-1", "b-1"})
        a1 = Utterance.objects.get(source_uuid="a-1")
        self.assertEqual(a1.text, "Earlier")
        errors = [r.getMessage() for r in logs.records if r.levelname == "ERROR"]
        self.assertTrue(any("a-2" in m and bot.object_id in m for m in errors), errors)


class ControllerAdmissionFlagTests(TestCase):
    def setUp(self):
        skip_exit_recheck_pause(self)

    def test_speaking_bot_flags_existing_row_with_its_name_without_a_new_one(self):
        bot = elect_and_create_bot("https://meet.google.com/flagadmit", "Talker",
                                   can_speak=True)
        existing = Participant.objects.create(meeting=bot.meeting, uuid="dev-9",
                                              full_name="Talker")
        adapter = RowsAdapter([], in_meeting_polls=2)
        BotController(bot.id, adapter_factory=lambda: adapter, poll_seconds=0.0,
                      max_seconds=5, enable_media=False).run()

        existing.refresh_from_db()
        self.assertTrue(existing.is_bot)
        self.assertEqual(Participant.objects.filter(meeting=bot.meeting).count(), 1)
