"""Format checks for filed documents. A finding never needs the source payload."""
import re
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from icalendar import Calendar
from icalendar.parser import Contentline, Contentlines


NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
CURRENCY = re.compile(r"([+-]?)([$€£¥])\s*(.+)")
DATE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(AM|PM))?(Z|[+-]\d{2}:\d{2})?", re.I)
ISO_DATE_TIME = re.compile(r"(\d{4}[-/]\d{1,2}[-/]\d{1,2})[T ](.+)")


def finding(kind, location, detail, **fields):
    return dict(kind=kind, location=location, detail=detail, **fields)


def money(value):
    text = str(value).strip()
    if currency := CURRENCY.fullmatch(text):
        sign, unit, text = currency.groups()
        text = sign + text
    else:
        unit = ""
    if not NUMBER.fullmatch(text):
        return None
    try:
        return unit, Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def date_value(value):
    parts = DATE.fullmatch(value)
    if not parts:
        raise ValueError("Expected a year, month and day")
    return date(*map(int, parts.groups()))


def time_value(value):
    parts = CLOCK.fullmatch(value)
    if not parts:
        raise ValueError("Expected hours and minutes")
    hour, minute, second, meridiem, offset = parts.groups()
    if meridiem:
        if not 1 <= int(hour) <= 12:
            raise ValueError("Invalid 12-hour time")
        hour = str(int(hour) % 12 + (12 if meridiem.upper() == "PM" else 0))
    if offset and offset.upper() != "Z":
        time(int(offset[1:3]), int(offset[4:6]))
    return time.fromisoformat(f"{int(hour):02}:{minute}:{second or '00'}{(offset or '').upper()}")


def cell_type(value):
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    text = str(value).strip()
    if ISO_DATE_TIME.fullmatch(text):
        return "date and time"
    if DATE.fullmatch(text):
        return "date"
    if CLOCK.fullmatch(text):
        return "time"
    if amount := money(text):
        return "currency" if amount[0] else "number"
    return None


def temporal_value(value, kind):
    if kind == "date and time":
        day, clock = ISO_DATE_TIME.fullmatch(value).groups()
        return datetime.combine(date_value(day), time_value(clock))
    return date_value(value) if kind == "date" else time_value(value)


def time_display(value):
    if match := ISO_DATE_TIME.fullmatch(value):
        return match[1].replace("-", "/") + " " + match[2]
    return value.replace("-", "/") if DATE.fullmatch(value) else value


def event_value(value, where, findings, *, utc_with_tzid):
    if value is None:
        return None
    tzid = value.params.get("TZID")
    result = getattr(value, "dt", None)
    if not isinstance(result, date):
        findings.append(finding("invalid_calendar", where, "The property is not a date or time."))
        return None
    if not isinstance(result, datetime):
        if tzid:
            findings.append(finding("invalid_calendar", where, "An all-day date cannot specify a time zone."))
        return result
    if tzid:
        try:
            ZoneInfo(tzid)
        except (ZoneInfoNotFoundError, ValueError):
            # icalendar can resolve a custom VTIMEZONE supplied by the document.
            if result.tzinfo is None:
                findings.append(finding("invalid_calendar", where, "The named time zone is unresolved."))
        if utc_with_tzid:
            findings.append(finding("invalid_calendar", where, "TZID and a UTC time are both specified."))
    elif result.tzinfo is None:
        findings.append(finding("invalid_calendar", where, "The timed property has no time zone."))
    if result.tzinfo and result.astimezone(UTC).astimezone(result.tzinfo).replace(tzinfo=None) != result.replace(tzinfo=None):
        findings.append(finding("impossible_time", where, "Local time falls in a daylight-saving gap."))
    return result


def utc_zone_conflicts(text):
    index, in_event, conflicts = 0, False, set()
    for line in Contentlines.from_ical(text):
        try:
            key, params, value = Contentline(line).parts()
        except ValueError:
            continue
        key, value = key.upper(), value.upper()
        if key == "BEGIN" and value == "VEVENT":
            index += 1
            in_event = True
        if key == "END" and value == "VEVENT":
            in_event = False
        if in_event and key in {"DTSTART", "DTEND"} and "TZID" in params and value.endswith("Z"):
            conflicts.add((index, key))
    return conflicts


def check_calendar(part):
    findings, slots = [], []
    try:
        parsed = Calendar.from_ical(part.text)
        events = parsed.walk("VEVENT")
        contradictory_zones = utc_zone_conflicts(part.text)
    except (ValueError, TypeError, OverflowError, IndexError):
        findings.append(finding("invalid_calendar", f"{part.name}, VCALENDAR", "Calendar could not be parsed."))
        return findings, slots
    if not events:
        findings.append(finding("invalid_calendar", f"{part.name}, VEVENT", "The calendar contains no event."))
    for index, event in enumerate(events, 1):
        location = f"{part.name}, VEVENT {index}"
        invalid = {str(key) for key, _ in event.errors}
        for key in sorted(invalid):
            where = f"{location}, {key}"
            findings.append(finding("invalid_calendar", where, "The property could not be parsed."))
            if key in {"DTSTART", "DTEND", "RECURRENCE-ID"}:
                raw = event.get(key)
                invalid_value = getattr(raw, "ical_value", "")
                if isinstance(invalid_value, str):
                    date_shape = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})Z?)?",
                                              invalid_value)
                    if date_shape:
                        year, month, day, hour, minute, second = date_shape.groups()
                        shown = f"{year}/{month}/{day}"
                        if hour is not None:
                            shown += f" {hour}:{minute}:{second}"
                        findings.append(finding("impossible_time", where,
                                                f"{shown} is not a valid calendar date or time."))
        if "DTSTART" not in event and "DTSTART" not in invalid:
            findings.append(finding("invalid_calendar", f"{location}, DTSTART", "The event has no start."))
        values = {}
        for key in ("DTSTART", "DTEND"):
            raw = event.get(key)
            if isinstance(raw, list):
                competing = [dict(location=f"{location}, {key}, value {number}", value=item.dt.isoformat())
                             for number, item in enumerate(raw, 1) if isinstance(getattr(item, "dt", None), date)]
                detail = "The property occurs more than once. " + " ".join(
                    f"{item['location']} gives {item['value']}." for item in competing)
                findings.append(finding("invalid_calendar", f"{location}, {key}", detail.strip(),
                                        values=competing))
            elif key not in invalid:
                values[key] = event_value(raw, f"{location}, {key}", findings,
                                          utc_with_tzid=(index, key) in contradictory_zones)
        start, end = values.get("DTSTART"), values.get("DTEND")
        if start is not None and end is not None:
            try:
                if isinstance(start, datetime) and isinstance(end, datetime) and start.tzinfo and end.tzinfo:
                    reversed_ = start.astimezone(UTC) >= end.astimezone(UTC)
                else:
                    reversed_ = start >= end
            except TypeError:
                findings.append(finding("invalid_calendar", f"{location}, DTSTART and DTEND",
                                        "The start and end use incompatible date or time-zone formats."))
            else:
                if reversed_:
                    findings.append(finding("invalid_calendar", f"{location}, DTEND",
                                            "The event end must be later than the start."))
        if start is not None:
            slots.append((location, start, end))
    return findings, slots


def inspect(decoded):
    findings = list(decoded.issues)
    slots = []
    for part in decoded.parts:
        if part.format == ".ics":
            problems, events = check_calendar(part)
            findings.extend(problems)
            slots.extend(events)
    return findings, slots
