"""Google Meet DOM selectors and page phrases for live activity, people and exit detection.

This module is the single place for the Meet DOM facts used by the post-meeting transcript
feature (design §2.3 exit classification, §3.1 adapter). When Meet changes its DOM, fix it
here; `google_meet_adapter.py` only imports these names.

UNVERIFIED (reference project defaults, 2026-10-27); confirm via
docs/livekit-integration/meet-dom-notes.md. The live DOM spike (spec task 0.1) was skipped
for now. Values come from the design and from the two reference projects (MeetScribe's
`meet/selectors.py` and attendee's `google_meet_chromedriver_payload.js`). Each constant
says where it came from and how sure we are. After the spike, update the values, set
`DOM_FACTS_VERIFIED_ON` and change this note to "verified on <date>".

Only constants live here for now. The JS snapshot for `read_activity` (task 4.3) and the
panel logic for `read_people` (task 1.7) are added with those tasks.

All phrases assume an English Meet UI (Chrome is started with `--lang=en-US`, task 1.6) and
are matched case-insensitively against `document.body.innerText`. Meet sometimes renders
apostrophes as U+2019 ("You’ve"), so callers should normalise ’ to ' before matching.
"""

from __future__ import annotations

# ISO date of the live spike that confirmed these facts.
# 2026-10-29: verified against a saved in-call page and a screenshot from a real meeting
# (Meet UI of October 2026). What that page showed, in full:
#   toolbar aria-labels: Leave call · Chat with everyone · Captions and translation ·
#     Meeting tools · Meeting details · More options · More options for <name> ·
#     Turn on microphone · Turn on camera · Share screen · Send a reaction ·
#     Raise hand (ctrl + alt + h) · Backgrounds and effects · Audio/Video settings ·
#     Reframe · Side panel · Left side panel · This call is open to anyone
#   - there is NO "Turn on captions" / "Turn off captions" button any more: the captions
#     switch lives inside the dialog opened by "Captions and translation", as a button with
#     visible TEXT only (see google_meet_adapter.CAPTIONS_ON_TEXTS)
#   - there is NO People/Participants button and no [role="listitem"] participant list, so
#     read_people() falls back to the tile labels ("More options for <name>")
#   - tiles DO exist ([data-participant-id]) and the caption row classes are still present
#   - `data-is-speaking` is NOT in the DOM, so there is no per-tile speaking signal
DOM_FACTS_VERIFIED_ON: str | None = "2026-10-29"

# ---------------------------------------------------------------- video tiles
# One element per participant tile. Seen in attendee (used to find the bot's own tile).
TILE_SELECTOR = "[data-participant-id]"
TILE_ID_ATTRIBUTE = "data-participant-id"

# Speaking marker on a tile. NOT PRESENT in the 2026-10-29 live DOM (nor in MeetScribe's
# 2026-10-23 run); attendee reads WebRTC audio levels instead of a DOM attribute. Kept so
# the code path exists if Meet adds one, but MEET_TILE_SIGNAL_DEFAULT is False.
SPEAKING_ATTRIBUTE = "data-is-speaking"
SPEAKING_ATTRIBUTE_VALUE = "true"
SPEAKING_TILE_SELECTOR = (
    f'{TILE_SELECTOR}[{SPEAKING_ATTRIBUTE}="{SPEAKING_ATTRIBUTE_VALUE}"], '
    f'{TILE_SELECTOR} [{SPEAKING_ATTRIBUTE}="{SPEAKING_ATTRIBUTE_VALUE}"]'
)
# "Does Meet use this attribute at all?" - it is present (with any value) on a tile while
# the scheme exists, so a snapshot that finds none means "no tile signal" (Req 3.11).
SPEAKING_ATTRIBUTE_PRESENT_SELECTOR = f"[{SPEAKING_ATTRIBUTE}]"

# One round trip per activity tick (design §3.1): returns who is speaking right now plus
# whether the speaking marker exists in the DOM at all. Arguments, in order:
#   0 tile selector, 1 speaking-tile selector, 2 marker-present selector,
#   3 "More options for " label prefix.
# Everything is wrapped in try/catch: a DOM change must give an empty snapshot, never an
# exception in the bot's caption loop.
ACTIVITY_SNAPSHOT_JS = """
const tileSelector = arguments[0];
const speakingSelector = arguments[1];
const markerSelector = arguments[2];
const optionsPrefix = arguments[3];

function tileName(tile) {
  try {
    const button = tile.querySelector('button[aria-label], [role="button"][aria-label]');
    if (button) {
      const label = button.getAttribute('aria-label') || '';
      if (label.toLowerCase().indexOf(optionsPrefix.toLowerCase()) === 0) {
        return label.slice(optionsPrefix.length).trim();
      }
    }
    const text = (tile.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
    return text.length ? text[0] : '';
  } catch (err) { return ''; }
}

const speaking = [];
let markerFound = false;
try {
  markerFound = document.querySelector(markerSelector) !== null;
  const tiles = document.querySelectorAll(tileSelector);
  for (const tile of tiles) {
    let isSpeaking = false;
    try {
      isSpeaking = tile.matches(speakingSelector) || tile.querySelector(speakingSelector) !== null;
    } catch (err) { isSpeaking = false; }
    if (!isSpeaking) { continue; }
    const name = tileName(tile);
    if (name && speaking.indexOf(name) === -1) { speaking.push(name); }
  }
} catch (err) { /* report what we have */ }
return {speaking: speaking, tile_signal_found: markerFound};
"""

# Default for the MEET_TILE_SIGNAL setting (task 4.3). The 2026-10-29 spike found NO
# per-tile speaking marker in the live DOM, so this is False: the bot records caption-based
# speaker activity only, spends no CPU on a snapshot it cannot use, and raises no
# `tile_unavailable` flag (design §3.1, Req 3.11). Set MEET_TILE_SIGNAL=true in .env to
# switch the path back on if Meet starts exposing one.
MEET_TILE_SIGNAL_DEFAULT = False

# Tile menu buttons are labelled "More options for <name>": the tile-name fallback for the
# participant list and the name of a speaking tile. Used by MeetScribe as a fallback.
MORE_OPTIONS_LABEL_PREFIX = "More options for "
MORE_OPTIONS_BUTTON_SELECTOR = (
    f'button[aria-label^="{MORE_OPTIONS_LABEL_PREFIX}"], '
    f'[role="button"][aria-label^="{MORE_OPTIONS_LABEL_PREFIX}" i]'
)

# ---------------------------------------------------------------- People panel
# attendee clicks button[aria-label="People"]. MeetScribe's live runs found that at 1280 px
# the toggle is often an unlabelled avatar chip, so it uses a broad label match and falls
# back to Meet's Ctrl+Alt+P shortcut (which worked in its live run).
PEOPLE_BUTTON_SELECTOR = ", ".join(
    f'{tag}[aria-label*="{word}" i]:not([aria-label*="chat" i])'
    for tag in ("button", '[role="button"]')
    for word in ("people", "participant", "show everyone")
)
# Modifier names plus key; the adapter maps them to Selenium `Keys`.
PEOPLE_PANEL_SHORTCUT = ("ctrl", "alt", "p")

# Open People panel: one list item per person. Seen in both reference projects; MeetScribe
# confirmed it live. Name = item aria-label, else its first text line, minus "(You)".
PARTICIPANTS_LIST_SELECTOR = '[role="list"][aria-label="Participants"]'
PARTICIPANT_LISTITEM_SELECTOR = '[role="listitem"]'
PARTICIPANT_ITEMS_SELECTOR = f"{PARTICIPANTS_LIST_SELECTOR} {PARTICIPANT_LISTITEM_SELECTOR}"
SELF_NAME_SUFFIX = "(you)"

# ---------------------------------------------------------------- exit pages (design §2.3)
# A page text matching one of these means the meeting is over for us: `meeting_ended`
# (no reopen). Design phrases plus texts MeetScribe / attendee saw on real exit pages
# ("the call has ended", "you've been removed", "your host ended the meeting for everyone").
# "return to home screen" is left out on purpose: it may also show on network-loss pages.
MEETING_ENDED_PHRASES: tuple[str, ...] = (
    "call ended",
    "the call has ended",
    "this call has ended",
    "meeting has ended",
    "ended the meeting for everyone",
    "removed from the meeting",
    "you've been removed",
    "you left the meeting",
)

# Network-loss texts map to `connection_lost` (reopen allowed). No match at all also maps to
# `connection_lost` on purpose (design §2.3): a wrong reopen is cheap, a lost occurrence isn't.
# These are design defaults only; neither reference project recorded a network-loss page.
CONNECTION_LOST_PHRASES: tuple[str, ...] = (
    "lost your network connection",
    "trying to reconnect",
    "can't connect",
)
