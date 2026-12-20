"""ActivityTracker: pure speaker-activity and attendance logic (spec task 4.1).

Covers Req 3.1-3.3 (caption blocks, tile debounce), 3.5-3.10 (presence, duplicate names,
bot exclusion) and 3.11 (signal-unavailable flags). Everything here is pure: times are
passed in as epoch milliseconds, so no clock, DB, browser or thread is involved.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from bots.bot_controller.activity_tracker import (
    CAPTION_END,
    CAPTION_END_IDLE_MS,
    CAPTION_START,
    CAPTION_UPDATE_MIN_MS,
    SIGNAL_GRACE_MS,
    TILE_DEBOUNCE_MS,
    ActivityEvent,
    ActivityTracker,
    DuplicateName,
    PresenceClose,
    PresenceOpen,
    SignalUnavailable,
)

T0 = 1_700_000_000_000      # a fixed "now" in epoch ms


def caption_row(name: str, text: str, speaker_id: str | None = None) -> dict:
    """One row as GoogleMeetAdapter.read_captions() returns it."""
    return {"speaker_id": speaker_id or name, "speaker_name": name, "text": text}


class Reading:
    """Stand-in for the adapter's PeopleReading (only `names` and `source` are used)."""

    def __init__(self, names, source: str = "panel") -> None:
        self.names = tuple(names)
        self.source = source


def events(updates) -> list[ActivityEvent]:
    return [u for u in updates if isinstance(u, ActivityEvent)]


def kinds(updates) -> list[str]:
    return [event.kind for event in events(updates)]


def opens(updates) -> list[PresenceOpen]:
    return [u for u in updates if isinstance(u, PresenceOpen)]


def closes(updates) -> list[PresenceClose]:
    return [u for u in updates if isinstance(u, PresenceClose)]


class CaptionBlockTests(SimpleTestCase):
    """Req 3.1: caption_start / caption_update / caption_end."""

    def setUp(self):
        self.tracker = ActivityTracker(bot_name="Meet Bot", started_at_ms=T0)

    def test_a_new_caption_row_starts_a_block(self):
        updates = self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        self.assertEqual(kinds(updates), ["caption_start"])
        event = events(updates)[0]
        self.assertEqual(event.at_ms, T0)
        self.assertEqual(event.name_seen, "Asha")
        self.assertTrue(event.block_key)

    def test_changed_text_updates_at_most_every_500_ms(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        # 200 ms later the text grew, but that is inside the 500 ms window.
        early = self.tracker.observe_captions([caption_row("Asha", "hello there")], T0 + 200)
        self.assertEqual(kinds(early), [])
        late = self.tracker.observe_captions(
            [caption_row("Asha", "hello there world")], T0 + CAPTION_UPDATE_MIN_MS)
        self.assertEqual(kinds(late), ["caption_update"])
        # ...and the next update needs another full window.
        again = self.tracker.observe_captions(
            [caption_row("Asha", "hello there world again")], T0 + CAPTION_UPDATE_MIN_MS + 100)
        self.assertEqual(kinds(again), [])

    def test_all_events_of_one_block_share_its_block_key(self):
        start = self.tracker.observe_captions([caption_row("Asha", "a")], T0)
        update = self.tracker.observe_captions([caption_row("Asha", "a b")],
                                               T0 + CAPTION_UPDATE_MIN_MS)
        end = self.tracker.observe_captions([caption_row("Asha", "a b")],
                                            T0 + CAPTION_UPDATE_MIN_MS + CAPTION_END_IDLE_MS)
        block_keys = {event.block_key for event in events(start) + events(update) + events(end)}
        self.assertEqual(len(block_keys), 1, block_keys)

    def test_block_ends_after_1500_ms_unchanged(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        still = self.tracker.observe_captions([caption_row("Asha", "hello")],
                                              T0 + CAPTION_END_IDLE_MS - 1)
        self.assertEqual(kinds(still), [])
        done = self.tracker.observe_captions([caption_row("Asha", "hello")],
                                             T0 + CAPTION_END_IDLE_MS)
        self.assertEqual(kinds(done), ["caption_end"])
        # The end time is when the text last changed, not when we noticed.
        self.assertEqual(events(done)[0].at_ms, T0)

    def test_block_ends_when_the_row_is_gone(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        gone = self.tracker.observe_captions([], T0 + 300)
        self.assertEqual(kinds(gone), ["caption_end"])

    def test_block_ends_when_another_speaker_replaces_the_row(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        swapped = self.tracker.observe_captions([caption_row("Bikram", "namaste")], T0 + 400)
        self.assertEqual(sorted(kinds(swapped)), ["caption_end", "caption_start"])
        ended = [e for e in events(swapped) if e.kind == "caption_end"][0]
        started = [e for e in events(swapped) if e.kind == "caption_start"][0]
        self.assertEqual(ended.name_seen, "Asha")
        self.assertEqual(started.name_seen, "Bikram")

    def test_new_text_after_a_block_ended_starts_a_new_block(self):
        self.tracker.observe_captions([caption_row("Asha", "one")], T0)
        self.tracker.observe_captions([caption_row("Asha", "one")], T0 + CAPTION_END_IDLE_MS)
        restart = self.tracker.observe_captions([caption_row("Asha", "two")],
                                                T0 + CAPTION_END_IDLE_MS + 100)
        self.assertEqual(kinds(restart), ["caption_start"])

    def test_two_speakers_are_tracked_independently(self):
        rows = [caption_row("Asha", "hello"), caption_row("Bikram", "namaste")]
        updates = self.tracker.observe_captions(rows, T0)
        self.assertEqual(kinds(updates), ["caption_start", "caption_start"])
        self.assertEqual({event.name_seen for event in events(updates)}, {"Asha", "Bikram"})
        keys = {event.block_key for event in events(updates)}
        self.assertEqual(len(keys), 2, keys)

    def test_empty_text_rows_are_ignored(self):
        self.assertEqual(kinds(self.tracker.observe_captions([caption_row("Asha", "  ")], T0)),
                         [])

    def test_the_bots_own_captions_are_kept_without_a_presence(self):
        # Its speech needs its name in the transcript; attendance still leaves it out.
        updates = self.tracker.observe_captions([caption_row("meet bot", "I am a bot")], T0)
        self.assertEqual(kinds(updates), [CAPTION_START])
        self.assertEqual(opens(updates), [])

    def test_a_finished_row_left_on_screen_does_not_start_a_new_block(self):
        row = [caption_row("Asha", "hello there")]
        self.tracker.observe_captions(row, T0)
        ended = self.tracker.observe_captions(row, T0 + 2000)       # idle -> block ends
        self.assertEqual(kinds(ended), [CAPTION_END])
        for later in (4000, 8000, 12000):                           # same text still shown
            self.assertEqual(self.tracker.observe_captions(row, T0 + later), [])

    def test_new_words_after_a_finished_row_start_a_new_block(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0 + 2000)
        updates = self.tracker.observe_captions([caption_row("Asha", "next point")], T0 + 3000)
        self.assertEqual(kinds(updates), [CAPTION_START])

    def test_a_speaker_seen_only_in_captions_gets_a_caption_presence(self):
        updates = self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        self.assertEqual([(o.name_seen, o.source) for o in opens(updates)],
                         [("Asha", "caption")])

    def test_a_speaker_already_present_gets_no_second_presence(self):
        self.tracker.observe_people(Reading(["Asha"]), T0)
        updates = self.tracker.observe_captions([caption_row("Asha", "hello")], T0 + 100)
        self.assertEqual(opens(updates), [])

    def test_close_ends_open_blocks(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0)
        updates = self.tracker.close(T0 + 500)
        self.assertEqual(kinds(updates), ["caption_end"])


class TileSignalTests(SimpleTestCase):
    """Req 3.2, 3.3: tile events only on change, states under 300 ms ignored."""

    def setUp(self):
        self.tracker = ActivityTracker(bot_name="Meet Bot", started_at_ms=T0)

    def snapshot(self, *names, found: bool = True):
        return Snapshot(names, found)

    def test_speaking_for_two_ticks_emits_one_on_event(self):
        first = self.tracker.observe_tiles(self.snapshot("Asha"), T0)
        self.assertEqual(kinds(first), [])          # one tick is not enough
        second = self.tracker.observe_tiles(self.snapshot("Asha"), T0 + TILE_DEBOUNCE_MS)
        self.assertEqual(kinds(second), ["tile_speaking_on"])
        # The event is stamped when the state change was first seen.
        self.assertEqual(events(second)[0].at_ms, T0)
        third = self.tracker.observe_tiles(self.snapshot("Asha"), T0 + 2 * TILE_DEBOUNCE_MS)
        self.assertEqual(kinds(third), [])          # no change, no event

    def test_a_flicker_shorter_than_300_ms_is_ignored(self):
        self.tracker.observe_tiles(self.snapshot("Asha"), T0)
        quiet = self.tracker.observe_tiles(self.snapshot(), T0 + 100)
        self.assertEqual(kinds(quiet), [])
        more = self.tracker.observe_tiles(self.snapshot(), T0 + 200)
        self.assertEqual(kinds(more), [])

    def test_stopping_emits_an_off_event(self):
        self.tracker.observe_tiles(self.snapshot("Asha"), T0)
        self.tracker.observe_tiles(self.snapshot("Asha"), T0 + TILE_DEBOUNCE_MS)
        self.tracker.observe_tiles(self.snapshot(), T0 + 1000)
        off = self.tracker.observe_tiles(self.snapshot(), T0 + 1000 + TILE_DEBOUNCE_MS)
        self.assertEqual(kinds(off), ["tile_speaking_off"])
        self.assertEqual(events(off)[0].at_ms, T0 + 1000)

    def test_the_bot_itself_is_ignored_in_tiles(self):
        self.tracker.observe_tiles(self.snapshot("Meet Bot"), T0)
        updates = self.tracker.observe_tiles(self.snapshot("Meet Bot"), T0 + TILE_DEBOUNCE_MS)
        self.assertEqual(kinds(updates), [])

    def test_tile_signal_off_means_no_tile_events(self):
        tracker = ActivityTracker(bot_name="Meet Bot", tile_signal=False, started_at_ms=T0)
        tracker.observe_tiles(self.snapshot("Asha"), T0)
        updates = tracker.observe_tiles(self.snapshot("Asha"), T0 + TILE_DEBOUNCE_MS)
        self.assertEqual(kinds(updates), [])

    def test_an_unreadable_snapshot_is_skipped_not_treated_as_silence(self):
        self.tracker.observe_tiles(self.snapshot("Asha"), T0)
        self.assertEqual(kinds(self.tracker.observe_tiles(None, T0 + TILE_DEBOUNCE_MS)), [])
        # The pending change survives the gap: the next readable snapshot confirms it,
        # still stamped when the change was first seen.
        on = self.tracker.observe_tiles(self.snapshot("Asha"), T0 + 1000)
        self.assertEqual(kinds(on), ["tile_speaking_on"])
        self.assertEqual(events(on)[0].at_ms, T0)


class Snapshot:
    """Stand-in for the adapter's ActivitySnapshot."""

    def __init__(self, speaking, tile_signal_found: bool = True) -> None:
        self.speaking = tuple(speaking)
        self.tile_signal_found = tile_signal_found


class PresenceTests(SimpleTestCase):
    """Req 3.5-3.10: presence rows, duplicate names, the bot excluded."""

    def setUp(self):
        self.tracker = ActivityTracker(bot_name="Meet Bot", started_at_ms=T0)

    def test_a_new_person_opens_a_presence_row(self):
        updates = self.tracker.observe_people(Reading(["Asha", "Bikram"]), T0)
        self.assertEqual([(o.name_seen, o.source) for o in opens(updates)],
                         [("Asha", "panel"), ("Bikram", "panel")])

    def test_a_person_still_there_opens_nothing_new(self):
        self.tracker.observe_people(Reading(["Asha"]), T0)
        self.assertEqual(opens(self.tracker.observe_people(Reading(["Asha"]), T0 + 15_000)), [])

    def test_two_misses_close_the_row_at_the_first_missing_read(self):
        self.tracker.observe_people(Reading(["Asha", "Bikram"]), T0)
        first_miss = self.tracker.observe_people(Reading(["Bikram"]), T0 + 15_000)
        self.assertEqual(closes(first_miss), [])
        second_miss = self.tracker.observe_people(Reading(["Bikram"]), T0 + 30_000)
        self.assertEqual([(c.name_seen, c.at_ms, c.estimated) for c in closes(second_miss)],
                         [("Asha", T0 + 15_000, False)])

    def test_a_person_back_before_the_second_miss_stays(self):
        self.tracker.observe_people(Reading(["Asha"]), T0)
        self.tracker.observe_people(Reading([]), T0 + 15_000)
        back = self.tracker.observe_people(Reading(["Asha"]), T0 + 30_000)
        self.assertEqual(closes(back), [])
        self.assertEqual(opens(back), [])

    def test_reappearing_after_a_close_opens_a_new_row(self):
        self.tracker.observe_people(Reading(["Asha"]), T0)
        self.tracker.observe_people(Reading([]), T0 + 15_000)
        self.tracker.observe_people(Reading([]), T0 + 30_000)
        again = self.tracker.observe_people(Reading(["Asha"]), T0 + 45_000)
        self.assertEqual([(o.name_seen, o.at_ms) for o in opens(again)], [("Asha", T0 + 45_000)])

    def test_the_admission_snapshot_marks_joined_before_bot(self):
        updates = self.tracker.observe_people(Reading(["Asha"]), T0, admission=True)
        self.assertEqual([(o.name_seen, o.joined_before_bot) for o in opens(updates)],
                         [("Asha", True)])
        later = self.tracker.observe_people(Reading(["Asha", "Bikram"]), T0 + 15_000)
        self.assertEqual([(o.name_seen, o.joined_before_bot) for o in opens(later)],
                         [("Bikram", False)])

    def test_close_closes_open_rows_as_estimated(self):
        self.tracker.observe_people(Reading(["Asha", "Bikram"]), T0)
        updates = self.tracker.close(T0 + 60_000)
        self.assertEqual(sorted((c.name_seen, c.at_ms, c.estimated) for c in closes(updates)),
                         [("Asha", T0 + 60_000, True), ("Bikram", T0 + 60_000, True)])
        # close() is idempotent: nothing is closed twice.
        self.assertEqual(closes(self.tracker.close(T0 + 61_000)), [])

    def test_a_duplicate_name_in_one_read_is_flagged_once(self):
        updates = self.tracker.observe_people(Reading(["Asha", "Asha", "Bikram"]), T0)
        self.assertEqual([u.name_seen for u in updates if isinstance(u, DuplicateName)],
                         ["Asha"])
        self.assertEqual([o.name_seen for o in opens(updates)], ["Asha", "Bikram"])
        repeat = self.tracker.observe_people(Reading(["Asha", "Asha"]), T0 + 15_000)
        self.assertEqual([u for u in repeat if isinstance(u, DuplicateName)], [])

    def test_the_bot_itself_is_never_a_presence(self):
        updates = self.tracker.observe_people(Reading(["Meet Bot", " meet  bot ", "Asha"]), T0)
        self.assertEqual([o.name_seen for o in opens(updates)], ["Asha"])

    def test_other_bots_are_kept(self):
        updates = self.tracker.observe_people(Reading(["Asha", "Other Bot"]), T0)
        self.assertEqual([o.name_seen for o in opens(updates)], ["Asha", "Other Bot"])

    def test_an_unreadable_reading_is_not_a_miss(self):
        self.tracker.observe_people(Reading(["Asha"]), T0)
        self.assertEqual(self.tracker.observe_people(None, T0 + 15_000), [])
        self.assertEqual(self.tracker.observe_people(None, T0 + 30_000), [])
        self.assertEqual(closes(self.tracker.observe_people(None, T0 + 45_000)), [])

    def test_tile_sourced_readings_record_their_source(self):
        updates = self.tracker.observe_people(Reading(["Asha"], source="tiles"), T0)
        self.assertEqual([o.source for o in opens(updates)], ["tiles"])


class SignalAvailabilityTests(SimpleTestCase):
    """Req 3.11: each missing signal is reported once, 60 s after admission."""

    def setUp(self):
        self.tracker = ActivityTracker(bot_name="Meet Bot", started_at_ms=T0)

    def test_nothing_is_reported_within_the_grace_window(self):
        self.assertEqual(self.tracker.check_signals(T0 + SIGNAL_GRACE_MS - 1), [])

    def test_every_missing_signal_is_reported_once(self):
        updates = self.tracker.check_signals(T0 + SIGNAL_GRACE_MS)
        self.assertEqual(sorted(u.signal for u in updates
                                if isinstance(u, SignalUnavailable)),
                         ["caption", "people", "tile"])
        self.assertEqual(self.tracker.check_signals(T0 + 2 * SIGNAL_GRACE_MS), [])

    def test_signals_that_worked_are_not_reported(self):
        self.tracker.observe_captions([caption_row("Asha", "hello")], T0 + 1000)
        self.tracker.observe_tiles(Snapshot(["Asha"], True), T0 + 1000)
        self.tracker.observe_people(Reading(["Asha"]), T0 + 1000)
        self.assertEqual(self.tracker.check_signals(T0 + SIGNAL_GRACE_MS), [])

    def test_a_tile_read_without_the_marker_still_counts_as_missing(self):
        self.tracker.observe_tiles(Snapshot([], tile_signal_found=False), T0 + 1000)
        updates = self.tracker.check_signals(T0 + SIGNAL_GRACE_MS)
        self.assertIn("tile", [u.signal for u in updates if isinstance(u, SignalUnavailable)])

    def test_the_tile_signal_is_not_reported_when_it_is_switched_off(self):
        tracker = ActivityTracker(bot_name="Meet Bot", tile_signal=False, started_at_ms=T0)
        updates = tracker.check_signals(T0 + SIGNAL_GRACE_MS)
        self.assertEqual(sorted(u.signal for u in updates if isinstance(u, SignalUnavailable)),
                         ["caption", "people"])
