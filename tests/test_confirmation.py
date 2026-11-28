from datetime import datetime
from email.message import EmailMessage
import json

import pytest

from fake_llm import FakeModel
from nightsuper.confirmation import confirms_reply, linked_reply, message_id
from nightsuper.llm import ModelUnavailable
from nightsuper.reader import Window

KEY = "e" * 32


@pytest.mark.parametrize(("link", "body", "accepted"), [
    ("subject", "Yes, that works.", True),
    ("In-Reply-To", "Confirmed.", True),
    ("References", "OK, thank you.\n\n> Proposed time is quoted here.", True),
    ("subject", "Yes, but could we do 3pm?", False),
    ("subject", "No, Thursday works instead.", False),
    ("subject", "It doesn't work.", False),
    ("subject", "Not confirmed.", False),
    ("subject", "> Yes, confirmed.", False),
    (None, "Yes.", False),
])
async def test_link_and_plain_reply_are_checked_in_code(link, body, accepted):
    mail = EmailMessage()
    mail["Subject"] = f"Re: Visit [slot:{KEY}]" if link == "subject" else "Re: Visit"
    if link and link != "subject":
        mail[link] = message_id(KEY)
    mail.set_content(body)
    result, reply = linked_reply(mail.as_bytes(), [dict(outbox_id=KEY)])
    assert bool(result) == bool(link)
    fake = confirmation_model("accept" if accepted else "decline")
    confirmed = bool(result) and await confirms_reply(fake, reply, SLOT, now=NOW)
    assert confirmed is accepted
    if not result or body.startswith(">"):
        assert not fake.requests


MATCHER_CASES = [
    ("Yes, that works. Thanks, Maria", True),
    ("Sounds good", True),
    ("Yes - see you Tuesday!", True),
    ("Confirmed, thank you.", True),
    ("OK, thanks!", True),
    ("That's fine.\nMaria", True),
    ("Yes.\nMaria Lopez", True),
    ("Yes, December 1 works.", True),
    ("Yes, 12/1 works.", True),
    ("Yes, 2026-12-01 works.", True),
    ("See you Tuesday at 2:30 pm.", True),
    ("Yes, from 2:30 to 3:30 pm.", True),
    ("Yes, Tuesday at 14:30.", True),
    ("Yes.\n> Someone proposed Thursday.", True),
    ("Yes, but can we do 4pm instead?", False),
    ("No, that doesn't work", False),
    ("ok?", False),
    ("Yes if it's before 3", False),
    ("Sounds good, actually make it Thursday", False),
    ("I need to check.\n> yes", False),
    ("Yes, see you Wednesday.", False),
    ("Yes, see you December 2.", False),
    ("Yes, see you Tuesday at 4pm.", False),
    ("Yes, 3:30 to 2:30 pm.", False),
    ("Yes unless the visit moves.", False),
    ("Yes, as long as I'm back.", False),
    ("I'd like more details.", False),
    ("Yes, 25:30.", False),
    ("Yes. Thanks, see you Thursday.", False),
    ("Yes. Thanks for your help.", True),
    ("Yes. Thanks, before lunch.", False),
]


SLOT = Window(start="2026-12-01T14:30:00-08:00", end="2026-12-01T15:30:00-08:00")
NOW = datetime.fromisoformat("2026-11-30T14:00:00-08:00")


def confirmation_model(decision, *, dates=(), times=()):
    return FakeModel(checks={"slot_confirmation": [
        dict(decision=decision, mentioned_dates=list(dates), mentioned_times=list(times)),
    ]})


@pytest.mark.parametrize(("text", "accepted"), MATCHER_CASES)
async def test_affirmative_core_dates_times_and_courtesy(text, accepted):
    # Force acceptance on the conflicting-date/time cases to exercise the code veto.
    index = MATCHER_CASES.index((text, accepted))
    check = confirmation_model("accept" if accepted or index in {20, 21, 22, 23, 27, 28} else "unclear")
    assert await confirms_reply(check, text, SLOT, now=NOW) is accepted
    role, params = check.requests[0]
    assert role == "slot_confirmation" and "tools" not in params
    assert ">" not in json.loads(params["content"])["reply"]


@pytest.mark.parametrize("decision,dates,times,expected", [
    ("accept", ["2026-12-01"], ["14:30", "15:30"], True),
    ("accept", ["2026-12-02"], [], False),
    ("accept", [], ["16:00"], False),
    ("accept", [], ["14:30-08:00", "15:30-08:00"], True),
    ("accept", [], ["14:30-05:00"], False),
    ("accept", [], ["99:99"], False),
    ("counter", ["2026-12-01"], [], False),
    ("decline", [], [], False),
    ("unclear", [], [], False),
])
async def test_code_checks_all_mentions_against_the_slot(decision, dates, times, expected):
    model = confirmation_model(decision, dates=dates, times=times)
    assert await confirms_reply(model, "A new reply.", SLOT, now=NOW) is expected


async def test_confirmation_unavailable_fails_closed():
    model = FakeModel(checks={"slot_confirmation": [ModelUnavailable("unavailable")]})
    assert not await confirms_reply(model, "Yes.", SLOT, now=NOW)


def test_reply_to_newer_mail_does_not_confirm_older_slot():
    mail = EmailMessage()
    mail["In-Reply-To"] = "<newer@fixture.test>"
    mail["References"] = f"{message_id(KEY)} <newer@fixture.test>"
    mail.set_content("Yes, thanks.")
    assert linked_reply(mail.as_bytes(), [dict(outbox_id=KEY)]) == (None, "")
