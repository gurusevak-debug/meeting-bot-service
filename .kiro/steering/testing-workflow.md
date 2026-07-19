---
inclusion: always
---

# Testing & Workflow

## Test-driven, always verified
- Write tests before or alongside the implementation for every task.
- Use Django's test runner (`python manage.py test`) with `pytest`-style clarity if
  `pytest-django` is added. Tests must run against a throwaway test DB, never `db.sqlite3`.
- After any change, run `python manage.py check` and the relevant tests. Fix failures
  before presenting work. Never report a task done without green tests.
- Unit-test pure logic (caption manager, role election, serializers) without a browser.
- Guard live-browser / real-meeting paths behind an env flag so the default test run is
  fast and offline. Mock Selenium `driver` and subprocesses (`x11vnc`, `websockify`, PulseAudio).

## Test quality
- One behavior per test; descriptive names (`test_second_bot_on_url_becomes_listener`).
- Assert on outcomes (DB rows, API shape), not implementation details.
- Cover edge cases: partial→final captions, duplicate `source_uuid`, transcriber leaving,
  multiple speakers, empty transcript.

## Definition of done (per task)
1. Code + tests written.
2. `manage.py check` passes; migrations created if models changed.
3. Relevant tests green.
4. The task's demo step in REQUIREMENT.md works.
5. Temporary/debug files cleaned up.

## Git
- Commit only when the user asks. Stage specific files, not `git add .`.
- Conventional commit messages (`feat:`, `fix:`, `test:`, `chore:`, `docs:`).
- Never commit `db.sqlite3`, `venv/`, secrets, or `.env`. Keep `.gitignore` current.
- No destructive git operations without explicit approval.
