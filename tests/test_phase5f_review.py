import json
from datetime import timedelta
from email.message import EmailMessage

from fake_llm import FakeModel
from nightsuper.budget import BudgetReached
from nightsuper.outbox import Outbox
from nightsuper.orders import State
from nightsuper.redaction import Redaction
from test_scenarios import reader, window
from test_stop import close, setup_run


def message(sender, subject, body):
    mail = EmailMessage()
    mail["From"] = sender
    mail["To"] = "inbox@building.test"
    mail["Subject"] = subject
    mail.set_content(body)
    return mail.as_bytes()


def test_audit_redacts_strings_without_corrupting_numbers(tmp_path):
    runner = setup_run(tmp_path, FakeModel())
    try:
        scope = Redaction()
        scope.collect("Entry code: 65432")
        runner.audit.active_redaction = scope
        runner.audit("test", result={"amount_cents": 65432, "text": "Code: 65432"})
        assert all(row[0] for row in runner.db.execute("SELECT json_valid(data) FROM events"))
        result = json.loads(runner.db.execute("SELECT data FROM events ORDER BY id DESC").fetchone()[0])["result"]
        assert result == {"amount_cents": 65432, "text": "Code: [redacted]"}
    finally:
        close(runner)


async def test_first_safety_budget_denial_reaches_budget_stop(tmp_path, monkeypatch):
    model = FakeModel(checks={"safety_screen": [BudgetReached("Fixture budget denied", None)]})
    runner = setup_run(tmp_path, model)
    sender = runner.property.contact("tenant-2a")
    raw = message(sender.email, "Repair request", "My tap is loose.")

    async def poll():
        await runner._intake(raw, ".eml", "email")

    monkeypatch.setattr(runner, "_poll_world", poll)
    monkeypatch.setattr(runner.mail, "send", lambda *_: None)
    from nightsuper.runner import RunIncomplete
    import pytest
    try:
        with pytest.raises(RunIncomplete, match="spending limit"):
            await runner.run()
        assert runner.budget_stop
        assert runner.db.execute("SELECT 1 FROM events WHERE kind='budget_reached'").fetchone()
        assert runner.db.execute("SELECT status FROM outbox").fetchone()[0] == "sent"
    finally:
        close(runner)


async def test_hazard_on_escalated_order_still_notifies_tenant(tmp_path, monkeypatch):
    report = {**reader("repair_request", category="gas"), "hazard_flags": ["gas_smell"]}
    model = FakeModel(report, checks={"safety_screen": [
        dict(kind="gas_leak", evidence="I smell gas", life_safety_now=True),
    ]})
    runner = setup_run(tmp_path, model)
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda msg, to: sent.append((msg, to)))
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='ESCALATED' WHERE id=?", (order,))
        tenant = runner.property.contact("tenant-2a")
        await runner._intake(message(tenant.email, order, "I smell gas in the hallway."), ".eml", "email")
        while due := runner.outbox.next_due():
            runner.clock.now = due
            await runner._release_due()
        assert any(to == tenant.email and runner.safety_texts["gas"] in msg.get_content()
                   for msg, to in sent)
        assert runner.orders.get(order)["state"] == State.ESCALATED
    finally:
        close(runner)


async def test_complete_quote_voids_held_follow_up(tmp_path, monkeypatch):
    model = FakeModel(reader("quote", amount=215, windows=[window("2026-12-02", "09:00", "10:00")]))
    runner = setup_run(tmp_path, model)
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='DISPATCHED', vendor_id='rapidflow' WHERE id=?", (order,))
        follow = runner.outbox.queue(runner.clock.now, order, "message",
                                    dict(template="follow_up", recipient_id="rapidflow"))
        vendor = runner.property.contact("rapidflow")
        await runner._intake(message(vendor.email, order, "The estimate is $215, Wednesday 9–10."), ".eml", "email")
        assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (follow,)).fetchone()[0] == "voided"
        assert runner.orders.get(order)["quote_cents"] == 21500
        assert order in runner.dirty
    finally:
        close(runner)


async def test_quoted_bill_does_not_override_vendor_classification(tmp_path):
    runner = setup_run(tmp_path, FakeModel(reader("vendor_reply")))
    try:
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='DISPATCHED', vendor_id='rapidflow' WHERE id=?", (order,))
        vendor = runner.property.contact("rapidflow")
        await runner._intake(message(vendor.email, order, "Can we visit Friday?\n\nPrevious bill:\nTotal due: $215.00"),
                             ".eml", "email")
        assert not runner.db.execute("SELECT 1 FROM invoices").fetchone()
    finally:
        close(runner)


async def test_outbox_records_each_send_at_its_start(tmp_path):
    runner = setup_run(tmp_path, FakeModel())
    try:
        outbox = Outbox(runner.db, 0, runner.audit)
        start = runner.clock.now
        first = outbox.queue(start, None, "system_mail", {})
        second = outbox.queue(start, None, "system_mail", {})

        async def execute(item):
            runner.clock.now += timedelta(seconds=7)
            return {}

        assert [item.id async for item, _ in outbox.release(lambda: runner.clock.now, execute)] == [first, second]
        after = start + timedelta(seconds=7)
        assert [row[0] for row in runner.db.execute("SELECT release_at FROM outbox ORDER BY rowid")] == [
            start.isoformat(), after.isoformat(),
        ]
    finally:
        close(runner)


async def test_matching_report_during_dispatch_hold_gets_a_decision(tmp_path):
    runner = setup_run(tmp_path, FakeModel(reader("repair_request", unit="1B")))
    try:
        anchor = runner._open("2A", "plumbing", "non_emergency")
        dispatch = runner.outbox.queue(runner.clock.now, anchor, "dispatch_vendor",
                                       dict(vendor_id="rapidflow", not_to_exceed_cents=21500))
        tenant = runner.property.contact("tenant-1b")
        await runner._intake(message(tenant.email, "Laundry leak", "The ceiling is damp near the laundry."),
                             ".eml", "email")
        assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (dispatch,)).fetchone()[0] == "voided"
        runner._escalate(anchor, "needs_review")
        assert runner.db.execute("SELECT decision FROM duplicate_reviews").fetchone()[0] == "owner_review"
        assert runner.db.execute("SELECT 1 FROM events WHERE kind='owner_action_required' "
                                 "AND json_extract(data, '$.action')='duplicate_review'").fetchone()
    finally:
        close(runner)


async def test_header_filename_credential_is_scrubbed_before_filing(tmp_path):
    runner = setup_run(tmp_path, FakeModel(reader("other")))
    try:
        filename = "LOCKER-REF-7Q2525.pdf"
        raw = message("visitor@courtyard.test", "Message", "A general notice.")
        await runner._intake(raw, ".eml", "email", filename=filename)
        assert filename not in runner.audit.file.name
        assert filename not in open(runner.audit.file.name).read()
        assert all(filename not in call["content"] for _, call in runner.model.requests)
    finally:
        close(runner)


async def test_budget_escalation_keeps_required_safety_notice(tmp_path, monkeypatch):
    from decimal import Decimal
    import pytest

    report = {**reader("repair_request", category="gas"), "hazard_flags": ["gas_smell"]}
    model = FakeModel(report, checks={"safety_screen": [
        dict(kind="gas_leak", evidence="There is a gas smell", life_safety_now=True),
    ]})
    model.cost = Decimal("0.01")
    runner = setup_run(tmp_path, model)
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda msg, to: sent.append((msg, to)))

    def deny_attribution(amount, order):
        raise BudgetReached("Fixture order budget denial", order)

    monkeypatch.setattr(runner, "_attribute_intake", deny_attribution)
    try:
        tenant = runner.property.contact("tenant-2a")
        raw = message(tenant.email, "Immediate repair report", "There is a gas smell near the stairwell.")
        with pytest.raises(BudgetReached) as denied:
            await runner._intake(raw, ".eml", "email")
        runner._stop_for_budget(denied.value)
        while due := runner.outbox.next_due():
            runner.clock.now = due
            await runner._release_due()
        assert any(to == tenant.email and runner.safety_texts["gas"] in msg.get_content()
                   for msg, to in sent)
    finally:
        close(runner)
