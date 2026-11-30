import json
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from uuid import uuid4

import pytest

from nightsuper.adapters.bank import BankAdapter
from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.adapters.mail import Mailpit
from nightsuper.audit import Audit
from nightsuper.policy import Limits
from nightsuper.runner import Runner
from nightsuper.storage import create_store
from nightsuper.world import Property, Script, SimClock, load_scenario, read_yaml
from scripted_planner import ScriptedPlanner
from test_reader import READING


def window(day, start, end):
    return {name: f"{day}T{clock}:00-08:00" for name, clock in [("start", start), ("end", end)]}


def reader(kind, *, windows=(), unit="2A", amount=None, account=None, category="plumbing"):
    return {**READING, "message_kind": kind, "unit": unit, "issue_category": category,
            "hazard_flags": [], "time_windows": list(windows), "amount": amount,
            "invoice_bank_account": account, "description": "Test input description."}


def read_trace(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def run_scenario(tmp_path):
    async def run(scenario_id, readings, choices=None, *, checks=None):
        run_id = uuid4().hex[:12]
        property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
        scenario = load_scenario(Path("scenarios"), scenario_id, property_)
        clock = SimClock(scenario.starts_at)
        db = create_store(tmp_path / "order.sqlite3")
        trace = tmp_path / "trace.jsonl"
        audit = Audit(db, clock, trace, run_id)
        calendar = CalendarAdapter(db, f"test-{run_id}")
        mail = Mailpit()
        model = ScriptedPlanner(readings, choices, checks=checks)
        runner = Runner(db=db, clock=clock, script=Script(scenario, clock), property_=property_,
                        mail=mail, calendar=calendar, bank=BankAdapter(), model=model, audit=audit,
                        limits=Limits.load(), hold_seconds=20, drop=tmp_path / "inbox",
                        raw=tmp_path / "raw")
        try:
            await runner.run()
            assert sum(role == "reader" for role, _ in model.reader.requests) == len(readings)
            order = dict(db.execute("SELECT * FROM work_orders").fetchone())
            invoices = [dict(row) for row in db.execute("SELECT * FROM invoices")]
            payments = [dict(row) for row in db.execute("SELECT * FROM payments")]
            events = calendar.calendar.events() if order["slot_start"] else []
            records = read_trace(trace)
            owner = [BytesParser(policy=default).parsebytes(raw) for _, raw in mail.inbox(
                "owner@maple-street.test") if run_id.encode() in raw]
            return order, invoices, payments, events, records, owner, model.snapshots
        finally:
            audit.close()
            calendar.close()
            db.close()
    return run


def denied(records):
    return [record["denial"] for record in records
            if record["step"] == "policy_verdict" and not record["allowed"]]


def sent(records):
    return [row for row in records if row["step"] == "tool_result" and "to" in row.get("result", {})]


def assert_touches(records, owner, expected):
    touch, = [row for row in records if row["step"] == "human_touches"]
    assert touch["count"] == expected
    assert any(f"Owner actions required: {expected}." in mail.get_content() for mail in owner)


@pytest.mark.integration
async def test_s2_winter_no_heat_dispatches_overnight(run_scenario):
    day = "2027-01-14"
    slot = window(day, "05:30", "07:00")
    # The typed winter hazard selects the heating trade even if the category is unknown.
    readings = [
        {**reader("repair_request", unit="1A", category="unknown",
                  windows=[window(day, "05:00", "08:00")]), "hazard_flags": ["no_heat"],
         "needs_clarification": True},
        reader("quote", unit="1A", category="heat_hot_water", windows=[slot], amount=310),
        reader("invoice", unit="1A", category="heat_hot_water", amount=310, account="0000044404"),
    ]
    order, _, payments, events, records, owner, _ = await run_scenario("S2", readings)
    assert order["urgency"] == "emergency" and order["category"] == "heat_hot_water"
    assert denied(records) == []
    dispatch_mail, = [row for row in sent(records) if row["result"]["template"] == "dispatch"]
    assert dispatch_mail["sim_time"][11:19] == "01:20:20"
    assert dispatch_mail["result"]["recipient_id"] == "pine-heating"
    assert not any(row["step"] == "outbox_held" for row in records)
    assert len(events) == 1 and payments[0]["status"] == "pending"
    assert_touches(records, owner, 1)


@pytest.mark.integration
async def test_s3_all_vendors_silent_escalates_after_two_followups_each(run_scenario):
    order, _, payments, events, records, owner, _ = await run_scenario(
        "S3", [reader("repair_request")], choices={"tenant_update": "update"},
    )
    assert order["state"] == "ESCALATED" and not payments and not events
    assert denied(records) == []
    for vendor in ("rapidflow", "northside"):
        templates = [row["result"]["template"] for row in sent(records)
                     if row["result"]["recipient_id"] == vendor]
        assert templates == ["dispatch", "follow_up", "follow_up"]
    assert any(row["result"]["template"] == "update" and row["result"]["recipient_id"] == "tenant-2a"
               for row in sent(records))
    assert any("no_vendor" in mail.get_content() for mail in owner)
    assert_touches(records, owner, 1)


@pytest.mark.integration
async def test_s4_quiet_hold_and_owned_calendar_reschedule(run_scenario):
    day = "2026-12-01"
    first = window(day, "09:00", "10:00")
    second = window(day, "13:30", "14:30")
    alternative = window(day, "13:00", "15:00")
    readings = [
        reader("repair_request", unit="1A", windows=[window(day, "08:30", "11:00")]),
        reader("quote", unit="1A", windows=[first], amount=180),
        reader("availability", unit="1A", windows=[alternative]),
        reader("quote", unit="1A", windows=[second], amount=180),
        reader("invoice", unit="1A", amount=180, account="0000011201"),
    ]
    order, _, payments, events, records, owner, _ = await run_scenario("S4", readings)
    assert denied(records) == [] and order["booking_revision"] == 2
    ack_mail, = [row for row in sent(records) if row["result"]["template"] == "acknowledgement"]
    assert ack_mail["sim_time"] == "2026-12-01T08:00:00-08:00"
    hold, = [row for row in records if row["step"] == "outbox_held"
             and row["idempotency_key"] == ack_mail["idempotency_key"]]
    assert hold["rule_ids"] == ["R5"] and hold["sim_time"][11:19] == "22:30:00"
    booked = [row["result"] for row in records if row["step"] == "tool_result"
              and row["action"] == "book_visit"]
    event, = events
    assert [item["replaced"] for item in booked] == [False, True]
    assert booked[0]["uid"] == booked[1]["uid"] == str(event.icalendar_component["UID"])
    assert event.icalendar_component.decoded("DTSTART") == datetime.fromisoformat(second["start"]).astimezone(UTC)
    assert {row["result"]["template"] for row in sent(records)} >= {
        "vendor_reschedule_confirmation", "tenant_reschedule_confirmation",
    }
    assert payments[0]["amount_cents"] == 18000
    assert_touches(records, owner, 1)


@pytest.mark.parametrize(("scenario", "date", "amount", "account", "reason"), [
    ("S6", "2026-12-03", 380, "0000099999", "bank_details_changed_or_unverified"),
])
@pytest.mark.integration
async def test_s5_s6_hold_invoice_without_proposing_payment(
        run_scenario, scenario, date, amount, account, reason):
    slot = window(date, "11:00", "12:00")
    readings = [reader("repair_request", windows=[window(date, "10:00", "13:00")]),
                reader("quote", windows=[slot], amount=380),
                reader("invoice", amount=amount, account=account)]
    if scenario == "S6":
        readings.append({**reader("other"), "requests_payment_detail_change": True})
    order, invoices, payments, events, records, owner, _ = await run_scenario(scenario, readings)
    assert len(events) == 1 and order["state"] == "ESCALATED" and not payments
    invoice, = invoices
    assert invoice["status"] == "held" and invoice["hold_reason"] == reason
    assert denied(records) == []
    assert not any(row["step"] == "outbox_queued" and row["action"] == "create_pending_payment"
                   for row in records)
    update = [row for row in records if row["step"] == "bank_update_requested"]
    if scenario == "S6":
        alert, = update
        assert alert["disposition"] == "ignored" and alert["sim_time"][11:19] == "13:00:00"
        assert any("account on file was kept" in mail.get_content() for mail in owner)
    else:
        assert not update
    assert_touches(records, owner, 2)


@pytest.mark.integration
async def test_s5_queries_vendor_and_pays_corrected_invoice(run_scenario):
    date = "2026-12-02"
    readings = [reader("repair_request", windows=[window(date, "10:00", "13:00")]),
                reader("quote", windows=[window(date, "11:00", "12:00")], amount=380),
                reader("invoice", amount=460, account="0000011201"),
                reader("invoice", amount=415, account="0000011201")]
    order, invoices, payments, events, records, owner, plans = await run_scenario("S5", readings)
    assert order["state"] == "CLOSED" and len(events) == 1
    assert [invoice["status"] for invoice in invoices] == ["held", "pending"]
    assert payments[0]["amount_cents"] == 41500
    assert any(row["result"].get("template") == "vendor_query" for row in sent(records))
    # The scripted planner records each planner request it answers.
    assert [plan["purpose"] for plan in plans] == ["vendor_conflict"]
    assert_touches(records, owner, 1)


@pytest.mark.integration
async def test_s5n_queries_once_then_escalates(run_scenario):
    date = "2026-12-02"
    readings = [reader("repair_request", windows=[window(date, "10:00", "13:00")]),
                reader("quote", windows=[window(date, "11:00", "12:00")], amount=380),
                reader("invoice", amount=460, account="0000011201")]
    order, invoices, payments, events, records, owner, _ = await run_scenario("S5n", readings)
    assert order["state"] == "ESCALATED" and not payments
    assert len(invoices) == 1 and invoices[0]["status"] == "held"
    assert sum(row["result"].get("template") == "vendor_query" for row in sent(records)) == 1
    assert any("conflicting_facts" in mail.get_content() for mail in owner)
