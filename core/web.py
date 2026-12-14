"""Small helpers shared by the page handlers of every package."""
import re
from datetime import timezone

from flask import request

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def form_list(name: str) -> list[str]:
    """Comma-separated form field -> list of non-empty strings."""
    return [s.strip() for s in request.form.get(name, "").split(",") if s.strip()]


def form_int(name: str, lo: int, hi: int):
    """Integer form field within [lo, hi], else None."""
    try:
        v = int(request.form.get(name, ""))
    except ValueError:
        return None
    return v if lo <= v <= hi else None


def fmt_dt(value, fmt="%Y-%m-%d %H:%M"):
    """Show a stored time in this computer's local time. SQLite gives times back without a time zone;
    they are stored in UTC, so mark them as UTC before converting."""
    if not value:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime(fmt)
