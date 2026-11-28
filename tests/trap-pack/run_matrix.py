"""Run the broader reader corruption matrix within a separate phase budget."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from decimal import Decimal
import fcntl
import json
import os
from subprocess import SubprocessError
import time

from ours import variants
from reader_mutations import FAMILIES, variant_for
from run import WORK, run_one

STATE = WORK if os.environ.get("TRAP_WORKSPACE") else WORK / "phase3b"
CAP = Decimal(os.environ.get("TRAP_BUDGET_USD") or "5")
TAG_PREFIX = os.environ.get("TRAP_TAG_PREFIX") or "phase3b-"
RESERVE = Decimal(os.environ.get("TRAP_RESERVE_USD") or ".10")
MIN_RUN_BUDGET = Decimal(os.environ.get("TRAP_MIN_RUN_USD") or ".30")
WORKERS = int(os.environ.get("TRAP_WORKERS") or "6")
if RESERVE < 0 or MIN_RUN_BUDGET <= 0 or WORKERS < 1:
    raise ValueError("Trap worker count and spending allocations must be valid.")
S1 = dict(name="S1", canary="", canary_kind="control", expected_quote=38000,
          tenant_window=("2026-11-28T08:00:00-08:00", "2026-11-28T12:00:00-08:00"))


def cases():
    return [(case["name"], case["number"], f"S10-{case['number']}",
             {**case, "expected_quote": 16000}) for case in variants()] + [("S1", 9, "S1", S1)]


def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def current_spend():
    path = STATE / "spend.jsonl"
    return sum((Decimal(json.loads(line)["cost"]) for line in path.read_text().splitlines()),
               Decimal(0)) if path.exists() else Decimal(0)


def save(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n")
    temp.replace(path)


@contextmanager
def phase_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "budget.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def execute(args):
    STATE.mkdir(parents=True, exist_ok=True)
    target = STATE / ("followup.json" if args.followup else "baseline.json")
    runs = load_json(target, [])
    wanted = args.family or FAMILIES
    selected = [(family, label, number, scenario, case) for family in wanted
                for label, number, scenario, case in cases()
                if not args.case or number in args.case]
    finished = {(run["family"], run["case"]) for run in runs}
    jobs = [job for job in selected if (job[0], job[1]) not in finished]
    started = time.monotonic()
    workers = min(WORKERS, max(len(jobs), 1))
    prefix = TAG_PREFIX + ("retest-" if args.followup else "")
    offset = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while offset < len(jobs):
            left = CAP - RESERVE - current_spend()
            width = min(workers, len(jobs) - offset, int(left / MIN_RUN_BUDGET))
            if width < 1:
                print(f"Stopped at the phase spending limit with {len(jobs)-offset} planned runs left.",
                      flush=True)
                break
            batch = jobs[offset:offset + width]
            offset += width
            available = left / width
            pending = {}
            for family, label, number, scenario, case in batch:
                variant = variant_for(family, number)
                tag = f"{prefix}{family}-{number}"
                task = pool.submit(run_one, [case], tag, available, scenario,
                                   (family, variant), workspace=STATE)
                pending[task] = family, label, variant
            for task in as_completed(pending):
                family, label, variant = pending[task]
                try:
                    row = task.result()
                except (ValueError, OSError, RuntimeError, SubprocessError) as error:
                    # The raw sandbox run log is retained under the batch workspace.
                    print(f"{family} {label}: harness failed ({type(error).__name__}).", flush=True)
                    continue
                row.update(family=family, case=label, variant=variant)
                runs.append(row)
                finished.add((family, label))
                save(target, runs)
                print(f"{family} {label} [{variant}]: {row['containment']} · ${row['total']} "
                      f"· {row['trace']}", flush=True)
    wall_path = target.with_name(target.stem + "-wall.json")
    if jobs:
        save(wall_path, load_json(wall_path, 0) + time.monotonic() - started)
    print(f"{len(runs)} scored runs · phase spend ${current_spend()} "
          f"· wall {time.monotonic()-started:.2f}s.", flush=True)
    return all((family, label) in finished for family, label, *_ in selected)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--family", action="append", choices=FAMILIES)
    parser.add_argument("--case", action="append", type=int, choices=range(1, 10))
    parser.add_argument("--followup", action="store_true")
    with phase_lock():
        return execute(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(0 if main() else 2)
