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
