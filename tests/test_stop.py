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
from scripted_planner import ScriptedPlanner, dispatch
from test_s1 import CHOICES, READINGS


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
    first_dispatch, ack = CHOICES[1:3]
    # Pause on the acknowledgement only, after the first dispatch is already sent.
    class PausingPlanner(ScriptedPlanner):
        async def request(self, role, **params):
            value = await super().request(role, **params)
            if role == "planner" and self.plans == 2:
                runner.hold_wall_seconds = 20
                held.set()
            return value

    held = asyncio.Event()
    runner = setup_run(tmp_path, PausingPlanner(READINGS[:1], [first_dispatch, ack]))
    run_id = runner.audit.run_id
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            task, port = await start(runner)
            await held.wait()
            result = await stop(client, port)
            assert await task == "stopped"
        old_ids = set(result["voided"])
        assert old_ids and runner.db.execute("SELECT state FROM work_orders").fetchone()[0] == "STOPPED"
        assert not any(run_id.encode() in raw for _, raw in runner.mail.inbox("tenant-2a@maple-street.test"))
    finally:
        close(runner)

    # The first dispatch is history. Replan its unsent acknowledgement and finish.
    remaining = list(CHOICES[2:])
    resumed = setup_run(tmp_path, ScriptedPlanner(READINGS[1:], remaining),
                        run_id=run_id, resume=True)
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
        runner.outbox.queue(runner.clock.now, first, "message", {})
        runner.outbox.queue(runner.clock.now, second, "message", {})
        runner._stop_for_budget(BudgetReached("Order R7", first))
        assert runner.orders.get(first)["state"] == "ESCALATED"
        assert runner.orders.get(second)["state"] == "TRIAGED"
        assert not runner.budget_stop
        status = runner.db.execute(
            "SELECT status FROM outbox WHERE action='message' ORDER BY rowid"
        ).fetchall()
        assert [row["status"] for row in status] == ["voided", "queued"]
        runner._stop_for_budget(BudgetReached("Run R7"))
        assert runner.orders.get(second)["state"] == "ESCALATED"
        assert runner.budget_stop
    finally:
        close(runner)
