# TASK-003 — Slow, quiet guest join (Google refuses the bot on the dev server)

Working file for `ALL_TASKS.md` **TASK-003**. Background, evidence and the wider plan:
`docs/google-meet-join-fix-plan.md`. Decision (2026-12-22): **guest join only, no Google
profile or signed-in account**, so that plan's Phase 3 is out of scope.

Goal: the bot works through Meet's pre-join screens the way a person does, slowly and without
running any script inside the Meet page, and when Google refuses it, it notices within seconds,
retries with a fresh browser and ends with a clear outcome instead of waiting for 15 minutes.

Legend: `[ ]` todo, `[~]` doing, `[x]` verified done.

Verify from the repo root:
```bash
venv/bin/python meet_bot/manage.py check
venv/bin/python meet_bot/manage.py makemigrations --check --dry-run
venv/bin/python meet_bot/manage.py test bots
```

## Subtasks

- [x] 3.1 **Quiet page reader** (`bots/google_meet/quiet_page.py`, `test_quiet_page.py`)
  - What: read Meet's page with Chrome DevTools DOM commands (`DOM.getDocument`,
    `DOM.getBoxModel`, `DOM.getNodeForLocation`, `Page.getLayoutMetrics`,
    `Browser.getWindowForTarget`): no JavaScript runs inside the page.
  - Why: one Selenium search for one button ran 31 commands inside the Meet page (measured on
    the server); a person clicking by hand causes none. Meet's anti-bot check watches exactly
    this moment.
  - Do this: pure `classify()` over the DOM tree gives one state (`blocked`, `left`, `still_there`,
    `waiting`, `chooser`, `name_box`, `join_ready`, `in_meeting`, `loading`, `unknown`) plus the
    elements to click; a thin `QuietPage` adds the CDP calls (visibility = a box model,
    click point = hit-tested).
  - You should see: tests built from the server's real DOM dumps classify the guest chooser,
    the refusal page and the waiting room correctly; script text never counts.

- [x] 3.2 **Human input pacing** (`bots/google_meet/human_input.py`, `test_human_input.py`)
  - What: mouse events at a normal mouse rate (8–16 ms apart), `idle()` small wandering
    movements during waits, typing with configurable gaps.
  - Why: until now the mouse was completely still between clicks.
  - You should see: pure tests for the motion schedule and for `idle()` staying on screen.

- [x] 3.3 **Slow join flow** (`bots/google_meet/slow_join.py`, `test_slow_join.py`)
  - What: one attempt = open the link once → wait quietly for the page (up to 90 s) → idle 5–10 s (was 15–35 s)
    → *Continue as guest* → name → camera off → rest on *Ask to join* → click → watch up to 30 s
    for refusal or the waiting room. Pace `slow` (default) or `fast` (`MEETBOT_JOIN_PACE`).
  - Why: fixes the missed guest button (it shows after >20 s on the server) and the 3-second
    refusal check (bot 23 was refused 30 s after asking).
  - You should see: fake-page tests for: late chooser, refusal after asking (late and early),
    refusal on load, missed click retried, and no `execute_script`/`find_elements` calls at all.

- [x] 3.4 **Adapter wiring** (`google_meet_adapter.py`)
  - What: `join()` runs attempts with a **fresh browser each time** (20–60 s pause, max
    `MEETBOT_JOIN_ATTEMPTS`, default 3) and returns False when every attempt is refused;
    `retry_join()` and quiet `lobby_state()` / `lobby_report()` for the admission wait.
    The old fast reload loop (`MEETBOT_BLOCKED_RELOADS`) goes away.

- [x] 3.5 **Controller** (`bot_controller.py`, `test_join_outcome.py`)
  - What: the live view starts before the join (the slow join can be watched); a refused join
    ends at once with `never_admitted`; while waiting to be admitted, *You can't join*,
    *Returning to home screen*, a page off `meet.google.com` or *Are you still there?* trigger
    `retry_join()`; every attempt is written to `Bot.settings["join"]` and returned by the bot
    API as `join`.

- [x] 3.6 **chromedriver marker** (`bots/google_meet/chromedriver_patch.py`, `test_chromedriver_patch.py`)
  - What: at start, if the driver still contains the `window.cdc_…` block, use a patched copy
    (block blanked, same length) cached under `~/.cache/meetbot/`; works for Selenium
    Manager's driver and for `CHROMEDRIVER_PATH`. `MEETBOT_PATCH_CHROMEDRIVER=false` switches it off.
  - **Chrome time zone**: `MEETBOT_CHROME_TIMEZONE` (e.g. `Asia/Kolkata`) is passed to Chrome only.

- [x] 3.7 **Settings, checks, docs**: `checks.py` validates the new `MEETBOT_*` values;
  `.env.example`, `AGENTS.md`, `docs/DEPLOYMENT_PLAN.md`, `docs/google-meet-join-fix-plan.md`.

- [~] 3.8 **Checkpoint**: `check`, `makemigrations --check`, `test bots` green (1238 tests,
  2026-12-22). Real-Chrome run on the laptop (Xvfb, patched 157 driver, a local copy of Meet's
  screens): slow pace asked 44 s after the page opened (page ready in 4 s); every click a real
  trusted click; no `window.cdc_*` globals; `navigator.webdriver` false; Chrome time zone
  Asia/Calcutta (the same zone as Asia/Kolkata); quiet lobby read `waiting`.
  Dev server rebuilt with `b47550e` (2026-12-22).
  First real meeting (bots 25 and 26, 2026-12-22): every attempt clicked *Continue as guest*,
  then ended `no_name_box`. Cause: after that click Meet lays a transparent page-wide layer
  (`div.jwoaCc`, `pointer-events: none`) over the page. Our hit test passed
  `ignorePointerEventsNone: true`, so it counted that layer as covering everything and the
  name box, camera button and *Ask to join* all looked hidden. Fixed: the hit test now skips
  `pointer-events: none` like a real click (`test_quiet_page.py` models such layers). Also:
  idle before the first click cut to 5–10 s (the 15–35 s felt far too long when watched), and
  if *Ask to join* cannot be clicked after the name was typed, Enter in the name box asks.
  Checked on the real Meet page on the server, stopping before *Ask to join*: guest clicked
  16 s after the page opened, "Guru Bot" typed, camera off, *Ask to join* enabled and
  clickable at 35 s. 1245 tests green.
  Open: the server test from the plan: 5 fast vs 5 slow joins into one test meeting with
  someone admitting.

## Notes from the build
- Also added: a `denied` page state. "Someone in the call denied your request to join" or
  "You left the meeting" while waiting means a person said no, so the bot never asks again
  (join outcome `denied`). "No one (has) responded to your request to join the call" (Meet
  expires a request after about 10 minutes) is `unanswered`, and the bot asks again.
- No new `end_reason` (it would need a migration plus dashboard and pipeline changes): a
  refused bot ends `never_admitted` and `settings["join"]["outcome"]` says why.
- `page_state()` and `dump_dom()` (the lobby report) are now quiet too.
- Removed: `MEETBOT_BLOCKED_RELOADS`, the script-based click helpers in `human_input.py`.
