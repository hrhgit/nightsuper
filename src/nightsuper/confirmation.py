"""Tenant approvals come from linked mail, never from model fields."""

from email import policy
from email.parser import BytesParser
import json
import re

from .reader import Window

AFFIRMATIVE = re.compile(
    r"(?:yes|ok(?:ay)?|(?:i )?confirm(?:ed)?|(?:that |it )?works(?: for me)?|"
    r"that['’]s fine|see you then)"
    r"(?:[\s,.!]+(?:yes|ok(?:ay)?|(?:i )?confirm(?:ed)?|(?:that |it )?works(?: for me)?|"
    r"that['’]s fine|see you then|thank(?:s| you)))*[.!]*", re.I,
)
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


def linked_reply(raw, requests):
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
    # Only a short affirmative reply is accepted. Quoted history cannot supply it.
    lines = []
    for line in body.splitlines():
        if re.match(r"^\s*(?:>|On .+ wrote:\s*$)", line, re.I):
            break
        lines.append(line.strip())
    reply = " ".join(" ".join(lines).split())
    return linked[0], AFFIRMATIVE.fullmatch(reply) is not None
