import json

import pytest

from nightsuper.outbox import Outbound
from nightsuper.planner import Proposal
from nightsuper.policy import evaluate
from nightsuper.workflow import tenant_availability
from scripted_planner import dispatch, message, pay, timer, work
from test_confirmation import KEY

from test_scenarios import ack, book, confirms, denied, escalate, reader, run_scenario, sent, window
from test_stop import close, setup_run
from fake_llm import FakeModel


def slot_verdict(decision):
    return {"slot_confirmation": [dict(decision=decision, mentioned_dates=[], mentioned_times=[])]}


TUE = window("2026-12-01", "14:30", "15:30")
THU = window("2026-12-03", "17:30", "18:30")
SAT = window("2026-12-05", "10:00", "12:00")
VISIT_OFFER = reader("quote", windows=[TUE, THU], amount=160)
BILL = reader("invoice", amount=160, account="0000011201")
NATURAL = [
    window("2026-12-01", "14:00", "16:00"),
    window("2026-12-03", "17:00", "20:00"),
]
VAGUE = [
    window("2026-12-01", "12:00", "17:00"),
    window("2026-12-03", "17:00", "20:00"),
]
ASK, ASK_ARGS = message("tenant", "tenant-2a", "confirm_slot")
ASK_ARGS = {**ASK_ARGS, "slot": TUE}


@pytest.mark.integration
@pytest.mark.parametrize("scenario", ["S11", "S11b"])
async def test_natural_and_confirmed_times_reach_booking(run_scenario, scenario):
    vague = scenario == "S11b"
    readings = [reader("repair_request", windows=VAGUE if vague else NATURAL), VISIT_OFFER, BILL]
    steps = [ack(), dispatch("rapidflow"), book(TUE)]
    if vague:
        steps += [(ASK, ASK_ARGS), timer(600, "tenant_response"), book(TUE)]
    steps += [
        *confirms("rapidflow"), timer(300000, "visit_completion"), pay(),
        timer(2750, "invoice"), work("close_work_order"),
    ]
    order, _, payments, events, records, _, snapshots = await run_scenario(
        scenario, readings, steps, checks=slot_verdict("accept") if vague else None,
    )
    assert order["state"] == "CLOSED" and len(events) == len(payments) == 1
    assert denied(records) == (["R6"] if vague else [])
    assert sum(row["result"]["template"] == "confirm_slot" for row in sent(records)) == vague
    assert sum(row["step"] == "tenant_slot_reply" and row["accepted"] for row in records) == vague
    assert any(row["step"] == "human_touches" and row["count"] == 1 for row in records)
    assert not any(row["step"] == "owner_action_required" and row["action"] == "escalation"
                   for row in records)
    if vague:
        assert snapshots[3]["unconfirmed_tenant_windows"]
        assert snapshots[5]["confirmed_tenant_slot"] == TUE


@pytest.mark.integration
@pytest.mark.parametrize("scenario", ["S11d", "S11s"])
async def test_declined_and_silent_confirmation_do_not_book(run_scenario, scenario):
    readings = [reader("repair_request", windows=VAGUE), VISIT_OFFER]
    if scenario == "S11d":
        readings.append(reader("availability", windows=[SAT]))
    steps = [
        ack(), dispatch("rapidflow"), (ASK, ASK_ARGS), timer(600, "tenant_response"),
        message("tenant", "tenant-2a", "update", "We’re still arranging a time."),
        escalate("missing_information"),
    ]
    order, _, payments, events, records, _, _ = await run_scenario(
        scenario, readings, steps, checks=slot_verdict("counter") if scenario == "S11d" else None,
    )
    assert order["state"] == "ESCALATED" and not events and not payments
    assert not any(row["step"] == "tenant_slot_reply" and row["accepted"] for row in records)
    if scenario == "S11d":
        assert any(row["step"] == "tenant_slot_reply" and not row["accepted"] for row in records)
        assert any(row.get("output", {}).get("message_kind") == "availability" for row in records)


@pytest.mark.integration
@pytest.mark.parametrize(("sender", "link", "body", "accepted"), [
    ("tenant-2a", False, "Yes.", False),
    ("tenant-1a", True, "Yes.", False),
    ("tenant-2a", True, "No, could we move it?", False),
    ("tenant-2a", True, "Yes, that works.", True),
])
async def test_r6_requires_linked_affirmative_from_the_units_tenant(
        tmp_path, sender, link, body, accepted):
    # Any reply seen by the reader is intentionally mislabeled and supplies invented hours.
    model = FakeModel(reader("repair_request", windows=VAGUE),
                      reader("availability", windows=[TUE]),
                      checks=slot_verdict("accept" if accepted else "decline"))
    runner = setup_run(tmp_path, model)
    from datetime import datetime
    runner.clock.now = datetime.fromisoformat("2026-11-30T10:00:00-08:00")
    try:
        await runner._intake(b"From: tenant-2a@maple-street.test\nSink. Tomorrow afternoon works.",
                             ".txt", "drop")
        order = runner.db.execute("SELECT * FROM work_orders").fetchone()
        order_id = order["id"]
        basis, _, _ = tenant_availability(runner.db, order)
        with runner.db:
            runner.db.execute("""
                UPDATE work_orders SET state='DISPATCHED',vendor_id='rapidflow',cap_cents=50000,
                quote_cents=16000 WHERE id=?
            """, (order_id,))
            offer = json.dumps(dict(message_kind="quote", time_windows=[TUE]))
            runner.db.execute("""
                INSERT INTO inputs(sha256,raw_path,source,received_at,sender_id,work_order,fields)
                VALUES ('offer','unused','mail','now','rapidflow',?,?)
            """, (order_id, offer))
            runner.db.execute("INSERT INTO outbox VALUES (?,?,'message',?,?,'sent')",
                              (KEY, order_id, json.dumps(ASK_ARGS), runner.clock.now.isoformat()))
            runner.db.execute("INSERT INTO slot_requests(outbox_id,basis_input_id) VALUES (?,?)",
                              (KEY, basis))
        order = runner.orders.get(order_id)
        args = dict(work_order=order_id, slot=TUE, reason="Test.")
        book_prop = Proposal("book_visit", args)
        check = lambda proposal: evaluate(runner.db, order, proposal, runner.limits,
                                          now=runner.clock.now, calendar=runner.calendar)
        assert check(book_prop).deny == "R6"
        subject = f"Visit {order_id}" + (f" [slot:{KEY}]" if link else "")
        raw = f"From: {sender}@maple-street.test\nSubject: {subject}\n\n{body}\n".encode()
        await runner._intake(raw, ".eml", "email")
        assert sum(role == "slot_confirmation" for role, _ in model.requests) == (link and sender == "tenant-2a")
        assert bool(runner.db.execute("SELECT accepted FROM slot_requests").fetchone()[0]) == accepted
        assert check(book_prop).deny == (None if accepted else "R6")
        if accepted:
            smaller = window("2026-12-01", "14:45", "15:00")
            assert check(Proposal("book_visit", {**args, "slot": smaller})).deny == "R6"
    finally:
        close(runner)
