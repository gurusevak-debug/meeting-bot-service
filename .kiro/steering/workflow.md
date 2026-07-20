---
inclusion: always
---

# How We Work (task workflow)

A systematic loop so the project moves in one clear direction. Any agent (or person) working
here MUST follow it.

## The documents and their roles
- `REQUIREMENT.md` — the prototype spec (Tasks 1–10). Historical + still-true design. DONE.
- `ALL_TASKS.md` — the **production backlog**. The single source of "what to do next". Tasks
  are picked from here, in order, respecting dependencies.
- `task.md` — the **working file** for the ONE task currently in progress: the picked task
  broken into small, verifiable subtasks with statuses. Overwritten when a new task starts.
- `AGENTS.md` — orientation for a new agent/contributor (what the project is, where things are).
- `.kiro/steering/*` — always-on rules (this file, coding standards, architecture, testing).
- `.kiro/skills/*` — deep, load-on-demand how-tos for specific areas.

## The loop (one task at a time)
1. **Pick** the next task in `ALL_TASKS.md` that is `[ ]` and whose dependencies are done.
   Do not start a later task early. Do only what the task asks — no scope creep.
2. **Expand** it into `task.md` as small subtasks in the established style: each subtask has
   *What / Why / Do this (exact code or command) / You should see*. Small enough that a smaller
   model — or a careful human — can do them one at a time.
3. **Implement test-first**: write/adjust tests, then code. Keep changes scoped to the task.
4. **Verify**: run `python manage.py check` and `python manage.py test bots`. Fix failures.
   Do the task's demo step. Never mark done on red tests.
5. **Close**: tick the subtask boxes in `task.md`; when all pass, mark the task `[x]` in
   `ALL_TASKS.md` with a one-line note (what shipped + date). Keep both files in sync.
6. **Report** briefly and stop. Wait before starting the next task unless told to continue.

## Rules
- One task in progress at a time. `task.md` reflects exactly that task.
- Keep the docs truthful: if reality differs from a plan doc, update the doc.
- Prefer the simplest change that satisfies the task and its acceptance criteria.
- If a task turns out bigger than one sitting, split it in `ALL_TASKS.md` rather than sprawling.
- New ideas that aren't the current task go into `ALL_TASKS.md` as future tasks, not into code.

## Definition of done (every task)
- Code + tests written; `manage.py check` clean; relevant tests green.
- Migrations created if models changed; docs/env examples updated if config changed.
- The task's acceptance criteria in `ALL_TASKS.md` are all met.
- Temporary/debug files cleaned up.
