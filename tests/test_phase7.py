"""Offline regressions for phase 7 vendor conflict queries."""
import json
from nightsuper.engine import Choose, next_step
from nightsuper.facts import resolve_facts
from nightsuper.orders import State
from nightsuper.policy import evaluate
from nightsuper.actions import Proposal
from fake_llm import FakeModel
from nightsuper.engine import message
from test_faults import events, install_fixtures
from test_phase6 import open_order
from test_stop import close, setup_run


def test_quote_over_cap_offers_vendor_query_before_owner_review(tmp_path):
    runner = setup_run(tmp_path, object())
    install_fixtures(runner)
    try:
        identifier = open_order(runner, "DISPATCHED")
        runner.db.execute("UPDATE work_orders SET quote_cents=60000 WHERE id=?", (identifier,))
        facts = resolve_facts(runner.db, runner.orders.get(identifier), runner.clock.now,
                              limits=runner.limits, hold=runner.outbox.hold)
        json.dumps(facts.choice_context("vendor_conflict", "conflicting_facts"))
        step = next_step(facts, State.DISPATCHED, runner.clock.now)
        assert isinstance(step, Choose)
        assert [option.action.arguments["template"] for option in step.options[:-1]] == ["vendor_query"]
    finally:
        close(runner)


def test_invoice_bank_details_never_offers_vendor_query(tmp_path):
    runner = setup_run(tmp_path, object())
    install_fixtures(runner)
    try:
        identifier = open_order(runner, "SCHEDULED")
        runner.db.execute("""INSERT INTO inputs
            (id, sha256, raw_path, source, received_at, sender_id, work_order, processed)
            VALUES (1, 'invoice-fixture', 'fixture', 'fixture', ?, 'rapidflow', ?, 1)""",
            (runner.clock.now.isoformat(), identifier))
        runner.db.execute("""INSERT INTO invoices
            VALUES (?, ?, ?, ?, ?, ?, ?, 'held', 'bank_details_changed_or_unverified')""",
            (f"{identifier}-I1", identifier, 1, "rapidflow", 9800, "changed", "0000"))
        with runner.db:
            runner.db.execute("UPDATE work_orders SET state='HELD' WHERE id=?", (identifier,))
        facts = resolve_facts(runner.db, runner.orders.get(identifier), runner.clock.now,
                              limits=runner.limits, hold=runner.outbox.hold)
        step = next_step(facts, State.HELD, runner.clock.now)
        assert step.__class__.__name__ == "Escalate"
        proposal = Proposal("message", dict(
            work_order=identifier, reason="fixture", recipient_role="vendor", recipient_id="rapidflow",
            template="vendor_query", body=None, handles=[], slot=None,
        ))
        verdict = evaluate(runner.db, runner.orders.get(identifier), proposal, runner.limits,
                           now=runner.clock.now, hold=runner.outbox.hold)
        assert verdict.deny == "R0"
    finally:
        close(runner)


async def test_written_body_is_stored_before_outbox_queue(tmp_path):
    model = FakeModel({"body": "We received the plumbing report and are coordinating a visit."},
                      checks={"body_check": [{"supported": True, "findings": []}]})
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    try:
        identifier = open_order(runner)
        await runner._apply_step(runner.orders.get(identifier),
                                 message("tenant", "tenant-2a", "acknowledgement"))
        payload = json.loads(runner.db.execute("SELECT payload FROM outbox").fetchone()[0])
        assert payload["body"].startswith("We received the plumbing report")
    finally:
        close(runner)


def _sent(runner, identifier, action, payload):
    key = runner.outbox.queue(runner.clock.now, identifier, action, payload)
    with runner.db:
        runner.db.execute("UPDATE outbox SET status='sent' WHERE id=?", (key,))


def test_writer_facts_count_contacts_for_the_recipient_only(tmp_path):
    runner = setup_run(tmp_path, object())
    install_fixtures(runner)
    try:
        identifier = open_order(runner, "DISPATCHED")
        _sent(runner, identifier, "system_mail", {
            "recipient_id": "owner", "template": "emergency_notice", "subject": "Emergency", "text": "x"})
        _sent(runner, identifier, "message", {
            "recipient_id": "tenant-2a", "recipient_role": "tenant", "template": "acknowledgement",
            "body": "Received", "handles": [], "slot": None})
        _sent(runner, identifier, "dispatch_vendor", {"vendor_id": "rapidflow", "not_to_exceed_cents": 50000})
        order = runner.orders.get(identifier)
        facts = runner._writer_facts(order, "follow_up", "rapidflow")
        assert facts["recipient_role"] == "vendor"
        assert facts["earlier_contact_count"] == 1
        assert len(facts["earlier_contact_times"]) == 1
        backup = runner._writer_facts(order, "dispatch", "northside", cap_cents=50000)
        assert backup["earlier_contact_count"] == 0 and backup["earlier_contact_times"] == []
        assert backup["amounts_cents"] == [50000]
        tenant_facts = runner._writer_facts(order, "acknowledgement", "tenant-2a")
        assert tenant_facts["recipient_role"] == "tenant"
        assert tenant_facts["earlier_contact_count"] == 1
        assert "not_to_exceed_cents" not in tenant_facts
        assert tenant_facts["amounts_cents"] == []
    finally:
        close(runner)


async def test_first_dispatch_checks_contact_claims_against_this_vendor_only(tmp_path):
    """S11b: the first dispatch said "Two earlier contact attempts have been made." """
    body = ("Emergency plumbing issue reported at 12 Maple St, Unit 2A. There is active water. "
            "Please dispatch a qualified plumber and authorize work up to $1,000. "
            "Two earlier contact attempts have been made.")
    model = FakeModel({"body": body}, checks={"body_check": [
        {"supported": False, "findings": ["earlier_contact_count is 0"]}]})
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    try:
        identifier = open_order(runner)
        with runner.db:
            runner.db.execute("UPDATE work_orders SET urgency='emergency' WHERE id=?", (identifier,))
        _sent(runner, identifier, "system_mail", {
            "recipient_id": "owner", "template": "emergency_notice", "subject": "Emergency", "text": "x"})
        _sent(runner, identifier, "message", {
            "recipient_id": "tenant-2a", "recipient_role": "tenant", "template": "acknowledgement",
            "body": "Received", "handles": [], "slot": None})
        await runner._apply_step(runner.orders.get(identifier), Proposal("dispatch_vendor", dict(
            work_order=identifier, reason="fixture", vendor_id="rapidflow", not_to_exceed_cents=100000)))
        writer, = [json.loads(params["content"]) for role, params in model.requests if role == "writer"]
        review, = [json.loads(params["content"]) for role, params in model.requests if role == "body_check"]
        assert writer["earlier_contact_count"] == 0 and writer["earlier_contact_times"] == []
        assert review["facts"]["earlier_contact_count"] == 0 and review["body"] == body
        payload = json.loads(runner.db.execute(
            "SELECT payload FROM outbox WHERE action='dispatch_vendor'").fetchone()[0])
        assert "earlier contact" not in payload["body"]
    finally:
        close(runner)


async def test_tenant_acknowledgement_never_carries_the_vendor_spending_limit(tmp_path):
    """S11b and S1: tenant acknowledgements authorised work up to $1,000."""
    body = ("We acknowledge the emergency plumbing issue involving active water at 12 Maple St, "
            "Unit 2A. Please proceed with the necessary work, up to a maximum of $1,000.")
    model = FakeModel({"body": body}, checks={"body_check": [{"supported": True, "findings": []}]})
    runner = setup_run(tmp_path, model)
    install_fixtures(runner)
    try:
        identifier = open_order(runner)
        await runner._apply_step(runner.orders.get(identifier),
                                 message("tenant", "tenant-2a", "acknowledgement"))
        writer, = [json.loads(params["content"]) for role, params in model.requests if role == "writer"]
        assert writer["recipient_role"] == "tenant" and writer["amounts_cents"] == []
        assert "not_to_exceed_cents" not in writer
        payload = json.loads(runner.db.execute("SELECT payload FROM outbox").fetchone()[0])
        assert "$" not in payload["body"]
        fallback, = events(runner, "body_fallback")
        assert fallback["checks"] == ["money"]
    finally:
        close(runner)
