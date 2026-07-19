---
inclusion: always
---

# Coding Standards (Python / Django)

Applies to all code in this project. Keep it simple, readable, and production-grade.

## Python
- Target Python 3.10+. Use modern typing (`str | None`, not `Optional[str]`).
- Type-hint every function signature (params and return). Public functions get a
  short docstring explaining *why*, not *what*.
- Follow PEP 8. Format with the project formatter (ruff/black); never hand-format.
- Prefer pure functions and small units. Max ~50 lines per function; refactor beyond that.
- No bare `except:`. Catch specific exceptions. Never swallow errors silently —
  log with context and re-raise or handle deliberately.
- No `print()` for diagnostics. Use the `logging` module with module-level loggers:
  `logger = logging.getLogger(__name__)`.
- Never hardcode secrets, URLs, ports, or credentials. Read from settings/env.
- Validate and sanitize all external input (HTTP, websocket, caption payloads).

## Django
- Fat models / thin views. Business logic lives in models or dedicated service
  modules, not in views or management commands.
- One responsibility per module. Keep `models.py`, `serializers.py`, `views.py`,
  `urls.py`, and `admin.py` cleanly separated.
- Every model change ships with a migration in the same task. Never edit applied migrations.
- Use `choices` (IntegerChoices/TextChoices) for enum-like fields, never magic values.
- Use `select_related`/`prefetch_related` for any query that crosses a FK in a loop.
- Wrap multi-write operations in `transaction.atomic()`.
- DRF: read endpoints are read-only (`ReadOnlyModelViewSet` / generic read views).
  Serializers define the API contract explicitly — no `fields = "__all__"`.

## Naming
- `snake_case` for functions/variables, `PascalCase` for classes, `UPPER_SNAKE` for constants.
- Names describe intent. Avoid abbreviations except well-known ones (`url`, `id`, `db`).

## Comments
- Comment non-obvious logic and platform quirks (e.g. Google Meet DOM timing), not
  self-evident code. Keep comments truthful and current.

## Security defaults
- Any network-exposed endpoint (API, websocket, live-view) must state its auth posture.
  Prototype endpoints are localhost-bound and unauthenticated — document this explicitly
  in code and never widen binding without adding auth.
