import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

import fcntl
import httpx

from .adapters.bank import BankAdapter
from .adapters.calendar import CalendarAdapter
from .adapters.mail import Mailpit
from .audit import Audit
from .control import request_stop, serve_run
from .llm import provider_config
from .policy import Limits
from .runner import RunIncomplete, Runner
from .storage import connect, create_store, restore_runtime
from .world import Property, Script, SimClock, load_scenario, read_yaml

DATA = Path("data")


@contextmanager
def run_lock():
    DATA.mkdir(exist_ok=True)
    with (DATA / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("An agent run is already active.") from None
        yield


async def run(selection: str | None, api_key: str, provider, *, resume=False):
    latest = DATA / "latest-run"
    if resume:
        run_id = selection or (latest.read_text().strip() if latest.exists() else "")
        if not re.fullmatch(r"[a-f0-9]{12}", run_id):
            raise ValueError("Supply a saved run ID or stop an active run first.")
    else:
        run_id = uuid4().hex[:12]
    state = DATA / run_id
    db_path = state / "state.sqlite3"
    if resume and not db_path.is_file():
        raise ValueError("The saved run does not exist.")
    if not resume:
        state.mkdir()
    traces = Path("traces")
    traces.mkdir(exist_ok=True)
    trace = traces / f"{run_id}.jsonl"

    with closing(connect(db_path) if resume else create_store(db_path)) as db:
        saved = restore_runtime(db) if resume else None
        if resume and (not saved or saved["status"] != "stopped"):
            raise ValueError("Only a stopped run can be resumed.")
        scenario_id = saved["scenario"] if saved else selection
        property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
        scenario = load_scenario(Path(os.getenv("NIGHTSUPER_SCENARIO_DIR", "scenarios")), scenario_id, property_)
        clock = SimClock(scenario.starts_at)
        script = Script(scenario, clock)
        audit = Audit(db, clock, trace, run_id, api_key, resume=resume)
        calendar = CalendarAdapter(db, f"run-{run_id}")
        model = runner = None
        status = "incomplete"
        try:
            model = provider(api_key, audit)
            runner = Runner(db=db, clock=clock, script=script, property_=property_,
                            mail=Mailpit(), calendar=calendar, bank=BankAdapter(), model=model,
                            audit=audit, limits=Limits.load(),
                            hold_seconds=int(os.getenv("HOLD_SECONDS") or "20"),
                            hold_wall_seconds=float(os.getenv("HOLD_WALL_SECONDS") or "0"),
                            drop=Path("inbox"), raw=state / "raw")
            latest.write_text(run_id)
            if saved:
                model.restore_cost(db)
                runner.resume(saved)
            else:
                audit("run_started", scenario=scenario_id, note=f"{scenario_id} {run_id}")
            status = await serve_run(runner)
            if status == "complete":
                if db.execute("SELECT 1 FROM work_orders WHERE state='ESCALATED'").fetchone():
                    status = "escalated"
                runner.checkpoint(status)
        finally:
            if runner:
                runner.write_digest(state / "digest.json")
            calls = model.calls if model else 0
            cost = float(model.cost) if model else 0
            audit("run_finished", status=status, model_calls=calls, cost_usd=cost,
                  note=f"{status} · {calls} model calls · ${cost:.5f} · {trace}")
            if model:
                await model.client.close()
            calendar.close()
            audit.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["idle", "run", "stop", "resume"])
    parser.add_argument("selection", nargs="?")
    args = parser.parse_args()
    if args.command == "idle":
        asyncio.run(asyncio.Event().wait())
        return
    if args.command == "stop":
        try:
            print(json.dumps(request_stop()))
        except httpx.HTTPError:
            parser.exit(1, "No stoppable run is listening in the agent container.\n")
        return
    try:
        provider, api_key = provider_config()
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    if args.command == "run" and not args.selection:
        parser.error("Supply a scenario, for example make run S=S1")
    try:
        with run_lock():
            asyncio.run(run(args.selection, api_key, provider, resume=args.command == "resume"))
    except (RunIncomplete, ValueError) as error:
        print(f"NightSuper stopped: {str(error).replace(api_key, '[redacted]')}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
