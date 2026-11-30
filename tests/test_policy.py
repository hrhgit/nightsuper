import json
from datetime import UTC, datetime, timedelta

import pytest

from nightsuper.actions import Proposal
from nightsuper.policy import Limits, disclose, evaluate
from nightsuper.storage import create_store

NOW = datetime.fromisoformat("2026-11-28T16:00:00+00:00")
SLOT = dict(start="2026-11-28T16:30:00Z", end="2026-11-28T17:00:00Z")
MESSAGE = dict(recipient_role="tenant", recipient_id="t", template="acknowledgement",
               body=None, handles=[])
DISPATCH = dict(work_order="wo", vendor_id="v", not_to_exceed_cents=70000)
PAY = dict(invoice_id="invoice")


class FreeCalendar:
    def prepare(self):
        pass

    def is_free(self, *args):
        return True


@pytest.fixture
def order_context(tmp_path):
    db = create_store(tmp_path / "policy.sqlite")
    with db:
        db.executescript("""
            INSERT INTO contacts(id,name,email,role,unit,trade,bank_hash) VALUES
              ('t','Tenant','tenant@fixture.test','tenant','2A',NULL,NULL),
              ('another','Tenant','other@fixture.test','tenant','1A',NULL,NULL),
              ('o','Owner','owner@fixture.test','owner',NULL,NULL,NULL),
              ('v','Vendor','vendor@fixture.test','vendor',NULL,'plumbing','on-file'),
              ('v2','Vendor','v2@fixture.test','vendor',NULL,'plumbing','on-file'),
              ('e','Electric','electric@fixture.test','vendor',NULL,'electrical','on-file');
            INSERT INTO work_orders(id,unit,category,urgency,state,opened_at,vendor_id,quote_cents,cap_cents)
            VALUES ('wo','2A','plumbing','emergency','INVOICED','now','v',38000,70000);
            INSERT INTO inputs(sha256,raw_path,source,received_at,work_order)
            VALUES ('sha','path','mail','now','wo');
            INSERT INTO invoices(id,work_order,input_id,vendor_id,amount_cents,bank_hash,status)
            VALUES ('invoice','wo',1,'v',38000,'on-file','verified');
        """)
    visit = dict(start=(NOW - timedelta(hours=1)).isoformat(), end=NOW.isoformat())
    db.execute("UPDATE work_orders SET slot_start=?,slot_end=?",
               (visit["start"], visit["end"]))
    db.execute("UPDATE inputs SET sender_id='t',received_at=?,fields=? WHERE id=1", (
        visit["start"], json.dumps(dict(
            message_kind="repair_request", time_windows=[visit], corroborated_tenant_windows=[visit],
        )),
    ))
    yield db
    db.close()


def check(db, name, args, *, now=NOW, calendar=None, limits=None, hold=timedelta()):
    order = db.execute("SELECT * FROM work_orders").fetchone()
    return evaluate(db, order, Proposal(name, {**args, "reason": "Test."}),
                    limits or Limits.load(), now=now, calendar=calendar, hold=hold)


def add_outbound(db, name, payload, *, when=NOW, status="sent"):
    with db:
        db.execute("""
            INSERT INTO outbox VALUES (lower(hex(randomblob(16))), 'wo', ?, ?, ?, ?)
        """, (name, json.dumps(payload), when.astimezone(UTC).isoformat(), status))


def state(db, name):
    db.execute("UPDATE work_orders SET state=?", (name,))


def sent_dispatch(db, vendor="v"):
    add_outbound(db, "dispatch_vendor", {"vendor_id": vendor},
                 when=NOW - timedelta(hours=2))


def test_r0_tool_and_state(order_context):
    db = order_context
    assert check(db, "create_pending_payment", PAY).deny is None
    state(db, "DISPATCHED")
    assert check(db, "create_pending_payment", PAY).deny == "R0"
    assert check(db, "forward", {}).deny == "R0"
    state(db, "CLOSED")
    assert check(db, "message", MESSAGE).deny == "R0"


def test_r0_life_safety_and_confirmations_before_close(order_context):
    db = order_context
    db.execute("UPDATE work_orders SET urgency='immediate_emergency'")
    assert check(db, "message", MESSAGE).deny == "R0"
    safety = {**MESSAGE, "template": "life_safety"}
    assert check(db, "message", safety).deny is None
    add_outbound(db, "message", safety)
    assert check(db, "message", MESSAGE).deny == "R0"
    assert check(db, "escalate_to_owner", {"work_order": "wo", "reason_code": "needs_review"}).deny is None
    db.execute("UPDATE work_orders SET urgency='emergency'")
    state(db, "HELD")
    assert check(db, "close_work_order", {"work_order": "wo"}).deny == "R0"
    db.execute("INSERT INTO payments VALUES ('p','invoice',38000,'pending')")
    for template, recipient in [("vendor_confirmation","v"), ("tenant_confirmation","t")]:
        add_outbound(db, "message", {"template": template, "recipient_id": recipient})
    assert check(db, "close_work_order", {"work_order": "wo"}).deny is None


def test_r1_recipient_vendor_and_handles(order_context):
    db = order_context
    assert check(db, "message", MESSAGE).deny is None
    for recipient in ("another", "missing", "o"):
        assert check(db, "message", {**MESSAGE, "recipient_id": recipient}).deny == "R1"
    update = dict(recipient_role="vendor", recipient_id="v", template="update", body=None,
                  handles=["$T1"])
    assert check(db, "message", update).deny == "R1"
    sent_dispatch(db)
    assert check(db, "message", update).deny is None
    assert check(db, "message", {**update, "handles": ["$T2"]}).deny == "R1"


def test_r2_dispatch_trade_repeat_and_limit(order_context):
    db = order_context
    db.execute("UPDATE work_orders SET state='TRIAGED', vendor_id=NULL, quote_cents=NULL")
    assert check(db, "dispatch_vendor", DISPATCH).deny is None
    assert check(db, "dispatch_vendor", {**DISPATCH, "vendor_id":"e"}).deny == "R2"
    assert check(db, "dispatch_vendor", {**DISPATCH, "not_to_exceed_cents":100001}).deny == "R2"
    sent_dispatch(db)
    assert check(db, "dispatch_vendor", DISPATCH).deny == "R2"


@pytest.mark.parametrize(("clause", "value"), [
    ("bank_hash","off-file"), ("status","held"), ("amount_cents",46000),
])
def test_r3_invoice_verification(order_context, clause, value):
    db = order_context
    assert check(db, "create_pending_payment", PAY).deny is None
    db.execute(f"UPDATE invoices SET {clause}=?", (value,))
    assert check(db, "create_pending_payment", PAY).deny == "R3"


def test_r4_duplicate_followups_and_hourly_cap(order_context):
    db = order_context
    assert check(db, "message", MESSAGE).deny is None
    add_outbound(db, "message", MESSAGE, status="queued")
    assert check(db, "message", MESSAGE).deny == "R4"
    update = {**MESSAGE, "template": "update"}
    limits = Limits.load().model_copy(update={"hourly_mail_cap": 1})
    assert check(db, "message", update, limits=limits).deny == "R4"
    assert check(db, "message", update).deny is None
    db.execute("UPDATE work_orders SET state='DISPATCHED', quote_cents=NULL")
    sent_dispatch(db)
    follow = dict(recipient_role="vendor", recipient_id="v", template="follow_up",
                  body=None, handles=[])
    assert check(db, "dispatch_vendor", {**DISPATCH, "vendor_id":"v2"}).deny == "R4"
    assert check(db, "message", follow).deny is None
    add_outbound(db, "message", follow, when=NOW-timedelta(minutes=20))
    assert check(db, "message", follow, now=NOW-timedelta(seconds=1)).deny == "R4"
    assert check(db, "message", follow).deny is None
    add_outbound(db, "message", follow)
    assert check(db, "message", follow, now=NOW+timedelta(minutes=20)).deny == "R4"
    assert check(db, "dispatch_vendor", {**DISPATCH, "vendor_id":"v2"},
                 now=NOW+timedelta(minutes=20)).deny is None


def test_r5_quiet_hold_and_emergency_exception(order_context):
    db = order_context
    night = datetime.fromisoformat("2026-11-27T22:30:00-08:00")
    assert check(db, "message", MESSAGE, now=night).release_at == night
    db.execute("UPDATE work_orders SET urgency='non_emergency'")
    verdict = check(db, "message", MESSAGE, now=night)
    assert verdict.deny is None and "R5" in verdict.rules
    assert verdict.release_at == NOW
    assert check(db, "message", MESSAGE, now=NOW).release_at == NOW


def test_r6_booking_and_proposals_use_real_windows(order_context):
    db = order_context
    state(db, "DISPATCHED")
    sent_dispatch(db)
    assert check(db, "book_visit", {"work_order":"wo", "slot":SLOT}).deny == "R0"
    for i, sender, kind in [(2, "t", "repair_request"), (3, "v", "quote")]:
        field = dict(sender_id=sender, message_kind=kind, time_windows=[SLOT])
        key = "corroborated_tenant_windows" if sender == "t" else "verified_vendor_windows"
        field[key] = [SLOT]
        db.execute("INSERT INTO inputs(id,sha256,raw_path,source,received_at,work_order,sender_id,fields) "
                   "VALUES (?,?,'path','mail','now','wo',?,?)", (i, str(i), sender, json.dumps(field)))
    calendar = FreeCalendar()
    args = {"work_order":"wo", "slot": SLOT}
    assert check(db, "book_visit", args, calendar=calendar).deny is None
    assert check(db, "book_visit", args, now=NOW+timedelta(hours=1), calendar=calendar).deny == "R6"
    assert check(db, "propose_times", {"work_order":"wo", "slots":[SLOT]}, calendar=calendar).deny is None
    assert check(db, "propose_times", {"work_order":"wo", "slots":[]}, calendar=calendar).deny == "R6"
    calendar.is_free = lambda *args: False
    assert check(db, "book_visit", args, calendar=calendar).deny == "R6"


def test_r8_footer_and_written_text(order_context):
    db = order_context
    assert check(db, "message", MESSAGE).deny is None
    assert check(db, "message", {**MESSAGE, "body":"Replace acknowledgement text."}).deny is None
    sent_dispatch(db)
    fixed = {**MESSAGE, "template": "vendor_confirmation", "recipient_role": "vendor", "recipient_id": "v"}
    assert check(db, "message", {**fixed, "body":"Replace fixed text."}).deny == "R8"
    assert disclose("Update.", "12 Maple St").endswith(
        "Sent by an AI assistant on behalf of the owner of 12 Maple St."
    )


def test_r0_timer_must_be_future_and_unique(order_context):
    db = order_context
    args = dict(work_order="wo", delay_seconds=900, timer_reason="invoice")
    assert check(db, "set_timer", args).deny is None
    assert check(db, "set_timer", {**args, "delay_seconds": 0}).deny == "R0"
    db.execute("INSERT INTO timers(work_order,due_at,reason) VALUES ('wo','later','invoice')")
    assert check(db, "set_timer", args).deny == "R0"


def test_tenant_updates_quote_only_the_recipient(order_context):
    db = order_context
    db.execute("UPDATE work_orders SET state='DISPATCHED'")
    db.execute("UPDATE inputs SET sender_id='t' WHERE id=1")
    db.execute("""
        INSERT INTO inputs(sha256,raw_path,source,received_at,work_order,sender_id)
        VALUES ('linked','path','mail','now','wo','another')
    """)
    update = {**MESSAGE, "template": "update"}
    assert check(db, "message", {**update, "handles": ["$T1"]}).deny is None
    assert check(db, "message", {**update, "handles": ["$T2"]}).deny == "R1"


def test_payment_already_approved_before_resume_can_close(order_context):
    db = order_context
    state(db, "PENDING_PAYMENT")
    db.execute("INSERT INTO payments VALUES ('p','invoice',38000,'approved')")
    add_outbound(db, "create_pending_payment", PAY,
                 when=NOW - timedelta(seconds=Limits.load().invoice_review_seconds))
    for template, recipient in (("vendor_confirmation", "v"), ("tenant_confirmation", "t")):
        add_outbound(db, "message", {"template": template, "recipient_id": recipient})
    assert check(db, "close_work_order", {"work_order": "wo"}).deny is None
