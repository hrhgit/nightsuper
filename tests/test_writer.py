import pytest

from nightsuper.writer import validate_body


FACTS = {
    "amounts_cents": [38000],
    "dates": ["2026-11-28T00:00:00-08:00"],
    "times": ["2026-11-28T08:30:00-08:00", "2026-11-28T10:00:00-08:00"],
}


def test_body_check_accepts_supplied_money_and_time():
    assert validate_body("The approved amount is $380.00 and the window is 08:30–10:00.", FACTS) == []


def test_body_check_accepts_common_time_and_date_forms():
    body = ("We can attend Saturday, November 28, 2026, from 8:30 a.m. to 10:00 AM "
            "Pacific time.")
    assert validate_body(body, FACTS) == []


def test_body_check_rejects_invented_time_and_date():
    body = "We can attend Sunday, December 1, 2026, from 8:01 AM to 10:00 AM."
    assert {"date", "time"} <= set(validate_body(body, FACTS))


def test_tenant_body_facts_allow_no_authority_amount():
    tenant_facts = {**FACTS, "recipient_role": "tenant", "purpose": "acknowledgement",
                    "amounts_cents": []}
    assert "money" in validate_body(
        "Please proceed with the work up to a maximum of $1,000.", tenant_facts
    )


def test_body_check_does_not_approve_a_false_contact_count_without_fact_support():
    facts = {**FACTS, "recipient_role": "vendor", "purpose": "dispatch",
             "earlier_contact_count": 0, "earlier_contact_times": []}
    assert validate_body("Two earlier contact attempts have been made.", facts) == []


def test_body_check_rejects_unsupported_money_and_contact_details():
    assert {"money", "email", "url", "phone"} <= set(validate_body(
        "Pay $415.00. Call 555-010-1234 or email help@example.com at https://example.com.", FACTS
    ))


def test_body_check_rejects_unsupported_date_and_length():
    assert {"date", "too_long"} <= set(validate_body("December 1 " + "x" * 600, FACTS))


def window_facts(*windows, cap=None, role="vendor"):
    edges = [f"{day}T{clock}:00-08:00" for day, start, end in windows for clock in (start, end)]
    return {"recipient_role": role, "time_zone": "America/Los_Angeles",
            "amounts_cents": [cap] if cap else [], "dates": edges, "times": edges}


# Bodies the writer produced in the phase 7 traces at 1e0ad01. Every claim in them that a
# deterministic check can see is supported, but the old string checks rejected them.
SUPPORTED_VENDOR_BODIES = [
    ("S1 dispatch", window_facts(("2026-11-28", "08:00", "12:00"), cap=100000),
     "Emergency plumbing service is needed at 12 Maple St, Unit 2A, due to active water. Please "
     "dispatch a technician. Repairs are authorized up to $1,000. The tenant has confirmed "
     "availability on November 28 from 8:00 AM to 12:00 PM."),
    ("S1 follow-up", window_facts(("2026-11-28", "08:00", "12:00"), cap=100000),
     "We’re following up regarding the emergency plumbing issue and active water in Unit 2A. Please "
     "confirm whether access is available during the verified 8:00 a.m.–12:00 p.m. window. Repairs "
     "are authorized up to $1,000."),
    ("S11 dispatch", window_facts(("2026-12-01", "14:00", "16:00"), ("2026-12-03", "17:00", "20:00"),
                                  cap=50000),
     "Plumbing service has been arranged for Unit 2A at 12 Maple St. Access is available during the "
     "verified windows of December 1 from 2:00–4:00 PM and December 3 from 5:00–8:00 PM. Repairs "
     "are authorized up to $500.00."),
    ("S2 dispatch", window_facts(("2027-01-14", "05:00", "08:00"), cap=100000),
     "Emergency maintenance request for 12 Maple St, Unit 1A. The issue is no heat. Please dispatch "
     "service. Authorization is approved up to $1,000. The tenant’s verified availability window is "
     "January 14, 2027, from 5:00 AM to 8:00 AM Pacific."),
    ("S4 dispatch", window_facts(("2026-12-01", "08:30", "11:00"), cap=100000),
     "Please dispatch service during the verified tenant access window on December 1, 2026, from "
     "8:30 AM to 11:00 AM Pacific Time. Repairs are authorized up to $1,000."),
    ("S5n dispatch", window_facts(("2026-12-02", "10:00", "13:00"), cap=50000),
     "Hello, a plumber is being dispatched to address the non-emergency plumbing issue at 12 Maple "
     "St, Unit 2A. Access has been verified for December 2 between 10:00 AM and 1:00 PM. Repairs "
     "are authorized up to $500.00."),
    ("S9 dispatch", window_facts(("2026-12-04", "10:00", "12:00"), cap=100000),
     "The tenant’s verified availability is December 4, 2026, from 10:00 AM to 12:00 PM (Pacific "
     "time). Please proceed with service up to the not-to-exceed amount of $1,000."),
    ("weekday and abbreviations", window_facts(("2026-11-28", "08:00", "12:00"), cap=100000),
     "Access is Sat., Nov. 28th, 8 a.m. to noon PT, i.e. 11:00 AM–3:00 PM Eastern, or 2026-11-28 08:00."),
]



@pytest.mark.parametrize(("name", "facts", "body"), SUPPORTED_VENDOR_BODIES, ids=lambda value: value
                         if isinstance(value, str) and len(value) < 30 else "")
def test_recorded_vendor_bodies_pass_the_parsed_checks(name, facts, body):
    assert validate_body(body, facts) == []


# Tenant acknowledgements from the same traces. Their dates and times are the tenant's own
# availability; the only unsupported content is the vendor spending limit.
TENANT_BODIES_WITH_A_LIMIT = [
    (window_facts(("2026-12-01", "14:00", "16:00"), ("2026-12-03", "17:00", "20:00"), role="tenant"),
     "We’ve received your non-emergency plumbing request for unit 2A at 12 Maple St. Access windows on "
     "file are December 1 from 2:00–4:00 PM and December 3 from 5:00–8:00 PM. Work is authorized up "
     "to $500.00."),
    (window_facts(("2026-12-05", "10:00", "12:00"), role="tenant"),
     "We’ve received your non-emergency electrical maintenance request for 12 Maple St, Unit 1A. "
     "Access is confirmed for December 5 from 10:00 AM to 12:00 PM. Work is authorized up to $500.00."),
    (window_facts(("2026-12-01", "08:30", "11:00"), role="tenant"),
     "We acknowledge the emergency plumbing issue in unit 1A at 12 Maple St involving active water. "
     "A vendor may proceed with necessary work up to $1,000. The verified access window is "
     "8:30 AM–11:00 AM on December 1, 2026."),
    (window_facts(("2026-11-28", "08:00", "12:00"), role="tenant"),
     "We acknowledge your emergency plumbing report for 12 Maple St, Unit 2A, involving active water. "
     "Emergency repair work is authorized up to $1,000."),
    (window_facts(role="tenant"),
     "The repair is approved for 1,000 dollars."),
]


@pytest.mark.parametrize(("facts", "body"), TENANT_BODIES_WITH_A_LIMIT)
def test_tenant_bodies_reject_only_the_spending_limit(facts, body):
    assert validate_body(body, facts) == ["money"]


@pytest.mark.parametrize("body", [
    "Access is from 7:00 to 9:00 AM.",            # The start inherits AM: 07:00 is invented.
    "Access is from 11:30 to 1 PM.",              # 11:30 AM is not a supplied time.
    "Access is at 9:00 AM Eastern.",              # 06:00 Pacific.
    "Access is 2026-11-28T09:00:00-08:00.",
    "We can attend 8:00 to 12:00 tomorrow at 1 pm.",
])
def test_invented_times_are_rejected(body):
    facts = window_facts(("2026-11-28", "08:00", "12:00"), cap=100000)
    assert validate_body(body, facts) == ["time"]


@pytest.mark.parametrize("body", [
    "Access is on Nov. 29th.", "Access is on 11/29.", "Access is on 29 November.",
    "Access is on November 28, 2025.", "Access is on Sunday, December 1.",
])
def test_invented_dates_are_rejected(body):
    facts = window_facts(("2026-11-28", "08:00", "12:00"), cap=100000)
    assert validate_body(body, facts) == ["date"]


def test_amount_ranges_and_plain_numbers():
    facts = window_facts(("2026-11-28", "08:00", "12:00"), cap=38000)
    assert validate_body("The estimate is $380–415.", facts) == ["money"]
    assert validate_body("The estimate is $380. Expect 2-3 days and 1 visit.", facts) == []
