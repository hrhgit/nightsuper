"""Offline regressions for phase 7 vendor conflict queries."""
import json
from nightsuper.engine import Choose, next_step
from nightsuper.facts import resolve_facts
from nightsuper.orders import State
from nightsuper.policy import evaluate
from nightsuper.actions import Proposal
from fake_llm import FakeModel
from nightsuper.engine import message
from test_faults import install_fixtures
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
