"""Corroborate tenant availability with explicit local date and time ranges."""

import calendar
import re
from datetime import date, datetime, time, timedelta

from .reader import Window

MONTHS = {name.lower(): number for number in range(1, 13)
          for name in (calendar.month_name[number], calendar.month_abbr[number])}
MONTH = "|".join(MONTHS)
DAY = (rf"(?P<day>\d{{4}}-\d{{2}}-\d{{2}}|today|tomorrow|"
       rf"(?:{MONTH})\.?\s+\d{{1,2}}(?:,?\s+\d{{4}})?)")
CLOCK = r"(?:\d{1,2}:\d{2}(?:[ \t]*[ap]\.?m\.?)?|noon|midnight)"
TIME_RANGE = rf"(?P<start>{CLOCK})\s*(?:to\b|until\b|through\b|[-–—])\s*(?P<end>{CLOCK})"
ZONE = r"\s+(?:Pacific(?:\s+time)?|local\s+time)\b"
EXPLICIT_RANGES = (
    re.compile(rf"\b{DAY}[,.]?\s+(?:any\s*time\s+)?(?:from\s+)?{TIME_RANGE}"
               rf"(?:{ZONE}|(?=[.!?;\r\n]|$))", re.I),
    re.compile(rf"\b{TIME_RANGE}(?:{ZONE})?\s*,?\s*on\s+{DAY}(?![\w:])", re.I),
)


def local_day(value: str, today: date) -> date:
    value = value.lower()
    if value == "today":
        return today
    if value == "tomorrow":
        return today + timedelta(days=1)
    if value[:1].isdigit():
        return date.fromisoformat(value)
    month, day, *year = value.replace(".", "").replace(",", "").split()
    return date(int(year[0]) if year else today.year, MONTHS[month], int(day))


def local_time(value: str) -> time:
    value = value.lower().replace(".", "").replace(" ", "").replace("\t", "")
    if value == "noon":
        return time(12)
    if value == "midnight":
        return time(0)
    suffix = value[-2:]
    hour, minute = map(int, (value[:-2] if suffix in {"am", "pm"} else value).split(":"))
    if suffix in {"am", "pm"}:
        if not 1 <= hour <= 12:
            raise ValueError("Invalid twelve-hour time")
        hour = hour % 12 + (12 if suffix == "pm" else 0)
    return time(hour, minute)


def corroborate_windows(text: str, now: datetime, proposed: list[Window]) -> list[Window]:
    if not proposed:
        return []
    ranges = []
    for pattern in EXPLICIT_RANGES:
        for match in pattern.finditer(text):
            try:
                day = local_day(match["day"], now.date())
                start, end = (datetime.combine(day, local_time(match[edge]), now.tzinfo)
                              for edge in ("start", "end"))
            except ValueError:
                continue
            if start < end:
                ranges.append((start, end))
    return [window for window in proposed if any(start <= window.start < window.end <= end
                                                  for start, end in ranges)]
