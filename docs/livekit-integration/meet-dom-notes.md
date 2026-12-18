# Google Meet DOM notes (spec task 0.1 / P23.0)

Status: **UNVERIFIED — to confirm in a live Meet before the group 4 demo.**

The live DOM spike was skipped for now (decision 2026-10-27). Every value below is an assumed
default from the design (`.kiro/specs/post-meeting-llm-transcript/design.md` §2.3, §3.1) or the
reference projects. The code constants live in `meet_bot/bots/google_meet/activity_js.py`.

Sources:
- **MeetScribe** (`/home/auriga/tympass/meetbot-main`, `src/meetscribe/meet/selectors.py`,
  `observers.py`; live runs D2–D4 on 2026-10-22 and an owner check on 2026-10-23, Selenium +
  Xvfb at 1280×720).
- **attendee** (`/home/auriga/side_projects/attendee/attendee`,
  `bots/google_meet_bot_adapter/google_meet_chromedriver_payload.js`, `google_meet_ui_methods.py`).

## Facts to verify

| # | Fact | Assumed value | Source / evidence | Status |
|---|------|---------------|-------------------|--------|
| 1 | Tile speaking attribute | Tile `[data-participant-id]`; speaking = `[data-is-speaking="true"]` on the tile or a child | Tile selector: attendee. Speaking attribute: MeetScribe guess. **MeetScribe's live run (2026-10-23) never matched it.** attendee uses WebRTC audio levels, not the DOM. | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 2 | Tile name labels | Tile menu button `aria-label="More options for <name>"` | MeetScribe tile-name fallback (used after live D3) | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 3 | People button + Ctrl+Alt+P | Any `button`/`[role=button]` whose aria-label contains "people", "participant" or "show everyone" (not "chat"); else Ctrl+Alt+P | MeetScribe: at 1280 px the toggle was an unlabelled avatar chip (D2, D3); Ctrl+Alt+P opened the panel in D4. attendee: `button[aria-label="People"]` | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 4 | Participant list | `[role="list"][aria-label="Participants"] [role="listitem"]`; name = aria-label, else first text line, minus "(You)" | Both projects; MeetScribe read `["Sumit's Notes", "Sumit Kumar"]` in D4 | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 5 | People panel vs captions at 1280×720 | Assumed: the panel does **not** hide the caption region or caption button | No source recorded this. MeetScribe only notes that opening the panel delays its caption poll by up to ~2 s | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 6a | Exit text: host ends call | "the call has ended" / "this call has ended" / "your host ended the meeting for everyone"; design also lists "call ended", "meeting has ended" | MeetScribe `END_TEXTS`; attendee checks `.roSPhc` for "Your host ended the meeting for everyone" | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 6b | Exit text: removed | "You've been removed from the meeting" | attendee and MeetScribe | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 6c | Exit text: network lost | "lost your network connection", "trying to reconnect", "can't connect" | Design defaults only; neither project recorded this page | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 6d | Exit text: left | "You left the meeting" (page also shows "Return to home screen") | attendee and MeetScribe | UNVERIFIED — to confirm in a live Meet before the group 4 demo |
| 7 | CPU cost of one `execute_script` snapshot every 0.3 s | Assumed small (a few % of one core) | No data. attendee samples every 250 ms but from injected page JS, not WebDriver round trips | UNVERIFIED — to confirm in a live Meet before the group 4 demo |

Notes on the defaults:
- Unknown exit text maps to `connection_lost` (design §2.3), so a missing phrase only allows a
  reopen within the grace window. "Return to home screen" is not in either phrase list because it
  may also show on a network-loss page.
- Meet may render apostrophes as U+2019; normalise before matching (`exit_kind`, task 1.6).
- `MEET_TILE_SIGNAL` stays default `true` until the spike says otherwise, even though
  MeetScribe's evidence suggests there is no tile signal. If the spike confirms that, set the
  default to `false` (design §3.1, Req 3.11).

## Live spike checklist (do before the group 4 demo)

1. Start a Meet with two humans plus the bot; Chrome with `--lang=en-US`, Xvfb 1280×720.
2. Open noVNC and Chrome DevTools (or `execute_script`) on the bot.
3. While one human talks, inspect their tile: does any attribute on `[data-participant-id]` or a
   child change? Record the name and values, or "none".
4. List all `aria-label^="More options for "` buttons; check they give each display name.
5. Try the People button selector; then Ctrl+Alt+P. Note which opens the panel.
6. With the panel open, check `[role="list"][aria-label="Participants"] [role="listitem"]` and
   the names read from it.
7. With captions on and the panel open at 1280×720: are the caption region and the
   "Turn off captions" button still present and updating?
8. Run a 0.3 s `execute_script` snapshot loop for 5 min; note Chrome + Python CPU (`top`/`pidstat`)
   with and without it.
9. Capture `document.body.innerText` for each exit: host ends the call for everyone, host removes
   the bot, network cut (e.g. drop the bot's network for 60 s), bot clicks Leave.
10. Update the table (value + "verified on <date>"), the constants in `activity_js.py`,
    `DOM_FACTS_VERIFIED_ON`, and `MEET_TILE_SIGNAL_DEFAULT` if there is no tile signal.

## Verified on 2026-10-29 (saved in-call page + screenshot from a real meeting)

Evidence: a `Ctrl+S` save of a live call plus a screenshot of the captions dialog, from the
meeting `chs-xwaw-ooq`. This replaces the "unverified" status of the constants in
`bots/google_meet/activity_js.py`.

**Every aria-label on the in-call page**

    Leave call · Chat with everyone · Captions and translation · Meeting tools ·
    Meeting details · More options · More options for <name> · Turn on microphone ·
    Turn on camera · Share screen · Send a reaction · Raise hand (ctrl + alt + h) ·
    Backgrounds and effects · Audio settings · Video settings · Reframe ·
    Side panel · Left side panel · This call is open to anyone · Call controls ·
    Call feature notifications and actions · More activities in this meeting. · Google Meet

**What changed, and what it broke**

| Fact | Consequence |
|---|---|
| No `Turn on captions` / `Turn off captions` button exists | `is_in_meeting()` (which only looked for those) never returned True: the bot reported `never_admitted` although it was in the call, so captions, recording, attendance and the voice bridge all never started |
| The captions switch is inside the dialog opened by `<button aria-label="Captions and translation" aria-haspopup="dialog">`, as a button with **visible text** ("Turn on captions", "Translate speech") and no aria-label | captions must be enabled by opening that dialog and clicking by text; the dialog is closed again afterwards so it cannot cover the caption area |
| No People/Participants button, no `[role="listitem"]` participant list | `read_people()` falls back to tile labels; `More options for <name>` is present, so attendance and leave-when-alone still work |
| `[data-participant-id]` tiles are present | tile-based people reading works |
| `data-is-speaking` is absent | there is no per-tile speaking signal: `MEET_TILE_SIGNAL_DEFAULT` is now `False`, and speaker activity comes from captions only |
| The caption row classes (`.nMcdL`, `.NWpY1d`, `.ygicle`) are still in the page | `read_captions()` keeps working once captions are on |

**How admission is decided now** - any one of: `Leave call`, `Captions and translation`,
`Meeting tools`/`Meeting details`, `Chat with everyone`, the caption region, a
`[data-participant-id]` tile; overruled by a lobby marker (the name box or an
"Ask to join"/"Join now" button). All four label groups fire on the saved page, and no
lobby marker does.
