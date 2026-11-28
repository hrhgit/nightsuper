"""Verify dates and times cited by a filed-mail reading, and compare appointments."""
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .availability import DAY, WEEKDAYS, local_day
from .mail_structure import DATE, ISO_DATE_TIME, date_value, time_value

DAYS = re.compile(rf"(?<![\w/])(?:\d{{4}}/\d{{1,2}}/\d{{1,2}}|{DAY})(?![\d/])", re.I)
CLOCKS = re.compile(
    r"(?<!\d)(?:\d{1,2}:\d{2}(?::\d{2})?(?:\s*[ap]\.?m\.?)?|\d{1,2}\s*[ap]\.?m\.?|\b(?:noon|midnight)\b)"
    r"(?:Z|[+-]\d{2}:\d{2})?(?![\d:])", re.I,
)
ZONES = re.compile(
    r"\b(?:UTC|GMT|UK|British|Pacific|Eastern|Central|Mountain|PST|PDT|EST|EDT|CST|CDT|MST|MDT)\b",
    re.I,
)
NAMED_ZONES = {
    "pacific": "America/Los_Angeles", "eastern": "America/New_York",
    "central": "America/Chicago", "mountain": "America/Denver", "utc": "UTC", "gmt": "UTC", "uk": "Europe/London", "british": "Europe/London",
}
OFFSETS = {"pst": -8, "pdt": -7, "mst": -7, "mdt": -6, "cst": -6, "cdt": -5, "est": -5, "edt": -4}


def read_clock(text):
    clock = text.replace(".", "").strip().lower()
    if clock in {"noon", "midnight"}:
        return time(12 if clock == "noon" else 0)
    if match := re.fullmatch(r"(\d{1,2})\s*([ap]m)", clock):
        clock = f"{match[1]}:00{match[2]}"
    return time_value(clock)


def named_zone(excerpt):
    names = set(match.group().lower() for match in ZONES.finditer(excerpt))
    zones = {ZoneInfo(NAMED_ZONES[name]) if name in NAMED_ZONES
             else timezone(timedelta(hours=OFFSETS[name])) for name in names}
    return next(iter(zones)) if len(zones) == 1 else None


def cited_time(value, excerpt, now, *, period=False):
    """Return a checked value using the zone in the cited text or the property's zone."""
    if DATE.fullmatch(value):
        day, clock = value, None
    elif match := ISO_DATE_TIME.fullmatch(value):
        day, clock = match.groups()
    else:
        day, clock = None, value
    parsed_day = date_value(day) if day else None
    if parsed_day:
        found = set()
        for match in DAYS.finditer(excerpt):
            try:
                token = match.group()
                found.add(date_value(token) if DATE.fullmatch(token) else local_day(token, now.date()))
            except (ValueError, OverflowError):
                continue
        if parsed_day not in found:
            return None
    if not clock:
        if parsed_day is None:
            return None
        if period:
            return datetime.combine(parsed_day, time(), named_zone(excerpt) or now.tzinfo)
        return parsed_day
    wanted = read_clock(clock)
    for match in CLOCKS.finditer(excerpt):
        try:
            actual = read_clock(match.group())
        except ValueError:
            continue
        named = ZONES.match(excerpt[match.end():].lstrip())
        zone = actual.tzinfo or named_zone(named.group() if named else excerpt) or now.tzinfo
        actual = actual.replace(tzinfo=zone)
        if actual.replace(tzinfo=None) != wanted.replace(tzinfo=None):
            continue
        if not parsed_day:
            if wanted.tzinfo and actual.utcoffset() != wanted.utcoffset():
                continue
            return actual
        result = datetime.combine(parsed_day, actual)
        if result.utcoffset() != result.replace(fold=1).utcoffset():
            continue
        if wanted.tzinfo and result.utcoffset() != wanted.utcoffset():
            continue
        return result
    return None


def matches_time(first, second, zone):
    if isinstance(first, datetime) and isinstance(second, datetime):
        if first.tzinfo and second.tzinfo:
            return first.astimezone(UTC) == second.astimezone(UTC)
        return first.replace(tzinfo=None) == second.replace(tzinfo=None)
    if isinstance(second, datetime):
        if isinstance(first, time):
            local = second
            if first.tzinfo and second.tzinfo:
                local = second.astimezone(first.tzinfo)
            return first.replace(tzinfo=None) == local.time()
        return first == (second.astimezone(zone).date() if second.tzinfo else second.date())
    if isinstance(first, datetime):
        return matches_time(second, first, zone)
    if isinstance(first, time) and isinstance(second, time):
        # A named zone's offset can depend on the appointment date. Wait for the date
        # before deciding that two local clock values disagree across zones.
        if first.tzinfo != second.tzinfo and any(value.utcoffset() is None for value in (first, second)):
            return None
        return first == second
    if type(first) is type(second):
        return first == second
    return None


def named_period(excerpt, now):
    tokens = re.findall(r"\b(this|next)\s+(week|month)\b", excerpt, flags=re.I)
    if len(tokens) != 1:
        return None
    relative, unit = [part.casefold() for part in tokens[0]]
    day = now.date()
    shift = int(relative == "next")
    if unit == "week":
        start = day - timedelta(days=day.weekday()) + timedelta(weeks=shift)
        end = start + timedelta(weeks=1)
    else:
        month = day.year * 12 + day.month - 1 + shift
        start = date(month // 12, month % 12 + 1, 1)
        end = date((month + 1) // 12, (month + 1) % 12 + 1, 1)
    zone = named_zone(excerpt) or now.tzinfo
    return datetime.combine(start, time(), zone), datetime.combine(end, time(), zone)


def time_option(start, end, now):
    if not isinstance(start, datetime) or not isinstance(end, datetime) or not start.tzinfo or not end.tzinfo:
        return None
    start, end = start.astimezone(UTC), end.astimezone(UTC)
    if now < start < end:
        return start, end
    return None


DAYPARTS = {"morning": (time(8), time(12)), "afternoon": (time(12), time(17)),
            "evening": (time(17), time(21))}
DAYPART = re.compile(r"\b(?:" + "|".join(DAYPARTS) + r")\b", re.I)
DURATION = re.compile(r"\b([1-9]\d{0,3})[ \t-]+(minutes?|hours?)\b", re.I)


def period_duration(excerpt):
    minutes = {int(match[1]) * (60 if match[2].lower().startswith("hour") else 1)
               for match in DURATION.finditer(excerpt)}
    return timedelta(minutes=next(iter(minutes))) if len(minutes) == 1 else None


def relative_windows(excerpt, context, now):
    """Parse relative calendar expressions within a verified scheduling citation."""
    period = named_period(excerpt, now) or named_period(context, now)
    zone = named_zone(excerpt) or named_zone(context) or now.tzinfo
    days = []
    for token in DAYS.finditer(excerpt):
        value = token.group().casefold().rstrip(".")
        if period and value in WEEKDAYS:
            first = period[0].date()
            day = first + timedelta(days=(WEEKDAYS[value] - first.weekday()) % 7)
        else:
            try:
                day = date_value(value) if DATE.fullmatch(value) else local_day(value, now.astimezone(zone).date())
            except (ValueError, KeyError, OverflowError):
                continue
        days.append(day)
    part = {match.group().lower() for match in DAYPART.finditer(excerpt)}
    if len(part) > 1 or CLOCKS.search(excerpt):
        return []
    if not days:
        if not period or part:
            return []
        return [(max(now, period[0]).astimezone(UTC), period[1].astimezone(UTC))] if now < period[1] else []
    start, end = DAYPARTS[next(iter(part))] if part else (time(), time())
    result = []
    for day in sorted(set(days)):
        first = max(now, datetime.combine(day, start, zone))
        last = datetime.combine(day + timedelta(days=not part), end, zone)
        if first < last:
            result.append((first.astimezone(UTC), last.astimezone(UTC)))
    return result
