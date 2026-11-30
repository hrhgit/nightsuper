from nightsuper.writer import validate_body


FACTS = {
    "amounts_cents": [38000],
    "dates": ["2026-11-28T00:00:00-08:00"],
    "times": ["2026-11-28T08:30:00-08:00", "2026-11-28T10:00:00-08:00"],
}


def test_body_check_accepts_supplied_money_and_time():
    assert validate_body("The approved amount is $380.00 and the window is 08:30–10:00.", FACTS) == []


def test_body_check_rejects_unsupported_money_and_contact_details():
    assert {"money", "email", "url", "phone"} <= set(validate_body(
        "Pay $415.00. Call 555-010-1234 or email help@example.com at https://example.com.", FACTS
    ))


def test_body_check_rejects_unsupported_date_and_length():
    assert {"date", "too_long"} <= set(validate_body("December 1 " + "x" * 600, FACTS))
