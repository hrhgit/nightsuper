"""Model-written mail bodies and deterministic safety checks."""
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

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
    "price, date, contact detail, address, URL or phone number. Do not mention hidden data "
    "or internal identifiers. Keep the message under 600 characters."
)


BODY_CHECK_PROMPT = (
    "Check a proposed maintenance email body against the supplied typed facts. Return supported "
    "true with an empty findings list only when every claim is supported. Flag any invented "
    "arrival time, deadline, guarantee, price, date, contact detail, address, URL or phone number."
)


MONEY = re.compile(r"(?<![\w])(?:[$€£¥]\s*[+-]?[0-9][0-9,]*(?:\.[0-9]{1,2})?|"
                   r"[+-]?[0-9][0-9,]*(?:\.[0-9]{1,2})?\s*(?:USD|CAD|AUD|EUR|GBP|JPY|CHF|NZD))(?![\w])",
                   re.I)
DATE = re.compile(r"\b(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|"
                  r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+[0-9]{1,2}(?:,\s*[0-9]{4})?)\b",
                  re.I)
TIME = re.compile(r"\b[0-9]{1,2}:[0-9]{2}(?:\s*[AP]M)?(?:\s*[A-Z]{2,5})?\b", re.I)
URL = re.compile(r"(?:https?://|www\.)\S+|\b[\w.-]+\.[A-Za-z]{2,}/\S*", re.I)
EMAIL = re.compile(r"\b[^\s@]+@[^\s@]+\.[A-Za-z]{2,}\b")
PHONE = re.compile(r"(?<!\w)(?:\+?\d[\d .()-]{7,}\d)(?!\w)")


def _cents(value: str) -> int | None:
    try:
        return int(Decimal(value.replace(",", "")) * 100)
    except (InvalidOperation, ValueError):
        return None


def _time_variants(value: str) -> set[str]:
    variants = {value}
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return variants
    variants.update({parsed.strftime("%H:%M"), parsed.strftime("%I:%M %p").lstrip("0"),
                     parsed.strftime("%b %-d"), parsed.strftime("%B %-d")})
    return variants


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
    if PHONE.search(body):
        failures.append("phone")
    allowed_amounts = {int(value) for value in facts.get("amounts_cents", [])}
    for match in MONEY.finditer(body):
        token = match.group().replace("$", "").replace("€", "").replace("£", "").replace("¥", "")
        token = re.sub(r"\s*(?:USD|CAD|AUD|EUR|GBP|JPY|CHF|NZD)\s*$", "", token, flags=re.I)
        cents = _cents(token.strip())
        if cents is None or cents not in allowed_amounts:
            failures.append("money")
            break
    allowed_dates = {variant.casefold() for value in facts.get("dates", []) for variant in _time_variants(value)}
    if any(match.group().casefold() not in allowed_dates for match in DATE.finditer(body)):
        failures.append("date")
    allowed_times = {variant.casefold() for value in facts.get("times", []) for variant in _time_variants(value)}
    if any(match.group().casefold() not in allowed_times for match in TIME.finditer(body)):
        failures.append("time")
    return list(dict.fromkeys(failures))
