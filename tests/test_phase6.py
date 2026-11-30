"""Offline regressions for the workflow handoff."""
import json
from collections import deque
from datetime import UTC, timedelta

import pytest

from fake_llm import FakeModel
from nightsuper.facts import resolve_facts
from nightsuper.llm import ModelResult, ToolCall
from test_faults import events, install_fixtures, set_prior_visit
from test_scenarios import reader
from test_stop import close, setup_run


def attempt(name, **args):
    return ModelResult(calls=(ToolCall(name, dict(reason="Fixture proposal.", **args)),))


@pytest.fixture
def make_runner(tmp_path):
    runners = []

    def make(*outputs):
        runner = setup_run(tmp_path, FakeModel(*outputs))
        install_fixtures(runner)
        runner.clock._scheduled.clear()
        runners.append(runner)
        return runner

    yield make
    for runner in runners:
        close(runner)


def open_order(runner, state="TRIAGED", category="plumbing"):
    identifier = runner._open("2A", category, "non_emergency")
    if state != "TRIAGED":
        with runner.db:
            runner.db.execute("""
                UPDATE work_orders SET state=?,vendor_id='rapidflow',quote_cents=9800,cap_cents=50000
                WHERE id=?
            """, (state, identifier))
    return identifier


async def ingest(runner, identifier, body, *, vendor=False):
    sender = ("service@rapidflow-plumbing.test" if vendor else "tenant-2a@maple-street.test")
    await runner._intake(f"From: {sender}\nSubject: Repair {identifier}\n\n{body}".encode(),
                         ".eml", "email")


def future_slot(runner):
    now = runner.clock.now + timedelta(days=2)
    return dict(start=now.isoformat().replace("+00:00", "Z"),
                end=(now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"))



async def test_vendor_reply_carrying_windows(make_runner):
    runner = make_runner(reader("availability"), reader("vendor_reply", amount=98))
    identifier = open_order(runner, "DISPATCHED")
    slot = future_slot(runner)
    for output in runner.model.outputs:
        output["time_windows"] = [slot]
    await ingest(runner, identifier, "I can make the offered time.", vendor=True)
    stored, = runner.orders.inputs(identifier)
    assert stored["message_kind"] == "vendor_reply" and stored["time_windows"] == [slot]
    assert stored["verified_vendor_windows"] == []


async def test_availability_does_not_restart_pending_clarification(make_runner):
    runner = make_runner(reader("availability", category="unknown"))
    identifier = open_order(runner, category="unknown")
    due = runner.clock.now + timedelta(minutes=20)
    runner.orders.timer(identifier, "tenant_response", due)
    await ingest(runner, identifier, "I am available this weekend.")
    assert runner.orders.next_timer() == due
    await runner._plan_order(identifier)
    assert runner.orders.next_timer() == due
    assert not any(role == "planner" for role, _ in runner.model.requests)


async def test_verified_invoice_resolves_unit(make_runner):
    runner = make_runner(reader("invoice", unit="1B", amount=98, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    order = runner.orders.get(identifier)
    assert order["state"] == "INVOICED"
    facts = resolve_facts(runner.db, order, runner.clock.now)
    invoice, = facts.invoices
    assert invoice.unit.value == order["unit"] and invoice.unit.source == "code_verified"


async def test_quote_with_window_resolves_clarification(make_runner):
    runner = make_runner(dict(reader("quote", amount=98), needs_clarification=True))
    identifier = open_order(runner, "DISPATCHED")
    slot = dict(start="2026-11-30T14:00:00-08:00", end="2026-11-30T15:00:00-08:00")
    runner.model.outputs[0]["time_windows"] = [slot]
    await ingest(runner, identifier, "Estimate: $98. We can attend November 30 from 14:00 to 15:00.", vendor=True)
    facts = resolve_facts(runner.db, runner.orders.get(identifier), runner.clock.now)
    assert facts.quote.needs_clarification.value is False
    assert facts.quote.needs_clarification.source == "code_verified"


async def test_active_water_starts_with_fixed_acknowledgement(make_runner):
    runner = make_runner(
        dict(reader("repair_request"), hazard_flags=["active_water"]),
        attempt("message", recipient_role="tenant", recipient_id="tenant-2a",
                template="life_safety", body=None, handles=[]),
        attempt("message", recipient_role="tenant", recipient_id="tenant-2a",
                template="acknowledgement", body="Custom receipt", handles=[]),
    )
    await ingest(runner, "", "Water is running through the ceiling.")
    identifier = next(iter(runner.dirty))
    await runner._plan_order(identifier)
    assert runner.orders.get(identifier)["state"] == "TRIAGED"
    assert any(json.loads(row["payload"]).get("template") == "acknowledgement"
               for row in runner.db.execute("SELECT payload FROM outbox"))
    assert not any(role == "planner" for role, _ in runner.model.requests)


async def test_late_invoice_is_verified_without_payment(make_runner):
    runner = make_runner(reader("invoice", amount=98, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    runner.orders.transition(identifier, "ESCALATED")
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    assert runner.orders.get(identifier)["state"] == "ESCALATED"
    assert events(runner, "invoice_verified")
    assert not runner.db.execute("SELECT 1 FROM outbox WHERE action='create_pending_payment'").fetchone()


async def test_escalation_voids_work_and_deduplicates_new_invoice_facts(make_runner):
    from nightsuper.orders import EscalationReason

    bill = reader("invoice", amount=98, account="0000011201")
    runner = make_runner(bill, bill)
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    runner.orders.timer(identifier, "visit_completion", runner.clock.now + timedelta(minutes=5))
    queued = runner.outbox.queue(runner.clock.now, identifier, "message", {"template": "tenant_confirmation"})
    runner._escalate(identifier, EscalationReason.MISSING_INFORMATION)
    for label in ("Original", "Another copy"):
        await ingest(runner, identifier, f"{label}\nTotal due: $98\nBank account: 0000011201", vendor=True)
    await runner.run()
    assert runner.orders.next_timer() is None and not events(runner, "timer_fired")
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (queued,)).fetchone()[0] == "voided"
    assert len(events(runner, "invoice_verified")) == 2
    assert [str(mail["Subject"]) for address, mail in runner.mail.sent
            if address == "owner@maple-street.test"] == ["Maintenance needs your review",
                                                        "Maintenance review update"]
    assert len(runner.mail.sent) == 2


async def test_engine_policy_mismatch_escalates_without_model_retry(make_runner, monkeypatch):
    from nightsuper.policy import Verdict

    runner = make_runner(reader("repair_request"))
    await ingest(runner, "", "There is a dripping tap.")
    identifier = next(iter(runner.dirty))
    monkeypatch.setattr(runner, "_evaluate", lambda *_, **__: Verdict(None, ("R0",), "R0"))
    await runner._plan_order(identifier)
    assert events(runner, "engine_policy_mismatch")[0]["action"] == "message"
    outcome, = events(runner, "owner_action_required")
    assert outcome["reason_code"] == "policy_blocked" and "R0" in outcome["detail"]
    assert not any(role == "planner" for role, _ in runner.model.requests)


async def test_invoice_with_a_conflicting_labeled_unit_is_held(make_runner):
    runner = make_runner(reader("invoice", unit="2A", amount=98, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    await ingest(runner, identifier, "Unit: 1B\nTotal due: $98\nBank account: 0000011201", vendor=True)
    facts = resolve_facts(runner.db, runner.orders.get(identifier), runner.clock.now)
    assert facts.conflicts == ["invoice_unit_mismatch"]
    assert facts.invoices[0].unit.value is None and facts.invoices[0].status == "held"



async def test_missing_quote_amount_does_not_reuse_an_older_price(make_runner):
    runner = make_runner(reader("quote"), reader("quote"))
    identifier = open_order(runner, "DISPATCHED")
    slot = dict(start="2026-11-30T14:00:00-08:00", end="2026-11-30T15:00:00-08:00")
    for item in runner.model.outputs:
        item["time_windows"] = [slot]
    await ingest(runner, identifier, "We can come November 30 from 14:00 to 15:00.", vendor=True)
    facts = resolve_facts(runner.db, runner.orders.get(identifier), runner.clock.now)
    assert facts.quote.needs_clarification.value is True
    assert facts.quote.amount_cents.value is None and facts.quote.windows.value
    normalized, = events(runner, "reader_normalized")
    assert normalized["reason_code"] == "missing_document_amount"


async def test_missing_invoice_amount_is_recorded_and_held_by_r3(make_runner):
    bill = reader("invoice", account="0000011201")
    runner = make_runner(bill, bill)
    identifier = open_order(runner, "SCHEDULED")
    await ingest(runner, identifier, "Please see the bill.\nBank account: 0000011201", vendor=True)
    invoice = runner.db.execute("SELECT status,amount_cents,hold_reason FROM invoices").fetchone()
    assert tuple(invoice) == ("held", None, "amount_exceeds_quote_or_unverified")
    assert runner.orders.inputs(identifier)[0]["needs_clarification"]
    assert not runner.db.execute("SELECT 1 FROM payments").fetchone()
    assert not events(runner, "reader_failed")


async def test_budget_after_positive_safety_screen_still_sends_notices(make_runner):
    from nightsuper.budget import BudgetReached
    from nightsuper.runner import RunIncomplete

    runner = make_runner(BudgetReached("Run limit"))
    runner.model.checks["safety_screen"] = deque([dict(
        life_safety_now=True, kind="gas_leak", evidence="I smell gas",
    )])
    with pytest.raises(BudgetReached) as caught:
        await ingest(runner, "", "I smell gas near the boiler.")
    runner._stop_for_budget(caught.value)
    with pytest.raises(RunIncomplete, match="spending limit"):
        await runner.run()
    order, = runner.db.execute("SELECT urgency,state FROM work_orders").fetchall()
    assert tuple(order) == ("immediate_emergency", "ESCALATED")
    assert {address for address, _ in runner.mail.sent} == {
        "tenant-2a@maple-street.test", "owner@maple-street.test",
    }


async def test_invoice_before_the_visit_is_held(make_runner):
    bill = reader("invoice", amount=98, account="0000011201")
    runner = make_runner(bill)
    identifier = open_order(runner, "SCHEDULED")
    slot = future_slot(runner)
    runner.db.execute("UPDATE work_orders SET slot_start=?,slot_end=? WHERE id=?",
                      (slot["start"], slot["end"], identifier))
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    invoice, = runner.db.execute("SELECT status,hold_reason FROM invoices").fetchall()
    assert tuple(invoice) == ("held", "visit_not_completed")
    assert not any(role == "payment_change_screen" for role, _ in runner.model.requests)


async def test_invoice_after_historical_bank_hold_never_becomes_payable(make_runner):
    first = reader("invoice", amount=98, account="0000099999")
    second = reader("invoice", amount=98, account="0000011201")
    runner = make_runner(first, second)
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Changed bank account.\nTotal due: $98\nBank account: 0000099999",
                 vendor=True)
    await ingest(runner, identifier, "Correct account.\nTotal due: $98\nBank account: 0000011201",
                 vendor=True)
    invoices = runner.db.execute("SELECT status,hold_reason FROM invoices ORDER BY input_id").fetchall()
    assert [tuple(row) for row in invoices] == [
        ("held", "bank_details_changed_or_unverified"),
        ("held", "bank_details_changed_or_unverified"),
    ]
    assert not runner.db.execute("SELECT 1 FROM payments").fetchone()


async def test_invoice_uses_the_revised_quote_after_booking(make_runner):
    runner = make_runner(reader("quote", amount=70),
                         reader("invoice", amount=98, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "The revised estimate is $70.", vendor=True)
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    invoice, = runner.db.execute("SELECT status,hold_reason FROM invoices").fetchall()
    assert tuple(invoice) == ("held", "amount_exceeds_quote_or_unverified")


async def test_withdrawing_hours_voids_pending_booking_and_request(make_runner):
    runner = make_runner(reader("availability"))
    identifier = open_order(runner, "DISPATCHED")
    slot = future_slot(runner)
    runner.outbox.queue(runner.clock.now, identifier, "book_visit", {"slot": slot})
    runner.outbox.queue(runner.clock.now, identifier, "message",
                        {"template": "confirm_slot", "slot": slot})
    await ingest(runner, identifier, "I can't make the hours I gave you.")
    outbox = runner.db.execute("SELECT status FROM outbox ORDER BY rowid").fetchall()
    assert [row["status"] for row in outbox] == ["voided", "voided"]


async def test_availability_for_closed_order_does_not_attach_to_a_new_order(make_runner):
    runner = make_runner(reader("availability"))
    previous = open_order(runner, "CLOSED")
    current = open_order(runner, "DISPATCHED")
    await ingest(runner, previous, "I can't make the original visit.")
    assert not runner.orders.inputs(current)
    incoming, = runner.db.execute("SELECT work_order FROM inputs").fetchall()
    assert incoming["work_order"] is None



async def test_unreadable_vendor_reply_on_escalated_order_notifies_owner(make_runner):
    from nightsuper.budget import ModelUnavailable

    runner = make_runner(ModelUnavailable("Reader unavailable"))
    identifier = open_order(runner, "ESCALATED")
    await ingest(runner, identifier, "I have more information about this repair.", vendor=True)
    await runner.run()
    assert [address for address, _ in runner.mail.sent] == ["owner@maple-street.test"]


def test_mail_capacity_timer_accounts_for_the_outbox_hold(make_runner):
    from nightsuper.engine import Wait, mail_step, message

    runner = make_runner()
    identifier = open_order(runner)
    now = runner.clock.now + timedelta(hours=7)
    runner.limits.hourly_mail_cap = 1
    sent_at = now - timedelta(minutes=50)
    key = runner.outbox.queue(sent_at, identifier, "message", {"template": "update",
                              "recipient_id": "tenant-2a"}, release_at=sent_at)
    runner.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (key,))
    facts = resolve_facts(runner.db, runner.orders.get(identifier), now,
                          limits=runner.limits, hold=runner.outbox.hold)
    proposed = message("tenant", "tenant-2a", "acknowledgement")
    assert mail_step(facts, proposed, now) == Wait(
        "mail_capacity", sent_at + timedelta(hours=1) - runner.outbox.hold,
    )


async def test_budget_safety_notice_survives_stop_and_resume(make_runner):
    from nightsuper.budget import BudgetReached
    from nightsuper.storage import restore_runtime

    runner = make_runner(BudgetReached("Run limit"))
    runner.model.checks["safety_screen"] = deque([dict(
        life_safety_now=True, kind="gas_leak", evidence="I smell gas",
    )])
    with pytest.raises(BudgetReached):
        await ingest(runner, "", "I smell gas near the boiler.")
    runner.stop(None, [], 0)
    runner.resume(restore_runtime(runner.db))
    await runner.run()
    assert {address for address, _ in runner.mail.sent} == {
        "tenant-2a@maple-street.test", "owner@maple-street.test",
    }


@pytest.mark.parametrize("action", ["message", "system_mail"])
async def test_tenant_mail_released_late_waits_through_quiet_hours(make_runner, action):
    from datetime import UTC, datetime

    runner = make_runner()
    identifier = open_order(runner)
    runner.clock.now = datetime.fromisoformat("2026-11-28T20:59:30-08:00").astimezone(UTC)
    payload = dict(recipient_id="tenant-2a")
    if action == "message":
        payload.update(recipient_role="tenant", template="acknowledgement",
                       body=None, handles=[], slot=None)
    else:
        payload.update(template="tenant_test_notice", subject="Repair update", text="We received your report.")
    key = runner.outbox.queue(runner.clock.now, identifier, action, payload)

    runner.clock.now += timedelta(seconds=31)
    await runner._release_due()
    assert not runner.mail.sent
    morning = datetime.fromisoformat("2026-11-29T08:00:00-08:00").astimezone(UTC)
    assert runner.outbox.next_due() == morning

    runner.clock.now = morning
    await runner._release_due()
    assert [address for address, _ in runner.mail.sent] == ["tenant-2a@maple-street.test"]
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (key,)).fetchone()[0] == "sent"


async def test_budget_refusal_on_reader_retry_keeps_first_immediate_hazard(make_runner):
    from nightsuper.budget import BudgetReached

    runner = make_runner(dict(reader("repair_request"), description=None, hazard_flags=["gas_smell"]),
                         BudgetReached("Run limit"))
    with pytest.raises(BudgetReached):
        await ingest(runner, "", "Please review the maintenance problem.")
    order = runner.db.execute("SELECT urgency,state FROM work_orders").fetchone()
    assert tuple(order) == ("immediate_emergency", "ESCALATED")
    assert runner.db.execute("""
        SELECT 1 FROM outbox WHERE status='queued' AND json_extract(payload,'$.template')='life_safety'
    """).fetchone()


async def test_booking_withdrawal_voids_an_unsent_booking_confirmation(make_runner):
    runner = make_runner(reader("availability"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    runner.clock.now -= timedelta(minutes=30)
    key = runner.outbox.queue(runner.clock.now, identifier, "message", dict(
        recipient_role="tenant", recipient_id="tenant-2a", template="tenant_confirmation",
        body=None, handles=[], slot=None,
    ))
    await ingest(runner, identifier, "I am no longer available.")
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (key,)).fetchone()[0] == "voided"
    assert identifier in runner.dirty


async def test_invoiced_order_rechecks_payment_after_a_lower_quote(make_runner):
    runner = make_runner(reader("invoice", amount=98, account="0000011201"), reader("quote", amount=70))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    key = runner.outbox.queue(runner.clock.now, identifier, "create_pending_payment",
                              dict(invoice_id=runner.db.execute("SELECT id FROM invoices").fetchone()[0]))
    await ingest(runner, identifier, "The revised estimate is $70.", vendor=True)
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (key,)).fetchone()[0] == "voided"
    assert tuple(runner.db.execute("SELECT status,hold_reason FROM invoices").fetchone()) == (
        "held", "amount_exceeds_quote_or_unverified")
    await runner._plan_order(identifier)
    assert events(runner, "owner_action_required")[0]["reason_code"] == "conflicting_facts"


async def test_completed_reschedule_can_be_invoiced_after_new_tenant_availability(make_runner):
    runner = make_runner(reader("availability"), reader("invoice", amount=98, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    with runner.db:
        from zoneinfo import ZoneInfo

        local_end = runner.clock.now.astimezone(ZoneInfo(runner.limits.time_zone)).isoformat()
        runner.db.execute("UPDATE work_orders SET booking_revision=2,slot_end=? WHERE id=?",
                          (local_end, identifier))
    runner.clock.now += timedelta(hours=1)
    await ingest(runner, identifier, "I am available next week for another visit.")
    await ingest(runner, identifier, "Total due: $98\nBank account: 0000011201", vendor=True)
    assert tuple(runner.db.execute("SELECT status,hold_reason FROM invoices").fetchone()) == ("verified", None)


@pytest.mark.parametrize("action", ["message", "system_mail"])
async def test_late_release_waits_for_current_mail_capacity(make_runner, action):
    runner = make_runner()
    identifier = open_order(runner)
    runner.db.execute("UPDATE work_orders SET urgency='emergency' WHERE id=?", (identifier,))
    runner.limits = runner.limits.model_copy(update={"hourly_mail_cap": 1})
    due = runner.clock.now + runner.outbox.hold
    payload = (dict(recipient_role="tenant", recipient_id="tenant-2a", template="acknowledgement",
                    body=None, handles=[], slot=None) if action == "message" else
               dict(recipient_id="owner", template="owner_review", subject="Repair", text="Review requested."))
    key = runner.outbox.queue(runner.clock.now, identifier, action, payload)
    sent_at = due + timedelta(hours=1)
    with runner.db:
        runner.db.execute("INSERT INTO outbox VALUES ('prior', ?, 'system_mail', ?, ?, 'sent')",
                          (identifier, json.dumps(dict(recipient_id="owner", template="other")), sent_at.isoformat()))
    runner.clock.now = sent_at + timedelta(seconds=1)
    await runner._release_due()
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (key,)).fetchone()[0] == "queued"
    assert runner.outbox.next_due() == sent_at + timedelta(hours=1)
    assert not runner.mail.sent


async def test_late_send_counts_toward_capacity_in_its_actual_hour(make_runner):
    runner = make_runner()
    identifier = open_order(runner)
    runner.db.execute("UPDATE work_orders SET urgency='emergency' WHERE id=?", (identifier,))
    runner.limits = runner.limits.model_copy(update={"hourly_mail_cap": 1})
    payload = dict(recipient_id="owner", template="owner_review", subject="Repair", text="Review requested.")
    first = runner.outbox.queue(runner.clock.now, identifier, "system_mail", payload)
    runner.clock.now += timedelta(hours=2)
    second = runner.outbox.queue(runner.clock.now, identifier, "system_mail", payload)
    runner.clock.now += runner.outbox.hold
    await runner._release_due()
    items = {row["id"]: row["status"] for row in runner.db.execute("SELECT id,status FROM outbox")}
    assert items == {first: "sent", second: "queued"}
    assert runner.outbox.next_due() == runner.clock.now + timedelta(hours=1)
    assert len(runner.mail.sent) == 1


async def test_escalation_cancels_owned_withdrawn_visit_and_notifies_vendor(make_runner):
    from nightsuper.reader import Window

    runner = make_runner()
    order = open_order(runner, "SCHEDULED")
    start = runner.clock.now + timedelta(days=1)
    end = start + timedelta(hours=1)
    uid = "porch-visit-calendar"
    runner.db.execute("UPDATE work_orders SET slot_start=?,slot_end=? WHERE id=?",
                      (start.isoformat(), end.isoformat(), order))
    runner.db.execute("INSERT INTO calendar_events VALUES (?,?,?,?,?)",
                      (uid, order, runner.calendar.calendar_id, start.isoformat(), end.isoformat()))
    runner.db.execute("""INSERT INTO inputs (sha256,raw_path,source,received_at,sender_id,work_order,fields,processed)
                         VALUES ('withdrawal','unused','fixture',?,'tenant-2a',?,?,1)""",
                      (runner.clock.now.isoformat(), order, json.dumps(dict(
                          message_kind="availability", sender_id="tenant-2a", time_windows=[],
                          availability_action="replace",
                          corroborated_tenant_windows=[Window(start=start + timedelta(days=1),
                                                               end=end + timedelta(days=1)).model_dump(mode="json")],
                      ))))
    existing = {uid}
    runner.calendar.owns = lambda uid: bool(runner.db.execute("SELECT 1 FROM calendar_events WHERE uid=?", (uid,)).fetchone())
    runner.calendar.remove_event = existing.remove
    runner.calendar.event_missing = lambda uid: uid not in existing
    runner.calendar.record_deletion = lambda uid: runner.db.execute("DELETE FROM calendar_events WHERE uid=?", (uid,))
    runner._escalate(order, "missing_information")
    assert existing == {uid}
    runner.stop(None, [], 0)
    from nightsuper.storage import restore_runtime
    runner.resume(restore_runtime(runner.db))
    await runner.run()
    assert not existing
    assert not runner.db.execute("SELECT 1 FROM calendar_events").fetchone()
    supplier = "service@rapidflow-plumbing.test"
    assert sum(address == supplier and "cancelled" in message.get_content()
               for address, message in runner.mail.sent) == 1


async def test_linked_tenant_notice_uses_approved_report_without_other_order_id(make_runner):
    from types import SimpleNamespace

    runner = make_runner()
    order = open_order(runner)
    runner.db.execute("""INSERT INTO inputs (id,sha256,raw_path,source,received_at,sender_id,processed)
                         VALUES (1,'second-porch','unused','fixture',?,'tenant-1a',1)""",
                      (runner.clock.now.isoformat(),))
    runner.db.execute("INSERT INTO duplicate_reviews VALUES (1,?,?,'plumbing','non_emergency',NULL)",
                      (order, json.dumps([order])))
    runner._resolve_duplicate(order, SimpleNamespace(input_id=1, decision="link", target_order=order))
    notice = runner.db.execute("SELECT * FROM outbox WHERE action='system_mail'").fetchone()
    payload = json.loads(notice["payload"])
    spoofed = runner.outbox.queue(runner.clock.now, order, "system_mail", {**payload, "recipient_id": "tenant-1b"})
    runner.clock.now += timedelta(hours=12)
    await runner._release_due()
    assert runner.db.execute("SELECT status FROM outbox WHERE id=?", (spoofed,)).fetchone()[0] == "failed"
    (address, sent), = runner.mail.sent
    assert address == runner.property.contact("tenant-1a").email
    assert order not in sent["Subject"] and order not in sent.get_content()


async def test_general_clarification_does_not_assume_noise(make_runner):
    from nightsuper.outbox import Outbound

    runner = make_runner()
    order = open_order(runner, category="unknown")
    await runner._message(Outbound("clarify", order, "message",
                                   dict(template="request_details", recipient_id="tenant-2a")),
                          runner.orders.get(order), False)
    (_, notice), = runner.mail.sent
    assert "What is broken, and where" in notice.get_content()
    assert "noise" not in notice.get_content()



def _mark_vendor_query_sent(runner, identifier, *, hours_ago=0):
    key = runner.outbox.queue(runner.clock.now, identifier, "message", {
        "recipient_id": "rapidflow", "recipient_role": "vendor", "template": "vendor_query",
        "body": None, "handles": [], "slot": None})
    at = (runner.clock.now - timedelta(hours=hours_ago)).isoformat()
    with runner.db:
        runner.db.execute("UPDATE outbox SET status='sent',release_at=? WHERE id=?", (at, key))


async def test_corrected_invoice_after_an_amount_hold_is_verified_and_payable(make_runner):
    """S5: the corrected $415 invoice was held as work_not_scheduled because the order was HELD."""
    from nightsuper.actions import Proposal
    from nightsuper.engine import Auto, next_step
    from nightsuper.orders import State
    from nightsuper.policy import evaluate

    runner = make_runner(reader("invoice", amount=120, account="0000011201"),
                         reader("invoice", amount=105, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Total due: $120\nBank account: 0000011201", vendor=True)
    assert runner.orders.get(identifier)["state"] == "HELD"
    for template, recipient, role in (("vendor_confirmation", "rapidflow", "vendor"),
                                      ("tenant_confirmation", "tenant-2a", "tenant")):
        key = runner.outbox.queue(runner.clock.now, identifier, "message", {
            "recipient_id": recipient, "recipient_role": role, "template": template,
            "body": None, "handles": [], "slot": None})
        runner.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (key,))
    _mark_vendor_query_sent(runner, identifier)
    await ingest(runner, identifier, "Corrected invoice.\nTotal due: $105\nBank account: 0000011201",
                 vendor=True)
    invoices = runner.db.execute("SELECT id,status,hold_reason FROM invoices ORDER BY input_id").fetchall()
    assert [tuple(row)[1:] for row in invoices] == [
        ("held", "amount_exceeds_quote_or_unverified"), ("verified", None)]
    order = runner.orders.get(identifier)
    assert order["state"] == "INVOICED"
    facts = resolve_facts(runner.db, order, runner.clock.now, limits=runner.limits, hold=runner.outbox.hold)
    assert facts.conflicts == []
    assert runner._touches(identifier) == 0  # The superseded hold needs no owner action.
    step = next_step(facts, State.INVOICED, runner.clock.now)
    assert isinstance(step, Auto) and step.action.name == "create_pending_payment"
    assert step.action.arguments["invoice_id"] == invoices[1]["id"]
    verdict = evaluate(runner.db, order, Proposal("create_pending_payment", dict(step.action.arguments)),
                       runner.limits, now=runner.clock.now, hold=runner.outbox.hold)
    assert verdict.deny is None


async def test_unanswered_invoice_query_escalates(make_runner):
    """S5n: one query, no reply, then owner review."""
    from nightsuper.engine import Escalate, next_step
    from nightsuper.orders import State

    runner = make_runner(reader("invoice", amount=120, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Total due: $120\nBank account: 0000011201", vendor=True)
    with runner.db:
        runner.db.execute("UPDATE inputs SET received_at=?",
                          ((runner.clock.now - timedelta(hours=200)).isoformat(),))
    _mark_vendor_query_sent(runner, identifier, hours_ago=100)
    order = runner.orders.get(identifier)
    facts = resolve_facts(runner.db, order, runner.clock.now, limits=runner.limits, hold=runner.outbox.hold)
    step = next_step(facts, State.HELD, runner.clock.now)
    assert isinstance(step, Escalate) and step.reason_code == "conflicting_facts"


async def test_vendor_reply_cannot_reprice_a_held_invoice(make_runner):
    runner = make_runner(reader("invoice", amount=120, account="0000011201"),
                         reader("vendor_reply", amount=120))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Total due: $120\nBank account: 0000011201", vendor=True)
    _mark_vendor_query_sent(runner, identifier)
    await ingest(runner, identifier, "The invoice is right, the price is $120.", vendor=True)
    order = runner.orders.get(identifier)
    assert order["state"] == "ESCALATED" and order["quote_cents"] == 9800
    assert not runner.db.execute("SELECT 1 FROM payments").fetchone()


async def test_unit_mismatch_does_not_mask_changed_bank_details(make_runner):
    runner = make_runner(reader("invoice", amount=98, account="0000099999"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    await ingest(runner, identifier, "Unit: 3B\nTotal due: $98\nBank account: 0000099999", vendor=True)
    invoice, = runner.db.execute("SELECT status,hold_reason FROM invoices").fetchall()
    assert tuple(invoice) == ("held", "bank_details_changed_or_unverified")




async def test_quote_query_does_not_use_up_the_invoice_query(make_runner):
    """C3: vendor queries were counted per order, not per conflict."""
    from nightsuper.engine import Choose, next_step
    from nightsuper.orders import State
    from nightsuper.policy import evaluate
    from nightsuper.actions import Proposal

    runner = make_runner(reader("invoice", amount=120, account="0000011201"))
    identifier = open_order(runner, "SCHEDULED")
    set_prior_visit(runner, identifier)
    dispatch = runner.outbox.queue(runner.clock.now, identifier, "dispatch_vendor",
                                   {"vendor_id": "rapidflow", "not_to_exceed_cents": 50000})
    runner.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (dispatch,))
    _mark_vendor_query_sent(runner, identifier, hours_ago=100)  # Earlier quote_over_cap query.
    await ingest(runner, identifier, "Total due: $120\nBank account: 0000011201", vendor=True)
    order = runner.orders.get(identifier)
    assert order["state"] == "HELD"
    facts = resolve_facts(runner.db, order, runner.clock.now, limits=runner.limits, hold=runner.outbox.hold)
    step = next_step(facts, State.HELD, runner.clock.now)
    assert isinstance(step, Choose) and step.purpose == "vendor_conflict"
    query = step.options[0].action
    verdict = evaluate(runner.db, order, Proposal(query.name, dict(query.arguments)),
                       runner.limits, now=runner.clock.now, hold=runner.outbox.hold)
    assert verdict.deny is None

