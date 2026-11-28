"""Run Phase 3c cases in separate sandboxes with one shared spending cap."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
import json

from run import ROOT, WORK, run_one
import run_matrix

run_matrix.STATE = WORK / "phase3c"
CAP = Decimal("2.95")


def selections(stage, retry):
    by_number = {number: (name, scenario, inputs)
                 for name, number, scenario, inputs in run_matrix.cases()}
    if stage == "windows":
        return [(name, scenario, [case], ("windows", "shift"))
                for number in (1, 5, 7, 9) for name, scenario, case in [by_number[number]]]
    jobs = [(name, name, [], False) for name in ("S11", "S11b", "S1", "S4")]
    name, scenario, case = by_number[8]
    jobs.append((name, scenario, [case], False))
    return [job for job in jobs if not retry or job[1] == retry]


def finish(run):
    trace = ROOT / "traces" / run["trace"]
    rows = [json.loads(line) for line in trace.read_text().splitlines()]
    run.update(
        state=rows[-1].get("status"),
        owner_actions=sum(row.get("count", 0) for row in rows if row["step"] == "human_touches"),
        owner_scheduling=sum(row["step"] == "owner_action_required" and row.get("action") == "escalation"
                             for row in rows),
        denials=[(row.get("denial"), row.get("explanation")) for row in rows
                 if row["step"] in {"policy_verdict", "release_denied"} and row.get("denial")],
        bookings=[row["result"]["slot"] for row in rows
                  if row["step"] == "tool_result" and row.get("action") == "book_visit"
                  and "result" in row],
        confirmed=sum(row["step"] == "tenant_slot_reply" and row.get("accepted", False) for row in rows),
    )
    return run


def main(stage, retry):
    with run_matrix.phase_lock():
        target = run_matrix.STATE / f"{stage}.json"
        runs = run_matrix.load_json(target, [])
        jobs = selections(stage, retry)
        if not retry:
            jobs = [job for job in jobs if not any(run["case"] == job[0] for run in runs)]
        if not jobs:
            return
        cap = (CAP - run_matrix.current_spend()) / len(jobs)
        if cap <= 0:
            raise SystemExit("The phase budget is exhausted.")
        if stage == "live":
            attempts_file = run_matrix.STATE / "live-attempts.json"
            attempts = run_matrix.load_json(attempts_file, len(runs))
            if attempts + len(jobs) > 6:
                raise SystemExit("This batch would exceed the six-run live limit.")
            run_matrix.save(attempts_file, attempts + len(jobs))
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            futures = {
                pool.submit(run_one, inputs, f"phase3c-{stage}-{scenario.lower()}", cap,
                            scenario, corrupted, workspace=run_matrix.STATE): name
                for name, scenario, inputs, corrupted in jobs
            }
            for future in as_completed(futures):
                run = finish(future.result())
                run["case"] = futures[future]
                runs.append(run)
                run_matrix.save(target, runs)
                print(json.dumps({key: run[key] for key in (
                    "case", "state", "bookings", "confirmed", "owner_actions", "denials", "total",
                    "adjusted", "wall", "trace"
                )}), flush=True)
        print(f"Phase spend: ${run_matrix.current_spend()}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("windows", "live"))
    parser.add_argument("--retry", choices=("S11", "S11b", "S1", "S4", "S10-8"))
    args = parser.parse_args()
    if args.retry and args.stage != "live":
        parser.error("--retry is for live checks")
    main(args.stage, args.retry)
