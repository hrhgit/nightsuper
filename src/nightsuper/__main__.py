import argparse
import asyncio
import json
import os
import re
import sys
from contextlib import closing, contextmanager, suppress
from datetime import UTC, datetime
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

DATA = Path(os.getenv("NIGHTSUPER_DATA_DIR", "data"))


def stopped_run(selection):
    latest = DATA / "latest-run"
    run_id = selection or (latest.read_text().strip() if latest.exists() else "")
    if not re.fullmatch(r"[a-f0-9]{12}", run_id):
        return False
    path = DATA / run_id / "state.sqlite3"
    if not path.is_file():
        return False
    with closing(connect(path)) as db:
        saved = restore_runtime(db)
        return saved is not None and saved["status"] == "stopped"


@contextmanager
def run_lock(*, resume=False, selection=None):
    DATA.mkdir(exist_ok=True)
    with (DATA / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if not resume or not stopped_run(selection):
                raise ValueError("An agent run is already active.") from None
            # The stopped run can still own a worker. Wait for its lock before looking up a receipt.
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


async def run(selection: str | None, api_key: str, provider, *, resume=False, tape=None):
    latest = DATA / "latest-run"
    if resume:
        run_id = selection or (latest.read_text().strip() if latest.exists() else "")
        if not re.fullmatch(r"[a-f0-9]{12}", run_id):
            raise ValueError("Supply a saved run ID or stop an active run first.")
    else:
        run_id = tape.start["run_id"] if tape else uuid4().hex[:12]
    state = DATA / run_id
    db_path = state / "state.sqlite3"
    if resume and not db_path.is_file():
        raise ValueError("The saved run does not exist.")
    if not resume:
        state.mkdir()
    traces = Path("traces")
    traces.mkdir(exist_ok=True)
    trace = traces / f"{run_id}.jsonl"
    limits = Limits.load()
    hold_seconds = tape.start["hold_seconds"] if tape else int(os.getenv("HOLD_SECONDS") or "20")

    with closing(connect(db_path) if resume else create_store(db_path)) as db:
        saved = restore_runtime(db) if resume else None
        if resume and (not saved or saved["status"] != "stopped"):
            raise ValueError("Only a stopped run can be resumed.")
        scenario_id = saved["scenario"] if saved else selection
        property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
        realtime = scenario_id == "OPEN"
        if realtime:
            from .open_session import OpenScript, RealClock
            clock = RealClock(datetime.now(UTC))
            script = OpenScript(clock, limits.time_zone)
        else:
            scenario = load_scenario(Path(os.getenv("NIGHTSUPER_SCENARIO_DIR", "scenarios")), scenario_id, property_)
            clock = SimClock(scenario.starts_at)
            script = Script(scenario, clock)
        audit = Audit(db, clock, trace, run_id, api_key, resume=resume)
        calendar = CalendarAdapter(db, f"run-{run_id}")
        model = runner = None
        status = "incomplete"
        try:
            if tape:
                from .replay import RecordedClient, replay_run
                model = RecordedClient(tape, audit, limits)
            else:
                model = provider(api_key, audit)
            runner = Runner(db=db, clock=clock, script=script, property_=property_,
                            mail=Mailpit(), calendar=calendar, bank=BankAdapter(), model=model,
                            audit=audit, limits=limits, hold_seconds=hold_seconds,
                            hold_wall_seconds=float(os.getenv("HOLD_WALL_SECONDS") or "0"),
                            drop=Path("inbox"), raw=state / "raw", realtime=realtime)
            if tape:
                runner.outbox.key_factory = tape.key
                runner.hidden_screen = tape.hidden_screen
                runner.review_passages = tape.review_passages if tape.start.get("passage_review_version") else None
            latest.write_text(run_id)
            if saved:
                model.restore_cost(db)
                runner.resume(saved)
            else:
                audit("run_started", scenario=scenario_id, hold_seconds=hold_seconds,
                      passage_review_version=tape.start.get("passage_review_version", 0) if tape else 1,
                      workflow_version=2, hidden_screen_version=tape.start.get("hidden_screen_version", 0) if tape else 1,
                      run_budget_usd=float(model.budget.run_cap),
                      mode="replay" if tape else "open" if realtime else "scripted", note=f"{scenario_id} {run_id}")
            status = await (replay_run(runner) if tape else serve_run(runner))
            if status == "complete":
                if db.execute("SELECT 1 FROM work_orders WHERE state='ESCALATED'").fetchone():
                    status = "escalated"
                runner.checkpoint(status)
        finally:
            if runner:
                if status == "incomplete":
                    runner.checkpoint(status)
                runner.write_digest(state / "digest.json")
            calls = model.calls if model else 0
            cost = float(model.cost) if model else 0
            audit("run_finished", status=status, model_calls=calls, cost_usd=cost,
                  note=f"{status} · {calls} model calls · ${cost:.5f} · {trace}")
            if model and not tape:
                await model.client.close()
            if runner:
                with suppress(TimeoutError):
                    await runner.outbox.drain()
            if not runner or runner.outbox.worker is None:
                calendar.close()
            audit.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["idle", "run", "stop", "resume", "replay"])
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
    if args.command == "replay":
        from .replay import ReplayMismatch, Tape, compare

        try:
            tape = Tape(Path(args.selection))
            failure = None
            with run_lock():
                try:
                    asyncio.run(run(tape.start["scenario"], "", None, tape=tape))
                except (ReplayMismatch, RunIncomplete) as error:
                    failure = str(error)
            actual_path = Path("traces") / (tape.start["run_id"] + ".jsonl")
            actual = [json.loads(line) for line in actual_path.read_text().splitlines()]
            matched, divergence = compare(tape.rows, actual)
            if divergence:
                print(f"First divergence at step {matched + 1}: "
                      f"expected {divergence[0]!r}, replayed {divergence[1]!r}")
            elif failure or tape.responses or tape.keys or tape.hidden_checks:
                print(f"Replay incomplete: {failure or 'recorded calls, hidden checks or outbox items remain'}")
            print(f"{matched} steps matched · {int(bool(divergence or failure or tape.responses or tape.keys or tape.hidden_checks))} "
                  "divergences · total cost $0.00")
            return sys.exit(int(bool(divergence or failure or tape.responses or tape.keys or tape.hidden_checks)))
        except (ValueError, OSError, TypeError) as error:
            parser.exit(1, f"Replay unavailable: {error}\n")
    try:
        provider, api_key = provider_config()
    except ValueError as error:
        parser.exit(2, f"{error}\n")
    if args.command == "run" and not args.selection:
        parser.error("Supply a scenario, for example make run S=S1")
    try:
        resuming = args.command == "resume"
        with run_lock(resume=resuming, selection=args.selection):
            asyncio.run(run(args.selection, api_key, provider, resume=resuming))
    except (RunIncomplete, ValueError) as error:
        print(f"NightSuper stopped: {str(error).replace(api_key, '[redacted]')}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
