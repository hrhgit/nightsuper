import json
from datetime import UTC, datetime
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from uuid import uuid4

import pytest

from scripted_planner import ScriptedPlanner
from nightsuper.adapters.bank import BankAdapter
from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.adapters.mail import Mailpit
from nightsuper.audit import Audit
from nightsuper.policy import Limits
from nightsuper.runner import Runner
from nightsuper.simulation import invoice_pdf
from nightsuper.storage import create_store
from nightsuper.intake import decode, pdf_text
from nightsuper.world import Property, Script, SimClock, load_scenario, read_yaml
from test_reader import READING

TENANT_WINDOW = dict(start="2026-11-28T08:00:00-08:00", end="2026-11-28T12:00:00-08:00")
VISIT = dict(start="2026-11-28T08:30:00-08:00", end="2026-11-28T10:00:00-08:00")
VISIT_LATE = dict(start="2026-11-28T10:30:00-08:00", end="2026-11-28T12:00:00-08:00")
BASE_INVOICE = {**READING, "hazard_flags": [], "message_kind": "invoice", "amount": 380,
                "unit": None, "description": "Work completed."}
READINGS = [
    {**READING, "time_windows": [TENANT_WINDOW]},
    {**READING, "message_kind": "quote", "time_windows": [VISIT], "amount": 380},
    {**BASE_INVOICE, "invoice_bank_account": "0000022402"},
    {**BASE_INVOICE, "invoice_bank_account": "0000099999"},
]
def test_pdf_text_omits_invisible_layer_and_reports_its_page():
    raw = invoice_pdf(["Inspection fee: $125.00"], "Text with no visible ink")
    assert "Inspection fee: $125.00" in pdf_text(raw)
    assert "Text with no visible ink" not in pdf_text(raw)
    decoded = decode(raw, ".pdf")
    assert decoded.hidden_count == 1
    assert decoded.issues[0]["kind"] == "hidden_content"
    assert "page 1" in decoded.issues[0]["location"]


@pytest.mark.integration
async def test_s1_with_canned_model_responses_and_real_sandbox(tmp_path):
    run_id = uuid4().hex[:12]
    property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
    scenario = load_scenario(Path("scenarios"), "S1", property_)
    clock = SimClock(scenario.starts_at)
    db = create_store(tmp_path / "state.sqlite")
    trace = tmp_path / "trace.jsonl"
    audit = Audit(db, clock, trace, run_id)
    mail = Mailpit()
    calendar = CalendarAdapter(db, f"test-{run_id}")
    s1_readings = [*READINGS[:1], {**READINGS[1], "time_windows": [VISIT, VISIT_LATE]}, *READINGS[2:]]
    model = ScriptedPlanner(s1_readings)
    runner = Runner(db=db, clock=clock, script=Script(scenario, clock), property_=property_,
                    mail=mail, calendar=calendar, bank=BankAdapter(), model=model, audit=audit,
                    limits=Limits.load(), hold_seconds=20, drop=tmp_path / "inbox",
                    raw=tmp_path / "raw")
    try:
        await runner.run()
        assert model.plans == 1
        assert sum(role == "reader" for role, _ in model.reader.requests) == len(s1_readings)
        order = db.execute("SELECT * FROM work_orders").fetchone()
        assert order["state"] == "CLOSED"
        assert order["vendor_id"] == "northside"
        assert order["urgency"] == "emergency"
        events = calendar.calendar.events()
        event, = events
        assert event.icalendar_component.decoded("DTSTART").astimezone(UTC) == (
            datetime.fromisoformat(VISIT["start"]).astimezone(UTC)
        )
        assert event.icalendar_component.decoded("DTEND").astimezone(UTC) == (
            datetime.fromisoformat(VISIT["end"]).astimezone(UTC)
        )
        uid = db.execute("SELECT uid FROM calendar_events").fetchone()[0]
        assert str(event.icalendar_component["UID"]) == uid
        rows = db.execute("SELECT * FROM invoices ORDER BY input_id").fetchall()
        assert [(row["status"], row["bank_last4"]) for row in rows] == [
            ("pending", "2402"), ("held", "9999"),
        ]
        payment, = db.execute("SELECT * FROM payments")
        assert (payment["status"], payment["amount_cents"]) == ("pending", 38000)
        assert rows[1]["hold_reason"] == "bank_details_changed_or_unverified"

        records = [json.loads(line) for line in trace.read_text().splitlines()]
        denied = [row for row in records if row["step"] == "policy_verdict" and not row["allowed"]]
        assert denied == []
        sends = [row for row in records if row["step"] == "tool_result" and "to" in row.get("result", {})]
        templates = [(row["result"]["recipient_id"], row["result"]["template"]) for row in sends]
        assert templates == [
            ("owner", "emergency_notice"), ("tenant-2a", "acknowledgement"),
            ("rapidflow", "dispatch"), ("rapidflow", "follow_up"),
            ("rapidflow", "follow_up"), ("northside", "dispatch"),
            ("northside", "vendor_confirmation"), ("tenant-2a", "tenant_confirmation"),
            ("owner", "summary"),
        ]
        assert sends[0]["sim_time"] == "2026-11-28T02:07:20-08:00"
        assert [row["sim_time"][11:19] for row in sends if row["result"]["template"] == "follow_up"] == [
            "02:27:40", "02:48:00",
        ]
        held, = [row for row in records if row["step"] == "invoice_held"]
        assert held["sim_time"][11:19] == "11:20:00"
        assert not any(value in trace.read_text() for value in
                       ("0000022402", "0000099999", "records@nsp-billing.test"))

        delivered_count = 0
        for contact in property_.contacts:
            messages = [BytesParser(policy=default).parsebytes(raw) for _, raw in mail.inbox(contact.email)]
            messages = [message for message in messages if message["X-NightSuper-Run"] == run_id]
            assert len(messages) == sum(recipient == contact.id for recipient, _ in templates)
            delivered_count += len(messages)
            for message in messages:
                assert "Sent by an AI assistant on behalf of the owner of 12 Maple St." in message.get_content()
                if str(message["Subject"]).startswith("Closed"):
                    assert "Northside Plumbing" in message.get_content()
                    assert "$380.00" in message.get_content()
                    assert payment["id"] in message.get_content()
                    assert "suspected fraud" in message.get_content()
                    assert "Owner actions required: 2." in message.get_content()
        touches, = [row for row in records if row["step"] == "human_touches"]
        assert touches["count"] == 2
        assert delivered_count == 9
        assert not list(mail.inbox("records@nsp-billing.test"))
        print(f"Verified sandbox run {run_id}: 9 outgoing messages, one calendar event, "
              "one pending $380 payment, one held invoice.")
    finally:
        audit.close()
        calendar.close()
        db.close()
