# Google Meet join: why Google refuses the bot, and the plan to fix it

Status (2026-12-22): **Phases 1–2 are built as TASK-003, the slow, quiet guest join** (see "What was
built" below). **Phase 3 is dropped:** the bot joins as an anonymous guest only, with no Google profile
or account. Next: rebuild the dev server container (needs approval) and run Phase 4.

## 1. What happened (evidence)

All of this comes from the dev server `ca-meetbot` (172.10.22.58): its bot logs, its screenshots,
its database, and tests run there on 2026-12-22.

| Bot | When (UTC) | What happened |
|---|---|---|
| 18, 19 | Dec 20 13:56, 14:29 | **Admitted.** The server worked. |
| 21, 22 | Dec 21 05:29, 10:29 | `never_admitted` (their logs were lost when the container was recreated on Dec 21 16:04) |
| 23 "Rishabh Bot" | Dec 22 05:45 | Clicked *Continue as guest*, typed its name, clicked *Ask to join*. **Google refused it 3 s later.** Retried: Google refused it again, but **30 s later**. The bot only checks for 3 s, so it reported "joined". Google then sent it to `workspace.google.com/products/meet`, a page with a **Sign in** button. It sat there for 16 min. |
| 24 "Meet Bot" | Dec 22 05:55 | Attempt 1: refused while the page was still loading. Attempt 2: the page took longer than 5 s to show *Continue as guest*, so the bot **missed the button**. It reported "joined" anyway, sat on the *Continue as guest / Sign in with Google* screen until Meet asked "Are you still there?", then went home. |

So the "Google asks to log in" screen is really one of two things:

- Meet's normal **guest choice screen** (*Continue as guest* or *Sign in with Google*), where the bot never clicked the guest button.
- Google's **home page**, where Meet sends a guest it has refused.

### What did NOT change between "works" (Dec 20) and "fails" (Dec 21–22)

- **Code:** the image's code is byte-for-byte the same as the laptop's (same md5).
- **Image:** the same image `meet-bot:local`, built Dec 20 09:04, with Chrome 159.0.8154.112.
- **Driver:** the same stock chromedriver, downloaded by Selenium Manager.
- **Settings:** in `.env` only `VOICE_INTEGRATION_ID` and the OpenAI key changed. Nothing about joining did.

**So no single file or version broke this.** Google decides each join from many signals, and its
decision changed. Updating the driver alone cannot be the whole fix.

### Tests run on the server (2026-12-22, page loads only, nothing was clicked)

| Variant | Normal guest screen | Refused at load |
|---|---|---|
| A. Selenium + stock driver (today's bot) | 4 / 4 | 0 |
| B. Selenium + patched driver (`cdc_` marker removed) | 4 / 4 | 0 |
| C. Plain Chrome, no automation | normal page (slow: "Getting ready…" for 20 s) | 0 |

- Right now Google does **not** refuse the server at page load. The refusals come **after "Ask to join"**,
  when Meet checks "System info … to confirm you're not a bot".
- The stock driver adds `window.cdc_adoQpoasnfa76pfcZLmcfl_Array`, `_Object`, `_Promise`, `_Proxy`,
  `_Symbol`, `_JSON` and more to **every page**. This is the best-known automation fingerprint there is. The
  laptop's driver renames it to `hmp_…`, and the patch in test B removes it completely.
- Using the bot's real code, one search for the *Continue as guest* button ran **31 commands inside the
  Meet page** (22 text reads and 8 scripts). Each 1-second scan for the join button runs about 33 more. A
  person clicking through the live view causes none of this.

### Why a person can join in the same browser when the bot can't

Same Chrome and same driver, so the `cdc_` marker is present in both cases. What is different is **what
happens in the page during the 15 seconds before "Ask to join"**:

| | Bot | Person through the live view |
|---|---|---|
| Scripts run inside the page | a few hundred (button scans, text reads, position lookups) | almost none (the bot's slow status poll) |
| Time from page load to *Ask to join* | about 30 s, always about the same | minutes, varies |
| Mouse | moves only when going to a button; otherwise completely still | moves all the time, with small natural shakes |
| After a refusal | reloads up to 8 times quickly, 4 rounds | — |

Meet's anti-bot check watches the page's activity before the join request. Our bot looks most like a
robot at exactly that moment.

## 2. Causes, most likely first

| # | Cause | How sure | Proof |
|---|---|---|---|
| 1 | **Our join code gives up too early and reports "joined".** It looks for the guest button for only 5 s, checks for a refusal for only 3 s after *Ask to join*, and never notices when it is sent home. | Certain | bot 23 attempt 2, bot 24 attempt 2 (logs above) |
| 2 | **The bot's activity during the join screens looks automated**: hundreds of in-page script calls, fast fixed timing, a still mouse. | Likely (it is the main difference from a manual join in the same browser) | command count above; manual join works |
| 3 | **The `cdc_` automation marker** on every page (server only; the laptop's driver is patched). | Contributes; not the cause of the change (the server worked on Dec 20 with it) | test above |
| 4 | **Browser settings that don't match the network**: the time zone is UTC while the IP is in Mumbai, and every bot has the identical fingerprint. Many quick reloads after each refusal may also lower the IP's standing with Google. | Possible | server `TZ` is UTC; laptop is IST |
| 5 | **Anonymous guests are second-class for Google.** Some meetings do not allow them at all, and Google can tighten its rules on any day without warning (Dec 20 worked, Dec 21 did not). | Certain in general | Attendee's docs: signed-in bots are the way around blocking |

**Honest limit:** no change to a guest bot can make it "full proof", because Google can change its
check at any time. A bot signed in with its own Google account would be close to guaranteed, but that
is out for now (decision 2026-12-22: no Google profile with the bot). Phases 1–2 make the guest bot as
good as it can be, and every failure now ends quickly with a clear reason.

## 3. The plan

### Phase 0: Keep evidence (½ day)

- Write bot logs and screenshots to a Docker volume, not the container's `/tmp`. The Dec 20–21 server logs
  were lost when the container was recreated.
- Log the Chrome and chromedriver versions, and whether the `cdc_` marker is present, when each bot starts.
- Record every join attempt with how it ended: `refused_on_load`, `refused_after_ask`, `guest_button_missed`,
  `waiting_room` or `admitted`, plus a screenshot. That lets us measure a success rate instead of guessing.

### Phase 1: Fix our own join bugs (1 day). Certain to help

1. Wait until "Getting ready…" is gone, then keep looking for *Continue as guest* for the **whole** wait,
   not just 5 s (the server's page takes more than 20 s).
2. Report "joined" only after *Ask to join* / *Join now* was really clicked **and** Meet shows the waiting
   room or the call. Watch for a refusal for about 15–30 s, not 3 s.
3. While waiting to be admitted, treat these as a refusal: *You can't join this video call*,
   *Returning to home screen*, a page off `meet.google.com`. Then retry. If Meet asks *Are you still there?*,
   click to keep waiting.
4. Retry gently: a **fresh Chrome profile** for each attempt, a 20–60 s pause between attempts, at most
   3–4 attempts, no 8× quick reloads. Then end the bot with a clear reason (new `end_reason`
   `refused_by_google`) so the API and dashboard say what happened instead of "never admitted" after 15 min.
5. Fix the misleading log line "still refuses after 8 reloads" when no reload happened.
6. Tests for each case, using the saved DOM dumps and screenshots as fixtures.

### Phase 2: Make the join look like a person (1–2 days). Likely to help

1. **chromedriver:** patch it in the Docker image at build time, removing the whole `cdc_` block the way
   Attendee does (not just renaming it as on the laptop). Pin the Chrome and chromedriver versions so a
   rebuild never changes them silently. The bot refuses to start (or warns loudly) if the marker is still
   present. Use the same patch on the laptop.
2. **No scripts in the page during the join screens:** find buttons and their screen positions with
   Chrome DevTools DOM commands (`DOM.querySelector`, `DOM.getBoxModel`), which run no JavaScript in the
   page. Click and type only with the existing real (XTEST) mouse and keyboard. That brings the in-page
   commands before *Ask to join* from a few hundred down to zero. Normal Selenium is used again only after
   the bot is admitted.
3. **Human pacing:** wait a random 10–40 s after the page is ready, with small idle mouse movements; vary
   the order and speed of steps; enter the name by pasting it (as Attendee does) or by typing more
   unevenly.
4. **Browser that matches the network:** set `TZ=Asia/Kolkata` for Chrome (a setting), use a normal
   desktop window size, and install the usual fonts.
5. Rebuild the image and recreate the container on the dev server.

### What was built (TASK-003, 2026-12-22)

| Plan item | Built as |
|---|---|
| Phase 0: record every attempt | `Bot.settings["join"]`: `outcome` (`asked`, `admitted`, `refused_by_google`, `denied`), `pace` and one entry per attempt (`refused_on_load`, `refused_after_ask`, `denied`, `unanswered`, `page_not_ready`, `no_name_box`, `no_join_button`, `asked`, `in_meeting`, `error`, with times). Shown as `join` in the bot API. No new `end_reason`: a refused bot still ends `never_admitted`, and `settings["join"]` says why. |
| Phase 1.1: guest button for the whole wait | `slow_join.py` waits up to 90 s for the page to be ready, then reads it every 2–3.5 s. A lost click is repeated once. |
| Phase 1.2: watch for a refusal after asking | It watches 30 s after "Ask to join". The join button still there after 8 s means the click was lost, so it clicks once more. |
| Phase 1.3: refusal while waiting | The admission wait reads the page quietly every 3 s. Refused, sent home, "Are you still there?" or the pre-join screen again, seen twice in a row, starts a new attempt, and so does "No one responded to your request" (Meet expires a request after about 10 min). "Someone in the call denied your request" ends the bot with no retry. |
| Phase 1.4: gentle retries | Up to `MEETBOT_JOIN_ATTEMPTS` (3) in total, each in a **fresh browser** (new profile), 45 s ±50 % apart. The 8× reload loop is gone. A bot gives up as soon as no attempt is left, instead of waiting until its max time. |
| Phase 2.1: chromedriver | `chromedriver_patch.py` blanks the injected `window.cdc_…` block in a cached copy at start-up, so it works with Selenium Manager and needs no image change. Checked on the real 157 driver: no marker globals in the page, `navigator.webdriver` false. |
| Phase 2.2: no scripts in the page | `quiet_page.py` reads the page only through DevTools DOM commands (`DOM.getDocument`, `DOM.getBoxModel`, `DOM.getNodeForLocation`). Clicks and typing go through the real X11 mouse and keyboard. Before admission, no script runs in the Meet page, and the lobby report and DOM dump are quiet too. |
| Phase 2.3: human pacing | `MEETBOT_JOIN_PACE=slow`: looks at the page 5–10 s with the hand resting and drifting (15–35 s at first, cut on 2026-12-22 because it felt far too long), pauses between steps, types at 0.12–0.32 s per key, rests on "Ask to join" before clicking, and presses Enter in the name box if the button can't be clicked. On the server it reached "Ask to join" 35 s after the page opened. `fast` keeps the old timing for comparison. |
| Phase 2.4: browser matches network | `MEETBOT_CHROME_TIMEZONE=Asia/Kolkata` (Chrome only). |
| Send the bot early | Backend `MEETBOT_JOIN_LEAD_SECONDS=60`. |

The live view now starts before the join, so the whole slow join can be watched.

### Phase 3: Signed-in bot account. DROPPED (2026-12-22: guest only, no Google profile)

Kept for the record only. `MEETBOT_CHROME_PROFILE_DIR` must stay empty.

The code already supports a signed-in Chrome profile (`MEETBOT_CHROME_PROFILE_DIR`). To make it work on
the server:

1. Create a **dedicated Google account** for the bot, preferably a Google Workspace user (for example
   `cygnus-bot@<company domain>`).
2. Add a sign-in helper for the server: it starts a normal Chrome (not automated) on a virtual screen
   that you open in the browser through the existing live view, so you can sign in and pass 2-step
   verification once.
3. Keep that "master" profile in a Docker volume. Each bot copies it to a temporary folder, because one
   Chrome profile can be used by only one Chrome at a time; this is what lets several bots run together.
4. Login mode `only_if_refused`: try as a guest first; if Google refuses twice, retry signed in. Or
   `always`.
5. Health check: every few hours, confirm the master profile is still signed in, and warn on the dashboard
   or in the logs when Google asks to sign in again.

Consequence to accept: a signed-in bot shows the **account's name** in the meeting (for example
"Cygnus Assistant"), not the per-request name such as "Guru Bot".

### Phase 4: Proof it works (½ day). This is the "done" test

On the dev server, with one test meeting and someone to admit the bot:

- 5 guest joins with `MEETBOT_JOIN_PACE=fast` and 5 with `slow`, into the same meeting, someone admitting
  each. Read each outcome from `settings["join"]` (bot API `join` field).
- Pass:
  - slow guest bots are admitted at least 4/5 after retries;
  - **no bot ever sits more than 60 s on a refused or home page**;
  - every failure ends with a clear reason.
- One comparison to confirm cause 2: the same browser with the old join (scripts in the page) against the
  new join (no scripts).

## 4. Decisions needed

1. Phases 0–2: built (TASK-003). Still needed: approval to rebuild the image and recreate the container on
   the dev server, then Phase 4.
2. Phase 3: decided 2026-12-22, **no** Google profile or account with the bot.
3. The manual join that worked: when was it, and on which machine (laptop or server)? Today's server logs
   show no manual join for bot 24; its page stayed on the guest screen until Meet sent it home.
