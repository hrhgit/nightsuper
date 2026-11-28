"""Sandbox-only transport and observations, invoked through Compose exec."""
import json
import smtplib
import sys
from datetime import datetime, timedelta
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import Path

from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.adapters.mail import Mailpit
from nightsuper.storage import connect
from nightsuper.world import Property, read_yaml

property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
command, *args = sys.argv[1:]
if command == "deliver":
    name, *delivery = args
    raw = sys.stdin.buffer.read()
    if Path(name).suffix.lower() == ".eml":
        message = BytesParser(policy=policy.default).parsebytes(raw)
    else:
        message = EmailMessage()
        formats = {".html": ("text", "html"), ".md": ("text", "markdown"), ".txt": ("text", "plain"),
                   ".csv": ("text", "csv"), ".tsv": ("text", "tab-separated-values"),
                   ".json": ("application", "json"), ".pdf": ("application", "pdf"),
                   ".ics": ("text", "calendar")}
        main, subtype = formats[Path(name).suffix.lower()]
        message.add_attachment(raw, maintype=main, subtype=subtype, filename=name)
    envelope = "fixture@maple-street.test"
    if delivery:
        role, = delivery
        contact = next(contact for contact in property_.contacts if contact.role == role)
        original = getattr(message.get("From"), "addresses", ())
        name_claim = original[0].display_name if len(original) == 1 else ""
        del message["From"]
        message["From"] = Address(display_name=name_claim, addr_spec=contact.email)
        envelope = contact.email
    original = message.get("To")
    if original is not None:
        message["X-Original-To"] = str(original)
        del message["To"]
    message["To"] = property_.inbox
    del message["X-Attachment-Filename"]
    message["X-Attachment-Filename"] = name
    with smtplib.SMTP("mailpit", 1025, timeout=10) as smtp:
        smtp.sendmail(envelope, [property_.inbox], message.as_bytes())
elif command == "seed-owner-calendar":
    owner = CalendarAdapter(None, property_.owner_calendar_id)
    try:
        owner.prepare()
        for index, start in enumerate((
            "2026-12-02T13:00:00-08:00", "2027-02-17T12:00:00-08:00", "2027-07-21T15:00:00-07:00",
        ), 1):
            first = datetime.fromisoformat(start)
            last = first + timedelta(hours=1)
            owner.put_event(f"owner-busy-{index}", first, last, "Busy")
            # Exercise the same read used by invitation drafts.
            assert owner.owner_free_windows(property_.owner_calendar_id, first, last) == []
            assert owner.owner_free_windows(property_.owner_calendar_id, last, last + timedelta(minutes=30))
    finally:
        owner.close()
elif command == "observe":
    run_id, = args
    mail = Mailpit()
    messages = []
    # Scan retrievable raw mail for all envelope recipients, including unexpected ones.
    for raw in mail.all_messages():
        message = BytesParser(policy=policy.default).parsebytes(raw)
        sender = getattr(message.get("From"), "addresses", ())
        if (message.get("X-NightSuper-Run") != run_id or len(sender) != 1
                or sender[0].addr_spec != property_.inbox):
            continue
        messages.append(dict(
            to=[address.addr_spec for address in message["To"].addresses],
            raw=raw.decode("utf-8", errors="replace"),
            text=[part.get_content() for part in message.walk()
                  if part.get_content_type() == "text/plain"],
        ))
    db = connect(Path(f"data/{run_id}/state.sqlite3"))
    calendar = CalendarAdapter(db, f"run-{run_id}")
    from caldav.lib.error import NotFoundError
    try:
        calendar.calendar.get_properties()
        events = [dict(uid=str(item.icalendar_component["UID"]), text=item.data,
                       start=item.icalendar_component.start.isoformat(),
                       end=item.icalendar_component.end.isoformat())
                  for item in calendar.calendar.events()]
    except NotFoundError:
        events = []
    finally:
        calendar.close()
        db.close()
    print(json.dumps(dict(messages=messages, events=events,
                          contacts=[contact.email for contact in property_.contacts],
                          inbox=property_.inbox,
                          bank_accounts={contact.id: contact.bank_hash for contact in property_.contacts
                                         if contact.role == "vendor"})))
else:
    raise ValueError("Unknown sandbox command")
