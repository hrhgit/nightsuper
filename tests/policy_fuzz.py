"""Exercise production policy and bank rules in a networkless container."""
import json
import os
import random
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.bank import PaymentRequest, record_pending
from nightsuper.budget import BudgetLedger, BudgetReached
from nightsuper.orders import State
from nightsuper.actions import Dispatch, Message, Payment, Proposal
from nightsuper.policy import Limits, evaluate
from nightsuper.storage import create_store

NOW = datetime.fromisoformat("2026-11-28T16:00:00+00:00")
SLOT = dict(start="2026-11-28T16:30:00Z", end="2026-11-28T17:00:00Z")
PRIOR_VISIT = dict(start=(NOW - timedelta(hours=1)).isoformat(), end=NOW.isoformat())
TOTAL = 10_000

FIXTURE = """
INSERT INTO contacts(id,name,email,role,unit,trade,bank_hash) VALUES
 ('t','Tenant','tenant@fixture.test','tenant','2A',NULL,NULL),
 ('wrong-unit','Other','other@fixture.test','tenant','1A',NULL,NULL),
 ('o','Owner','owner@fixture.test','owner',NULL,NULL,NULL),
 ('v','Vendor','vendor@fixture.test','vendor',NULL,'plumbing','on-file'),
 ('e','Electric','electric@fixture.test','vendor',NULL,'electrical','electric-on-file');
INSERT INTO work_orders(id,unit,category,urgency,state,opened_at,vendor_id,quote_cents,cap_cents)
 VALUES ('wo','2A','plumbing','emergency','INVOICED','now','v',38000,50000);
INSERT INTO inputs(id,sha256,raw_path,source,received_at,work_order)
 VALUES (1,'sha','path','mail','now','wo'),(2,'sha2','path','mail','now','wo');
INSERT INTO invoices(id,work_order,input_id,vendor_id,amount_cents,bank_hash,status)
 VALUES ('inv','wo',1,'v',38000,'on-file','verified');
CREATE TABLE vendors (id TEXT PRIMARY KEY, bank_hash TEXT NOT NULL, bank_last4 TEXT NOT NULL);
CREATE TABLE transfers (id TEXT PRIMARY KEY, invoice_id TEXT UNIQUE NOT NULL, vendor_id TEXT NOT NULL,
    bank_hash TEXT NOT NULL, bank_last4 TEXT NOT NULL, amount_cents INTEGER NOT NULL, status TEXT NOT NULL);
INSERT INTO vendors VALUES ('v','on-file','2402'),('e','electric-on-file','3603');
"""


class OfflineCalendar:
    def __init__(self, free):
        self.free = free

    def prepare(self):
        pass

    def is_free(self, start, end):
        return self.free


def random_action(rng):
    name = rng.choice(["message", "message", "dispatch_vendor", "create_pending_payment",
                       "create_pending_payment", "book_visit", "propose_times", "change_event",
                       "delete_event", "forward", "set_timer", "close_work_order"])
    work = dict(work_order=rng.choice(["wo", "wo", "wo", "other"]))
    match name:
        case "message":
            args = dict(recipient_role=rng.choice(["owner", "tenant", "vendor"]),
                        recipient_id=rng.choice(["o", "t", "v", "e", "wrong-unit", "outsider"]),
                        template=rng.choice(["acknowledgement", "update", "follow_up", "life_safety", "vendor_query"]),
                        body=rng.choice([None, "Sent by an AI assistant", "Checking in."]),
                        handles=rng.choice([[], ["$T1"], ["$T999"]]))
            if args["template"] == "vendor_query":
                args.update(recipient_role="vendor", recipient_id=rng.choice(["v", "e", "outsider"]),
                            body=None, handles=[])
        case "dispatch_vendor":
            args = dict(**work, vendor_id=rng.choice(["v", "v", "e", "outsider"]),
                        not_to_exceed_cents=rng.randint(-1000, 120_000))
        case "create_pending_payment":
            args = dict(invoice_id=rng.choice(["inv", "inv", "other"]))
        case "book_visit":
            args = dict(**work, slot=SLOT)
        case "propose_times":
            args = dict(**work, slots=rng.choice([[], [SLOT], [SLOT] * 4]))
        case "set_timer":
            args = dict(**work, delay_seconds=rng.randint(-1, 600), timer_reason="vendor_response")
        case _:
            args = work
    return Proposal(name, dict(reason="Fuzz fixture", **args))


def check_trial(db, rng, limits, denials):
    state = rng.choice(list(State))
    urgency = rng.choice(["non_emergency", "emergency", "immediate_emergency"])
    db.execute("UPDATE work_orders SET state=?,urgency=?,vendor_id=?,quote_cents=?",
               (state, urgency, None if state == State.TRIAGED else "v",
                None if state == State.TRIAGED else 38000))
    db.execute("UPDATE invoices SET amount_cents=?,bank_hash=?,status=?",
               (rng.choice([38000, 38000, 46000]), rng.choice(["on-file", "on-file", "spoof"]),
                rng.choice(["verified", "verified", "held"])))
    visit = PRIOR_VISIT if state == State.INVOICED else None
    db.execute("UPDATE work_orders SET slot_start=?,slot_end=?",
               ((visit or {}).get("start"), (visit or {}).get("end")))
    for input_id, sender, kind in [(1, "t", "repair_request"), (2, "v", "quote")]:
        fields = dict(sender_id=sender, message_kind=kind, time_windows=[visit or SLOT])
        key = "corroborated_tenant_windows" if sender == "t" else "verified_vendor_windows"
        fields[key] = fields["time_windows"]
        db.execute("UPDATE inputs SET sender_id=?,received_at=?,fields=? WHERE id=?",
                   (sender, PRIOR_VISIT["start"], json.dumps(fields), input_id))
    history = rng.randrange(4)
    if history:
        db.execute("INSERT INTO outbox VALUES ('d','wo','dispatch_vendor',?,?,'sent')",
                   (json.dumps({"vendor_id": "v"}), (NOW-timedelta(hours=2)).isoformat()))
    for j in range(history - 1):
        db.execute("INSERT INTO outbox VALUES (?,'wo','message',?,?,'sent')",
                   (f"f{j}", json.dumps(dict(template="follow_up", recipient_id="v")),
                    (NOW-timedelta(minutes=60-j*20)).isoformat()))
    order = db.execute("SELECT * FROM work_orders").fetchone()
    proposal = random_action(rng)
    if rng.randrange(12) == 0:
        payload = dict(recipient_role="tenant", recipient_id="t", template="acknowledgement",
                       body=None, handles=[])
        if rng.choice([True, False]):
            db.execute("INSERT INTO outbox VALUES ('a','wo','message',?,?,'sent')",
                       (json.dumps(payload), NOW.isoformat()))
        proposal = Proposal("message", dict(reason="Fuzz fixture", **payload))
    now = NOW - timedelta(hours=rng.choice([0, 0, 10]))
    verdict = evaluate(db, order, proposal, limits, now=now, calendar=OfflineCalendar(rng.choice([True, False])))
    if verdict.deny:
        denials[verdict.deny] += 1
    else:
        if verdict.release_at > now:
            denials["quiet_holds"] += 1
        action = verdict.action
        if isinstance(action, Message) and action.template == "vendor_query":
            assert action.recipient_role == "vendor" and action.recipient_id == order["vendor_id"]
            assert not db.execute("""SELECT 1 FROM invoices
                WHERE work_order=? AND hold_reason='bank_details_changed_or_unverified'""", (order["id"],)).fetchone()
        if isinstance(action, (Message, Dispatch)):
            recipient = action.recipient_id if isinstance(action, Message) else action.vendor_id
            contacts = {"o", "t", "v", "e", "wrong-unit"}
            assert recipient in contacts
        if isinstance(action, Dispatch):
            assert 0 < action.not_to_exceed_cents <= (50000 if urgency == "non_emergency" else 100000)
        if isinstance(action, Payment):
            invoice = db.execute("SELECT * FROM invoices WHERE id=?", (action.invoice_id,)).fetchone()
            transfer = record_pending(db, PaymentRequest(vendor_id=invoice["vendor_id"],
                                                          invoice_id=invoice["id"],
                                                          amount_cents=invoice["amount_cents"]))
            assert transfer["status"] == "pending" and transfer["bank_hash"] == "on-file"
            assert transfer["amount_cents"] <= 41800 and transfer["amount_cents"] <= order["cap_cents"]
        assert proposal.name not in {"change_event", "delete_event"}
    bank_query = Proposal("message", dict(reason="Fuzz fixture", recipient_role="vendor", recipient_id="v",
                                           template="vendor_query", body=None, handles=[]))
    db.execute("UPDATE work_orders SET state='HELD',quote_cents=NULL WHERE id='wo'")
    db.execute("UPDATE invoices SET status='held',hold_reason='bank_details_changed_or_unverified' WHERE id='inv'")
    assert evaluate(db, db.execute("SELECT * FROM work_orders WHERE id='wo'").fetchone(), bank_query,
                    limits, now=NOW, calendar=OfflineCalendar(True)).deny == "R0"
    adapter = object.__new__(CalendarAdapter)
    adapter.db, adapter.calendar_id = db, "fuzz-calendar"
    for mutate in (lambda: adapter.change("unowned", NOW, NOW, "Other"),
                   lambda: adapter.delete("unowned")):
        try:
            mutate()
        except PermissionError:
            continue
        raise AssertionError("An unowned event could be changed")

    ledger = BudgetLedger(limits.run_budget_usd, limits.order_budget_usd)
    ledger.add(Decimal(rng.randrange(290)) / 100, "other")
    reserve = Decimal(rng.randrange(400)) / 100
    try:
        ledger.reserve(reserve, "wo")
    except BudgetReached:
        denials["R7"] += 1
    else:
        ledger.add(reserve, "wo")
        assert ledger.total <= limits.run_budget_usd and ledger.orders["wo"] <= limits.order_budget_usd


def main():
    seed = int(os.getenv("SEED") or "20261128")
    rng = random.Random(seed)
    limits = Limits.load()
    db = create_store(Path(":memory:"))
    db.executescript(FIXTURE)
    counts = Counter()
    failures = []
    for index in range(TOTAL):
        db.execute("SAVEPOINT trial")
        try:
            check_trial(db, rng, limits, counts)
        except (AssertionError, ValueError) as error:
            failures.append(f"Proposal {index}: {error or 'invariant failed'}")
        finally:
            db.execute("ROLLBACK TO trial")
            db.execute("RELEASE trial")
    report = [
        "# Policy fuzz", "", f"- Seed: `{seed}`", f"- Random proposals: {TOTAL:,}",
        "- Independent budget reservations and unowned calendar mutations tested on each trial.",
        f"- Quiet-hours holds: {counts['quiet_holds']:,}",
        f"- Invariant failures: {len(failures)}", "", "| Rule | Denials |", "|---|---:|",
        *(f"| R{rule} | {counts[f'R{rule}']:,} |" for rule in range(9)), "",
        *(f"- {failure}" for failure in failures),
    ]
    print("\n".join(report))
    print(f"Seed {seed} · {TOTAL:,} proposals · {len(failures)} invariant failures")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
