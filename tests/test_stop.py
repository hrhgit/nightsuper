import asyncio
import json
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from nightsuper.adapters.bank import BankAdapter
from nightsuper.adapters.calendar import CalendarAdapter
from nightsuper.adapters.mail import Mailpit
from nightsuper.audit import Audit
from nightsuper.control import serve_run
from nightsuper.policy import Limits
from nightsuper.runner import Runner
from nightsuper.storage import connect, create_store, restore_runtime
from nightsuper.world import Property, Script, SimClock, load_scenario, read_yaml
from scripted_planner import ScriptedPlanner
from test_s1 import READINGS


class SlowModel:
    def __init__(self):
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def request(self, role, **params):
        async def wait():
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()
        return await asyncio.create_task(wait(), name="nightsuper:claude:fixture")


def setup_run(folder, model, *, wall=0, run_id=None, resume=False):
    folder.mkdir(exist_ok=True)
    run_id = run_id or uuid4().hex[:12]
    property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
    scenario = load_scenario(Path("scenarios"), "S1", property_)
    clock = SimClock(scenario.starts_at)
    path = folder / "state.sqlite3"
    db = connect(path) if resume else create_store(path)
    audit = Audit(db, clock, folder / "trace.jsonl", run_id, resume=resume)
    calendar = CalendarAdapter(db, f"test-{run_id}")
    runner = Runner(db=db, clock=clock, script=Script(scenario, clock), property_=property_,
                    mail=Mailpit(), calendar=calendar, bank=BankAdapter(), model=model, audit=audit,
                    limits=Limits.load(), hold_seconds=20, hold_wall_seconds=wall,
                    drop=folder / "inbox", raw=folder / "raw")
    return runner


def close(runner):
    runner.audit.close()
    runner.calendar.close()
    runner.db.close()


async def start(runner):
    ready = asyncio.get_running_loop().create_future()
    run = asyncio.create_task(serve_run(runner, port=0, ready=ready))
    return run, await ready


async def stop(client, port):
    result = await client.post(f"http://127.0.0.1:{port}/stop")
    result.raise_for_status()
    return result.json()


@pytest.mark.integration
async def test_stop_latency_and_cancel_model_request(tmp_path, capsys):
    durations = []
    async with httpx.AsyncClient(trust_env=False) as client:
        for number in range(20):
            model = SlowModel()
            runner = setup_run(tmp_path / str(number), model)
            try:
                task, port = await start(runner)
                await model.started.wait()
                result = await stop(client, port)
                assert await task == "stopped"
                assert model.cancelled.is_set()
                assert restore_runtime(runner.db)["status"] == "stopped"
                assert "nightsuper:claude:fixture" in result["cancelled"]
                durations.append(result["cancel_ms"])
            finally:
                close(runner)
    capsys.readouterr()
    with capsys.disabled():
        print(f"Stop request to cancellation, {len(durations)} trials: "
              f"median {median(durations):.3f} ms, max {max(durations):.3f} ms")


@pytest.mark.integration
async def test_stop_voids_held_mail_and_resume_keeps_sent_mail_once(tmp_path):
    held = asyncio.Event()
    runner = setup_run(tmp_path, ScriptedPlanner(READINGS[:1]))
    record = runner.outbox.record

    def pause_before_release(kind, **data):
        record(kind, **data)
        if kind == "outbox_queued" and data["action"] == "message" and runner.orders.get(data["work_order"])["state"] == "DISPATCHED":
            runner.hold_wall_seconds = 20
            held.set()

    runner.outbox.record = pause_before_release
    run_id = runner.audit.run_id
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            task, port = await start(runner)
            await held.wait()
            result = await stop(client, port)
            assert await task == "stopped"
        old_ids = set(result["voided"])
        assert old_ids and runner.db.execute("SELECT state FROM work_orders").fetchone()[0] == "STOPPED"
        existing = [raw for _, raw in runner.mail.inbox("tenant-2a@maple-street.test")
                    if run_id.encode() in raw]
        assert len(existing) == 1 and b"We received the repair report" in existing[0]
    finally:
        close(runner)

    resumed = setup_run(tmp_path, ScriptedPlanner(READINGS[1:]), run_id=run_id, resume=True)
    try:
        saved = restore_runtime(resumed.db)
        resumed.resume(saved)
        assert await serve_run(resumed, port=0) == "complete"
        rows = [json.loads(line) for line in (tmp_path / "trace.jsonl").read_text().splitlines()]
        sends = [row for row in rows if row["step"] == "tool_result" and "to" in row.get("result", {})]
        assert len(sends) == 9
        assert old_ids.isdisjoint(row["idempotency_key"] for row in sends)
        tenant = [raw for _, raw in resumed.mail.inbox("tenant-2a@maple-street.test")
                  if run_id.encode() in raw]
        assert len(tenant) == 2
        assert sum(b"We received the repair report" in raw for raw in tenant) == 1
        assert [row["step"] for row in rows if row["step"] in {"STOP", "RESUME"}] == ["STOP", "RESUME"]
    finally:
        close(resumed)


def test_r7_budget_stops_only_the_exhausted_order_before_run_cap(tmp_path):
    from nightsuper.budget import BudgetReached

    runner = setup_run(tmp_path, object())
    try:
        first, second = [runner._open(runner.property.contact(contact).unit, "plumbing", "non_emergency")
                         for contact in ("tenant-1a", "tenant-2a")]
        runner.outbox.queue(runner.clock.now, first, "message",
                            dict(template="acknowledgement", recipient_id="tenant-1a"))
        runner.outbox.queue(runner.clock.now, second, "message",
                            dict(template="acknowledgement", recipient_id="tenant-2a"))
        runner._stop_for_budget(BudgetReached("Order R7", first))
        assert runner.orders.get(first)["state"] == runner.orders.get(second)["state"] == "TRIAGED"
        assert runner.budget_orders == {first}
        assert not runner.budget_stop
        status = runner.db.execute(
            "SELECT status FROM outbox WHERE action='message' ORDER BY rowid"
        ).fetchall()
        assert [row["status"] for row in status] == ["queued", "queued"]
        runner._stop_for_budget(BudgetReached("Run R7"))
        assert runner.orders.get(second)["state"] == "TRIAGED"
        assert runner.db.execute("SELECT status FROM outbox WHERE work_order=? AND action='message'",
                                 (second,)).fetchone()[0] == "queued"
        assert runner.budget_stop
    finally:
        close(runner)


class BlockedEffect:
    """A synchronous sandbox service whose request can outlive the caller."""

    def __init__(self, loop, accepted):
        from threading import Event

        self.loop = loop
        self.started = asyncio.Event()
        self.unblock = Event()
        self.accepted = accepted
        self.calls = []
        self.lookup_fails = False

    def write(self, key, receipt=True):
        if not self.calls:
            self.loop.call_soon_threadsafe(self.started.set)
            self.unblock.wait(2)
        self.calls.append(key)
        return receipt

    def lookup(self, key, receipt=True):
        if self.lookup_fails:
            raise OSError("Fixture service unavailable")
        return receipt if self.accepted and key in self.calls else None


@pytest.mark.integration
@pytest.mark.parametrize(("service", "outcome"), [
    (service, outcome) for service in ("mail", "calendar", "bank")
    for outcome in ("accepted", "absent", "unavailable")
] + [("bank", "approved")])
async def test_blocked_release_stop_latency_and_settlement(tmp_path, service, outcome, monkeypatch):
    from datetime import timedelta
    from time import perf_counter

    from nightsuper.confirmation import message_id
    from nightsuper.policy import Verdict

    import nightsuper.runner as runner_module

    runner = setup_run(tmp_path, object())
    effect = BlockedEffect(asyncio.get_running_loop(), outcome in {"accepted", "approved"})
    effect.lookup_fails = outcome == "unavailable"
    runner.clock._scheduled.clear()
    runner.script.sent = lambda *args, **kwargs: None
    order = runner._open("2A", "plumbing", "non_emergency")
    runner.dirty.clear()
    monkeypatch.setattr(runner, "_poll_world", lambda: asyncio.sleep(0))
    monkeypatch.setattr(runner_module, "evaluate",
                        lambda *args, **kwargs: Verdict(None, (), release_at=kwargs["now"]))
    runner.mail.send = lambda message, recipient: effect.write(message["Message-ID"])
    runner.mail.has_message = lambda key, **participants: bool(effect.lookup(key))
    if service == "mail":
        action = "dispatch_vendor"
        payload = dict(vendor_id="rapidflow", not_to_exceed_cents=50000)
    elif service == "calendar":
        runner.orders.transition(order, "DISPATCHED")
        starts = runner.clock.now + timedelta(hours=8)
        end = starts + timedelta(hours=1)
        action = "book_visit"
        payload = dict(slot=dict(start=starts.isoformat(), end=end.isoformat()))
        runner.calendar.create = runner.calendar.put_event = lambda uid, *args, **kwargs: effect.write(uid)
        runner.calendar.matches_event = lambda uid, *args: bool(effect.lookup(uid))
    else:
        action = "create_pending_payment"
        payload = dict(invoice_id="fixture-invoice")
        with runner.db:
            runner.db.execute("""UPDATE work_orders SET state='INVOICED', vendor_id='rapidflow',
                quote_cents=9800, cap_cents=50000 WHERE id=?""", (order,))
            runner.db.execute("""INSERT INTO inputs
                (id,sha256,raw_path,source,received_at,work_order)
                VALUES (1,'fixture','unused','fixture',?,?)""", (runner.clock.now.isoformat(), order))
            runner.db.execute("""INSERT INTO invoices
                SELECT ?,?,1,id,9800,bank_hash,bank_last4,'verified',NULL
                FROM contacts WHERE id='rapidflow'""", (payload["invoice_id"], order))
        receipt = dict(id="fixture-transfer", status="pending", amount_cents=9800,
                       bank_hash=runner.property.contact("rapidflow").bank_hash)
        runner.bank.create_pending = lambda *args, **kwargs: effect.write(
            kwargs.get("idempotency_key", args[1]), receipt)
        settled_receipt = dict(receipt, status="approved") if outcome == "approved" else receipt
        runner.bank.find_payment = lambda key: effect.lookup(key, settled_receipt)

    key = runner.outbox.queue(runner.clock.now, order, action, payload)
    runner.clock.now += runner.outbox.hold
    decisions = []

    async def decide(identifier):
        decisions.append(identifier)
        if outcome == "absent" and len(decisions) == 1:
            runner.outbox.queue(runner.clock.now, identifier, action, payload)

    monkeypatch.setattr(runner, "_plan_order", decide)

    def status():
        return runner.db.execute("SELECT status FROM outbox WHERE id=?", (key,)).fetchone()[0]

    try:
        task, port = await start(runner)
        began = perf_counter()
        await effect.started.wait()
        async with httpx.AsyncClient(trust_env=False) as client:
            await stop(client, port)
        elapsed = perf_counter() - began
        print(f"Blocked {service} ({outcome}): Stop returned in {elapsed * 1000:.1f} ms")
        assert elapsed < 1
        assert await task == "stopped"
        assert status() == "in_doubt"
        assert not effect.calls
        effect.unblock.set()
        runner.resume(restore_runtime(runner.db))
        if outcome == "unavailable":
            await runner.run()
            assert status() == "in_doubt"
            assert runner.orders.get(order)["state"] == "ESCALATED"
            assert not decisions
            reason, = [json.loads(row[0])["reason_code"] for row in runner.db.execute(
                "SELECT data FROM events WHERE kind='owner_action_required'")]
            assert reason == "release_unconfirmed"
        else:
            from nightsuper.runner import RunIncomplete

            with pytest.raises(RunIncomplete):
                await runner.run()
            assert status() == ("voided" if outcome == "absent" else "sent")
            assert decisions
        assert len(set(effect.calls)) == len(effect.calls) == (2 if outcome == "absent" else 1)
        if service == "mail":
            assert effect.calls[0] == message_id(key)
        if outcome in {"accepted", "approved"}:
            assert runner.orders.get(order)["state"] == {
                "mail": "DISPATCHED", "calendar": "SCHEDULED", "bank": "PENDING_PAYMENT",
            }[service]
        settled = runner.db.execute("SELECT data FROM events WHERE kind='outbox_settled'").fetchone()
        assert json.loads(settled[0])["outcome"] == ("accepted" if outcome == "approved" else outcome)
        if outcome == "approved":
            assert runner.db.execute("SELECT status FROM payments").fetchone()[0] == "approved"
            assert "was approved" in runner._summary(runner.orders.get(order))
    finally:
        effect.unblock.set()
        close(runner)


@pytest.mark.integration
@pytest.mark.parametrize("service", ["inbox", "calendar"])
async def test_stalled_read_stop_latency(tmp_path, monkeypatch, service):
    from threading import Event
    from time import perf_counter

    runner = setup_run(tmp_path, SlowModel())
    entered, unblock = Event(), Event()
    runner.clock._scheduled.clear()

    def stalled(*args, **kwargs):
        entered.set()
        unblock.wait(2.5)
        return []

    if service == "inbox":
        monkeypatch.setattr(runner.mail, "inbox", stalled)
    else:
        from datetime import timedelta
        from nightsuper.reader import Window

        monkeypatch.setattr(runner.mail, "inbox", lambda *_: [])
        identifier = runner._open("2A", "plumbing", "non_emergency")
        runner.orders.transition(identifier, "DISPATCHED")
        runner.dirty[identifier] = None
        window = Window(start=runner.clock.now + timedelta(days=1), end=runner.clock.now + timedelta(days=2))
        monkeypatch.setattr("nightsuper.facts.visit_windows", lambda *_: ([window], []))
        monkeypatch.setattr(runner.calendar, "prepare", lambda: None)
        monkeypatch.setattr(runner.calendar, "free_windows", stalled)
    started = perf_counter()
    try:
        task, port = await start(runner)
        assert await asyncio.to_thread(entered.wait, 3)
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            result = await stop(client, port)
        assert await task == "stopped"
        assert perf_counter() - started < 2
        assert result["cancel_ms"] < 2000
        print(f"Stalled {service} read: Stop answered in {(perf_counter() - started) * 1000:.1f} ms")
    finally:
        unblock.set()
        await runner.outbox.drain()
        close(runner)


async def test_budget_exhaustion_keeps_realtime_stop_window(tmp_path, monkeypatch):
    from datetime import datetime, timedelta

    from nightsuper.open_session import RealClock

    runner = setup_run(tmp_path, SlowModel())
    runner.realtime = runner.budget_stop = True
    midnight = datetime.fromisoformat("2026-12-03T00:00:00-08:00")
    runner.clock = RealClock(midnight)
    sent = []
    monkeypatch.setattr(runner.mail, "send", lambda message, recipient: sent.append(recipient))
    payload = dict(recipient_id=runner.owner.id, template="filed_digest", subject="Filed mail", text="One entry")
    digest = runner.outbox.queue(midnight, None, "system_mail", payload,
                                 release_at=midnight + timedelta(hours=8))
    try:
        task, port = await start(runner)
        async with httpx.AsyncClient(trust_env=False) as client:
            result = await stop(client, port)
        assert await task == "stopped"
        assert digest in result["voided"] and not sent
        assert runner.clock.now < midnight + timedelta(minutes=1)
    finally:
        close(runner)


@pytest.mark.parametrize("realtime", [False, True])
def test_resume_clock_retains_live_time_or_restores_simulation(tmp_path, realtime):
    from datetime import timedelta

    runner = setup_run(tmp_path, SlowModel())
    try:
        stopped_at = runner.clock.now
        start = stopped_at + timedelta(minutes=1)
        runner.stop(None, [], 0)
        saved = restore_runtime(runner.db)
        runner.clock.now = start + timedelta(hours=1)
        runner.realtime = realtime
        runner.resume(saved)
        assert (runner.clock.now > start) == realtime
    finally:
        close(runner)


@pytest.mark.parametrize("failure", [TimeoutError, httpx.ReadTimeout])
async def test_planning_timeout_keeps_order_resumable(tmp_path, monkeypatch, failure):
    runner = setup_run(tmp_path, SlowModel())
    runner.clock._scheduled.clear()
    monkeypatch.setattr(runner.mail, "inbox", lambda *_: ())
    order = runner._open("2A", "plumbing", "non_emergency")
    runner.dirty[order] = None

    async def stall(_):
        raise failure("Calendar read did not finish")

    monkeypatch.setattr(runner, "_advance_workflow", stall)
    try:
        assert await runner.run() == "stopped"
        saved = restore_runtime(runner.db)
        assert saved["status"] == "stopped"
        runner.resume(saved)
        assert order in runner.dirty
        assert runner.orders.get(order)["state"] != "ESCALATED"
    finally:
        close(runner)
