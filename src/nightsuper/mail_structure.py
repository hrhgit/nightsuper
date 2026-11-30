"""Format checks for filed documents. A finding never needs the source payload."""
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from calendar import monthrange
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


def display_stamp(stamp):
    day, clock, zone = stamp
    # Present verified zone names as words. A slash-delimited TZID in an
    # attachment can also be masked as an opaque token by the intake reader.
    zone = " / ".join(piece.replace("_", " ") for piece in zone.split("/"))
    return " ".join(filter(None, (day, clock, zone)))


def broken_stamp(value, tzid):
    match = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z?))?", value)
    if not match:
        return None
    year, month, day, hour, minute, second, utc = match.groups()
    zone = "UTC" if utc and not tzid else ""
    if tzid and not utc and isinstance(tzid, str):
        try:
            zone = ZoneInfo(tzid).key
        except (ValueError, ZoneInfoNotFoundError):
            pass
    return f"{year}/{month}/{day}", f"{hour}:{minute}:{second}" if hour else "", zone


def calendar_offsets(zone, day, clock):
    """Offsets possible on the stated day, or within its month if that day is impossible."""
    try:
        if match := re.fullmatch(r"UTC([+-])(\d{2}):(\d{2})", zone):
            delta = timedelta(hours=int(match[2]), minutes=int(match[3]))
            tz = timezone(delta if match[1] == "+" else -delta)
        else:
            tz = ZoneInfo(zone)
        year, month, number = map(int, day.split("/"))
        last = monthrange(year, month)[1]
        days = (number,) if 1 <= number <= last else range(1, last + 1)
        local = time.fromisoformat(clock)
        return {datetime.combine(date(year, month, d), local, tz).replace(fold=fold).utcoffset()
                for d in days for fold in (0, 1)}
    except (ValueError, KeyError, OverflowError):
        return set()


def broken_event_findings(event, broken, location, body_ranges):
    stamps = dict(broken)
    for key in ("DTSTART", "DTEND"):
        if any(prop_key == key for prop_key, _ in event.errors):
            continue
        prop = event.get(key)
        value = getattr(prop, "dt", None)
        if isinstance(value, datetime):
            zone = getattr(value.tzinfo, "key", "") or ("UTC" if value.tzinfo is UTC else "")
            stamps[key] = value.strftime("%Y/%m/%d"), value.strftime("%H:%M:%S"), zone
        elif isinstance(value, date):
            stamps[key] = value.strftime("%Y/%m/%d"), "", ""
    if stamps.keys() == {"DTSTART", "DTEND"}:
        start_day, start_clock, start_zone = stamps["DTSTART"]
        end_day, end_clock, end_zone = stamps["DTEND"]
        try:
            reversed_clocks = time.fromisoformat(end_clock) <= time.fromisoformat(start_clock)
        except ValueError:
            reversed_clocks = False
        if start_day == end_day and start_zone and start_zone == end_zone and reversed_clocks:
            yield finding("invalid_calendar", f"{location}, DTEND",
                          f"On the stated date the end clock ({end_clock}) "
                          f"is not later than the start clock ({start_clock}).")
    if len(body_ranges) != 1:
        return
    (body_day, first, last, body_zone), body_location = body_ranges[0]
    differences = []
    if any(not day.endswith(body_day) for day, _, _ in stamps.values()):
        differences.append("date")
    for key, clock in (("DTSTART", first), ("DTEND", last)):
        if key in stamps and stamps[key][1] and stamps[key][1][:5] != clock:
            differences.append("start clock" if key == "DTSTART" else "end clock")
    for day, clock, zone in stamps.values():
        if not (body_zone and zone and clock) or zone == body_zone:
            continue
        body_offsets = calendar_offsets(body_zone, day, clock)
        event_offsets = calendar_offsets(zone, day, clock)
        if body_offsets and event_offsets and body_offsets.isdisjoint(event_offsets):
            differences.append("stated time zone")
            break
    if differences:
        body_value = display_stamp((body_day, f"{first}–{last}", body_zone))
        comparisons = [dict(location=body_location, value=body_value)]
        for key in ("DTSTART", "DTEND"):
            if key in stamps:
                comparisons.append(dict(location=f"{location}, {key}", value=display_stamp(stamps[key])))
        yield finding("conflicting_instructions", location,
                      "The message and the defective attachment differ in " + ", ".join(differences) + ".",
                      values=comparisons, conflict_kind="schedule")


def check_calendar(part, body_ranges=()):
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
        broken = {}
        invalid = {str(key) for key, _ in event.errors}
        for key in sorted(invalid):
            where = f"{location}, {key}"
            findings.append(finding("invalid_calendar", where, "The property could not be parsed."))
            if key in {"DTSTART", "DTEND", "RECURRENCE-ID"}:
                raw = event.get(key)
                invalid_value = getattr(raw, "ical_value", "")
                if isinstance(invalid_value, str):
                    stamp = broken_stamp(invalid_value, raw.params.get("TZID"))
                    if stamp:
                        shown = display_stamp(stamp)
                        findings.append(finding("impossible_time", where,
                                                f"{shown} is not a valid calendar date or time.",
                                                values=[dict(location=where, value=shown)]))
                        if key in {"DTSTART", "DTEND"}:
                            broken[key] = stamp
        if broken:
            findings.extend(broken_event_findings(event, broken, location,
                                                 body_ranges if len(events) == 1 else ()))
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


def inspect(decoded, body_ranges=()):
    findings = list(decoded.issues)
    slots = []
    calendars = [part for part in decoded.parts if part.format == ".ics"]
    for part in calendars:
        problems, events = check_calendar(part, body_ranges if len(calendars) == 1 else ())
        findings.extend(problems)
        slots.extend(events)
    return findings, slots
