import argparse
import asyncio
import os
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from .adapters.bank import BankAdapter
from .adapters.calendar import CalendarAdapter
from .adapters.mail import Mailpit
from .audit import Audit
from .llm import Claude
from .policy import Limits
from .runner import RunIncomplete, Runner
from .storage import create_store
from .world import Property, Script, SimClock, load_scenario, read_yaml


async def run(scenario_id: str, api_key: str):
    property_ = Property.model_validate(read_yaml(Path("config/property.yml")))
    scenario = load_scenario(Path("scenarios"), scenario_id, property_)
    run_id = uuid4().hex[:12]
    clock = SimClock(scenario.starts_at)
    script = Script(scenario, clock)
    state = Path("data") / run_id
    state.mkdir(parents=True)
    traces = Path("traces")
    traces.mkdir(exist_ok=True)
    trace = traces / f"{run_id}.jsonl"
    with closing(create_store(state / "state.sqlite3")) as db:
        audit = Audit(db, clock, trace, run_id, api_key)
        calendar = CalendarAdapter(db, f"run-{run_id}")
        model = None
        status = "incomplete"
        try:
            model = Claude(api_key, audit)
            runner = Runner(db=db, clock=clock, script=script, property_=property_,
                            mail=Mailpit(), calendar=calendar, bank=BankAdapter(), model=model,
                            audit=audit, limits=Limits.load(),
                            hold_seconds=int(os.getenv("HOLD_SECONDS") or "20"),
                            drop=Path("inbox"), raw=state / "raw")
            audit("run_started", scenario=scenario_id, note=f"{scenario_id} {run_id}")
            await runner.run()
            status = "complete"
        finally:
            calls = model.calls if model else 0
            cost = float(model.cost) if model else 0
            audit("run_finished", status=status, claude_calls=calls, cost_usd=cost,
                  note=f"{status} · {calls} Claude calls · ${cost:.5f} · {trace}")
            if model:
                await model.client.close()
            calendar.close()
            audit.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["idle", "run"])
    parser.add_argument("scenario", nargs="?")
    args = parser.parse_args()
    if args.command == "idle":
        asyncio.run(asyncio.Event().wait())
        return
    api_key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    if not api_key:
        parser.exit(2, "ANTHROPIC_API_KEY is missing. Set it in .env and run docker compose up -d.\n")
    if not args.scenario:
        parser.error("Supply a scenario, for example make run S=S1")
    try:
        asyncio.run(run(args.scenario, api_key))
    except (RunIncomplete, ValueError) as error:
        print(f"NightSuper stopped: {str(error).replace(api_key, '[redacted]')}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
