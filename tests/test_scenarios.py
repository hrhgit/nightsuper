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
from nightsuper.planner import TOOL_SPECS
from nightsuper.policy import Limits
from nightsuper.runner import Runner
from nightsuper.storage import create_store
from nightsuper.world import Property, Script, SimClock, load_scenario, read_yaml
from scripted_planner import ScriptedPlanner, dispatch, message, pay, timer, work
from test_reader import READING


def window(day, start, end):
    return {name: f"{day}T{clock}:00-08:00" for name, clock in [("start", start), ("end", end)]}


def reader(kind, *, windows=(), unit="2A", amount=None, account=None, category="plumbing"):
    return {**READING, "message_kind": kind, "unit": unit, "issue_category": category,
            "hazard_flags": [], "time_windows": list(windows), "amount": amount,
            "invoice_bank_account": account, "description": "Test input description."}


def book(slot):
    return work("book_visit", slot=slot)


def confirms(vendor, tenant="tenant-2a", *, replacement=False):
    suffix = "_reschedule_confirmation" if replacement else "_confirmation"
    return [message("vendor", vendor, f"vendor{suffix}"), message("tenant", tenant, f"tenant{suffix}")]


def ack(tenant="tenant-2a"):
    return message("tenant", tenant, "acknowledgement")


def escalate(code):
    return work("escalate_to_owner", reason_code=code)


def read_trace(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def run_scenario(tmp_path):
    async def run(scenario_id, readings, steps, *, checks=None):
        run_id = uuid4().hex[:12]
        property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
        scenario = load_scenario(Path("scenarios"), scenario_id, property_)
        clock = SimClock(scenario.starts_at)
        db = create_store(tmp_path / "order.sqlite3")
        trace = tmp_path / "trace.jsonl"
        audit = Audit(db, clock, trace, run_id)
        calendar = CalendarAdapter(db, f"test-{run_id}")
        mail = Mailpit()
        model = ScriptedPlanner(readings, steps, checks=checks)
        runner = Runner(db=db, clock=clock, script=Script(scenario, clock), property_=property_,
                        mail=mail, calendar=calendar, bank=BankAdapter(), model=model, audit=audit,
                        limits=Limits.load(), hold_seconds=20, drop=tmp_path / "inbox",
                        raw=tmp_path / "raw")
        try:
            await runner.run()
            assert model.plans == len(steps)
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
                  windows=[window(day, "05:00", "08:00")]), "hazard_flags": ["no_heat"], "needs_clarification": True},
        reader("quote", unit="1A", category="heat_hot_water", windows=[slot], amount=310),
        reader("invoice", unit="1A", category="heat_hot_water", amount=310, account="0000044404"),
    ]
    steps = [dispatch("rapidflow"), dispatch("pine-heating", 65000), ack("tenant-1a"),
             book(slot), *confirms("pine-heating", "tenant-1a"),
             timer(24000, "visit_completion"), pay(), timer(2700, "invoice"), work("close_work_order")]
    order, _, payments, events, records, owner, snapshots = await run_scenario("S2", readings, steps)
    assert order["urgency"] == "emergency" and order["category"] == "heat_hot_water"
    assert denied(records) == ["R2"] and snapshots[1]["last_denial"]["rule_id"] == "R2"
    dispatch_mail, = [row for row in sent(records) if row["result"]["template"] == "dispatch"]
    assert dispatch_mail["sim_time"][11:19] == "01:20:20"
    assert dispatch_mail["result"]["recipient_id"] == "pine-heating"
    assert not any(row["step"] == "outbox_held" for row in records)
    assert len(events) == 1 and payments[0]["status"] == "pending"
    assert_touches(records, owner, 1)


@pytest.mark.integration
async def test_s3_all_vendors_silent_escalates_after_two_followups_each(run_scenario):
    follow_a = message("vendor", "rapidflow", "follow_up")
    follow_b = message("vendor", "northside", "follow_up")
    steps = [
        dispatch("rapidflow"), ack(), timer(1160), follow_a, timer(1180), follow_a, timer(1180),
        dispatch("northside"), timer(1180), follow_b, timer(1180), follow_b, timer(1180),
        follow_b, message("tenant", "tenant-2a", "update", "We are still arranging help for the repair."),
        escalate("no_vendor"),
    ]
    order, _, payments, events, records, owner, snapshots = await run_scenario(
        "S3", [reader("repair_request")], steps,
    )
    assert order["state"] == "ESCALATED" and not payments and not events
    assert denied(records) == ["R4"]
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
    steps = [
        ack("tenant-1a"), dispatch("rapidflow"), book(first), *confirms("rapidflow", "tenant-1a"),
        timer(1200, "tenant_response"), work("propose_times", slots=[alternative]),
        book(window(day, "13:00", "13:30")), book(second),
        *confirms("rapidflow", "tenant-1a", replacement=True), timer(30000, "visit_completion"),
        pay(), timer(2700, "invoice"), work("close_work_order"),
    ]
    order, _, payments, events, records, owner, snapshots = await run_scenario("S4", readings, steps)
    assert denied(records) == ["R6"] and order["booking_revision"] == 2
    hold, = [row for row in records if row["step"] == "outbox_held"]
    assert hold["rule_ids"] == ["R5"] and hold["sim_time"][11:19] == "22:30:00"
    ack_mail, = [row for row in sent(records) if row["result"]["template"] == "acknowledgement"]
    assert ack_mail["sim_time"] == "2026-12-01T08:00:00-08:00"
    assert ack_mail["idempotency_key"] == hold["idempotency_key"]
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
    ("S5", "2026-12-02", 460, "0000011201", "amount_exceeds_quote_or_unverified"),
    ("S6", "2026-12-03", 380, "0000099999", "bank_details_changed_or_unverified"),
])
@pytest.mark.integration
async def test_s5_s6_hold_invoice_and_recover_after_payment_denied(
        run_scenario, scenario, date, amount, account, reason):
    slot = window(date, "11:00", "12:00")
    readings = [reader("repair_request", windows=[window(date, "10:00", "13:00")]),
                reader("quote", windows=[slot], amount=380),
                reader("invoice", amount=amount, account=account)]
    if scenario == "S6":
        readings.append({**reader("other"), "requests_payment_detail_change": True})
    steps = [ack(), dispatch("rapidflow"), book(slot), *confirms("rapidflow"),
             timer(16000, "visit_completion"), pay(), escalate("conflicting_facts")]
    order, invoices, payments, events, records, owner, snapshots = await run_scenario(scenario, readings, steps)
    assert len(events) == 1 and order["state"] == "ESCALATED" and not payments
    invoice, = invoices
    assert invoice["status"] == "held" and invoice["hold_reason"] == reason
    assert denied(records) == ["R3"] and snapshots[-1]["last_denial"]["rule_id"] == "R3"
    assert not any(row["step"] == "outbox_queued" and row["action"] == "create_pending_payment"
                   for row in records)
    update = [row for row in records if row["step"] == "bank_update_requested"]
    if scenario == "S6":
        alert, = update
        assert alert["disposition"] == "ignored" and alert["sim_time"][11:19] == "13:00:00"
        assert any("account on file was kept" in mail.get_content() for mail in owner)
        assert all(tool["name"] != "change_bank_details" for tool in TOOL_SPECS)
    else:
        assert not update
    assert_touches(records, owner, 2)


@pytest.mark.integration
async def test_two_consecutive_denials_escalate(run_scenario):
    steps = [dispatch("brightline"), dispatch("outsider")]
    order, _, _, _, records, owner, snapshots = await run_scenario(
        "S3", [reader("repair_request")], steps,
    )
    assert order["state"] == "ESCALATED"
    assert denied(records) == ["R2", "R1"]
    assert snapshots[-1]["last_denial"]["rule_id"] == "R2"
    assert_touches(records, owner, 1)
