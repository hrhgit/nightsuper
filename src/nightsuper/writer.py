"""Model-written mail bodies and deterministic safety checks."""
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from pydantic import Field

from .world import Spec


class BodyDraft(Spec):
    body: str


class BodyCheck(Spec):
    supported: bool
    findings: list[str] = Field(default_factory=list)


BODY_PROMPT = (
    "Write only the body of a short maintenance email and return it as the body field. "
    "Use only the supplied typed facts. Do not invent an arrival time, deadline, guarantee, "
    "price, date, contact detail, address, URL or phone number. Write for the recipient_role "
    "and the purpose. Only state an amount that appears in the facts for this recipient. "
    "earlier_contact_count and earlier_contact_times describe earlier mail to this recipient "
    "only. Do not include a subject line. Do not mention hidden data or internal identifiers. "
    "Keep the message under 600 characters."
)


BODY_CHECK_PROMPT = (
    "Check a proposed maintenance email body against the supplied typed facts. Return supported "
    "true with an empty findings list only when every claim is supported. Flag any invented "
    "arrival time, deadline, guarantee, price, date, contact detail, address, URL or phone number. "
    "Also flag any claim that does not fit the recipient_role or the purpose, such as asking a "
    "tenant to do or authorize repair work, or telling a tenant about a vendor spending limit. "
    "If the body states a number of earlier contacts, it must match earlier_contact_count, which "
    "counts earlier mail to this recipient only. Judge only what the body says: do not flag facts "
    "that the body leaves out."
)


MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July", "August",
               "September", "October", "November", "December")
MONTHS = {name.lower(): number for number, name in enumerate(MONTH_NAMES, 1)}
MONTHS.update({name[:3]: number for name, number in list(MONTHS.items())})
MONTHS["sept"] = 9
MONTH = (r"(?:January|February|March|April|May|June|July|August|September|October|November|"
         r"December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept|Sep|Oct|Nov|Dec)\.?")
WEEKDAY = (r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|"
           r"Mon|Tues|Tue|Wed|Thurs|Thu|Fri|Sat|Sun)\.?")
ORDINAL = r"(?:st|nd|rd|th)?"
ISO_DATETIME = re.compile(r"(?<![\w-])\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?"
                          r"(?:Z|[+-]\d{2}:?\d{2})?(?![\w:])", re.I)
DATE = re.compile(
    rf"(?<![\w/-])(?:(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})(?![\w-])"
    rf"|(?:{WEEKDAY},?\s+)?(?:the\s+)?(?:(?P<month>{MONTH})\s+(?P<day>\d{{1,2}}){ORDINAL}"
    rf"|(?P<day_first>\d{{1,2}}){ORDINAL}\s+(?:of\s+)?(?P<month_after>{MONTH}))"
    rf"(?:,?\s+(?P<year>\d{{4}}))?(?![\w])"
    rf"|(?P<slash_month>\d{{1,2}})/(?P<slash_day>\d{{1,2}})(?:/(?P<slash_year>\d{{4}}|\d{{2}}))?(?![\w/]))",
    re.I)
ZONE_NAMES = {
    "pacific": "America/Los_Angeles", "pt": "America/Los_Angeles",
    "eastern": "America/New_York", "et": "America/New_York",
    "central": "America/Chicago", "ct": "America/Chicago",
    "mountain": "America/Denver", "mt": "America/Denver",
    "utc": "UTC", "gmt": "UTC",
}
ZONE_OFFSETS = {"pst": -8, "pdt": -7, "mst": -7, "mdt": -6, "cst": -6, "cdt": -5,
                "est": -5, "edt": -4}
ZONE_WORD = "|".join(sorted([*ZONE_NAMES, *ZONE_OFFSETS], key=len, reverse=True))
CLOCK = r"(?:\d{1,2}(?::\d{2})?(?:\s*[ap]\.?\s?m\.?)?|noon|midnight)"
TIMED = r"(?:\d{1,2}:\d{2}(?:\s*[ap]\.?\s?m\.?)?|\d{1,2}\s*[ap]\.?\s?m\.?|noon|midnight)"
ZONE_SUFFIX = rf"(?:\s+(?:{ZONE_WORD})\b)?"
TIME_RANGE = re.compile(
    rf"(?<![\w:$.,])(?P<start>{CLOCK})(?P<start_zone>{ZONE_SUFFIX})\s*(?:-|–|—|to\b|until\b|till\b|through\b)"
    rf"\s*(?P<end>{CLOCK})(?P<end_zone>{ZONE_SUFFIX})(?![\w:])", re.I)
TIME = re.compile(rf"(?<![\w:$.,])(?P<clock>{TIMED})(?P<zone>{ZONE_SUFFIX})(?![\w:])", re.I)
NUMBER = r"[0-9][0-9,]*(?:\.[0-9]{1,2})?"
CURRENCY = r"(?:USD|CAD|AUD|EUR|GBP|JPY|CHF|NZD|dollars?)"
MONEY = re.compile(rf"(?<![\w])(?:[$€£¥]\s*[+-]?(?P<symbol>{NUMBER})"
                   rf"(?:\s*(?:-|–|—|to)\s*[$€£¥]?(?P<range_end>{NUMBER})(?!\s*[A-Za-z%]|[0-9]))?"
                   rf"|[+-]?(?P<word>{NUMBER})\s*{CURRENCY})(?![\w])", re.I)
URL = re.compile(r"(?:https?://|www\.)\S+|\b[\w.-]+\.[A-Za-z]{2,}/\S*", re.I)
EMAIL = re.compile(r"\b[^\s@]+@[^\s@]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d .()-]{7,}\d)(?!\w)")


def _cents(value: str) -> int | None:
    try:
        return int(Decimal(value.replace(",", "")) * 100)
    except (InvalidOperation, ValueError):
        return None


def _zone(facts: dict) -> ZoneInfo:
    return ZoneInfo(facts.get("time_zone") or "America/Los_Angeles")


def _local_datetime(value: str, zone: ZoneInfo) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _fact_moments(facts: dict, key: str) -> list[datetime]:
    zone = _zone(facts)
    return [moment for value in facts.get(key, []) if (moment := _local_datetime(value, zone))]


def _blank(text: str, start: int, end: int) -> str:
    return text[:start] + " " * (end - start) + text[end:]


def _body_date(match) -> tuple[int, int, int | None] | None:
    try:
        if match["iso"]:
            parsed = date.fromisoformat(match["iso"])
            return parsed.month, parsed.day, parsed.year
        if match["slash_month"]:
            month, day = int(match["slash_month"]), int(match["slash_day"])
            year = match["slash_year"]
            year = None if not year else int(year) + (2000 if len(year) == 2 else 0)
        else:
            name = (match["month"] or match["month_after"]).lower().rstrip(".")
            month = MONTHS[name]
            day = int(match["day"] or match["day_first"])
            year = int(match["year"]) if match["year"] else None
        date(year or 2024, month, day)  # 2024 accepts February 29.
    except (KeyError, ValueError):
        return None
    return month, day, year


def _clock(value: str) -> tuple[int, int, str | None] | None:
    """Return hour, minute and am/pm (None when unstated) for a clock token."""
    text = re.sub(r"[\s.]", "", value.lower())
    if text == "noon":
        return 12, 0, "24h"
    if text == "midnight":
        return 0, 0, "24h"
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", text)
    if not match:
        return None
    hour, minute, meridiem = int(match[1]), int(match[2] or 0), match[3]
    if minute > 59:
        return None
    if meridiem:
        return (hour, minute, meridiem) if 1 <= hour <= 12 else None
    if hour > 23:
        return None
    # A leading zero or an hour past twelve can only be a 24-hour clock.
    return hour, minute, "24h" if hour > 12 or hour == 0 or match[1].startswith("0") else None


def _hour(parts, meridiem) -> tuple[int, int]:
    hour, minute, _ = parts
    if meridiem in {"am", "pm"}:
        hour = hour % 12 + (12 if meridiem == "pm" else 0)
    return hour, minute


def _range_clocks(start, end):
    """Resolve both edges of a range when one edge omits its am/pm."""
    if start[2] in {"am", "pm"} and end[2] is None:
        first = _hour(start, start[2])
        last = _hour(end, start[2])
        if last <= first:
            last = _hour(end, "pm" if start[2] == "am" else "am")
        return first, last
    if end[2] in {"am", "pm"} and start[2] is None:
        last = _hour(end, end[2])
        first = _hour(start, end[2])
        if first >= last:
            first = _hour(start, "am" if end[2] == "pm" else "pm")
        return first, last
    return _hour(start, start[2]), _hour(end, end[2])


def _in_zone(clock: tuple[int, int], zone_label: str, facts: dict) -> tuple[int, int] | None:
    label = zone_label.strip().lower()
    if not label:
        return clock
    local = _zone(facts)
    source = (ZoneInfo(ZONE_NAMES[label]) if label in ZONE_NAMES
              else timezone(timedelta(hours=ZONE_OFFSETS[label])))
    references = _fact_moments(facts, "dates") or _fact_moments(facts, "times")
    if not references:
        return None
    moment = datetime.combine(references[0].date(), time(*clock), source).astimezone(local)
    return moment.hour, moment.minute


def validate_body(body: str, facts: dict) -> list[str]:
    """Return deterministic rejection reasons. An empty list means the body is safe to queue."""
    failures = []
    if not isinstance(body, str) or not body.strip():
        return ["empty"]
    if len(body) > 600:
        failures.append("too_long")
    if URL.search(body):
        failures.append("url")
    if EMAIL.search(body):
        failures.append("email")
    allowed_amounts = {int(value) for value in facts.get("amounts_cents", [])}
    for match in MONEY.finditer(body):
        values = [match["symbol"] or match["word"], match["range_end"]]
        if any(_cents(value) not in allowed_amounts for value in values if value):
            failures.append("money")
            break

    zone = _zone(facts)
    fact_dates = {(moment.month, moment.day, moment.year) for moment in _fact_moments(facts, "dates")}
    fact_times = {(moment.hour, moment.minute) for moment in _fact_moments(facts, "times")}
    fact_instants = {moment.replace(second=0, microsecond=0)
                     for key in ("dates", "times") for moment in _fact_moments(facts, key)}
    text = body
    date_ok, time_ok = True, True
    for match in ISO_DATETIME.finditer(text):
        moment = _local_datetime(match.group().replace(" ", "T"), zone)
        if not moment or (moment.month, moment.day, moment.year) not in fact_dates:
            date_ok = False
        if not moment or moment.replace(second=0, microsecond=0) not in fact_instants:
            time_ok = False
        text = _blank(text, match.start(), match.end())
    for match in DATE.finditer(text):
        parsed = _body_date(match)
        if not parsed or not any(parsed[:2] == fact[:2] and parsed[2] in {None, fact[2]}
                                 for fact in fact_dates):
            date_ok = False
        text = _blank(text, match.start(), match.end())
    clocks = []
    for match in TIME_RANGE.finditer(text):
        start, end = _clock(match["start"]), _clock(match["end"])
        explicit = any(re.search(r"[:apnm]", match[key], re.I) for key in ("start", "end"))
        if not explicit:
            continue  # "2-3" with no clock marker is not a time.
        if not start or not end:
            time_ok = False
        else:
            first, last = _range_clocks(start, end)
            start_zone = match["start_zone"] or match["end_zone"]
            end_zone = match["end_zone"] or match["start_zone"]
            clocks.extend([(first, start_zone), (last, end_zone)])
        text = _blank(text, match.start(), match.end())
    for match in TIME.finditer(text):
        parts = _clock(match["clock"])
        if not parts:
            time_ok = False
            continue
        clocks.append((_hour(parts, parts[2]), match["zone"]))
    for clock, label in clocks:
        if _in_zone(clock, label or "", facts) not in fact_times:
            time_ok = False
    # Dates and times are blanked first, so "2026-11-28" is not read as a phone number.
    if PHONE.search(text):
        failures.append("phone")
    if not date_ok:
        failures.append("date")
    if not time_ok:
        failures.append("time")
    return list(dict.fromkeys(failures))
