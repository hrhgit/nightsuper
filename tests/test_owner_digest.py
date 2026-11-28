import json
from datetime import timedelta

import pytest

from fake_llm import FakeModel
from nightsuper.policy import quiet_release
from test_filed_mail import filed_reading, mail
from test_scenarios import reader
from test_stop import close, setup_run


async def test_digest_reaches_only_owner_after_quiet_hours_and_is_reported_once(tmp_path, monkeypatch):
    reading = filed_reading(request_kind="summary_only", decision="renewal")
    runner = setup_run(tmp_path, FakeModel(reader("other", category="unknown"),
                                           checks={"filed_reader": [reading]}))
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda message, recipient: sent.append((message, recipient)))
    try:
        await runner._intake(mail("Can you renew the courtyard upkeep agreement?"), ".eml", "email")
        assert runner._queue_digest() and not runner._queue_digest()
        due = runner.outbox.next_due()
        assert due == quiet_release(runner.clock.now + runner.outbox.hold, runner.limits)
        assert due > runner.clock.now + runner.outbox.hold
        await runner._release_due()
        assert sent == []
        runner.clock.now = due
        await runner._release_due()
        (message, recipient), = sent
        assert recipient == runner.owner.email and recipient.endswith(".test")
        assert "approve the renewal" in message.get_content()
        assert "Draft waiting in the monitor." not in message.get_content()
        assert not runner._queue_digest()
    finally:
        close(runner)


async def test_closure_combines_pending_digest_and_respects_owner_capacity(tmp_path, monkeypatch):
    runner = setup_run(tmp_path, FakeModel(reader("other", category="unknown"),
                                           checks={"filed_reader": [filed_reading()]}))
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda message, recipient: sent.append((message, recipient)))
    try:
        runner.clock.now += timedelta(hours=10)
        order_id = runner._open("2A", "plumbing", "non_emergency")
        await runner._intake(mail("A courtyard update."), ".eml", "email")
        # Fixture the workflow and release policy for the already-approved closure.
        runner.db.execute("UPDATE work_orders SET state='PENDING_PAYMENT' WHERE id=?", (order_id,))
        monkeypatch.setattr(runner, "_release_policy", _approved)
        prior = runner.clock.now - timedelta(minutes=25)
        for index in range(runner.limits.hourly_mail_cap):
            runner.db.execute("INSERT INTO outbox VALUES (?,NULL,'system_mail',?,?,'sent')",
                              (f"fixture-{index}", json.dumps({"recipient_id": runner.owner.id}), prior.isoformat()))
        runner.outbox.queue(runner.clock.now, order_id, "close_work_order", {})
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        assert not sent and not runner._queue_digest()
        runner.clock.now = runner.outbox.next_due()
        assert runner.clock.now == prior + timedelta(hours=1)
        await runner._release_due()
        (message, recipient), = sent
        assert message["Subject"] == f"Closed {order_id}" and recipient == runner.owner.email
        assert "Filed mail" in message.get_content()
        assert not runner._queue_digest()
    finally:
        close(runner)


async def _approved(*args):
    return None


async def test_failed_digest_does_not_reschedule_itself_forever(tmp_path, monkeypatch):
    runner = setup_run(tmp_path, FakeModel(reader("other", category="unknown"),
                                           checks={"filed_reader": [filed_reading()]}))

    async def rejected(*args):
        raise ValueError("Fixture pre-send failure")

    monkeypatch.setattr(runner, "_send", rejected)
    try:
        await runner._intake(mail("A new courtyard update."), ".eml", "email")
        assert runner._queue_digest()
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        assert runner.db.execute("SELECT status FROM outbox").fetchone()[0] == "failed"
        assert not runner._queue_digest()
    finally:
        close(runner)


async def test_later_digest_repeats_only_unconfirmed_entries(tmp_path, monkeypatch):
    runner = setup_run(tmp_path, FakeModel(reader("other"), reader("other"), reader("other"),
                                           checks={"filed_reader": [filed_reading()] * 3}))
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda msg, _: sent.append(msg.get_content()))
    try:
        await runner._intake(mail("A courtyard update."), ".eml", "email")
        assert runner._queue_digest()
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        await runner._intake(mail("A basement update."), ".eml", "email")
        assert runner._queue_digest()
        runner.db.execute("UPDATE outbox SET status='failed' WHERE status='queued'")
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.outbox.queue(runner.clock.now, order, "close_work_order", {})
        runner.db.execute("UPDATE outbox SET status='in_doubt' WHERE status='queued'")
        assert not runner._queue_digest()
        await runner._intake(mail("A hallway update."), ".eml", "email")
        assert runner._queue_digest()
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        first, second = sent
        handles = [json.loads(row[0])["handle"] for row in runner.db.execute(
            "SELECT data FROM events WHERE kind='triage' ORDER BY id")]
        assert handles[0] in first and handles[0] not in second
        assert all(handle in second for handle in handles[1:])
        assert not runner._queue_digest()
    finally:
        close(runner)


async def test_owner_hourly_limit_is_shared_by_notices_and_plain_closure(tmp_path, monkeypatch):
    runner = setup_run(tmp_path, FakeModel())
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda message, address: sent.append((message, address)))
    monkeypatch.setattr(runner, "_release_policy", _approved)
    try:
        runner.limits.hourly_mail_cap = 1
        runner.clock.now += timedelta(hours=10)
        original = runner.clock.now
        order = runner._open("2A", "plumbing", "non_emergency")
        other = runner._open("2B", "electrical", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='PENDING_PAYMENT' WHERE id=?", (other,))
        runner._owner_mail(order, "New work", "Please review.")
        runner.outbox.queue(original, other, "close_work_order", {})
        runner._owner_mail(None, "Intake update", "Please check the monitor.")
        for expected in ("New work", f"Closed {other}", "Intake update"):
            due = runner.outbox.next_due()
            runner.clock.now = due
            await runner._release_due()
            assert [item[0]["Subject"] for item in sent][-1] == expected
            assert len(sent) == 1 + (due - original) // timedelta(hours=1)
            assert sent[-1][1] == runner.owner.email
    finally:
        close(runner)


@pytest.mark.parametrize("prior_status", ["failed", "in_doubt"])
@pytest.mark.parametrize("fresh_count", [0, 1, 2])
async def test_closure_and_standalone_use_same_digest_retry_rule(tmp_path, monkeypatch, prior_status, fresh_count):
    runner = setup_run(tmp_path, FakeModel(*[reader("other")] * (fresh_count + 1),
                                           checks={"filed_reader": [filed_reading()] * (fresh_count + 1)}))
    monkeypatch.setattr(runner, "_release_policy", _approved)
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda msg, _: sent.append(msg.get_content()))
    try:
        runner.clock.now += timedelta(hours=10)
        await runner._intake(mail("An update on the garden."), ".eml", "email")
        assert runner._queue_digest()
        runner.db.execute("UPDATE outbox SET status=? WHERE status='queued'", (prior_status,))
        assert not runner._queue_digest()
        for index in range(fresh_count):
            await runner._intake(mail(f"An update on the garden shed, version {index}."), ".eml", "email")
        order = runner._open("2A", "plumbing", "non_emergency")
        runner.db.execute("UPDATE work_orders SET state='PENDING_PAYMENT' WHERE id=?", (order,))
        runner.outbox.queue(runner.clock.now, order, "close_work_order", {})
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        body, = sent
        assert ("Filed mail" in body) == bool(fresh_count)
        if fresh_count:
            assert all(f"$T{i} ·" in body for i in range(1, fresh_count + 2))
        assert not runner._queue_digest()
    finally:
        close(runner)


@pytest.mark.parametrize("bank_status", ["pending", "approved", "unavailable"])
async def test_closure_and_monitor_use_authoritative_payment_status(tmp_path, monkeypatch, bank_status):
    from nightsuper import monitor

    runner = setup_run(tmp_path, FakeModel())
    runner.audit("run_started")
    runner.checkpoint()
    order = runner._open("2A", "plumbing", "non_emergency")
    runner.db.execute("UPDATE work_orders SET state='PENDING_PAYMENT' WHERE id=?", (order,))
    reporter = runner.db.execute("""
        INSERT INTO inputs(sha256,raw_path,source,received_at) VALUES('hash','input','email:rapidflow',?)
        RETURNING id
    """, (runner.clock.now.isoformat(),)).fetchone()[0]
    runner.db.execute("INSERT INTO invoices VALUES ('invoice',?,?,'rapidflow',18000,NULL,NULL,'pending',NULL)",
                      (order, reporter))
    runner.db.execute("INSERT INTO payments VALUES ('payment','invoice',18000,'pending')")
    runner.audit("owner_action_required", work_order=order, action="approval", payment_id="payment")
    runner.db.commit()
    queried = []

    class Bank:
        def payment_statuses(self, identifiers):
            queried.append(tuple(identifiers))
            if bank_status == "unavailable":
                raise OSError("Bank fixture is unavailable")
            return {"payment": bank_status}

    monkeypatch.setattr(monitor, "BankAdapter", Bank, raising=False)
    runner.bank = Bank()
    monkeypatch.setattr(runner, "_release_policy", _approved)
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda msg, _: sent.append(msg.get_content()))
    try:
        selection = (runner.audit.run_id, tmp_path / "trace.jsonl", tmp_path / "state.sqlite3", True)
        (visible,) = monitor.projection(selection)["orders"]
        assert bool(visible["payments"]) == (bank_status == "pending")
        runner.outbox.queue(runner.clock.now, order, "close_work_order", {})
        runner.clock.now = runner.outbox.next_due()
        await runner._release_due()
        (body,) = sent
        assert ("pending your approval" in body) == (bank_status == "pending")
        assert ("was approved" in body) == (bank_status == "approved")
        assert ("Owner actions required: 0." in body) == (bank_status == "approved")
        assert ("could not be verified" in body) == (bank_status == "unavailable")
        assert queried == [("payment",), ("payment",)]
        stored = runner.db.execute("SELECT status FROM payments").fetchone()[0]
        assert stored == ("approved" if bank_status == "approved" else "pending")
    finally:
        close(runner)
