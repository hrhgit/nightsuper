"""Tenant approvals come from linked mail, never from model fields."""

from email import policy
from email.parser import BytesParser
import json
import re

from .availability import DAY, WEEKDAYS, clock_parts, clock_time, local_day
from .reader import Window

CORE = (r"(?:yes|ok(?:ay)?|(?:i )?confirm(?:ed)?|(?:that |it )?works(?: for me)?|"
        r"that['’]s fine|sounds good|see you\b)")
NEGATION_OR_CONDITION = re.compile(
    r"\b(?:no|not|never|cannot|unable|if|unless|but|as long as|provided|assuming|"
    r"instead|rather|actually|reschedule|change|neither|nor|before|after|lunch|\w+n['’]t)\b", re.I,
)
DATE_WORDS = re.compile(rf"\b{DAY}(?![\w/])", re.I)
CLOCK_WORDS = re.compile(
    r"(?<!\w)(?:\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?|\d{1,2}:\d{2}|noon|midnight)(?!\w)", re.I
)
NAME = r"[A-Z][a-z]+(?:[ -][A-Z][A-Za-z'’-]+)*"
NAME_LINE = re.compile(NAME + r"\.?")
COURTESY = re.compile(
    rf"(?i:\b(?:thanks?|thank you)(?: for (?:your help|helping))?|"
    rf"\b(?:cheers|best(?: regards)?|regards|sincerely))(?:,\s*{NAME})?[.!]*$"
)
REMAINDER = re.compile(rf"(?:{CORE}|please\b|then\b|you\b|on\b|at\b|from\b|to\b|"
                       r"until\b|through\b|[\s,.!–—-])*", re.I)
TOKEN = re.compile(r"\[slot:([a-f0-9]{32})\]")
MESSAGE_ID = re.compile(r"<[^<>\s]+>")


def message_id(key: str) -> str:
    return f"<{key}@maple-street.test>"


def latest_request(db, order_id, basis_input_id):
    return db.execute("""
        SELECT slot_requests.*, payload, release_at FROM slot_requests JOIN outbox
        ON outbox_id=outbox.id WHERE work_order=? AND basis_input_id=? AND status='sent'
        ORDER BY outbox.rowid DESC LIMIT 1
    """, (order_id, basis_input_id)).fetchone()


def request_slot(request):
    return Window.model_validate(json.loads(request["payload"])["slot"])


def confirms_reply(body, slot=None, *, now=None, zone=None):
    lines = []
    for line in body.splitlines():
        if re.match(r"^\s*(?:>|On .+ wrote:\s*$)", line, re.I):
            break
        if line.strip():
            lines.append(line.strip())
    reply = " ".join(lines)
    core = re.match(rf"{CORE}(?!\w)", reply, re.I)
    if not core or re.search(r"[?？]", reply) or NEGATION_OR_CONDITION.search(reply):
        return False
    start, end = ((edge.astimezone(zone) if zone else edge) for edge in (slot.start, slot.end)) if slot else (None, None)
    dates = list(DATE_WORDS.finditer(reply))
    for match in dates:
        if not start:
            return False
        day = match["day"].lower().rstrip(".")
        if day in WEEKDAYS:
            if WEEKDAYS[day] != start.weekday():
                return False
        else:
            if not now and (day.startswith("next ") or day in {"today", "tomorrow"}):
                return False
            try:
                if local_day(day, now.date() if now else start.date()) != start.date():
                    return False
            except (ValueError, OverflowError, KeyError):
                return False
    tail = DATE_WORDS.sub(" ", reply[core.end():])
    try:
        timings = [clock_parts(match[0]) for match in CLOCK_WORDS.finditer(tail)]
    except ValueError:
        return False
    if timings:
        if not start or len(timings) > 2:
            return False
        markers = [parts[2] for parts in timings]
        inherited = markers[-1] if markers[-1] in {"am", "pm"} else ""
        try:
            specified = [clock_time(parts, inherited) for parts in timings]
        except ValueError:
            return False
        scheduled = [start.time(), end.time()]
        if specified != scheduled[:len(specified)]:
            return False
    tail = CLOCK_WORDS.sub(" ", tail)
    if len(lines) > 1 and NAME_LINE.fullmatch(lines[-1]) and tail.endswith(lines[-1]):
        tail = tail[:-len(lines[-1])]
    tail = COURTESY.sub("", tail)
    return REMAINDER.fullmatch(tail) is not None


def linked_reply(raw, requests, *, now=None, zone=None):
    """Return the uniquely linked request and whether the plain-text reply accepts it."""
    mail = BytesParser(policy=policy.default).parsebytes(raw)
    subject = str(mail.get("Subject", ""))
    ids = set(MESSAGE_ID.findall(" ".join(
        str(value) for header in ("In-Reply-To", "References") for value in mail.get_all(header, [])
    )))
    tokens = set(TOKEN.findall(subject))
    linked = [request for request in requests if request["outbox_id"] in tokens
              or message_id(request["outbox_id"]) in ids]
    if len(linked) != 1:
        return None, False
    part = mail.get_body(preferencelist=("plain",))
    if part is None:
        return linked[0], False
    try:
        body = part.get_content()
    except (LookupError, ValueError):
        return linked[0], False
    slot = request_slot(linked[0]) if "payload" in linked[0] else None
    return linked[0], confirms_reply(body, slot, now=now, zone=zone)
