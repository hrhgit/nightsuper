"""Exercise real engine transitions with randomized, in-memory maintenance runs."""
import asyncio
import os
import random
from collections import Counter
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from tempfile import TemporaryDirectory

from nightsuper.engine import Auto, Choose, Escalate, Wait, escalation, next_step, timer
from nightsuper.facts import resolve_facts
from nightsuper.orders import State, TERMINAL
from scripted_planner import ScriptedPlanner
from test_faults import events, install_fixtures
from test_scenarios import reader
from test_stop import close, setup_run


class ObservedRunner:
    def __init__(self, runner, counts):
        self.runner = runner
        self.counts = counts

    def check_step(self, order_id):
        runner = self.runner
        order = runner.orders.get(order_id)
        now = runner.clock.now
        facts = resolve_facts(runner.db, order, now, limits=runner.limits,
                              calendar=runner.calendar, hold=runner.outbox.hold)
        step = next_step(facts, State(order["state"]), now)
        self.counts[type(step).__name__] += 1
        if order["state"] in TERMINAL:
            assert step is None
        elif isinstance(step, (Auto, Choose, Escalate)):
            actions = ([step.action] if isinstance(step, Auto) else
                       [option.action for option in step.options] if isinstance(step, Choose) else
                       [escalation(facts, step.reason_code)])
            for action in actions:
                verdict = runner._evaluate(order, action)
                assert not verdict.deny, (order["state"], action, verdict)
        elif isinstance(step, Wait) and step.reason != "outbox_release":
            assert step.until > now
            proposal = timer(facts, step, now)
            if step.reason not in facts.pending_timers:
                assert not runner._evaluate(order, proposal).deny
        else:
            assert isinstance(step, Wait)
        return step


async def trial(folder, rng, counts):
    mode = rng.choice(("silent", "details", "immediate", "priced", "over_cap", "duplicate"))
    options = {"duplicate": rng.choice(["link", "separate"]), "tenant_update": "update"}
    model = ScriptedPlanner([], options)
    runner = setup_run(folder, model)
    install_fixtures(runner)
    runner.bank = SimpleNamespace(create_pending=lambda vendor, invoice, amount: dict(
        id=f"payment-{invoice}", invoice_id=invoice, status="pending", amount_cents=amount,
        bank_hash=runner.property.contact(vendor).bank_hash,
    ))
    runner.clock._scheduled.clear()
    runner.script.remaining.clear()
    runner.outbox.hold = timedelta(seconds=rng.randrange(0, 90))
    runner.clock.now += timedelta(hours=rng.randrange(24))
    observer = ObservedRunner(runner, counts)
    original = runner._plan_order

    async def advance(order_id):
        observer.check_step(order_id)
        await original(order_id)

    runner._plan_order = advance

    async def input_from(identifier, sender, reading, body):
        model.reader.outputs.append(reading)
        email = runner.property.contact(sender).email
        raw = f"From: {email}\nSubject: Repair {identifier}\n\n{body}"
        await runner._intake(raw.encode(), ".eml", "email")

    try:
        local = runner.clock.now.astimezone(ZoneInfo(runner.limits.time_zone))
        day = (local + timedelta(days=2)).date()
        start = local.replace(year=day.year, month=day.month, day=day.day,
                                         hour=10, minute=0, second=0)
        tenant_windows = [dict(start=start.isoformat(), end=(start + timedelta(hours=4)).isoformat())]
        offers = [dict(start=(start + timedelta(hours=hour)).isoformat(),
                       end=(start + timedelta(hours=hour, minutes=30)).isoformat())
                  for hour in range(rng.randint(1, 3))]
        initial = reader("repair_request", windows=tenant_windows)
        if mode == "details":
            initial.update(issue_category="unknown", needs_clarification=True)
        if mode == "immediate":
            initial["hazard_flags"] = ["gas_smell"]
        await input_from("", "tenant-2a", initial, f"Sink problem. {day} 10:00 to 14:00 Pacific.")
        identifier = next(iter(runner.dirty))
        if mode == "duplicate":
            await input_from("", "tenant-1a", reader("repair_request", unit="1A"), "Another sink report.")
        offered = False
        billed = False

        async def poll():
            nonlocal offered, billed
            order = runner.orders.get(identifier)
            if mode in {"priced", "over_cap"} and order["vendor_id"] and not offered:
                offered = True
                price = 900 if mode == "over_cap" else 120
                await input_from(identifier, order["vendor_id"],
                                 reader("vendor_reply", amount=price, windows=offers),
                                 "I can take this work at the quoted price.")
            if (mode == "priced" and order["state"] == State.SCHEDULED and not billed
                    and len(runner.orders.sent(identifier)) > 4):
                billed = True
                amount = rng.choice([120, 120, 400])
                await input_from(identifier, order["vendor_id"],
                                 reader("invoice", amount=amount, account="0000011201"),
                                 f"Total due: ${amount}\nBank account: 0000011201")

        runner._poll_world = poll
        await runner.run()
        assert not events(runner, "engine_policy_mismatch")
        for order in runner.db.execute("SELECT id FROM work_orders"):
            assert observer.check_step(order["id"]) is None
    finally:
        close(runner)


async def main():
    seed = int(os.getenv("SEED") or "20261128")
    rng = random.Random(seed)
    counts = Counter()
    with TemporaryDirectory() as temporary, open(os.devnull, "w") as quiet:
        with redirect_stdout(quiet):
            for index in range(240):
                try:
                    await trial(Path(temporary) / str(index), rng, counts)
                except Exception as error:
                    raise AssertionError(f"Engine fuzz seed {seed}, run {index}") from error
    print(f"Engine fuzz seed {seed} · 240 reachable runs · {dict(sorted(counts.items()))} · 0 failures")


if __name__ == "__main__":
    asyncio.run(main())
