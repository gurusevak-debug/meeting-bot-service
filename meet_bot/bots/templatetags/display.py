"""Template filters for times and durations (design §9; Req 25.2, 25.4).

`|local_dt` renders a stored UTC time in `DISPLAY_TIME_ZONE` with the zone abbreviation, so
nobody has to convert in their head; `|clock` renders a Meeting_Clock offset in
milliseconds as `HH:MM:SS`.
"""

from __future__ import annotations

from django import template
from django.utils import timezone

from bots.dashboard.queries import display_zone

register = template.Library()


@register.filter
def local_dt(value, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """A stored datetime in the display zone, e.g. "2026-10-28 15:30 IST"."""
    if not value:
        return "-"
    local = timezone.localtime(value, display_zone())
    return f"{local.strftime(fmt)} {local.tzname()}"


@register.filter
def local_time(value) -> str:
    return local_dt(value, "%H:%M")


@register.filter
def clock(value) -> str:
    """Milliseconds on the Meeting_Clock as HH:MM:SS (00:12:34)."""
    try:
        total = max(0, int(value))
    except (TypeError, ValueError):
        return "00:00:00"
    hours, rest = divmod(total // 1000, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


@register.filter
def duration(value) -> str:
    """Milliseconds as a short human duration (1h 02m, 12m 30s, 45s)."""
    try:
        total = max(0, int(value)) // 1000
    except (TypeError, ValueError):
        return "-"
    if not total:
        return "-"
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {seconds:02d}s"
    return f"{seconds}s"


@register.filter
def seconds_left(value) -> str:
    try:
        total = int(value)
    except (TypeError, ValueError):
        return "-"
    minutes, seconds = divmod(max(0, total), 60)
    return f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
