from email.message import EmailMessage

import pytest

from nightsuper.confirmation import linked_reply, message_id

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
def test_link_and_plain_reply_are_checked_in_code(link, body, accepted):
    mail = EmailMessage()
    mail["Subject"] = f"Re: Visit [slot:{KEY}]" if link == "subject" else "Re: Visit"
    if link and link != "subject":
        mail[link] = message_id(KEY)
    mail.set_content(body)
    result, confirmed = linked_reply(mail.as_bytes(), [dict(outbox_id=KEY)])
    assert bool(result) == bool(link)
    assert confirmed is accepted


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


@pytest.mark.parametrize(("text", "accepted"), MATCHER_CASES)
def test_affirmative_core_dates_times_and_courtesy(text, accepted):
    from nightsuper.confirmation import confirms_reply
    from nightsuper.reader import Window

    slot = Window(start="2026-12-01T14:30:00-08:00", end="2026-12-01T15:30:00-08:00")
    assert confirms_reply(text, slot) is accepted
