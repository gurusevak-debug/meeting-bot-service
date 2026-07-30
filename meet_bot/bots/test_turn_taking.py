import threading
from django.test import TestCase, override_settings, TransactionTestCase
from bots.models import Meeting, Participant, Utterance
from bots.bot_controller.turn_taking import turn_boundary_reached, claim_turn, mark_bot_participant

@override_settings(TURN_SILENCE_SECONDS=2.0)
class TurnBoundaryTests(TestCase):
    def setUp(self):
        self.m = Meeting.objects.create(meeting_url="https://meet.google.com/x")
        self.human = Participant.objects.create(meeting=self.m, uuid="Alice", full_name="Alice")
        self.bot = Participant.objects.create(meeting=self.m, uuid="MyBot",
                                              full_name="MyBot", is_bot=True)

    def _utt(self, participant, ts_ms, dur_ms, suid):
        return Utterance.objects.create(meeting=self.m, participant=participant, text="hi",
                                        timestamp_ms=ts_ms, duration_ms=dur_ms, source_uuid=suid)

    def test_no_human_utterance_is_not_a_boundary(self):
        self.assertFalse(turn_boundary_reached(self.m, now_ms=1_000_000))

    def test_recent_human_utterance_is_not_a_boundary(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")  # ended at 1_000_000
        self.assertFalse(turn_boundary_reached(self.m, now_ms=1_001_000))  # only 1s of silence

    def test_long_silence_is_a_boundary(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")
        self.assertTrue(turn_boundary_reached(self.m, now_ms=1_005_000))   # 5s of silence

    def test_ignores_the_bots_own_recent_speech(self):
        self._utt(self.human, ts_ms=1_000_000, dur_ms=0, suid="a-1")      # human, long ago
        self._utt(self.bot, ts_ms=1_004_900, dur_ms=0, suid="b-1")        # BOT spoke 0.1s ago
        # The bot's own speech must NOT reset the silence clock:
        self.assertTrue(turn_boundary_reached(self.m, now_ms=1_005_000))


class ClaimTurnTests(TestCase):
    def setUp(self):
        self.m = Meeting.objects.create(meeting_url="https://meet.google.com/y")
        self.human = Participant.objects.create(meeting=self.m, uuid="Alice", full_name="Alice")

    def _human_spoke_at(self, ts_ms, suid):
        Utterance.objects.create(meeting=self.m, participant=self.human, text="hi",
                                 timestamp_ms=ts_ms, duration_ms=0, source_uuid=suid)

    def test_only_one_bot_wins_the_same_turn(self):
        self._human_spoke_at(1_000_000, "a-1")
        self.assertTrue(claim_turn(self.m, "bot_AAA"))    # first caller wins
        self.assertFalse(claim_turn(self.m, "bot_BBB"))   # same turn -> everyone else loses
        self.m.refresh_from_db()
        self.assertEqual(self.m.active_responder, "bot_AAA")

    def test_a_new_human_turn_allows_a_new_claim(self):
        self._human_spoke_at(1_000_000, "a-1")
        self.assertTrue(claim_turn(self.m, "bot_AAA"))
        self._human_spoke_at(1_009_000, "a-2")            # a NEW human utterance = new turn
        self.assertTrue(claim_turn(self.m, "bot_BBB"))    # fresh election every turn

    def test_cannot_claim_when_no_human_has_spoken(self):
        self.assertFalse(claim_turn(self.m, "bot_AAA"))

class ClaimTurnConcurrencyTests(TransactionTestCase):
    def test_five_bots_one_winner(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/z")
        p = Participant.objects.create(meeting=m, uuid="Alice", full_name="Alice")
        Utterance.objects.create(meeting=m, participant=p, text="hi",
                                 timestamp_ms=1_000_000, duration_ms=0, source_uuid="a-1")
        results, lock = [], threading.Lock()

        def worker(name):
            from django.db import connection
            won = claim_turn(m, name)
            connection.close()
            with lock:
                results.append(won)

        threads = [threading.Thread(target=worker, args=(f"bot_{i}",)) for i in range(5)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(results.count(True), 1)   # exactly ONE winner

class MarkBotParticipantTests(TestCase):
    def test_marks_participant_matching_the_bot_display_name(self):
        m = Meeting.objects.create(meeting_url="https://meet.google.com/w")
        Participant.objects.create(meeting=m, uuid="MyBot", full_name="MyBot")  # is_bot False
        count = mark_bot_participant(m, "MyBot")
        self.assertEqual(count, 1)
        self.assertTrue(Participant.objects.get(meeting=m, uuid="MyBot").is_bot)