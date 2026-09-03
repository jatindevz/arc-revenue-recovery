"""Time-window arithmetic for compliance gates.

All windows are defined in Asia/Kolkata because that is how the regulations are
written, while everything is stored in UTC. Conversion happens here and nowhere
else, so there is exactly one place a timezone bug can live.

The next-allowed-time helpers exist because "deny" is the wrong answer for a
quiet-hours violation. A promotional message at 03:00 IST should be *scheduled
for 09:00*, not dropped — dropping it silently loses recoverable revenue and
looks identical in the logs to a policy that works.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def parse_hhmm(value: str) -> time:
    hours, _, minutes = value.partition(":")
    return time(hour=int(hours), minute=int(minutes or 0))


def to_ist(moment: datetime) -> datetime:
    return moment.astimezone(IST)


def within_window(moment: datetime, start: str, end: str) -> bool:
    """Is ``moment`` inside the daily [start, end] window, IST?

    Handles a window that wraps midnight (start > end), which none of the current
    rules use but which a future one plausibly could.
    """
    local = to_ist(moment).time()
    window_start, window_end = parse_hhmm(start), parse_hhmm(end)
    if window_start <= window_end:
        return window_start <= local <= window_end
    return local >= window_start or local <= window_end


def next_window_open(moment: datetime, start: str, end: str) -> datetime:
    """Earliest instant at or after ``moment`` that falls inside the window.

    Returns ``moment`` unchanged when already inside, so callers can apply this
    unconditionally without special-casing.
    """
    if within_window(moment, start, end):
        return moment
    local = to_ist(moment)
    window_start = parse_hhmm(start)
    candidate = local.replace(
        hour=window_start.hour, minute=window_start.minute, second=0, microsecond=0
    )
    if candidate < local:
        candidate = candidate + timedelta(days=1)
    return candidate.astimezone(moment.tzinfo or IST)


def next_preferred_day(
    moment: datetime, preferred_days: list[int], *, min_hours: int, max_hours: int
) -> datetime:
    """Next payday-adjacent slot within [min_hours, max_hours] of ``moment``.

    Used for liquidity failures: re-presenting an insufficient-funds debit is
    worth timing to salary credit rather than to a fixed backoff curve. If no
    preferred day falls inside the allowed span, returns the ``min_hours`` mark
    so the cap is never silently exceeded to chase a better day.
    """
    earliest = moment + timedelta(hours=min_hours)
    latest = moment + timedelta(hours=max_hours)
    cursor = to_ist(earliest).replace(hour=10, minute=30, second=0, microsecond=0)
    if cursor < to_ist(earliest):
        cursor += timedelta(days=1)
    while cursor <= to_ist(latest):
        if cursor.day in preferred_days:
            return cursor.astimezone(moment.tzinfo or IST)
        cursor += timedelta(days=1)
    return earliest


def backoff_delay_minutes(
    attempt: int, *, base: float, multiplier: float, cap: float, jitter_frac: float, rand: float
) -> float:
    """Exponential backoff with full-width jitter.

    ``rand`` is injected rather than drawn here so the scheduler is deterministic
    under test. Jitter is not cosmetic: every merchant's retry cron fires on the
    hour, and un-jittered retries stack a synchronised load spike onto an issuer
    that is often already the reason for the original failure.
    """
    delay = min(base * (multiplier ** max(0, attempt - 1)), cap)
    spread = delay * jitter_frac
    return max(1.0, delay - spread + (2 * spread * rand))
