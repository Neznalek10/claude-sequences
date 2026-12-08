"""Claude usage limits: spot a limit message, read when it resets, read the session usage
that `claude -p --output-format stream-json` reports in its `rate_limit_event`."""

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MAX_RESET_AHEAD = timedelta(days=8)
UNKNOWN_RESET_WAIT = timedelta(minutes=30)
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

# Only Claude's own wording counts. A bare "rate limit" is left out on purpose: tools that a
# step runs (for example `gh: API rate limit exceeded`) must stay ordinary failures.
LIMIT_RE = re.compile(
    r"\b(usage|session|weekly|daily|5-hour|five-hour)[ -]limit\b"
    r"|\bhit your (?:(?:session|weekly|usage) )?limit\b"
    r"|\bout of (?:extra )?usage\b",
    re.IGNORECASE,
)
EPOCH_RE = re.compile(r"\|(\d{10})\b")
ZONE_RE = re.compile(r"\s*\((?P<zone>[A-Za-z]+(?:/[A-Za-z0-9_+-]+)+|UTC|GMT)\)")
CLOCK_RE = re.compile(
    r"resets?\s+"
    rf"(?:(?P<month>{'|'.join(MONTHS)})[a-z]*\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?,?\s+"
    rf"|(?P<weekday>{'|'.join(WEEKDAYS)})[a-z]*\.?,?\s+)?"
    r"(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<meridiem>[ap]\.?m\.?)?",
    re.IGNORECASE,
)


def limit_text(result: dict) -> str:
    """The text to search for a limit notice. A call that printed no result event offers only
    its plain (non-JSON) output, so the conversation inside the stream is never read as one."""
    return str(result.get("limit_text", result.get("result")) or "")


def is_limit_result(result: dict) -> bool:
    """A finished call that reports a usage limit. A clean success never counts, so a step
    that merely talks about limits is not mistaken for one."""
    clean = not result.get("is_error") and result.get("subtype") == "success"
    return not clean and bool(LIMIT_RE.search(limit_text(result)))


def time_of_day(match: re.Match) -> time | None:
    hour, minute, meridiem = int(match["hour"]), int(match["minute"] or 0), match["meridiem"]
    if meridiem is None and match["minute"] is None:
        return None  # a bare number such as "resets 3" is too vague to trust
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if meridiem[0].lower() == "p" else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


def candidate_days(match: re.Match, now: datetime) -> list[date]:
    today = now.date()
    if match["month"]:
        month = MONTHS.index(match["month"].lower()) + 1
        days = []
        for year in (today.year, today.year + 1):
            try:
                days.append(date(year, month, int(match["day"])))
            except ValueError:
                continue
        return days
    if match["weekday"]:
        weekday = WEEKDAYS.index(match["weekday"].lower())
        return [d for d in (today + timedelta(days=i) for i in range(8)) if d.weekday() == weekday]
    return [today, today + timedelta(days=1)]


def next_wall_time(match: re.Match, now: datetime) -> datetime | None:
    tod = time_of_day(match)
    if tod is None:
        return None
    for day in candidate_days(match, now):
        candidate = datetime.combine(day, tod, tzinfo=now.tzinfo)
        if candidate.astimezone(timezone.utc) > now.astimezone(timezone.utc):
            return candidate
    return None


def reset_from_text(text: str, now: datetime) -> datetime | None:
    """When a limit message says the limit resets. The exact epoch form wins over the
    wall-clock form, which is read in the zone the message names (else in `now`'s zone)."""
    epoch = EPOCH_RE.search(text)
    if epoch:
        return datetime.fromtimestamp(int(epoch[1]), tz=timezone.utc).astimezone(now.tzinfo)
    clock = CLOCK_RE.search(text)
    if not clock:
        return None
    zone = ZONE_RE.match(text, clock.end())
    try:
        tz = ZoneInfo(zone["zone"]) if zone else None
    except (ZoneInfoNotFoundError, ValueError):
        tz = None
    return next_wall_time(clock, now.astimezone(tz) if tz else now)


def rejected_reset(info: dict | None) -> datetime | None:
    """Reset time of a window that the rate_limit_event marks as rejected."""
    if not isinstance(info, dict):
        return None
    windows = list((info.get("unifiedWindows") or {}).values()) + [info]
    for w in windows:
        if isinstance(w, dict) and w.get("status") == "rejected":
            try:
                return datetime.fromtimestamp(int(w["resetsAt"]), tz=timezone.utc).astimezone()
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
    return None


def session_usage(info: dict | None) -> dict | None:
    """The 5-hour window from a rate_limit_event: `{"used": 0..1, "resets_at": ISO, "status"}`.
    None when the event does not carry it (an older or newer CLI), so callers must cope."""
    try:
        window = info["unifiedWindows"]["five_hour"]
        used, resets = float(window["utilization"]), int(window["resetsAt"])
        resets_at = datetime.fromtimestamp(resets, tz=timezone.utc).astimezone()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
    if not 0 <= used <= 1:
        return None
    return {"used": used, "resets_at": resets_at.isoformat(), "status": str(window.get("status", ""))}


def limit_wait(result: dict, now: datetime) -> datetime | None:
    """Moment a limited call can be retried, without the safety buffer. None when nothing
    usable was reported, or the time is past or more than MAX_RESET_AHEAD away (misread)."""
    reset = reset_from_text(limit_text(result), now) or rejected_reset(result.get("rate_limit_info"))
    if reset is None or reset.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
        return None
    if reset - now > MAX_RESET_AHEAD:
        return None
    return reset
